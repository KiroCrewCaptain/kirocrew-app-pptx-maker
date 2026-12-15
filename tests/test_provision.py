"""Tests for engine provisioning (`backend/provision.py`).

The engine is third-party code fetched at runtime and then BUILT and EXECUTED
(`uv sync` compiles wheels; the app's agents drive the engine), so what decides
which bytes run is the security story of this module. That pin now lives in
``engine_source`` (a sha256 over the received archive) and is tested in
``test_engine_source.py``; what is pinned HERE is the `uv` resolver,
the sandboxed spawn, and provisioning's failure ladder.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from backend import _host, provision


def _json_strings(node: object) -> list[str]:
    """Every string value anywhere in a parsed JSON document.

    Assertions about a rendered path go through this rather than searching the
    raw file text: the substituted value is JSON-escaped, so on Windows the file
    holds `C:\\\\Users\\\\…` while the parsed value holds `C:\\Users\\…`.
    """
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for value in node.values() for s in _json_strings(value)]
    if isinstance(node, list):
        return [s for item in node for s in _json_strings(item)]
    return []


def _same_path(a: str | None, b: Path) -> bool:
    """Whether a ``shutil.which`` result names the same file as *b*.

    Compares identity on the filesystem rather than the two strings, because on
    Windows ``which`` returns the extension as spelled in ``PATHEXT``
    (upper-case ``.CMD``) while the file was created as ``.cmd`` — the same file
    under a case-insensitive filesystem, so a string compare tests the wrong
    thing. ``os.path.samefile`` answers the actual question on every platform;
    ``normcase`` would not, since it is the identity function on POSIX.
    """
    if a is None:
        return False
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _fake_tool(directory: Path, name: str) -> Path:
    """Create an executable stub *name* that ``shutil.which`` can actually find.

    The suffix is not cosmetic. On Windows ``shutil.which`` only resolves a bare
    name against ``PATHEXT``, so an extensionless stub is invisible and the
    assertion fails for a reason that has nothing to do with the ``PATH`` under
    test.
    """
    suffix = ".cmd" if sys.platform == "win32" else ""
    tool = directory / f"{name}{suffix}"
    tool.write_text("@echo off\r\n" if suffix else "#!/bin/sh\n")
    tool.chmod(0o700)
    return tool


def _declared_placeholders() -> list[str]:
    """Every `PLACEHOLDER_*` the provision module declares.

    Derived rather than listed: the hand-maintained tuple this replaced fell out of
    sync the moment a fourth placeholder was added to the templates.
    """
    return [
        value
        for name, value in vars(provision).items()
        if name.startswith("PLACEHOLDER_") and isinstance(value, str)
    ]


class TestEnginePin:
    def test_the_pinned_commit_is_a_full_sha(self):
        """A short sha is ambiguous and an abbreviation can become non-unique."""
        assert len(provision.ENGINE_COMMIT) == 40
        assert all(c in "0123456789abcdef" for c in provision.ENGINE_COMMIT)

    def test_the_pin_is_re_exported_from_the_verifying_module(self):
        """One pin, one owner: `engine_source` verifies it, so `provision` must
        not carry a second copy that could drift out of step with the digest."""
        from backend import engine_source

        assert provision.ENGINE_COMMIT == engine_source.ENGINE_COMMIT
        assert provision.ENGINE_TAG == engine_source.ENGINE_TAG
        assert provision.ENGINE_REPO == engine_source.ENGINE_REPO

    def test_the_reported_tag_comes_from_the_verified_marker(self, tmp_path: Path):
        """An unverified tree must not be reported as the pinned version."""
        assert provision._current_tag(tmp_path / "absent") == "unknown"

    def test_the_engine_fetch_needs_no_external_binary(self, tmp_path: Path):
        """The whole point of dropping `git clone`: FETCHING the engine spawns no
        external tool, so a host with no `git` can still provision.

        The post-swap editable re-link is stubbed out here rather than allowed to run:
        this test is about the fetch, and `uv` is a declared Python dependency, so
        spawning it is not the "external binary" this guards against. The re-link's own
        behaviour is pinned by `TestEditableInstallSurvivesTheSwap` below.
        """
        log: list[str] = []
        with (
            mock.patch.object(
                provision.engine_source, "install_engine", return_value=True
            ) as install,
            mock.patch.object(provision, "_relink_editable_skill", return_value=True),
            mock.patch.object(provision, "_run") as run,
        ):
            assert provision._ensure_engine(tmp_path, log, "/opt/uv") is True
        assert install.called
        assert not run.called, "the engine fetch must not spawn a subprocess"


class TestEditableInstallSurvivesTheSwap:
    """An `--editable` install records an ABSOLUTE path.

    The venv is deliberately built in the STAGING tree so a broken build never replaces
    a working engine — but the `.pth` that validation writes then names the staging
    directory, which the swap renames and deletes. Every `sdpm` import therefore failed
    with ModuleNotFoundError while provisioning reported SUCCESS.

    Reproduced against real `uv`: after `mv staged engine`, the `.pth` still read
    `/private/tmp/.../staged/skill/src` and the import failed; re-running the editable
    step at the final path rewrote it to `.../engine/skill/src` and the import resolved.
    The v0.21 layout keeps the same shape (the package is `sdpm/`, its editable finder
    names `<root>/sdpm/sdpm`), re-checked against real `uv` after moving the tree.

    It is passed as `install_engine`'s `finalize` hook rather than called after
    `install_engine` returns, because the swap deletes the retired tree as soon as the
    new one is in place — relinking afterwards had no rollback state left, so a failure
    there deleted the working engine AND left the new one pointing at a removed path.
    `engine_source`'s own `TestSwapRollback` pins the rollback; these pin the wiring.
    """

    def test_the_relink_is_passed_as_the_finalize_hook(self, tmp_path: Path):
        """Both callbacks matter, and WHICH one they are matters: `validate` gets the
        staging tree, `finalize` gets the final path inside the rollback window."""
        captured: dict[str, object] = {}

        def _fake_install(root, log, validate=None, finalize=None):  # noqa: ANN001
            captured["root"] = root
            captured["validate"] = validate
            captured["finalize"] = finalize
            return True

        with (
            mock.patch.object(provision.engine_source, "install_engine", side_effect=_fake_install),
            mock.patch.object(provision, "_relink_editable_skill", return_value=True) as relink,
        ):
            assert provision._ensure_engine(tmp_path, [], "/opt/uv") is True

            assert captured["finalize"] is not None, "the relink is not wired as `finalize`"
            assert captured["validate"] is not None, "the staged venv build is not validated"

            # Invoked INSIDE the patch, or the real relink runs and shells out to `uv`.
            # The hook must relink at whatever path the swap hands it, not a captured one.
            final = tmp_path / "somewhere-else"
            assert captured["finalize"](final) is True  # type: ignore[operator]
            assert relink.call_args.args[0] == final

    def test_a_failed_relink_fails_the_provision(self, tmp_path: Path):
        """Reporting success with an unimportable engine is the bug this whole finding
        is about, so the re-link's result must not be discarded — `install_engine`
        returns False when its `finalize` fails."""

        def _fake_install(root, log, validate=None, finalize=None):  # noqa: ANN001
            # Mirrors the real contract: a failing `finalize` fails the install.
            return bool(finalize is None or finalize(root))

        with (
            mock.patch.object(provision.engine_source, "install_engine", side_effect=_fake_install),
            mock.patch.object(provision, "_relink_editable_skill", return_value=False),
        ):
            assert provision._ensure_engine(tmp_path, [], "/opt/uv") is False

    def test_the_relink_targets_the_given_root_not_a_staging_path(self, tmp_path: Path):
        """The argv must name `engine_root`, since being pointed at staging is exactly
        what produced the stale `.pth`."""
        calls: list[list[str]] = []

        def _capture(argv, **kwargs):  # noqa: ANN001, ANN202
            calls.append(list(argv))
            return 0, ""

        with mock.patch.object(provision, "_run", side_effect=_capture):
            assert provision._relink_editable_skill(tmp_path, [], "/opt/uv") is True

        argv = calls[0]
        assert "--editable" in argv
        assert argv[argv.index("--editable") + 1] == str(tmp_path / "sdpm")
        # And the interpreter it installs INTO is the tree's own venv, the workspace's
        # `.venv` at the tree root.
        assert str(tmp_path / ".venv") in argv[argv.index("--python") + 1]


class TestResolveUv:
    """`uv` ships as a declared Python dependency of Kiro Crew, so it is always
    INSTALLED — but not necessarily on PATH (a wheel puts it in the venv's
    scripts dir; an installed launchd/systemd service runs with a minimal PATH;
    the frozen DMG bundle has no scripts dir at all). The gateway's resolver
    closes that gap, and it is the same one the gateway renders into the
    agents' `{UV_BIN}`, so the two cannot disagree. On a gateway without it the
    same ladder runs here."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        provision.reset_uv_cache()
        yield
        provision.reset_uv_cache()

    @pytest.fixture
    def no_host_resolver(self, fake_host):
        fake_host.remove("uv_executable")

    def test_the_gateways_resolver_wins(self, fake_host):
        """The value the gateway renders into `{UV_BIN}` is the one provisioning uses."""
        fake_host.set("uv_executable", lambda: "/opt/gateway/bin/uv")
        with mock.patch.object(_host.shutil, "which") as which:
            assert provision.resolve_uv() == "/opt/gateway/bin/uv"
        assert not which.called

    def test_a_resolver_below_level_18_is_not_asked(self, fake_host):
        """The SDK publishes `uv_executable` at level 18; below it the ladder runs here."""
        asked = mock.Mock(return_value="/opt/gateway/bin/uv")
        fake_host.set("uv_executable", asked)
        fake_host.set("SDK_LEVEL", 17)
        with mock.patch.object(_host.shutil, "which", return_value="/usr/local/bin/uv"):
            assert provision.resolve_uv() == "/usr/local/bin/uv"
        asked.assert_not_called()

    def test_a_gateway_that_finds_no_uv_is_believed(self, fake_host):
        fake_host.set("uv_executable", lambda: None)
        with mock.patch.object(_host.shutil, "which", return_value="/usr/bin/uv"):
            assert provision.resolve_uv() is None

    def test_prefers_the_installed_package_locator(
        self, tmp_path: Path, no_host_resolver, monkeypatch
    ):
        """The normal `pip install` case: ask the uv wheel where its binary is
        rather than hoping the venv's scripts dir is on PATH."""
        packaged = tmp_path / "site-packages-uv"
        packaged.write_text("#!/bin/sh", encoding="utf-8")
        monkeypatch.setitem(
            sys.modules, "uv", mock.Mock(find_uv_bin=mock.Mock(return_value=str(packaged)))
        )
        with mock.patch.object(_host.shutil, "which") as which:
            assert provision.resolve_uv() == str(packaged)
        assert not which.called, "PATH must not be consulted when the package resolves"

    def test_falls_back_to_path_when_the_locator_raises(self, no_host_resolver, monkeypatch):
        """`find_uv_bin` raises UvNotFound (a FileNotFoundError) on an odd
        repackaging — a user's own newer uv must still work."""
        monkeypatch.setitem(
            sys.modules,
            "uv",
            mock.Mock(find_uv_bin=mock.Mock(side_effect=FileNotFoundError("no uv"))),
        )
        with mock.patch.object(_host.shutil, "which", return_value="/usr/local/bin/uv"):
            assert provision.resolve_uv() == "/usr/local/bin/uv"

    def test_falls_back_to_path_when_the_package_is_absent(self, no_host_resolver, monkeypatch):
        """An install without the uv wheel at all must not raise ImportError."""
        monkeypatch.setitem(sys.modules, "uv", None)
        with mock.patch.object(_host.shutil, "which", return_value="/usr/bin/uv"):
            assert provision.resolve_uv() == "/usr/bin/uv"

    def test_a_locator_pointing_at_a_missing_file_is_not_trusted(
        self, tmp_path: Path, no_host_resolver, monkeypatch
    ):
        """A path that does not exist is not a usable uv — fall through rather
        than hand an absolute nonexistent path to `subprocess.run`."""
        monkeypatch.setitem(
            sys.modules,
            "uv",
            mock.Mock(find_uv_bin=mock.Mock(return_value=str(tmp_path / "gone"))),
        )
        with mock.patch.object(_host.shutil, "which", return_value="/usr/bin/uv"):
            assert provision.resolve_uv() == "/usr/bin/uv"

    def test_returns_none_when_uv_is_absent_everywhere_and_never_raises(
        self, no_host_resolver, monkeypatch
    ):
        """The contract `provision()` depends on: an absent uv is a reportable
        condition, not a traceback inside a detached background job."""
        monkeypatch.setitem(
            sys.modules, "uv", mock.Mock(find_uv_bin=mock.Mock(side_effect=FileNotFoundError()))
        )
        with mock.patch.object(_host.shutil, "which", return_value=None):
            assert provision.resolve_uv() is None

    def test_a_relative_which_result_is_skipped(
        self, tmp_path: Path, no_host_resolver, monkeypatch
    ):
        """A relative `PATH` entry makes `shutil.which` return a relative path,
        which names whatever sits in the working directory; it is not used."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setitem(
            sys.modules, "uv", mock.Mock(find_uv_bin=mock.Mock(side_effect=FileNotFoundError()))
        )
        with mock.patch.object(_host.shutil, "which", return_value="bin/uv"):
            assert provision.resolve_uv() is None

    def test_a_relative_locator_result_is_made_absolute(
        self, tmp_path: Path, no_host_resolver, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "uv").write_text("#!/bin/sh", encoding="utf-8")
        monkeypatch.setitem(sys.modules, "uv", mock.Mock(find_uv_bin=mock.Mock(return_value="uv")))
        assert provision.resolve_uv() == str(tmp_path / "uv")

    def test_the_resolved_path_is_cached(self, fake_host):
        """Called on every provision, and the answer cannot change in-process."""
        locator = mock.Mock(return_value="/opt/gateway/bin/uv")
        fake_host.set("uv_executable", locator)
        assert provision.resolve_uv() == "/opt/gateway/bin/uv"
        assert provision.resolve_uv() == "/opt/gateway/bin/uv"
        assert locator.call_count == 1


class TestRunSandboxing:
    """`_run` spawns third-party code (`uv` against a freshly fetched tree), so
    the environment it hands the child is security-relevant."""

    def test_spawns_through_the_credential_scrubbing_chokepoint(self, tmp_path: Path):
        """Not a bare `subprocess.run`: the child must get the scrubbed env from
        the sandboxed run, or it inherits cloud creds and SSH_AUTH_SOCK."""
        with mock.patch.object(provision, "run_sandboxed") as chokepoint:
            chokepoint.return_value = mock.Mock(returncode=0, stdout="out", stderr="")
            provision._run(["/opt/uv", "x"], cwd=str(tmp_path), timeout=5)
        assert chokepoint.call_args.args == (["/opt/uv", "x"],)
        assert chokepoint.call_args.kwargs["strip_python_env"] is True
        # No environment of its own: the chokepoint scrubs the gateway's.
        assert "env" not in chokepoint.call_args.kwargs
        # STRICT, not the `standard` default. Scrubbing the env stops the child
        # INHERITING a credential; it does not stop it READING one, and standard
        # mode leaves ~/.aws and ~/.ssh visible so the AWS CLI and git-over-SSH
        # keep working. A build backend over a freshly-downloaded tree needs
        # neither. No sandbox mode restricts network, so uv still reaches the index.
        assert chokepoint.call_args.kwargs.get("mode") == "strict"

    def test_a_gateway_without_the_sandbox_runs_nothing(self, tmp_path: Path, fake_host):
        """Fail closed: no sandboxed launch, no `uv` over a third-party tree."""
        fake_host.remove("run_sandboxed")
        with mock.patch.object(subprocess, "run") as run:
            with pytest.raises(_host.SandboxUnavailableError):
                provision._run(["/opt/uv", "sync"], cwd=str(tmp_path), timeout=5)
        assert not run.called

    def test_a_gateway_below_level_7_runs_nothing(self, tmp_path: Path, fake_host):
        fake_host.set("SDK_LEVEL", 6)
        with mock.patch.object(subprocess, "run") as run:
            with pytest.raises(_host.SandboxUnavailableError):
                provision._run(["/opt/uv", "sync"], cwd=str(tmp_path), timeout=5)
        assert not run.called

    def test_a_timeout_is_reported_not_raised(self, tmp_path: Path):
        """Provisioning must report, not explode: a hung `uv` becomes a failed
        step with a message the UI can show."""
        with mock.patch.object(
            provision,
            "run_sandboxed",
            side_effect=subprocess.TimeoutExpired(cmd="uv", timeout=7),
        ):
            code, out = provision._run(["uv", "sync"], cwd=str(tmp_path), timeout=7)
        assert code == 1
        assert "timed out" in out

    def test_a_missing_binary_is_reported_not_raised(self, tmp_path: Path):
        with mock.patch.object(provision, "run_sandboxed", side_effect=OSError("No such file")):
            code, out = provision._run(["uv", "sync"], cwd=str(tmp_path), timeout=7)
        assert code == 1
        assert "could not be run" in out

    def test_output_merges_both_streams(self, tmp_path: Path):
        """`uv` splits its diagnostics across stdout/stderr, so the log the user
        is shown has to carry both."""
        with mock.patch.object(provision, "run_sandboxed") as run:
            run.return_value = mock.Mock(returncode=2, stdout="on-out\n", stderr="on-err")
            code, out = provision._run(["/opt/uv"], cwd=str(tmp_path), timeout=5)
        assert code == 2
        assert "on-out" in out and "on-err" in out


class TestEnsureVenv:
    @pytest.mark.parametrize(
        ("implementation", "version", "use_host"),
        [
            ("cpython", (3, 12), True),
            ("cpython", (3, 15), False),
            ("pypy", (3, 12), False),
        ],
    )
    def test_sync_selects_compatible_cpython_but_editable_uses_the_engine_venv(
        self, tmp_path: Path, monkeypatch, implementation, version, use_host
    ):
        (tmp_path / "servers" / "local").mkdir(parents=True)
        host_python = str(tmp_path / "Kiro Crew" / "python")
        monkeypatch.setattr(
            provision,
            "sys",
            SimpleNamespace(
                implementation=SimpleNamespace(name=implementation),
                version_info=version,
                executable=host_python,
            ),
        )
        with mock.patch.object(provision, "_run", return_value=(0, "")) as run:
            assert provision._ensure_venv(tmp_path, [], "/opt/uv") is True

        sync_argv = run.call_args_list[0].args[0]
        assert sync_argv[sync_argv.index("--python") + 1] == (
            host_python if use_host else "cpython@3.12"
        )
        editable_argv = run.call_args_list[1].args[0]
        assert editable_argv[editable_argv.index("--python") + 1] == str(
            provision.paths.venv_python(tmp_path)
        )

    def test_a_checkout_without_the_local_server_is_refused(self, tmp_path: Path):
        """Guards against building against a tree that is not the engine."""
        log: list[str] = []
        with mock.patch.object(provision, "_run") as run:
            assert provision._ensure_venv(tmp_path, log, "/opt/uv") is False
        assert not run.called
        assert any("servers/local" in line for line in log)

    def test_the_sync_installs_the_local_server_member_of_the_workspace(self, tmp_path: Path):
        """The engine is one uv workspace: `--project servers/local` installs that
        member's dependencies from the root lock into the workspace's `.venv`, which is
        the venv `paths.venv_dir` and the agents' `uv run --directory servers/local` use."""
        (tmp_path / "servers" / "local").mkdir(parents=True)
        with mock.patch.object(provision, "_run", return_value=(0, "")) as run:
            assert provision._ensure_venv(tmp_path, [], "/opt/uv") is True
        sync = run.call_args_list[0]
        argv = sync.args[0]
        assert argv[argv.index("--project") + 1] == str(tmp_path / "servers" / "local")
        assert sync.kwargs["cwd"] == str(tmp_path)
        assert provision.paths.venv_dir(tmp_path) == tmp_path / ".venv"

    def test_a_failed_dependency_resolve_stops_before_the_skill_install(self, tmp_path: Path):
        (tmp_path / "servers" / "local").mkdir(parents=True)
        log: list[str] = []
        with mock.patch.object(provision, "_run", return_value=(1, "resolution failed")) as run:
            assert provision._ensure_venv(tmp_path, log, "/opt/uv") is False
        assert run.call_count == 1
        assert any("dependency resolve failed" in line for line in log)

    def test_both_uv_calls_use_the_resolved_absolute_path(self, tmp_path: Path):
        """Never the bare name `uv`: the gateway's PATH may not carry the venv's
        scripts dir (installed service), and a frozen bundle has none at all."""
        (tmp_path / "servers" / "local").mkdir(parents=True)
        resolved = "/opt/kirocrew/uv"
        with mock.patch.object(provision, "_run", return_value=(0, "")) as run:
            assert provision._ensure_venv(tmp_path, [], resolved) is True
        assert run.call_count == 2
        for call in run.call_args_list:
            assert call.args[0][0] == resolved

    def test_the_skill_package_is_installed_editable(self, tmp_path: Path):
        """A non-editable install drops the engine's sibling data dirs (bundled
        templates and styles), so they would silently go missing."""
        (tmp_path / "servers" / "local").mkdir(parents=True)
        log: list[str] = []
        with mock.patch.object(provision, "_run", return_value=(0, "")) as run:
            assert provision._ensure_venv(tmp_path, log, "/opt/uv") is True
        install_argv = run.call_args_list[1].args[0]
        assert install_argv[:4] == ["/opt/uv", "pip", "install", "--python"]
        assert "--editable" in install_argv

    def test_a_failed_skill_install_fails_provisioning(self, tmp_path: Path):
        (tmp_path / "servers" / "local").mkdir(parents=True)
        log: list[str] = []
        with mock.patch.object(provision, "_run", side_effect=[(0, ""), (1, "wheel build failed")]):
            assert provision._ensure_venv(tmp_path, log, "/opt/uv") is False
        assert any("skill package install failed" in line for line in log)

    def test_no_uv_call_can_re_resolve_the_engine_lock(self, tmp_path: Path):
        """A plain `uv sync` or `uv run` re-resolves a `uv.lock` uv judges stale, which can
        install an `mcp` major the engine cannot import."""
        (tmp_path / "servers" / "local").mkdir(parents=True)
        with mock.patch.object(provision, "_run", return_value=(0, "")) as run:
            assert provision._ensure_venv(tmp_path, [], "/opt/uv") is True
        assert run.call_args_list[0].args[0][:3] == ["/opt/uv", "sync", "--frozen"]
        rendered = _rendered()
        assert rendered
        for name, data in rendered:
            for server in data["mcpServers"].values():
                assert server["args"][:2] == ["run", "--frozen"], name


def _rendered(values: dict[str, str] | None = None) -> list[tuple[str, dict]]:
    """Every shipped template rendered the way the gateway renders it."""
    values = provision.placeholder_values() if values is None else values
    return [
        (path.name, provision.render_agent_template(path.read_text(encoding="utf-8"), values))
        for path in provision.shipped_agent_templates()
    ]


def _sdpm_env(data: dict) -> dict:
    return data["mcpServers"]["sdpm"]["env"]


#: The tools the pinned engine's ACP MCP server (``servers/local/server_acp.py`` at
#: ``ENGINE_COMMIT``) registers, as its ``tools/list`` answered with
#: ``SDPM_LOCAL_COMPOSE`` unset. Moves with the engine pin.
_ENGINE_ACP_TOOLS = frozenset(
    {
        "analyze_template",
        "apply_style",
        "arch_diagram",
        "check_specs",
        "code_to_slide",
        "generate_pptx",
        "grid",
        "hearing",
        "import_attachment",
        "init_deck_workspace",
        "list_guides",
        "list_styles",
        "list_templates",
        "read_attachment",
        "read_guides",
        "run_python",
        "run_style_python",
        "search_assets",
        "start_composing",
        "start_presentation",
        "start_style",
        "start_translation",
    }
)


class TestOnAGatewayThatRendersAFixedLaunch:
    """A Kiro Crew at App Kit level 18 or later says what it renders into
    ``{HOST_PATH}`` and ``{UV_BIN}`` (the backend SDK's
    ``agent_template_host_values``, the function its renderer calls). The rendered
    ``sdpm`` launch is what an operator approves when they share it, so this app's
    statement of the contract must be the gateway's values, not a ``PATH`` of its
    own, and ``/deps`` searches the same directories the MCP server's ``PATH``
    lists. A gateway that renders a fixed set of directories stands in here, so a
    value read from this process's own ``PATH`` would show."""

    @pytest.fixture(autouse=True)
    def _gateway(self, fake_host, tmp_path: Path) -> None:
        self.fixed = tmp_path / "fixed-bin"
        self.fixed.mkdir()
        fixed = str(self.fixed)
        fake_host.set(
            "agent_template_host_values",
            lambda: {
                "{HOST_PATH}": fixed,
                "{UV_BIN}": "/opt/crew-venv-current/bin/uv",
                "{PATH_SEP}": os.pathsep,
            },
        )

    def test_the_host_path_does_not_follow_the_gateways_own_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setenv("PATH", str(tmp_path / "shell-a"))
        first = provision.placeholder_values()
        monkeypatch.setenv("PATH", str(tmp_path / "project" / ".venv" / "bin"))
        assert provision.placeholder_values() == first
        assert first[provision.PLACEHOLDER_HOST_PATH] == str(self.fixed)

    def test_the_uv_is_the_gateways_stable_spelling(self):
        values = provision.placeholder_values()
        assert values[provision.PLACEHOLDER_UV_BIN] == "/opt/crew-venv-current/bin/uv"

    def test_the_mcp_server_path_is_the_host_path_then_the_managed_dir(self):
        for name, data in _rendered():
            entries = _sdpm_env(data)["PATH"].split(os.pathsep)
            assert entries[0] == str(self.fixed), name
            assert Path(entries[1]) == provision.paths.preview_tools_bin(), name
            assert len(entries) == 2, name

    def test_deps_does_not_report_a_tool_only_the_gateways_path_holds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """The MCP server cannot run it, so ``/deps`` must not say it is there."""
        own = tmp_path / "own-path"
        own.mkdir()
        _fake_tool(own, "pdftoppm")
        monkeypatch.setenv("PATH", str(own))
        assert provision.engine.optional_dep_path("pdftoppm") is None
        assert "pdftoppm" in provision.engine.missing_optional_deps()

        tool = _fake_tool(self.fixed, "pdftoppm")
        assert _same_path(provision.engine.optional_dep_path("pdftoppm"), tool)

    def test_deps_ranks_the_host_path_ahead_of_the_managed_dir(self):
        """The same order the MCP server's ``PATH`` has, so ``/deps`` names the binary
        the engine runs and never calls a system tool one Kiro Crew installed."""
        managed = provision.paths.preview_tools_bin()
        managed.mkdir(parents=True)
        launcher = _fake_tool(managed, "pdftoppm")
        assert _same_path(provision.engine.optional_dep_path("pdftoppm"), launcher)

        system = _fake_tool(self.fixed, "pdftoppm")
        assert _same_path(provision.engine.optional_dep_path("pdftoppm"), system)


class TestRenderAgents:
    """The shipped agent configs are templates: the engine's absolute location is
    only known at run time, so the gateway substitutes every placeholder.
    `render_agent_template` / `placeholder_values` are this app's statement of
    that contract; these pin it, on every platform's path shapes."""

    def test_renders_every_shipped_agent_with_no_placeholder_left(self):
        rendered = _rendered()
        assert len(rendered) == 4, "the app ships four agent templates"
        for name, data in rendered:
            text = json.dumps(data)
            for placeholder in _declared_placeholders():
                assert placeholder not in text, f"{name} kept {placeholder}"
            # Nothing that merely LOOKS like a placeholder either: a placeholder
            # added to a template but not to the contract must fail here.
            leftover = re.findall(r"\{[A-Z][A-Z0-9_]*\}", text)
            assert leftover == [], f"{name} kept {leftover}"

    def test_every_template_placeholder_is_declared(self):
        """The reverse direction: a template may use only the declared placeholders."""
        for path in provision.shipped_agent_templates():
            used = set(re.findall(r"\{[A-Z][A-Z0-9_]*\}", path.read_text(encoding="utf-8")))
            assert used <= set(provision.PLACEHOLDERS), (path.name, used)

    def test_an_unresolved_placeholder_is_refused(self):
        """A config that names a literal `{APP_DATA}` must never be produced."""
        template = provision.shipped_agent_templates()[0].read_text(encoding="utf-8")
        values = provision.placeholder_values()
        values.pop(provision.PLACEHOLDER_APP_DATA)
        with pytest.raises(ValueError, match="unresolved placeholder"):
            provision.render_agent_template(template, values)

    def test_an_empty_host_path_renders_nothing(self, monkeypatch: pytest.MonkeyPatch):
        """With no ``PATH`` and no off-``PATH`` ``soffice`` there is no ``{HOST_PATH}``,
        as on the gateway: a ``PATH`` that began with a separator would put the
        current directory on the MCP server's lookup."""
        monkeypatch.delenv("PATH", raising=False)
        with mock.patch.object(provision.engine, "soffice_install_dir", return_value=None):
            values = provision.placeholder_values()
            assert provision.PLACEHOLDER_HOST_PATH not in values
            with pytest.raises(ValueError, match="unresolved placeholder"):
                _rendered(values)

    def test_the_engine_paths_are_the_ones_paths_derives(self):
        """The templates spell the engine's location out from ``{APP_DATA}``; a
        rename in :mod:`backend.paths` that the templates missed would point every
        agent at a directory the engine is not in."""
        engine_root = provision.paths.engine_root()
        for name, data in _rendered():
            args = data["mcpServers"]["sdpm"]["args"]
            assert Path(args[args.index("--directory") + 1]) == provision.paths.engine_mcp_dir()
            uris = [*data["resources"]]
            if data["prompt"].startswith("file://"):
                uris.append(data["prompt"])
            for uri in uris:
                target = Path(uri.removeprefix("file://"))
                assert (
                    engine_root in target.parents or target.parent == provision.APP_ROOT / "prompts"
                ), (name, uri)

    def test_the_composer_and_style_prompts_are_the_engines_own(self):
        """Since v0.21 each role's prompt is one line naming its entry tool, shipped
        beside the engine's own ACP agents (``servers/local/.kiro/acp-agents/prompts``);
        the role document itself comes back from that tool."""
        prompts = provision.paths.engine_mcp_dir() / ".kiro" / "acp-agents" / "prompts"
        rendered = dict(_rendered())
        for name, prompt in (
            ("pptx-maker-composer.json", "composer.md"),
            ("pptx-maker-style.json", "style.md"),
        ):
            assert Path(rendered[name]["prompt"].removeprefix("file://")) == prompts / prompt

    def test_spec_and_vibe_state_their_interaction_mode(self):
        """The engine has one orchestrator role for both; the mode the user picked is
        the ``Interaction mode:`` token its role document defines (``dialogue`` for
        Spec, ``fast`` for Vibe), so each agent's prompt states it before anything else."""
        rendered = dict(_rendered())
        for name, mode in (("pptx-maker-spec.json", "dialogue"), ("pptx-maker-vibe.json", "fast")):
            prompt = rendered[name]["prompt"]
            assert prompt.startswith(f"Interaction mode: {mode}\n"), name
            assert "start_presentation()" in prompt, name

    def test_every_engine_tool_a_template_names_is_one_the_pinned_server_registers(self):
        """A tool the engine no longer has is silently absent from the agent; the
        v0.21 server dropped seven of the names the previous templates listed."""
        for name, data in _rendered():
            named = {t.split("/", 1)[1] for t in data["tools"] if t.startswith("@sdpm/")}
            assert named, name
            assert named <= _ENGINE_ACP_TOOLS, (name, sorted(named - _ENGINE_ACP_TOOLS))
            # Kiro Crew's chat renders nothing for the engine's question card; the app's
            # own prompt asks with `[OPTIONS: …]` instead (prompts/spec-studio.md).
            assert "hearing" not in named, name

    def test_each_agent_starts_from_its_role_entry_tool(self):
        rendered = dict(_rendered())
        for name, entry in (
            ("pptx-maker-spec.json", "start_presentation"),
            ("pptx-maker-vibe.json", "start_presentation"),
            ("pptx-maker-composer.json", "start_composing"),
            ("pptx-maker-style.json", "start_style"),
        ):
            assert f"@sdpm/{entry}" in rendered[name]["tools"], name

    def test_the_engine_server_never_fetches_icons_on_its_own(self):
        """The engine's MCP server would download both icon catalogs unpinned (a plain
        ``urlopen`` and a ``git clone``) into its own tree when none is installed. The
        packs come from the setup's pinned archives (``backend/icon_packs.py``), as with
        every earlier engine, so every template turns that start-up install off."""
        for name, data in _rendered():
            assert _sdpm_env(data)["SDPM_AUTO_INSTALL_ASSETS"] == "0", name

    def test_each_template_keeps_the_built_ins_identity_and_launch(self, tmp_path: Path):
        """The four templates the built-in shipped (``tests/fixtures/builtin-agents``),
        rendered with the built-in's own placeholder values, and these templates
        rendered with the host's, are the same agents: an adopted user's agents keep
        their names, descriptions, welcome text, model and sub-agent settings, and
        start the same server command from the same directory with the same ``PATH``.

        The engine re-pin to v0.21 moved what the server is TOLD (its prompts, the
        role documents it fetches, its tool names), so those are not compared, and it
        adds one env entry (``SDPM_AUTO_INSTALL_ASSETS``, see above).

        Separators are compared folded, since a template joins a subpath to
        ``{APP_DATA}`` with ``/``. The managed tool dir exists, because the built-in
        appended it only once it did.
        """
        provision.paths.preview_tools_bin().mkdir(parents=True)
        builtin_values = {
            "{ENGINE_ROOT}": str(provision.paths.engine_root()),
            "{ENGINE_MCP_DIR}": str(provision.paths.engine_mcp_dir()),
            "{APP_PROMPTS}": str(provision.APP_ROOT / "prompts"),
            "{UV_BIN}": provision.resolve_uv() or "uv",
            "{TOOLS_PATH}": provision.mcp_tools_path(),
        }
        fixtures = Path(__file__).resolve().parent / "fixtures" / "builtin-agents"

        def _folded(node: object) -> object:
            if isinstance(node, str):
                return node.replace("\\", "/")
            if isinstance(node, list):
                return [_folded(item) for item in node]
            if isinstance(node, dict):
                return {key: _folded(value) for key, value in node.items()}
            return node

        rendered = dict(_rendered())
        assert sorted(rendered) == sorted(p.name for p in fixtures.glob("*.json"))
        for name, data in rendered.items():
            text = (fixtures / name).read_text(encoding="utf-8")
            for placeholder, value in builtin_values.items():
                text = text.replace(placeholder, json.dumps(value)[1:-1])
            ours, builtin = _folded(data), _folded(json.loads(text))
            for key in ("name", "description", "welcomeMessage", "model", "toolsSettings"):
                assert ours.get(key) == builtin.get(key), (name, key)
            assert set(ours["mcpServers"]) == set(builtin["mcpServers"]) == {"sdpm"}, name
            server, builtin_server = ours["mcpServers"]["sdpm"], builtin["mcpServers"]["sdpm"]
            for key in ("command", "args", "timeout"):
                assert server[key] == builtin_server[key], (name, key)
            added = {k: v for k, v in server["env"].items() if k not in builtin_server["env"]}
            assert added == {"SDPM_AUTO_INSTALL_ASSETS": "0"}, name
            assert {k: server["env"][k] for k in builtin_server["env"]} == builtin_server["env"]

    def test_the_mcp_server_path_finds_the_managed_tool(self):
        """The rendered MCP ``env.PATH`` is the ONLY place a managed tool is visible.

        The engine shells out to ``pdftoppm``/``soffice`` by name from inside the MCP
        server that kiro-cli spawns from this config — not from any gateway
        subprocess. So this asserts the engine's own resolution (``shutil.which``
        against the rendered value).
        """
        managed = provision.paths.preview_tools_bin()
        managed.mkdir(parents=True)
        tool = _fake_tool(managed, "pdftoppm")
        for name, data in _rendered():
            assert _same_path(shutil.which("pdftoppm", path=_sdpm_env(data)["PATH"]), tool), name

    def test_a_system_tool_still_wins_the_engine_lookup(self, tmp_path: Path):
        """Appended, not prepended: the managed launcher is a fallback, not an override."""
        system_dir = tmp_path / "usr-bin"
        managed = provision.paths.preview_tools_bin()
        system_dir.mkdir(parents=True)
        managed.mkdir(parents=True)
        system_tool = _fake_tool(system_dir, "pdftoppm")
        _fake_tool(managed, "pdftoppm")
        with mock.patch.dict(os.environ, {"PATH": str(system_dir)}, clear=False):
            _name, data = _rendered()[0]
        assert _same_path(shutil.which("pdftoppm", path=_sdpm_env(data)["PATH"]), system_tool)

    def test_a_windows_shaped_path_survives_json_rendering(self):
        """A Windows ``PATH`` is full of backslashes, and ``\\U``/``\\A`` are invalid
        JSON escapes — an unescaped substitution makes every rendered config
        unparseable, i.e. no agent configs at all on Windows."""
        win_path = r"C:\Users\me\AppData\Local\Programs\Python;C:\Windows\system32"
        with mock.patch.dict(os.environ, {"PATH": win_path}, clear=False):
            rendered = _rendered()
        for _name, data in rendered:
            assert win_path in _sdpm_env(data)["PATH"]

    def test_the_rendered_path_never_contains_an_empty_element(self):
        """An empty ``PATH`` element means the CWD on POSIX — tool resolution would
        then depend on wherever the MCP server happened to be started."""
        for _name, data in _rendered():
            assert "" not in _sdpm_env(data)["PATH"].split(os.pathsep)

    def test_the_prompts_placeholder_points_into_the_app_checkout(self):
        """For an installed app the gateway's install dir IS this checkout, so the
        app-owned prompt resource is read from the repository's own `prompts/`."""
        wanted = provision.APP_ROOT / "prompts" / "spec-studio.md"
        targets = [
            Path(s.removeprefix("file://"))
            for _name, data in _rendered()
            for s in _json_strings(data)
            if s.startswith("file://")
        ]
        assert wanted in targets
        assert wanted.is_file()

    def test_a_windows_style_path_still_renders_parseable_json(self):
        """A backslash path must be JSON-escaped into the template.

        Regression test for a real Windows bug: the raw substitution produced
        `"C:\\Users\\…"`, whose `\\U` is an invalid JSON escape, so EVERY template
        failed to parse. Simulated rather than skipped so the escaping is pinned
        on every platform.
        """
        win_data = r"C:\Users\runneradmin\.kiro\crew\apps\pptx-maker\data"
        with mock.patch.object(provision.paths, "app_root", return_value=Path(win_data)):
            rendered = _rendered()
        for name, data in rendered:
            assert any(win_data in s for s in _json_strings(data)), name

    def test_a_quote_in_a_path_cannot_break_out_of_the_json_string(self):
        """The escaping is a real escape, not a backslash special-case."""
        nasty = '/tmp/we"ird\\path'
        with mock.patch.object(provision.paths, "app_root", return_value=Path(nasty)):
            rendered = _rendered()
        assert len(rendered) == 4

    def test_a_malformed_template_is_refused(self):
        """A malformed agent config is silently IGNORED by kiro-cli, surfacing
        only as "the mode is missing" — so it must fail loudly instead."""
        with pytest.raises(ValueError):
            provision.render_agent_template("{not json", provision.placeholder_values())

    def test_a_missing_agents_dir_has_no_templates(self, tmp_path: Path):
        with mock.patch.object(provision, "APP_ROOT", tmp_path / "absent"):
            assert provision.shipped_agent_templates() == []

    def test_provisioning_never_writes_into_the_app_checkout(self, tmp_path: Path):
        """The built-in rendered its agents into its install dir. For an installed
        app that dir IS this checkout: rendered files there would carry an
        executable `{UV_BIN}` the agent can rewrite, and dirty the tree an update
        verifies. Provisioning writes nothing here."""

        def _snapshot() -> dict[str, bytes]:
            return {
                str(p.relative_to(provision.APP_ROOT)): p.read_bytes()
                for sub in ("agents", "prompts")
                for p in sorted((provision.APP_ROOT / sub).rglob("*"))
                if p.is_file()
            }

        before = _snapshot()
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/opt/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_venv_ready", return_value=True),
            mock.patch.object(provision, "_seed_deck_root", side_effect=lambda *a, **k: None),
            mock.patch.object(provision, "_current_tag", return_value="v0"),
            mock.patch("backend.engine.scan_new_templates", return_value=[]),
        ):
            outcome = provision.provision_engine()
        assert outcome.ok, outcome.log
        assert _snapshot() == before


class TestSeedDeckRoot:
    """A first install seeds a deck dir that needs no macOS file-access grant;
    an existing config or existing decks must never be touched."""

    def test_seeds_a_config_dir_location_on_a_first_install(self, tmp_path: Path):
        config_path = tmp_path / "sdpm" / "config.json"
        log: list[str] = []
        with (
            mock.patch.object(provision.paths, "engine_config_path", return_value=config_path),
            mock.patch.object(provision.Path, "home", return_value=tmp_path / "home"),
        ):
            provision._seed_deck_root(log)
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["output_dir"] == provision.paths.SEEDED_DECK_ROOT

    def test_an_existing_engine_config_is_never_overwritten(self, tmp_path: Path):
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps({"output_dir": "/the/users/choice"}), encoding="utf-8")
        with mock.patch.object(provision.paths, "engine_config_path", return_value=config_path):
            provision._seed_deck_root(log=[])
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["output_dir"] == "/the/users/choice"

    def test_existing_decks_in_the_engine_default_are_left_alone(self, tmp_path: Path):
        """Someone already using the engine has decks in ~/Documents; silently
        re-pointing the output dir would strand them."""
        home = tmp_path / "home"
        existing = home / provision.paths.ENGINE_DEFAULT_DECK_ROOT
        existing.mkdir(parents=True)
        (existing / "20260101-deck").mkdir()
        config_path = tmp_path / "sdpm" / "config.json"
        with (
            mock.patch.object(provision.paths, "engine_config_path", return_value=config_path),
            mock.patch.object(provision.Path, "home", return_value=home),
        ):
            provision._seed_deck_root(log=[])
        assert not config_path.exists()

    def test_an_empty_engine_default_still_gets_seeded(self, tmp_path: Path):
        home = tmp_path / "home"
        (home / provision.paths.ENGINE_DEFAULT_DECK_ROOT).mkdir(parents=True)
        config_path = tmp_path / "sdpm" / "config.json"
        with (
            mock.patch.object(provision.paths, "engine_config_path", return_value=config_path),
            mock.patch.object(provision.Path, "home", return_value=home),
        ):
            provision._seed_deck_root(log=[])
        assert config_path.exists()


class TestProvision:
    """The top-level orchestration: what fails the run, and what only warns."""

    @pytest.fixture(autouse=True)
    def _no_real_work(self, tmp_path: Path):
        """Neutralize every side effect; each test re-patches what it cares about."""
        with (
            mock.patch.object(provision.paths, "engine_root", return_value=tmp_path / "engine"),
            mock.patch.object(provision, "_seed_deck_root"),
            mock.patch.object(provision, "_current_tag", return_value="v0.3.8"),
        ):
            yield

    def test_an_unresolvable_uv_fails_before_any_network_call(self):
        """`uv` ships as a Python dependency, so this only happens on a broken
        install — and it must say THAT rather than failing deep inside a build."""
        with (
            mock.patch.object(provision, "resolve_uv", return_value=None),
            mock.patch.object(provision, "_ensure_engine") as fetch,
        ):
            outcome = provision.provision_engine()
        assert outcome.ok is False
        assert "`uv` could not be found" in outcome.log
        assert not fetch.called, "a missing uv must stop before fetching the engine"

    def test_the_failure_message_no_longer_blames_git(self):
        """`git` is not used any more; a message naming it would send the user
        off to install something this app does not need."""
        with mock.patch.object(provision, "resolve_uv", return_value=None):
            outcome = provision.provision_engine()
        assert "git" not in outcome.log

    def test_the_resolved_uv_is_threaded_into_the_build(self):
        """Resolved ONCE and passed down, so the fetch and the two uv calls can
        never disagree about which binary they are using."""
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/opt/kirocrew/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True) as fetch,
            mock.patch.object(provision, "_ensure_venv", return_value=False) as venv,
        ):
            provision.provision_engine()
        assert fetch.call_args.args[2] == "/opt/kirocrew/uv"
        assert venv.call_args.args[2] == "/opt/kirocrew/uv"

    def test_a_refused_engine_fetch_never_builds_a_venv(self):
        """The digest-pin refusal is worthless if the build runs anyway."""
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=False),
            mock.patch.object(provision, "_ensure_venv") as venv,
        ):
            outcome = provision.provision_engine()
        assert outcome.ok is False
        assert not venv.called

    def test_a_failed_venv_build_fails_the_engine_step(self):
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_ensure_venv", return_value=False),
            mock.patch.object(provision, "_seed_deck_root") as seed,
        ):
            outcome = provision.provision_engine()
        assert outcome.ok is False
        assert not seed.called

    def test_an_installed_engine_with_a_working_venv_is_not_rebuilt(self):
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_venv_ready", return_value=True),
            mock.patch.object(provision, "_ensure_venv") as venv,
            mock.patch("backend.engine.scan_new_templates", return_value=[]),
        ):
            assert provision.provision_engine().ok is True
        assert not venv.called

    def test_a_rebuild_starts_from_a_clean_venv(self, tmp_path: Path):
        """The verify step asks for a rebuild after it failed on this venv; uv would
        otherwise keep a venv whose interpreter it cannot start."""
        venv_dir = tmp_path / "engine" / ".venv"
        venv_dir.mkdir(parents=True)
        (venv_dir / "pyvenv.cfg").write_text("home = /gone\n", encoding="utf-8")
        seen: list[bool] = []
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_venv_ready", return_value=True),
            mock.patch.object(
                provision,
                "_ensure_venv",
                side_effect=lambda *a: seen.append(venv_dir.exists()) or True,
            ),
            mock.patch("backend.engine.scan_new_templates", return_value=[]),
        ):
            assert provision.provision_engine(rebuild_venv=True).ok is True
        assert seen == [False]

    def test_a_venv_in_use_is_left_whole(self, tmp_path: Path):
        """Windows refuses to move a venv a running engine holds; nothing is deleted."""
        venv_dir = tmp_path / "engine" / ".venv"
        (venv_dir / "Lib").mkdir(parents=True)
        (venv_dir / "Lib" / "held.pyd").write_bytes(b"x")
        log: list[str] = []
        with mock.patch.object(
            provision._host,
            "rename_with_retry",
            side_effect=PermissionError(13, "Access is denied"),
        ):
            assert provision._discard_venv(tmp_path / "engine", log) is False
        assert (venv_dir / "Lib" / "held.pyd").is_file()
        assert "is in use" in log[-1]

    def test_a_venv_whose_base_interpreter_is_gone_is_rebuilt(self, tmp_path: Path):
        root = tmp_path / "engine"
        python = provision.paths.venv_python(root)
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh", encoding="utf-8")
        (root / ".venv" / "pyvenv.cfg").write_text(
            f"home = {tmp_path / 'moved-away'}\n", encoding="utf-8"
        )
        assert provision._venv_ready(root) is False

    def test_a_successful_run_reports_the_resolved_tag(self):
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_ensure_venv", return_value=True),
            mock.patch(
                "backend.engine.scan_new_templates",
                return_value=["corp"],
            ),
        ):
            outcome = provision.provision_engine()
        assert outcome.ok is True
        assert outcome.engine_tag == "v0.3.8"
        assert "analyzed 1 template(s)" in outcome.log

    def test_provisioning_does_not_register_resources_itself(self):
        """Registration belongs to the gateway's enable path and its start-up
        reconcile, not here: the gateway renders the agent templates itself. A
        detached provisioning job registering mid-run could also race a disable
        the operator made meanwhile, recreating resources the disable removed.
        The provisioner has no way to register at all: it names no registrar."""
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_ensure_venv", return_value=True),
            mock.patch("backend.engine.scan_new_templates", return_value=[]),
        ):
            outcome = provision.provision_engine()
        assert outcome.ok is True
        source = Path(provision.__file__).read_text(encoding="utf-8")
        assert "register_app" not in source and "bridges" not in source

    def test_a_template_analysis_failure_does_not_fail_provisioning(self):
        """An un-analyzed template is still usable, so this is best effort."""
        with (
            mock.patch.object(provision, "resolve_uv", return_value="/x/uv"),
            mock.patch.object(provision, "_ensure_engine", return_value=True),
            mock.patch.object(provision, "_ensure_venv", return_value=True),
            mock.patch(
                "backend.engine.scan_new_templates",
                side_effect=RuntimeError("engine exploded"),
            ),
        ):
            outcome = provision.provision_engine()
        assert outcome.ok is True
        assert "template analysis skipped" in outcome.log


class TestProvisionOutcome:
    def test_the_log_handed_to_the_ui_is_tail_bounded(self):
        """A cold `uv sync` emits megabytes; the response must stay bounded."""
        outcome = provision.ProvisionOutcome(ok=False, log="x" * 99999)
        assert len(outcome.to_dict()["log"]) == provision.LOG_TAIL_CHARS

    def test_to_dict_keeps_the_tail_not_the_head(self):
        """The FAILURE is at the end of a build log — truncating the head would
        throw away the only useful part."""
        outcome = provision.ProvisionOutcome(ok=False, log="early\n" + "x" * 8000 + "\nTHE ERROR")
        assert outcome.to_dict()["log"].endswith("THE ERROR")


class TestShippedAgentsDoNotPreAuthorizeTools:
    """No shipped agent config may carry ``allowedTools``.

    An auto-approved tool never reaches ``hooks.on_tool_call``: that hook is only
    invoked from the permission-request branch, and the tool-call branch is explicitly
    informational and cannot block. So an ``allowedTools`` entry skips the whole
    PreToolUse plane — deny rules, the governance ceiling, an enterprise
    ``enabled: false``. ``AGENTS.md`` states the same rule for the managed
    ``kirocrew-computer`` server, which is deliberately in ``tools`` but NOT
    ``allowedTools`` and ships no ``autoApprove`` key.

    These four configs pre-authorized ``read`` alongside ``web_fetch`` — the
    exfiltration pair — so URL content that talked the agent into reading a file could
    send it back out with neither call surfacing for approval.

    Removing the key costs nothing functional: the tools stay in ``tools``, so the
    agent can still call them; each call now prompts (or is auto-approved by the
    read-only policy in ``hooks.py``, AFTER the deny and governance checks).

    Meetings' three agent configs already ship no ``allowedTools`` — this brings PPTX
    in line rather than inventing a new rule.
    """

    def test_no_agent_template_carries_allowed_tools(self) -> None:
        # Anchored on the app root, not the CWD: `APP_ROOT` is derived from
        # `__file__`, so it is correct from any working directory.
        templates = provision.shipped_agent_templates()
        assert templates, "no shipped agent templates found — did the path change?"
        offenders: list[str] = []
        for path in templates:
            raw = path.read_text(encoding="utf-8")
            # Render placeholders so a template still parses as JSON.
            for placeholder in _declared_placeholders():
                raw = raw.replace(placeholder, "/rendered")
            data = json.loads(raw)
            if data.get("allowedTools"):
                offenders.append(path)
        assert offenders == [], (
            "these shipped agent configs pre-authorize tools, which skips the entire "
            "PreToolUse gate (deny rules, governance ceiling):\n  " + "\n  ".join(offenders)
        )

    def test_the_tools_themselves_are_still_offered(self) -> None:
        """The fix must not disable the agents: only the auto-approval is removed."""
        for path in provision.shipped_agent_templates():
            raw = path.read_text(encoding="utf-8")
            for placeholder in _declared_placeholders():
                raw = raw.replace(placeholder, "/rendered")
            data = json.loads(raw)
            assert data.get("tools"), f"{path} lost its tools entirely"

    def test_every_at_server_grant_resolves_to_a_declared_server(self) -> None:
        """Every ``@server``/``@server/tool`` grant names a server something declares.

        kiro-cli drops an unresolvable ``@`` reference SILENTLY at mount time:
        the agent registers, mounts without the tool, and no exception or
        warning appears anywhere — so a typo in a spec edit degrades an agent
        with zero signal. This gate makes that failure loud in CI.

        A shipped spec's ``@`` grant is resolvable when its server part names
        one of the three sources registration actually merges (see
        ``bridges._register_agents``):

        - the spec's OWN ``mcpServers`` block (e.g. pptx-maker's ``sdpm``);
        - a HOST-MANAGED server (``@kirocrew-cron``, ``@kirocrew-core``). These
          specs reference none, and the host's list of them is not public, so
          any such reference fails here and must be added deliberately;
        - the owning app's NAMESPACED servers, ``<app>:<server>`` for every
          key in the manifest's ``mcpServers`` (``bridges._own_mcp_servers``
          injects these by prefix after ``_register_mcp_servers`` writes them).

        Deliberately NOT validated: bare builtin names (kiro-cli checks those
        at registration — re-listing its vocabulary here would rot) and the
        ``/tool`` half of a reference (only the live server can enumerate its
        tools; the server lookup is the part that fails silently).
        """
        templates = provision.shipped_agent_templates()
        assert templates, "no shipped agent templates found — did the path change?"
        offenders: list[str] = []
        grants_seen = 0
        for path in templates:
            raw = path.read_text(encoding="utf-8")
            for placeholder in _declared_placeholders():
                raw = raw.replace(placeholder, "/rendered")
            data = json.loads(raw)
            resolvable = set(data.get("mcpServers") or {})
            manifest = json.loads((path.parent.parent / "app.json").read_text(encoding="utf-8"))
            app_name = manifest.get("name")
            if isinstance(app_name, str) and app_name:
                resolvable.update(
                    f"{app_name}:{server}" for server in (manifest.get("mcpServers") or {})
                )
            for entry in data.get("tools") or []:
                if not isinstance(entry, str) or not entry.startswith("@"):
                    continue
                grants_seen += 1
                remainder = entry[1:]
                server = remainder.split("/", 1)[0]
                if server not in resolvable:
                    offenders.append(f"{path}: {entry!r} (server {server!r})")
        # The gate must not pass vacuously: shipped specs DO carry @ grants
        # today, so finding none means the traversal or the spec format moved.
        assert grants_seen, "no @server grants found in any shipped spec — did the format change?"
        assert offenders == [], (
            "these shipped agent specs grant tools on a server that nothing "
            "declares — kiro-cli will silently drop them at mount time:\n  "
            + "\n  ".join(offenders)
        )


class TestTheProvisionLogIsDecodedAsUtf8:
    """`_run`'s captured output is the provisioning log the operator reads.

    ``GET /setup`` serves it straight to the dashboard
    (``{"ok": ..., "log": self.log[-LOG_TAIL_CHARS:], ...}``), so whatever this
    decode gets wrong is what a human sees while trying to work out why an
    install failed — the one moment the log has to be right.

    The child is ``uv``, which this module's own docstring calls "a static Rust
    binary": it writes UTF-8, not the console code page. But
    ``subprocess.run(..., text=True)`` with no ``encoding=`` decodes with
    ``locale.getpreferredencoding()``, which on Windows is the legacy ANSI code
    page. uv's output carries package names and absolute paths under the user's
    data home, so a non-ASCII account name is enough to reach this.

    Measured, not argued: the child exits **0** and the whole log arrives as
    ``""``. On Windows ``capture_output`` decodes on a helper thread, so the
    error kills that thread rather than the call and ``proc.stdout`` is ``None``;
    the operator gets a blank log for a run that printed plenty. On POSIX the
    same decode raises `UnicodeDecodeError` — a `ValueError`, so neither
    ``except subprocess.TimeoutExpired`` nor
    ``except (OSError, subprocess.SubprocessError)`` catches it and it escapes
    ``_run`` entirely.
    """

    #: Not valid UTF-8 (``0xff`` never begins a sequence), so this is red on
    #: every host — it turns on the decode being strict, not on the host codec.
    PAYLOAD = b"Resolved 41 packages\nerror: failed at " + bytes([0xFF, 0xFE]) + b"/pkg\n"

    def _argv(self) -> list[str]:
        return [
            sys.executable,
            "-c",
            f"import sys;sys.stdout.buffer.write({self.PAYLOAD!r});sys.stdout.buffer.flush()",
        ]

    def test_undecodable_uv_output_still_reaches_the_log(self, tmp_path):
        """A malformed byte must cost one character, not the entire log."""
        with pytest.raises(UnicodeDecodeError):
            self.PAYLOAD.decode("utf-8")  # guard the guard

        def run(_argv, *, mode="standard", strip_python_env=False, **kw):
            return subprocess.run(self._argv(), **kw)  # noqa: S603 - test-only, fixed argv

        with mock.patch.object(provision, "run_sandboxed", side_effect=run):
            code, out = provision._run(self._argv(), cwd=str(tmp_path), timeout=30)

        assert code == 0
        assert "Resolved 41 packages" in out, "the log must survive one bad byte"
        assert "error: failed at" in out
