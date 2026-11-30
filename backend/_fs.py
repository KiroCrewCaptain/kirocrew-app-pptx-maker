"""The file helpers PPTX Maker took from ``kiro_crew.atomic_write``.

Restated in the narrow form this app uses (text or bytes, optional mode,
``newline`` control), plus the bounded Windows rename retry the gateway's own
writers use. PORTING.md lists what they drop. ``_host`` prefers the gateway's
own spellings when it has them (``atomic_write`` from the backend SDK, and
``replace_with_retry`` / ``rename_with_retry`` from App Kit level 21); these are
what runs on a gateway without them.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

_WINDOWS = sys.platform == "win32"

#: The Windows errors a rename gets while another process holds a file it touches
#: open without ``FILE_SHARE_DELETE`` (an editor, a virus scanner, the search
#: indexer, a running engine): ``ERROR_ACCESS_DENIED`` and
#: ``ERROR_SHARING_VIOLATION``. Such a hold is usually brief, so it is waited out.
_SHARING_WINERRORS = frozenset({5, 32})

#: Attempts, and the capped doubling backoff between them: about two seconds in all.
#: A hold that outlasts it is a real refusal, reported with its cause.
_RETRY_ATTEMPTS = 8
_RETRY_FIRST_SECS = 0.05
_RETRY_MAX_SECS = 0.4


def _retry_sharing_window(
    rename: Callable[[str, str], None], src: str | os.PathLike, dst: str | os.PathLike
) -> None:
    """Run *rename*, retrying the Windows sharing-violation window; once elsewhere.

    Only a ``PermissionError`` carrying winerror 5 or 32 is retried, and only on
    Windows: on POSIX a ``PermissionError`` means the caller cannot write there.
    The last attempt sits outside the loop, so its error is the one raised.
    BLOCKING (it sleeps): callers are on a worker thread, never the event loop.
    """
    delay = _RETRY_FIRST_SECS
    for _attempt in range(_RETRY_ATTEMPTS - 1):
        try:
            rename(os.fspath(src), os.fspath(dst))
            return
        except PermissionError as exc:
            if not _WINDOWS or getattr(exc, "winerror", None) not in _SHARING_WINERRORS:
                raise
            time.sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_SECS)
    rename(os.fspath(src), os.fspath(dst))


def replace_with_retry(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """``os.replace(src, dst)``, waiting out a brief Windows hold on either path."""
    _retry_sharing_window(os.replace, src, dst)


def rename_with_retry(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """``os.rename(src, dst)`` (never overwrites on Windows), with the same retry."""
    _retry_sharing_window(os.rename, src, dst)


def atomic_write(
    path: Path | str,
    content: str | bytes,
    *,
    mode: int | None = None,
    newline: str | None = None,
) -> None:
    """Write *content* to *path* through a unique temp file and a rename.

    A plain ``write_text`` truncates the old file before the new bytes land, so
    an interruption mid-save leaves an empty or partial file. The temp file is
    created beside the target (same filesystem, so the rename is atomic) with
    ``mkstemp``'s ``0600`` mode; *mode* replaces it before the rename, so the file
    is never visible at its final name with the wrong bits. Removed on any
    failure.
    """
    target = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        if isinstance(content, bytes):
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                if mode is not None and not _WINDOWS:
                    os.fchmod(handle.fileno(), mode)
        else:
            with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
                handle.write(content)
                handle.flush()
                if mode is not None and not _WINDOWS:
                    os.fchmod(handle.fileno(), mode)
        replace_with_retry(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
