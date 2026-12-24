"""
Static temporal-safety lint for strategy source (complements code_validator + the runtime causality_check).
Flags patterns that look at the future or that are unsafe to execute. Returns a list of issues; severity "error" blocks.
"""
import ast
from .code_validator import BLOCKED_NAMES

_BLOCKED_IMPORTS = BLOCKED_NAMES | {"http", "ftplib"}
_BLOCKED_CALLS = {
    "open", "exec", "eval", "compile", "__import__", "input",
    "getattr", "setattr", "delattr", "globals", "locals", "vars", "breakpoint",
}


def _eval_const_num(node: ast.AST, env: dict):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp):
        v = _eval_const_num(node.operand, env)
        if v is None:
            return None
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.UAdd):
            return +v
    if isinstance(node, ast.BinOp):
        lv = _eval_const_num(node.left, env)
        rv = _eval_const_num(node.right, env)
        if lv is None or rv is None:
            return None
        if isinstance(node.op, ast.Add):
            return lv + rv
        if isinstance(node.op, ast.Sub):
            return lv - rv
        if isinstance(node.op, ast.Mult):
            return lv * rv
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    return None


def _collect_const_env(tree: ast.AST) -> dict:
    env = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            val = _eval_const_num(node.value, env)
            if val is not None:
                env[node.targets[0].id] = val
            else:
                env.pop(node.targets[0].id, None)
    return env


def lint_strategy_source(code: str) -> list:
    issues = []
    try:
        tree = ast.parse(code)
    except SyntaxError as ex:
        return [{"severity": "error", "line": ex.lineno or 0, "rule": "syntax", "msg": str(ex)}]

    env = _collect_const_env(tree)

    def add(sev, node, rule, msg):
        issues.append({"severity": sev, "line": getattr(node, "lineno", 0), "rule": rule, "msg": msg})

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in _BLOCKED_IMPORTS:
                    add("error", node, "import", f"import {a.name} is not allowed in strategies")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in _BLOCKED_IMPORTS:
            add("error", node, "import", f"from {node.module} import ... is not allowed in strategies")
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
            if isinstance(fn, ast.Name) and name in _BLOCKED_CALLS:
                add("error", node, "call", f"{name}() is not allowed in strategies")
            if name in ("shift", "diff", "pct_change"):
                arg = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "periods"), None)
                if arg is not None:
                    val = _eval_const_num(arg, env)
                    if val is not None and val < 0:
                        add("error", node, "future-shift", f".{name}({val:g}) pulls future bars into bar t")
                    elif val is None and name == "shift":
                        add("warn", node, "dynamic-shift", ".shift(expr) uses non-constant offset; verify sign >= 0")
            if name == "roll":
                arg = node.args[1] if len(node.args) >= 2 else next((kw.value for kw in node.keywords if kw.arg == "shift"), None)
                if arg is not None:
                    val = _eval_const_num(arg, env)
                    if val is not None and val < 0:
                        add("error", node, "future-shift", f"np.roll(..., {val:g}) pulls future elements backwards")
                    elif val is None:
                        add("error", node, "future-shift", "np.roll(..., expr) uses non-constant shift; use explicit positive constant")
            for kw in node.keywords:
                if kw.arg == "center" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    add("error", node, "centered-window", "rolling(center=True) uses future bars")
                if kw.arg == "method" and isinstance(kw.value, ast.Constant) and kw.value.value in ("bfill", "backfill"):
                    add("error", node, "backfill", "backward fill copies future values backwards")
            if name in ("bfill", "backfill"):
                add("error", node, "backfill", "backward fill copies future values backwards")
            if name == "interpolate":
                add("warn", node, "interpolate", "interpolate() uses both neighbours (future bar); use ffill")
            if name in ("resample",):
                kws = {k.arg for k in node.keywords}
                if not ({"closed", "label"} <= kws):
                    add("warn", node, "htf-resample", "resample() without explicit closed=/label=: verify the higher-timeframe bar is "
                                                      "only used after it has CLOSED (shift by one HTF bar)")
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            st = node.slice.step
            if isinstance(st, ast.UnaryOp) and isinstance(st.op, ast.USub):
                add("warn", node, "reverse-slice", "reversed slice: check it does not mix future into past")
    return issues


def has_blocking_issues(issues: list) -> bool:
    return any(i["severity"] == "error" for i in issues)
