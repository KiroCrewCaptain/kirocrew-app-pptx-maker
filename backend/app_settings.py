"""PPTX Maker — the app's own settings file (``<data>/settings.json``).

The deck folder lives in the ENGINE's ``config.json`` (the engine writes the decks,
so the two must not disagree), but the LibreOffice path is this app's own choice:
the engine never reads it. It is kept in the app's data directory and written whole
through ``atomic_write``. A missing or malformed file reads as "nothing set".
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import _host, paths

logger = logging.getLogger("kirocrew.app.pptx-maker")

SETTINGS_FILENAME = "settings.json"

#: The one key stored here: an absolute path to LibreOffice's ``soffice``.
SOFFICE_PATH = "sofficePath"


def settings_path() -> Path:
    return paths.app_root() / SETTINGS_FILENAME


def load() -> dict[str, Any]:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return {}
    return data if isinstance(data, dict) else {}


def soffice_path() -> str:
    """The owner-set LibreOffice path, or ``""`` when none is set."""
    value = load().get(SOFFICE_PATH)
    return value if isinstance(value, str) else ""


def set_soffice_path(value: str) -> None:
    """Store *value* (already validated), or clear the setting with ``""``. Raises ``OSError``."""
    data = load()
    if value:
        data[SOFFICE_PATH] = value
    else:
        data.pop(SOFFICE_PATH, None)
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _host.atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
