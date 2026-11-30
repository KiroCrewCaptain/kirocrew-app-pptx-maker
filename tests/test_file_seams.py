"""The file helpers ``_host`` takes from the gateway, and what runs without them.

``atomic_write`` and ``rmtree_force`` (App Kit level 7) are the gateway's own; the
level-21 ``replace_with_retry`` / ``rename_with_retry`` are feature-detected, so the
app still needs only level 20 and runs its own bounded retry below 21. None of these
is a security control, so the fallback is the same operation, never a refusal.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest import mock

import pytest

from backend import _fs, _host


class TestRetryNames:
    def test_below_level_21_the_apps_own_retry_runs(self, fake_host, tmp_path: Path) -> None:
        src, dst = tmp_path / "a", tmp_path / "b"
        src.write_text("x", encoding="utf-8")
        sdk = mock.Mock()
        fake_host.set("replace_with_retry", sdk)
        fake_host.set("rename_with_retry", sdk)
        _host.replace_with_retry(src, dst)
        assert dst.read_text(encoding="utf-8") == "x"
        sdk.assert_not_called()

    def test_at_level_21_the_gateways_names_run(self, fake_host, tmp_path: Path) -> None:
        fake_host.set("SDK_LEVEL", 21)
        replace, rename = mock.Mock(), mock.Mock()
        fake_host.set("replace_with_retry", replace)
        fake_host.set("rename_with_retry", rename)
        _host.replace_with_retry(tmp_path / "a", tmp_path / "b")
        _host.rename_with_retry(tmp_path / "c", tmp_path / "d")
        replace.assert_called_once_with(tmp_path / "a", tmp_path / "b")
        rename.assert_called_once_with(tmp_path / "c", tmp_path / "d")

    def test_a_level_21_gateway_without_the_names_still_retries(
        self, fake_host, tmp_path: Path
    ) -> None:
        fake_host.set("SDK_LEVEL", 21)
        src, dst = tmp_path / "a", tmp_path / "b"
        src.write_text("x", encoding="utf-8")
        _host.rename_with_retry(src, dst)
        assert dst.is_file() and not src.exists()


class TestTheAppsOwnRetry:
    def _held(self, times: int, winerror: int):
        state = {"left": times, "calls": 0}

        def rename(src: str, dst: str) -> None:
            state["calls"] += 1
            if state["left"]:
                state["left"] -= 1
                error = PermissionError(13, "The process cannot access the file")
                error.winerror = winerror  # type: ignore[attr-defined]
                raise error

        return rename, state

    def test_a_sharing_violation_on_windows_is_waited_out(self, monkeypatch) -> None:
        monkeypatch.setattr(_fs, "_WINDOWS", True)
        sleeps: list[float] = []
        monkeypatch.setattr(_fs.time, "sleep", sleeps.append)
        rename, state = self._held(3, 32)
        _fs._retry_sharing_window(rename, "a", "b")
        assert state["calls"] == 4
        # A capped, doubling backoff.
        assert sleeps == [0.05, 0.1, 0.2]

    def test_the_wait_is_bounded_and_the_last_error_is_raised(self, monkeypatch) -> None:
        monkeypatch.setattr(_fs, "_WINDOWS", True)
        sleeps: list[float] = []
        monkeypatch.setattr(_fs.time, "sleep", sleeps.append)
        rename, state = self._held(100, 5)
        with pytest.raises(PermissionError):
            _fs._retry_sharing_window(rename, "a", "b")
        assert state["calls"] == _fs._RETRY_ATTEMPTS
        assert max(sleeps) == _fs._RETRY_MAX_SECS
        assert sum(sleeps) < 3

    @pytest.mark.parametrize(
        ("windows", "winerror"), [(False, 32), (True, 2), (True, None)], ids=["posix", "other", "none"]
    )
    def test_anything_else_is_raised_at_once(self, monkeypatch, windows, winerror) -> None:
        monkeypatch.setattr(_fs, "_WINDOWS", windows)
        monkeypatch.setattr(_fs.time, "sleep", mock.Mock(side_effect=AssertionError("slept")))
        rename, state = self._held(1, winerror)
        with pytest.raises(PermissionError):
            _fs._retry_sharing_window(rename, "a", "b")
        assert state["calls"] == 1

    def test_rename_never_overwrites_where_the_os_refuses(self, tmp_path: Path) -> None:
        src, dst = tmp_path / "a", tmp_path / "b"
        src.mkdir()
        dst.mkdir()
        (dst / "keep").write_text("x", encoding="utf-8")
        with pytest.raises(OSError):
            _fs.rename_with_retry(src, dst)
        assert (dst / "keep").is_file()


class TestRmtreeForce:
    def test_the_gateways_removal_is_used(self, fake_host, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        (tree / "a").mkdir(parents=True)
        assert _host.rmtree_force(tree) is True
        assert str(tree) in fake_host.files.removals

    def test_without_it_a_read_only_tree_is_still_removed(self, fake_host, tmp_path: Path) -> None:
        fake_host.remove("rmtree_force")
        tree = tmp_path / "tree"
        (tree / "sub").mkdir(parents=True)
        locked = tree / "sub" / "locked.txt"
        locked.write_text("x", encoding="utf-8")
        os.chmod(locked, 0o444)
        assert _host.rmtree_force(tree) is True
        assert not tree.exists()

    def test_an_absent_tree_is_already_gone(self, fake_host, tmp_path: Path) -> None:
        fake_host.remove("rmtree_force")
        assert _host.rmtree_force(tmp_path / "never") is True

    def test_a_raising_gateway_removal_is_judged_from_the_filesystem(
        self, fake_host, tmp_path: Path
    ) -> None:
        fake_host.set("rmtree_force", mock.Mock(side_effect=RuntimeError("boom")))
        tree = tmp_path / "tree"
        tree.mkdir()
        assert _host.rmtree_force(tree) is False


class TestAtomicWrite:
    def test_the_gateways_writer_is_used(self, fake_host, tmp_path: Path) -> None:
        target = tmp_path / "state.json"
        _host.atomic_write(target, "{}\n")
        assert target.read_text(encoding="utf-8") == "{}\n"
        assert fake_host.files.writes == [str(target)]

    def test_without_it_the_apps_own_writer_runs(self, fake_host, tmp_path: Path) -> None:
        fake_host.remove("atomic_write")
        target = tmp_path / "state.json"
        _host.atomic_write(target, b"bytes")
        assert target.read_bytes() == b"bytes"
        assert fake_host.files.writes == []
