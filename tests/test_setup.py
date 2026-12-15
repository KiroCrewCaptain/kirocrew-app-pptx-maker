"""The one-click setup runner: order, resume, saved state, refusals and "ready".

The steps themselves are replaced here by small fakes (the real ones are covered by
their own modules' tests: provisioning, the icon packs, LibreOffice discovery), except
where a step's own checks are the subject (preflight, verify, pdftoppm, soffice). What
is pinned is the runner's contract:

* the steps run in order and stop at the first REQUIRED failure;
* a re-run re-checks the steps that passed and resumes at the one that failed;
* every outcome is saved to ``setup-state.json`` and survives a restart, and a step a
  dead process left "running" reads as interrupted;
* a sandbox refusal or a crash becomes that step's error, with its cause;
* ``ready`` needs every required step AND the engine verified on this venv.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import pytest

from backend import _host, engine, paths, preview_tools, setup, soffice
from backend import setup_state as ss

STEPS = list(ss.STEPS)


class Steps:
    """Fake steps: each records its call and answers from :attr:`outcomes`."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.outcomes: dict[str, Callable[[], setup.StepOutcome]] = {}
        self.still: dict[str, bool] = {}

    def table(self) -> dict[str, tuple[Any, Any]]:
        def make(step: str):
            def fn(state, *, force_icons: bool) -> setup.StepOutcome:
                self.calls.append(step)
                answer = self.outcomes.get(step)
                return answer() if answer else setup.StepOutcome(ss.DONE, log=f"{step} ok")

            def still_done(state, **_kw) -> bool:
                return self.still.get(step, False) and state["steps"][step]["state"] == ss.DONE

            return fn, still_done

        return {step: make(step) for step in STEPS}


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> Steps:
    fake = Steps()
    monkeypatch.setattr(setup, "_STEPS", fake.table())
    return fake


def _run(**kwargs: Any) -> dict[str, Any]:
    assert setup.try_start()
    setup.run(**kwargs)
    assert not setup.is_running()
    return setup.snapshot()


def _states(snapshot: dict[str, Any]) -> dict[str, str]:
    return {s["id"]: s["state"] for s in snapshot["steps"]}


def _fail(error: str, code: str = setup.HINT_RETRY) -> Callable[[], setup.StepOutcome]:
    return lambda: setup._failed(error, code)


class TestOrderAndResume:
    def test_every_step_runs_once_in_order(self, steps: Steps) -> None:
        snapshot = _run()
        assert steps.calls == STEPS
        assert set(_states(snapshot).values()) == {ss.DONE}

    def test_a_required_failure_stops_the_run_with_its_cause(self, steps: Steps) -> None:
        steps.outcomes["verify"] = _fail("ModuleNotFoundError: No module named 'pptx'", "rebuild")
        snapshot = _run()
        assert steps.calls == ["preflight", "engine", "verify"]
        states = _states(snapshot)
        assert states["verify"] == ss.ERROR
        assert states["pdftoppm"] == ss.PENDING
        verify = next(s for s in snapshot["steps"] if s["id"] == "verify")
        assert verify["error"] == "ModuleNotFoundError: No module named 'pptx'"
        assert verify["hint"] == {"code": "rebuild"}
        assert snapshot["ready"] is False

    def test_a_retry_resumes_at_the_failed_step(self, steps: Steps) -> None:
        steps.outcomes["icons"] = _fail("the material icon download was refused", "network")
        _run()
        steps.calls.clear()
        steps.outcomes.pop("icons")
        steps.still.update({"engine": True, "verify": True, "pdftoppm": True})
        snapshot = _run()
        # The passed steps are only re-checked; the failed one and those after run.
        assert steps.calls == ["preflight", "icons", "soffice"]
        assert set(_states(snapshot).values()) == {ss.DONE}

    def test_an_optional_failure_does_not_stop_the_run(self, steps: Steps) -> None:
        steps.outcomes["soffice"] = lambda: setup.StepOutcome(
            ss.MISSING, error="LibreOffice is not installed", hint={"code": "soffice_download"}
        )
        snapshot = _run()
        assert _states(snapshot)["soffice"] == ss.MISSING

    def test_a_second_start_while_one_runs_is_refused(self) -> None:
        assert setup.try_start()
        try:
            assert setup.try_start() is False
            assert setup.is_running()
        finally:
            with setup._lock:
                setup._running = False


class TestSavedState:
    def test_every_outcome_is_saved_through_atomic_write(self, steps: Steps, fake_host) -> None:
        steps.outcomes["engine"] = _fail("REFUSING the engine archive: timeout", "network")
        _run()
        saved = json.loads(ss.state_path().read_text(encoding="utf-8"))
        assert saved["steps"]["engine"]["state"] == ss.ERROR
        assert "timeout" in saved["steps"]["engine"]["error"]
        assert str(ss.state_path()) in fake_host.files.writes

    def test_a_failed_last_save_still_shows_the_real_cause(
        self, steps: Steps, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A full disk can refuse the save after a step fails; the file then still says
        "running", and the cause must not turn into "interrupted" when the run ends."""
        real_save = ss.save

        def save_until_the_engine_finishes(state: dict[str, Any]) -> None:
            if state["steps"]["engine"]["state"] in (ss.PENDING, ss.RUNNING):
                real_save(state)

        monkeypatch.setattr(ss, "save", save_until_the_engine_finishes)
        steps.outcomes["engine"] = _fail("OSError: [Errno 28] No space left on device")
        engine_view = next(s for s in _run()["steps"] if s["id"] == "engine")
        assert engine_view["state"] == ss.ERROR
        assert "No space left on device" in engine_view["error"]

    def test_the_state_survives_a_restart(self, steps: Steps) -> None:
        steps.outcomes["engine"] = _fail("boom")
        _run()
        # A new gateway process: no live run, only the file.
        with setup._lock:
            setup._live = None
        assert _states(setup.snapshot())["engine"] == ss.ERROR

    def test_a_step_a_dead_process_left_running_reads_as_interrupted(self, steps: Steps) -> None:
        state = ss.blank()
        state["steps"]["engine"].update(state=ss.RUNNING, startedAt=1.0)
        ss.save(state)
        engine_view = next(s for s in setup.snapshot()["steps"] if s["id"] == "engine")
        assert engine_view["state"] == ss.ERROR
        assert engine_view["error"] == setup.INTERRUPTED
        assert engine_view["hint"] == {"code": setup.HINT_RETRY}
        # And the next run starts it over.
        _run()
        assert "engine" in steps.calls

    def test_a_malformed_state_file_reads_as_nothing_set_up(self) -> None:
        ss.state_path().parent.mkdir(parents=True, exist_ok=True)
        ss.state_path().write_text("{not json", encoding="utf-8")
        assert set(_states(setup.snapshot()).values()) == {ss.PENDING}

    def test_a_long_error_and_log_are_kept_as_their_tails(self, steps: Steps) -> None:
        cause = "x" * (2 * ss.ERROR_TAIL_CHARS) + "the cause"
        steps.outcomes["preflight"] = lambda: setup.StepOutcome(
            ss.ERROR, error=cause, hint={"code": "retry"}, log="y" * (3 * ss.LOG_TAIL_CHARS)
        )
        snapshot = _run()
        preflight = snapshot["steps"][0]
        assert preflight["error"].endswith("the cause")
        assert len(preflight["error"]) == ss.ERROR_TAIL_CHARS
        assert len(preflight["log"]) == ss.LOG_TAIL_CHARS


class TestRefusals:
    def test_a_sandbox_refusal_is_the_steps_error_with_its_cause(self, steps: Steps) -> None:
        def refused() -> setup.StepOutcome:
            raise _host.SandboxUnavailableError(
                "unprivileged user namespaces are restricted", kind="no_backend"
            )

        steps.outcomes["preflight"] = refused
        snapshot = _run()
        preflight = snapshot["steps"][0]
        assert preflight["state"] == ss.ERROR
        assert "unprivileged user namespaces are restricted" in preflight["error"]
        assert "no_backend" in preflight["error"]
        assert preflight["hint"] == {"code": setup.HINT_SANDBOX}
        assert steps.calls == ["preflight"]

    def test_a_crashing_step_is_its_own_error(self, steps: Steps) -> None:
        def crash() -> setup.StepOutcome:
            raise KeyError("detail")

        steps.outcomes["pdftoppm"] = crash
        snapshot = _run()
        assert next(s for s in snapshot["steps"] if s["id"] == "pdftoppm")["error"] == (
            "KeyError: 'detail'"
        )

    def test_a_failed_step_is_audited_with_its_cause(self, steps: Steps, app_ctx) -> None:
        steps.outcomes["icons"] = _fail("the aws icon pack could not be replaced", "in_use")
        _run()
        (row,) = [r for r in app_ctx.audit.rows if r["outcome"] == "failed"]
        assert row["operation"] == "pptx-maker.setup"
        assert row["resources"] == "icons"
        assert "could not be replaced" in row["error"]


class TestReady:
    def test_ready_needs_the_steps_and_a_verified_engine(self, steps: Steps) -> None:
        with mock.patch.object(engine, "engine_status", return_value={"ready": False}):
            assert _run()["ready"] is False
        with (
            mock.patch.object(engine, "engine_status", return_value={"ready": True}),
            mock.patch.object(setup, "_icons_still_done", return_value=True),
        ):
            assert setup.snapshot()["ready"] is True

    def test_icons_removed_after_setup_are_not_ready(self, steps: Steps) -> None:
        _run()
        with (
            mock.patch.object(engine, "engine_status", return_value={"ready": True}),
            mock.patch.object(setup, "_icons_still_done", return_value=False),
        ):
            assert setup.snapshot()["ready"] is False

    def test_a_missing_libreoffice_does_not_block_ready(self, steps: Steps) -> None:
        steps.outcomes["soffice"] = lambda: setup.StepOutcome(ss.MISSING, hint={"code": "x"})
        _run()
        with (
            mock.patch.object(engine, "engine_status", return_value={"ready": True}),
            mock.patch.object(setup, "_icons_still_done", return_value=True),
        ):
            assert setup.snapshot()["ready"] is True


# ── the steps' own checks ───────────────────────────────────────────────────


class TestPreflight:
    def test_no_verified_download_asks_for_an_update(self, app_ctx, monkeypatch) -> None:
        monkeypatch.setattr(type(app_ctx), "verified_download", None)
        outcome = setup._step_preflight(ss.blank(), force_icons=False)
        assert outcome.state == ss.ERROR
        assert outcome.hint == {"code": setup.HINT_UPDATE}

    def test_no_sandboxed_launch_asks_for_an_update(self, fake_host) -> None:
        fake_host.remove("run_sandboxed")
        outcome = setup._step_preflight(ss.blank(), force_icons=False)
        assert outcome.hint == {"code": setup.HINT_UPDATE}

    def test_too_little_disk_names_what_it_needs(self, monkeypatch) -> None:
        monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: mock.Mock(free=10 * (1 << 20)))
        outcome = setup._step_preflight(ss.blank(), force_icons=False)
        assert outcome.state == ss.ERROR
        assert "only 10 MB is free" in outcome.error
        assert outcome.hint == {"code": setup.HINT_DISK, "need": "1024 MB"}

    def test_the_sandbox_probe_runs_uv_in_strict_mode(self, fake_host, monkeypatch) -> None:
        monkeypatch.setattr(setup.provision, "resolve_uv", lambda: sys.executable)
        monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: mock.Mock(free=1 << 40))
        outcome = setup._step_preflight(ss.blank(), force_icons=False)
        # The interpreter stands in for uv: `--version` exits 0 and prints a line.
        assert outcome.state == ss.DONE, outcome.error
        (call,) = fake_host.sandbox.calls
        assert call.argv == [sys.executable, "--version"]
        assert call.mode == "strict"
        assert call.kwargs["strip_python_env"] is True

    def test_a_failing_probe_keeps_its_output(self, monkeypatch) -> None:
        monkeypatch.setattr(setup.provision, "resolve_uv", lambda: "/opt/uv")
        monkeypatch.setattr(setup.shutil, "disk_usage", lambda path: mock.Mock(free=1 << 40))
        monkeypatch.setattr(
            setup,
            "_run_tool",
            lambda argv, timeout: (1, "bwrap: setting up uid map: Permission denied"),
        )
        outcome = setup._step_preflight(ss.blank(), force_icons=False)
        assert outcome.hint == {"code": setup.HINT_SANDBOX}
        assert "setting up uid map: Permission denied" in outcome.error


class TestVerify:
    @pytest.fixture
    def engine_tree(self, monkeypatch, tmp_path: Path) -> Path:
        skill = tmp_path / "skill"
        (skill / "templates").mkdir(parents=True)
        (skill / "templates" / "blank-light.pptx").write_bytes(b"PK\x03\x04")
        python = tmp_path / "python"
        python.write_text("", encoding="utf-8")
        monkeypatch.setattr(paths, "engine_skill_dir", lambda: skill)
        monkeypatch.setattr(paths, "engine_python", lambda: python)
        return tmp_path

    def _snippet(self, *, ok: bool):
        def run(snippet, argv, *, timeout):
            assert snippet == setup._VERIFY_SNIPPET
            work = Path(argv[0])
            if ok:
                (work / "sample.pptx").write_bytes(b"PK\x03\x04deck")
                (work / "sample.pdf").write_bytes(b"%PDF-1.7")
                return engine.EngineResult(0, '{"slides": 1, "pil": "12.2.0"}')
            return engine.EngineResult(1, "", "ModuleNotFoundError: No module named 'mcp'")

        return run

    def test_a_passing_build_records_the_venv_fingerprint(self, engine_tree, monkeypatch) -> None:
        monkeypatch.setattr(engine, "run_engine_snippet", self._snippet(ok=True))
        monkeypatch.setattr(engine, "venv_fingerprint", lambda root: "f" * 64)
        state = ss.blank()
        outcome = setup._step_verify(state, force_icons=False)
        assert outcome.state == ss.DONE
        assert state["verified"]["fingerprint"] == "f" * 64

    def test_a_failing_build_keeps_its_output_and_asks_for_a_rebuild(
        self, engine_tree, monkeypatch
    ) -> None:
        monkeypatch.setattr(engine, "run_engine_snippet", self._snippet(ok=False))
        state = ss.blank()
        outcome = setup._step_verify(state, force_icons=False)
        assert outcome.state == ss.ERROR
        assert "No module named 'mcp'" in outcome.error
        assert outcome.hint == {"code": setup.HINT_REBUILD}
        # The next run rebuilds the venv before testing it again.
        assert state["steps"]["engine"]["detail"]["rebuild"] is True
        assert not state["verified"]

    def test_the_snippet_imports_what_the_mcp_server_needs(self) -> None:
        # `server_acp.py` builds its server on `mcp.server.mcpserver.MCPServer` (mcp 2.x).
        for name in ("import sdpm", "from mcp.server.mcpserver import MCPServer", "pypdfium2", "PIL"):
            assert name in setup._VERIFY_SNIPPET
        assert "sdpm.api.generate(" in setup._VERIFY_SNIPPET


class TestPdftoppm:
    def test_the_tool_the_engine_will_run_renders_the_sample(
        self, monkeypatch, tmp_path: Path, app_ctx
    ) -> None:
        work = setup._sample_dir()
        work.mkdir(parents=True)
        (work / "sample.pdf").write_bytes(b"%PDF-1.7")
        monkeypatch.setattr(preview_tools, "install_pdftoppm", lambda: (True, "pdftoppm is ready"))
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: "/usr/bin/pdftoppm")
        seen: list[list[str]] = []

        def run_tool(argv, *, timeout):
            seen.append(argv)
            (Path(argv[-1]).parent / "page-1.png").write_bytes(b"\x89PNG")
            return 0, ""

        monkeypatch.setattr(setup, "_run_tool", run_tool)
        outcome = setup._step_pdftoppm(ss.blank(), force_icons=False)
        assert outcome.state == ss.DONE, outcome.error
        assert seen == [
            [
                "/usr/bin/pdftoppm",
                "-png",
                "-scale-to",
                "64",
                str(work / "sample.pdf"),
                str(work / "page"),
            ]
        ]

    def test_a_render_that_writes_nothing_fails_with_the_tools_words(
        self, monkeypatch, app_ctx
    ) -> None:
        work = setup._sample_dir()
        work.mkdir(parents=True)
        (work / "sample.pdf").write_bytes(b"%PDF-1.7")
        monkeypatch.setattr(preview_tools, "install_pdftoppm", lambda: (True, "ok"))
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: "/x/pdftoppm")
        monkeypatch.setattr(setup, "_run_tool", lambda argv, timeout: (1, "pdftoppm shim: boom"))
        outcome = setup._step_pdftoppm(ss.blank(), force_icons=False)
        assert outcome.state == ss.ERROR
        assert "pdftoppm shim: boom" in outcome.error

    def test_a_sample_pdf_that_cannot_be_written_hints_retry(self, monkeypatch, app_ctx) -> None:
        """No rebuild flag is set here, so the hint must not promise one."""
        monkeypatch.setattr(preview_tools, "install_pdftoppm", lambda: (True, "ok"))
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: "/usr/bin/pdftoppm")
        monkeypatch.setattr(
            engine,
            "run_engine_snippet",
            lambda snippet, argv, *, timeout: engine.EngineResult(1, "", "OSError: read-only"),
        )
        state = ss.blank()
        outcome = setup._step_pdftoppm(state, force_icons=False)
        assert outcome.state == ss.ERROR
        assert "the sample PDF could not be written: OSError: read-only" in outcome.error
        assert outcome.hint == {"code": setup.HINT_RETRY}
        assert not state["steps"]["engine"]["detail"].get("rebuild")

    def test_a_launcher_left_by_an_earlier_engine_layout_is_rewritten(
        self, monkeypatch, app_ctx
    ) -> None:
        """A managed launcher that still names the previous engine interpreter is an
        executable file, so it reads as installed, but every thumbnail fails with it.
        The step is not "still done" then, so a setup run rewrites it."""
        state = ss.blank()
        state["steps"]["pdftoppm"]["state"] = ss.DONE
        managed = str(setup.paths.preview_tools_bin() / "pdftoppm")
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: managed)
        monkeypatch.setattr(preview_tools, "pdftoppm_installed", lambda: True)
        monkeypatch.setattr(preview_tools, "pdftoppm_current", lambda: True)
        assert setup._pdftoppm_still_done(state) is True
        monkeypatch.setattr(preview_tools, "pdftoppm_current", lambda: False)
        assert setup._pdftoppm_still_done(state) is False
        # A poppler the host has is not this app's launcher, so it is not re-checked.
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: "/usr/bin/pdftoppm")
        assert setup._pdftoppm_still_done(state) is True


class TestIconsStep:
    def test_the_step_records_the_folder_the_install_used(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(
            setup.icon_packs,
            "install",
            lambda **_kw: setup.icon_packs.InstallOutcome(
                True, {"aws": "done", "material": "done"}, target=tmp_path / "assets"
            ),
        )
        # Asked once by the install, never again by the step.
        monkeypatch.setattr(
            setup.icon_packs, "target_dir", mock.Mock(side_effect=AssertionError("asked twice"))
        )
        outcome = setup._step_icons(ss.blank(), force_icons=False)
        assert outcome.state == ss.DONE
        assert outcome.detail["target"] == str(tmp_path / "assets")

    def test_a_record_with_no_folder_is_never_still_done(self, monkeypatch) -> None:
        monkeypatch.setattr(
            setup.icon_packs, "provisioned", lambda target, tag: {"aws": True, "material": True}
        )
        monkeypatch.setattr(engine, "engine_tag", lambda: "v0.3.8")
        state = ss.blank()
        state["steps"]["icons"].update(state=ss.DONE, detail={"target": ""})
        assert setup._icons_still_done(state, force_icons=False) is False
        state["steps"]["icons"]["detail"] = {"target": "/somewhere/assets"}
        assert setup._icons_still_done(state, force_icons=False) is True


class TestSoffice:
    def test_missing_carries_the_hosts_install_hint(self, monkeypatch) -> None:
        monkeypatch.setattr(soffice, "candidates", lambda owner: [])
        hint = {"code": preview_tools.HINT_COMMAND, "command": "brew install --cask libreoffice"}
        monkeypatch.setattr(preview_tools, "soffice_hint_for_host", lambda: hint)
        outcome = setup._step_soffice(ss.blank(), force_icons=False)
        assert outcome.state == ss.MISSING
        assert outcome.hint == hint

    def test_one_found_off_path_is_self_tested_then_linked(self, monkeypatch) -> None:
        found = soffice.Found("/Applications/LibreOffice.app/Contents/MacOS/soffice", "install")
        monkeypatch.setattr(soffice, "candidates", lambda owner: [found])
        argv_seen: list[list[str]] = []

        def run_tool(argv, *, timeout):
            argv_seen.append(argv)
            return 0, "LibreOffice 26.8.2.2 a1b2c3"

        monkeypatch.setattr(setup, "_run_tool", run_tool)
        linked: list[str] = []
        monkeypatch.setattr(
            preview_tools,
            "write_soffice_launcher",
            lambda target: (linked.append(target), (True, "ok"))[1],
        )
        state = ss.blank()
        outcome = setup._step_soffice(state, force_icons=False)
        assert outcome.state == ss.DONE
        assert argv_seen == [[found.path, "--headless", "--version"]]
        assert linked == [found.path]
        assert outcome.detail["version"] == "LibreOffice 26.8.2.2 a1b2c3"

    def test_a_copy_that_does_not_start_is_an_error_with_its_output(self, monkeypatch) -> None:
        found = soffice.Found("/opt/libreoffice26.8/program/soffice", "install")
        monkeypatch.setattr(soffice, "candidates", lambda owner: [found])
        monkeypatch.setattr(
            setup,
            "_run_tool",
            lambda argv, timeout: (1, "error while loading shared libraries: libXinerama.so.1"),
        )
        outcome = setup._step_soffice(ss.blank(), force_icons=False)
        assert outcome.state == ss.ERROR
        assert "libXinerama" in outcome.error
        assert outcome.hint == {"code": setup.HINT_SOFFICE_BROKEN}

    def test_one_on_path_needs_no_launcher(self, monkeypatch) -> None:
        monkeypatch.setattr(
            soffice, "candidates", lambda owner: [soffice.Found("/usr/bin/soffice", "path")]
        )
        monkeypatch.setattr(setup, "_run_tool", lambda argv, timeout: (0, "LibreOffice 7.6"))
        removed: list[bool] = []
        monkeypatch.setattr(preview_tools, "remove_soffice_launcher", lambda: removed.append(True))
        assert setup._step_soffice(ss.blank(), force_icons=False).state == ss.DONE
        assert removed == [True]

    def test_the_same_copy_is_not_started_again(self, monkeypatch) -> None:
        found = soffice.Found("/usr/bin/soffice", "path")
        monkeypatch.setattr(soffice, "candidates", lambda owner: [found])
        monkeypatch.setattr(setup, "_run_tool", mock.Mock(side_effect=AssertionError("ran")))
        state = ss.blank()
        state["steps"]["soffice"].update(
            state=ss.DONE, detail={"path": found.path, "version": "LibreOffice 7.6"}
        )
        assert setup._step_soffice(state, force_icons=False).state == ss.DONE


class TestRunTool:
    def test_a_timeout_is_a_failed_run_not_an_exception(self, monkeypatch) -> None:
        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

        monkeypatch.setattr(_host, "run_sandboxed", slow)
        code, out = setup._run_tool(["/opt/soffice", "--version"], timeout=5)
        assert code == 1
        assert "did not finish within 5s" in out


class TestHints:
    def test_a_windows_path_past_its_limit_names_the_long_paths_switch(self, monkeypatch) -> None:
        error = (
            "engine archive rejected: [WinError 206] The filename or extension is too long: "
            "'C:\\deep\\vendor\\.engine-fetch.1\\unpacked'"
        )
        monkeypatch.setattr(
            setup.provision,
            "provision_engine",
            lambda **kw: setup.provision.ProvisionOutcome(ok=False, log=error, error=error),
        )
        outcome = setup._step_engine(ss.blank(), force_icons=False)
        assert outcome.hint == {"code": setup.HINT_LONG_PATH, "command": setup.LONG_PATHS_COMMAND}
        assert "LongPathsEnabled /t REG_DWORD /d 1" in setup.LONG_PATHS_COMMAND

    @pytest.mark.parametrize(
        ("error", "code"),
        [
            ("[WinError 32] The process cannot access the file", setup.HINT_IN_USE),
            ("REFUSING the engine archive: HTTPS download failed: URLError", setup.HINT_NETWORK),
            (
                "dependency resolve failed: error: Failed to fetch `https://pypi.org`",
                setup.HINT_NETWORK,
            ),
            ("skill package install failed: boom", setup.HINT_RETRY),
        ],
    )
    def test_each_cause_gets_its_hint(self, error: str, code: str) -> None:
        assert setup._classify(error)["code"] == code


class TestOptionalStepsDoNotBlock:
    def test_a_failed_thumbnail_step_does_not_hold_back_the_icons(self, steps: Steps) -> None:
        """Slide thumbnails only draw previews; the icon packs decide whether decks work."""
        steps.outcomes["pdftoppm"] = _fail("pdftoppm.exe cannot be built")
        snapshot = _run()
        assert steps.calls == STEPS
        assert _states(snapshot)["icons"] == ss.DONE
        with (
            mock.patch.object(engine, "engine_status", return_value={"ready": True}),
            mock.patch.object(setup, "_icons_still_done", return_value=True),
        ):
            assert setup.snapshot()["ready"] is True

    def test_a_launcher_that_cannot_be_built_falls_back_to_the_hosts_pdftoppm(
        self, monkeypatch, app_ctx
    ) -> None:
        work = setup._sample_dir()
        work.mkdir(parents=True)
        (work / "sample.pdf").write_bytes(b"%PDF-1.7")
        monkeypatch.setattr(
            preview_tools, "install_pdftoppm", lambda: (False, "pdftoppm.exe cannot be built")
        )
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: "/usr/bin/pdftoppm")

        def run_tool(argv, *, timeout):
            (Path(argv[-1]).parent / "page-1.png").write_bytes(b"\x89PNG")
            return 0, ""

        monkeypatch.setattr(setup, "_run_tool", run_tool)
        outcome = setup._step_pdftoppm(ss.blank(), force_icons=False)
        assert outcome.state == ss.DONE
        assert outcome.detail == {"path": "/usr/bin/pdftoppm"}

    def test_with_neither_the_launcher_nor_a_host_pdftoppm_says_why(
        self, monkeypatch, app_ctx
    ) -> None:
        monkeypatch.setattr(
            preview_tools, "install_pdftoppm", lambda: (False, "pdftoppm.exe cannot be built")
        )
        monkeypatch.setattr(engine, "optional_dep_path", lambda name: None)
        outcome = setup._step_pdftoppm(ss.blank(), force_icons=False)
        assert outcome.state == ss.ERROR
        assert "pdftoppm.exe cannot be built" in outcome.error


class TestSofficeCandidates:
    def _run_tool(self, broken: set[str]):
        def run_tool(argv, *, timeout):
            if argv[0] in broken:
                return 127, "error while loading shared libraries: libXinerama.so.1"
            return 0, "LibreOffice 26.8.2.2 abc"

        return run_tool

    def test_a_broken_copy_does_not_hide_the_owners_working_one(self, monkeypatch) -> None:
        broken = soffice.Found("/opt/libreoffice26.8/program/soffice", soffice.SOURCE_INSTALL)
        owner = soffice.Found("/srv/lo/program/soffice", soffice.SOURCE_OWNER)
        monkeypatch.setattr(soffice, "candidates", lambda path: [broken, owner])
        monkeypatch.setattr(setup, "_run_tool", self._run_tool({broken.path}))
        linked: list[str] = []
        monkeypatch.setattr(
            preview_tools,
            "write_soffice_launcher",
            lambda target: (linked.append(target), (True, "ok"))[1],
        )
        outcome = setup._step_soffice(ss.blank(), force_icons=False)
        assert outcome.state == ss.DONE
        assert outcome.detail["path"] == owner.path
        assert linked == [owner.path]
        assert "libXinerama" in outcome.log

    def test_a_broken_copy_on_path_is_reported_not_stepped_around(self, monkeypatch) -> None:
        """The engine runs the PATH one before any managed link, so it must be fixed."""
        on_path = soffice.Found("/usr/bin/soffice", soffice.SOURCE_PATH)
        other = soffice.Found("/opt/libreoffice26.8/program/soffice", soffice.SOURCE_INSTALL)
        monkeypatch.setattr(soffice, "candidates", lambda path: [on_path, other])
        monkeypatch.setattr(setup, "_run_tool", self._run_tool({on_path.path}))
        outcome = setup._step_soffice(ss.blank(), force_icons=False)
        assert outcome.state == ss.ERROR
        assert outcome.hint == {"code": setup.HINT_SOFFICE_BROKEN}
        assert "libXinerama" in outcome.error
