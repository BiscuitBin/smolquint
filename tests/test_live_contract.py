# Copyright 2026 Steven Cutting
"""Offline contract tests for the live recipe, fixture project, CI job, and ADRs 0012-0015."""

import re
from pathlib import Path

import pytest

from smolquint.config import load_config

REPO_ROOT = Path(__file__).resolve().parent.parent
JUSTFILE = REPO_ROOT / "Justfile"
LIVE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "live.yml"
LIVE_FIXTURE_DIR = REPO_ROOT / "fixtures" / "basic"
LIVE_VERIFY_FIXTURE_DIR = REPO_ROOT / "fixtures" / "verify"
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
    """The committed fixture project loads cleanly and all declared specs and tests exist."""
    cfg = load_config(LIVE_FIXTURE_DIR)
    assert cfg.specs
    assert cfg.tests
    for spec in cfg.specs:
        assert (cfg.root / spec).is_file(), f"missing fixture spec: {spec}"
    for target in cfg.tests:
        assert (cfg.root / target.spec).is_file(), f"missing fixture test spec: {target.spec}"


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


def test_ticket_03_and_04_decision_records_exist_and_are_indexed() -> None:
    """Decision records 0012-0016 exist and appear in docs/decisions/README.md."""
    index = (DECISIONS_DIR / "README.md").read_text(encoding="utf-8")
    expected_records = (
        "0012-smolquint-toml-config.md",
        "0013-per-user-tool-cache.md",
        "0014-single-shipped-pin-set.md",
        "0015-process-and-download-seams.md",
        "0016-quint-passthrough-evaluator-and-spec-tests.md",
    )
    for filename in expected_records:
        assert (DECISIONS_DIR / filename).is_file(), f"missing decision record {filename}"
        assert filename in index, f"{filename} missing from docs/decisions/README.md"


def test_live_smoke_offline_env_clears_proxies_case_insensitively_and_poisons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`live_smoke._offline_env` strips proxy/no_proxy case-insensitively and poisons proxies."""
    import importlib.util  # noqa: PLC0415  Load standalone repository script cleanly.

    script_path = REPO_ROOT / "scripts" / "live_smoke.py"
    spec = importlib.util.spec_from_file_location("live_smoke", script_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "github.com")
    monkeypatch.setenv("No_Proxy", "127.0.0.1")
    monkeypatch.setenv("Https_Proxy", "http://corporate.proxy:8080")
    monkeypatch.setenv("ALL_PROXY", "socks5://corporate.proxy:1080")

    env = mod._offline_env(tmp_path / "cache")  # noqa: SLF001  Direct test of script helper.

    assert "NO_PROXY" not in env
    assert "no_proxy" not in env
    assert "No_Proxy" not in env
    assert "Https_Proxy" not in env
    poisoned_keys = (
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    )
    for key in poisoned_keys:
        assert env[key] == "http://127.0.0.1:1"
    assert env["SMOLQUINT_CACHE_DIR"] == str(tmp_path / "cache")

    script_text = script_path.read_text(encoding="utf-8")
    assert "cold-cache-" in script_text
    assert "empty-offline-cache" in script_text
    assert "fixtures" in script_text
    assert "verify" in script_text
    assert "quint_evaluator" in script_text
    assert "brokenTest" in script_text


def test_live_verify_fixture_has_holding_and_violated_instances() -> None:
    """The verify fixture loads cleanly with holding/violated instances, canary, and witness."""
    cfg = load_config(LIVE_VERIFY_FIXTURE_DIR)
    assert cfg.specs
    for spec in cfg.specs:
        assert (cfg.root / spec).is_file(), f"missing verify fixture spec: {spec}"

    names = [inst.name for inst in cfg.verify.instances]
    assert names == ["counter_holds", "counter_violated"]
    for inst in cfg.verify.instances:
        assert (cfg.root / inst.spec).is_file(), f"missing instance spec: {inst.spec}"
        assert inst.invariants
        assert inst.canary
    assert cfg.verify.instances[0].witnesses

    live_text = (REPO_ROOT / "scripts" / "live_smoke.py").read_text(encoding="utf-8")
    assert "stutter_step" in live_text
    assert "unreachable_ten" in live_text


def test_ticket_07_and_08_decision_records_exist_and_are_indexed() -> None:
    """Decision records 0019, 0020, and 0021 exist and appear in docs/decisions/README.md."""
    index = (DECISIONS_DIR / "README.md").read_text(encoding="utf-8")
    expected_records = (
        "0019-explicit-verify-config.md",
        "0020-verify-lifecycle-and-exit-codes.md",
        "0021-canary-and-witness-checks.md",
    )
    for filename in expected_records:
        assert (DECISIONS_DIR / filename).is_file(), f"missing decision record {filename}"
        assert filename in index, f"{filename} missing from docs/decisions/README.md"
