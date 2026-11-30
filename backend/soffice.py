"""PPTX Maker — finding the user's own LibreOffice, wherever its installer put it.

LibreOffice turns a deck into the slide previews, and the engine looks for it only
by the name ``soffice`` on its MCP server's ``PATH`` (plus one fixed Windows
folder). Most installers leave ``PATH`` alone, so a LibreOffice that is installed
and working read as missing on most machines: the macOS ``.dmg`` in
``/Applications``, the official Linux rpm set under ``/opt/libreoffice<ver>``, a
Windows install outside ``C:\\Program Files``.

So the setup looks in each place an installer puts it, in this order, and takes
the first that exists:

1. the directories the engine's MCP server searches (:func:`.engine.host_dep_path`);
2. LibreOffice's fixed Windows install folders;
3. ``/Applications`` and ``~/Applications`` on macOS;
4. ``/usr/lib/libreoffice``, ``/usr/lib64/libreoffice`` and ``/opt/libreoffice*`` on
   Linux, newest first;
5. the path the owner set in Settings (``sofficePath``), for anything else.

Every candidate is a fixed path, not a ``PATH`` search, so nothing the process
happens to stand next to is picked up. The setup tries them in that order and takes
the first that passes its self-test, so a broken copy an installer left behind does
not hide a working one (the owner's setting included). One found off ``PATH`` is made
reachable by
the managed launcher (:func:`.preview_tools.write_soffice_launcher`) after it
passed ``soffice --headless --version`` in the sandbox. Nothing is installed here.

On Windows a ``soffice.exe`` is run through the ``soffice.com`` installed beside it
(:func:`console_entry`): the ``.exe`` is LibreOffice's windowed launcher and never
answers with its output piped.

Filesystem probes only; BLOCKING, so callers are off the event loop.
"""

from __future__ import annotations

import glob
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import _compat as platform_compat
from . import engine
from ._host import is_sensitive_path

#: Where each installer puts the executable, per OS. Literal roots, for the reason
#: :data:`.engine._SOFFICE_WINDOWS_DIRS` gives (an environment variable a user can
#: rewrite would let a poisoned value redirect the lookup).
_MACOS_APP = "LibreOffice.app/Contents/MacOS/soffice"
_MACOS_ROOTS = ("/Applications",)
_LINUX_PROGRAM_DIRS = ("/usr/lib/libreoffice/program", "/usr/lib64/libreoffice/program")
_LINUX_OPT_GLOB = "/opt/libreoffice*/program"

#: The executable names an owner-set path may end in: LibreOffice's launcher in each
#: layout (``soffice``, the Windows ``.exe``/``.com``, the distribution symlinks
#: ``libreoffice`` and ``libreoffice26.8``). Anything else is not LibreOffice.
_EXECUTABLE_NAME = re.compile(r"(?:soffice|libreoffice[0-9.]*)(?:\.(?:exe|com|bin))?", re.I)

#: Where a found LibreOffice came from: on the server's PATH, at an installer's
#: fixed location, or the owner's own setting.
SOURCE_PATH = "path"
SOURCE_INSTALL = "install"
SOURCE_OWNER = "owner"


@dataclass(frozen=True)
class Found:
    path: str
    source: str


def _executable(path: str) -> bool:
    try:
        candidate = Path(path)
        if not candidate.is_file():
            return False
    except OSError:
        return False
    if platform_compat.IS_WINDOWS:
        return candidate.suffix.lower() in (".exe", ".com")
    return os.access(candidate, os.X_OK)


def console_entry(path: str) -> str:
    """The program to run for *path*: on Windows, the ``soffice.com`` beside a ``soffice.exe``.

    ``soffice.exe`` is LibreOffice's windowed launcher. Started with its output piped,
    as the self-test and the engine start it, ``--headless --version`` never returned
    (Windows Server 2022, LibreOffice 26.8.2.2: nothing within 120 s), while the
    ``soffice.com`` every Windows install puts beside it answered in about 2 s. A
    ``PATH`` lookup already prefers the ``.com`` (``PATHEXT`` lists it first); a fixed
    install location or the owner's setting names the ``.exe``, so it is mapped here.
    """
    if platform_compat.IS_WINDOWS:
        folder, name = os.path.split(path)
        if name.lower() == "soffice.exe":
            twin = os.path.join(folder, "soffice.com")
            if os.path.isfile(twin):
                return twin
    return path


def _version_key(path: str) -> tuple[int, ...]:
    """Sort key for ``/opt/libreoffice26.8/program/soffice``: the numbers in its folder."""
    folder = Path(path).parent.parent.name
    return tuple(int(n) for n in re.findall(r"\d+", folder))


def install_candidates() -> list[str]:
    """Each fixed location an installer puts ``soffice`` on this OS, in search order."""
    if platform_compat.IS_WINDOWS:
        return [os.path.join(d, "soffice.exe") for d in engine._SOFFICE_WINDOWS_DIRS]
    if platform_compat.IS_MACOS:
        roots = [*_MACOS_ROOTS, os.path.join(os.path.expanduser("~"), "Applications")]
        return [os.path.join(root, _MACOS_APP) for root in roots]
    opt = sorted(
        (os.path.join(d, "soffice") for d in glob.glob(_LINUX_OPT_GLOB)),
        key=_version_key,
        reverse=True,
    )
    return [*(os.path.join(d, "soffice") for d in _LINUX_PROGRAM_DIRS), *opt]


def validate_owner_path(raw: str) -> tuple[str | None, str]:
    """``(absolute path, "")`` for a usable owner-set LibreOffice path, else ``(None, why)``.

    The value is ONE executable path and never a command line: it must be absolute,
    hold no NUL, name a regular executable file (a link is followed to one), end in
    one of LibreOffice's own executable names, and sit outside every path the
    gateway treats as sensitive. It is only ever run as ``argv[0]`` with fixed
    arguments, so nothing in it can add an argument. BLOCKING (filesystem probes).
    """
    value = raw.strip()
    if not value or "\x00" in value:
        return None, "the LibreOffice path is empty or not a usable path"
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        return None, "the LibreOffice path must be absolute"
    try:
        resolved = os.path.realpath(expanded)
    except (OSError, ValueError):
        return None, "the LibreOffice path cannot be resolved"
    if is_sensitive_path(resolved) or is_sensitive_path(expanded):
        return None, "the LibreOffice path is not a usable path"
    if not _EXECUTABLE_NAME.fullmatch(os.path.basename(expanded)):
        return None, "the LibreOffice path must name its soffice program"
    if not os.path.isfile(resolved):
        return None, "no file exists at that LibreOffice path"
    if not _executable(resolved):
        return None, "the file at that LibreOffice path cannot be run"
    return os.path.abspath(expanded), ""


def candidates(owner_path: str = "") -> list[Found]:
    """Every LibreOffice this computer has, in the module docstring's order.

    All of them, not just the first: a copy an installer left broken (a missing
    system library, a damaged bundle) must not hide a working one further down,
    the owner's own ``sofficePath`` included.
    """
    found: list[Found] = []
    seen: set[str] = set()

    def add(path: str, source: str) -> None:
        path = console_entry(path)
        key = os.path.normcase(os.path.realpath(path))
        if key not in seen:
            seen.add(key)
            found.append(Found(path, source))

    on_path = engine.host_dep_path("soffice")
    if on_path:
        add(on_path, SOURCE_PATH)
    for candidate in install_candidates():
        if _executable(candidate):
            add(candidate, SOURCE_INSTALL)
    if owner_path:
        path, _why = validate_owner_path(owner_path)
        if path:
            add(path, SOURCE_OWNER)
    return found


def discover(owner_path: str = "") -> Found | None:
    """The first LibreOffice :func:`candidates` names, or ``None``."""
    found = candidates(owner_path)
    return found[0] if found else None
