"""PPTX Maker — the saved state of the one-click setup (``<data>/setup-state.json``).

The setup runner (:mod:`.setup`) records every step's outcome here as it goes, so
a gateway restart keeps what is installed and what failed, and the next
``POST /setup`` resumes at the failed step. The file is written whole through
``atomic_write``, so a reader sees the previous state or the new one, never a torn
write. It holds no secret: step names, outcomes, error text (already the cause a
user is shown), paths under the app's data dir and the engine venv's fingerprint.

A missing, unreadable or malformed file reads as "nothing set up yet", never as an
error: the worst case is that a step that already ran is checked again.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

from . import _host, paths

logger = logging.getLogger("kirocrew.app.pptx-maker")

STATE_FILENAME = "setup-state.json"
SCHEMA = 1

#: The steps, in the order they run.
STEPS: tuple[str, ...] = ("preflight", "engine", "verify", "pdftoppm", "icons", "soffice")

#: Steps whose absence does not stop PPTX Maker from making decks. The thumbnail
#: tool and LibreOffice only draw the slide previews; without them the ``.pptx`` is
#: still built, so a failure there never holds back the icon packs or "ready".
OPTIONAL_STEPS: frozenset[str] = frozenset({"pdftoppm", "soffice"})

PENDING = "pending"
RUNNING = "running"
DONE = "done"
ERROR = "error"
#: An optional step whose tool is not on this computer; it carries an install hint.
MISSING = "missing"

_STATES = frozenset({PENDING, RUNNING, DONE, ERROR, MISSING})

#: Caps on the text kept per step, so the file and the response stay small.
LOG_TAIL_CHARS = 4000
ERROR_TAIL_CHARS = 4000


def state_path() -> Path:
    return paths.app_root() / STATE_FILENAME


def blank_step() -> dict[str, Any]:
    return {
        "state": PENDING,
        "error": "",
        "hint": None,
        "log": "",
        "startedAt": 0.0,
        "finishedAt": 0.0,
        "detail": {},
    }


def blank() -> dict[str, Any]:
    return {"schema": SCHEMA, "steps": {step: blank_step() for step in STEPS}, "verified": {}}


def _clean_step(raw: object) -> dict[str, Any]:
    step = blank_step()
    if not isinstance(raw, dict):
        return step
    if raw.get("state") in _STATES:
        step["state"] = raw["state"]
    for key in ("error", "log"):
        if isinstance(raw.get(key), str):
            step[key] = raw[key]
    hint = raw.get("hint")
    if isinstance(hint, dict) and isinstance(hint.get("code"), str):
        step["hint"] = {k: v for k, v in hint.items() if isinstance(v, str)}
    for key in ("startedAt", "finishedAt"):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            step[key] = float(value)
    if isinstance(raw.get("detail"), dict):
        step["detail"] = raw["detail"]
    return step


def load() -> dict[str, Any]:
    """The saved state, completed with a blank record for any step it lacks."""
    try:
        raw = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return blank()
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return blank()
    steps = raw.get("steps") if isinstance(raw.get("steps"), dict) else {}
    state = blank()
    state["steps"] = {step: _clean_step(steps.get(step)) for step in STEPS}
    if isinstance(raw.get("verified"), dict):
        state["verified"] = raw["verified"]
    return state


def save(state: dict[str, Any]) -> None:
    """Write *state* whole. A failed write is logged: the run itself goes on."""
    document = copy.deepcopy(state)
    for step in document["steps"].values():
        step["log"] = step["log"][-LOG_TAIL_CHARS:]
        step["error"] = step["error"][-ERROR_TAIL_CHARS:]
    try:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _host.atomic_write(path, json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    except (OSError, RuntimeError) as exc:
        logger.warning("pptx-maker: could not save the setup state: %s", exc)


def verified_fingerprint() -> str:
    """The engine venv fingerprint the last passing verify step recorded, or ``""``."""
    value = load().get("verified", {}).get("fingerprint")
    return value if isinstance(value, str) else ""
