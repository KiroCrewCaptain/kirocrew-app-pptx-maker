"""The icon packs: pinned archives, the engine's own scripts, and a safe replace.

``tests/fixtures/engine-scripts/`` holds, byte for byte as they are at the pinned
engine commit (MIT-0, see ATTRIBUTION.md), the engine's two icon scripts
(``scripts/``) and the installer they wrap (``sdpm/knowledge/assets/download.py``,
with the two package ``__init__`` files on its import path). The two modules the
installer imports and does not need here, ``sdpm.config`` and the
``sdpm.knowledge.assets`` package itself, are stand-ins written for these tests
(``tests/fixtures/engine-stubs/``). So the fixed snippets that feed the installer a
verified local archive are run against the real scripts here, through the same
sandboxed-run seam as in the gateway (the fake host runs the argv unwrapped). An
engine bump that changes any of those files must update the fixture, and this test
then says whether the snippets still fit.

The replace is the #42577 class: the previous pack is set aside, the new one renamed
in, and only then is the set-aside copy removed, so a file another program holds open
can never leave a pack half deleted.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from backend import _host, engine, icon_packs, paths
from fakehost import SandboxUnavailableError as HostRefusal

FIXTURE_ENGINE = Path(__file__).resolve().parent / "fixtures" / "engine-scripts"
FIXTURE_STUBS = Path(__file__).resolve().parent / "fixtures" / "engine-stubs"

#: The fixture files' digests at the pinned engine commit, paths relative to the
#: engine's ``sdpm/`` package dir; a change is an engine bump.
_FIXTURE_DIGESTS = {
    "scripts/download_aws_icons.py": (
        "be51cff26cf8482760c3b15728b09802024bf076dce9ba9eb1baba0278567d16"
    ),
    "scripts/download_material_icons.py": (
        "237dfe23df158ebe763bbc6bc37ff4c6e8208cbc5fd45690bf18a36666b3ac4a"
    ),
    "sdpm/__init__.py": "2aeedf276bd1bea1627f10d83d6f1922a58d07d0f15121ef0b19b0edbe85a44b",
    "sdpm/knowledge/__init__.py": (
        "3e26d6d0441ce012262c485eaa66819516b5ce79520361c28fdd2cba3771cf9b"
    ),
    "sdpm/knowledge/assets/download.py": (
        "9ce4516537ecf23255fdee27bd0272c8cf3a32de817158a09fbcae7a4ff45034"
    ),
}


@pytest.fixture
def engine_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An engine ``sdpm/`` package dir holding the real icon scripts, run by this interpreter."""
    skill = tmp_path / "engine" / "sdpm"
    shutil.copytree(FIXTURE_ENGINE, skill)
    shutil.copytree(FIXTURE_STUBS, skill, dirs_exist_ok=True)
    mcp = tmp_path / "engine" / "servers" / "local"
    mcp.mkdir(parents=True)
    monkeypatch.setattr(paths, "engine_skill_dir", lambda: skill)
    monkeypatch.setattr(paths, "engine_mcp_dir", lambda: mcp)
    monkeypatch.setattr(paths, "engine_python", lambda: Path(sys.executable))
    return skill


def _manifest(pack: Path) -> dict:
    """The pack's manifest, read in UTF-8, the encoding the engine's installer writes it in."""
    with open(pack / "manifest.json", encoding="utf-8") as handle:
        return json.load(handle)


def _aws_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr(
            "Architecture-Service-Icons_01302026/Arch_Compute/48/Arch_AWS-Lambda_48.svg", "<svg/>"
        )
        bundle.writestr(
            "Resource-Icons_01302026/Res_Storage/Res_Amazon-Simple-Storage-Service_Bucket_48.svg",
            "<svg/>",
        )
        bundle.writestr("Architecture-Group-Icons_01302026/AWS-Cloud-logo_32.svg", "<svg/>")
        bundle.writestr(
            "Architecture-Service-Icons_01302026/Arch_Compute/64/Arch_AWS-Lambda_64.svg", "x"
        )
        bundle.writestr("__MACOSX/._Arch_AWS-Lambda_48.svg", "junk")
    return path


def _tar_member(tar: tarfile.TarFile, name: str, data: bytes = b"<svg/>", **kw) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    for key, value in kw.items():
        setattr(info, key, value)
    tar.addfile(info, io.BytesIO(data))


def _material_tgz(path: Path) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        _tar_member(tar, "package/outlined/search.svg")
        _tar_member(tar, "package/outlined/arrow_back-fill.svg")
        _tar_member(tar, "package/rounded/search.svg")
        _tar_member(tar, "package/outlined/Not_Allowed.svg")
        _tar_member(tar, "package/outlined/../../escape.svg")
        _tar_member(tar, "package/outlined/huge.svg", b"x" * ((1 << 20) + 1))
        link = tarfile.TarInfo("package/outlined/link.svg")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
        _tar_member(tar, "package/LICENSE", b"Apache")
    return path


class TestTheEnginesScripts:
    def test_the_fixtures_are_the_pinned_engines_scripts(self) -> None:
        # Compared with LF line endings: a Windows checkout may write CRLF, and the
        # tree cannot carry a `.gitattributes` (adoption refuses one at the root).
        shipped = sorted(
            p.relative_to(FIXTURE_ENGINE).as_posix() for p in FIXTURE_ENGINE.rglob("*.py")
        )
        assert shipped == sorted(_FIXTURE_DIGESTS)
        for name, digest in _FIXTURE_DIGESTS.items():
            data = (FIXTURE_ENGINE / name).read_bytes().replace(b"\r\n", b"\n")
            assert hashlib.sha256(data).hexdigest() == digest, name

    def test_the_stand_ins_replace_only_what_the_installer_does_not_need(self) -> None:
        """No engine file is both a fixture and a stand-in, so a stub never hides one."""
        stubs = {p.relative_to(FIXTURE_STUBS).as_posix() for p in FIXTURE_STUBS.rglob("*.py")}
        assert stubs == {"sdpm/config.py", "sdpm/knowledge/assets/__init__.py"}
        assert not stubs & set(_FIXTURE_DIGESTS)

    def test_the_aws_pack_is_built_by_the_engines_script_from_the_local_zip(
        self, engine_tree: Path, tmp_path: Path, fake_host
    ) -> None:
        archive = _aws_zip(tmp_path / "aws.zip")
        pack, error = icon_packs.build_pack("aws", archive)
        assert error == "" and pack is not None, error
        manifest = _manifest(pack)
        assert manifest["source"] == "aws"
        assert sorted(i["file"] for i in manifest["icons"]) == [
            "AWS-Cloud-logo_32.svg",
            "Arch_AWS-Lambda_48.svg",
            "Res_Amazon-Simple-Storage-Service_Bucket_48.svg",
        ]
        lam = next(i for i in manifest["icons"] if i["file"] == "Arch_AWS-Lambda_48.svg")
        assert "lambda" in lam["tags"] and lam["type"] == "service"
        # Through the gateway's sandboxed run, in strict mode, with the engine venv.
        (call,) = fake_host.sandbox.calls
        assert call.mode == "strict" and call.argv[:2] == [sys.executable, "-c"]
        assert call.argv[2] == icon_packs._AWS_SNIPPET

    def test_the_material_pack_needs_no_git_and_takes_only_outlined_svgs(
        self, engine_tree: Path, tmp_path: Path, fake_host
    ) -> None:
        archive = _material_tgz(tmp_path / "material.tgz")
        pack, error = icon_packs.build_pack("material", archive)
        assert error == "" and pack is not None, error
        manifest = _manifest(pack)
        assert manifest["source"] == "material"
        assert sorted(i["file"] for i in manifest["icons"]) == ["arrow_back-fill.svg", "search.svg"]
        assert sorted(p.name for p in pack.iterdir()) == [
            "arrow_back-fill.svg",
            "manifest.json",
            "search.svg",
        ]
        assert not (tmp_path / "escape.svg").exists()
        # One child, the fixed snippet: the script's `git` calls are answered locally.
        (call,) = fake_host.sandbox.calls
        assert call.argv[2] == icon_packs._MATERIAL_SNIPPET

    def test_a_failed_build_keeps_the_scripts_own_output(
        self, engine_tree: Path, tmp_path: Path
    ) -> None:
        bad = tmp_path / "aws.zip"
        bad.write_bytes(b"not a zip")
        pack, error = icon_packs.build_pack("aws", bad)
        assert pack is None
        assert "the aws icon build failed (exit 1)" in error
        assert "BadZipFile" in error

    def test_the_material_stand_in_refuses_any_other_command(
        self, engine_tree: Path, tmp_path: Path
    ) -> None:
        installer = engine_tree / "sdpm" / "knowledge" / "assets" / "download.py"
        # The names the wrapper script imports, then an installer that runs another command.
        installer.write_text(
            "import subprocess\n"
            "MATERIAL_CATEGORIES = MATERIAL_REPO_URL = _categorize = source_main = None\n"
            "MATERIAL_SVG_SUBDIR = 'svg'\n"
            "def install_assets(sources, dest=None):\n"
            "    subprocess.run(['curl', 'https://example.invalid'])\n",
            encoding="utf-8",
        )
        pack, error = icon_packs.build_pack("material", _material_tgz(tmp_path / "m.tgz"))
        assert pack is None
        assert "unexpected command" in error

    def test_a_sandbox_refusal_reaches_the_caller(
        self, engine_tree: Path, tmp_path: Path, fake_host
    ) -> None:
        fake_host.sandbox.refuse = HostRefusal("no backend", kind="no_backend")
        with pytest.raises(_host.SandboxUnavailableError):
            icon_packs.build_pack("aws", _aws_zip(tmp_path / "aws.zip"))


class TestArchives:
    def test_each_archive_is_pinned_by_digest_and_length(self) -> None:
        assert set(icon_packs.ARCHIVES) == set(icon_packs.SOURCES) == {"aws", "material"}
        for archive in icon_packs.ARCHIVES.values():
            assert len(archive.sha256) == 64 and int(archive.sha256, 16) >= 0
            assert archive.size > 0
            # Exactly one source of bytes each.
            assert (archive.url is None) != (archive.bundled is None)
        assert icon_packs.ARCHIVES["aws"].url.startswith("https://d1.awsstatic.com/")

    def test_the_material_archive_ships_with_the_app_and_matches_its_pin(self) -> None:
        archive = icon_packs.ARCHIVES["material"]
        assert archive.url is None
        shipped = icon_packs.APP_TREE / archive.bundled
        assert shipped.stat().st_size == archive.size == 1_939_520
        assert hashlib.sha256(shipped.read_bytes()).hexdigest() == archive.sha256
        # Its Apache-2.0 license and the notice travel beside it.
        folder = shipped.parent
        assert (folder / "LICENSE").read_text(encoding="utf-8").lstrip().startswith(
            "Apache License"
        )
        notice = (folder / "NOTICE").read_text(encoding="utf-8")
        assert archive.sha256 in notice and "Apache License" in notice
        with tarfile.open(shipped, "r:gz") as tar:
            license_member = tar.extractfile("package/LICENSE")
            assert license_member is not None
            # LICENSE is that member, unchanged (line endings aside, for a Windows checkout).
            assert license_member.read().replace(b"\r\n", b"\n") == (
                folder / "LICENSE"
            ).read_bytes().replace(b"\r\n", b"\n")

    def test_no_package_registry_is_named_anywhere_in_the_backend(self) -> None:
        """The Material pack needs no download, so nothing may ask a registry or read
        its configuration (an ``.npmrc`` is a credential file the sandbox hides)."""
        for module in (icon_packs.APP_TREE / "backend").glob("*.py"):
            text = module.read_text(encoding="utf-8")
            assert "registry.npmjs.org" not in text, module.name
            assert ".npmrc" not in text, module.name

    def test_the_bundled_archive_is_copied_with_no_download(self, app_ctx) -> None:
        log: list[str] = []
        archive = icon_packs.ARCHIVES["material"]
        with mock.patch.object(_host, "verified_download") as fetch:
            path, error = icon_packs.fetch_archive("material", log)
        assert error == ""
        assert path == icon_packs.archive_dir() / archive.filename
        assert hashlib.sha256(path.read_bytes()).hexdigest() == archive.sha256
        fetch.assert_not_called()
        assert log == ["[material] using the copy that ships with PPTX Maker"]
        assert not list(icon_packs.archive_dir().glob("*.part"))

    def test_the_bundled_copy_ignores_the_download_switch(self, monkeypatch, app_ctx) -> None:
        monkeypatch.setenv(icon_packs.SKIP_DOWNLOAD_ENV, "1")
        path, error = icon_packs.fetch_archive("material", [])
        assert error == "" and path is not None

    def test_a_damaged_bundled_archive_says_so_and_downloads_nothing(
        self, monkeypatch, tmp_path: Path, app_ctx
    ) -> None:
        monkeypatch.setattr(icon_packs, "APP_TREE", tmp_path)
        archive = icon_packs.ARCHIVES["material"]
        shipped = tmp_path / archive.bundled
        shipped.parent.mkdir(parents=True)
        shipped.write_bytes(b"not the archive")
        with mock.patch.object(_host, "verified_download") as fetch:
            path, error = icon_packs.fetch_archive("material", [])
        assert path is None
        assert "ships with PPTX Maker is missing or damaged" in error
        assert archive.sha256 in error and "reinstall" in error
        fetch.assert_not_called()

    def test_a_copy_that_does_not_match_is_refused_and_removed(
        self, monkeypatch, app_ctx
    ) -> None:
        archive = icon_packs.ARCHIVES["material"]
        real = icon_packs._matches
        monkeypatch.setattr(
            icon_packs, "_matches", lambda path, pin: real(path, pin) and path.suffix != ".part"
        )
        path, error = icon_packs.fetch_archive("material", [])
        assert path is None
        assert "does not match the one that ships with PPTX Maker" in error
        folder = icon_packs.archive_dir()
        assert not (folder / archive.filename).exists()
        assert not list(folder.glob("*.part"))

    def test_a_half_written_copy_from_an_earlier_run_is_cleared(self, app_ctx) -> None:
        archive = icon_packs.ARCHIVES["material"]
        folder = icon_packs.archive_dir()
        folder.mkdir(parents=True)
        stale = folder / f"{archive.filename}.0badc0de.part"
        stale.write_bytes(b"half")
        path, error = icon_packs.fetch_archive("material", [])
        assert error == "" and path is not None
        assert not stale.exists()

    def test_a_missing_archive_comes_through_the_verified_download(self, app_ctx) -> None:
        log: list[str] = []
        archive = icon_packs.ARCHIVES["aws"]
        with mock.patch.object(_host, "verified_download", return_value=(True, "")) as fetch:
            path, error = icon_packs.fetch_archive("aws", log)
        assert error == ""
        assert path == icon_packs.archive_dir() / archive.filename
        fetch.assert_called_once_with(path, archive.url, sha256=archive.sha256, size=archive.size)

    def test_a_verified_archive_already_on_disk_is_reused(self, monkeypatch, app_ctx) -> None:
        data = b"pinned bytes"
        pinned = icon_packs.IconArchive(
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            filename="a.zip",
            url="https://example.invalid/a.zip",
        )
        monkeypatch.setitem(icon_packs.ARCHIVES, "aws", pinned)
        icon_packs.archive_dir().mkdir(parents=True)
        (icon_packs.archive_dir() / "a.zip").write_bytes(data)
        with mock.patch.object(_host, "verified_download") as fetch:
            path, error = icon_packs.fetch_archive("aws", [])
        assert error == "" and path is not None
        fetch.assert_not_called()

    def test_a_corrupt_archive_on_disk_is_fetched_again(self, monkeypatch, app_ctx) -> None:
        data = b"pinned bytes"
        pinned = icon_packs.IconArchive(
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
            filename="a.zip",
            url="https://example.invalid/a.zip",
        )
        monkeypatch.setitem(icon_packs.ARCHIVES, "aws", pinned)
        icon_packs.archive_dir().mkdir(parents=True)
        (icon_packs.archive_dir() / "a.zip").write_bytes(b"tampered!!!!")
        with mock.patch.object(_host, "verified_download", return_value=(True, "")) as fetch:
            icon_packs.fetch_archive("aws", [])
        fetch.assert_called_once()
        assert not (icon_packs.archive_dir() / "a.zip").exists()

    def test_a_refused_download_says_why(self, app_ctx) -> None:
        with mock.patch.object(
            _host,
            "verified_download",
            return_value=(False, "HTTPS download failed from https://d1.awsstatic.com: refused"),
        ):
            path, error = icon_packs.fetch_archive("aws", [])
        assert path is None
        assert error == (
            "the aws icon download was refused: "
            "HTTPS download failed from https://d1.awsstatic.com: refused"
        )


class TestProvisionedMarker:
    """Icon packs are keyed on the engine tag and gated on the pack's manifest
    actually existing, so an interrupted download cannot read as 'done'."""

    def _marker(self, target: Path, data: object) -> None:
        (target / engine.ICON_MARKER_FILENAME).write_text(json.dumps(data), encoding="utf-8")

    def _pack(self, target: Path, source: str) -> None:
        (target / source).mkdir(parents=True, exist_ok=True)
        (target / source / "manifest.json").write_text("{}", encoding="utf-8")

    def test_no_or_corrupt_marker_means_nothing_is_provisioned(self, tmp_path: Path) -> None:
        assert icon_packs.provisioned(tmp_path, "v1") == {}
        (tmp_path / engine.ICON_MARKER_FILENAME).write_text("{not json", encoding="utf-8")
        assert icon_packs.provisioned(tmp_path, "v1") == {}

    def test_a_marker_from_another_engine_version_is_ignored(self, tmp_path: Path) -> None:
        for source in icon_packs.SOURCES:
            self._pack(tmp_path, source)
        self._marker(tmp_path, {"tag": "v0.0.1", "sources": {s: True for s in icon_packs.SOURCES}})
        assert icon_packs.provisioned(tmp_path, "v0.3.8") == {}

    def test_a_marker_without_the_pack_on_disk_is_not_done(self, tmp_path: Path) -> None:
        self._marker(tmp_path, {"tag": "v1", "sources": {s: True for s in icon_packs.SOURCES}})
        assert icon_packs.provisioned(tmp_path, "v1") == {}

    def test_a_matching_marker_with_the_pack_present_is_done(self, tmp_path: Path) -> None:
        for source in icon_packs.SOURCES:
            self._pack(tmp_path, source)
        icon_packs.write_marker(tmp_path, "v1", {s: True for s in icon_packs.SOURCES})
        assert set(icon_packs.provisioned(tmp_path, "v1")) == set(icon_packs.SOURCES)

    def test_a_malformed_marker_is_ignored(self, tmp_path: Path) -> None:
        self._marker(tmp_path, [1, 2])
        assert icon_packs.provisioned(tmp_path, "v1") == {}
        self._marker(tmp_path, {"tag": "v1", "sources": "all"})
        assert icon_packs.provisioned(tmp_path, "v1") == {}


def _generated(tmp_path: Path, *names: str) -> Path:
    generated = tmp_path / "build" / "aws"
    generated.mkdir(parents=True)
    (generated / "manifest.json").write_text("{}", encoding="utf-8")
    for name in names:
        (generated / name).write_text("new", encoding="utf-8")
    return generated


def _previous(destination: Path, *names: str) -> None:
    destination.mkdir(parents=True)
    for name in names:
        (destination / name).write_text("old", encoding="utf-8")


class TestRelocatePack:
    def test_moves_the_generated_pack_into_place(self, tmp_path: Path) -> None:
        generated = _generated(tmp_path)
        destination = tmp_path / "assets" / "aws"
        destination.parent.mkdir(parents=True)
        icon_packs.relocate_pack(generated, destination)
        assert (destination / "manifest.json").is_file()
        assert not generated.exists()

    def test_replaces_a_previous_pack_whole(self, tmp_path: Path) -> None:
        """A re-download must not merge into the old pack: a renamed icon would linger."""
        destination = tmp_path / "assets" / "aws"
        _previous(destination, "stale-icon.svg")
        icon_packs.relocate_pack(_generated(tmp_path, "a.svg"), destination)
        assert sorted(p.name for p in destination.iterdir()) == ["a.svg", "manifest.json"]
        assert sorted(p.name for p in destination.parent.iterdir()) == ["aws"]

    def test_leftovers_of_an_interrupted_run_are_cleared_first(self, tmp_path: Path) -> None:
        destination = tmp_path / "assets" / "aws"
        destination.parent.mkdir(parents=True)
        for leftover in ("aws.new", "aws.old.deadbeef"):
            (destination.parent / leftover).mkdir()
            (destination.parent / leftover / "junk").write_text("x", encoding="utf-8")
        icon_packs.relocate_pack(_generated(tmp_path), destination)
        assert sorted(p.name for p in destination.parent.iterdir()) == ["aws"]
        assert not (destination / "junk").exists()

    def test_a_previous_pack_held_open_is_left_whole(self, tmp_path: Path) -> None:
        """#42577: the old pack is never deleted before the new one is in place.

        Windows refuses to rename a folder while another program holds a file in it
        open. POSIX allows that rename, so the refusal is simulated at the rename the
        app makes (after its retry), which is where Windows raises it.
        """
        destination = tmp_path / "assets" / "aws"
        _previous(destination, "a.svg", "b.svg", "manifest.json", "z.svg")
        real = _host.rename_with_retry

        def held(src, dst):
            if Path(src) == destination:
                raise PermissionError(13, "The process cannot access the file")
            return real(src, dst)

        with mock.patch.object(_host, "rename_with_retry", side_effect=held):
            with pytest.raises(icon_packs.PackInUse, match="in use by another program"):
                icon_packs.relocate_pack(_generated(tmp_path, "a.svg"), destination)
        assert sorted(p.name for p in destination.iterdir()) == [
            "a.svg",
            "b.svg",
            "manifest.json",
            "z.svg",
        ]
        assert all(
            (destination / n).read_text(encoding="utf-8") == "old" for n in ("a.svg", "z.svg")
        )
        assert sorted(p.name for p in destination.parent.iterdir()) == ["aws"]

    def test_a_new_pack_that_cannot_move_in_puts_the_previous_one_back(
        self, tmp_path: Path
    ) -> None:
        destination = tmp_path / "assets" / "aws"
        _previous(destination, "old.svg")
        real = _host.rename_with_retry

        def refuse_the_new_one(src, dst):
            if Path(dst) == destination and Path(src).name == "aws.new":
                raise PermissionError(13, "Access is denied")
            return real(src, dst)

        with mock.patch.object(_host, "rename_with_retry", side_effect=refuse_the_new_one):
            with pytest.raises(OSError):
                icon_packs.relocate_pack(_generated(tmp_path), destination)
        assert sorted(p.name for p in destination.iterdir()) == ["old.svg"]
        assert sorted(p.name for p in destination.parent.iterdir()) == ["aws"]

    def test_a_previous_pack_a_failed_run_preserved_is_put_back_first(self, tmp_path: Path) -> None:
        """A run that could neither move the new pack in nor put the old one back left
        only `<name>.old.*`; the next run restores it before it removes anything."""
        destination = tmp_path / "assets" / "aws"
        preserved = tmp_path / "assets" / "aws.old.c0ffee00"
        _previous(preserved, "old.svg", "manifest.json")
        real = _host.rename_with_retry

        def refuse_the_new_one(src, dst):
            if Path(src).name == "aws.new":
                raise PermissionError(13, "Access is denied")
            return real(src, dst)

        with mock.patch.object(_host, "rename_with_retry", side_effect=refuse_the_new_one):
            with pytest.raises(OSError):
                icon_packs.relocate_pack(_generated(tmp_path), destination)
        # The new pack failed to move in again, and the old pack is whole at its name.
        assert sorted(p.name for p in destination.iterdir()) == ["manifest.json", "old.svg"]
        assert sorted(p.name for p in destination.parent.iterdir()) == ["aws"]

    def test_a_set_aside_copy_that_cannot_be_removed_yet_does_not_fail_the_install(
        self, tmp_path: Path
    ) -> None:
        destination = tmp_path / "assets" / "aws"
        _previous(destination, "old.svg")
        real = _host.rmtree_force

        def keep_the_old_copy(path):
            return False if ".old." in Path(path).name else real(path)

        with mock.patch.object(_host, "rmtree_force", side_effect=keep_the_old_copy):
            icon_packs.relocate_pack(_generated(tmp_path), destination)
        assert (destination / "manifest.json").is_file()
        # The next run clears it.
        icon_packs.relocate_pack(_generated(tmp_path / "again"), destination)
        assert sorted(p.name for p in destination.parent.iterdir()) == ["aws"]

    def test_the_renames_wait_out_a_brief_windows_hold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The app's own retry (a gateway below App Kit level 21): a sharing violation
        that clears within the budget costs a short wait, not the install."""
        from backend import _fs

        monkeypatch.setattr(_fs, "_WINDOWS", True)
        monkeypatch.setattr(_fs.time, "sleep", lambda seconds: None)
        destination = tmp_path / "assets" / "aws"
        _previous(destination, "old.svg")
        real_rename = _fs.os.rename
        held = {"left": 2}

        def rename(src, dst):
            if Path(src) == destination and held["left"]:
                held["left"] -= 1
                error = PermissionError(13, "The process cannot access the file")
                error.winerror = 32  # type: ignore[attr-defined]
                raise error
            return real_rename(src, dst)

        with mock.patch.object(_fs.os, "rename", side_effect=rename):
            icon_packs.relocate_pack(_generated(tmp_path), destination)
        assert held["left"] == 0
        assert (destination / "manifest.json").is_file()


class TestInstall:
    @pytest.fixture
    def target(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        target = tmp_path / "sdpm" / "assets"
        monkeypatch.setattr(engine, "user_config_dir", lambda: tmp_path / "sdpm")
        monkeypatch.setattr(engine, "engine_tag", lambda: "v0.3.8")
        return target

    def _fake(
        self, monkeypatch, tmp_path: Path, *, fail: dict[str, str] | None = None
    ) -> list[str]:
        built: list[str] = []
        fail = fail or {}

        def fetch(source, log):
            if source in fail and fail[source] == "fetch":
                return None, f"the {source} icon download was refused: timeout"
            return tmp_path / f"{source}.archive", ""

        def build(source, archive):
            built.append(source)
            out = tmp_path / "build" / source
            out.mkdir(parents=True, exist_ok=True)
            (out / "manifest.json").write_text("{}", encoding="utf-8")
            return out, ""

        monkeypatch.setattr(icon_packs, "fetch_archive", fetch)
        monkeypatch.setattr(icon_packs, "build_pack", build)
        return built

    def test_every_pack_is_installed_and_marked(self, target, monkeypatch, tmp_path) -> None:
        self._fake(monkeypatch, tmp_path)
        progress: list[dict[str, str]] = []
        outcome = icon_packs.install(force=False, log=[], on_progress=progress.append)
        assert outcome.ok and outcome.error == ""
        assert outcome.per_source == {"aws": "done", "material": "done"}
        assert set(icon_packs.provisioned(target, "v0.3.8")) == {"aws", "material"}
        assert {"aws": "running", "material": "pending"} in progress

    def test_one_failed_source_does_not_cost_the_other(self, target, monkeypatch, tmp_path) -> None:
        self._fake(monkeypatch, tmp_path, fail={"aws": "fetch"})
        outcome = icon_packs.install(force=False, log=[], on_progress=lambda s: None)
        assert outcome.ok is False
        assert outcome.per_source == {"aws": "error", "material": "done"}
        assert outcome.error == "the aws icon download was refused: timeout"
        assert icon_packs.provisioned(target, "v0.3.8") == {"material": True}

    def test_an_installed_pack_is_skipped_unless_forced(
        self, target, monkeypatch, tmp_path
    ) -> None:
        built = self._fake(monkeypatch, tmp_path)
        icon_packs.install(force=False, log=[], on_progress=lambda s: None)
        assert built == ["aws", "material"]
        icon_packs.install(force=False, log=[], on_progress=lambda s: None)
        assert built == ["aws", "material"]
        icon_packs.install(force=True, log=[], on_progress=lambda s: None)
        assert built == ["aws", "material", "aws", "material"]

    def test_a_held_pack_is_reported_as_in_use(self, target, monkeypatch, tmp_path) -> None:
        self._fake(monkeypatch, tmp_path)
        monkeypatch.setattr(
            icon_packs,
            "relocate_pack",
            mock.Mock(side_effect=icon_packs.PackInUse(13, "the previous pack is in use")),
        )
        outcome = icon_packs.install(force=True, log=[], on_progress=lambda s: None)
        assert outcome.in_use is True
        assert "could not be replaced: the previous pack is in use" in outcome.error

    def test_a_failed_forced_rebuild_keeps_the_working_pack_recorded(
        self, target, monkeypatch, tmp_path
    ) -> None:
        """The previous pack stays in place when its replacement cannot move in, and it
        still serves this engine version, so it must not read as missing afterwards."""
        self._fake(monkeypatch, tmp_path)
        assert icon_packs.install(force=False, log=[], on_progress=lambda s: None).ok
        real = icon_packs.relocate_pack

        def relocate(generated: Path, destination: Path) -> None:
            if destination.name == "aws":
                raise icon_packs.PackInUse(13, "the previous pack is in use")
            real(generated, destination)

        monkeypatch.setattr(icon_packs, "relocate_pack", relocate)
        outcome = icon_packs.install(force=True, log=[], on_progress=lambda s: None)
        assert outcome.ok is False and outcome.in_use is True
        assert outcome.per_source == {"aws": "error", "material": "done"}
        assert icon_packs.provisioned(target, "v0.3.8") == {"aws": True, "material": True}
        assert outcome.target == target

    def test_a_pack_that_was_never_installed_stays_missing_after_a_failure(
        self, target, monkeypatch, tmp_path
    ) -> None:
        self._fake(monkeypatch, tmp_path, fail={"aws": "fetch"})
        icon_packs.install(force=True, log=[], on_progress=lambda s: None)
        assert "aws" not in icon_packs.provisioned(target, "v0.3.8")

    def test_a_marker_that_cannot_be_written_fails_the_install(
        self, target, monkeypatch, tmp_path
    ) -> None:
        """Without the marker no later run, and not "ready", sees the packs, so the
        step must not read as done with nothing to say why."""
        self._fake(monkeypatch, tmp_path)

        def refuse(path, data, **_kwargs) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(icon_packs._host, "atomic_write", refuse)
        outcome = icon_packs.install(force=False, log=[], on_progress=lambda s: None)
        assert outcome.ok is False
        assert "cannot record the installed icon packs" in outcome.error
        assert "No space left on device" in outcome.error

    def test_a_not_ready_engine_is_an_error_not_a_crash(self, monkeypatch) -> None:
        monkeypatch.setattr(engine, "user_config_dir", lambda: None)
        outcome = icon_packs.install(force=False, log=[], on_progress=lambda s: None)
        assert outcome.ok is False and "not ready" in outcome.error
