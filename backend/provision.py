"""PPTX Maker — one-time provisioning of the vendored engine.

The presentation engine is a separate public OSS project, so it is not vendored
into this repository. It is fetched as a **digest-pinned tarball** into the app's
data dir on first use (see :mod:`.engine_source`) and given its own uv-managed
virtualenv.

**Nothing has to be installed by hand.** Kiro Crew is the only prerequisite:
``uv`` is one of its declared Python dependencies and is resolved through the
installed package (:func:`resolve_uv`) rather than assumed to be on ``PATH``,
and the engine arrives over plain HTTPS, so ``git`` is not required at all.

**The agents are rendered by the gateway, not here.** The shipped agent
templates (``agents/*.json``) name runtime paths through the host placeholders
every Kiro Crew app's agent templates may use (:data:`PLACEHOLDERS`): the app's
install root, its data dir, the gateway's ``uv``, the host ``PATH`` and its
separator. The gateway computes each value itself and renders the template into a
file under the data home whenever it registers the app's agents (enable, gateway
start). Writing rendered configs from here would put an executable path
(``{UV_BIN}``) in a file the agent can rewrite, and into this app's own checkout,
which an update replaces. :func:`render_agent_template` and
:func:`placeholder_values` are this app's statement of that contract (what each
placeholder means and how a value is escaped), pinned by the tests, and the
templates spell the engine and preview-tool paths out from ``{APP_DATA}`` exactly
as :mod:`.paths` derives them.

Provisioning is user-triggered (the setup's ``engine`` step, ``POST /setup``) and
idempotent.

Everything here is BLOCKING (network, uv, file copies) and runs on the subprocess
executor via ``routes.off_loop`` — never on the gateway event loop.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import _host, engine, engine_source, paths
from ._fs import atomic_write
from ._host import resolve_uv as _shared_resolve_uv
from ._host import run_sandboxed, template_host_path, template_uv_bin
from .engine import UTF8_TEXT

logger = logging.getLogger("kirocrew.app.pptx-maker")

# The engine pin lives in `engine_source` (the module that verifies it). Re-exported
# here because this module's own API — and the routes/UI that read it — predate the
# split, and the pin is one concept regardless of which file holds the constant.
ENGINE_REPO = engine_source.ENGINE_REPO
ENGINE_TAG = engine_source.ENGINE_TAG
ENGINE_COMMIT = engine_source.ENGINE_COMMIT

#: The engine's package dir (the ``sdpm-skill`` workspace member), relative to the
#: tree root. Installed editable so its bundled data dirs resolve (see
#: :func:`_relink_editable_skill`).
ENGINE_SKILL_DIRNAME = "sdpm"

# Timeouts (seconds). The dependency resolve is the slow leg — a cold `uv sync`
# builds wheels for the engine's native dependencies.
UV_SYNC_TIMEOUT = 900
UV_INSTALL_TIMEOUT = 300

# The `uv` executable basename. No platform suffix is appended: the wheel's own
# locator returns a full path, and `shutil.which` applies Windows `PATHEXT`.
_UV_BASENAME = "uv"

# Placeholders in the shipped agent configs: the host set Kiro Crew computes for
# every app (app-kit-platform.md "Agent-template placeholders"). A template may use
# no other, because the gateway renders nothing else and refuses to register an
# agent with a placeholder left in it.
#: The app's install root, which for an installed app IS this checkout.
PLACEHOLDER_APP_ROOT = "{APP_ROOT}"
#: The app's data dir (``<data home>/apps/pptx-maker/data``), ``paths.app_root()``.
#: The engine (``vendor/sdpm``) and the managed preview tools
#: (``vendor/preview-tools/bin``) live under it, and the templates spell those
#: subpaths out exactly as :mod:`.paths` derives them.
PLACEHOLDER_APP_DATA = "{APP_DATA}"
#: ``uv`` is resolved for the SAME reason the engine paths are: it is a declared
#: Python dependency of Kiro Crew, so it is always installed, but not necessarily on
#: ``PATH``. A wheel install puts it in the venv's scripts dir and the gateway may
#: run with a minimal ``PATH`` (an installed launchd/systemd service), so a bare
#: ``"command": "uv"`` in an agent config resolved to nothing and every deck
#: generation failed with executable-not-found.
PLACEHOLDER_UV_BIN = "{UV_BIN}"
#: The directories the engine's tools are found in (:func:`host_path`): a fixed set
#: on a current gateway, its own ``PATH`` on an older one. The MCP server's ``PATH`` is
#: this, then ``{PATH_SEP}``, then the managed tool dir: the engine shells out to
#: ``pdftoppm``/``soffice`` by name from inside the MCP server that kiro-cli spawns
#: from the rendered config, so this is the ONLY place the app can put its managed
#: tool dir where those lookups will see it.
PLACEHOLDER_HOST_PATH = "{HOST_PATH}"
#: ``os.pathsep`` of the gateway's host, so one template serves every platform.
PLACEHOLDER_PATH_SEP = "{PATH_SEP}"

#: Every placeholder a shipped agent template may carry.
PLACEHOLDERS: tuple[str, ...] = (
    PLACEHOLDER_APP_ROOT,
    PLACEHOLDER_APP_DATA,
    PLACEHOLDER_UV_BIN,
    PLACEHOLDER_HOST_PATH,
    PLACEHOLDER_PATH_SEP,
)

#: This app's own checkout: the shipped agent templates and prompts live here.
APP_ROOT = Path(__file__).resolve().parent.parent
_AGENTS_SUBDIR = "agents"

# Max captured log characters handed back to the UI.
LOG_TAIL_CHARS = 4000

#: Why there is no ``uv``, and the fix. It ships with Kiro Crew as a Python
#: dependency, so this means the install is incomplete.
UV_MISSING = (
    "`uv` could not be found. It ships with Kiro Crew as a Python "
    "dependency, so this usually means the install is incomplete — "
    "reinstall with `pip install --force-reinstall uv`, or install uv "
    "yourself and put it on PATH."
)


@dataclass
class ProvisionOutcome:
    """Result of one provisioning run."""

    ok: bool
    log: str
    engine_tag: str = ""
    error: str = ""

    def to_dict(self) -> dict:
        return {"ok": self.ok, "log": self.log[-LOG_TAIL_CHARS:], "engineTag": self.engine_tag}


# Terminal escape sequences, which uv emits when a color variable forces them.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _cause(entry: str) -> str:
    """*entry*'s step label and its output from the first ``error:`` line, if it has one."""
    label, sep, output = _ANSI_ESCAPE.sub("", entry).partition(": ")
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("error:"):
            return label + sep + "\n".join(lines[i:])
    return label + sep + output


def _failed(log: list[str]) -> ProvisionOutcome:
    """A failed outcome whose error is the last log entry that names a cause."""
    causes = [
        entry
        for entry in log
        if entry not in (engine_source.BUILD_FAILED, engine_source.FINALIZE_FAILED)
    ]
    return ProvisionOutcome(
        ok=False, log="\n".join(log), error=_cause(causes[-1]) if causes else ""
    )


_uv_path_cache: str | None = None
_uv_path_resolved = False


def resolve_uv() -> str | None:
    """Absolute path to a usable ``uv``, or ``None`` when genuinely absent.

    The ladder itself — ``uv.find_uv_bin()`` from the declared wheel, then
    ``shutil.which("uv")``, never raising — is the gateway's own resolver (the
    backend SDK's ``uv_executable``, through ``_host.resolve_uv``), so the
    minimal-``PATH`` case (an installed launchd/systemd gateway) is handled the way
    the gateway handles it for the agents' ``{UV_BIN}``.

    Cached process-wide: this runs on every provision and the answer cannot
    change within a process (the interpreter's own site-packages are fixed at
    startup).
    """
    global _uv_path_cache, _uv_path_resolved
    if _uv_path_resolved:
        return _uv_path_cache
    _uv_path_cache = _shared_resolve_uv()
    _uv_path_resolved = True
    return _uv_path_cache


def host_path() -> str:
    """What the gateway renders into ``{HOST_PATH}``.

    A Kiro Crew at App Kit level 18 or later says what it renders (the backend
    SDK's ``agent_template_host_values``, through ``_host.template_host_path``),
    and that value is used as it is. The engine MCP server's launch is part of
    what an operator approves when they share it, so this app's statement of it
    must be the gateway's own, and ``/deps`` (:func:`.engine.optional_dep_path`)
    searches the same directories so it never reports a tool that server cannot
    run.

    An older Kiro Crew renders its own ``PATH``, plus the directory of a tool
    installed at a fixed platform install root that its installer does not put on
    ``PATH`` (LibreOffice on Windows, :func:`.engine.soffice_install_dir`), so that is
    restated here for it.

    Empty when there is nothing to put in it. The gateway then renders no
    ``{HOST_PATH}`` at all and registers none of the agents, rather than a ``PATH``
    that starts with a separator (an empty element means "the current directory" on
    POSIX).
    """
    rendered = template_host_path()
    if rendered is not None:
        return rendered
    inherited = os.environ.get("PATH", "")
    entries = [inherited] if inherited else []
    system_dir = engine.soffice_install_dir()
    if system_dir:
        entries.append(system_dir)
    return os.pathsep.join(entries)


def mcp_tools_path() -> str:
    """``PATH`` value the rendered config gives the engine MCP server.

    The engine runs ``pdftoppm``/``soffice`` by name inside the
    MCP server process that kiro-cli spawns, so the app's managed tool directory has
    to be on THAT process's ``PATH``. Nothing the gateway does to its own
    subprocesses affects it. The templates spell it
    ``{HOST_PATH}{PATH_SEP}{APP_DATA}/vendor/preview-tools/bin``.

    The managed directory is **appended** to :func:`host_path`, so a real system
    poppler or LibreOffice still wins the engine's own lookup and the managed
    launcher stays a fallback. It is on the ``PATH`` whether or not it exists yet: a
    missing directory matches nothing, and the launcher the first provision writes
    is reachable without waiting for the next registration.
    """
    entries = [host_path(), str(paths.preview_tools_bin())]
    return os.pathsep.join(entry for entry in entries if entry)


def reset_uv_cache() -> None:
    """Forget the resolved ``uv`` path (tests only)."""
    global _uv_path_cache, _uv_path_resolved
    _uv_path_cache = None
    _uv_path_resolved = False


def _run(argv: list[str], *, cwd: str, timeout: int) -> tuple[int, str]:
    """Run *argv* under the shared sandbox, returning ``(exit code, output)``.

    Uses the gateway's sandboxed run (the backend SDK's ``run_sandboxed``, through
    ``_host``) so the child gets a CREDENTIAL-SCRUBBED environment as well as the
    OS sandbox and the resource limits.
    Provisioning runs ``uv`` against a freshly-downloaded third-party tree, so
    these spawns execute third-party code and must not inherit the gateway's raw
    ``os.environ`` (cloud credentials, ``SSH_AUTH_SOCK``, bot tokens).

    ``argv[0]`` is an ABSOLUTE path (see :func:`resolve_uv`), which the
    chokepoint passes through unchanged — so uv is found even when the scrubbed
    env's ``PATH`` does not contain it. uv itself is a static Rust binary and
    needs nothing from the cleared Python env.

    ``strip_python_env`` clears ``PYTHONPATH`` for the same reason the engine
    calls clear it: the engine pins its own native dependencies and must not
    inherit the gateway's.

    BLOCKING — callers are already off the loop.
    """
    # ``mode="strict"`` for the same reason as the engine spawns: the env scrub
    # stops this child inheriting a credential, not reading one off disk, and
    # ``standard`` leaves ``~/.aws``/``~/.ssh`` visible for the AWS CLI and
    # git-over-SSH. Provisioning runs a build backend over a freshly-downloaded
    # third-party tree, which is exactly the code least entitled to either. No
    # sandbox mode restricts network, so uv still reaches the index.
    # The chokepoint already applies the cgroup scope as its outermost layer and
    # removes its own cleanup path, so *argv* goes in unwrapped. Wrapping again
    # nests a second ``systemd-run --scope`` that inherits the first one's PID and
    # collides on its auto-named unit.
    try:
        proc = run_sandboxed(  # noqa: S603 - fixed argv, no request-derived values
            argv,
            mode="strict",
            strip_python_env=True,
            cwd=cwd,
            capture_output=True,
            **UTF8_TEXT,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, f"{argv[0]} timed out after {timeout}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"{argv[0]} could not be run: {exc}"
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _current_tag(engine_root: Path) -> str:
    """The tag recorded for the installed engine tree, or ``"unknown"``.

    Read from the source marker a digest-verified install writes, so the reported
    tag can only ever be one whose bytes were verified — never a version this
    code merely hoped was on disk.
    """
    return engine_source.installed_tag(engine_root)


def _ensure_engine(engine_root: Path, log: list[str], uv_bin: str) -> bool:
    """Fetch and verify the pinned engine tree. See :mod:`.engine_source`.

    Kept as a thin seam (rather than calling ``engine_source`` inline) so
    :func:`provision`'s failure ladder — refuse before building, never register
    agents against a tree that did not land — stays readable in one place.
    """
    # The venv is built in the STAGED tree, before it replaces a working engine.
    # The venv lives inside the tree, so the swap discards the old one either way —
    # and if the dependency resolve then failed, the user was left with no usable
    # engine at all and the app simply unavailable. Validating first makes the worst
    # case "still on the previous version", the same degradation a refused download
    # already gives.
    #
    # `_ensure_venv` takes the root as a parameter, so pointing it at the staging
    # directory needs no other change: everything it touches is derived from that
    # argument.
    # `finalize` RE-LINKS the editable install at the final path, and it runs inside
    # the swap window so a failure restores the previous tree.
    #
    # Validating in staging is what protects a working engine, but an `--editable`
    # install records an ABSOLUTE path: the `.pth` written during validation points at
    # the staging directory, which the swap then renames and deletes. So every `sdpm`
    # import failed with ModuleNotFoundError while provisioning reported success —
    # reproduced against real `uv`, where the `.pth` held
    # `/private/tmp/.../staged/skill/src` after the tree had moved to `.../engine`
    # (the engine's package dir was `skill/` then; it is `sdpm/` now).
    #
    # It is a `finalize` hook rather than a call after `install_engine` returns because
    # the swap deletes the retired tree as soon as the new one is in place — relinking
    # afterwards had no rollback left, so a failure there deleted the working engine
    # AND left the new one pointing at a removed path.
    #
    # Re-running only the editable step (not the whole resolve) is the cheap half: the
    # dependencies are already in the venv and this is a local path install with no
    # network, so it is fast and cannot fail for a reason the staging validation would
    # not already have caught.
    return engine_source.install_engine(
        engine_root,
        log,
        validate=lambda staged: _ensure_venv(staged, log, uv_bin),
        finalize=lambda final: _relink_editable_skill(final, log, uv_bin),
    )


class _Disabled(Exception):
    """The app was disabled mid-provision, so registration is skipped."""


def _venv_ready(engine_root: Path) -> bool:
    """True when *engine_root* carries a built venv that can still start.

    Root-parameterized rather than reading ``paths.engine_python()``, so it can ask
    the same question of a STAGED tree as of the live one. The interpreter file is
    not enough: a venv whose base interpreter moved (a desktop update, a relocated
    app bundle) keeps every file and starts none, so the base it names must still
    be there too (:func:`.engine.venv_fingerprint`).
    """
    return paths.venv_python(engine_root).is_file() and (
        engine.venv_fingerprint(engine_root) is not None
    )


def _discard_venv(engine_root: Path, log: list[str]) -> bool:
    """Move *engine_root*'s venv out of the way so the next build starts clean.

    Renamed aside first, then removed: on Windows a running engine (an open deck
    chat) holds files in it, and a bare removal would delete what it can and leave a
    venv that neither runs nor rebuilds. A venv that cannot be moved is left whole,
    and ``False`` says why. The set-aside copy is removed best effort.
    """
    venv = paths.venv_dir(engine_root)
    if not venv.exists():
        return True
    log.append("moving the engine environment aside so it can be rebuilt…")
    aside = venv.with_name(f".venv.old.{os.urandom(4).hex()}")
    try:
        _host.rename_with_retry(venv, aside)
    except OSError as exc:
        log.append(
            f"the engine environment at {venv} is in use, so it was left as it was "
            f"({exc.strerror or exc}); close any deck chat, then choose Retry"
        )
        return False
    if not _host.rmtree_force(aside):
        log.append(f"the old engine environment at {aside} is removed on a later run")
    return True


def _ensure_venv(engine_root: Path, log: list[str], uv_bin: str) -> bool:
    """Resolve the engine's dependencies into its own uv-managed venv.

    *uv_bin* is the ABSOLUTE path from :func:`resolve_uv` — never the bare name
    ``"uv"``, which would only work when the gateway's ``PATH`` happens to carry
    the venv's scripts dir (it does not under an installed launchd/systemd
    service, and there is no scripts dir at all in the frozen DMG bundle).
    """
    # The engine is a uv workspace: `--project servers/local` installs that member's
    # dependencies (and the `sdpm` member it names) from the workspace's one lock into
    # the workspace's `.venv` at the tree root, which is where `paths.venv_dir` and the
    # agents' `uv run --directory servers/local` both find it.
    mcp_dir = engine_root.joinpath(*engine_source.ENGINE_SERVER_RELPATH)
    if not mcp_dir.is_dir():
        log.append(
            f"the engine checkout has no {'/'.join(engine_source.ENGINE_SERVER_RELPATH)} "
            "directory"
        )
        return False
    log.append("resolving engine dependencies…")
    # Reuse the desktop's compatible bundled interpreter by path. A development
    # gateway can run a newer Python than the engine's locked dependencies support.
    version = engine_source.ENGINE_PYTHON_VERSION
    python = f"cpython@{version[0]}.{version[1]}"
    if sys.implementation.name == "cpython" and sys.version_info[:2] == version:
        python = sys.executable
    # `--frozen` installs the engine's `uv.lock` as pinned: without it uv re-resolves a
    # lock it judges stale and can pick an `mcp` major the engine cannot import. The
    # agents' `uv run` passes it for the same reason.
    code, out = _run(
        [uv_bin, "sync", "--frozen", "--python", python, "--project", str(mcp_dir)],
        cwd=str(engine_root),
        timeout=UV_SYNC_TIMEOUT,
    )
    if code != 0:
        log.append(f"dependency resolve failed: {out}")
        return False
    return _relink_editable_skill(engine_root, log, uv_bin)


def _relink_editable_skill(engine_root: Path, log: list[str], uv_bin: str) -> bool:
    """Install the engine's ``sdpm`` package (``sdpm-skill``) EDITABLE against *engine_root*.

    A normal install copies only the Python package into site-packages and drops its
    sibling data dirs (bundled templates and example styles), which the engine resolves
    relative to the package — so the builtin styles/templates would silently be missing.
    Hence editable.

    Called TWICE, and both calls are load-bearing: once inside the staging validation, so
    a broken tree never replaces a working engine, and once after the swap, because an
    editable install records an ABSOLUTE path. The ``.pth`` written in staging names the
    staging directory, which the swap renames and then deletes — leaving every ``sdpm``
    import failing with ModuleNotFoundError while provisioning reported success.
    Reproduced against real ``uv``.

    Idempotent and cheap: the dependencies are already resolved into the venv, and this
    is a local path install with no network.
    """
    python = paths.venv_python(engine_root)
    log.append("installing the engine skill package…")
    code, out = _run(
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(python),
            "--editable",
            str(engine_root / ENGINE_SKILL_DIRNAME),
        ],
        cwd=str(engine_root),
        timeout=UV_INSTALL_TIMEOUT,
    )
    if code != 0:
        log.append(f"skill package install failed: {out}")
        return False
    return True


def _json_escape(value: str) -> str:
    """Escape *value* for interpolation into a JSON **string literal**.

    The placeholders sit inside quoted JSON strings, so the substituted
    text has to be JSON-escaped or the rendered config is not JSON at all. This
    is not cosmetic: on Windows every one of these values is an absolute path
    full of backslashes (``C:\\Users\\me\\.kiro\\crew\\...``), and ``\\U``/``\\c``
    are invalid JSON escapes — so a naive substitution made ``json.loads``
    raise for EVERY template and Windows users got no agent configs at all.

    ``json.dumps`` adds the surrounding quotes the template already provides, so
    they are stripped. Going through ``json.dumps`` rather than a hand-rolled
    ``replace`` means every other character JSON reserves is handled too.
    """
    return json.dumps(value)[1:-1]


def placeholder_values() -> dict[str, str]:
    """The value each placeholder stands for, computed the way the gateway does.

    ``{APP_ROOT}`` is this checkout: for an installed app the gateway's install
    directory IS the checkout. ``{HOST_PATH}`` is left out when :func:`host_path`
    is empty, as the gateway leaves it out, so rendering then refuses.
    """
    values = {
        PLACEHOLDER_APP_ROOT: str(APP_ROOT),
        PLACEHOLDER_APP_DATA: str(paths.app_root()),
        # Falls back to the bare name only when uv is genuinely absent, which
        # `provision` already reports as a hard failure.
        PLACEHOLDER_UV_BIN: template_uv_bin() or _UV_BASENAME,
        PLACEHOLDER_PATH_SEP: os.pathsep,
    }
    host = host_path()
    if host:
        values[PLACEHOLDER_HOST_PATH] = host
    return values


def render_agent_template(template: str, values: dict[str, str]) -> dict:
    """*template* with every placeholder substituted, parsed. Raises ``ValueError``.

    Every substituted value is JSON-escaped (:func:`_json_escape`) because the
    placeholders sit inside JSON string literals. A placeholder with no value,
    or a result that is not JSON, raises: a malformed agent config is silently
    ignored by kiro-cli, which would surface as "the mode is missing" with no
    explanation.
    """
    rendered = template
    for placeholder, value in values.items():
        rendered = rendered.replace(placeholder, _json_escape(value))
    leftover = [p for p in PLACEHOLDERS if p in rendered]
    if leftover:
        raise ValueError(f"unresolved placeholder {leftover[0]}")
    data = json.loads(rendered)
    if not isinstance(data, dict):
        raise ValueError("an agent config must be a JSON object")
    return data


def shipped_agent_templates() -> list[Path]:
    """The agent templates this app ships, in name order."""
    source_dir = APP_ROOT / _AGENTS_SUBDIR
    return sorted(source_dir.glob("*.json")) if source_dir.is_dir() else []


def _seed_deck_root(log: list[str]) -> None:
    """Give a brand-new engine install a deck directory that needs no OS grant.

    Only for a first install (no engine config yet, no decks in the engine's
    default location): the engine defaults to ``~/Documents``, which on macOS is
    behind a file-access prompt the gateway cannot answer, so a first-run deck
    would fail to write with a permission error the user cannot act on. An
    existing config or existing decks are never touched.
    """
    config_path = paths.engine_config_path()
    if config_path.exists():
        return
    default_root = Path.home() / paths.ENGINE_DEFAULT_DECK_ROOT
    try:
        if default_root.is_dir() and any(default_root.iterdir()):
            return
    except OSError:
        return
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(
            config_path,
            json.dumps({"output_dir": paths.SEEDED_DECK_ROOT}, indent=2) + "\n",
        )
        log.append(f"deck output directory set to {paths.SEEDED_DECK_ROOT}")
    except OSError as exc:
        log.append(f"deck output directory could not be set: {exc}")


def provision_engine(*, rebuild_venv: bool = False) -> ProvisionOutcome:
    """Provision the engine: ``uv``, the verified engine tree, its venv, the deck folder.

    The setup's ``engine`` step (:mod:`.setup`). Idempotent: the engine tree is
    re-fetched only if it does not already match the pin, and the venv is rebuilt
    only when it is missing or cannot start, or when *rebuild_venv* asks for it
    (the setup asks after the verify step failed on this venv).

    BLOCKING — the setup runner calls it on its worker thread.
    """
    log: list[str] = []
    engine_root = paths.engine_root()

    # `uv` ships as a declared Python dependency, so this only fails on a
    # genuinely broken install. Reported precisely (and only about uv — `git` is
    # not used) so the message is actionable rather than a guess.
    uv_bin = resolve_uv()
    if uv_bin is None:
        log.append(UV_MISSING)
        return _failed(log)

    # ONE call: `_ensure_engine` builds the venv inside the staged tree before
    # swapping it in (see its comment), so a second `_ensure_venv` here would
    # re-resolve the same dependencies against the live tree for no benefit.
    if not _ensure_engine(engine_root, log, uv_bin):
        return _failed(log)
    # An already-pinned tree short-circuits the fetch, so its venv may predate this
    # install, have lost its base interpreter, or have failed the verify step.
    # Rebuild it from a clean directory in each case: uv would otherwise keep a venv
    # whose interpreter it cannot start.
    if rebuild_venv or not _venv_ready(engine_root):
        if not _discard_venv(engine_root, log):
            return _failed(log)
        if not _ensure_venv(engine_root, log, uv_bin):
            return _failed(log)

    # Nothing is registered or rendered here: the gateway registers the agents and
    # the skill on enable and at start, rendering the templates itself (see the
    # module docstring). The templates name the engine and the managed tool dir by
    # path whether or not they exist yet, so the agents need no re-registration
    # once this has run.

    _seed_deck_root(log)

    # Analyze any template the engine has no metadata for yet — the ones it ships
    # on a fresh clone, plus anything the user dropped into the templates dir by
    # hand. Without this such a template lists with no theme colours or layout
    # count until it is re-imported through the UI. Best effort: an un-analyzed
    # template is still usable, so a failure here must not fail provisioning.
    try:
        from . import library

        # Under the same `state.json` lock as a UI template import, for the same
        # reason: `scan_new_templates` reads `template_metadata`, adds to it, and
        # writes it back, so overlapping this with an import would drop one side's
        # entry. Provisioning and an import CAN overlap — provisioning runs in the
        # background while the library page stays usable.
        with library.state_transaction():
            analyzed = engine.scan_new_templates()
        if analyzed:
            log.append(f"analyzed {len(analyzed)} template(s)")
    except Exception as exc:  # noqa: BLE001 - provisioning must report, not raise
        log.append(f"template analysis skipped: {exc}")

    tag = _current_tag(engine_root)
    log.append(f"engine ready at {tag}")
    return ProvisionOutcome(ok=True, log="\n".join(log), engine_tag=tag)
