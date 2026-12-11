# Copyright 2026 Steven Cutting
"""AST gate enforcing smolquint's AnyIO structured-concurrency rules (decision 0024)."""

import argparse
import ast
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SCAN_DIRS = ("src", "tests")
ALLOWED_RUN_PATH = "src/smolquint/cli.py"

TASK_GROUP_CALLS = frozenset(
    {
        "anyio.create_task_group",
        "anyio.abc.TaskGroup",
        "anyio.TaskGroup",
    }
)
TIMEOUT_SCOPE_CALLS = frozenset(
    {
        "anyio.move_on_after",
        "anyio.move_on_at",
        "anyio.fail_after",
        "anyio.fail_at",
    }
)
CANCEL_SCOPE_CALLS = frozenset({"anyio.CancelScope", *TIMEOUT_SCOPE_CALLS})
TIMEOUT_KW_BY_CALL: dict[str, str] = {
    "anyio.CancelScope": "deadline",
    "anyio.move_on_after": "delay",
    "anyio.fail_after": "delay",
    "anyio.move_on_at": "deadline",
    "anyio.fail_at": "deadline",
}

# Legacy allowlist mapping repo-relative POSIX paths to allowed rule codes.
# Every entry must be commented with the ticket that removes it; ticket 08
# requires this mapping to be empty.
LEGACY_ALLOWLIST: dict[str, frozenset[str]] = {}


@dataclass(frozen=True)
class Violation:
    """One structured-concurrency gate finding."""

    path: str
    lineno: int
    col: int
    code: str
    message: str

    def format(self) -> str:
        """Render the finding in standard compiler-diagnostic format."""
        return f"{self.path}:{self.lineno}:{self.col}: {self.code} {self.message}"


def _collect_aliases(tree: ast.AST) -> dict[str, str]:
    """Map imported local identifiers to their canonical dotted module/symbol names."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname is not None:
                    aliases[alias.asname] = alias.name
                else:
                    top = alias.name.partition(".")[0]
                    aliases[top] = top
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                aliases[local] = f"{node.module}.{alias.name}"
    return aliases


def _resolve_expr(node: ast.expr, aliases: Mapping[str, str]) -> str | None:
    """Resolve an AST name or attribute chain using module import aliases."""
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Attribute):
        prefix = _resolve_expr(node.value, aliases)
        if prefix is not None:
            return f"{prefix}.{node.attr}"
    return None


def _is_false_constant(expr: ast.expr) -> bool:
    """Return True only when `expr` is the literal boolean `False`."""
    return isinstance(expr, ast.Constant) and expr.value is False


def _is_unbounded_limit(expr: ast.expr, aliases: Mapping[str, str]) -> bool:
    """Return True when a deadline/delay expression statically represents no time limit."""
    if isinstance(expr, ast.Constant) and expr.value is None:
        return True
    if _resolve_expr(expr, aliases) == "math.inf":
        return True
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "float"
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Constant)
        and isinstance(expr.args[0].value, str)
        and expr.args[0].value.strip().lower() in {"inf", "+inf", "infinity", "+infinity"}
    )


def _call_has_shield_enabled(call: ast.Call) -> bool:
    """Return True if a cancel-scope call passes `shield=` with anything other than `False`."""
    return any(kw.arg == "shield" and not _is_false_constant(kw.value) for kw in call.keywords)


def _extract_limit_arg(call: ast.Call, call_name: str) -> ast.expr | None:
    """Return the deadline/delay expression passed to a cancel-scope call, if any."""
    kw_name = TIMEOUT_KW_BY_CALL[call_name]
    for kw in call.keywords:
        if kw.arg == kw_name:
            return kw.value
    if call.args:
        return call.args[0]
    return None


def _call_has_finite_limit(
    call: ast.Call,
    call_name: str,
    aliases: Mapping[str, str],
) -> bool:
    """Return True if a cancel-scope call provides a non-None, non-infinite time limit."""
    limit_expr = _extract_limit_arg(call, call_name)
    if limit_expr is None:
        return False
    return not _is_unbounded_limit(limit_expr, aliases)


def _with_item_is_finite_scope(item: ast.withitem, aliases: Mapping[str, str]) -> bool:
    """Return True when a `with` item creates a finite-limit cancel scope."""
    if not isinstance(item.context_expr, ast.Call):
        return False
    call_name = _resolve_expr(item.context_expr.func, aliases)
    if call_name not in CANCEL_SCOPE_CALLS:
        return False
    return _call_has_finite_limit(item.context_expr, call_name, aliases)


def _shield_is_bounded_in_with(
    node: ast.With,
    shield_index: int,
    aliases: Mapping[str, str],
) -> bool:
    """Return True if a shielded scope in `node.items[shield_index]` has an inner finite limit."""
    # Any later item in the same `with` header enters inside the shielded scope.
    for inner_item in node.items[shield_index + 1 :]:
        if _with_item_is_finite_scope(inner_item, aliases):
            return True

    # Otherwise, the entire body must be a single `with` establishing a finite limit.
    if len(node.body) == 1 and isinstance(node.body[0], ast.With):
        inner_with = node.body[0]
        return any(_with_item_is_finite_scope(item, aliases) for item in inner_with.items)
    return False


def _rel_posix(path: Path, root: Path) -> str:
    """Return a repository-relative POSIX path when inside `root`, else `path.as_posix()`."""
    resolved_path = path.resolve()
    resolved_root = root.resolve()
    if resolved_path.is_relative_to(resolved_root):
        return resolved_path.relative_to(resolved_root).as_posix()
    return path.as_posix()


def _is_module_or_child(name: str, root_module: str) -> bool:
    """Return True if `name` equals `root_module` or is a submodule of it."""
    return name == root_module or name.startswith(f"{root_module}.")


def _check_imports(
    tree: ast.AST,
    rel_path: str,
    *,
    allow_anyio_run: bool,
) -> list[Violation]:
    """Check `import` and `from ... import` statements for forbidden AnyIO modules/symbols."""
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_module_or_child(alias.name, "anyio.from_thread"):
                    violations.append(
                        Violation(
                            rel_path,
                            node.lineno,
                            node.col_offset + 1,
                            "SC002",
                            "importing `anyio.from_thread` is forbidden (decision 0024)",
                        )
                    )
                elif _is_module_or_child(alias.name, "anyio.lowlevel"):
                    violations.append(
                        Violation(
                            rel_path,
                            node.lineno,
                            node.col_offset + 1,
                            "SC003",
                            "importing `anyio.lowlevel` is forbidden (decision 0024)",
                        )
                    )
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            violations.extend(
                _check_import_from(
                    node,
                    node.module,
                    rel_path,
                    allow_anyio_run=allow_anyio_run,
                )
            )
    return violations


def _check_import_from(
    node: ast.ImportFrom,
    module: str,
    rel_path: str,
    *,
    allow_anyio_run: bool,
) -> list[Violation]:
    """Inspect one `from <module> import ...` statement."""
    violations: list[Violation] = []

    if _is_module_or_child(module, "anyio.from_thread"):
        violations.append(
            Violation(
                rel_path,
                node.lineno,
                node.col_offset + 1,
                "SC002",
                "importing from `anyio.from_thread` is forbidden (decision 0024)",
            )
        )
        return violations

    if _is_module_or_child(module, "anyio.lowlevel"):
        violations.append(
            Violation(
                rel_path,
                node.lineno,
                node.col_offset + 1,
                "SC003",
                "importing from `anyio.lowlevel` is forbidden (decision 0024)",
            )
        )
        return violations

    if module == "anyio":
        for alias in node.names:
            if alias.name == "from_thread":
                violations.append(
                    Violation(
                        rel_path,
                        node.lineno,
                        node.col_offset + 1,
                        "SC002",
                        "importing `anyio.from_thread` is forbidden (decision 0024)",
                    )
                )
            elif alias.name == "lowlevel":
                violations.append(
                    Violation(
                        rel_path,
                        node.lineno,
                        node.col_offset + 1,
                        "SC003",
                        "importing `anyio.lowlevel` is forbidden (decision 0024)",
                    )
                )
            elif alias.name == "run" and not allow_anyio_run:
                violations.append(
                    Violation(
                        rel_path,
                        node.lineno,
                        node.col_offset + 1,
                        "SC006",
                        f"`anyio.run` is allowed only in {ALLOWED_RUN_PATH} (decision 0024)",
                    )
                )
    return violations


def _check_attributes_and_assignments(
    tree: ast.AST,
    aliases: Mapping[str, str],
    rel_path: str,
) -> list[Violation]:
    """Flag attribute accesses to `anyio.from_thread`/`anyio.lowlevel` and `.shield = True`."""
    violations: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            resolved = _resolve_expr(node, aliases)
            if resolved == "anyio.from_thread":
                violations.append(
                    Violation(
                        rel_path,
                        node.lineno,
                        node.col_offset + 1,
                        "SC002",
                        "using `anyio.from_thread` is forbidden (decision 0024)",
                    )
                )
            elif resolved == "anyio.lowlevel":
                violations.append(
                    Violation(
                        rel_path,
                        node.lineno,
                        node.col_offset + 1,
                        "SC003",
                        "using `anyio.lowlevel` is forbidden (decision 0024)",
                    )
                )
        elif isinstance(node, ast.Assign) and not _is_false_constant(node.value):
            violations.extend(
                Violation(
                    rel_path,
                    node.lineno,
                    node.col_offset + 1,
                    "SC005",
                    "setting `.shield = True` dynamically is forbidden; "
                    "use a time-bounded shielded scope (decision 0024)",
                )
                for target in node.targets
                if isinstance(target, ast.Attribute) and target.attr == "shield"
            )
    return violations


def _check_cancel_scope_call(
    node: ast.Call,
    call_name: str,
    aliases: Mapping[str, str],
    rel_path: str,
    with_loc: tuple[ast.With, int] | None,
) -> list[Violation]:
    """Validate context-manager ownership and bounded shielding for one cancel-scope call."""
    violations: list[Violation] = []
    if with_loc is None:
        violations.append(
            Violation(
                rel_path,
                node.lineno,
                node.col_offset + 1,
                "SC004",
                f"`{call_name}` must be entered directly via `with` (decision 0024)",
            )
        )
    if _call_has_shield_enabled(node) and not _call_has_finite_limit(node, call_name, aliases):
        bounded = with_loc is not None and _shield_is_bounded_in_with(
            with_loc[0], with_loc[1], aliases
        )
        if not bounded:
            violations.append(
                Violation(
                    rel_path,
                    node.lineno,
                    node.col_offset + 1,
                    "SC005",
                    "`shield=True` requires a finite time limit on the same scope "
                    "or an inner deadline scope covering the entire body (decision 0024)",
                )
            )
    return violations


@dataclass(frozen=True)
class _CallCheckContext:
    """Shared context for validating calls within one parsed module."""

    aliases: Mapping[str, str]
    rel_path: str
    allow_anyio_run: bool
    valid_async_with_calls: frozenset[int]
    valid_with_calls: Mapping[int, tuple[ast.With, int]]


def _check_single_call(node: ast.Call, ctx: _CallCheckContext) -> list[Violation]:
    """Validate one `ast.Call` node against rules SC001, SC004, SC005, and SC006."""
    violations: list[Violation] = [
        Violation(
            ctx.rel_path,
            node.lineno,
            node.col_offset + 1,
            "SC001",
            "`abandon_on_cancel` must not be True or non-False (decision 0024)",
        )
        for kw in node.keywords
        if kw.arg == "abandon_on_cancel" and not _is_false_constant(kw.value)
    ]

    call_name = _resolve_expr(node.func, ctx.aliases)
    if call_name is None:
        return violations

    if call_name == "anyio.run" and not ctx.allow_anyio_run:
        violations.append(
            Violation(
                ctx.rel_path,
                node.lineno,
                node.col_offset + 1,
                "SC006",
                f"`anyio.run` is allowed only in {ALLOWED_RUN_PATH} (decision 0024)",
            )
        )

    if call_name in TASK_GROUP_CALLS and id(node) not in ctx.valid_async_with_calls:
        violations.append(
            Violation(
                ctx.rel_path,
                node.lineno,
                node.col_offset + 1,
                "SC004",
                f"`{call_name}` must be entered directly via `async with` (decision 0024)",
            )
        )

    if call_name in CANCEL_SCOPE_CALLS:
        violations.extend(
            _check_cancel_scope_call(
                node,
                call_name,
                ctx.aliases,
                ctx.rel_path,
                ctx.valid_with_calls.get(id(node)),
            )
        )

    return violations


def _check_calls_and_scopes(
    tree: ast.AST,
    aliases: Mapping[str, str],
    rel_path: str,
    *,
    allow_anyio_run: bool,
) -> list[Violation]:
    """Check calls for `abandon_on_cancel`, bare TaskGroup/CancelScope, shield, and `anyio.run`."""
    ctx = _CallCheckContext(
        aliases=aliases,
        rel_path=rel_path,
        allow_anyio_run=allow_anyio_run,
        valid_async_with_calls=frozenset(
            id(item.context_expr)
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncWith)
            for item in node.items
            if isinstance(item.context_expr, ast.Call)
        ),
        valid_with_calls={
            id(item.context_expr): (node, idx)
            for node in ast.walk(tree)
            if isinstance(node, ast.With)
            for idx, item in enumerate(node.items)
            if isinstance(item.context_expr, ast.Call)
        },
    )

    violations: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            violations.extend(_check_single_call(node, ctx))
    return violations


def check_file(
    path: Path,
    *,
    root: Path,
    allowlist: Mapping[str, frozenset[str]] | None = None,
) -> list[Violation]:
    """Parse one Python source file and return all non-allowlisted concurrency violations."""
    effective_allowlist = LEGACY_ALLOWLIST if allowlist is None else allowlist
    rel_path = _rel_posix(path, root)
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    aliases = _collect_aliases(tree)
    allow_anyio_run = rel_path == ALLOWED_RUN_PATH

    raw_violations = [
        *_check_imports(tree, rel_path, allow_anyio_run=allow_anyio_run),
        *_check_attributes_and_assignments(tree, aliases, rel_path),
        *_check_calls_and_scopes(tree, aliases, rel_path, allow_anyio_run=allow_anyio_run),
    ]

    allowed_codes = effective_allowlist.get(rel_path, frozenset())
    filtered = [v for v in raw_violations if v.code not in allowed_codes]
    filtered.sort(key=lambda v: (v.path, v.lineno, v.col, v.code))
    return filtered


def _iter_python_files(targets: list[Path]) -> list[Path]:
    """Expand files and directories into a sorted list of Python source paths."""
    found: list[Path] = []
    for target in targets:
        if target.is_file():
            found.append(target)
        elif target.is_dir():
            found.extend(sorted(target.rglob("*.py")))
        else:
            msg = f"path does not exist: {target}"
            raise FileNotFoundError(msg)
    return found


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Enforce smolquint AnyIO structured-concurrency rules via AST checks.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root used to resolve relative paths and `src/smolquint/cli.py`.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Files or directories to scan (defaults to `src/` and `tests/` under `--root`).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the structured-concurrency AST gate and exit 0 on clean code or 1 on violations."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    root: Path = args.root.resolve()
    targets: list[Path] = (
        list(args.paths) if args.paths else [root / dirname for dirname in DEFAULT_SCAN_DIRS]
    )

    try:
        files = _iter_python_files(targets)
    except FileNotFoundError as exc:
        sys.stderr.write(f"check_structured_concurrency: {exc}\n")
        return 2

    violations: list[Violation] = []
    for file_path in files:
        try:
            violations.extend(check_file(file_path, root=root))
        except SyntaxError as exc:
            sys.stderr.write(f"{_rel_posix(file_path, root)}:{exc.lineno or 1}: syntax error\n")
            return 1

    if violations:
        for violation in violations:
            sys.stderr.write(f"{violation.format()}\n")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
