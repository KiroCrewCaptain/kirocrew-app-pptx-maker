"""PPTX Maker — the LibreOffice install hint fits this host and this user.

The setup card shows the hint as "install it with: <command>" with a copy button, so
its first executable must exist on this host, its package must resolve there, and a
user who cannot run ``sudo`` must not be told to. The apt family is decided by
lineage; the rpm family carries ``dnf``, ``yum`` or ``microdnf`` by generation, probed
the way the browser installer probes it (``os_deps.rpm_package_manager``). Amazon Linux
2023 packages no LibreOffice, so it gets the official rpm set. SUSE's manager is
``zypper`` and an unrecognized distribution is unknown: both get the download page,
never a guessed ``apt`` or ``dnf`` line. macOS names Homebrew only when it is there,
Windows names winget only when it is there.

Nothing is ever run: ``sudo`` is decided from the uid and the groups, never probed.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from backend import _os_deps as os_deps
from backend import preview_tools

_AL2023 = {"ID": "amzn", "ID_LIKE": "fedora", "VERSION_ID": "2023"}
_AL2 = {"ID": "amzn", "ID_LIKE": "centos rhel fedora", "VERSION_ID": "2"}
_CENTOS7 = {"ID": "centos", "ID_LIKE": "rhel fedora", "VERSION_ID": "7"}
_UBI = {"ID": "rhel", "ID_LIKE": "fedora", "VERSION_ID": "9.4"}
_LEAP = {"ID": "opensuse-leap", "ID_LIKE": "suse opensuse"}
_SLES = {"ID": "sles", "ID_LIKE": "suse"}

_DOWNLOAD = {"code": preview_tools.HINT_DOWNLOAD, "url": preview_tools.LIBREOFFICE_DOWNLOAD_URL}


@pytest.fixture
def linux_host(monkeypatch):
    """Pretend to be Linux with an os-release, package managers and a privilege."""
    monkeypatch.setattr(preview_tools.sys, "platform", "linux")
    preview_tools._linux_soffice_hint.cache_clear()

    def _set(
        release: dict[str, str] | None,
        managers: set[str] | frozenset[str] = frozenset(),
        privilege: str = "sudo",
        machine: str = "x86_64",
    ) -> None:
        preview_tools._linux_soffice_hint.cache_clear()
        if release is None:
            fake = mock.Mock(side_effect=OSError("no os-release"))
        else:
            fake = mock.Mock(return_value=release)
        monkeypatch.setattr(os_deps.platform, "freedesktop_os_release", fake)
        monkeypatch.setattr(
            os_deps.shutil, "which", lambda name: f"/usr/bin/{name}" if name in managers else None
        )
        monkeypatch.setattr(preview_tools, "_privilege", lambda: privilege)
        monkeypatch.setattr(preview_tools.platform, "machine", lambda: machine)

    yield _set
    preview_tools._linux_soffice_hint.cache_clear()


@pytest.mark.parametrize(
    ("release", "managers", "command"),
    [
        ({"ID": "ubuntu", "ID_LIKE": "debian"}, set(), "sudo apt install -y libreoffice-impress"),
        ({"ID": "debian"}, set(), "sudo apt install -y libreoffice-impress"),
        (
            {"ID": "linuxmint", "ID_LIKE": "ubuntu debian"},
            set(),
            "sudo apt install -y libreoffice-impress",
        ),
        ({"ID": "fedora"}, {"dnf"}, "sudo dnf install -y libreoffice"),
        (
            {"ID": "rocky", "ID_LIKE": "rhel centos fedora"},
            {"dnf", "yum"},
            "sudo dnf install -y libreoffice",
        ),
        (_CENTOS7, {"yum"}, "sudo yum install -y libreoffice"),
        (_UBI, {"microdnf"}, "sudo microdnf install -y libreoffice"),
        (_CENTOS7, {"yum", "microdnf"}, "sudo yum install -y libreoffice"),
    ],
    ids=["ubuntu", "debian", "mint", "fedora", "rocky", "yum-only", "microdnf-only", "yum-first"],
)
def test_a_packaging_distribution_gets_its_own_command(
    linux_host, release, managers, command
) -> None:
    linux_host(release, managers)
    assert preview_tools.soffice_hint_for_host() == {
        "code": preview_tools.HINT_COMMAND,
        "command": command,
    }


@pytest.mark.parametrize(("machine", "label"), [("x86_64", "x86-64"), ("aarch64", "aarch64")])
def test_amazon_linux_2023_gets_the_official_rpm_set(linux_host, machine, label) -> None:
    """AL2023 has no LibreOffice package, so ``dnf install libreoffice`` would fail."""
    linux_host(_AL2023, {"dnf", "yum"}, machine=machine)
    hint = preview_tools.soffice_hint_for_host()
    assert hint["code"] == preview_tools.HINT_COMMAND
    release = preview_tools._AL2023_RELEASE
    tarball = f"LibreOffice_{release}_Linux_{label}_rpm.tar.gz"
    assert hint["command"].startswith("curl -fLO https://downloadarchive.documentfoundation.org/")
    assert f"/{release}/rpm/{machine}/{tarball}" in hint["command"]
    assert (
        f"&& tar -xzf {tarball} && sudo dnf install -y ./LibreOffice_{release}" in hint["command"]
    )
    # The libraries the rpm set links without requiring them, installed with it.
    assert hint["command"].endswith(
        "RPMS/*.rpm cairo cups-libs libXinerama libX11-xcb libXext"
    )
    # Only the install step is privileged.
    assert hint["command"].count("sudo") == 1


def test_amazon_linux_2_and_an_unknown_cpu_get_the_download_page(linux_host) -> None:
    linux_host(_AL2, {"yum"})
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD
    linux_host(_AL2023, {"dnf"}, machine="riscv64")
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD


def test_root_is_not_told_to_sudo(linux_host) -> None:
    linux_host({"ID": "debian"}, privilege="root")
    assert preview_tools.soffice_hint_for_host() == {
        "code": preview_tools.HINT_COMMAND,
        "command": "apt install -y libreoffice-impress",
    }


def test_a_user_without_sudo_is_sent_to_an_administrator(linux_host) -> None:
    """No sudo-only advice for someone who cannot sudo: the same command, worded as
    one an administrator runs, beside the Settings path for a copy elsewhere."""
    linux_host({"ID": "ubuntu", "ID_LIKE": "debian"}, privilege="none")
    assert preview_tools.soffice_hint_for_host() == {
        "code": preview_tools.HINT_ADMIN,
        "command": "sudo apt install -y libreoffice-impress",
    }
    linux_host(_AL2023, {"dnf"}, privilege="none")
    assert preview_tools.soffice_hint_for_host()["code"] == preview_tools.HINT_ADMIN


def test_an_rpm_host_with_no_supported_manager_gets_the_download_page(linux_host) -> None:
    linux_host(_CENTOS7, set())
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD


@pytest.mark.parametrize(
    "managers", [set(), {"dnf"}, {"yum"}, {"dnf", "yum"}], ids=["none", "dnf", "yum", "both"]
)
@pytest.mark.parametrize("release", [_LEAP, _SLES], ids=["leap", "sles"])
def test_a_suse_host_gets_the_download_page_whichever_binaries_it_carries(
    linux_host, release, managers
) -> None:
    """SUSE's native manager is ``zypper``; lineage decides, not which binaries are installed."""
    linux_host(release, managers)
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD


@pytest.mark.parametrize(
    "release", [None, {"ID": "arch"}, {"ID": "alpine"}], ids=["no-os-release", "arch", "alpine"]
)
def test_an_unrecognized_linux_gets_the_download_page(linux_host, release) -> None:
    """With ``apt`` and ``dnf`` both on PATH the answer is still the page: the family is unknown."""
    linux_host(release, {"apt", "dnf"})
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD


def test_macos_names_homebrew_only_when_it_is_installed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(preview_tools.sys, "platform", "darwin")
    brew = tmp_path / "brew"
    monkeypatch.setattr(preview_tools, "_BREW_PATHS", (str(brew),))
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD
    brew.write_text("#!/bin/sh\n", encoding="utf-8")
    assert preview_tools.soffice_hint_for_host() == {
        "code": preview_tools.HINT_COMMAND,
        "command": "brew install --cask libreoffice",
    }


def test_windows_names_winget_only_when_it_is_installed(monkeypatch) -> None:
    monkeypatch.setattr(preview_tools.sys, "platform", "win32")
    monkeypatch.setattr(preview_tools.shutil, "which", lambda name: None)
    assert preview_tools.soffice_hint_for_host() == _DOWNLOAD
    monkeypatch.setattr(
        preview_tools.shutil, "which", lambda name: "C:\\winget.exe" if name == "winget" else None
    )
    assert preview_tools.soffice_hint_for_host()["command"] == (
        "winget install --id TheDocumentFoundation.LibreOffice -e"
    )


def test_privilege_reads_the_uid_and_groups_and_runs_nothing(monkeypatch) -> None:
    grp = pytest.importorskip("grp")

    monkeypatch.setattr(preview_tools.os, "geteuid", lambda: 0, raising=False)
    assert preview_tools._privilege() == "root"
    monkeypatch.setattr(preview_tools.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(preview_tools, "trusted_system_bin", lambda name: "/usr/bin/sudo")
    monkeypatch.setattr(preview_tools.os, "getgroups", lambda: [1000, 27])
    names = {1000: "me", 27: "sudo", 10: "wheel"}
    monkeypatch.setattr(grp, "getgrgid", lambda gid: mock.Mock(gr_name=names.get(gid, "other")))
    assert preview_tools._privilege() == "sudo"
    monkeypatch.setattr(preview_tools.os, "getgroups", lambda: [1000])
    assert preview_tools._privilege() == "none"
    monkeypatch.setattr(preview_tools.os, "getgroups", lambda: [10])
    monkeypatch.setattr(preview_tools, "trusted_system_bin", lambda name: None)
    monkeypatch.setattr(preview_tools.os.path, "isfile", lambda path: False)
    assert preview_tools._privilege() == "none"


def test_deps_carry_the_probed_manager(linux_host, monkeypatch) -> None:
    """``/deps`` forwards the command through the real ``_deps_status``, not a stand-in."""
    from backend import routes

    linux_host(_CENTOS7, {"yum"})
    monkeypatch.setattr(routes.engine, "optional_dep_path", lambda name: None)
    assert routes._deps_status()["hints"] == {"soffice": "sudo yum install -y libreoffice"}


def test_deps_give_no_bare_command_to_a_user_who_cannot_run_it(linux_host, monkeypatch) -> None:
    """``/deps`` has no wording to say "ask an administrator", so it gives no command."""
    from backend import routes

    linux_host({"ID": "ubuntu", "ID_LIKE": "debian"}, privilege="none")
    monkeypatch.setattr(routes.engine, "optional_dep_path", lambda name: None)
    assert routes._deps_status()["hints"] == {}
    assert preview_tools.soffice_hint() is None


@pytest.mark.parametrize("release", [_LEAP, {"ID": "arch"}], ids=["suse-leap", "arch"])
def test_deps_omit_a_hint_with_no_command(linux_host, monkeypatch, release) -> None:
    """``/deps`` drops the hint key rather than sending an empty command."""
    from backend import routes

    linux_host(release, {"dnf", "yum"})
    monkeypatch.setattr(routes.engine, "optional_dep_path", lambda name: None)
    assert routes._deps_status()["hints"] == {}
