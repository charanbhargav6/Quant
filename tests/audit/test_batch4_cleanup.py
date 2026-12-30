"""Batch 4 cleanup verification tests (items 4.2, 4.3-backtest, and UTF-8 BOM removal)."""
import ast
import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]

ARCHIVED_REL_PATHS = (
    # 4.2 zero-caller files
    "ml/backtest_runner.py",
    "security/api_sentinel.py",
    "security/chaos_monkey.py",
    "test_council_keys.py",
    "test_system.py",
    "setup/setup_wsl.sh",
    "setup/setup_termux.sh",
    "tools/fix_encoding.py",
    "tools/audit_ml_council.py",
    "tools/diag_bias.py",
    "tools/diag_signals.py",
    "tools/check_aws.py",
    "tools/check_supabase.py",
    "tools/dump_trades.py",
    "tools/_dump_config.py",
    "tools/_verify.py",
    "tools/analyze_engine_logs.py",
    "tools/summarize_log_errors.py",
    "tools/test_aws_latency.py",
    # 4.3-backtest retired modules & custom strategies
    "backtesting/backtest_agent.py",
    "core/strategy_agent.py",
    "backtesting/strategies_custom/custom_672cd5db.py",
    "backtesting/strategies_custom/custom_2f14f92f.py",
    "backtesting/strategies_custom/custom_21aff381.py",
    "backtesting/strategies_custom/strat_20261219120259_c.py",
)

KEPT_FILES = (
    "engines/jarvis_manager.py",
    "tools/validator_calibration.py",
    "tools/dsr_experiment.py",
    "tools/verify_runtime.py",
    "tools/check_latest_push_wiring.py",
    "tools/test_ai_strategy_benchmark.py",
    "backtesting/strategies_custom/ema_cross_smoke.py",
)

LOCAL_ONLY_KEPT_CUSTOM = (
    "backtesting/strategies_custom/custom_4c5a65eb.py",
    "backtesting/strategies_custom/custom_98f3d539.py",
)

RETIRED_CUSTOM_IDS = (
    "custom_672cd5db",
    "custom_2f14f92f",
    "custom_21aff381",
    "strat_20261219120259_c",
)


def _iter_active_py_files():
    skip_dirs = {"_archive", ".git", "__pycache__", ".venv", "venv", "node_modules"}
    for p in ROOT.rglob("*.py"):
        if any(part in skip_dirs or part.startswith(".wt_") for part in p.parts):
            continue
        yield p


def test_4_2_and_4_3_files_moved_to_archive_and_kept_files_present():
    has_archive_dir = (ROOT / "_archive").is_dir()
    for rel in ARCHIVED_REL_PATHS:
        orig = ROOT / rel
        arch = ROOT / "_archive" / rel
        assert not orig.exists(), f"Still exists at active path: {rel}"
        if has_archive_dir:
            assert arch.is_file(), f"Missing from archive: _archive/{rel}"
    for rel in KEPT_FILES:
        assert (ROOT / rel).is_file(), f"Kept file missing: {rel}"
    for rel in LOCAL_ONLY_KEPT_CUSTOM:
        p = ROOT / rel
        if p.exists():
            assert p.is_file(), f"Invalid local custom strategy path: {rel}"


def test_4_2_and_4_3_zero_ast_imports_outside_archive():
    archived_mods = {
        rel[:-3].replace("/", ".")
        for rel in ARCHIVED_REL_PATHS
        if rel.endswith(".py")
    }
    hits = []
    for p in _iter_active_py_files():
        rel_p = p.relative_to(ROOT).as_posix()
        # Note: tests/test_strategy_parity_and_sweep.py is handled in 4.1 by intel-auditor
        if rel_p in ("tests/audit/test_batch4_cleanup.py", "tests/test_strategy_parity_and_sweep.py"):
            continue
        tree = ast.parse(p.read_text(encoding="utf-8-sig"), filename=rel_p)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in archived_mods:
                        hits.append(f"{rel_p}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module in archived_mods or any(
                    f"{node.module}.{a.name}" in archived_mods for a in node.names
                ):
                    hits.append(f"{rel_p}:{node.lineno}: from {node.module}")
    assert not hits, f"Found stale AST imports to archived modules: {hits}"


def test_4_3_backtest_refs_updated_in_config_scripts_ml_and_workspace():
    cfg_txt = (ROOT / "config" / "config.py").read_text(encoding="utf-8")
    assert "backtest_agent" not in cfg_txt
    assert "backtest_agent" not in (ROOT / "scripts" / "manual" / "test_crypto.py").read_text(encoding="utf-8")
    assert "strategy_agent" not in (ROOT / "ml" / "feature_engineering.py").read_text(encoding="utf-8")

    ws_dir = ROOT / "strategy_workspace"
    pat = re.compile(r"custom_672cd5db|custom_2f14f92f|custom_21aff381|strat_20261219120259_c")
    for p in ws_dir.rglob("*.py"):
        if "__pycache__" in p.parts:
            continue
        assert not pat.search(p.read_text(encoding="utf-8")), f"Stale retired strategy ref in {p}"


def test_4_3_state_strategies_json_consistent():
    sfile = ROOT / "State" / "strategies.json"
    if not sfile.is_file():
        pytest.skip("local-only State/strategies.json not present in clean worktree")
    entries = json.loads(sfile.read_text(encoding="utf-8"))
    assert isinstance(entries, list)
    ids = {e.get("id") for e in entries}
    for retired in RETIRED_CUSTOM_IDS:
        assert retired not in ids, f"Retired strategy {retired} still in State/strategies.json"
    for local_cid in ("custom_4c5a65eb", "custom_98f3d539"):
        if (ROOT / "backtesting" / "strategies_custom" / f"{local_cid}.py").is_file():
            assert local_cid in ids, f"Present local custom strategy {local_cid} missing from State/strategies.json"
    for e in entries:
        py_f = e.get("py_file")
        if py_f:
            assert pathlib.Path(py_f).is_file(), f"Missing py_file for {e.get('id')}: {py_f}"
            assert "_archive" not in pathlib.Path(py_f).parts


def test_no_utf8_bom_in_active_python_files():
    bom_files = [
        p.relative_to(ROOT).as_posix()
        for p in _iter_active_py_files()
        if p.read_bytes().startswith(b"\xef\xbb\xbf")
    ]
    assert not bom_files, f"UTF-8 BOM remains in: {bom_files}"


def test_archived_modules_unreachable_in_entrypoint_import_graph():
    archived_mods = {
        rel[:-3].replace("/", ".")
        for rel in ARCHIVED_REL_PATHS
        if rel.endswith(".py")
    }
    visited = set()
    stack = ["quant_server.py", "run_bot.py", "backtesting/pipeline/runner.py"]
    while stack:
        rel = stack.pop()
        if rel in visited:
            continue
        fp = ROOT / rel
        if not fp.is_file():
            continue
        visited.add(rel)
        tree = ast.parse(fp.read_text(encoding="utf-8-sig"), filename=rel)
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            for mod in mods:
                assert mod not in archived_mods, f"{rel} reaches archived module {mod}"
                mod_path = ROOT / (mod.replace(".", "/") + ".py")
                pkg_path = ROOT / mod.replace(".", "/") / "__init__.py"
                for cand in (mod_path, pkg_path):
                    if cand.is_file() and "_archive" not in cand.parts:
                        stack.append(cand.relative_to(ROOT).as_posix())
