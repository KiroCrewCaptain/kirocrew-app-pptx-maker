"""Finding the user's own LibreOffice, wherever its installer put it, and linking it.

The engine looks for ``soffice`` only on its MCP server's ``PATH``, and most installers
leave ``PATH`` alone: the macOS ``.dmg`` lands in ``/Applications``, the official Linux
rpm set under ``/opt/libreoffice<ver>``. Discovery tries ``PATH``, then each fixed
install location for this OS, then the owner's own setting; the platform flags are
monkeypatched and every candidate is a temp file, so the answers are the same on
every CI shard whatever the runner has installed.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from backend import _compat as platform_compat
from backend import engine, paths, preview_tools, soffice


def _program(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho LibreOffice\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def no_path_soffice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "host_dep_path", lambda name: None)


def test_one_on_the_servers_path_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "host_dep_path", lambda name: "/usr/bin/soffice")
    assert soffice.discover() == soffice.Found("/usr/bin/soffice", soffice.SOURCE_PATH)


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX install roots")
def test_the_macos_dmg_install_is_found(monkeypatch, tmp_path: Path, no_path_soffice) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_compat, "IS_MACOS", True)
    root = tmp_path / "Applications"
    monkeypatch.setattr(soffice, "_MACOS_ROOTS", (str(root),))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert soffice.discover() is None
    user_app = _program(tmp_path / "home" / "Applications" / soffice._MACOS_APP)
    assert soffice.discover() == soffice.Found(str(user_app), soffice.SOURCE_INSTALL)
    system_app = _program(root / soffice._MACOS_APP)
    assert soffice.discover() == soffice.Found(str(system_app), soffice.SOURCE_INSTALL)


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX install roots")
def test_the_newest_opt_install_is_found_after_the_distribution_ones(
    monkeypatch, tmp_path: Path, no_path_soffice
) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_compat, "IS_MACOS", False)
    lib = tmp_path / "usr" / "lib" / "libreoffice" / "program"
    monkeypatch.setattr(soffice, "_LINUX_PROGRAM_DIRS", (str(lib),))
    monkeypatch.setattr(
        soffice, "_LINUX_OPT_GLOB", str(tmp_path / "opt" / "libreoffice*" / "program")
    )
    _program(tmp_path / "opt" / "libreoffice7.6" / "program" / "soffice")
    newest = _program(tmp_path / "opt" / "libreoffice26.8" / "program" / "soffice")
    _program(tmp_path / "opt" / "libreoffice25.2" / "program" / "soffice")
    assert soffice.discover() == soffice.Found(str(newest), soffice.SOURCE_INSTALL)
    packaged = _program(lib / "soffice")
    assert soffice.discover().path == str(packaged)


def test_a_windows_install_root_is_found(monkeypatch, tmp_path: Path, no_path_soffice) -> None:
    root = tmp_path / "LibreOffice" / "program"
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(engine, "_SOFFICE_WINDOWS_DIRS", (str(root),))
    assert soffice.discover() is None
    exe = root / "soffice.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    assert soffice.discover() == soffice.Found(str(exe), soffice.SOURCE_INSTALL)


def test_a_windows_soffice_exe_runs_through_the_console_program_beside_it(
    monkeypatch, tmp_path: Path, no_path_soffice
) -> None:
    """``soffice.exe`` never answers with its output piped; ``soffice.com`` does."""
    root = tmp_path / "LibreOffice" / "program"
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(engine, "_SOFFICE_WINDOWS_DIRS", (str(root),))
    root.mkdir(parents=True)
    exe = root / "soffice.exe"
    exe.write_bytes(b"MZ")
    assert soffice.discover() == soffice.Found(str(exe), soffice.SOURCE_INSTALL)
    com = root / "soffice.com"
    com.write_bytes(b"MZ")
    assert soffice.discover() == soffice.Found(str(com), soffice.SOURCE_INSTALL)
    # The owner's setting names the .exe too, and is listed once, as the .com.
    own = tmp_path / "D" / "LibreOffice" / "program"
    own.mkdir(parents=True)
    (own / "soffice.exe").write_bytes(b"MZ")
    (own / "soffice.com").write_bytes(b"MZ")
    found = soffice.candidates(str(own / "soffice.exe"))
    assert found[-1] == soffice.Found(str(own / "soffice.com"), soffice.SOURCE_OWNER)
    assert len(found) == 2


def test_the_console_program_is_only_swapped_on_windows(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "soffice.exe").write_bytes(b"MZ")
    (tmp_path / "soffice.com").write_bytes(b"MZ")
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    assert soffice.console_entry(str(tmp_path / "soffice.exe")) == str(tmp_path / "soffice.exe")
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    assert soffice.console_entry(str(tmp_path / "soffice.exe")) == str(tmp_path / "soffice.com")
    assert soffice.console_entry(str(tmp_path / "soffice")) == str(tmp_path / "soffice")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bits")
def test_the_owner_path_comes_last(monkeypatch, tmp_path: Path, no_path_soffice) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_compat, "IS_MACOS", False)
    monkeypatch.setattr(soffice, "_LINUX_PROGRAM_DIRS", ())
    monkeypatch.setattr(soffice, "_LINUX_OPT_GLOB", str(tmp_path / "none*"))
    own = _program(tmp_path / "D" / "LibreOffice" / "program" / "soffice")
    assert soffice.discover(str(own)) == soffice.Found(str(own), soffice.SOURCE_OWNER)
    assert soffice.discover(str(tmp_path / "gone" / "soffice")) is None


class TestOwnerPath:
    @pytest.fixture
    def program(self, tmp_path: Path) -> Path:
        name = "soffice.exe" if sys.platform == "win32" else "soffice"
        return _program(tmp_path / "lo" / "program" / name)

    def test_a_real_program_is_accepted(self, program: Path) -> None:
        assert soffice.validate_owner_path(str(program)) == (str(program), "")

    @pytest.mark.parametrize(
        ("value", "why"),
        [
            ("", "empty"),
            ("soffice", "must be absolute"),
            ("/tmp/lo\x00/soffice", "empty or not a usable path"),
        ],
    )
    def test_a_value_that_is_not_one_absolute_path_is_refused(self, value: str, why: str) -> None:
        path, reason = soffice.validate_owner_path(value)
        assert path is None and why in reason

    def test_a_command_line_is_refused(self, program: Path) -> None:
        path, reason = soffice.validate_owner_path(f"{program} --convert-to pdf")
        assert path is None

    def test_another_program_is_refused(self, tmp_path: Path) -> None:
        other = _program(tmp_path / "bin" / ("cmd.exe" if sys.platform == "win32" else "sh"))
        path, reason = soffice.validate_owner_path(str(other))
        assert path is None and "soffice" in reason

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        path, reason = soffice.validate_owner_path(str(tmp_path / "nowhere" / "soffice"))
        assert path is None and "no file" in reason

    def test_a_folder_is_refused(self, tmp_path: Path) -> None:
        folder = tmp_path / "soffice"
        folder.mkdir()
        path, _reason = soffice.validate_owner_path(str(folder))
        assert path is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bits")
    def test_a_file_that_cannot_run_is_refused(self, tmp_path: Path) -> None:
        plain = tmp_path / "lo" / "soffice"
        plain.parent.mkdir(parents=True)
        plain.write_text("text", encoding="utf-8")
        plain.chmod(0o644)
        path, reason = soffice.validate_owner_path(str(plain))
        assert path is None and "cannot be run" in reason

    def test_a_sensitive_path_is_refused(self, tmp_path: Path) -> None:
        hidden = _program(tmp_path / ".ssh" / "soffice")
        path, _reason = soffice.validate_owner_path(str(hidden))
        assert path is None

    def test_a_link_to_the_program_is_accepted(self, program: Path, tmp_path: Path) -> None:
        link = tmp_path / "bin" / program.name
        link.parent.mkdir()
        try:
            link.symlink_to(program)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks need a privilege here")
        assert soffice.validate_owner_path(str(link)) == (str(link), "")


class TestLauncher:
    def test_the_posix_launcher_forwards_every_argument(self, monkeypatch) -> None:
        monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
        target = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
        ok, _message = preview_tools.write_soffice_launcher(target)
        assert ok
        launcher = paths.preview_tools_bin() / "soffice"
        assert launcher.read_text(encoding="utf-8") == (f'#!/bin/sh\nexec {target} "$@"\n')
        if os.name != "nt":
            assert stat.S_IMODE(launcher.stat().st_mode) == 0o700

    def test_a_path_with_spaces_is_quoted_for_the_shell(self, monkeypatch) -> None:
        monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
        ok, _ = preview_tools.write_soffice_launcher("/opt/Libre Office $x/program/soffice")
        assert ok
        body = (paths.preview_tools_bin() / "soffice").read_text(encoding="utf-8")
        assert "exec '/opt/Libre Office $x/program/soffice' \"$@\"" in body

    def test_the_windows_launcher_is_an_exe_running_the_engine_python(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
        python = tmp_path / "venv" / "python.exe"
        python.parent.mkdir()
        python.write_bytes(b"MZ")
        monkeypatch.setattr(preview_tools, "_engine_python", lambda: python)
        monkeypatch.setattr(preview_tools, "_launcher_stub", lambda: b"MZ stub")
        target = r"D:\LibreOffice\program\soffice.exe"
        ok, _ = preview_tools.write_soffice_launcher(target)
        assert ok
        data = (paths.preview_tools_bin() / "soffice.exe").read_bytes()
        assert data.startswith(b"MZ stub" + f'#!"{python}"\r\n'.encode("utf-8"))
        assert repr(target).encode("utf-8") in data

    def test_the_launcher_is_removed_again(self, monkeypatch) -> None:
        monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
        preview_tools.write_soffice_launcher("/opt/soffice")
        preview_tools.remove_soffice_launcher()
        assert not (paths.preview_tools_bin() / "soffice").exists()

    def test_deps_report_a_linked_libreoffice_as_present_and_not_the_apps(
        self, monkeypatch
    ) -> None:
        from backend import routes

        managed = str(paths.preview_tools_bin())
        monkeypatch.setattr(
            engine,
            "optional_dep_path",
            lambda name: os.path.join(managed, name),
        )
        deps = routes._deps_status()
        assert deps["present"] == {"soffice": True, "pdftoppm": True}
        assert deps["managed"] == {"soffice": False, "pdftoppm": True}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bits")
def test_every_copy_is_listed_once_in_order(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_compat, "IS_MACOS", False)
    lib = tmp_path / "usr" / "lib" / "libreoffice" / "program"
    monkeypatch.setattr(soffice, "_LINUX_PROGRAM_DIRS", (str(lib),))
    monkeypatch.setattr(
        soffice, "_LINUX_OPT_GLOB", str(tmp_path / "opt" / "libreoffice*" / "program")
    )
    packaged = _program(lib / "soffice")
    opt = _program(tmp_path / "opt" / "libreoffice26.8" / "program" / "soffice")
    monkeypatch.setattr(engine, "host_dep_path", lambda name: str(packaged))
    found = soffice.candidates(str(opt))
    assert found == [
        soffice.Found(str(packaged), soffice.SOURCE_PATH),
        soffice.Found(str(opt), soffice.SOURCE_INSTALL),
    ]
