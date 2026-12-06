"""``GET /style`` is polled every 4 s while a style is open in the library.

Each call must not start an engine process to learn the style directories: they
come from the engine's environment and install paths, which do not change while
the gateway runs. The file's own content is still read on every call, so an edit
by the style agent reaches the page.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest import mock

import pytest

from backend import engine, library, paths

_LIBRARY_PANEL = Path(__file__).resolve().parents[1] / "ui" / "src" / "LibraryPanel.tsx"


def _style_poll_ms() -> int:
    """The open style's ``refetchInterval``, read from the page that sets it."""
    source = _LIBRARY_PANEL.read_text(encoding="utf-8")
    query = source[source.index("'style-html'") :]
    return int(re.search(r"refetchInterval:\s*(\d+)", query).group(1))


POLLS_PER_HOUR = 3600 * 1000 // _style_poll_ms()


@pytest.fixture(autouse=True)
def fresh_styles_dirs_cache():
    """Each test starts with no remembered style directories, whatever its env."""
    library._styles_dirs_cache.clear()
    yield
    library._styles_dirs_cache.clear()


@pytest.fixture
def styles_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "styles"
    directory.mkdir()
    (directory / "brand.html").write_text(
        '<html><body><div class="slide">v1</div></body></html>', encoding="utf-8"
    )
    return directory


@pytest.fixture
def snippet_calls(styles_dir: Path):
    """The engine boundary: the real ``load_lists`` runs over a counting stand-in."""
    payload = {"styles": [{"name": "brand"}], "templates": [], "stylesDirs": [str(styles_dir)]}
    with mock.patch.object(
        engine, "run_engine_snippet", return_value=engine.EngineResult(0, json.dumps(payload))
    ) as snippet:
        yield snippet


def test_polling_one_style_does_not_spawn_the_engine_each_time(snippet_calls) -> None:
    for _ in range(POLLS_PER_HOUR):
        assert library.style_html("brand") == (
            '<html><body><div class="slide">v1</div></body></html>'
        )
    assert snippet_calls.call_count == 1


def test_an_edit_between_polls_is_still_served(snippet_calls, styles_dir: Path) -> None:
    assert "v1" in (library.style_html("brand") or "")
    (styles_dir / "brand.html").write_text(
        '<html><body><div class="slide">v2</div></body></html>', encoding="utf-8"
    )
    assert "v2" in (library.style_html("brand") or "")


def test_a_style_added_between_polls_is_found(snippet_calls, styles_dir: Path) -> None:
    assert library.style_html("later") is None
    (styles_dir / "later.html").write_text(
        '<html><body><div class="slide">new</div></body></html>', encoding="utf-8"
    )
    assert "new" in (library.style_html("later") or "")


def test_a_not_ready_engine_is_asked_again_once_it_is_ready(styles_dir: Path) -> None:
    ready = engine.EngineResult(
        0, json.dumps({"styles": [], "templates": [], "stylesDirs": [str(styles_dir)]})
    )
    with mock.patch.object(engine, "run_engine_snippet", side_effect=[None, ready]) as snippet:
        assert library.style_html("brand") is None
        assert "v1" in (library.style_html("brand") or "")
    assert snippet.call_count == 2


@pytest.mark.parametrize("var", ["SDPM_STYLES_DIR", "XDG_CONFIG_HOME", "APPDATA"])
def test_a_changed_folder_variable_is_asked_again(
    var: str, snippet_calls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    library.style_html("brand")
    library.style_html("brand")
    assert snippet_calls.call_count == 1
    monkeypatch.setenv(var, str(tmp_path / "elsewhere"))
    library.style_html("brand")
    assert snippet_calls.call_count == 2


def test_a_changed_home_folder_is_asked_again(
    snippet_calls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    library.style_html("brand")
    assert snippet_calls.call_count == 1
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "other-home"))
    library.style_html("brand")
    assert snippet_calls.call_count == 2


def test_bundled_styles_appearing_is_asked_again(snippet_calls) -> None:
    library.style_html("brand")
    assert snippet_calls.call_count == 1
    (paths.engine_skill_dir() / "references" / "examples" / "styles").mkdir(parents=True)
    library.style_html("brand")
    assert snippet_calls.call_count == 2
