import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]

# Tokens that must not appear as standalone words, path segments, env names,
# or identifier fragments anywhere in the runtime tree. The custom boundary is
# "not adjacent to an ASCII letter": it catches `_tui_`,
# `OI_RADAR_AI_REVIEW_ENABLED`, and `tui_helper.py`, but does not trip on
# natural words such as "intuition" or "textually".
SURFACE_TOKENS = [
    "ai_review",
    "ai_reviews",
    "deepseek",
    "textual",
    "plotext",
    "tui",
]

# Tokens whose literal substring is unambiguously a residual reference
# (paths, dotted module names, full identifiers) and that the word-boundary
# pattern above cannot reach — notably anything with a leading underscore
# such as `restart_tui`.
SUBSTRING_TOKENS = [
    "restart_tui",
    "tui.main",
    "oi-tui",
]

SURFACE_PATTERNS = [
    (token, re.compile(rf"(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])", re.IGNORECASE))
    for token in SURFACE_TOKENS
]

IGNORED_PARTS = {
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    # User-generated artifacts that may contain arbitrary log lines and
    # are not part of the runtime source tree.
    "reports",
    "data",
    "logs",
}


def _is_ignored(path: Path) -> bool:
    for part in path.parts:
        if part in IGNORED_PARTS:
            return True
        # Drop build metadata such as `oi_radar.egg-info/` regardless of
        # the package name.
        if part.endswith(".egg-info"):
            return True
    return False

def test_removed_runtime_surfaces_have_no_residual_references():
    self_path = Path(__file__).resolve()
    hits: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or _is_ignored(path):
            continue
        if path == self_path:
            continue
        rel = path.relative_to(ROOT)
        rel_text = str(rel)
        for token, pattern in SURFACE_PATTERNS:
            if pattern.search(rel_text):
                hits.append(f"{rel} path contains {token}")
        for token in SUBSTRING_TOKENS:
            if token in rel_text:
                hits.append(f"{rel} path contains {token}")
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for token, pattern in SURFACE_PATTERNS:
            if pattern.search(text):
                hits.append(f"{rel} contains {token}")
        for token in SUBSTRING_TOKENS:
            if token in text:
                hits.append(f"{rel} contains {token}")

    assert hits == []


def test_removed_surface_guard_catches_identifier_and_env_residue(tmp_path, monkeypatch):
    bad = tmp_path / "source.py"
    bad.write_text(
        "old_tui_mode = True\n"
        "_tui_restart_env = {}\n"
        "OI_RADAR_AI_REVIEW_ENABLED=true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(__import__(__name__), "ROOT", tmp_path)

    with pytest.raises(AssertionError):
        test_removed_runtime_surfaces_have_no_residual_references()


def test_removed_surface_guard_scans_paths_and_env_examples(tmp_path, monkeypatch):
    package = tmp_path / "tui"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    (deploy / "oi-radar.env.example").write_text(
        "OI_RADAR_DEEPSEEK_API_KEY=CHANGE_ME\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(__import__(__name__), "ROOT", tmp_path)

    with pytest.raises(AssertionError):
        test_removed_runtime_surfaces_have_no_residual_references()


def test_removed_surface_guard_allows_natural_language_words(tmp_path, monkeypatch):
    note = tmp_path / "note.md"
    note.write_text(
        "operator intuition still matters\n"
        "this sentence is written textually, not as a dependency name\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(__import__(__name__), "ROOT", tmp_path)

    test_removed_runtime_surfaces_have_no_residual_references()
