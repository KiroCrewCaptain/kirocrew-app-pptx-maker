"""Test stand-in for the engine's ``sdpm.config``: the one name the icon installer imports.

Written for these tests, not copied: the engine's own module is the user-config
loader, and the installer reads nothing from it but its default destination, which
``backend.icon_packs`` always overrides with ``dest=``.
"""

from pathlib import Path


def assets_install_dir() -> Path:
    raise AssertionError("the icon build must pass dest=, never use the engine's default")
