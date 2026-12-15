"""PPTX Maker — one-click setup: every install step, in order, resumable.

Setting PPTX Maker up used to be two buttons (the engine, then the icon packs), a
restart, and on most machines a step nobody was told about (``git`` for the
Material icons, ``PATH`` for LibreOffice). ``POST /setup`` now runs all of it:

1. ``preflight`` — this Kiro Crew provides the controls setup needs (the sandboxed
   launch and the verified download), ``uv`` resolves, the sandbox actually starts
   a child (``uv --version``), and the data folder's disk has room;
2. ``engine`` — the digest-pinned engine tree and its ``uv sync --frozen`` venv
   (:func:`.provision.provision_engine`);
3. ``verify`` — inside that venv, import ``sdpm``, ``mcp.server.mcpserver``,
   ``pypdfium2`` and ``PIL`` and build a one-slide sample deck with the engine's
   own builder. "Ready" means THIS passed for THIS venv, not that files exist;
4. ``pdftoppm`` — the managed rasterizer, then a real run of whichever
   ``pdftoppm`` the engine will use, on a sample PDF;
5. ``icons`` — the two icon packs, from pinned, hash-checked archives with no
   ``git`` (:mod:`.icon_packs`);
6. ``soffice`` (optional) — find the user's own LibreOffice wherever its installer
   put it (:mod:`.soffice`), self-test it with ``--headless --version``, and make it
   reachable for the engine. Without one, the step carries the exact install
   command for this host; nothing here installs it.

Each step's outcome is saved to ``<data>/setup-state.json``
(:mod:`.setup_state`) as it happens. A second ``POST /setup`` while one runs is a
no-op; a ``POST /setup`` after a failure re-checks the steps that passed (each
cheaply) and resumes at the one that failed. A failed step keeps its cause — the
child's own output, never just "it failed" — and a hint the setup card shows.

Everything here is BLOCKING and runs on one worker thread (``routes.off_loop``).
"""

from __future__ import annotations

import copy
import logging
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import _host, app_settings, engine, engine_source, icon_packs, paths, preview_tools
from . import provision, soffice
from . import setup_state as ss
from .engine import UTF8_TEXT

logger = logging.getLogger("kirocrew.app.pptx-maker")

# ── hints ───────────────────────────────────────────────────────────────────
#
# What the card tells the user to do about a failed step. A code, not prose: the
# card holds the words in all twelve locales. A `command` or `url` rides along
# where the hint names one.
HINT_UPDATE = "update_kirocrew"
HINT_SANDBOX = "sandbox"
HINT_DISK = "disk"
HINT_NETWORK = "network"
HINT_UV = "uv_missing"
HINT_RETRY = "retry"
HINT_REBUILD = "rebuild"
HINT_IN_USE = "in_use"
HINT_SOFFICE_BROKEN = "soffice_broken"
HINT_LONG_PATH = "long_path"

#: How an administrator lets Windows programs use paths past 260 characters. The
#: setting is read when a program starts, so Kiro Crew is restarted after it.
LONG_PATHS_COMMAND = (
    'reg add "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem" '
    "/v LongPathsEnabled /t REG_DWORD /d 1 /f"
)

#: Free space the first install needs on the data folder's disk: the engine venv,
#: the icon packs and their archives, with room to spare. A re-run needs far less.
FIRST_INSTALL_BYTES = 1 << 30
RERUN_BYTES = 256 << 20

#: Bounds on the setup's own children.
PROBE_TIMEOUT = 60
VERIFY_TIMEOUT = 300
PDFTOPPM_TIMEOUT = 120
SOFFICE_TIMEOUT = 120

#: Shown for a step a previous gateway process left "running": it was cut off.
INTERRUPTED = "the setup was interrupted (Kiro Crew stopped while this step ran)"

#: The tail of a child's output kept in a failed step's error.
_OUTPUT_TAIL_CHARS = 1500

#: The sample the verify step builds and the pdftoppm step rasterizes.
_SAMPLE_DIRNAME = "setup-check"

# Fixed source: the imports the engine's MCP server needs, then a one-slide deck
# through the engine's own `generate`, then a one-page PDF for the pdftoppm test.
# The only inputs are two paths this module derives.
_VERIFY_SNIPPET = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "work, template = Path(sys.argv[1]), Path(sys.argv[2])\n"
    "import sdpm, sdpm.api\n"
    "from mcp.server.mcpserver import MCPServer\n"
    "import pypdfium2 as pdfium\n"
    "import PIL\n"
    "deck = work / 'sample.json'\n"
    "deck.write_text(json.dumps({\n"
    "    'template': str(template),\n"
    "    'fonts': {'fullwidth': 'Arial', 'halfwidth': 'Arial'},\n"
    "    'defaultTextColor': '#333333',\n"
    "    'slides': [{'layout': 'Title Slide', 'placeholders': {'0': 'PPTX Maker'}}],\n"
    "}), encoding='utf-8')\n"
    "result = sdpm.api.generate(deck, work / 'sample.pptx')\n"
    "pdf = pdfium.PdfDocument.new()\n"
    "pdf.new_page(960, 540)\n"
    "pdf.save(str(work / 'sample.pdf'))\n"
    "pdf.close()\n"
    "print(json.dumps({'slides': result.get('slide_count'), 'pil': PIL.__version__}))\n"
)

# The one-page PDF alone, for a pdftoppm run after a verify step that was skipped.
_SAMPLE_PDF_SNIPPET = (
    "import sys\n"
    "import pypdfium2 as pdfium\n"
    "pdf = pdfium.PdfDocument.new()\n"
    "pdf.new_page(960, 540)\n"
    "pdf.save(sys.argv[1])\n"
    "pdf.close()\n"
)


@dataclass
class StepOutcome:
    """One step's result: its state, the cause of a failure and what to do about it."""

    state: str
    error: str = ""
    hint: dict[str, str] | None = None
    log: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


def _done(log: list[str] | str = "", **detail: Any) -> StepOutcome:
    text = "\n".join(log) if isinstance(log, list) else log
    return StepOutcome(ss.DONE, log=text, detail=detail)


def _failed(error: str, code: str, log: list[str] | str = "", **hint: str) -> StepOutcome:
    text = "\n".join(log) if isinstance(log, list) else log
    return StepOutcome(ss.ERROR, error=error, hint={"code": code, **hint}, log=text)


def _tail(text: str) -> str:
    text = (text or "").strip()
    return text[-_OUTPUT_TAIL_CHARS:] if text else "it printed nothing"


def _sample_dir() -> Path:
    return paths.app_root() / "vendor" / _SAMPLE_DIRNAME


def _run_tool(argv: list[str], *, timeout: int) -> tuple[int, str]:
    """Run *argv* in the sandbox (strict, scrubbed env): ``(exit code, output)``.

    Raises ``_host.SandboxUnavailableError`` when the gateway refuses the spawn; a
    child that cannot start or times out is a failed run with that cause.
    """
    try:
        proc = _host.run_sandboxed(  # noqa: S603 - fixed argv, paths this module derives
            argv,
            mode="strict",
            strip_python_env=True,
            capture_output=True,
            **UTF8_TEXT,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 1, f"{Path(argv[0]).name} did not finish within {timeout}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"{Path(argv[0]).name} could not be run: {exc}"
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


#: How Windows words a file another program holds open.
_IN_USE_MARKERS = (
    "winerror 5]",
    "winerror 32]",
    "being used by another process",
    "access is denied",
)


#: How Windows words a path past its default 260-character limit.
_LONG_PATH_MARKERS = ("winerror 206]", "filename or extension is too long")


def _classify(error: str) -> dict[str, str]:
    """The hint for a failed engine or icon step, read from its cause."""
    lowered = error.lower()
    if any(marker in lowered for marker in _LONG_PATH_MARKERS):
        return {"code": HINT_LONG_PATH, "command": LONG_PATHS_COMMAND}
    if any(marker in lowered for marker in _IN_USE_MARKERS):
        return {"code": HINT_IN_USE}
    return {"code": _network_or_retry(error)}


def _network_or_retry(error: str) -> str:
    """``network`` for a cause that reads like a download that never arrived."""
    lowered = error.lower()
    markers = (
        "download",
        "refusing the engine archive",
        "failed to fetch",
        "connect",
        "timed out",
        "dns",
        "network",
        "name resolution",
    )
    return HINT_NETWORK if any(m in lowered for m in markers) else HINT_RETRY


# ── steps ───────────────────────────────────────────────────────────────────


def _step_preflight(state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    del state, force_icons
    log: list[str] = []
    ctx = _host.bound()
    if not callable(getattr(ctx, "verified_download", None)):
        return _failed(_host.NO_VERIFIED_DOWNLOAD, HINT_UPDATE)
    if not callable(_host._backend_sdk_attr("run_sandboxed", _host.BACKEND_SDK_LEVEL)):
        return _failed(_host.NO_HOST_SANDBOX, HINT_UPDATE)
    uv_bin = provision.resolve_uv()
    if uv_bin is None:
        return _failed(provision.UV_MISSING, HINT_UV)
    root = paths.app_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(root).free
    except OSError as exc:
        return _failed(f"the app's data folder {root} cannot be used: {exc}", HINT_RETRY)
    need = RERUN_BYTES if engine_source.is_installed(paths.engine_root()) else FIRST_INSTALL_BYTES
    log.append(f"free space for {root}: {free // (1 << 20)} MB")
    if free < need:
        return _failed(
            f"only {free // (1 << 20)} MB is free on the disk holding {root}; "
            f"setting up needs about {need // (1 << 20)} MB",
            HINT_DISK,
            log,
            need=f"{need // (1 << 20)} MB",
        )
    code, out = _run_tool([uv_bin, "--version"], timeout=PROBE_TIMEOUT)
    if code != 0:
        return _failed(
            f"a sandboxed test run of uv failed (exit {code}): {_tail(out)}", HINT_SANDBOX, log
        )
    log.append(f"sandboxed test run: {out.splitlines()[0] if out else 'ok'}")
    return _done(log)


def _engine_still_done(state: dict[str, Any]) -> bool:
    record = state["steps"]["engine"]
    root = paths.engine_root()
    return (
        record["state"] == ss.DONE
        and not record["detail"].get("rebuild")
        and engine_source.is_installed(root)
        and engine.venv_fingerprint(root) is not None
    )


def _step_engine(state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    del force_icons
    rebuild = bool(state["steps"]["engine"]["detail"].get("rebuild"))
    outcome = provision.provision_engine(rebuild_venv=rebuild)
    if outcome.ok:
        return _done(outcome.log, tag=outcome.engine_tag)
    error = outcome.error or "the engine could not be installed"
    hint = {"code": HINT_UV} if error.startswith("`uv` could not be found") else _classify(error)
    result = StepOutcome(ss.ERROR, error=error, hint=hint, log=outcome.log)
    result.detail = {"rebuild": rebuild}
    return result


def _verify_still_done(state: dict[str, Any]) -> bool:
    fingerprint = engine.venv_fingerprint(paths.engine_root())
    return (
        state["steps"]["verify"]["state"] == ss.DONE
        and fingerprint is not None
        and state.get("verified", {}).get("fingerprint") == fingerprint
    )


def _step_verify(state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    del force_icons
    root = paths.engine_root()
    template = paths.engine_skill_dir() / "templates" / "blank-light.pptx"
    if not paths.engine_python().is_file() or not template.is_file():
        return _failed("the engine is not installed", HINT_RETRY)
    work = _sample_dir()
    if not _host.rmtree_force(work):
        return _failed(f"cannot clear {work}", HINT_RETRY)
    try:
        work.mkdir(parents=True)
    except OSError as exc:
        return _failed(f"cannot create {work}: {exc}", HINT_RETRY)
    result = engine.run_engine_snippet(
        _VERIFY_SNIPPET, [str(work), str(template)], timeout=VERIFY_TIMEOUT
    )
    if result is None:
        return _failed("the engine is not installed", HINT_RETRY)
    output = (result.stderr or "") + (result.stdout or "")
    sample = work / "sample.pptx"
    pdf = work / "sample.pdf"
    built = (
        result.returncode == 0
        and _starts_with(sample, b"PK\x03\x04")
        and _starts_with(pdf, b"%PDF")
    )
    if not built:
        # The venv is the likeliest cause (a missing wheel, a moved base interpreter),
        # so the next run rebuilds it before verifying again.
        state["steps"]["engine"]["detail"]["rebuild"] = True
        return _failed(
            f"the engine could not build a sample deck (exit {result.returncode}): "
            f"{_tail(output)}",
            HINT_REBUILD,
        )
    fingerprint = engine.venv_fingerprint(root)
    if fingerprint is None:
        state["steps"]["engine"]["detail"]["rebuild"] = True
        return _failed("the engine environment changed while it was being checked", HINT_RETRY)
    state["verified"] = {"fingerprint": fingerprint, "at": time.time()}
    return _done(f"built a one-slide sample deck: {result.stdout.strip()}")


def _starts_with(path: Path, magic: bytes) -> bool:
    try:
        with open(path, "rb") as handle:
            return handle.read(len(magic)) == magic
    except OSError:
        return False


def _pdftoppm_still_done(state: dict[str, Any]) -> bool:
    if state["steps"]["pdftoppm"]["state"] != ss.DONE:
        return False
    tool = engine.optional_dep_path("pdftoppm")
    if tool is None:
        return False
    managed = str(paths.preview_tools_bin())
    # A managed launcher must also still name the CURRENT engine interpreter: an
    # engine update can move the venv, and a launcher from before it is executable
    # but runs nothing.
    return not tool.startswith(managed) or (
        preview_tools.pdftoppm_installed() and preview_tools.pdftoppm_current()
    )


def _step_pdftoppm(state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    del state, force_icons
    log: list[str] = []
    installed, message = preview_tools.install_pdftoppm()
    log.append(message)
    # A poppler the host already has serves the engine too, so a launcher that
    # cannot be built (no pip in this Kiro Crew, an interpreter path past 260
    # bytes) fails the step only when there is no other pdftoppm to test.
    tool = engine.optional_dep_path("pdftoppm")
    if tool is None:
        cause = message if not installed else "no pdftoppm can be found after installing it"
        return _failed(f"the managed pdftoppm could not be installed: {cause}", HINT_RETRY, log)
    work = _sample_dir()
    pdf = work / "sample.pdf"
    if not _starts_with(pdf, b"%PDF"):
        try:
            work.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _failed(f"cannot create {work}: {exc}", HINT_RETRY, log)
        made = engine.run_engine_snippet(_SAMPLE_PDF_SNIPPET, [str(pdf)], timeout=PROBE_TIMEOUT)
        if made is None or made.returncode != 0 or not _starts_with(pdf, b"%PDF"):
            detail = _tail((made.stderr if made else "") or "")
            return _failed(f"the sample PDF could not be written: {detail}", HINT_RETRY, log)
    prefix = work / "page"
    for old in work.glob("page-*.png"):
        old.unlink(missing_ok=True)
    code, out = _run_tool(
        [tool, "-png", "-scale-to", "64", str(pdf), str(prefix)], timeout=PDFTOPPM_TIMEOUT
    )
    if code != 0 or not any(work.glob("page-*.png")):
        return _failed(
            f"pdftoppm at {tool} could not render the sample (exit {code}): {_tail(out)}",
            HINT_RETRY,
            log,
        )
    log.append(f"pdftoppm at {tool} rendered the sample")
    return _done(log, path=tool)


def _icons_still_done(state: dict[str, Any], *, force_icons: bool) -> bool:
    record = state["steps"]["icons"]
    target = record["detail"].get("target")
    if force_icons or record["state"] != ss.DONE or not isinstance(target, str) or not target:
        return False
    done = icon_packs.provisioned(Path(target), engine.engine_tag())
    return all(done.get(source) for source in icon_packs.SOURCES)


def _step_icons(state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    log: list[str] = []
    record = state["steps"]["icons"]

    def progress(per_source: dict[str, str]) -> None:
        record["detail"] = {**record["detail"], "perSource": per_source}
        record["log"] = "\n".join(log)
        _publish(state)

    outcome = icon_packs.install(force=force_icons, log=log, on_progress=progress)
    target = outcome.target
    detail = {"perSource": outcome.per_source, "target": str(target) if target else ""}
    if outcome.ok:
        return _done(log, **detail)
    hint = {"code": HINT_IN_USE} if outcome.in_use else _classify(outcome.error)
    error = outcome.error or "the icon packs could not be installed"
    result = StepOutcome(ss.ERROR, error=error, hint=hint, log="\n".join(log))
    result.detail = detail
    return result


def _soffice_self_test(found: soffice.Found, known: dict[str, Any]) -> tuple[str, str]:
    """``(version, "")`` when *found* starts, else ``("", cause)``.

    A copy that already passed keeps its detail (a failed check records no
    version), so the same copy is not started again on every Re-check.
    """
    if known.get("path") == found.path and known.get("version"):
        return str(known["version"]), ""
    code, out = _run_tool([found.path, "--headless", "--version"], timeout=SOFFICE_TIMEOUT)
    if code != 0 or "libreoffice" not in out.lower():
        return "", f"LibreOffice at {found.path} did not start (exit {code}): {_tail(out)}"
    return out.splitlines()[0].strip(), ""


def _step_soffice(state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    del force_icons
    candidates = soffice.candidates(app_settings.soffice_path())
    if not candidates:
        preview_tools.remove_soffice_launcher()
        hint = preview_tools.soffice_hint_for_host()
        return StepOutcome(
            ss.MISSING,
            error="LibreOffice is not installed, so slide previews are not drawn",
            hint=hint,
        )
    known = state["steps"]["soffice"]["detail"]
    log: list[str] = []
    causes: list[str] = []
    for found in candidates:
        log.append(f"found LibreOffice at {found.path}")
        version, cause = _soffice_self_test(found, known)
        if cause:
            causes.append(cause)
            log.append(cause)
            if found.source == soffice.SOURCE_PATH:
                # The engine runs a `soffice` on its PATH before the managed one, so
                # no other copy can stand in for this one: it has to be fixed.
                break
            continue
        log.append(version)
        if found.source == soffice.SOURCE_PATH:
            preview_tools.remove_soffice_launcher()
        else:
            linked, message = preview_tools.write_soffice_launcher(found.path)
            log.append(message)
            if not linked:
                return _failed(
                    f"LibreOffice could not be linked for the engine: {message}", HINT_RETRY, log
                )
        return _done(log, path=found.path, source=found.source, version=version)
    first = candidates[0]
    return StepOutcome(
        ss.ERROR,
        error="\n".join(causes),
        hint={"code": HINT_SOFFICE_BROKEN},
        log="\n".join(log),
        detail={"path": first.path, "source": first.source},
    )


_StepFn = Callable[..., StepOutcome]

#: Each step, with the cheap check that lets a re-run skip it.
_STEPS: dict[str, tuple[_StepFn, Callable[..., bool]]] = {
    "preflight": (_step_preflight, lambda state, **_: False),
    "engine": (_step_engine, lambda state, **_: _engine_still_done(state)),
    "verify": (_step_verify, lambda state, **_: _verify_still_done(state)),
    "pdftoppm": (_step_pdftoppm, lambda state, **_: _pdftoppm_still_done(state)),
    "icons": (_step_icons, _icons_still_done),
    "soffice": (_step_soffice, lambda state, **_: False),
}


# ── the runner ──────────────────────────────────────────────────────────────

_lock = threading.Lock()
_running = False
_current: str | None = None
#: The state the last run wrote, kept in memory after it ends, so a status read sees
#: progress at once and still sees each step's real cause when the file could not be
#: saved (a full disk). Cleared when the next run starts; a new gateway reads the file.
_live: dict[str, Any] | None = None


def _publish(state: dict[str, Any]) -> None:
    """Make *state* what readers see, and save it."""
    global _live
    with _lock:
        _live = copy.deepcopy(state)
    ss.save(state)


def is_running() -> bool:
    with _lock:
        return _running


def try_start() -> bool:
    """Claim the one run. ``False`` when a run is already going (``POST /setup`` is idempotent)."""
    global _running, _current, _live
    with _lock:
        if _running:
            return False
        _running = True
        _current = None
        _live = None
        return True


def run(*, force_icons: bool = False) -> None:
    """Run every step that is not already done, in order. Call after :func:`try_start`.

    BLOCKING, on a worker thread. Never raises: every failure is a step's error.
    """
    global _running, _current
    try:
        _run_steps(force_icons=force_icons)
    except Exception as exc:  # noqa: BLE001 - a background run must not vanish silently
        logger.warning("pptx-maker: setup failed: %s", exc, exc_info=True)
        _host.audit("setup", "failed", error=str(exc))
    finally:
        # `_live` stays: it is this run's last state, and the file may lack it.
        with _lock:
            _running = False
            _current = None


def _run_steps(*, force_icons: bool) -> None:
    global _current
    state = ss.load()
    for record in state["steps"].values():
        if record["state"] == ss.RUNNING:
            record.update(state=ss.ERROR, error=INTERRUPTED, hint={"code": HINT_RETRY})
    failed = ""
    for step in ss.STEPS:
        fn, still_done = _STEPS[step]
        record = state["steps"][step]
        if still_done(state, force_icons=force_icons):
            continue
        with _lock:
            _current = step
        record.update(state=ss.RUNNING, error="", hint=None, log="")
        record["startedAt"] = time.time()
        record["finishedAt"] = 0.0
        _publish(state)
        outcome = _call_step(fn, state, force_icons=force_icons)
        record.update(
            state=outcome.state,
            error=outcome.error,
            hint=outcome.hint,
            log=outcome.log,
            finishedAt=time.time(),
        )
        record["detail"] = outcome.detail
        _publish(state)
        if outcome.state == ss.ERROR:
            _host.audit("setup", "failed", resources=step, error=outcome.error)
            logger.warning("pptx-maker: setup step %s failed: %s", step, outcome.error[-1000:])
            if step not in ss.OPTIONAL_STEPS:
                failed = step
                break
    if not failed:
        _host.audit("setup", "ok", resources="ready")


def _call_step(fn: _StepFn, state: dict[str, Any], *, force_icons: bool) -> StepOutcome:
    """Run one step, turning a refusal or a crash into that step's error."""
    try:
        return fn(state, force_icons=force_icons)
    except _host.SandboxUnavailableError as exc:
        cause = str(exc) or exc.kind
        return _failed(
            f"Kiro Crew could not start a sandboxed process ({exc.kind}): {cause}", HINT_SANDBOX
        )
    except Exception as exc:  # noqa: BLE001 - reported as the step's cause
        logger.warning("pptx-maker: setup step raised", exc_info=True)
        return _failed(f"{type(exc).__name__}: {exc}", HINT_RETRY)


# ── status ──────────────────────────────────────────────────────────────────


def current_state() -> tuple[dict[str, Any], bool, str | None]:
    """``(state, running, current step)``: the live run's state, else the saved one."""
    with _lock:
        running, current = _running, _current
        live = copy.deepcopy(_live) if _live is not None else None
    return (live if live is not None else ss.load()), running, current


def step_view(state: dict[str, Any], running: bool, step: str) -> dict[str, Any]:
    """One step as the card shows it. A step a dead run left "running" reads as interrupted."""
    record = state["steps"][step]
    status, error, hint = record["state"], record["error"], record["hint"]
    if status == ss.RUNNING and not running:
        status, error, hint = ss.ERROR, INTERRUPTED, {"code": HINT_RETRY}
    started, finished = record["startedAt"], record["finishedAt"]
    end = time.time() if status == ss.RUNNING else (finished or started)
    return {
        "id": step,
        "state": status,
        "optional": step in ss.OPTIONAL_STEPS,
        "error": _host.redact(error)[-ss.ERROR_TAIL_CHARS :] if error else "",
        "hint": hint,
        "elapsed": max(0, int(end - started)) if started else 0,
        "log": _host.redact(record["log"])[-ss.LOG_TAIL_CHARS :] if record["log"] else "",
        "detail": record["detail"],
    }


def snapshot() -> dict[str, Any]:
    """``GET /setup``: every step, and whether PPTX Maker is ready to make decks.

    ``ready`` needs every required step passed AND still true now: the engine
    verified on this venv (:func:`.engine.engine_status`) and the icon packs on disk
    for this engine version. Filesystem reads only. BLOCKING.
    """
    state, running, current = current_state()
    steps = [step_view(state, running, step) for step in ss.STEPS]
    required = all(s["state"] == ss.DONE for s in steps if not s["optional"])
    ready = (
        required
        and not running
        and engine.engine_status()["ready"]
        and _icons_still_done(state, force_icons=False)
    )
    return {
        "ready": ready,
        "running": running,
        "current": current,
        "engineTag": engine_source.ENGINE_TAG,
        "steps": steps,
    }
