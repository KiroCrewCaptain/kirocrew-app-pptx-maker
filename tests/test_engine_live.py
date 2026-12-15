"""Against a real provisioned engine: LibreOffice gets a profile it can open.

kirodotdev/KiroCrew#15010. The engine before v0.21 handed LibreOffice its throwaway
profile as ``file:///`` plus the directory with its separators turned into ``/``. A
path with a space (a deck folder under ``C:\\tmp\\deck root``) or a Windows drive
gave a URI LibreOffice cannot open, so the PDF export behind every preview and
measurement failed and left the profile behind. The engine now passes
``Path(dir).resolve().as_uri()``. This app does not patch the engine, so the pin is
what fixes it, and these tests check the pinned engine itself.

They need the engine on disk, so they run only when
``KIROCREW_PPTX_LIVE_ENGINE_ROOT`` names a provisioned engine tree (the
``vendor/sdpm`` folder under the app's data folder, after **Set up PPTX Maker**).
The export test also needs LibreOffice, found on ``PATH`` or named by
``KIROCREW_PPTX_LIVE_SOFFICE``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from backend import paths

LIVE_ENGINE_ENV = "KIROCREW_PPTX_LIVE_ENGINE_ROOT"
LIVE_SOFFICE_ENV = "KIROCREW_PPTX_LIVE_SOFFICE"

_ROOT = os.environ.get(LIVE_ENGINE_ENV, "").strip()

pytestmark = pytest.mark.skipif(
    not _ROOT, reason=f"set {LIVE_ENGINE_ENV} to a provisioned engine tree to run these"
)

# Fixed snippets run inside the engine's own venv; the only inputs are argv paths.
_PROFILE_SNIPPET = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from sdpm.engine.preview.backend import LibreOfficeBackend\n"
    "cmd, _env = LibreOfficeBackend('soffice')._make_cmd('pdf', sys.argv[1], Path('deck.pptx'))\n"
    "print(json.dumps(cmd))\n"
)

_EXPORT_SNIPPET = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "import sdpm.api\n"
    "from sdpm.engine.preview.backend import LibreOfficeBackend\n"
    "deck_dir, template, soffice = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]\n"
    "deck = deck_dir / 'deck.json'\n"
    "deck.write_text(json.dumps({\n"
    "    'template': str(template),\n"
    "    'fonts': {'fullwidth': 'Arial', 'halfwidth': 'Arial'},\n"
    "    'defaultTextColor': '#333333',\n"
    "    'slides': [{'layout': 'Title Slide', 'placeholders': {'0': 'Deck root'}}],\n"
    "}), encoding='utf-8')\n"
    "sdpm.api.generate(deck, deck_dir / 'output.pptx')\n"
    "work = deck_dir / '_work'\n"
    "work.mkdir()\n"
    "ok = LibreOfficeBackend(soffice).export_pdf(\n"
    "    deck_dir / 'output.pptx', deck_dir / 'output.pdf', work_dir=work)\n"
    "print(json.dumps({'ok': ok, 'left': sorted(p.name for p in work.iterdir())}))\n"
)


def _engine_root() -> Path:
    return Path(_ROOT).expanduser().resolve()


def _run_in_engine(snippet: str, *argv: str, tmp_path: Path) -> subprocess.CompletedProcess:
    python = paths.venv_python(_engine_root())
    assert python.is_file(), f"no engine venv at {python}; run Set up PPTX Maker first"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    # The engine's user config lives here for the run, never in the machine's own.
    env["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    env["APPDATA"] = str(tmp_path / "config")
    return subprocess.run(  # noqa: S603 - test-only, fixed snippet, contained paths
        [str(python), "-c", snippet, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=env,
    )


def test_the_libreoffice_profile_is_a_file_uri_of_the_resolved_folder(tmp_path: Path) -> None:
    outdir = tmp_path / "deck root" / "_work" / "tmp profile"
    outdir.mkdir(parents=True)
    result = _run_in_engine(_PROFILE_SNIPPET, str(outdir), tmp_path=tmp_path)
    assert result.returncode == 0, result.stderr
    cmd = json.loads(result.stdout.strip().splitlines()[-1])
    profiles = [a for a in cmd if a.startswith("-env:UserInstallation=")]
    assert profiles == [f"-env:UserInstallation={outdir.resolve().as_uri()}"]
    # The space is percent-encoded, which the pre-fix spelling did not do.
    assert "%20" in profiles[0] and " " not in profiles[0]


def test_a_deck_under_a_folder_with_a_space_exports_to_pdf(tmp_path: Path) -> None:
    soffice = os.environ.get(LIVE_SOFFICE_ENV, "").strip() or shutil.which("soffice")
    if not soffice:
        pytest.skip(f"LibreOffice is not on PATH; set {LIVE_SOFFICE_ENV} to run this")
    template = _engine_root() / "sdpm" / "templates" / "blank-light.pptx"
    deck_dir = tmp_path / "deck root" / "decks" / "space deck"
    deck_dir.mkdir(parents=True)
    result = _run_in_engine(
        _EXPORT_SNIPPET, str(deck_dir), str(template), soffice, tmp_path=tmp_path
    )
    assert result.returncode == 0, result.stderr
    outcome = json.loads(result.stdout.strip().splitlines()[-1])
    assert outcome == {"ok": True, "left": []}, result.stderr
    with open(deck_dir / "output.pdf", "rb") as handle:
        assert handle.read(4) == b"%PDF"
