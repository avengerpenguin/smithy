"""Unit tests for the repository Dockerfile.

These tests run fully offline and only inspect the checked-out files.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "Dockerfile"


def _apt_install_packages() -> list[str]:
    """Return the package names from the Dockerfile's apt-get install line."""
    assert DOCKERFILE.is_file(), "Dockerfile must exist"
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    packages: list[str] = []
    in_install = False
    for line in lines:
        stripped = line.strip()
        if "apt-get install" in line:
            in_install = True
            continue
        if in_install:
            if not stripped.endswith("\\"):
                break
            package = stripped.rstrip("\\").strip()
            if package:
                packages.append(package)
    return packages


def test_dockerfile_exists() -> None:
    assert DOCKERFILE.is_file()


def test_dockerfile_installs_ripgrep() -> None:
    assert "ripgrep" in _apt_install_packages(), (
        "Dockerfile must install ripgrep via apt-get"
    )
