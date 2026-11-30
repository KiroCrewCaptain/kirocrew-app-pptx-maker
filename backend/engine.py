"""PPTX Maker — the vendored engine bridge.

The presentation engine (`spec-driven-presentation-maker`, public OSS) is fetched
as a digest-pinned tarball into the app's data dir with its own uv-managed
virtualenv (see :mod:`.engine_source`). This module is the ONLY place that talks
to it, and it talks in exactly two ways:

* :func:`engine_status` — cheap filesystem probes for the provisioning banner.
* :func:`run_engine_snippet` — run a fixed Python snippet inside the engine venv
  and parse its JSON stdout.

Why call the engine as a subprocess rather than importing it: it is a separately
versioned third-party checkout with its own dependency closure (``lxml``,
``python-pptx``), installed into its own venv. Importing it into the gateway
process would put an unpinned dependency set on the gateway's import path.

Every function here is BLOCKING and must be called through
:func:`routes.off_loop` (which hands it to a worker thread of the event loop's
default pool). Nothing in this module may be awaited
directly — a ``subprocess.run`` on the gateway's single event loop freezes every
session (AUTOSDE ``no-blocking-call-on-event-loop``).

The snippets are module-level constants, never built from request data: the
engine is driven through its own documented Python API, and the only values that
cross the boundary are ``argv`` entries the caller has already contained through
``paths.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import _compat as platform_compat
from . import engine_source, paths, setup_state
from ._host import run_sandboxed, template_host_path

#: ``kiro_crew.subprocess_utf8.UTF8_TEXT``: decode a child's output as UTF-8 and
#: never raise on a bad byte, whatever the host's locale.
UTF8_TEXT = {"text": True, "encoding": "utf-8", "errors": "replace"}

logger = logging.getLogger("kirocrew.app.pptx-maker")

# Timeouts (seconds). The engine calls here are metadata reads over a handful of
# small files, so these are generous; deck GENERATION does not run through this
# module at all (the agent drives it over MCP).
ENGINE_CALL_TIMEOUT = 30
ENGINE_ANALYZE_TIMEOUT = 60

# Optional system dependencies. The core path (.pptx via python-pptx, animated
# SVG preview) works without either; these only improve preview fidelity, so a
# missing one is reported, never fatal.
OPTIONAL_DEPS: dict[str, str] = {
    "soffice": "LibreOffice",
    "pdftoppm": "poppler",
}

#: Fixed install roots for an optional tool whose installer leaves ``PATH`` alone, so
#: a by-name lookup cannot see an install that is present and working. LibreOffice's
#: Windows installer is one: it writes ``soffice`` into its own ``program`` directory
#: and adds nothing to ``PATH``.
#:
#: Literal roots rather than ``%ProgramFiles%``, for the reason
#: ``platform_compat._WINDOWS_GIT_DIRS`` records: ``HKCU\Environment`` is writable
#: without elevation, so resolving through an environment variable would let a
#: poisoned value redirect this lookup into a directory the user can write. An
#: install on another drive misses and is reported missing, which is honest.
#:
#: Naming these roots is NOT by itself what keeps the search out of writable
#: directories — passing one as ``shutil.which(path=…)`` does not bound where that
#: function looks, and it searches the working directory first on a default Windows
#: host. :func:`_soffice_system_install_path` accepts a hit only when its parent is
#: the root it asked about, and that check is what makes this tuple the reachable set.
#:
#: Only ``soffice`` has one: poppler ships no Windows installer, so ``pdftoppm``
#: stays served by the managed launcher :mod:`.preview_tools` writes.
_SOFFICE_WINDOWS_DIRS: tuple[str, ...] = (
    r"C:\Program Files\LibreOffice\program",
    r"C:\Program Files (x86)\LibreOffice\program",
)

# Icon asset packs the engine builds with its own bundled scripts (see
# :mod:`.icon_packs`, which feeds each one a verified local archive). Installed
# once per engine version into the engine's user config dir, so the packs
# survive an app update (which replaces the vendored checkout).
ICON_SOURCES: tuple[tuple[str, str], ...] = (
    ("aws", "download_aws_icons.py"),
    ("material", "download_material_icons.py"),
)
ICON_MARKER_FILENAME = ".pptx-maker-provisioned.json"

# Cap on captured subprocess log text handed to the UI.
LOG_TAIL_CHARS = 4000

# Engine API snippets. Fixed source, never interpolated with request data — the
# only inputs are argv values the caller has already contained.
_USER_DIR_SNIPPET = "from sdpm.config import get_user_config_dir; print(get_user_config_dir())"

_LISTS_SNIPPET = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from sdpm.api import (get_styles_dirs, list_styles_filtered,\n"
    "                      get_templates_dirs, list_templates_with_metadata)\n"
    "from sdpm.config import get_state\n"
    "bundled_styles, bundled_templates = Path(sys.argv[1]), Path(sys.argv[2])\n"
    # Append the vendored skill tree as the authoritative builtin dir (last wins
    # for the 'builtin' label) so bundled styles/templates resolve regardless of
    # whether the engine was installed editable.
    "def merge(dirs, bundled):\n"
    "    out = [Path(d) for d in dirs if Path(d) != bundled]\n"
    "    if bundled.is_dir(): out.append(bundled)\n"
    "    return out\n"
    "state = get_state()\n"
    "style_dirs = merge(get_styles_dirs(), bundled_styles)\n"
    "template_dirs = merge(get_templates_dirs(), bundled_templates)\n"
    "styles = list_styles_filtered(style_dirs, state.get('pinned_styles', []), include_all=True)\n"
    "templates = list_templates_with_metadata(template_dirs,\n"
    "                                        state.get('template_metadata', {}))\n"
    "print(json.dumps({'styles': styles, 'templates': templates,\n"
    "                  'stylesDirs': [str(d) for d in style_dirs]}))\n"
)

_ANALYZE_SNIPPET = (
    "import sys, json\n"
    "from pathlib import Path\n"
    "from sdpm.api import analyze_and_store_template\n"
    "from sdpm.config import get_state, update_state\n"
    "meta = analyze_and_store_template(Path(sys.argv[1]), sys.argv[2])\n"
    "tm = get_state().get('template_metadata', {})\n"
    "tm[meta['name']] = meta\n"
    "update_state('template_metadata', tm)\n"
    "print(json.dumps(meta, ensure_ascii=False))\n"
)

_SCAN_TEMPLATES_SNIPPET = (
    "import sys, json\n"
    "from pathlib import Path\n"
    "from sdpm.api import get_templates_dirs, analyze_and_store_template\n"
    "from sdpm.config import get_state, update_state\n"
    "bundled = Path(sys.argv[1])\n"
    "dirs = [Path(d) for d in get_templates_dirs() if Path(d) != bundled]\n"
    "if bundled.is_dir(): dirs.append(bundled)\n"
    "state = get_state()\n"
    "known = state.get('template_metadata', {})\n"
    "added = []\n"
    "for d in dirs:\n"
    "    if not d.is_dir(): continue\n"
    "    for t in sorted(d.glob('*.pptx')):\n"
    "        if t.stem in known: continue\n"
    "        try:\n"
    "            known[t.stem] = analyze_and_store_template(t, '')\n"
    "            added.append(t.stem)\n"
    "        except Exception:\n"
    "            pass\n"
    "if added: update_state('template_metadata', known)\n"
    "print(json.dumps(added))\n"
)


@dataclass
class EngineResult:
    """One engine subprocess call's outcome."""

    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and bool(self.stdout.strip())

    def json(self) -> object | None:
        """Parse stdout as JSON, or ``None`` when it is absent/malformed."""
        if not self.ok:
            return None
        try:
            return json.loads(self.stdout)
        except ValueError:
            logger.debug("pptx-maker: engine returned non-JSON stdout")
            return None


def _spawn(argv: list[str], *, cwd: str, timeout: int) -> EngineResult:
    """Run *argv* to completion under the shared sandbox + resource ceiling.

    Routed through the gateway's sandboxed run (the backend SDK's
    ``run_sandboxed``, through ``_host``) rather than a bare ``subprocess.run``,
    because that chokepoint also hands the child a CREDENTIAL-SCRUBBED
    environment. The child here is a third-party engine
    cloned from a public repository at provision time, driven with
    model-authored deck content — inheriting the gateway's raw ``os.environ``
    would hand it ``AWS_SECRET*``/``AWS_SESSION*``, ``SSH_AUTH_SOCK``,
    ``GNUPGHOME``, ``GIT_ASKPASS`` and every bot token in
    ``_AGENT_DENIED_ENV_KEYS``. ``strip_python_env`` clears ``PYTHONPATH`` so
    the engine venv's own packages win over anything on the gateway's path (the
    engine pins ``lxml``, and inheriting a different build breaks the .pptx
    writer).

    BLOCKING — callers must be off the event loop.
    """
    # ``mode="strict"``, not the ``standard`` default. The env scrub above stops
    # this child INHERITING a credential; it does not stop it READING one off
    # disk, and standard mode deliberately leaves ``~/.aws``/``~/.ssh`` visible so
    # git-over-SSH and the AWS CLI keep working. A .pptx engine needs neither, and
    # it executes model-authored deck content — which could just as well open a
    # credentials file and typeset it into a slide. Strict escalates only the
    # credential-dir hiding, so the engine venv and the deck tree stay visible and
    # uv's network access is unaffected.
    # No preview-tool PATH is injected here on purpose: these children run only the
    # metadata snippets and the icon scripts. `pdftoppm`/`soffice` are shelled out to
    # from `skill/sdpm/api.py` inside the engine's MCP server, which kiro-cli spawns
    # from the rendered agent config — so the managed tool dir belongs on THAT
    # process's PATH (`provision.mcp_tools_path`), and putting it here would only
    # look like a fix.
    # The chokepoint already applies the cgroup scope as its outermost layer and
    # removes its own cleanup path, so *argv* goes in unwrapped. Wrapping again
    # nests a second ``systemd-run --scope`` that inherits the first one's PID and
    # collides on its auto-named unit.
    try:
        proc = run_sandboxed(  # noqa: S603 - fixed argv, contained paths only
            argv,
            mode="strict",
            strip_python_env=True,
            cwd=cwd,
            capture_output=True,
            **UTF8_TEXT,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("pptx-maker: engine spawn failed: %s", exc)
        return EngineResult(returncode=1, stderr=str(exc))
    return EngineResult(
        returncode=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
    )


def venv_fingerprint(root: Path) -> str | None:
    """What the verify step vouched for, or ``None`` when the venv cannot be the same one.

    The engine's pin (commit and ``uv.lock`` digest) and the venv's own
    ``pyvenv.cfg``, which names the base interpreter the venv runs on. ``None`` when
    there is no venv, or when that base interpreter's directory is gone: a desktop
    update or a moved app bundle leaves a venv whose files all exist and none of
    which can start, which a file-existence check reads as ready.

    Filesystem reads only, so the status poll can afford it.
    """
    cfg = root / "mcp-local" / ".venv" / "pyvenv.cfg"
    try:
        text = cfg.read_bytes()
    except OSError:
        return None
    if not paths.venv_python(root).is_file():
        return None
    home = ""
    for line in text.decode("utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "home":
            home = value.strip()
            break
    if not home or not os.path.isdir(home):
        return None
    digest = hashlib.sha256()
    for part in (engine_source.ENGINE_COMMIT, engine_source.ENGINE_LOCK_SHA256):
        digest.update(part.encode("ascii"))
        digest.update(b"\0")
    digest.update(text)
    return digest.hexdigest()


def engine_status() -> dict:
    """Whether the vendored engine is ready — filesystem probes only.

    Drives the setup card, so it must answer while the engine is only
    half-installed rather than raising.

    ``ready`` needs more than the files: the setup's verify step must have built a
    sample deck with THIS venv (:func:`venv_fingerprint`), so a venv whose base
    interpreter moved, or one that never imported the engine, reads as not ready.

    The ``clone`` key predates the switch from ``git clone`` to a digest-pinned
    tarball and is kept as the wire name the dashboard already reads; what it now
    reports is ``engine_source.is_installed`` — the source marker only a
    sha256-verified extraction can have written. A tree left by an older,
    git-based install has no marker, so it reads as "not installed" and the next
    provision replaces it with a verified one.
    """
    root = paths.engine_root()
    source = engine_source.is_installed(root)
    venv = paths.engine_python().is_file()
    fingerprint = venv_fingerprint(root) if source and venv else None
    verified = fingerprint is not None and fingerprint == setup_state.verified_fingerprint()
    return {
        "ready": source and venv and verified,
        "clone": source,
        "venv": venv,
        "verified": verified,
    }


def run_engine_snippet(
    snippet: str, argv: list[str] | None = None, *, timeout: int = ENGINE_CALL_TIMEOUT
) -> EngineResult | None:
    """Run *snippet* in the engine venv. ``None`` when the engine is not ready.

    BLOCKING — call through ``off_loop``.
    """
    python = paths.engine_python()
    if not python.is_file():
        return None
    return _spawn(
        [str(python), "-c", snippet, *(argv or [])],
        cwd=str(paths.engine_mcp_dir()),
        timeout=timeout,
    )


def engine_tag() -> str:
    """The installed engine's version tag, or ``"unknown"``.

    A cheap file read now, not a ``git describe`` subprocess: the engine arrives
    as a digest-pinned tarball with no ``.git`` at all, and the tag is recorded in
    the source marker that only a sha256-verified extraction writes. So the
    answer stays honest — an unverified or absent tree reports ``"unknown"``
    rather than the tag this code was compiled with — and it keys the icon-pack
    marker exactly as before.
    """
    return engine_source.installed_tag(paths.engine_root())


def user_config_dir() -> Path | None:
    """The engine's user config dir, asked of the engine itself.

    Resolved by the engine rather than re-derived here so this app and the engine
    can never disagree about where user styles/templates live.

    BLOCKING — call through ``off_loop``.
    """
    result = run_engine_snippet(_USER_DIR_SNIPPET)
    if result is None or not result.ok:
        return None
    return Path(result.stdout.strip())


def user_subdir(sub: str) -> Path | None:
    """A named subdirectory of the engine's user config dir (``styles``/``templates``)."""
    base = user_config_dir()
    return (base / sub) if base is not None else None


def _which_within(name: str, directory: str | os.PathLike[str]) -> str | None:
    """*name* resolved INSIDE *directory*, or ``None`` — never from the working dir.

    ``shutil.which(path=…)`` does not bound where it looks. On Windows it inserts the
    process's working directory AHEAD of the given path whenever
    ``_winapi.NeedCurrentDirectoryForExePath`` says to, and that is the default —
    having ``NoDefaultCurrentDirectoryInExePath`` set is the exception, not the rule.
    Measured on CPython 3.12.14, with ``soffice.com`` planted in the working directory
    and ``path=`` an empty directory: with the variable unset the call returns
    ``.\\soffice.COM``, and with it set the same call returns ``None``. So a probe of a
    trusted directory silently answers with whatever the process happens to be standing
    next to, and the answer is RELATIVE — parent ``.`` — which then follows the process.

    Both callers feed the result to something that EXECUTES it: one directly, one by
    appending its parent to the MCP ``PATH``. A hit is therefore accepted only when its
    containing directory really is the one that was asked about. The LEAF is not
    link-resolved, so a managed launcher that is a symlink to a real binary elsewhere
    still counts; only its parent has to match.
    """
    found = shutil.which(name, path=str(directory))
    if not found:
        return None
    parent = os.path.realpath(os.path.dirname(os.path.abspath(found)))
    expected = os.path.realpath(str(directory))
    if os.path.normcase(parent) != os.path.normcase(expected):
        return None
    return os.path.abspath(found)


def _soffice_system_install_path() -> str | None:
    """``soffice`` resolved from its fixed Windows install root, or ``None``.

    Goes through :func:`_which_within` rather than ``shutil.which`` directly, so the
    Windows executable suffixes still come from ``PATHEXT`` and the executable check is
    the one a ``PATH`` lookup applies, while the reachable set stays the two fixed
    roots rather than "the two fixed roots, plus wherever the process is standing".

    Singular rather than keyed by tool name because ``soffice`` is the only optional
    dep with a fixed install root at all — see :data:`_SOFFICE_WINDOWS_DIRS`.
    """
    if not platform_compat.IS_WINDOWS:
        return None
    for directory in _SOFFICE_WINDOWS_DIRS:
        found = _which_within("soffice", directory)
        if found:
            return found
    return None


def soffice_install_dir() -> str | None:
    """The directory holding a system ``soffice`` that a by-name lookup cannot reach.

    The engine runs ``pdftoppm``/``soffice`` by name inside its own
    MCP server process, so a tool whose installer left ``PATH`` alone is invisible
    there even when :func:`optional_dep_path` can point at it.
    On a gateway that renders its own ``PATH`` into the agents' ``{HOST_PATH}``,
    :func:`.provision.host_path` appends what this returns (as that gateway does),
    which is what makes such an install reachable by the process that rasterizes
    slides. A current gateway lists the fixed install roots in ``{HOST_PATH}``
    itself.

    A tool already on ``PATH`` contributes nothing, so the rendered ``PATH`` grows only
    on a host where the difference is what decides whether previews work.

    Singular: ``soffice`` is the only optional dep with a fixed install root, so this
    can only ever name zero or one directory — a list would imply a registry of them
    that does not exist.
    """
    if shutil.which("soffice"):
        return None
    found = _soffice_system_install_path()
    if not found:
        return None
    return os.path.dirname(found) or None


def host_dep_path(name: str) -> str | None:
    """Absolute path to the user's OWN *name*, where the engine's MCP server looks first.

    On a Kiro Crew that says what it renders (App Kit level 18 or later), the
    engine's MCP server runs with that ``{HOST_PATH}`` (:func:`.provision.host_path`)
    ahead of the managed directory, so those directories are searched, in order. The
    gateway adds LibreOffice's fixed Windows install root there when its own
    ``PATH`` misses it.

    On an older Kiro Crew, its own ``PATH`` and then the tool's fixed install root
    (:data:`_SOFFICE_WINDOWS_DIRS`), which is what it renders.

    The app-managed directory is never searched here: see :func:`optional_dep_path`.
    """
    rendered = template_host_path()
    if rendered is not None:
        for directory in [d for d in rendered.split(os.pathsep) if d]:
            found = _which_within(name, directory)
            if found:
                return found
        return None
    found = shutil.which(name)
    if found:
        return found
    return _soffice_system_install_path() if name == "soffice" else None


def optional_dep_path(name: str) -> str | None:
    """Absolute path to *name*, preferring the user's OWN install over the managed one.

    :func:`host_dep_path` first, so a real system LibreOffice/poppler always wins —
    the same precedence Papyrus gives a user's own TeX distribution over the managed
    Tectonic, and the order the engine's MCP server searches its ``PATH`` in. The
    app-managed directory is only a fallback: the ``pdftoppm`` launcher, and the
    ``soffice`` launcher the setup writes for a LibreOffice installed where that
    ``PATH`` cannot see it.

    That order is what keeps ``/deps`` truthful: resolving a system install through
    the managed probe would report LibreOffice as installed BY Kiro Crew, which the UI
    renders as a claim about the host that this app never made.

    Returns ``None`` when the tool is available from no source.
    """
    found = host_dep_path(name)
    if found:
        return found
    # `_which_within` rather than a bare `shutil.which(path=…)`: the managed result is
    # EXECUTED, and on a default Windows host that call would answer with a binary
    # planted in the process's working directory before it ever looked here.
    managed = _which_within(name, paths.preview_tools_bin())
    return managed or None


def missing_optional_deps() -> list[str]:
    """Optional preview binaries available from neither ``PATH`` nor the managed dir."""
    return [name for name in OPTIONAL_DEPS if optional_dep_path(name) is None]


def load_lists() -> dict:
    """Styles + templates + style dirs, straight from the engine's own API.

    Returns the engine's shape (``{"styles", "templates", "stylesDirs"}``);
    ``{}``-shaped empty lists when the engine is not ready.

    BLOCKING — call through ``off_loop``.
    """
    result = run_engine_snippet(
        _LISTS_SNIPPET,
        [
            str(paths.engine_skill_dir() / "references" / "examples" / "styles"),
            str(paths.engine_skill_dir() / "templates"),
        ],
    )
    data = result.json() if result is not None else None
    if isinstance(data, dict):
        return {
            "styles": list(data.get("styles") or []),
            "templates": list(data.get("templates") or []),
            "stylesDirs": [str(d) for d in (data.get("stylesDirs") or [])],
        }
    return {"styles": [], "templates": [], "stylesDirs": []}


def analyze_template(path: Path, description: str) -> dict:
    """Analyze an imported .pptx and persist its metadata via the engine.

    Returns the engine's metadata dict, or just the description when the
    analysis could not run (an un-analyzed template is still usable).

    BLOCKING — call through ``off_loop``.
    """
    result = run_engine_snippet(
        _ANALYZE_SNIPPET, [str(path), description], timeout=ENGINE_ANALYZE_TIMEOUT
    )
    data = result.json() if result is not None else None
    return data if isinstance(data, dict) else {"description": description}


def scan_new_templates() -> list[str]:
    """Analyze any template the engine has no metadata for yet.

    Returns the stems that were newly analyzed. Idempotent: a template already
    in ``state.json`` is skipped, so this is safe to run on every startup.

    BLOCKING — call through ``off_loop``.
    """
    result = run_engine_snippet(
        _SCAN_TEMPLATES_SNIPPET,
        [str(paths.engine_skill_dir() / "templates")],
        timeout=ENGINE_ANALYZE_TIMEOUT,
    )
    data = result.json() if result is not None else None
    return [str(name) for name in data] if isinstance(data, list) else []


def icon_script_path(script: str) -> Path:
    """Path to one of the engine's bundled icon-download scripts."""
    return paths.engine_skill_dir() / "scripts" / script
