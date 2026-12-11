# Copyright 2026 Steven Cutting
"""AST gate enforcing smolquint's AnyIO structured-concurrency rules (decision 0024)."""

import argparse
import ast
import importlib.util
import math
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
POSITIONAL_TIMEOUT_SCOPE_CALLS = frozenset(
    {
        "anyio.move_on_after",
        "anyio.move_on_at",
        "anyio.fail_after",
        "anyio.fail_at",
    }
)
CANCEL_SCOPE_CALLS = frozenset({"anyio.CancelScope", *POSITIONAL_TIMEOUT_SCOPE_CALLS})
RESTRICTED_CALLABLE_VALUES = frozenset({*TASK_GROUP_CALLS, *CANCEL_SCOPE_CALLS})
TIMEOUT_KW_BY_CALL: dict[str, str] = {
    "anyio.CancelScope": "deadline",
    "anyio.move_on_after": "delay",
    "anyio.fail_after": "delay",
    "anyio.move_on_at": "deadline",
    "anyio.fail_at": "deadline",
}
MUTATED_SCOPE_ATTRS = frozenset({"shield", "deadline"})
FORBIDDEN_THREAD_KWS = frozenset({"abandon_on_cancel", "cancellable"})
NON_FINITE_FLOAT_STRINGS = frozenset(
    {"inf", "+inf", "-inf", "infinity", "+infinity", "-infinity", "nan"}
)
SHIELD_POSITIONAL_INDEX = 2

_FALLBACK_ANYIO_MODULES = frozenset(
    {
        "anyio",
        "anyio.abc",
        "anyio.from_thread",
        "anyio.functools",
        "anyio.itertools",
        "anyio.lowlevel",
        "anyio.pytest_plugin",
        "anyio.streams",
        "anyio.to_interpreter",
        "anyio.to_process",
        "anyio.to_thread",
    }
)


def _discover_anyio_modules() -> frozenset[str]:
    """Return dotted names of the installed `anyio` package and all of its submodules."""
    spec = importlib.util.find_spec("anyio")
    if spec is None or spec.origin is None:
        return _FALLBACK_ANYIO_MODULES
    root = Path(spec.origin).parent
    modules = {"anyio"}
    for py_file in root.rglob("*.py"):
        rel = py_file.relative_to(root).with_suffix("")
        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
        if parts:
            modules.add("anyio." + ".".join(parts))
    return frozenset(modules)


ANYIO_MODULE_NAMES = _discover_anyio_modules()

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


def _is_module_or_child(name: str, root_module: str) -> bool:
    """Return True if `name` equals `root_module` or is a submodule of it."""
    return name == root_module or name.startswith(f"{root_module}.")


def _is_false_constant(expr: ast.expr) -> bool:
    """Return True only when `expr` is the literal boolean `False`."""
    return isinstance(expr, ast.Constant) and expr.value is False


def _is_none_constant(expr: ast.expr) -> bool:
    """Return True only when `expr` is the literal `None`."""
    return isinstance(expr, ast.Constant) and expr.value is None


def _has_star_or_kw_expansion(call: ast.Call) -> bool:
    """Return True if `call` uses `*args` or `**mapping` unpacking."""
    return any(isinstance(arg, ast.Starred) for arg in call.args) or any(
        kw.arg is None for kw in call.keywords
    )


def _keyword_value(call: ast.Call, name: str) -> ast.expr | None:
    """Return the last expression passed for keyword `name`, or `None` if absent."""
    found: ast.expr | None = None
    for kw in call.keywords:
        if kw.arg == name:
            found = kw.value
    return found


def _bind_scope_args(call: ast.Call, call_name: str) -> tuple[ast.expr | None, ast.expr | None]:
    """Bind `(limit_expr, shield_expr)` for a cancel-scope constructor call."""
    limit_kw = TIMEOUT_KW_BY_CALL[call_name]
    if call_name == "anyio.CancelScope":
        return _keyword_value(call, limit_kw), _keyword_value(call, "shield")

    limit_expr = call.args[0] if call.args else _keyword_value(call, limit_kw)
    shield_expr = (
        call.args[1]
        if len(call.args) >= SHIELD_POSITIONAL_INDEX
        else _keyword_value(call, "shield")
    )
    return limit_expr, shield_expr


def _collect_param_names(args: ast.arguments) -> list[str]:
    """Return every parameter identifier bound by a function or lambda signature."""
    names = [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
    if args.vararg is not None:
        names.append(args.vararg.arg)
    if args.kwarg is not None:
        names.append(args.kwarg.arg)
    return names


def _mark_subtree(node: ast.AST | None, target_set: set[int]) -> None:
    """Record AST node IDs for `node` and all of its descendants."""
    if node is None:
        return
    for child in ast.walk(node):
        target_set.add(id(child))


def _is_type_checking_guard(test: ast.expr) -> bool:
    """Return True when an `if` condition is `TYPE_CHECKING` or `<mod>.TYPE_CHECKING`."""
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _collect_annotation_node_ids(tree: ast.AST) -> frozenset[int]:
    """Collect AST node IDs belonging to type annotations or `if TYPE_CHECKING:` blocks."""
    ids: set[int] = set()
    type_alias_cls = getattr(ast, "TypeAlias", None)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _mark_subtree(node.returns, ids)
        elif isinstance(node, (ast.arg, ast.AnnAssign)):
            _mark_subtree(node.annotation, ids)
        elif type_alias_cls is not None and isinstance(node, type_alias_cls):
            _mark_subtree(node.value, ids)
        elif isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in node.body:
                _mark_subtree(stmt, ids)
    return frozenset(ids)


def _bind_import_in_scope(node: ast.Import | ast.ImportFrom, scope: dict[str, str | None]) -> None:
    """Record bindings created by an `import` or `from ... import` node in `scope`."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.asname is not None:
                scope[alias.asname] = alias.name
            else:
                top = alias.name.partition(".")[0]
                scope[top] = top
    elif node.level == 0 and node.module is not None:
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            scope[local] = f"{node.module}.{alias.name}"


def _collect_module_level_imports(tree: ast.Module) -> dict[str, str | None]:
    """Pre-collect module-scope imports without descending into functions or classes."""
    scope: dict[str, str | None] = {}

    def _scan_stmts(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                _bind_import_in_scope(stmt, scope)
            elif isinstance(stmt, (ast.If, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor)):
                _scan_stmts(stmt.body)
                _scan_stmts(getattr(stmt, "orelse", []))
            elif isinstance(stmt, ast.Try):
                _scan_stmts(stmt.body)
                for handler in stmt.handlers:
                    _scan_stmts(handler.body)
                _scan_stmts(stmt.orelse)
                _scan_stmts(stmt.finalbody)

    _scan_stmts(tree.body)
    return scope


def _rel_posix(path: Path, root: Path) -> str:
    """Return a repository-relative POSIX path when inside `root`, else `path.as_posix()`."""
    resolved_path = path.resolve()
    resolved_root = root.resolve()
    if resolved_path.is_relative_to(resolved_root):
        return resolved_path.relative_to(resolved_root).as_posix()
    return path.as_posix()


class _ConcurrencyVisitor(ast.NodeVisitor):
    """Lexical-scope-aware AST checker for decision 0024 structured-concurrency rules."""

    def __init__(self, tree: ast.Module, rel_path: str) -> None:
        self._rel_path = rel_path
        self._allow_anyio_run = rel_path == ALLOWED_RUN_PATH
        self._scopes: list[dict[str, str | None]] = [_collect_module_level_imports(tree)]
        self._annotation_ids = _collect_annotation_node_ids(tree)
        self._all_call_func_ids = frozenset(
            id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)
        )
        self._valid_async_with_calls = frozenset(
            id(item.context_expr)
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncWith)
            for item in node.items
            if isinstance(item.context_expr, ast.Call)
        )
        self._valid_with_calls: dict[int, tuple[ast.With, int]] = {
            id(item.context_expr): (node, idx)
            for node in ast.walk(tree)
            if isinstance(node, ast.With)
            for idx, item in enumerate(node.items)
            if isinstance(item.context_expr, ast.Call)
        }
        self._cli_run_count = 0
        self._live_cli_run_count = 0
        self._dead_branch_depth = 0
        self.violations: list[Violation] = []

    def _add(self, node: ast.AST, code: str, message: str) -> None:
        lineno = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0) + 1
        self.violations.append(Violation(self._rel_path, lineno, col, code, message))

    def _lookup(self, name: str) -> str | None:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name]
        return None

    def _is_shadowed_builtin(self, name: str) -> bool:
        for scope in reversed(self._scopes):
            if name in scope:
                return scope[name] != f"builtins.{name}"
        return False

    def _resolve_expr(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.Attribute):
            prefix = self._resolve_expr(node.value)
            if prefix is not None:
                return f"{prefix}.{node.attr}"
        return None

    def _is_unbounded_limit(self, expr: ast.expr | None) -> bool:
        if expr is None or _is_none_constant(expr):
            return True
        if isinstance(expr, ast.Constant) and isinstance(expr.value, float):
            return not math.isfinite(expr.value)
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
            return self._is_unbounded_limit(expr.operand)
        if self._resolve_expr(expr) in {"math.inf", "math.nan"}:
            return True
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "float"
            and not self._is_shadowed_builtin("float")
            and len(expr.args) == 1
            and isinstance(expr.args[0], ast.Constant)
            and isinstance(expr.args[0].value, str)
            and expr.args[0].value.strip().lower() in NON_FINITE_FLOAT_STRINGS
        )

    def _with_item_is_finite_scope(self, item: ast.withitem) -> bool:
        if not isinstance(item.context_expr, ast.Call):
            return False
        call = item.context_expr
        if _has_star_or_kw_expansion(call):
            return False
        call_name = self._resolve_expr(call.func)
        if call_name not in CANCEL_SCOPE_CALLS:
            return False
        limit_expr, _shield_expr = _bind_scope_args(call, call_name)
        return not self._is_unbounded_limit(limit_expr)

    def _shield_is_bounded_in_with(self, node: ast.With, shield_index: int) -> bool:
        for inner_item in node.items[shield_index + 1 :]:
            if self._with_item_is_finite_scope(inner_item):
                return True
        if len(node.body) == 1 and isinstance(node.body[0], ast.With):
            return any(self._with_item_is_finite_scope(item) for item in node.body[0].items)
        return False

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        func_scope: dict[str, str | None] = dict.fromkeys(_collect_param_names(node.args), None)
        self._scopes.append(func_scope)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        lambda_scope: dict[str, str | None] = dict.fromkeys(_collect_param_names(node.args), None)
        self._scopes.append(lambda_scope)
        try:
            self.visit(node.body)
        finally:
            self._scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self._scopes.append({})
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scopes.pop()

    def visit_Import(self, node: ast.Import) -> None:
        _bind_import_in_scope(node, self._scopes[-1])
        for alias in node.names:
            if _is_module_or_child(alias.name, "anyio.from_thread"):
                self._add(
                    node, "SC002", "importing `anyio.from_thread` is forbidden (decision 0024)"
                )
            elif _is_module_or_child(alias.name, "anyio.lowlevel"):
                self._add(node, "SC003", "importing `anyio.lowlevel` is forbidden (decision 0024)")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        _bind_import_in_scope(node, self._scopes[-1])
        if node.level != 0 or node.module is None:
            return
        module = node.module
        if _is_module_or_child(module, "anyio.from_thread"):
            self._add(
                node, "SC002", "importing from `anyio.from_thread` is forbidden (decision 0024)"
            )
            return
        if _is_module_or_child(module, "anyio.lowlevel"):
            self._add(
                node, "SC003", "importing from `anyio.lowlevel` is forbidden (decision 0024)"
            )
            return
        if module == "anyio":
            self._check_from_anyio_names(node)

    def _check_from_anyio_names(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == "from_thread":
                self._add(
                    node, "SC002", "importing `anyio.from_thread` is forbidden (decision 0024)"
                )
            elif alias.name == "lowlevel":
                self._add(node, "SC003", "importing `anyio.lowlevel` is forbidden (decision 0024)")
            elif alias.name == "run" and not self._allow_anyio_run:
                self._add(
                    node,
                    "SC006",
                    f"`anyio.run` is allowed only in {ALLOWED_RUN_PATH} (decision 0024)",
                )

    def _check_value_reference(self, node: ast.Name | ast.Attribute) -> None:
        if id(node) in self._annotation_ids or id(node) in self._all_call_func_ids:
            return
        if not isinstance(node.ctx, ast.Load):
            return
        resolved = self._resolve_expr(node)
        if resolved is None:
            return
        if resolved == "anyio.run":
            self._add(
                node,
                "SC006",
                "`anyio.run` must not be referenced as a value; call it directly "
                f"once in {ALLOWED_RUN_PATH} (decision 0024)",
            )
        elif resolved == "anyio.to_thread.run_sync":
            self._add(
                node,
                "SC001",
                "`anyio.to_thread.run_sync` must be called directly with an explicit "
                "`limiter=`, not referenced as a value (decision 0024)",
            )
        elif resolved in RESTRICTED_CALLABLE_VALUES:
            self._add(
                node,
                "SC004",
                f"`{resolved}` must be called directly inside `with`/`async with`, "
                "not referenced as a value (decision 0024)",
            )

    def visit_Name(self, node: ast.Name) -> None:
        self._check_value_reference(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Store) and node.attr in MUTATED_SCOPE_ATTRS:
            self._add(
                node,
                "SC005",
                f"mutating `.{node.attr}` after construction is forbidden; "
                "pass shield and deadline at scope construction (decision 0024)",
            )
        resolved = self._resolve_expr(node)
        if resolved == "anyio.from_thread":
            self._add(node, "SC002", "using `anyio.from_thread` is forbidden (decision 0024)")
        elif resolved == "anyio.lowlevel":
            self._add(node, "SC003", "using `anyio.lowlevel` is forbidden (decision 0024)")
        self._check_value_reference(node)
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        if _is_type_checking_guard(node.test) or _is_false_constant(node.test):
            self._dead_branch_depth += 1
            try:
                for stmt in node.body:
                    self.visit(stmt)
            finally:
                self._dead_branch_depth -= 1
        else:
            for stmt in node.body:
                self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def _check_anyio_run_call(self, node: ast.Call) -> None:
        if not self._allow_anyio_run:
            self._add(
                node,
                "SC006",
                f"`anyio.run` is allowed only in {ALLOWED_RUN_PATH} (decision 0024)",
            )
            return
        self._cli_run_count += 1
        if self._dead_branch_depth == 0:
            self._live_cli_run_count += 1
        if self._cli_run_count > 1:
            self._add(
                node,
                "SC006",
                f"{ALLOWED_RUN_PATH} must contain exactly one `anyio.run` call (decision 0024)",
            )
        if any(kw.arg is None for kw in node.keywords):
            self._add(
                node,
                "SC006",
                "`**mapping` expansion is forbidden on `anyio.run`; "
                'pass literal `backend="asyncio"` (decision 0024)',
            )
            return
        backend_expr = _keyword_value(node, "backend")
        if not (isinstance(backend_expr, ast.Constant) and backend_expr.value == "asyncio"):
            self._add(
                node,
                "SC006",
                '`anyio.run` in cli.py must pass literal `backend="asyncio"` (decision 0024)',
            )

    def _check_to_thread_run_sync(self, node: ast.Call) -> None:
        for kw in node.keywords:
            if kw.arg in FORBIDDEN_THREAD_KWS and not _is_false_constant(kw.value):
                self._add(
                    node,
                    "SC001",
                    f"`{kw.arg}` must not be True or non-False on `anyio.to_thread.run_sync` "
                    "(decision 0024)",
                )
        if any(kw.arg is None for kw in node.keywords):
            self._add(
                node,
                "SC001",
                "`**mapping` expansion is forbidden on `anyio.to_thread.run_sync` "
                "(could carry `abandon_on_cancel`/`cancellable` or omit `limiter`, decision 0024)",
            )
        limiter_expr = _keyword_value(node, "limiter")
        if limiter_expr is None or _is_none_constant(limiter_expr):
            self._add(
                node,
                "SC007",
                "`anyio.to_thread.run_sync` requires an explicit non-None `limiter=` "
                "(decision 0024)",
            )

    def _check_cancel_scope_call(self, node: ast.Call, call_name: str) -> None:
        with_loc = self._valid_with_calls.get(id(node))
        if with_loc is None:
            self._add(
                node,
                "SC004",
                f"`{call_name}` must be entered directly via `with` (decision 0024)",
            )
        if _has_star_or_kw_expansion(node):
            self._add(
                node,
                "SC005",
                f"`*args`/`**mapping` expansion is forbidden on `{call_name}` (decision 0024)",
            )
            return
        limit_expr, shield_expr = _bind_scope_args(node, call_name)
        shield_enabled = shield_expr is not None and not _is_false_constant(shield_expr)
        if shield_enabled and self._is_unbounded_limit(limit_expr):
            bounded = with_loc is not None and self._shield_is_bounded_in_with(
                with_loc[0], with_loc[1]
            )
            if not bounded:
                self._add(
                    node,
                    "SC005",
                    "`shield=True` requires a finite time limit on the same scope "
                    "or an inner deadline scope covering the entire body (decision 0024)",
                )

    def _check_getattr_on_anyio(self, node: ast.Call) -> None:
        is_getattr = (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and not self._is_shadowed_builtin("getattr")
        ) or self._resolve_expr(node.func) == "builtins.getattr"
        if not is_getattr or not node.args:
            return
        target_name = self._resolve_expr(node.args[0])
        if target_name in ANYIO_MODULE_NAMES:
            self._add(
                node,
                "SC008",
                f"`getattr()` on `{target_name}` is forbidden (decision 0024)",
            )

    def visit_Call(self, node: ast.Call) -> None:
        self._check_getattr_on_anyio(node)

        call_name = self._resolve_expr(node.func)
        if call_name == "anyio.run":
            self._check_anyio_run_call(node)
        elif call_name == "anyio.to_thread.run_sync":
            self._check_to_thread_run_sync(node)
        elif call_name in TASK_GROUP_CALLS and id(node) not in self._valid_async_with_calls:
            self._add(
                node,
                "SC004",
                f"`{call_name}` must be entered directly via `async with` (decision 0024)",
            )
        elif call_name in CANCEL_SCOPE_CALLS:
            self._check_cancel_scope_call(node, call_name)

        self.generic_visit(node)

    def visit_Module(self, node: ast.Module) -> None:
        self.generic_visit(node)
        if self._allow_anyio_run and self._live_cli_run_count == 0:
            self._add(
                node,
                "SC006",
                f"{ALLOWED_RUN_PATH} must contain exactly one `anyio.run` call (decision 0024)",
            )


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

    visitor = _ConcurrencyVisitor(tree, rel_path)
    visitor.visit(tree)

    allowed_codes = effective_allowlist.get(rel_path, frozenset())
    filtered = [v for v in visitor.violations if v.code not in allowed_codes]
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
    is_full_scan = not args.paths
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

    if is_full_scan and not (root / ALLOWED_RUN_PATH).is_file():
        violations.append(
            Violation(
                ALLOWED_RUN_PATH,
                1,
                1,
                "SC006",
                f"{ALLOWED_RUN_PATH} is missing; it must exist and contain exactly one "
                "`anyio.run` call (decision 0024)",
            )
        )

    if violations:
        for violation in violations:
            sys.stderr.write(f"{violation.format()}\n")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
