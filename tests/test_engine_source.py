"""Tests for the digest-pinned engine fetch (`backend/engine_source.py`).

The engine is third-party code fetched at runtime and then BUILT and EXECUTED
(``uv sync`` compiles wheels; the app's agents drive the engine), so the two
things that decide whether unvetted code runs are pinned hard here:

1. the **sha256 over the received bytes** — a mismatch must refuse, and must do
   so before anything is extracted, built or run;
2. **safe extraction** — ``tarfile.extractall`` writes wherever a member name
   points, so a traversal, absolute, symlink or device member must be refused.

No test reaches the network: the download is either mocked or the archive is a
tarball this file builds itself. A real transfer goes through the fake context's
``verified_download`` (``tests/fakehost.py``) over a mocked opener, so it lands
in the context's data directory, as the gateway's does.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

from backend import engine_source
from fakehost import FakeCtx


def _tar_bytes(entries: list[tarfile.TarInfo], payloads: dict[str, bytes]) -> bytes:
    """Build a ``.tar.gz`` from explicit TarInfo members. Used for hostile tars."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info in entries:
            data = payloads.get(info.name, b"")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


#: The root ``uv.lock`` (the engine's one workspace lock) every tree built here carries.
_LOCK = b'version = 1\n[[package]]\nname = "mcp"\nversion = "1.26.0"\n'


@pytest.fixture(autouse=True)
def _pin_the_test_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the lock pin at `_LOCK`; the real one hashes the real engine's lock."""
    monkeypatch.setattr(
        engine_source, "ENGINE_LOCK_SHA256", hashlib.sha256(_LOCK).hexdigest(), raising=False
    )


def _write_lock(root: Path, data: bytes = _LOCK) -> None:
    (root / "servers" / "local").mkdir(parents=True, exist_ok=True)
    (root / "uv.lock").write_bytes(data)


def _benign_engine_tar(wrapper_name: str = "repo-abc123") -> bytes:
    """A tarball shaped like the real one: one wrapper dir holding the uv workspace
    (its root ``uv.lock``) and the ``servers/local`` member the agents run."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in (wrapper_name, f"{wrapper_name}/servers", f"{wrapper_name}/servers/local"):
            folder = tarfile.TarInfo(name)
            folder.type = tarfile.DIRTYPE
            folder.mode = 0o755
            tar.addfile(folder)
        for name, payload in (
            ("servers/local/pyproject.toml", b"[project]\nname = 'sdpm-mcp-local'\n"),
            ("uv.lock", _LOCK),
        ):
            f = tarfile.TarInfo(f"{wrapper_name}/{name}")
            f.size = len(payload)
            f.mode = 0o644
            tar.addfile(f, io.BytesIO(payload))
    return buf.getvalue()


class TestThePin:
    def test_the_commit_is_a_full_sha(self):
        """A short sha is ambiguous and an abbreviation can become non-unique."""
        assert len(engine_source.ENGINE_COMMIT) == 40
        assert all(c in "0123456789abcdef" for c in engine_source.ENGINE_COMMIT)

    def test_the_digest_is_a_full_sha256(self):
        """The trust anchor: a truncated digest would weaken it silently."""
        assert len(engine_source.ENGINE_TARBALL_SHA256) == 64
        assert all(c in "0123456789abcdef" for c in engine_source.ENGINE_TARBALL_SHA256)

    def test_the_archive_url_is_https_and_names_the_commit(self):
        """Fetched by COMMIT, never by tag: a tag is a mutable ref, and this URL
        is the only thing that decides which tree arrives."""
        url = engine_source.archive_url()
        assert url.startswith("https://")
        assert engine_source.ENGINE_COMMIT in url
        assert engine_source.ENGINE_TAG not in url

    def test_the_archive_url_is_the_host_that_serves_the_file(self):
        """The verified download follows a redirect only on the same host, and
        ``github.com/<repo>/archive/`` redirects to another one."""
        assert engine_source.archive_url() == (
            f"https://codeload.github.com/{engine_source.ENGINE_SLUG}/tar.gz/"
            f"{engine_source.ENGINE_COMMIT}"
        )
        assert engine_source.ENGINE_REPO == f"https://github.com/{engine_source.ENGINE_SLUG}"

    def test_the_size_is_a_positive_byte_count(self):
        size = engine_source.ENGINE_TARBALL_SIZE
        assert isinstance(size, int) and not isinstance(size, bool) and size > 0

    def test_the_tag_is_display_only(self):
        """`ENGINE_TAG` must not be able to influence the fetch — it exists so
        the UI can show a version, and it is only ever reported for a tree whose
        digest matched."""
        assert engine_source.ENGINE_TAG not in engine_source.archive_url()


class TestUrlOverride:
    def test_an_https_override_is_honoured(self, monkeypatch: pytest.MonkeyPatch):
        """For a mirrored / air-gapped deployment. The digest still gates it."""
        monkeypatch.setenv(engine_source.ENGINE_URL_ENV, "https://mirror.example/e.tar.gz")
        assert engine_source.archive_url() == "https://mirror.example/e.tar.gz"

    @pytest.mark.parametrize(
        "bad", ["http://mirror.example/e.tar.gz", "file:///etc/passwd", "ftp://x/y"]
    )
    def test_a_non_https_override_is_refused(self, bad: str, monkeypatch: pytest.MonkeyPatch):
        """An operator-supplied value must not be able to read local files or
        fetch plaintext."""
        monkeypatch.setenv(engine_source.ENGINE_URL_ENV, bad)
        assert engine_source.archive_url().startswith("https://codeload.github.com/")


class TestDownloadVerification:
    """The whole security story: bytes are trusted only after they hash right."""

    def _fake_response(self, data: bytes):
        response = mock.MagicMock()
        response.__enter__ = mock.Mock(return_value=response)
        response.__exit__ = mock.Mock(return_value=False)
        chunks = [data, b""]
        response.read = mock.Mock(side_effect=chunks)
        response.headers = {"Content-Length": str(len(data))}
        return response

    def _patch_download(self, data: bytes):
        opener = mock.Mock()
        opener.open = mock.Mock(return_value=self._fake_response(data))
        return mock.patch.object(urllib.request, "build_opener", return_value=opener)

    def _raise_on_open(self, exc: Exception):
        """Make `opener.open(...)` raise — the call INSIDE the guarded block.

        Patching `build_opener` instead puts the raise above the `try`, so the handler
        under test never runs.
        """
        opener = mock.Mock()
        opener.open = mock.Mock(side_effect=exc)
        return mock.patch.object(
            urllib.request, "build_opener", return_value=opener
        )

    _SIGNED = "https://mirror.example/engine.tar.gz?X-Amz-Signature=sup3rsecret"

    @staticmethod
    def _pin(payload: bytes):
        """Point the digest and the size pins at *payload*."""
        return mock.patch.multiple(
            engine_source,
            ENGINE_TARBALL_SHA256=hashlib.sha256(payload).hexdigest(),
            ENGINE_TARBALL_SIZE=len(payload),
        )

    def test_a_download_error_does_not_echo_the_signed_url(self, app_ctx: FakeCtx):
        """A mirror override may hold credentials in userinfo OR a signed query.

        This value reaches the dashboard, so the gateway's error wording names the
        host alone and the app passes nothing else of the url on.
        """
        staging = app_ctx.data_dir / "engine.tar.gz"
        with (
            mock.patch.object(engine_source, "archive_url", return_value=self._SIGNED),
            self._raise_on_open(OSError(f"connect failed to {self._SIGNED}")),
        ):
            ok, error = engine_source.download_archive(staging)
        assert ok is False
        assert "sup3rsecret" not in error, f"signed query leaked: {error}"

    def test_a_malformed_url_is_handled_not_escaped(self, app_ctx: FakeCtx):
        """`http.client.InvalidURL` derives from `HTTPException`, NOT from `OSError`,
        `URLError` or `ValueError` — so the transfer must report it rather than let
        an outer catch-all report it as an unexplained crash."""
        import http.client

        staging = app_ctx.data_dir / "engine.tar.gz"
        with (
            mock.patch.object(engine_source, "archive_url", return_value=self._SIGNED),
            self._raise_on_open(
                http.client.InvalidURL("nonnumeric port: 'sup3rsecret@mirror.example'")
            ),
        ):
            ok, error = engine_source.download_archive(staging)
        assert ok is False
        assert "sup3rsecret" not in error, f"credential leaked: {error}"
        # Reported accurately rather than as a crash, and the redacted host survives.
        assert "InvalidURL" in error
        assert "mirror.example" in error

    def test_a_matching_digest_and_size_is_accepted(self, app_ctx: FakeCtx):
        payload = b"x" * 200_000
        staging = app_ctx.data_dir / "engine.tar.gz"
        with self._patch_download(payload), self._pin(payload):
            ok, error = engine_source.download_archive(staging)
        assert ok is True and error == ""
        assert staging.read_bytes() == payload

    def test_a_digest_mismatch_refuses_and_removes_the_bytes(self, app_ctx: FakeCtx):
        """The load-bearing refusal. A tampered / re-generated archive must not
        be left on disk for a later step or a retry to pick up."""
        staging = app_ctx.data_dir / "engine.tar.gz"
        payload = b"y" * 200_000
        with (
            self._patch_download(payload),
            mock.patch.object(engine_source, "ENGINE_TARBALL_SIZE", len(payload)),
        ):
            ok, error = engine_source.download_archive(staging)
        assert ok is False
        assert "REFUSING" in error and "sha256" in error
        assert engine_source.ENGINE_TARBALL_SHA256[:16] in error
        assert not staging.exists(), "refused bytes must not survive"
        assert list(app_ctx.data_dir.iterdir()) == [], "no staging file is left behind"

    def test_a_short_transfer_is_refused_even_if_it_hashed(self, app_ctx: FakeCtx):
        """The size is part of the pin: a truncated body or an error page is refused."""
        payload = b"404: Not Found"
        staging = app_ctx.data_dir / "engine.tar.gz"
        with (
            self._patch_download(payload),
            mock.patch.object(
                engine_source, "ENGINE_TARBALL_SHA256", hashlib.sha256(payload).hexdigest()
            ),
        ):
            ok, error = engine_source.download_archive(staging)
        assert ok is False and "too small" in error
        assert not staging.exists()

    def test_the_fetch_names_the_pinned_url_digest_and_size(self, app_ctx: FakeCtx):
        """One place answers "did we verify this before installing it?": the gateway's."""
        with self._patch_download(b"z"):
            engine_source.download_archive(app_ctx.data_dir / "engine.tar.gz")
        assert app_ctx.downloads == [
            {
                "url": engine_source.archive_url(),
                "dest": "engine.tar.gz",
                "sha256": engine_source.ENGINE_TARBALL_SHA256,
                "size": engine_source.ENGINE_TARBALL_SIZE,
            }
        ]

    def test_a_network_failure_is_reported_not_raised(self, app_ctx: FakeCtx):
        """Provisioning is a detached background job; its only channel is the log."""
        opener = mock.Mock()
        opener.open = mock.Mock(side_effect=urllib.error.URLError("dns"))
        with mock.patch.object(urllib.request, "build_opener", return_value=opener):
            ok, error = engine_source.download_archive(app_ctx.data_dir / "e.tar.gz")
        assert ok is False and "download failed" in error

    def test_the_skip_env_refuses_before_touching_the_network(
        self, app_ctx: FakeCtx, monkeypatch: pytest.MonkeyPatch
    ):
        """A test run must never be able to reach the network."""
        monkeypatch.setenv(engine_source.SKIP_DOWNLOAD_ENV, "1")
        with mock.patch.object(urllib.request, "build_opener") as opener:
            ok, error = engine_source.download_archive(app_ctx.data_dir / "e.tar.gz")
        assert ok is False and engine_source.SKIP_DOWNLOAD_ENV in error
        assert not opener.called
        assert app_ctx.downloads == []

    def test_a_gateway_without_the_verified_download_refuses_the_fetch(self, app_ctx: FakeCtx):
        """Nothing is fetched by any other means: no verified download, no engine."""
        app_ctx.verified_download = None  # type: ignore[assignment,method-assign]
        with mock.patch.object(urllib.request, "build_opener") as opener:
            ok, error = engine_source.download_archive(app_ctx.data_dir / "e.tar.gz")
        assert ok is False and "REFUSING" in error and "verified download" in error
        assert not opener.called
        assert not (app_ctx.data_dir / "e.tar.gz").exists()

    def test_an_archive_outside_the_data_dir_is_refused(self, app_ctx: FakeCtx, tmp_path: Path):
        """The gateway writes only inside the app's own data directory."""
        with mock.patch.object(urllib.request, "build_opener") as opener:
            ok, error = engine_source.download_archive(tmp_path / "e.tar.gz")
        assert ok is False and "data directory" in error
        assert not opener.called
        assert app_ctx.downloads == []


class TestSafeExtraction:
    """`tarfile.extractall` writes wherever a member name points. Every one of
    these archives would escape the destination if it were extracted as given."""

    @pytest.mark.parametrize(
        "name",
        [
            "../escaped.txt",
            "a/../../escaped.txt",
            "/etc/cron.d/pwn",
            "..",
            "",
        ],
    )
    def test_traversal_and_absolute_names_are_refused(self, name: str, tmp_path: Path):
        info = tarfile.TarInfo(name or "x")
        info.name = name  # set directly: TarInfo("") is not constructible cleanly
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._tar_data_filter(info, str(tmp_path))

    def test_a_windows_style_absolute_name_is_refused(self, tmp_path: Path):
        """A backslash IS a separator on Windows, so it is refused outright."""
        info = tarfile.TarInfo("C:\\Windows\\System32\\evil.dll")
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._tar_data_filter(info, str(tmp_path))

    def test_a_nul_byte_in_a_name_is_refused(self, tmp_path: Path):
        info = tarfile.TarInfo("ok.txt\0/../../evil")
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._tar_data_filter(info, str(tmp_path))

    @pytest.mark.parametrize(
        "member_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE]
    )
    def test_non_regular_members_are_refused(self, member_type: bytes, tmp_path: Path):
        """A symlink or hardlink can point out of the destination even when its
        OWN name looks innocent; a device/FIFO has no business in a source tree."""
        info = tarfile.TarInfo("innocent")
        info.type = member_type
        info.linkname = "/etc/passwd"
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._tar_data_filter(info, str(tmp_path))

    def test_an_oversized_member_is_refused(self, tmp_path: Path):
        info = tarfile.TarInfo("huge.bin")
        info.size = engine_source._MAX_MEMBER_BYTES + 1
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._tar_data_filter(info, str(tmp_path))

    def test_ownership_and_permission_bits_are_dropped(self, tmp_path: Path):
        """An upstream setuid or group-writable bit must not survive install."""
        info = tarfile.TarInfo("bin/thing")
        info.mode = 0o4777
        info.uid, info.gid = 1234, 5678
        scrubbed = engine_source._tar_data_filter(info, str(tmp_path))
        assert scrubbed.mode == engine_source._FILE_MODE
        assert scrubbed.uid == 0 and scrubbed.gid == 0

    def test_a_malicious_tar_writes_nothing_outside_the_destination(self, tmp_path: Path):
        """End to end through `_extract_tar`, which is what actually runs: the
        traversal member must be refused and the escape target must not exist."""
        archive = tmp_path / "evil.tar.gz"
        payload = b"pwned"
        evil = tarfile.TarInfo("../../escaped.txt")
        archive.write_bytes(_tar_bytes([evil], {"../../escaped.txt": payload}))
        dest = tmp_path / "unpack" / "deep"
        dest.mkdir(parents=True)
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._extract_tar(archive, dest)
        assert not (tmp_path / "escaped.txt").exists()
        assert not (tmp_path / "unpack" / "escaped.txt").exists()

    def test_a_symlink_escape_tar_is_refused_end_to_end(self, tmp_path: Path):
        """The member name is innocent; only the TYPE gives it away."""
        archive = tmp_path / "link.tar.gz"
        link = tarfile.TarInfo("passwd")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        archive.write_bytes(_tar_bytes([link], {}))
        dest = tmp_path / "unpack"
        dest.mkdir()
        with pytest.raises(engine_source.ArchiveRejected):
            engine_source._extract_tar(archive, dest)
        assert not (dest / "passwd").exists()

    def test_an_archive_that_expands_too_far_is_refused(self, tmp_path: Path):
        """Bounds a decompression bomb even though the digest pin already means
        the archive can only be the one named."""
        archive = tmp_path / "bomb.tar.gz"
        archive.write_bytes(_benign_engine_tar())
        with mock.patch.object(engine_source, "_MAX_TOTAL_BYTES", 1):
            with pytest.raises(engine_source.ArchiveRejected):
                engine_source._extract_tar(archive, tmp_path / "unpack")

    def test_a_benign_archive_extracts(self, tmp_path: Path):
        """The guards must not reject the real thing."""
        archive = tmp_path / "ok.tar.gz"
        archive.write_bytes(_benign_engine_tar())
        dest = tmp_path / "unpack"
        dest.mkdir()
        engine_source._extract_tar(archive, dest)
        assert (dest / "repo-abc123" / "servers" / "local" / "pyproject.toml").is_file()

    def test_the_python_310_leg_applies_the_same_filter(self, tmp_path: Path):
        """`filter=` does not exist on Python 3.10, which this project supports —
        the TypeError fallback must validate members, not skip the check."""
        archive = tmp_path / "evil.tar.gz"
        evil = tarfile.TarInfo("../../escaped.txt")
        archive.write_bytes(_tar_bytes([evil], {"../../escaped.txt": b"pwned"}))
        dest = tmp_path / "unpack"
        dest.mkdir()
        real_open = tarfile.open

        class _NoFilterTar:
            """A tarfile whose extractall rejects the `filter` kwarg, as 3.10's does."""

            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

            def getmembers(self):
                return self._inner.getmembers()

            def extractall(self, path, members=None, **kwargs):
                if "filter" in kwargs:
                    raise TypeError("extractall() got an unexpected keyword argument 'filter'")
                return self._inner.extractall(path, members=members)

        with mock.patch.object(
            engine_source.tarfile,
            "open",
            lambda *a, **kw: _NoFilterTar(real_open(*a, **kw).__enter__()),
        ):
            with pytest.raises(engine_source.ArchiveRejected):
                engine_source._extract_tar(archive, dest)
        assert not (tmp_path / "escaped.txt").exists()


class TestSourceMarker:
    """The marker replaces `(root / ".git").is_dir()` as the "is the vetted tree
    on disk?" probe — so nothing but a verified install may write it."""

    def test_a_written_marker_reads_back_as_installed(self, tmp_path: Path):
        _write_lock(tmp_path)
        engine_source.write_source_marker(tmp_path)
        assert engine_source.is_installed(tmp_path) is True
        assert engine_source.installed_tag(tmp_path) == engine_source.ENGINE_TAG

    def test_an_absent_marker_is_not_installed(self, tmp_path: Path):
        """A former git-based checkout has no marker, so it correctly reads as
        "needs re-fetching" rather than being trusted."""
        (tmp_path / ".git").mkdir()
        assert engine_source.is_installed(tmp_path) is False
        assert engine_source.installed_tag(tmp_path) == "unknown"

    def test_a_marker_from_a_different_commit_is_not_installed(self, tmp_path: Path):
        """Bumping the pin must make an existing install re-fetch, not silently
        keep an older engine."""
        (tmp_path / engine_source.SOURCE_MARKER_FILENAME).write_text(
            json.dumps(
                {
                    "tag": "v0.0.1",
                    "commit": "a" * 40,
                    "sha256": engine_source.ENGINE_TARBALL_SHA256,
                }
            ),
            encoding="utf-8",
        )
        assert engine_source.is_installed(tmp_path) is False

    def test_a_marker_from_a_different_digest_is_not_installed(self, tmp_path: Path):
        """Both halves are checked: the digest is the trust anchor, so a marker
        that names the right commit with the wrong bytes is not the vetted tree."""
        (tmp_path / engine_source.SOURCE_MARKER_FILENAME).write_text(
            json.dumps(
                {
                    "tag": engine_source.ENGINE_TAG,
                    "commit": engine_source.ENGINE_COMMIT,
                    "sha256": "b" * 64,
                }
            ),
            encoding="utf-8",
        )
        assert engine_source.is_installed(tmp_path) is False

    def test_a_corrupt_marker_is_not_installed(self, tmp_path: Path):
        (tmp_path / engine_source.SOURCE_MARKER_FILENAME).write_text("{not json", encoding="utf-8")
        assert engine_source.read_source_marker(tmp_path) == {}
        assert engine_source.is_installed(tmp_path) is False

    def test_a_marker_that_is_not_an_object_is_not_installed(self, tmp_path: Path):
        (tmp_path / engine_source.SOURCE_MARKER_FILENAME).write_text("[1, 2]", encoding="utf-8")
        assert engine_source.read_source_marker(tmp_path) == {}
        assert engine_source.is_installed(tmp_path) is False

    def test_the_reported_tag_never_outruns_verification(self, tmp_path: Path):
        """An honest tag: a tree whose digest was not checked reports "unknown"
        rather than the tag this code happens to be pinned to."""
        (tmp_path / engine_source.SOURCE_MARKER_FILENAME).write_text(
            json.dumps({"tag": "v9.9.9", "commit": "c" * 40, "sha256": "d" * 64}),
            encoding="utf-8",
        )
        assert engine_source.installed_tag(tmp_path) == "unknown"


class TestInstallThroughTheSharedDownloader:
    """`install_engine` over the REAL download path, with only the socket mocked.

    The archive arrives through the context's `verified_download`, so these pin the
    order across the seam: the digest is checked before anything is extracted,
    and the archive-shape refusals still fire on what the download hands over.
    The engine root is under the context's data directory, as `paths.engine_root`
    puts it.
    """

    @staticmethod
    def _serve(data: bytes):
        response = mock.MagicMock()
        response.__enter__ = mock.Mock(return_value=response)
        response.__exit__ = mock.Mock(return_value=False)
        response.read = mock.Mock(side_effect=[data, b""])
        response.headers = {"Content-Length": str(len(data))}
        opener = mock.Mock(open=mock.Mock(return_value=response))
        return mock.patch.object(urllib.request, "build_opener", return_value=opener)

    @staticmethod
    def _previous_engine(root: Path) -> None:
        (root / "mcp-local").mkdir(parents=True)
        (root / "mcp-local" / "keep.txt").write_text("previous engine", encoding="utf-8")

    def test_a_digest_mismatch_is_refused_before_extraction(self, app_ctx: FakeCtx):
        root = app_ctx.data_dir / "vendor" / "sdpm"
        self._previous_engine(root)
        log: list[str] = []
        served = _benign_engine_tar()
        with (
            self._serve(served),
            mock.patch.object(engine_source, "ENGINE_TARBALL_SIZE", len(served)),
            mock.patch.object(engine_source, "_extract_tar") as extract,
        ):
            assert engine_source.install_engine(root, log) is False
        assert not extract.called, "unverified bytes reached the extractor"
        assert any("REFUSING" in line and "sha256 mismatch" in line for line in log), log
        assert (root / "mcp-local" / "keep.txt").read_text(encoding="utf-8") == "previous engine"

    def test_a_corrupt_archive_that_matches_its_pin_is_still_refused(self, app_ctx: FakeCtx):
        """The digest proves WHICH bytes arrived, not that they are a tarball."""
        root = app_ctx.data_dir / "vendor" / "sdpm"
        self._previous_engine(root)
        corrupt = b"not a gzip stream " * 10_000
        log: list[str] = []
        with (
            self._serve(corrupt),
            mock.patch.multiple(
                engine_source,
                ENGINE_TARBALL_SHA256=hashlib.sha256(corrupt).hexdigest(),
                ENGINE_TARBALL_SIZE=len(corrupt),
            ),
        ):
            assert engine_source.install_engine(root, log) is False
        assert any(line.startswith("engine archive rejected: ") for line in log), log
        assert (root / "mcp-local" / "keep.txt").read_text(encoding="utf-8") == "previous engine"


class TestInstallEngine:
    """Fetch -> verify -> extract -> swap. A failure at any step must leave the
    PREVIOUS tree exactly as it was."""

    def _patch_fetch(self, data: bytes | None, *, error: str = "boom"):
        """Patch `download_archive` to write *data*, or to fail with *error*."""

        def fake(staging: Path) -> tuple[bool, str]:
            if data is None:
                return False, error
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.write_bytes(data)
            return True, ""

        return mock.patch.object(engine_source, "download_archive", side_effect=fake)

    def test_a_verified_archive_installs_and_marks_the_tree(self, tmp_path: Path):
        root = tmp_path / "vendor" / "sdpm"
        log: list[str] = []
        with self._patch_fetch(_benign_engine_tar()):
            assert engine_source.install_engine(root, log) is True
        assert (root / "servers" / "local" / "pyproject.toml").is_file()
        assert engine_source.is_installed(root) is True
        assert any(engine_source.ENGINE_TAG in line for line in log)

    def test_a_long_wrapper_is_shortened_before_building(self, tmp_path: Path):
        root = tmp_path / "vendor" / "sdpm"
        work = root.parent / f".engine-fetch.{os.getpid()}"
        wrapper = f"sample-spec-driven-presentation-maker-{engine_source.ENGINE_COMMIT}"
        seen: list[Path] = []

        def build(staged: Path) -> bool:
            seen.append(staged)
            assert staged == work / "src"
            assert not (work / "unpacked" / wrapper).exists()
            assert (staged / "uv.lock").read_bytes() == _LOCK
            assert not root.exists(), "validation must precede the swap"
            (staged / "servers" / "local" / "build-complete").write_bytes(b"built")
            return True

        def finalize(final: Path) -> bool:
            seen.append(final)
            assert final == root
            assert (final / "servers" / "local" / "build-complete").read_bytes() == b"built"
            return True

        with self._patch_fetch(_benign_engine_tar(wrapper)):
            assert engine_source.install_engine(root, [], validate=build, finalize=finalize)

        assert len(seen) == 2
        assert not seen[0].exists()
        assert engine_source.is_installed(root)
        assert {p.name for p in root.iterdir()} == {
            "servers",
            "uv.lock",
            engine_source.SOURCE_MARKER_FILENAME,
        }
        assert not work.exists()

    def test_a_failed_source_rename_keeps_the_previous_engine(self, tmp_path: Path):
        root = tmp_path / "vendor" / "sdpm"
        (root / "mcp-local").mkdir(parents=True)
        keep = root / "mcp-local" / "keep.txt"
        keep.write_bytes(b"previous engine")
        work = root.parent / f".engine-fetch.{os.getpid()}"
        log: list[str] = []
        with (
            self._patch_fetch(_benign_engine_tar()),
            mock.patch.object(
                engine_source._host, "rename_with_retry", side_effect=OSError("rename denied")
            ) as rename,
            mock.patch.object(engine_source, "write_source_marker") as marker,
            mock.patch.object(engine_source, "_swap_in") as swap,
        ):
            validate = mock.Mock()
            assert engine_source.install_engine(root, log, validate=validate) is False

        # Through the retrying rename, so a brief Windows hold does not fail it.
        rename.assert_called_once_with(work / "unpacked" / "repo-abc123", work / "src")
        marker.assert_not_called()
        validate.assert_not_called()
        swap.assert_not_called()
        assert keep.read_bytes() == b"previous engine"
        assert not (root / engine_source.SOURCE_MARKER_FILENAME).exists()
        assert any("rename denied" in line for line in log)
        assert not work.exists()

    def test_the_marker_is_written_before_the_swap_not_after(self, tmp_path: Path):
        """A failing marker write must not be able to leave NO usable engine.

        Writing the marker into the LIVE tree after ``_swap_in`` — which has
        already retired the old engine — means a failure there leaves a
        complete new tree that ``is_installed`` reports as absent, with the old one
        gone as well. Marking the staging tree makes the swap the last fallible
        step, and the swap is the step that already rolls back.

        Asserted by observing the ORDER rather than by faking a failure: the write
        must happen while the destination does not yet exist.
        """
        root = tmp_path / "vendor" / "sdpm"
        order: list[str] = []
        real_marker = engine_source.write_source_marker
        real_swap = engine_source._swap_in

        def spy_marker(path: Path) -> None:
            order.append(f"marker:{'live' if path == root else 'staging'}")
            real_marker(path)

        def spy_swap(src: Path, dst: Path, finalize=None) -> bool:  # noqa: ANN001
            order.append("swap")
            return real_swap(src, dst, finalize)

        with self._patch_fetch(_benign_engine_tar()), mock.patch.object(
            engine_source, "write_source_marker", side_effect=spy_marker
        ), mock.patch.object(engine_source, "_swap_in", side_effect=spy_swap):
            assert engine_source.install_engine(root, []) is True

        assert order == ["marker:staging", "swap"], (
            "the marker must be written into the staging tree BEFORE the swap; "
            f"got {order}"
        )
        # And the end state is still correct.
        assert engine_source.is_installed(root) is True

    def test_a_failed_build_keeps_the_previous_engine(self, tmp_path: Path):
        """Validation runs on the STAGED tree, before it replaces a working one.

        The venv lives inside the engine tree, so the swap discards the old one
        either way — and if the dependency resolve then failed, the user was left
        with no usable engine at all and the app simply unavailable. Validating
        first makes the worst case "still on the previous version", the same
        degradation a refused download already gives.
        """
        root = tmp_path / "vendor" / "sdpm"
        (root / "mcp-local").mkdir(parents=True)
        (root / "mcp-local" / "keep.txt").write_text("previous engine", encoding="utf-8")
        seen: list[Path] = []

        def failing_build(staged: Path) -> bool:
            seen.append(staged)
            assert staged == root.parent / f".engine-fetch.{os.getpid()}" / "src"
            assert (staged / "uv.lock").read_bytes() == _LOCK
            return False

        log: list[str] = []
        with self._patch_fetch(_benign_engine_tar()):
            assert engine_source.install_engine(root, log, validate=failing_build) is False

        # Validation was handed the STAGING tree, not the live root.
        assert seen and seen[0] != root
        # And the previous engine is untouched.
        assert (root / "mcp-local" / "keep.txt").read_text(encoding="utf-8") == "previous engine"
        assert any("keeping the existing one" in line for line in log)
        assert not seen[0].exists()

    def test_a_successful_build_swaps_the_new_tree_in(self, tmp_path: Path):
        """The other direction: validation passing must not block the install."""
        root = tmp_path / "vendor" / "sdpm"
        with self._patch_fetch(_benign_engine_tar()):
            assert engine_source.install_engine(root, [], validate=lambda _p: True) is True
        assert (root / "servers" / "local" / "pyproject.toml").is_file()
        assert engine_source.is_installed(root) is True

    def test_the_wrapper_directory_is_unwrapped(self, tmp_path: Path):
        """A GitHub /archive/ tarball wraps everything in `<repo>-<sha>/`; the
        engine is that directory's CONTENTS, or `engine_root/servers/local` breaks."""
        root = tmp_path / "vendor" / "sdpm"
        with self._patch_fetch(_benign_engine_tar()):
            engine_source.install_engine(root, [])
        assert not list(root.glob("repo-abc123"))
        assert (root / "servers" / "local").is_dir()

    def test_an_already_pinned_tree_is_left_alone_with_no_network_call(self, tmp_path: Path):
        """Idempotence — re-provisioning must not re-download 3MB."""
        root = tmp_path / "vendor" / "sdpm"
        _write_lock(root)
        engine_source.write_source_marker(root)
        log: list[str] = []
        with mock.patch.object(engine_source, "download_archive") as download:
            assert engine_source.install_engine(root, log) is True
        assert not download.called
        assert any("already at" in line for line in log)

    def test_a_pinned_tree_with_a_rewritten_lock_is_fetched_again(self, tmp_path: Path):
        """A `uv run` without `--frozen` rewrote the lock of an install that
        already carries the marker. `--frozen` then installs that rewritten lock,
        so the tree must read as not installed and the next provision restore it."""
        root = tmp_path / "vendor" / "sdpm"
        _write_lock(root, b'version = 1\n[[package]]\nname = "mcp"\nversion = "2.0.0"\n')
        engine_source.write_source_marker(root)
        assert engine_source.is_installed(root) is False

        with self._patch_fetch(_benign_engine_tar()):
            assert engine_source.install_engine(root, []) is True
        assert (root / "uv.lock").read_bytes() == _LOCK
        assert engine_source.is_installed(root) is True

    def test_an_unreadable_lock_is_not_installed(self, tmp_path: Path):
        """A marker without a lock beside it is not a verified tree."""
        (tmp_path / "servers" / "local").mkdir(parents=True)
        engine_source.write_source_marker(tmp_path)
        assert engine_source.is_installed(tmp_path) is False

    def test_a_refused_digest_keeps_the_previous_tree(self, tmp_path: Path):
        """Degrade to "still on the old version", never to "broken": a user with
        a working older engine must not lose it to a refused or failed fetch."""
        root = tmp_path / "vendor" / "sdpm"
        (root / "mcp-local").mkdir(parents=True)
        (root / "mcp-local" / "keep.txt").write_text("previous engine", encoding="utf-8")
        log: list[str] = []
        with self._patch_fetch(None, error="REFUSING the engine archive: sha256 got aaa…"):
            assert engine_source.install_engine(root, log) is False
        assert (root / "mcp-local" / "keep.txt").read_text(encoding="utf-8") == "previous engine"
        assert any("REFUSING" in line for line in log)

    def test_a_rejected_archive_keeps_the_previous_tree(self, tmp_path: Path):
        """Same guarantee for a hostile (rather than merely wrong) archive."""
        root = tmp_path / "vendor" / "sdpm"
        (root / "mcp-local").mkdir(parents=True)
        (root / "mcp-local" / "keep.txt").write_text("previous engine", encoding="utf-8")
        evil = tarfile.TarInfo("../../escaped.txt")
        log: list[str] = []
        with self._patch_fetch(_tar_bytes([evil], {"../../escaped.txt": b"pwned"})):
            assert engine_source.install_engine(root, log) is False
        assert (root / "mcp-local" / "keep.txt").is_file()
        assert any("rejected" in line for line in log)
        assert not (tmp_path / "escaped.txt").exists()

    def test_an_archive_without_the_local_server_is_refused(self, tmp_path: Path):
        """Guards against installing a tree that is not the engine at all."""
        wrong = io.BytesIO()
        with tarfile.open(fileobj=wrong, mode="w:gz") as tar:
            d = tarfile.TarInfo("repo-abc123")
            d.type = tarfile.DIRTYPE
            tar.addfile(d)
        root = tmp_path / "vendor" / "sdpm"
        log: list[str] = []
        with self._patch_fetch(wrong.getvalue()):
            assert engine_source.install_engine(root, log) is False
        assert any("servers/local" in line for line in log)
        assert engine_source.is_installed(root) is False

    def test_a_multi_root_archive_is_refused(self, tmp_path: Path):
        """A GitHub /archive/ tarball has exactly one top-level dir; anything
        else is not the artifact this module pinned."""
        odd = io.BytesIO()
        with tarfile.open(fileobj=odd, mode="w:gz") as tar:
            for name in ("one", "two"):
                d = tarfile.TarInfo(name)
                d.type = tarfile.DIRTYPE
                tar.addfile(d)
        root = tmp_path / "vendor" / "sdpm"
        log: list[str] = []
        with self._patch_fetch(odd.getvalue()):
            assert engine_source.install_engine(root, log) is False
        assert any("single source tree" in line for line in log)

    def test_an_upgrade_replaces_the_old_tree_entirely(self, tmp_path: Path):
        """Stale files from an older engine must not survive into the new tree —
        the engine resolves its own bundled data relative to the checkout."""
        root = tmp_path / "vendor" / "sdpm"
        (root / "mcp-local").mkdir(parents=True)
        (root / "stale-from-v0.3.7.txt").write_text("old", encoding="utf-8")
        (root / engine_source.SOURCE_MARKER_FILENAME).write_text(
            json.dumps({"tag": "v0.3.7", "commit": "e" * 40, "sha256": "f" * 64}),
            encoding="utf-8",
        )
        log: list[str] = []
        with self._patch_fetch(_benign_engine_tar()):
            assert engine_source.install_engine(root, log) is True
        assert not (root / "stale-from-v0.3.7.txt").exists()
        assert engine_source.is_installed(root) is True
        assert any("updating the engine" in line for line in log)

    def test_the_scratch_directory_is_always_removed(self, tmp_path: Path):
        """A failed provision must not leave a 3MB archive and an unpacked tree
        behind, or repeated retries fill the data dir."""
        root = tmp_path / "vendor" / "sdpm"
        with self._patch_fetch(None):
            engine_source.install_engine(root, [])
        leftovers = list((root.parent).glob(".engine-fetch.*")) if root.parent.exists() else []
        assert leftovers == []

    def test_the_marker_is_written_only_after_a_successful_extraction(self, tmp_path: Path):
        """The marker is what `is_installed` trusts, so an install that failed
        mid-way must not have written it."""
        root = tmp_path / "vendor" / "sdpm"
        with (
            self._patch_fetch(_benign_engine_tar()),
            mock.patch.object(engine_source, "_swap_in", side_effect=OSError("disk full")),
        ):
            assert engine_source.install_engine(root, []) is False
        assert engine_source.is_installed(root) is False


class TestSwapRollback:
    """A failed swap must never leave the user with NO engine.

    `_swap_in` moves the old tree aside before renaming the new one into place. If
    that second rename fails, the old tree is the only copy left — an unconditional
    cleanup deleted it too, turning a failed *update* into a broken install. The
    contract is the same one `_ensure_clone` already promises: the worst case is
    "still on the previous version".
    """

    @staticmethod
    def _trees(tmp_path: Path) -> tuple[Path, Path]:
        engine = tmp_path / "sdpm"
        engine.mkdir()
        (engine / "WORKING").write_text("v1", encoding="utf-8")
        extracted = tmp_path / "unpacked"
        extracted.mkdir()
        (extracted / "NEW").write_text("v2", encoding="utf-8")
        return engine, extracted

    def test_a_failed_swap_restores_the_previous_engine(self, tmp_path: Path) -> None:
        engine, extracted = self._trees(tmp_path)
        real = os.replace
        calls: list[int] = []

        def flaky(src, dst):  # noqa: ANN001 - matches os.replace
            calls.append(1)
            # Fail the SECOND replace: staging -> engine_root, with the old tree
            # already moved aside. That is the only window where both can be lost.
            if len(calls) == 2:
                raise OSError("simulated swap failure")
            return real(src, dst)

        with mock.patch.object(engine_source.os, "replace", flaky):
            with pytest.raises(OSError):
                engine_source._swap_in(extracted, engine)

        assert engine.is_dir()
        assert (engine / "WORKING").read_text(encoding="utf-8") == "v1"
        # No `.old`/`.new` debris left behind.
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    def test_a_successful_swap_installs_the_new_tree(self, tmp_path: Path) -> None:
        """The happy path must survive the rollback branch."""
        engine, extracted = self._trees(tmp_path)
        assert engine_source._swap_in(extracted, engine) is True
        assert (engine / "NEW").is_file()
        assert not (engine / "WORKING").exists()
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    def test_a_failed_finalize_restores_the_previous_engine(self, tmp_path: Path) -> None:
        """`finalize` runs at the FINAL path, so its failure must roll back too.

        This is the window the retired tree exists for. The editable re-link has to run
        after the rename (an `--editable` install records an absolute path, so linking
        in staging records a directory the swap then deletes) — but the swap removed
        the retired tree as soon as the new one landed, so relinking AFTER
        `install_engine` returned had no rollback state left. A failure there deleted
        the user's working engine and left the new one pointing at a removed path:
        no usable engine at all, which is precisely what the staged validation exists
        to prevent, reached one step later.
        """
        engine, extracted = self._trees(tmp_path)
        seen: list[Path] = []

        def failing_finalize(final: Path) -> bool:
            # It must be handed the FINAL path — being given staging is what produced
            # the stale `.pth` in the first place.
            seen.append(final)
            assert (final / "NEW").is_file(), "finalize ran before the swap completed"
            return False

        assert engine_source._swap_in(extracted, engine, failing_finalize) is False

        assert seen == [engine]
        # The user's engine is back, unchanged.
        assert engine.is_dir()
        assert (engine / "WORKING").read_text(encoding="utf-8") == "v1"
        assert not (engine / "NEW").exists()
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    @pytest.mark.parametrize(
        "exc", [OSError("disk full"), RuntimeError("boom")], ids=["oserror", "runtimeerror"]
    )
    def test_a_RAISING_finalize_also_restores_the_previous_engine(
        self, tmp_path: Path, exc: BaseException
    ) -> None:
        """Raising and returning False are the same outcome, so they take the same unwind.

        Treating a raise as "not a failure" was silent DATA LOSS. The exception escaped
        the finalize branch; the `except OSError` handler could not help because it
        restores only when `engine_root` does not exist — and the new tree is sitting
        there — so the `finally` saw a populated root and deleted the retired tree,
        taking the user's WORKING engine with it. Verified against the pre-fix code:
        `engine_root` held only `NEW` and `WORKING` was gone.

        Both exception types are covered because `OSError` was not even nominally
        handled here, and a `RuntimeError` from a sandbox-setup step is just as likely.
        """
        engine, extracted = self._trees(tmp_path)

        def raising_finalize(final: Path) -> bool:
            raise exc

        with pytest.raises(type(exc)):
            engine_source._swap_in(extracted, engine, raising_finalize)

        # The exception propagates (nothing is swallowed) AND the engine survives.
        assert engine.is_dir()
        assert (engine / "WORKING").read_text(encoding="utf-8") == "v1"
        assert not (engine / "NEW").exists()
        # No staging/retired debris left behind.
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    def test_a_raising_finalize_on_a_FIRST_install_leaves_nothing_marked(
        self, tmp_path: Path
    ) -> None:
        """Same as the returns-False first-install case: with nothing to restore, the
        new tree must still be REMOVED so no source marker survives and the next
        attempt re-fetches instead of short-circuiting on `is_installed()`."""
        engine = tmp_path / "engine"
        extracted = tmp_path / "extracted"
        extracted.mkdir()
        (extracted / "NEW").write_text("new", encoding="utf-8")

        def raising_finalize(final: Path) -> bool:
            raise OSError("disk full")

        with pytest.raises(OSError):
            engine_source._swap_in(extracted, engine, raising_finalize)

        assert not engine.exists()
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    def test_a_failed_finalize_on_a_FIRST_install_leaves_nothing_marked(
        self, tmp_path: Path
    ) -> None:
        """With no previous engine there is nothing to restore — but the new tree must
        still be REMOVED, not left in place.

        This is the case a `moved_aside` guard got wrong. Leaving the unusable tree at
        `engine_root` left its source marker there too, and `install_engine`
        short-circuits on `is_installed()` — so a first install whose finalize failed
        reported failure once and then read as ALREADY INSTALLED forever. Every retry
        returned early, no repair ran, and `sdpm` never imported: a permanent broken
        state reachable from one transient failure.
        """
        extracted = tmp_path / "unpacked"
        extracted.mkdir()
        (extracted / "NEW").write_text("v1", encoding="utf-8")
        # The marker `install_engine` writes into the staging tree before the swap; it
        # is what makes the leftover read as installed.
        engine_source.write_source_marker(extracted)
        engine = tmp_path / "sdpm"

        assert engine_source._swap_in(extracted, engine, lambda final: False) is False

        assert not engine.exists(), "an unusable first install was left at engine_root"
        assert not engine_source.is_installed(engine), (
            "the leftover marker makes install_engine short-circuit, so no retry repairs it"
        )
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    @staticmethod
    def _windows_held_new_tree(engine: Path, *, also_refuse_restore: bool = False):
        """An `os.replace` that refuses to move the new tree out of `engine_root`.

        Windows raises `PermissionError [WinError 5]` renaming a directory while any
        file in it is open (a surviving `uv` child, an antivirus scan). POSIX
        allows that rename, so the refusal is simulated here.
        """
        real = os.replace

        def replace(src, dst):  # noqa: ANN001 - matches os.replace
            src, dst = Path(src), Path(dst)
            if src == engine and ".new." in dst.name:
                raise PermissionError(13, "Access is denied")
            if also_refuse_restore and dst == engine and ".old." in src.name:
                raise PermissionError(13, "Access is denied")
            return real(src, dst)

        return mock.patch.object(engine_source.os, "replace", replace)

    @pytest.mark.parametrize("mode", ["returns_false", "raises"])
    def test_a_rollback_that_cannot_move_the_new_tree_out_keeps_the_old_engine(
        self, tmp_path: Path, mode: str
    ) -> None:
        """The old engine is restored even when the new tree cannot be renamed.

        If the rollback's first rename raising skipped the restore, the `finally`
        would see a populated `engine_root` and delete the retired tree: the user's
        working engine gone and the unfinalized one reading as installed.
        """
        engine, extracted = self._trees(tmp_path)
        engine_source.write_source_marker(extracted)

        def finalize(final: Path) -> bool:
            if mode == "raises":
                raise OSError("relink failed")
            return False

        with self._windows_held_new_tree(engine):
            if mode == "raises":
                with pytest.raises(OSError, match="relink failed"):
                    engine_source._swap_in(extracted, engine, finalize)
            else:
                assert engine_source._swap_in(extracted, engine, finalize) is False

        assert (engine / "WORKING").read_text(encoding="utf-8") == "v1"
        assert not (engine / "NEW").exists()
        assert not engine_source.is_installed(engine)
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    @pytest.mark.parametrize("mode", ["returns_false", "raises"])
    def test_a_rollback_that_cannot_restore_preserves_the_retired_tree(
        self, tmp_path: Path, mode: str
    ) -> None:
        """When the old tree cannot go back, it stays at `retired`, never deleted, and
        the swap names that path instead of reporting the old engine as kept."""
        engine, extracted = self._trees(tmp_path)
        engine_source.write_source_marker(extracted)

        def finalize(final: Path) -> bool:
            if mode == "raises":
                raise OSError("relink failed")
            return False

        with self._windows_held_new_tree(engine, also_refuse_restore=True):
            with pytest.raises(OSError, match="could not be restored") as excinfo:
                engine_source._swap_in(extracted, engine, finalize)

        kept = [p for p in tmp_path.iterdir() if ".old." in p.name]
        assert len(kept) == 1
        assert (kept[0] / "WORKING").read_text(encoding="utf-8") == "v1"
        assert str(kept[0]) in str(excinfo.value)
        assert not engine_source.is_installed(engine)

    def test_install_engine_never_reports_kept_when_the_restore_failed(
        self, tmp_path: Path
    ) -> None:
        """The caller's log must not claim the old engine was kept when it was not."""
        engine, extracted = self._trees(tmp_path)
        engine_source.write_source_marker(extracted)
        log: list[str] = []
        real_swap = engine_source._swap_in

        def swap(src: Path, root: Path, finalize: object) -> bool:
            with self._windows_held_new_tree(root, also_refuse_restore=True):
                return real_swap(src, root, lambda final: False)

        with mock.patch.object(engine_source, "download_archive", return_value=(True, "")), \
                mock.patch.object(engine_source, "_extract_tar"), \
                mock.patch.object(engine_source, "_single_root", return_value=extracted), \
                mock.patch.object(engine_source, "write_source_marker"), \
                mock.patch.object(engine_source, "_swap_in", side_effect=swap):
            (extracted / "servers" / "local").mkdir(parents=True)
            assert engine_source.install_engine(engine, log) is False

        assert not any("kept the existing one" in line for line in log), log
        assert any("could not be restored" in line for line in log), log

    def test_a_successful_finalize_keeps_the_new_tree(self, tmp_path: Path) -> None:
        """The rollback must not fire on success — a fix that always restored the old
        tree would satisfy the test above."""
        engine, extracted = self._trees(tmp_path)
        assert engine_source._swap_in(extracted, engine, lambda final: True) is True
        assert (engine / "NEW").is_file()
        assert not (engine / "WORKING").exists()
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []

    def test_a_first_install_needs_no_rollback(self, tmp_path: Path) -> None:
        """With no existing engine there is nothing to move aside."""
        extracted = tmp_path / "unpacked"
        extracted.mkdir()
        (extracted / "NEW").write_text("v1", encoding="utf-8")
        engine = tmp_path / "sdpm"
        engine_source._swap_in(extracted, engine)
        assert (engine / "NEW").is_file()
