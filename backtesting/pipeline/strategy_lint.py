"""
Static temporal-safety lint for strategy source (complements code_validator + the runtime causality_check).
Flags patterns that look at the future or that are unsafe to execute. Returns a list of issues; severity "error" blocks.
"""
import ast

_BLOCKED_IMPORTS = {"os", "sys", "subprocess", "socket", "requests", "urllib", "http", "ftplib", "shutil", "pathlib", "ctypes", "pickle"}
_BLOCKED_CALLS = {"open", "exec", "eval", "compile", "__import__", "input"}


def lint_strategy_source(code: str) -> list:
    issues = []
    try:
        tree = ast.parse(code)
    except SyntaxError as ex:
        return [{"severity": "error", "line": ex.lineno or 0, "rule": "syntax", "msg": str(ex)}]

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
            if name in ("shift", "diff", "pct_change") and node.args:
                a0 = node.args[0]
                if isinstance(a0, ast.UnaryOp) and isinstance(a0.op, ast.USub) and isinstance(a0.operand, ast.Constant):
                    add("error", node, "future-shift", f".{name}(-n) pulls future bars into bar t")
                if isinstance(a0, ast.Constant) and isinstance(a0.value, (int, float)) and a0.value < 0:
                    add("error", node, "future-shift", f".{name}({a0.value}) pulls future bars into bar t")
            for kw in node.keywords:
                if kw.arg == "center" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    add("error", node, "centered-window", "rolling(center=True) uses future bars")
                if kw.arg == "periods" and isinstance(kw.value, ast.UnaryOp) and isinstance(kw.value.op, ast.USub):
                    add("error", node, "future-shift", f".{name}(periods=-n) pulls future bars into bar t")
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
