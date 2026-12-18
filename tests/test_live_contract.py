# Copyright 2026 Steven Cutting
"""Offline contract tests for the live recipe, fixture project, CI job, and ADRs 0012-0015."""

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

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


def _load_live_smoke_module() -> ModuleType:
    """Import `scripts/live_smoke.py` as an isolated module object for contract tests."""
    import importlib.util  # noqa: PLC0415  Load standalone repository script cleanly.

    script_path = REPO_ROOT / "scripts" / "live_smoke.py"
    spec = importlib.util.spec_from_file_location("live_smoke", script_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_live_smoke_offline_env_clears_proxies_case_insensitively_and_poisons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`live_smoke._offline_env` strips proxy/no_proxy case-insensitively and poisons proxies."""
    mod = _load_live_smoke_module()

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


@dataclass(frozen=True)
class _FakeCompletedProcess:
    """Minimal CompletedProcess stand-in returned by `_FakeLiveSmokeRunner`."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str


class _FakeLiveSmokeRunner:
    """Fake `subprocess.run` driving `scripts/live_smoke.py` completely offline."""

    def __init__(
        self,
        *,
        verify_overrides: dict[str, tuple[int, str, str]] | None = None,
    ) -> None:
        self.verify_overrides = verify_overrides or {}
        self.verify_configs: list[list[dict[str, object]]] = []
        self.verify_mutant_names: list[str] = []
        self.verify_split_parts: list[str] = []
        self.verify_join_calls: list[int] = []
        self.built_wheel: Path | None = None

    @staticmethod
    def _completed(
        cmd: list[str],
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
    ) -> _FakeCompletedProcess:
        return _FakeCompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    def __call__(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> _FakeCompletedProcess:
        exe_name = Path(cmd[0]).name
        if exe_name == "pgrep":
            return self._completed(cmd, returncode=1)
        if exe_name == "python":
            assert self.built_wheel is not None
            payload = json.dumps({"url": self.built_wheel.resolve().as_uri()})
            return self._completed(cmd, stdout=f"{payload}\n")
        if exe_name == "uv" and len(cmd) > 1 and cmd[1] == "build":
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            wheel = out_dir / "smolquint-0.1.0-py3-none-any.whl"
            wheel.write_bytes(b"fake-wheel")
            self.built_wheel = wheel
            return self._completed(cmd)
        if exe_name == "uv" and len(cmd) > 1 and cmd[1] == "sync":
            assert cwd is not None
            venv_py = cwd / ".venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
            return self._completed(cmd)
        if "smolquint" in cmd:
            smol_idx = cmd.index("smolquint")
            subargs = cmd[smol_idx + 1 :]
        elif exe_name == "smolquint":
            subargs = cmd[1:]
        else:
            msg = f"unexpected live_smoke command: {cmd!r}"
            raise AssertionError(msg)
        assert cwd is not None
        assert env is not None
        return self._dispatch_smolquint(cmd, subargs, cwd=cwd, env=env)

    def _dispatch_smolquint(
        self,
        cmd: list[str],
        subargs: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
    ) -> _FakeCompletedProcess:
        subcommand = subargs[0]
        if subcommand == "init":
            return self._handle_init(cmd, cwd)
        if subcommand == "check":
            return self._handle_check(cmd, cwd, env)
        if subcommand == "quint":
            return self._handle_quint(cmd, subargs[1:])
        if subcommand == "verify":
            return self._handle_verify(cmd, subargs[1:], cwd, env)
        if subcommand == "doctor":
            payload = {
                "tools": [
                    {"name": name, "state": "valid", "matches_pin": True}
                    for name in ("quint", "rust-evaluator", "jre", "apalache")
                ]
            }
            return self._completed(cmd, stdout=json.dumps(payload))
        msg = f"unexpected smolquint subcommand: {subargs!r}"
        raise AssertionError(msg)

    def _handle_init(self, cmd: list[str], cwd: Path) -> _FakeCompletedProcess:
        config_path = cwd / "smolquint.toml"
        if config_path.exists():
            return self._completed(cmd, returncode=1, stderr="smolquint.toml already exists\n")
        config_path.write_text(
            "schema_version = 1\n"
            'specs = ["specs/counter.qnt"]\n'
            "[[verify.instances]]\n"
            'name = "counter_non_negative"\n'
            'spec = "specs/counter.qnt"\n'
            'main = "counter"\ninit = "init"\nstep = "step"\n'
            'max_steps = 5\ninvariants = ["non_negative"]\n'
            'canary = "canary_counter_moves"\nwitnesses = ["reached_three"]\n',
            encoding="utf-8",
        )
        spec_path = cwd / "specs" / "counter.qnt"
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text("module counter {}\n", encoding="utf-8")
        return self._completed(cmd)

    def _handle_check(
        self,
        cmd: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> _FakeCompletedProcess:
        cache_dir = Path(env["SMOLQUINT_CACHE_DIR"])
        has_quint = any(cache_dir.rglob("quint"))
        offline = env.get("HTTP_PROXY") == "http://127.0.0.1:1"
        if not has_quint:
            if offline:
                return self._completed(cmd, returncode=1, stderr="offline cache miss\n")
            for rel in ("tools/quint/quint", "tools/evaluator/quint_evaluator"):
                target = cache_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("#!/bin/sh\n", encoding="utf-8")
        counter_text = (cwd / "specs" / "counter.qnt").read_text(encoding="utf-8")
        if "brokenTest" in counter_text:
            return self._completed(
                cmd,
                returncode=1,
                stdout="PASS specs/counter.qnt\n",
                stderr="FAIL test specs/counter.qnt\nFAIL brokenTest\n",
            )
        config_text = (cwd / "smolquint.toml").read_text(encoding="utf-8")
        if "type_err.qnt" in config_text:
            return self._completed(
                cmd,
                returncode=1,
                stdout="PASS specs/counter.qnt\n",
                stderr="FAIL specs/type_err.qnt\n",
            )
        return self._completed(
            cmd,
            stdout="PASS specs/counter.qnt\nPASS test specs/counter.qnt (1 passed)\n",
        )

    def _handle_quint(
        self,
        cmd: list[str],
        quint_args: list[str],
    ) -> _FakeCompletedProcess:
        if quint_args == ["--version"]:
            return self._completed(cmd, stdout="0.35.0\n")
        if quint_args[0] == "test":
            return self._completed(cmd, stdout="ok incrementTest\n")
        if quint_args[0] == "typecheck":
            return self._completed(cmd, returncode=1, stderr="type error\n")
        msg = f"unexpected quint passthrough args: {quint_args!r}"
        raise AssertionError(msg)

    def _handle_verify_split_or_join(
        self,
        cmd: list[str],
        verify_args: list[str],
    ) -> _FakeCompletedProcess | None:
        if verify_args and verify_args[0] == "join":
            receipts = verify_args[1:]
            self.verify_join_calls.append(len(receipts))
            expected_two_receipts = 2
            if len(receipts) == expected_two_receipts:
                return self._completed(
                    cmd,
                    stdout=(
                        "Joined 2 receipt(s), 4/4 check(s): 4 held, 0 violated, "
                        "0 tool error(s), 0 join error(s).\n"
                    ),
                )
            return self._completed(
                cmd,
                returncode=3,
                stderr="JOIN_ERROR Missing receipt(s) for part(s): 2/2.\n",
            )
        if "--part" in verify_args:
            part_label = verify_args[verify_args.index("--part") + 1]
            receipt_out = Path(verify_args[verify_args.index("--receipt") + 1])
            receipt_out.parent.mkdir(parents=True, exist_ok=True)
            receipt_out.write_text(json.dumps({"part": part_label}), encoding="utf-8")
            self.verify_split_parts.append(part_label)
            return self._completed(cmd, stdout=f"Verified part {part_label}\n")
        return None

    def _handle_verify(
        self,
        cmd: list[str],
        verify_args: list[str],
        cwd: Path,
        env: dict[str, str],
    ) -> _FakeCompletedProcess:
        split_result = self._handle_verify_split_or_join(cmd, verify_args)
        if split_result is not None:
            return split_result

        cache_dir = Path(env["SMOLQUINT_CACHE_DIR"])
        offline = env.get("HTTP_PROXY") == "http://127.0.0.1:1"
        has_apalache = (
            any((cache_dir / "tools" / "apalache").rglob("apalache-mc"))
            if (cache_dir / "tools" / "apalache").is_dir()
            else False
        )
        if not has_apalache:
            if offline:
                return self._completed(cmd, returncode=3, stderr="offline verify cache miss\n")
            for rel in ("tools/jre/bin/java", "tools/apalache/bin/apalache-mc"):
                target = cache_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("#!/bin/sh\n", encoding="utf-8")

        parsed = tomllib.loads((cwd / "smolquint.toml").read_text(encoding="utf-8"))
        instances = parsed["verify"]["instances"]
        self.verify_configs.append(instances)
        names = tuple(str(item["name"]) for item in instances)
        if any("canary" not in item for item in instances):
            # Real `verify` rejects an instance without its required canary as a config error.
            return self._completed(cmd, returncode=3, stderr="Error: `canary` is required\n")

        if len(names) == 1 and names[0] in self.verify_overrides:
            rc, out, err = self.verify_overrides[names[0]]
            return self._completed(cmd, returncode=rc, stdout=out, stderr=err)

        mutant_names = tuple(str(item["name"]) for item in parsed["verify"].get("mutants", []))
        self.verify_mutant_names.extend(mutant_names)
        mutant_responses: dict[tuple[str, ...], tuple[int, str, str]] = {
            ("exceed_bound",): (
                0,
                (
                    "HELD instance:counter_holds\n"
                    "HELD canary:counter_holds:canary_reaches_one\n"
                    "HELD mutant:counter_holds:exceed_bound\n"
                ),
                "",
            ),
            ("surviving_wrong_property",): (
                1,
                ("HELD instance:counter_holds\nHELD canary:counter_holds:canary_reaches_one\n"),
                (
                    "VIOLATED mutant:counter_holds:surviving_wrong_property: "
                    "mutant survived: property 'non_negative' was not violated\n"
                ),
            ),
        }
        if mutant_names:
            rc, out, err = mutant_responses[mutant_names]
            return self._completed(cmd, returncode=rc, stdout=out, stderr=err)

        responses: dict[tuple[str, ...], tuple[int, str, str]] = {
            ("counter_holds", "counter_violated"): (
                1,
                (
                    "HELD instance:counter_holds\n"
                    "HELD canary:counter_holds:canary_reaches_one\n"
                    "HELD witness:counter_holds:reached_cap\n"
                    "HELD canary:counter_violated:canary_reaches_one\n"
                ),
                (
                    "VIOLATED instance:counter_violated: found a counterexample\n"
                    "4 held, 1 violated, 0 tool error(s)\n"
                ),
            ),
            ("counter_holds",): (
                0,
                (
                    "HELD instance:counter_holds\n"
                    "HELD canary:counter_holds:canary_reaches_one\n"
                    "HELD witness:counter_holds:reached_cap\n"
                ),
                "",
            ),
            ("counter_non_negative",): (
                0,
                (
                    "HELD instance:counter_non_negative\n"
                    "HELD canary:counter_non_negative:canary_counter_moves\n"
                    "HELD witness:counter_non_negative:reached_three\n"
                ),
                "",
            ),
            ("vacuous_counter",): (
                1,
                "",
                (
                    "VIOLATED canary:vacuous_counter:canary_reaches_one: "
                    "canary 'canary_reaches_one' held instead of failing\n"
                    "SKIPPED instance:vacuous_counter\n"
                ),
            ),
            ("deadlock_counter",): (
                1,
                "",
                (
                    "VIOLATED canary:deadlock_counter:canary_reaches_one: "
                    "canary 'canary_reaches_one' reached a deadlock instead of a counterexample\n"
                ),
            ),
            ("counter_unreachable_witness",): (
                1,
                (
                    "HELD instance:counter_unreachable_witness\n"
                    "HELD canary:counter_unreachable_witness:canary_reaches_one\n"
                    "HELD witness:counter_unreachable_witness:reached_cap\n"
                ),
                (
                    "VIOLATED witness:counter_unreachable_witness:unreachable_ten: "
                    "witness 'unreachable_ten' was not observed\n"
                ),
            ),
            ("counter_bad_cw",): (
                3,
                "",
                (
                    "TOOL_ERROR canary:counter_bad_cw:no_such_canary\n"
                    "TOOL_ERROR witness:counter_bad_cw:no_such_witness\n"
                ),
            ),
            ("counter_missing_inv",): (
                3,
                "",
                "TOOL_ERROR instance:counter_missing_inv\n",
            ),
        }
        rc, out, err = responses[names]
        return self._completed(cmd, returncode=rc, stdout=out, stderr=err)


def _patch_live_smoke_runner(
    monkeypatch: pytest.MonkeyPatch,
    runner: _FakeLiveSmokeRunner,
) -> ModuleType:
    """Load `live_smoke` and replace its subprocess/binary lookup hooks with `runner`."""
    mod = _load_live_smoke_module()
    monkeypatch.setattr(mod, "_smolquint_bin", lambda: "/fake/smolquint")
    monkeypatch.setattr(mod, "_tool_bin", lambda name: f"/fake/{name}")
    monkeypatch.setattr(mod.subprocess, "run", runner)
    return mod


def test_live_smoke_main_runs_vacuous_canary_and_unreachable_witness_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Driving `live_smoke.main([])` executes vacuous canary and unreachable witness checks."""
    runner = _FakeLiveSmokeRunner()
    mod = _patch_live_smoke_runner(monkeypatch, runner)

    assert mod.main([]) == 0

    by_name: dict[str, dict[str, object]] = {
        str(inst["name"]): inst for batch in runner.verify_configs for inst in batch
    }
    assert "vacuous_counter" in by_name
    assert by_name["vacuous_counter"]["step"] == "stutter_step"
    assert by_name["vacuous_counter"]["canary"] == "canary_reaches_one"

    assert "deadlock_counter" in by_name
    assert by_name["deadlock_counter"]["init"] == "deadlock_init"

    assert "counter_unreachable_witness" in by_name
    assert by_name["counter_unreachable_witness"]["witnesses"] == [
        "reached_cap",
        "unreachable_ten",
    ]

    assert "counter_bad_cw" in by_name
    assert by_name["counter_bad_cw"]["canary"] == "no_such_canary"
    assert by_name["counter_bad_cw"]["witnesses"] == ["no_such_witness"]

    # Ticket 09's mutant smoke cases run through the same driver after the merge.
    assert runner.verify_mutant_names == ["exceed_bound", "surviving_wrong_property"]
    assert runner.verify_split_parts == ["1/2", "2/2"]
    assert runner.verify_join_calls == [2, 1]


@pytest.mark.parametrize(
    ("instance_name", "wrong_result", "expected_error"),
    [
        (
            "vacuous_counter",
            (0, "HELD instance:vacuous_counter\n", ""),
            "vacuous canary check failed",
        ),
        (
            "vacuous_counter",
            (1, "HELD instance:vacuous_counter\n", "VIOLATED instance:vacuous_counter\n"),
            "vacuous canary check failed",
        ),
        (
            "deadlock_counter",
            (0, "HELD instance:deadlock_counter\n", ""),
            "deadlock canary check failed",
        ),
        (
            "counter_unreachable_witness",
            (
                0,
                (
                    "HELD instance:counter_unreachable_witness\n"
                    "HELD canary:counter_unreachable_witness:canary_reaches_one\n"
                    "HELD witness:counter_unreachable_witness:reached_cap\n"
                    "HELD witness:counter_unreachable_witness:unreachable_ten\n"
                ),
                "",
            ),
            "unreachable witness check failed",
        ),
        (
            "counter_bad_cw",
            (1, "", "VIOLATED canary:counter_bad_cw:no_such_canary\n"),
            "canary/witness tool-error check expected exit 3",
        ),
    ],
)
def test_live_smoke_main_fails_on_wrong_canary_or_witness_outcome(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    instance_name: str,
    wrong_result: tuple[int, str, str],
    expected_error: str,
) -> None:
    """`live_smoke.main([])` returns 1 when a canary or witness smoke case returns wrong output."""
    runner = _FakeLiveSmokeRunner(verify_overrides={instance_name: wrong_result})
    mod = _patch_live_smoke_runner(monkeypatch, runner)

    assert mod.main([]) == 1
    captured = capsys.readouterr()
    assert expected_error in captured.err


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
