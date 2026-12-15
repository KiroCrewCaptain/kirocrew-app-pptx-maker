"""PPTX Maker — installing the app-managed preview tools.

Slide thumbnails need two binaries the engine shells out to by name, and a stock
machine has neither:

* ``pdftoppm`` (poppler) — rasterizes the PDF to per-page PNGs. **Provided here,
  on every OS, with no download**: ``pypdfium2`` is already a dependency of the
  engine's own venv, so this module only has to write a launcher named
  ``pdftoppm`` that runs :mod:`.pdftoppm_shim` inside that venv.
* ``soffice`` (LibreOffice) — converts the .pptx to PDF. **Not installable from
  here**, for the cost-and-coverage reasons recorded in
  ``docs/system-specs/modules/pptx-maker.md`` § Preview tools (the authority for
  this decision): it publishes only OS installers, none of them an
  unpack-and-run tree, and the Windows ``.msi``'s cab is LZX-compressed, which
  the Python stdlib cannot decompress at all. So it is reported with a per-OS
  instruction instead (:func:`soffice_hint`), and the user's own install is
  picked up automatically.

Why one bin dir: the engine runs both tools by bare name, with no shell, inside the
``sdpm`` MCP server that kiro-cli spawns, so whatever is installed must sit on THAT
process's ``PATH``. :func:`.paths.preview_tools_bin` is that single directory, and
the agent templates append it to ``mcpServers.sdpm.env.PATH``
(:func:`.provision.mcp_tools_path`), so a real system tool still wins the
engine's own lookup.

Everything here is BLOCKING (filesystem) and must run through ``routes.off_loop``.
"""

from __future__ import annotations

import importlib.util
import io
import logging
import os
import platform
import shlex
import shutil
import stat
import struct
import sys
import sysconfig
import zipfile
from functools import lru_cache
from pathlib import Path

from . import _compat as platform_compat
from . import _os_deps as os_deps
from . import paths
from ._fs import atomic_write
from ._host import trusted_system_bin

logger = logging.getLogger("kirocrew.app.pptx-maker")

#: The tool this module can provide.
PDFTOPPM = "pdftoppm"
#: The tool it deliberately cannot — a system package, reported with a hint.
SOFFICE = "soffice"

#: Mode for the generated launcher: OWNER-ONLY rwx. It lives under the data home and
#: is executed by the gateway's own engine children, so nothing else needs to read or
#: run it — and a file the engine execs must not be group- or world-writable.
_LAUNCHER_MODE = 0o700

#: ``MAX_PATH``: the Windows launcher reads the line naming its interpreter into a
#: buffer of this many bytes, and a longer line fails every run.
_LAUNCHER_LINE_LIMIT = 260

#: A fixed timestamp for the launcher's zip entry, so a reinstall writes the same bytes.
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)

#: The page a person downloads LibreOffice from when no command fits this host.
LIBREOFFICE_DOWNLOAD_URL = "https://www.libreoffice.org/download/download-libreoffice/"

#: The LibreOffice release the Amazon Linux 2023 hint installs. AL2023 packages no
#: LibreOffice in any enabled repository, so the hint installs the official rpm
#: set. The archive host keeps every release at a permanent URL, so the command
#: does not break when a newer release ships.
_AL2023_RELEASE = "26.8.2.2"
_AL2023_ARCHIVE = "https://downloadarchive.documentfoundation.org/libreoffice/old"
_AL2023_ARCHES = {"x86_64": ("x86_64", "x86-64"), "aarch64": ("aarch64", "aarch64")}
#: The system libraries the official rpm set links and does not require, so a
#: server image lacks them and `soffice` cannot start (measured on Amazon Linux
#: 2023: `oosplash` needs libXinerama and libX11, `soffice.bin` cairo, cups-libs,
#: libX11-xcb and libXext; cairo brings fontconfig, freetype and libX11).
_AL2023_RUNTIME_PACKAGES = ("cairo", "cups-libs", "libXinerama", "libX11-xcb", "libXext")

#: The hint shapes the setup card localizes: a command to copy, a command an
#: administrator must run, or a page to download from.
HINT_COMMAND = "soffice_command"
HINT_ADMIN = "soffice_admin"
HINT_DOWNLOAD = "soffice_download"

#: Linux hints keyed by the distribution's os-release ``ID``/``ID_LIKE`` tokens.
_LINUX_APT_COMMAND = "apt install -y libreoffice-impress"
_LINUX_RPM_COMMAND = "{manager} install -y libreoffice"
_APT_IDS = frozenset({"debian", "ubuntu"})
#: The Fedora/RHEL lineage, whose manager is ``dnf``, ``yum`` or ``microdnf`` by
#: generation and is probed per host. SUSE is absent on purpose: its manager is
#: ``zypper``.
_RPM_IDS = frozenset({"fedora", "rhel", "centos"})
#: Amazon Linux reports ``ID_LIKE=fedora``, yet ``dnf install libreoffice`` finds
#: nothing there, so it is checked before the rpm family can claim it.
_AMAZON_IDS = frozenset({"amzn"})
#: The groups whose members a stock ``sudoers`` lets run ``sudo``.
_ADMIN_GROUPS = frozenset({"sudo", "wheel", "admin"})

#: Where Homebrew puts its own ``brew``: Apple silicon, then Intel. Read, never run.
_BREW_PATHS = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")


def _al2023_steps(machine: str) -> tuple[str, str] | None:
    """``(download step, install step)`` for the official rpm set on this CPU, or ``None``."""
    arch = _AL2023_ARCHES.get(machine)
    if arch is None:
        return None
    folder, label = arch
    tarball = f"LibreOffice_{_AL2023_RELEASE}_Linux_{label}_rpm.tar.gz"
    url = f"{_AL2023_ARCHIVE}/{_AL2023_RELEASE}/rpm/{folder}/{tarball}"
    return (
        f"curl -fLO {url} && tar -xzf {tarball}",
        f"dnf install -y ./LibreOffice_{_AL2023_RELEASE}*_rpm/RPMS/*.rpm "
        + " ".join(_AL2023_RUNTIME_PACKAGES),
    )


def _privilege() -> str:
    """``"root"``, ``"sudo"`` or ``"none"``: how this user can install a system package.

    Read-only: the effective uid, whether a ``sudo`` binary exists in a system
    directory, and whether this user is in a group a stock ``sudoers`` admits.
    ``sudo`` itself is never run (a probe would log a failed authentication).
    """
    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid) and geteuid() == 0:
        return "root"
    if not (trusted_system_bin("sudo") or os.path.isfile("/usr/bin/sudo")):
        return "none"
    try:
        import grp

        names = {grp.getgrgid(gid).gr_name for gid in os.getgroups()}
    except (ImportError, KeyError, OSError):
        return "none"
    return "sudo" if names & _ADMIN_GROUPS else "none"


def _system_package_hint(install: str, download: str = "") -> dict[str, str]:
    """A hint whose *install* step adds a system package, worded for this user.

    Only the install step is privileged: ``sudo`` goes before it and nothing else,
    and root needs no ``sudo`` at all. A user who cannot run ``sudo`` gets the same
    command under the administrator wording, never an instruction they cannot follow.
    """
    privilege = _privilege()
    step = install if privilege == "root" else f"sudo {install}"
    command = f"{download} && {step}" if download else step
    return {"code": HINT_ADMIN if privilege == "none" else HINT_COMMAND, "command": command}


@lru_cache(maxsize=1)
def _linux_soffice_hint() -> dict[str, str]:
    """Cached: the distribution does not change under a running process.

    The command names only what this host has: the apt family by lineage, the rpm
    family by the manager :func:`os_deps.rpm_package_manager` finds (the probe the
    browser installer uses), Amazon Linux 2023 by the official rpm set. Any other
    distribution, SUSE included, is pointed at the download page.
    """
    ids = os_deps.os_release_ids()
    if ids & _AMAZON_IDS:
        steps = (
            _al2023_steps(platform.machine().lower())
            if os_deps.os_release_version() == "2023"
            else None
        )
        if steps:
            download, install = steps
            return _system_package_hint(install, download)
        return {"code": HINT_DOWNLOAD, "url": LIBREOFFICE_DOWNLOAD_URL}
    if ids & _APT_IDS:
        return _system_package_hint(_LINUX_APT_COMMAND)
    if ids & _RPM_IDS:
        manager = os_deps.rpm_package_manager()
        if manager:
            return _system_package_hint(_LINUX_RPM_COMMAND.format(manager=manager))
    return {"code": HINT_DOWNLOAD, "url": LIBREOFFICE_DOWNLOAD_URL}


def soffice_hint_for_host() -> dict[str, str]:
    """How to install LibreOffice on this host: ``{"code", "command" or "url"}``.

    Returned as data for the setup card to display with a copy button, never
    executed here: running a package manager on the operator's behalf from a
    browser request is the host mutation this app refuses.

    * macOS: ``brew install --cask libreoffice`` when Homebrew is installed, else
      the download page (the ``.dmg`` lands in ``/Applications``, where the setup
      finds it).
    * Windows: ``winget`` when it is installed, else the download page.
    * Linux: the distribution's own package where it has one, the official rpm set
      on Amazon Linux 2023, the download page elsewhere. A user who cannot run
      ``sudo`` is told the command needs an administrator, not to run it.
    """
    if sys.platform.startswith("linux"):
        return dict(_linux_soffice_hint())
    if sys.platform == "darwin":
        if any(os.path.isfile(path) for path in _BREW_PATHS):
            return {"code": HINT_COMMAND, "command": "brew install --cask libreoffice"}
        return {"code": HINT_DOWNLOAD, "url": LIBREOFFICE_DOWNLOAD_URL}
    if sys.platform == "win32":
        if shutil.which("winget"):
            return {
                "code": HINT_COMMAND,
                "command": "winget install --id TheDocumentFoundation.LibreOffice -e",
            }
        return {"code": HINT_DOWNLOAD, "url": LIBREOFFICE_DOWNLOAD_URL}
    return {"code": HINT_DOWNLOAD, "url": LIBREOFFICE_DOWNLOAD_URL}


def soffice_hint() -> str | None:
    """The install command for LibreOffice this user can run, or ``None``.

    The command half of :func:`soffice_hint_for_host`, for ``/deps``, which carries a
    bare command and no wording around it. ``None`` when there is only the download
    page, and when the command needs an administrator this user is not: handing it out
    bare would be the ``sudo`` advice the setup card words as "ask an administrator".
    """
    hint = soffice_hint_for_host()
    return hint.get("command") if hint.get("code") == HINT_COMMAND else None


def _engine_python() -> Path | None:
    """The engine venv interpreter that owns ``pypdfium2``, or ``None``.

    ``pypdfium2`` lives in the ENGINE's venv, not the gateway's, so the shim has to
    run under this interpreter. ``None`` means the engine is not provisioned yet,
    which the caller reports as "provision the engine first" rather than writing a
    launcher that could not work.

    The platform's venv layout is resolved by ``paths.venv_python``, which is the
    single authority: it knows both the POSIX ``bin/python`` and the Windows
    ``Scripts\\python.exe`` layout, so no caller carries a private candidate list.
    """
    candidate = paths.engine_python()
    return candidate if candidate.is_file() else None


def _launcher_paths() -> list[Path]:
    """Every launcher file installed for ``pdftoppm`` on this platform.

    Windows gets a ``.exe``. The engine runs a bare ``pdftoppm`` through
    ``subprocess.run`` with no shell, and ``CreateProcess`` appends only ``.exe`` to
    a name without an extension: ``PATHEXT`` is honoured by shells and
    ``shutil.which``, never by ``CreateProcess``, so a ``.cmd`` is not found there.
    POSIX gets the extensionless name poppler uses.
    """
    bin_dir = paths.preview_tools_bin()
    if platform_compat.IS_WINDOWS:
        return [bin_dir / f"{PDFTOPPM}.exe"]
    return [bin_dir / PDFTOPPM]


def _unreachable_launcher_paths() -> list[Path]:
    """Launcher files in the bin dir that the engine cannot run, removed on install.

    The engine never spawns a ``pdftoppm.cmd`` (see :func:`_launcher_paths`), but
    ``shutil.which`` honours ``PATHEXT`` and finds one, so ``/deps`` would keep
    reporting the managed tool present while every thumbnail failed.
    """
    if platform_compat.IS_WINDOWS:
        return [paths.preview_tools_bin() / f"{PDFTOPPM}.cmd"]
    return []


def _launcher_body(python: Path, shim: Path) -> str:
    """The POSIX launcher script text.

    It execs the engine's interpreter against the shim module FILE, not
    ``-m``: ``-m`` would need the gateway package importable from the engine's
    venv, which it deliberately is not. Arguments are forwarded verbatim so the
    engine's own ``argv`` reaches the shim unaltered.

    The engine venv's own console scripts cannot be reused for this — their
    shebangs point at the temporary staging directory the install swapped away, so
    they are unrunnable. Naming the interpreter and the file directly avoids that
    entirely.

    Both paths are QUOTED FOR THEIR SHELL, not merely wrapped in double quotes.
    ``KIROCREW_HOME`` is user-chosen, so either path can contain a character its
    shell would otherwise interpret: inside POSIX double quotes ``$`` and
    backticks still expand and ``\\`` still escapes, so a data home like
    ``/tmp/my $home/`` produced a launcher pointing at a path with the ``$home``
    segment silently deleted, and every invocation failed with "cannot execute".
    :func:`shlex.quote` (single quotes, with embedded single quotes escaped)
    removes every such expansion.
    """
    # `exec` keeps a single process so the engine's `subprocess.run` sees the
    # shim's real exit code, not a wrapper's. `"$@"` forwards argv unaltered.
    return f'#!/bin/sh\nexec {shlex.quote(str(python))} {shlex.quote(str(shim))} "$@"\n'


def _launcher_stub_name() -> str:
    """distlib's console launcher for this machine, chosen the way distlib chooses it."""
    if sysconfig.get_platform() == "win-arm64":
        return "t64-arm.exe"
    return "t64.exe" if struct.calcsize("P") == 8 else "t32.exe"


def _launcher_stub() -> bytes | None:
    """distlib's console launcher, read from the gateway's own ``pip``, or ``None``.

    pip vendors distlib and ships its launcher for every Windows architecture,
    because it writes every console script on Windows from it. Located through
    ``find_spec`` so nothing of pip is imported into the gateway.
    """
    try:
        spec = importlib.util.find_spec("pip")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    for location in spec.submodule_search_locations:
        try:
            data = (Path(location) / "_vendor" / "distlib" / _launcher_stub_name()).read_bytes()
        except OSError:
            continue
        if data.startswith(b"MZ"):
            return data
    return None


def _windows_launcher(python: Path, shim: Path) -> tuple[bytes | None, str]:
    """``pdftoppm.exe`` as bytes, or ``(None, why)`` when no runnable one can be built.

    The layout pip writes for every Windows console script: distlib's launcher, a
    ``#!"<interpreter>"`` line, then a zip whose ``__main__.py`` runs the shim FILE.
    The launcher reads that line, runs ``"<interpreter>" "<this .exe>" <args>``,
    waits, and exits with the child's code; the interpreter runs the zip at the end
    of the ``.exe``. Nothing in it depends on the engine's Python version.
    """
    # `repr` spells any path as a valid Python literal, quotes and backslashes
    # included, so the zip's source needs no escaping of its own.
    return _windows_exe(
        python, f"import runpy\nrunpy.run_path({str(shim)!r}, run_name='__main__')\n", "pdftoppm"
    )


def _windows_exe(python: Path, main_source: str, tool: str) -> tuple[bytes | None, str]:
    """A ``<tool>.exe`` that runs *main_source* in *python*, or ``(None, why)``.

    The launcher decodes the interpreter line as strict UTF-8 and reads at most
    :data:`_LAUNCHER_LINE_LIMIT` bytes of it, so an interpreter path that breaks
    either rule is refused here instead of installing a launcher that fails every
    run.
    """
    stub = _launcher_stub()
    if stub is None:
        return None, (
            "the Windows launcher pip ships (pip/_vendor/distlib/"
            f"{_launcher_stub_name()}) is not in this Kiro Crew install, so "
            f"{tool}.exe cannot be built"
        )
    try:
        line = f'#!"{python}"\r\n'.encode("utf-8")
    except UnicodeEncodeError:
        line = b""
    if not line or len(line) > _LAUNCHER_LINE_LIMIT:
        return None, (
            f"the {tool} launcher cannot name the engine interpreter: its path is not "
            f"valid UTF-8 or is longer than the {_LAUNCHER_LINE_LIMIT} bytes the "
            "launcher reads. Point KIROCREW_HOME at a shorter path."
        )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(zipfile.ZipInfo("__main__.py", date_time=_ZIP_EPOCH), main_source)
    return stub + line + archive.getvalue(), ""


def _launcher_data(python: Path, shim: Path) -> tuple[bytes | None, str]:
    """The launcher file's bytes for this platform, or ``(None, why)``.

    The POSIX script is encoded STRICTLY in UTF-8, the bytes ``/bin/sh`` passes
    through: a path that cannot be spelled there would make the launcher point at a
    path that does not exist while the install reported ready.
    """
    if platform_compat.IS_WINDOWS:
        return _windows_launcher(python, shim)
    try:
        return _launcher_body(python, shim).encode("utf-8"), ""
    except UnicodeEncodeError:
        return None, (
            "the pdftoppm launcher cannot be written in utf-8, the encoding its shell "
            "reads it in: the engine or app path holds a character that encoding cannot "
            "represent. Point KIROCREW_HOME at a path it can spell."
        )


def _remove(launchers: list[Path]) -> None:
    """Best-effort removal of launcher files that must not read as installed."""
    for launcher in launchers:
        try:
            launcher.unlink(missing_ok=True)
        except OSError:
            pass


def pdftoppm_installed() -> bool:
    """True when the managed ``pdftoppm`` launcher is present and executable."""
    for launcher in _launcher_paths():
        try:
            if not launcher.is_file():
                return False
        except OSError:
            return False
        if not platform_compat.IS_WINDOWS and not os.access(launcher, os.X_OK):
            return False
    return True


def _shim_path() -> Path:
    """The bundled shim module the launcher runs, inside this app's checkout."""
    return Path(__file__).resolve().parent / "pdftoppm_shim.py"


def pdftoppm_current() -> bool:
    """True when every managed launcher holds exactly what :func:`install_pdftoppm` writes now.

    A launcher names the engine interpreter by absolute path, and that path moves
    when an engine update moves the venv (``mcp-local/.venv`` became the workspace's
    ``.venv`` at the tree root in the v0.21 layout). A launcher left from the previous
    layout still exists and is still executable, so :func:`pdftoppm_installed` reads it
    as ready while every run fails with "cannot execute". The setup re-runs its step
    when this is False, and that run rewrites the launcher. Filesystem reads only.
    """
    python = _engine_python()
    if python is None:
        return False
    data, _ = _launcher_data(python, _shim_path())
    if data is None:
        return False
    for launcher in _launcher_paths():
        try:
            if launcher.read_bytes() != data:
                return False
        except OSError:
            return False
    return True


def install_pdftoppm() -> tuple[bool, str]:
    """Install the managed ``pdftoppm``. Returns ``(ok, message)``.

    Idempotent: rewrites the launcher every time, so re-running after an engine
    update re-points it at the current interpreter. The engine tree is replaced on
    each version bump and the venv's path inside it can move with the engine's
    layout, which is why the setup re-runs this when :func:`pdftoppm_current` is
    False.

    BLOCKING — call through ``routes.off_loop``.
    """
    python = _engine_python()
    if python is None:
        return False, "the presentation engine is not installed yet — install it first"

    shim = _shim_path()
    if not shim.is_file():
        # Would mean a broken package install; reported rather than written blind.
        return False, "the bundled pdftoppm shim is missing from this install"

    bin_dir = paths.preview_tools_bin()
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"cannot create {bin_dir}: {exc}"

    _remove(_unreachable_launcher_paths())
    data, refusal = _launcher_data(python, shim)
    if data is None:
        # A launcher left from an earlier install points at a path this install
        # could not name either, so it is removed rather than reported installed.
        _remove(_launcher_paths())
        return False, refusal
    for launcher in _launcher_paths():
        try:
            # Bytes, so no newline translation applies: the file holds exactly the
            # bytes `_launcher_data` built, line endings and the `.exe` image alike.
            atomic_write(launcher, data)
            # chmod AFTER the write and before any caller can resolve it, so the
            # launcher is never observable without its exec bit.
            if not platform_compat.IS_WINDOWS:
                # 0o700 here is the EXEC bit, not secrecy: the body is generated
                # launcher text with no payload, so nothing is exposed in the
                # window before the chmod. The marker must sit on the call line.
                platform_compat.chmod_safe(launcher, _LAUNCHER_MODE)  # lockdown-ok: exec bit
        except OSError as exc:
            return False, f"cannot write {launcher.name}: {exc}"

    if not pdftoppm_installed():
        return False, "the pdftoppm launcher failed its post-install check"
    logger.info("pptx-maker: installed the managed pdftoppm launcher in %s", bin_dir)
    return True, "pdftoppm is ready"


# ── the soffice launcher ────────────────────────────────────────────────────
#
# LibreOffice cannot be installed from here (see the module docstring), but one the
# user installed where the engine's MCP server cannot see it — the macOS .dmg in
# /Applications, the official Linux rpm set under /opt, a Windows install on
# another drive, an owner-set path — is made reachable by a launcher named
# `soffice` in the managed bin dir, which is on that server's PATH (after the
# host's own directories, so a LibreOffice on PATH still wins). The launcher only
# forwards its arguments to the one absolute path the setup found and tested.


def _soffice_launcher_paths() -> list[Path]:
    """The ``soffice`` launcher for this platform; ``.exe`` on Windows, as for pdftoppm."""
    bin_dir = paths.preview_tools_bin()
    if platform_compat.IS_WINDOWS:
        return [bin_dir / f"{SOFFICE}.exe"]
    return [bin_dir / SOFFICE]


def _soffice_launcher_data(target: str) -> tuple[bytes | None, str]:
    """The launcher's bytes forwarding to *target*, or ``(None, why)``."""
    if platform_compat.IS_WINDOWS:
        python = _engine_python()
        if python is None:
            return None, "the presentation engine is not installed yet — install it first"
        call = f"sys.exit(subprocess.call([{target!r}, *sys.argv[1:]]))\n"
        source = "import subprocess, sys\n" + call
        return _windows_exe(python, source, SOFFICE)
    try:
        return f'#!/bin/sh\nexec {shlex.quote(target)} "$@"\n'.encode("utf-8"), ""
    except UnicodeEncodeError:
        return None, "the LibreOffice path cannot be written in utf-8"


def write_soffice_launcher(target: str) -> tuple[bool, str]:
    """Write the managed ``soffice`` launcher forwarding to *target*: ``(ok, message)``.

    *target* is an absolute path the caller resolved and self-tested. BLOCKING.
    """
    bin_dir = paths.preview_tools_bin()
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"cannot create {bin_dir}: {exc}"
    data, refusal = _soffice_launcher_data(target)
    if data is None:
        remove_soffice_launcher()
        return False, refusal
    for launcher in _soffice_launcher_paths():
        try:
            atomic_write(launcher, data)
            if not platform_compat.IS_WINDOWS:
                platform_compat.chmod_safe(launcher, _LAUNCHER_MODE)  # lockdown-ok: exec bit
        except OSError as exc:
            return False, f"cannot write {launcher.name}: {exc}"
    return True, f"LibreOffice at {target} is linked for the engine"


def remove_soffice_launcher() -> None:
    """Remove the managed ``soffice`` launcher, when LibreOffice is on PATH or gone."""
    _remove(_soffice_launcher_paths())


def _mode_is_safe(path: Path) -> bool:
    """True when *path* is not group- or world-writable.

    The launcher is executed by the engine, so a writable one would be a way to
    run arbitrary code as the gateway user. Checked on the status path so a bad
    mode is visible rather than silently trusted.
    """
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return not bool(mode & (stat.S_IWGRP | stat.S_IWOTH))


def managed_status() -> dict[str, object]:
    """What the UI needs to describe the managed tools.

    BLOCKING (filesystem probes) — call through ``routes.off_loop``.
    """
    launchers = _launcher_paths()
    return {
        "pdftoppmInstalled": pdftoppm_installed(),
        "pdftoppmSecure": all(_mode_is_safe(p) for p in launchers if p.is_file()),
        "engineReady": _engine_python() is not None,
        "binDir": str(paths.preview_tools_bin()),
        "sofficeHint": soffice_hint(),
    }
