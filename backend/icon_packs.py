"""PPTX Maker — the engine's two icon packs, with no ``git`` and nothing unpinned.

The engine refuses to compose a slide without its icon packs, and its own two
download scripts each had a gap that made a first install fail on a stock machine:

* the AWS installer fetches the AWS Architecture Icons zip with a plain
  ``urlopen`` and checks nothing about what arrived;
* the Material installer runs ``git clone`` on the unpinned ``main``
  branch of ``marella/material-symbols``, so it fails outright on a machine with
  no ``git`` (a fresh Windows or Amazon Linux host) and installs whatever that
  branch holds today everywhere else.

So the archive each script would have fetched is put in the app's data directory
here instead, pinned by its sha256 and exact size:

* the Material Symbols archive ships inside this app's own tree
  (``bundled/material-symbols/``, Apache-2.0, with its LICENSE and NOTICE), so the
  Material pack needs no network at all: it works offline and on a host that blocks
  the public npm registry;
* the AWS Architecture Icons zip comes through the gateway's verified download
  (``ctx.verified_download``: https only, a same-host redirect only, nothing visible
  until the exact size and sha256 match), from AWS's own host. The zip carries no
  license, and AWS offers the set for drawing architecture diagrams with no grant to
  redistribute it, so it is not bundled.

Then the engine's OWN installer (``sdpm.knowledge.assets.download``, reached
through the per-source script that wraps it) builds the pack from that local file,
inside the engine venv and the gateway's sandbox, through a fixed snippet that
replaces only the installer's one network step. The manifest the engine reads is
therefore exactly what its installer writes; only where the bytes come from changed.

The engine's MCP server would also start this installer on its own, unpinned, in
the background when no pack is installed; the agent templates turn that off
(``SDPM_AUTO_INSTALL_ASSETS=0``), so the packs come only from here, as before.

The finished pack is moved into the engine's user config dir (which survives an
app update, unlike the engine tree) by :func:`relocate_pack`, which never removes
the previous pack before the new one is in place (core issue #42577).

Everything here is BLOCKING (a download, a sandboxed child, file copies and moves):
it runs on the setup runner's worker thread, never on the event loop.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import _host, engine, paths

logger = logging.getLogger("kirocrew.app.pptx-maker")


#: This app's own tree, where a bundled archive ships.
APP_TREE = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class IconArchive:
    """One pinned icon archive: where its bytes come from, and the bytes accepted."""

    sha256: str
    size: int
    #: Its name in the app's data directory, where the engine's script reads it.
    filename: str
    #: Where the verified download fetches it, for an archive that is not bundled.
    url: str | None = None
    #: Its path inside this app's tree, for an archive that ships with the app.
    bundled: str | None = None


#: The archive each engine script names, pinned by digest and exact length.
#:
#: ``aws``: the URL the engine's installer itself names at the pinned engine commit
#: (``ASSET_PACKAGE_URL`` in ``sdpm/sdpm/knowledge/assets/download.py``). Its path carries the content hash AWS's asset store gave it, and the
#: bytes were measured twice, a day apart, with the same digest::
#:
#:     curl -sf -o icons.zip "$URL" && sha256sum icons.zip && wc -c < icons.zip
#:
#: ``material``: bundled. It is the published ``@material-symbols/svg-400`` 0.49.0
#: archive of the same repository's ``svg/400`` tree (Apache-2.0, by the repository's
#: own author), kept byte for byte. Its ``outlined/`` folder is the
#: ``svg/400/outlined`` folder the engine's installer clones, without needing ``git``.
#: The digest was measured the same way, and the publisher's own ``sha512``
#: integrity for that version matched the bytes. Shipping it means no package
#: registry is ever asked, so no registry configuration or credential is read either.
ARCHIVES: dict[str, IconArchive] = {
    "aws": IconArchive(
        url=(
            "https://d1.awsstatic.com/onedam/marketing-channels/website/aws/en_US/"
            "architecture/approved/architecture-icons/"
            "Icon-package_01302026.31b40d126ed27079b708594940ad577a86150582.zip"
        ),
        sha256="9a2e0ae9ba10b785cfb080913ecf66eee293d614b4556723d5640f36cd5e08df",
        size=13_955_462,
        filename="aws-architecture-icons.zip",
    ),
    "material": IconArchive(
        sha256="6ff7b8727baecc57c5e0f83e969d440e8fe5dde82ac279b02c98d6c45e67d113",
        size=1_939_520,
        filename="material-symbols-svg-400-0.49.0.tgz",
        bundled="bundled/material-symbols/material-symbols-svg-400-0.49.0.tgz",
    ),
}

#: Building a pack is local work over a few thousand small files.
BUILD_TIMEOUT = 300

#: Escape hatch for tests and CI, as for the engine archive: never reach the network.
SKIP_DOWNLOAD_ENV = "KIROCREW_PPTX_SKIP_ENGINE_DOWNLOAD"

# The engine's own installer, run with its one network step replaced by the verified
# local archive. Fixed source; the only inputs are three paths this module derives.
#
# Since v0.21 each per-source script (`sdpm/scripts/download_*_icons.py`) is a thin
# wrapper: it puts the engine's package root on `sys.path` and hands over to
# `sdpm.knowledge.assets.download`, which holds the installer itself. The wrapper is
# imported first, so `sdpm` resolves to the engine tree the script belongs to, and the
# stand-in is then set on the installer's module, where the network call is made.
# `install_assets([source], dest=base)` writes the pack to `base/<source>`, which is
# *out* (`build_root()/<source>`).
#
# `urlopen(url).read()` is the whole of the AWS download, so a stand-in that returns
# the archive's bytes leaves every other line of the installer as published.
_AWS_SNIPPET = (
    "import io, sys\n"
    "from pathlib import Path\n"
    "scripts, archive, out = (Path(a) for a in sys.argv[1:4])\n"
    "sys.path.insert(0, str(scripts))\n"
    "import download_aws_icons\n"
    "import sdpm.knowledge.assets.download as script\n"
    "script.urlopen = lambda _url: io.BytesIO(archive.read_bytes())\n"
    "script.install_assets(['aws'], dest=out.parent)\n"
)

# The Material installer's network step is two `git` calls: a sparse clone into a temp
# dir, then `sparse-checkout set svg/400/outlined`. The stand-in answers the clone by
# writing that folder from the verified Material archive (its `package/outlined/*.svg`
# members, each name and size checked, nothing else extracted) and refuses any other
# command, so the installer then reads the same folder it would have cloned.
_MATERIAL_SNIPPET = (
    "import re, sys, tarfile, types\n"
    "from pathlib import Path\n"
    "scripts, archive, out = (Path(a) for a in sys.argv[1:4])\n"
    "sys.path.insert(0, str(scripts))\n"
    "import download_material_icons\n"
    "import sdpm.knowledge.assets.download as script\n"
    "NAME = re.compile(r'[a-z0-9_]+(?:-fill)?[.]svg')\n"
    "LIMIT = 1 << 20\n"
    "def run(argv, **_kwargs):\n"
    "    if argv[:2] == ['git', 'clone']:\n"
    "        folder = Path(argv[-1]) / script.MATERIAL_SVG_SUBDIR\n"
    "        folder.mkdir(parents=True)\n"
    "        with tarfile.open(archive, 'r:gz') as tar:\n"
    "            for member in tar:\n"
    "                parts = member.name.split('/')\n"
    "                if (len(parts) == 3 and parts[:2] == ['package', 'outlined']\n"
    "                        and member.isreg() and member.size <= LIMIT\n"
    "                        and NAME.fullmatch(parts[2])):\n"
    "                    (folder / parts[2]).write_bytes(tar.extractfile(member).read())\n"
    "        return None\n"
    "    if argv[:2] == ['git', 'sparse-checkout']:\n"
    "        return None\n"
    "    raise RuntimeError('the icon build ran an unexpected command')\n"
    "script.subprocess = types.SimpleNamespace(run=run)\n"
    "script.install_assets(['material'], dest=out.parent)\n"
)

_SNIPPETS: dict[str, str] = {"aws": _AWS_SNIPPET, "material": _MATERIAL_SNIPPET}

#: The sources, in the order they are installed: the engine's own list.
SOURCES: tuple[str, ...] = tuple(source for source, _ in engine.ICON_SOURCES)

#: The tail of a failed build's output kept in its error, which is what the user reads.
_ERROR_TAIL_CHARS = 1500


class PackInUse(OSError):
    """The previous pack could not be moved aside: another program holds a file in it."""


def archive_dir() -> Path:
    """Where the verified archives are kept, inside the app's data directory.

    Kept after a pack is built, so a re-run or a re-build after an engine update needs
    no second download or copy; each use re-checks the file's digest first. A bundled
    archive is copied here too, so the sandboxed build reads only the data directory.
    """
    return paths.app_root() / "vendor" / "icon-sources"


def build_root() -> Path:
    """Where the engine's scripts write a pack before it is moved into place."""
    return paths.app_root() / "vendor" / "icon-build"


def _matches(path: Path, archive: IconArchive) -> bool:
    """Whether *path* is exactly the pinned archive: its length, then its sha256."""
    try:
        if not path.is_file() or path.stat().st_size != archive.size:
            return False
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == archive.sha256


def fetch_archive(source: str, log: list[str]) -> tuple[Path | None, str]:
    """The verified archive for *source* in the data directory: ``(path, error)``.

    A bundled archive is copied from this app's own tree, with no network. Any other
    is fetched through the verified download when it is not already in place.
    """
    archive = ARCHIVES[source]
    folder = archive_dir()
    dest = folder / archive.filename
    if _matches(dest, archive):
        log.append(f"[{source}] using the verified archive already in place")
        return dest, ""
    if archive.bundled is None and os.environ.get(SKIP_DOWNLOAD_ENV) == "1":
        return None, f"{SKIP_DOWNLOAD_ENV}=1 — the {source} icon download was skipped"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # A partial or stale file at the name would only be refused again; the
        # verified download installs over nothing it did not write itself.
        dest.unlink(missing_ok=True)
    except OSError as exc:
        return None, f"cannot prepare {folder}: {exc}"
    # A copy an interrupted run left half written is never read; clear it.
    for stale in folder.glob(f"{archive.filename}.*.part"):
        with contextlib.suppress(OSError):
            stale.unlink()
    if archive.bundled is not None:
        return _copy_bundled(source, archive, dest, log)
    log.append(f"[{source}] downloading {archive.size // 1024} KB…")
    ok, error = _host.verified_download(
        dest, archive.url or "", sha256=archive.sha256, size=archive.size
    )
    if not ok:
        return None, f"the {source} icon download was refused: {error}"
    return dest, ""


def _copy_bundled(
    source: str, archive: IconArchive, dest: Path, log: list[str]
) -> tuple[Path | None, str]:
    """Copy the archive shipped in this app's tree to *dest*, checked before and after."""
    shipped = APP_TREE / (archive.bundled or "")
    if not _matches(shipped, archive):
        return None, (
            f"the {source} icon archive that ships with PPTX Maker is missing or damaged "
            f"at {shipped}: it must be {archive.size} bytes with sha256 {archive.sha256}. "
            "Update or reinstall PPTX Maker"
        )
    staged = dest.with_name(f"{dest.name}.{os.urandom(4).hex()}.part")
    try:
        shutil.copyfile(shipped, staged)
        copied = _matches(staged, archive)
        if copied:
            _host.replace_with_retry(staged, dest)
    except OSError as exc:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)
        return None, f"cannot copy the {source} icon archive into {dest.parent}: {exc}"
    if not copied:
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)
        return None, (
            f"the copy of the {source} icon archive in {dest.parent} does not match the one "
            "that ships with PPTX Maker"
        )
    log.append(f"[{source}] using the copy that ships with PPTX Maker")
    return dest, ""


def build_pack(source: str, archive: Path) -> tuple[Path | None, str]:
    """Run the engine's own script for *source* over *archive*: ``(pack dir, error)``.

    Through the engine venv and the gateway's sandbox (``engine.run_engine_snippet``,
    strict mode). A failure keeps the child's own output in the error: the cause of a
    failed icon build is what a user needs, and dropping it is the #38864 defect.
    Raises ``_host.SandboxUnavailableError`` when the gateway refuses the spawn.
    """
    script_dir = engine.icon_script_path(dict(engine.ICON_SOURCES)[source]).parent
    out = build_root() / source
    if not _host.rmtree_force(out):
        return None, f"cannot clear the previous build at {out}"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"cannot create {out.parent}: {exc}"
    result = engine.run_engine_snippet(
        _SNIPPETS[source], [str(script_dir), str(archive), str(out)], timeout=BUILD_TIMEOUT
    )
    if result is None:
        return None, "the presentation engine is not installed"
    if result.returncode != 0:
        output = (result.stderr or result.stdout or "").strip()
        tail = output[-_ERROR_TAIL_CHARS:] if output else "it printed nothing"
        return None, f"the {source} icon build failed (exit {result.returncode}): {tail}"
    if not (out / "manifest.json").is_file():
        return None, f"the {source} icon build wrote no manifest.json"
    return out, ""


# ── the installed packs ─────────────────────────────────────────────────────


def target_dir() -> Path | None:
    """The engine's ``<user config dir>/assets``, asked of the engine; ``None`` when not ready."""
    base = engine.user_config_dir()
    return (base / "assets") if base is not None else None


def _marker_path(target: Path) -> Path:
    return target / engine.ICON_MARKER_FILENAME


def provisioned(target: Path, tag: str) -> dict[str, bool]:
    """Which packs are installed for engine version *tag*.

    Keyed on the engine tag so an engine upgrade re-provisions (icon sets ship with
    the engine version), and gated on the pack's manifest actually existing so a
    marker left behind by an interrupted run does not read as done.
    """
    try:
        marker = json.loads(_marker_path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(marker, dict) or marker.get("tag") != tag:
        return {}
    sources = marker.get("sources")
    if not isinstance(sources, dict):
        return {}
    return {
        source: True
        for source in SOURCES
        if sources.get(source) and (target / source / "manifest.json").is_file()
    }


def write_marker(target: Path, tag: str, installed: dict[str, bool]) -> str:
    """Record which packs are installed for *tag*: ``""``, or why it could not be written.

    The marker is what tells a later run, and "ready", that a pack is in place, so a
    pack whose marker could not be written does not count as installed.
    """
    try:
        _host.atomic_write(
            _marker_path(target),
            json.dumps(
                {"tag": tag, "sources": {s: bool(installed.get(s)) for s in SOURCES}}, indent=2
            )
            + "\n",
        )
    except OSError as exc:
        logger.debug("pptx-maker: icon marker write failed: %s", exc)
        return f"cannot record the installed icon packs in {_marker_path(target)}: {exc}"
    return ""


def _leftovers(destination: Path) -> list[Path]:
    """``<name>.new`` / ``<name>.old.*`` siblings an interrupted relocation left."""
    try:
        return [
            p
            for p in destination.parent.iterdir()
            if p.name == f"{destination.name}.new" or p.name.startswith(f"{destination.name}.old.")
        ]
    except OSError:
        return []


def relocate_pack(generated: Path, destination: Path) -> None:
    """Put the pack at *generated* in place at *destination*, replacing the previous one.

    The previous pack is never removed before the new one is in place, because on
    Windows a file another program holds open (an image viewer, an antivirus scan,
    the search indexer) makes a bare ``rmtree`` fail partway and leave a pack with
    missing icons (core issue #42577). So:

    1. the new pack is moved next to *destination* (``<name>.new``);
    2. the previous pack is renamed aside (``<name>.old.<random>``), waiting out a
       brief hold. If it still cannot move, nothing of it was touched: the new pack
       is dropped and :class:`PackInUse` is raised;
    3. the new pack is renamed in. If that fails, the previous pack is renamed back;
    4. only then is the set-aside copy removed (``rmtree_force``). A copy that cannot
       be removed yet is left for the next run to clear; the new pack is in place.

    Raises ``OSError`` when the pack was not installed; *destination* then holds the
    previous pack as it was, or the error names where it was preserved.
    """
    leftovers = _leftovers(destination)
    if not destination.exists():
        # A run that could neither move the new pack in nor put the previous one back
        # left the previous pack set aside: put it back before anything is removed.
        preserved = sorted((p for p in leftovers if ".old." in p.name), key=_mtime, reverse=True)
        for candidate in preserved[:1]:
            try:
                _host.rename_with_retry(candidate, destination)
                leftovers.remove(candidate)
            except OSError:
                raise OSError(
                    0,
                    f"the previous pack is preserved at {candidate} and could not be moved "
                    f"back to {destination}; nothing was removed",
                ) from None
    for leftover in leftovers:
        _host.rmtree_force(leftover)
    staging = destination.with_name(destination.name + ".new")
    if _same_volume(generated, destination):
        _host.rename_with_retry(generated, staging)
    else:
        _move_across(generated, staging)
    retired: Path | None = None
    if destination.exists():
        retired = destination.with_name(f"{destination.name}.old.{os.urandom(4).hex()}")
        try:
            _host.rename_with_retry(destination, retired)
        except OSError as exc:
            _host.rmtree_force(staging)
            raise PackInUse(
                exc.errno or 0,
                f"the previous pack at {destination} is in use by another program, so it "
                f"was left as it was ({exc.strerror or exc})",
            ) from exc
    try:
        _host.rename_with_retry(staging, destination)
    except OSError as exc:
        if retired is not None:
            try:
                _host.rename_with_retry(retired, destination)
            except OSError:
                logger.error(
                    "pptx-maker: the previous icon pack could not be put back; it is at %s",
                    retired,
                )
                raise OSError(
                    exc.errno or 0,
                    f"the new pack could not be moved in ({exc.strerror or exc}) and the "
                    f"previous one could not be put back; it is preserved at {retired}",
                ) from exc
        _host.rmtree_force(staging)
        raise
    if retired is not None and not _host.rmtree_force(retired):
        logger.info("pptx-maker: the replaced icon pack at %s is removed on the next run", retired)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _same_volume(source: Path, destination: Path) -> bool:
    """Whether a rename can move *source* next to *destination* (one filesystem)."""
    try:
        return os.stat(source).st_dev == os.stat(destination.parent).st_dev
    except OSError:
        return False


def _move_across(source: Path, staging: Path) -> None:
    """Copy *source* to *staging* on another filesystem, then remove *source*."""
    _host.rmtree_force(staging)
    shutil.copytree(source, staging)
    _host.rmtree_force(source)


@dataclass
class InstallOutcome:
    """What one icon-pack run did, per source."""

    ok: bool
    per_source: dict[str, str]
    error: str = ""
    in_use: bool = False
    #: The engine's icon folder this run installed into; ``None`` when it had none.
    target: Path | None = None


def install(
    *, force: bool, log: list[str], on_progress: Callable[[dict[str, str]], None]
) -> InstallOutcome:
    """Install every pack not already installed for this engine version (all with *force*).

    Each source runs to the end even when another failed, so one blocked host costs
    one pack, not both. A pack this run could not replace is still recorded as
    installed when the previous one is in place for this engine version, so a failed
    forced rebuild never makes a working pack read as missing. *on_progress* receives
    the per-source states as they change. Raises ``_host.SandboxUnavailableError``
    when the gateway refuses a build.
    """
    target = target_dir()
    if target is None:
        return InstallOutcome(False, {}, "the presentation engine is not ready")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        cause = f"cannot create the icon folder {target}: {exc}"
        return InstallOutcome(False, {}, cause, target=target)
    tag = engine.engine_tag()
    previous = provisioned(target, tag)
    already = {} if force else previous
    installed = dict(previous)
    states = {source: ("done" if already.get(source) else "pending") for source in SOURCES}
    on_progress(dict(states))
    errors: list[str] = []
    in_use = False
    for source in SOURCES:
        if already.get(source):
            log.append(f"[{source}] already installed")
            continue
        states[source] = "running"
        on_progress(dict(states))
        error = ""
        archive, error = fetch_archive(source, log)
        pack: Path | None = None
        if archive is not None:
            log.append(f"[{source}] building the pack…")
            pack, error = build_pack(source, archive)
        if pack is not None:
            try:
                relocate_pack(pack, target / source)
            except PackInUse as exc:
                in_use = True
                error = f"the {source} icon pack could not be replaced: {exc.strerror or exc}"
            except OSError as exc:
                error = f"the {source} icon pack could not be installed: {exc}"
        if error:
            states[source] = "error"
            errors.append(error)
            log.append(error)
            # The previous pack is still in place when its replacement failed.
            pack_kept = (target / source / "manifest.json").is_file()
            installed[source] = bool(previous.get(source)) and pack_kept
        else:
            states[source] = "done"
            installed[source] = True
            log.append(f"[{source}] ready")
        on_progress(dict(states))
    marker_error = write_marker(target, tag, installed)
    if marker_error:
        errors.append(marker_error)
        log.append(marker_error)
    ok = not errors and all(installed.get(source) for source in SOURCES)
    return InstallOutcome(ok, dict(states), "\n".join(errors), in_use, target)
