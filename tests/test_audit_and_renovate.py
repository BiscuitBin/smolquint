# Copyright 2026 Steven Cutting
"""Offline contract tests for vulnerability audit setup and Renovate configuration."""

import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
JUSTFILE = REPO_ROOT / "Justfile"
AUDIT_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "audit.yml"
RENOVATE_CONFIG = REPO_ROOT / "renovate.json"
SETUP_ACTION = REPO_ROOT / ".github" / "actions" / "setup" / "action.yml"
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
PRE_COMMIT_FIX = REPO_ROOT / ".pre-commit-fix.yaml"

THIRD_PARTY_HOOK_REPO_RE = re.compile(r"^\s*-\s*repo:\s*https://github\.com/([^/\s]+/[^/\s]+)\s*$")
USES_PIN_RE = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(.*)$")
SHA_USES_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+(?:\.\d+)*\b")
JS_NAMED_GROUP_RE = re.compile(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>")


def _load_renovate() -> dict[str, Any]:
    """Load and parse renovate.json as a JSON object."""
    assert RENOVATE_CONFIG.is_file(), "renovate.json does not exist"
    data: Any = json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _renovate_regex_to_python(pattern: str) -> re.Pattern[str]:
    """Compile a Renovate regex string (using JS `(?<name>...)` groups) in Python."""
    return re.compile(JS_NAMED_GROUP_RE.sub(r"(?P<\1>", pattern))


def _renovate_file_pattern_matches(pattern: str, rel_path: str) -> bool:
    """Return True if a Renovate `/regex/` file pattern matches `rel_path`."""
    assert pattern.startswith("/")
    assert pattern.endswith("/")
    return re.search(pattern[1:-1], rel_path) is not None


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


def test_justfile_has_audit_recipe_outside_check() -> None:
    """`just audit` runs `uv audit --locked` and is excluded from `just check`."""
    justfile_text = JUSTFILE.read_text(encoding="utf-8")

    audit_body = _justfile_recipe_body(justfile_text, "audit")
    assert "uv audit --locked" in audit_body

    check_body = _justfile_recipe_body(justfile_text, "check")
    check_tokens = re.findall(r"[A-Za-z0-9_-]+", check_body)
    assert "audit" not in check_tokens


def test_audit_workflow_triggers_permissions_pins_and_job_name() -> None:
    """Audit workflow runs weekly, on PRs, and manually; is read-only, secret-free, not `check`."""
    assert AUDIT_WORKFLOW.is_file(), ".github/workflows/audit.yml does not exist"
    text = AUDIT_WORKFLOW.read_text(encoding="utf-8")
    non_comment_lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    non_comment_text = "\n".join(non_comment_lines)

    # Required triggers: weekly schedule, pull_request, and workflow_dispatch.
    assert re.search(r"^\s*pull_request:\s*$", non_comment_text, re.MULTILINE)
    assert re.search(r"^\s*workflow_dispatch:\s*$", non_comment_text, re.MULTILINE)
    assert re.search(r"^\s*schedule:\s*$", non_comment_text, re.MULTILINE)
    assert re.search(
        r"^\s*-\s*cron:\s*['\"][^'\"]+['\"]\s*$",
        non_comment_text,
        re.MULTILINE,
    )

    # Read-only permissions and zero secrets.
    assert re.search(r"^permissions:\s*\n\s+contents:\s*read\s*$", non_comment_text, re.MULTILINE)
    assert "write" not in re.findall(r":\s*(read|write)\b", non_comment_text)
    assert "secrets." not in non_comment_text

    # Must never declare a job named `check` (the required branch-protection check).
    assert not re.search(r"^\s{2}check:\s*$", non_comment_text, re.MULTILINE)
    assert not re.search(r"^\s+name:\s*['\"]?check['\"]?\s*$", non_comment_text, re.MULTILINE)

    # Every third-party action is pinned to a 40-hex commit SHA with a version comment.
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

    assert third_party_uses, "expected at least one third-party action (actions/checkout)"
    assert "persist-credentials: false" in non_comment_text
    assert "uses: ./.github/actions/setup" in non_comment_text
    assert "just audit" in non_comment_text


def test_renovate_safety_holds_all_updates_and_disables_automerge() -> None:
    """Every update (regular, lockfile maintenance, security) waits for dashboard approval."""
    cfg = _load_renovate()

    assert cfg.get("$schema") == "https://docs.renovatebot.com/renovate-schema.json"
    assert cfg.get("automerge") is False

    extends = cfg.get("extends", [])
    assert isinstance(extends, list)
    assert ":dependencyDashboard" in extends or cfg.get("dependencyDashboard") is True
    assert (
        ":dependencyDashboardApproval" in extends or cfg.get("dependencyDashboardApproval") is True
    )

    # Lockfile maintenance must be enabled, scheduled, held for approval, and never automerged.
    lock_maint = cfg.get("lockFileMaintenance")
    assert isinstance(lock_maint, dict)
    assert lock_maint.get("enabled") is True
    assert lock_maint.get("dependencyDashboardApproval") is True
    assert lock_maint.get("automerge") is not True

    # Vulnerability alerts default to dependencyDashboardApproval=false in Renovate;
    # smolquint explicitly holds security updates for dashboard approval too.
    vuln_alerts = cfg.get("vulnerabilityAlerts")
    assert isinstance(vuln_alerts, dict)
    assert vuln_alerts.get("dependencyDashboardApproval") is True
    assert vuln_alerts.get("automerge") is False

    # No package rule may opt into automerge or bypass dashboard approval.
    rules = cfg.get("packageRules", [])
    assert isinstance(rules, list)
    for rule in rules:
        assert isinstance(rule, dict)
        assert rule.get("automerge") is not True, f"rule enables automerge: {rule}"
        assert rule.get("dependencyDashboardApproval") is not False, (
            f"rule bypasses dashboard approval: {rule}"
        )


def test_renovate_leaves_python_floor_and_dev_interpreter_manual() -> None:
    """Renovate disables updates for `requires-python` and `.python-version`."""
    cfg = _load_renovate()
    rules = cfg.get("packageRules", [])
    assert isinstance(rules, list)

    disables_requires_python = any(
        isinstance(rule, dict)
        and rule.get("enabled") is False
        and "pep621" in rule.get("matchManagers", [])
        and "requires-python" in rule.get("matchDepTypes", [])
        for rule in rules
    )
    assert disables_requires_python, "requires-python must be disabled in packageRules"

    disables_pyenv = any(
        isinstance(rule, dict)
        and rule.get("enabled") is False
        and "pyenv" in rule.get("matchManagers", [])
        for rule in rules
    )
    assert disables_pyenv, "pyenv (.python-version) must be disabled in packageRules"


def test_renovate_custom_managers_cover_all_hooks_lychee_and_just() -> None:
    """Custom regex managers match every hook SHA, LYCHEE_VERSION, and rust-just== pin."""
    cfg = _load_renovate()

    # Native pre-commit manager stays off so custom regex managers own SHA-pinned hooks.
    pre_commit = cfg.get("pre-commit")
    assert isinstance(pre_commit, dict)
    assert pre_commit.get("enabled") is False

    custom_managers = cfg.get("customManagers", [])
    assert isinstance(custom_managers, list)

    def extract(rel_path: str) -> list[tuple[str, str, str | None]]:
        content = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        found: list[tuple[str, str, str | None]] = []
        for manager in custom_managers:
            assert isinstance(manager, dict)
            file_patterns = manager.get("managerFilePatterns", [])
            if not any(_renovate_file_pattern_matches(p, rel_path) for p in file_patterns):
                continue
            for raw_pattern in manager.get("matchStrings", []):
                regex = _renovate_regex_to_python(raw_pattern)
                for match in regex.finditer(content):
                    groups = match.groupdict()
                    dep = groups.get("depName") or manager.get("depNameTemplate")
                    assert isinstance(dep, str)
                    value = groups["currentValue"]
                    digest = groups.get("currentDigest")
                    found.append((dep, value, digest))
        return found

    # Every third-party hook repo in .pre-commit-config.yaml is matched once by rev+SHA,
    # plus lychee is also matched by its LYCHEE_VERSION= argument with the same version.
    expected_check_repos = [
        m.group(1)
        for line in PRE_COMMIT_CONFIG.read_text(encoding="utf-8").splitlines()
        if (m := THIRD_PARTY_HOOK_REPO_RE.match(line)) is not None
    ]
    check_matches = extract(".pre-commit-config.yaml")
    sha_matches = [(dep, val) for dep, val, dig in check_matches if dig is not None]
    assert sorted(dep for dep, _ in sha_matches) == sorted(expected_check_repos)

    expected_lychee_entries = 2
    lychee_entries = [(val, dig) for dep, val, dig in check_matches if dep == "lycheeverse/lychee"]
    assert len(lychee_entries) == expected_lychee_entries, (
        f"expected lychee rev + LYCHEE_VERSION, got {lychee_entries}"
    )
    lychee_versions = {val for val, _ in lychee_entries}
    assert len(lychee_versions) == 1, f"lychee rev and LYCHEE_VERSION disagree: {lychee_entries}"
    assert sum(1 for _, dig in lychee_entries if dig is not None) == 1

    # .pre-commit-fix.yaml markdownlint-cli2 matches and shares SHA/version with check config.
    fix_matches = extract(".pre-commit-fix.yaml")
    assert len(fix_matches) == 1
    fix_dep, fix_ver, fix_sha = fix_matches[0]
    assert fix_dep == "DavidAnson/markdownlint-cli2"
    check_mdlint = [
        (val, dig) for dep, val, dig in check_matches if dep == "DavidAnson/markdownlint-cli2"
    ]
    assert check_mdlint == [(fix_ver, fix_sha)]

    # .github/actions/setup/action.yml rust-just== pin is matched.
    setup_matches = extract(".github/actions/setup/action.yml")
    assert len(setup_matches) == 1
    assert setup_matches[0][0] == "rust-just"
    assert re.fullmatch(r"\d+\.\d+\.\d+", setup_matches[0][1])

    # Grouping rules keep lychee (rev + LYCHEE_VERSION) together and keep both hook files together.
    rules = cfg.get("packageRules", [])
    assert isinstance(rules, list)
    assert any(
        isinstance(rule, dict)
        and "lycheeverse/lychee" in rule.get("matchDepNames", [])
        and bool(rule.get("groupName"))
        for rule in rules
    ), "lycheeverse/lychee must have a groupName rule so rev and LYCHEE_VERSION move together"
    assert any(
        isinstance(rule, dict)
        and ".pre-commit-config.yaml" in rule.get("matchFileNames", [])
        and ".pre-commit-fix.yaml" in rule.get("matchFileNames", [])
        and bool(rule.get("groupName"))
        for rule in rules
    ), "both hook files must be grouped so markdownlint-cli2 moves together"


def test_docs_describe_updates_audit_and_decision_0009() -> None:
    """CONTRIBUTING.md documents Renovate updates and `just audit`; ADR 0009 is indexed."""
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "renovate.json" in contributing
    assert "Dependency Dashboard" in contributing
    assert "just audit" in contributing

    adr_path = REPO_ROOT / "docs" / "decisions" / "0009-vulnerability-audit-and-renovate.md"
    assert adr_path.is_file()
    index = (REPO_ROOT / "docs" / "decisions" / "README.md").read_text(encoding="utf-8")
    assert "0009-vulnerability-audit-and-renovate.md" in index
