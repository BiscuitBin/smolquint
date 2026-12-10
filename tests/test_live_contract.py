# Copyright 2026 Steven Cutting
"""Offline contract tests for the live recipe, fixture project, CI job, and ADRs 0012-0015."""

import re
from pathlib import Path

from smolquint.config import load_config

REPO_ROOT = Path(__file__).resolve().parent.parent
JUSTFILE = REPO_ROOT / "Justfile"
LIVE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "live.yml"
LIVE_FIXTURE_DIR = REPO_ROOT / "fixtures" / "basic"
DECISIONS_DIR = REPO_ROOT / "docs" / "decisions"

USES_PIN_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
SHA_USES_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+(?:\.\d+)*\b")


def _justfile_recipe_body(justfile_text: str, recipe_name: str) -> str:
    """Extract the indented body lines of a top-level recipe in Justfile."""
    lines = justfile_text.splitlines()
    header_re = re.compile(rf"^{re.escape(recipe_name)}(?:\s+[^:]*)?:")
    for idx, line in enumerate(lines):
        if header_re.match(line):
            body: list[str] = []
            for follow in lines[idx + 1 :]:
                if follow == "" or follow.startswith((" ", "\t")):
                    body.append(follow)
                else:
                    break
            return "\n".join(body)
    msg = f"recipe {recipe_name!r} not found in Justfile"
    raise AssertionError(msg)


def test_justfile_has_live_recipe_excluded_from_check() -> None:
    """`just live` invokes `scripts/live_smoke.py` and `just check` never calls `live`."""
    justfile_text = JUSTFILE.read_text(encoding="utf-8")

    live_body = _justfile_recipe_body(justfile_text, "live")
    assert "scripts/live_smoke.py" in live_body

    check_body = _justfile_recipe_body(justfile_text, "check")
    check_tokens = re.findall(r"[A-Za-z0-9_-]+", check_body)
    assert "live" not in check_tokens


def test_live_fixture_project_has_valid_config_and_existing_specs() -> None:
    """The committed fixture project loads cleanly and all declared specs exist on disk."""
    cfg = load_config(LIVE_FIXTURE_DIR)
    assert cfg.specs
    for spec in cfg.specs:
        assert (cfg.root / spec).is_file(), f"missing fixture spec: {spec}"


def test_live_workflow_is_non_required_read_only_and_covers_both_platforms() -> None:
    """`.github/workflows/live.yml` is separate, non-required, pinned, and runs Linux + macOS."""
    assert LIVE_WORKFLOW.is_file(), ".github/workflows/live.yml does not exist"
    text = LIVE_WORKFLOW.read_text(encoding="utf-8")
    non_comment_lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    non_comment_text = "\n".join(non_comment_lines)

    # Read-only permissions, no secrets, never defines a job named `check`.
    assert re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", non_comment_text, re.MULTILINE)
    assert "write" not in re.findall(r":\s*(read|write)\b", non_comment_text)
    assert "secrets." not in non_comment_text
    assert not re.search(r"^\s{2}check:\s*$", non_comment_text, re.MULTILINE)
    assert not re.search(r"^\s+name:\s*['\"]?check['\"]?\s*$", non_comment_text, re.MULTILINE)

    # Both supported platforms are covered.
    assert "ubuntu-latest" in non_comment_text
    assert "macos-latest" in non_comment_text
    assert "persist-credentials: false" in non_comment_text
    assert "uses: ./.github/actions/setup" in non_comment_text
    assert "just live" in non_comment_text

    # Every third-party action is SHA-pinned with a version comment.
    third_party_uses: list[str] = []
    for line in non_comment_lines:
        match = USES_PIN_RE.match(line)
        if match is None:
            continue
        target, trailing = match.group(1), match.group(2)
        if target.startswith("./"):
            continue
        third_party_uses.append(target)
        assert SHA_USES_RE.match(target), f"action {target!r} is not pinned to a 40-hex SHA"
        assert VERSION_COMMENT_RE.search(trailing), f"action {target!r} lacks a version comment"
    assert third_party_uses


def test_ticket_03_decision_records_exist_and_are_indexed() -> None:
    """Decision records 0012-0015 exist and appear in docs/decisions/README.md."""
    index = (DECISIONS_DIR / "README.md").read_text(encoding="utf-8")
    expected_records = (
        "0012-smolquint-toml-config.md",
        "0013-per-user-tool-cache.md",
        "0014-single-shipped-pin-set.md",
        "0015-process-and-download-seams.md",
    )
    for filename in expected_records:
        assert (DECISIONS_DIR / filename).is_file(), f"missing decision record {filename}"
        assert filename in index, f"{filename} missing from docs/decisions/README.md"
