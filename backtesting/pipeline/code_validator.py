"""
backtesting/pipeline/code_validator.py
========================================
Layer 1 AST safety gate for user-uploaded Python strategy code.

Rules:
  • Only the imports in ALLOWED_IMPORTS are permitted.
  • Names / calls in BLOCKED_NAMES are forbidden anywhere in the code.
  • The module must contain exactly ONE class that:
      - inherits from "Strategy"
      - has a generate(self, df) method

This runs BEFORE any execution and uses only ast (safe static analysis).
"""
import ast
import textwrap
from typing import NamedTuple

# ── allow-list ────────────────────────────────────────────────────────────────
ALLOWED_IMPORTS: set[str] = {
    "numpy",
    "pandas",
    "math",
    "statistics",
    "datetime",
    "dataclasses",
    "typing",
    "collections",
    "itertools",
    "functools",
    "abc",
    # CRAVE strategy contract
    "backtesting",
    "backtesting.pipeline",
    "backtesting.pipeline.strategies",
}

# ── block-list (import names AND direct name references) ─────────────────────
BLOCKED_NAMES: set[str] = {
    "os", "sys", "subprocess", "socket",
    "urllib", "urllib3", "requests", "httpx", "aiohttp",
    "pathlib", "shutil", "glob",
    "open",          # built-in file open
    "eval", "exec", "compile",
    "ctypes", "cffi",
    "importlib", "__import__",
    "breakpoint", "input",
    "pickle", "shelve", "marshal",
    "pty", "tty", "termios",
    "threading", "multiprocessing", "concurrent",
    "signal", "resource",
    "builtins",
}


class ValidationResult(NamedTuple):
    ok: bool
    class_name: str           # detected strategy class name (empty if none found)
    errors: list[str]
    warnings: list[str]


# ── visitor ───────────────────────────────────────────────────────────────────
class _SafetyVisitor(ast.NodeVisitor):
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.strategy_classes: list[str] = []

    def _root_name(self, node: ast.expr) -> str:
        """Return the top-level dotted name from an import alias or attribute chain."""
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return self._root_name(node.value)
        return ""

    # ── imports ──────────────────────────────────────────────────────────────
    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root in BLOCKED_NAMES:
                self.errors.append(
                    f"Line {node.lineno}: blocked import '{alias.name}'"
                )
            elif root not in {a.split(".")[0] for a in ALLOWED_IMPORTS}:
                self.errors.append(
                    f"Line {node.lineno}: import '{alias.name}' is not in the allowed list"
                )

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        root = module.split(".")[0]
        if root in BLOCKED_NAMES:
            self.errors.append(
                f"Line {node.lineno}: blocked import 'from {module}'"
            )
        elif root not in {a.split(".")[0] for a in ALLOWED_IMPORTS} and root != "":
            self.errors.append(
                f"Line {node.lineno}: import 'from {module}' is not in the allowed list"
            )

    # ── dangerous name references ────────────────────────────────────────────
    def visit_Name(self, node: ast.Name):
        if node.id in BLOCKED_NAMES:
            self.errors.append(
                f"Line {node.lineno}: use of blocked name '{node.id}'"
            )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        # Catch things like os.system, subprocess.run etc.
        root = self._root_name(node)
        if root in BLOCKED_NAMES:
            self.errors.append(
                f"Line {node.lineno}: attribute access on blocked module '{root}'"
            )
        self.generic_visit(node)

    # ── __dunder__ attribute writes ──────────────────────────────────────────
    def visit_Assign(self, node: ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Attribute):
                if target.attr.startswith("__") and target.attr.endswith("__"):
                    self.warnings.append(
                        f"Line {node.lineno}: dunder attribute assignment '{target.attr}' (suspicious)"
                    )
        self.generic_visit(node)

    # ── class detection ──────────────────────────────────────────────────────
    def visit_ClassDef(self, node: ast.ClassDef):
        # Check if it inherits Strategy
        bases = [b.id if isinstance(b, ast.Name) else "" for b in node.bases]
        if "Strategy" in bases:
            # Check for generate(self, df) or generate_with_context(self, df, ctx)
            has_generate = any(
                isinstance(item, ast.FunctionDef) and item.name in ("generate", "generate_with_context")
                for item in node.body
            )
            if has_generate:
                self.strategy_classes.append(node.name)
            else:
                self.warnings.append(
                    f"Class '{node.name}' inherits Strategy but has no generate(self, df) method"
                )
        self.generic_visit(node)


# ── public API ────────────────────────────────────────────────────────────────
def validate_strategy_code(source: str) -> ValidationResult:
    """
    Validate uploaded Python strategy code using AST analysis only (no execution).

    Returns
    -------
    ValidationResult with fields:
        ok          : True if safe and structurally valid
        class_name  : Name of the Strategy subclass found
        errors      : List of blocking issues
        warnings    : List of non-blocking concerns
    """
    source = textwrap.dedent(source)

    # 1. Parse
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return ValidationResult(
            ok=False,
            class_name="",
            errors=[f"SyntaxError line {exc.lineno}: {exc.msg}"],
            warnings=[],
        )

    # 2. Walk
    visitor = _SafetyVisitor()
    visitor.visit(tree)

    # 3. Structural check
    if len(visitor.strategy_classes) == 0:
        visitor.errors.append(
            "No class inheriting from Strategy with generate(self, df) found. "
            "Define: class MyStrat(Strategy): def generate(self, df) -> Signals"
        )
    elif len(visitor.strategy_classes) > 1:
        visitor.warnings.append(
            f"Multiple Strategy subclasses found: {visitor.strategy_classes}. "
            f"Only the first ({visitor.strategy_classes[0]}) will be registered."
        )

    class_name = visitor.strategy_classes[0] if visitor.strategy_classes else ""
    return ValidationResult(
        ok=len(visitor.errors) == 0,
        class_name=class_name,
        errors=visitor.errors,
        warnings=visitor.warnings,
    )


def ai_review_strategy_code(source: str, class_name: str = "") -> dict:
    """
    Layer 2 AI Council code review (advisory + safety double-check).
    Runs ONLY after AST gate passes. Never executes the uploaded code.
    Gracefully returns reviewed=False if no LLM provider is configured/reachable.
    """
    try:
        from intelligence.agent_council import BaseAgent
        agent = BaseAgent()
        sys_prompt = (
            "You are a quantitative security and trading logic reviewer for the CRAVE platform. "
            "Analyze the Python trading strategy class below for: "
            "(1) any hidden unsafe behavior, resource exhaustion/infinite loops, or obfuscation; "
            "(2) true look-ahead bias (e.g. .shift(-1), rolling(..., center=True), unshifted HTF resample().ffill() peeking at unfinished bars); "
            "(3) obvious strategy logic bugs (such as RangeIndex vs DatetimeIndex reindexing producing all NaNs or 0 signals). "
            "IMPORTANT CRAVE CONVENTIONS (NOT bugs): "
            "(a) Swing detection using confirmation bar c with centre p = c - lb and window [p - lb : p + lb + 1] ending at c is STRICTLY CAUSAL; "
            "(b) Mapping HTF values via pd.merge_asof(..., direction='backward') on closed bar timestamps (open + step) is STRICTLY CAUSAL; "
            "(c) RISK_PER_TRADE = 1.0 means 1.0% equity in CRAVE (percentage units). "
            'Respond ONLY with compact JSON: {"safe": true/false, "lookahead_risk": true/false, "summary": "1-2 sentences", "concerns": ["..."]}.'
        )
        prompt = f"Strategy class: {class_name or 'Unknown'}\n\n```python\n{source[:12000]}\n```"
        raw = agent._call_llm(prompt, sys_prompt, max_tokens=700)
        if not raw:
            return {"reviewed": False, "safe": True, "summary": "AI Council offline — passed Layer 1 AST gate.", "concerns": []}
        import json as _json, re as _re
        m = _re.search(r"\{.*\}", raw, _re.S)
        if m:
            parsed = _json.loads(m.group(0))
            return {
                "reviewed": True,
                "safe": bool(parsed.get("safe", True)),
                "lookahead_risk": bool(parsed.get("lookahead_risk", False)),
                "summary": str(parsed.get("summary") or raw[:240]),
                "concerns": list(parsed.get("concerns") or []),
            }
        return {"reviewed": True, "safe": True, "summary": raw[:240], "concerns": []}
    except Exception as exc:
        return {"reviewed": False, "safe": True, "summary": f"AI review skipped ({exc}) — AST gate passed.", "concerns": []}
