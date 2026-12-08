"""Static allowlist check for drafted screening strategy source files.

Threat model: this is a fail-closed static guard against accidental file I/O,
URL access, and a few common Python introspection escapes in LLM-drafted
SignalEngine code. It is not a sandbox and does not isolate the process. A
human still reviews every strategy before and after screening runs.
"""

from __future__ import annotations

import ast

_ALLOWED_ROOTS = frozenset(
    {"numpy", "pandas", "math", "typing", "__future__", "dataclasses"}
)
_FORBIDDEN_CALL_NAMES = frozenset(
    {
        "open",
        "eval",
        "exec",
        "compile",
        "__import__",
        "input",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
    }
)
_FORBIDDEN_ATTR_NAMES = frozenset(
    {
        "io",
        "system",
        "popen",
        # NumPy file / URL I/O and packaging hooks.
        "load",
        "save",
        "savez",
        "savez_compressed",
        "loadtxt",
        "savetxt",
        "genfromtxt",
        "fromfile",
        "tofile",
        "fromregex",
        "memmap",
        "DataSource",
        "lib",
    }
)
_FORBIDDEN_IMPORT_NAMES = frozenset({"io", "system", "popen"}) | _FORBIDDEN_ATTR_NAMES
_ALLOWED_TO_ATTRS = frozenset(
    {
        "to_numpy",
        "to_list",
        "to_dict",
        "to_frame",
        "to_datetime",
        "to_timedelta",
        "to_numeric",
        "to_period",
        "to_timestamp",
        "to_pydatetime",
    }
)
_ALLOWED_DUNDER_NAMES = frozenset({"__init__", "__name__"})


def _module_root(name: str) -> str:
    return name.split(".", 1)[0]


def _is_dunder(name: str) -> bool:
    return len(name) >= 4 and name.startswith("__") and name.endswith("__")


def _is_allowed_module(name: str) -> bool:
    """Return True when a dotted import path is on the allowlist."""
    if not name:
        return False
    root = _module_root(name)
    if root not in _ALLOWED_ROOTS:
        return False
    if root in {"math", "typing", "__future__", "dataclasses"}:
        return name == root
    if root == "numpy":
        # Block numpy.lib* (file/URL helpers live under this package tree).
        if name == "numpy.lib" or name.startswith("numpy.lib."):
            return False
        return True
    # pandas: allow the package and non-io submodules only.
    if name == "pandas":
        return True
    if name == "pandas.io" or name.startswith("pandas.io."):
        return False
    return name.startswith("pandas.")


def _forbidden_imported_name(alias: ast.alias) -> str | None:
    raw = alias.name
    if raw == "*":
        return "*"
    base = raw.split(".", 1)[0]
    if base in _FORBIDDEN_IMPORT_NAMES:
        return base
    if base.startswith("read_"):
        return base
    if base.startswith("to_") and base not in _ALLOWED_TO_ATTRS:
        return base
    if _is_dunder(base) and base not in _ALLOWED_DUNDER_NAMES:
        return base
    return None


def _check_imports(tree: ast.AST) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_module(alias.name):
                    violations.append(f"disallowed import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                violations.append("disallowed relative import")
                continue
            module = node.module or ""
            if not _is_allowed_module(module):
                violations.append(f"disallowed import from: {module or '.'}")
                continue
            for alias in node.names:
                bad = _forbidden_imported_name(alias)
                if bad is not None:
                    violations.append(f"disallowed imported name: {bad}")
    return violations


def _check_strings(tree: ast.AST) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "://" in node.value:
                violations.append('string literal contains "://"')
    return violations


def _check_calls_attrs_and_names(tree: ast.AST) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _FORBIDDEN_CALL_NAMES:
                violations.append(f"disallowed call: {node.func.id}()")
        if isinstance(node, ast.Attribute):
            attr = node.attr
            if _is_dunder(attr) and attr not in _ALLOWED_DUNDER_NAMES:
                violations.append(f"disallowed dunder attribute: .{attr}")
            elif attr.startswith("read_"):
                violations.append(f"disallowed attribute: .{attr}")
            elif attr.startswith("to_") and attr not in _ALLOWED_TO_ATTRS:
                violations.append(f"disallowed attribute: .{attr}")
            elif attr in _FORBIDDEN_ATTR_NAMES:
                violations.append(f"disallowed attribute: .{attr}")
        if isinstance(node, ast.Name):
            name = node.id
            if _is_dunder(name) and name not in _ALLOWED_DUNDER_NAMES:
                violations.append(f"disallowed dunder name: {name}")
    return violations


def _has_signal_engine(tree: ast.AST) -> bool:
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if isinstance(node, ast.ClassDef) and node.name == "SignalEngine":
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if child.name == "generate":
                        return True
    return False


class _SourceView:
    """Duck-typed Path view so the engine validator can read an in-memory string.

    Matches the shape used by ``agent/src/tools/paper_trade/strategy_exec.py``
    (``read_text`` + ``str``); the engine's ``_validate_signal_engine_source``
    only needs those.
    """

    def __init__(self, source: str, filename: str = "<strategy>") -> None:
        self._source = source
        self._filename = filename

    def read_text(self, encoding: str = "utf-8") -> str:
        return self._source

    def __str__(self) -> str:
        return self._filename


def _engine_source_violations(source: str) -> list[str]:
    """Run the engine's AST load-time checks; any exception becomes a violation.

    Calls the private upstream ``backtest.runner._validate_signal_engine_source``
    on purpose (single source of the engine's load rules). If upstream renames
    it, the import fails and every strategy is refused.
    """
    # Same import path as paper_trade/strategy_exec.py and research_lab/execution.py.
    # Lab also imports from the engine package elsewhere (e.g. scorecard →
    # backtest.metrics; research/okx_coverage → backtest.loaders.okx).
    try:
        from backtest.runner import _validate_signal_engine_source
    except Exception as exc:  # noqa: BLE001 — fail closed if upstream moves
        return [
            f"engine source check unavailable ({type(exc).__name__}: {exc})"
        ]
    try:
        _validate_signal_engine_source(_SourceView(source))
    except Exception as exc:  # noqa: BLE001 — any exception is a violation
        return [f"engine source check: {type(exc).__name__}: {exc}"]
    return []


def check_strategy_source(source: str) -> list[str]:
    """Return allowlist violations for strategy source. Empty list means OK."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"syntax error: {exc.msg} (line {exc.lineno})"]

    violations: list[str] = []
    violations.extend(_check_imports(tree))
    violations.extend(_check_strings(tree))
    violations.extend(_check_calls_attrs_and_names(tree))
    if not _has_signal_engine(tree):
        violations.append("missing class SignalEngine with method generate")
    # Lab safety checks first; only if they pass, apply the engine load rules.
    if not violations:
        violations.extend(_engine_source_violations(source))
    # Stable, de-duplicated order for tests and logs.
    return list(dict.fromkeys(violations))
