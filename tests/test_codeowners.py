"""Unit tests for the repository CODEOWNERS file.

These tests run fully offline and only inspect the checked-out files.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CODEOWNERS_CANDIDATES = (
    REPO_ROOT / "CODEOWNERS",
    REPO_ROOT / ".github" / "CODEOWNERS",
    REPO_ROOT / "docs" / "CODEOWNERS",
)


def _load_codeowners_lines() -> list[str]:
    for candidate in CODEOWNERS_CANDIDATES:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").splitlines()
    raise AssertionError(
        "No CODEOWNERS file found in any of the GitHub-supported locations: "
        + ", ".join(str(p) for p in CODEOWNERS_CANDIDATES)
    )


def test_codeowners_file_exists() -> None:
    assert any(p.is_file() for p in CODEOWNERS_CANDIDATES)


def test_codeowners_covers_everything() -> None:
    patterns = [
        line.split()[0]
        for line in _load_codeowners_lines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert "*" in patterns, "CODEOWNERS must contain a '*' rule covering all files"


def test_codeowners_assigns_avengerpenguin_as_sole_owner() -> None:
    rules = [
        line.split()
        for line in _load_codeowners_lines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert rules, "CODEOWNERS must contain at least one rule"
    for pattern, *owners in rules:
        assert owners, f"CODEOWNERS rule for {pattern!r} must list owners"
        assert owners == ["@avengerpenguin"], (
            f"@avengerpenguin must be the sole owner for {pattern!r}, got {owners}"
        )
