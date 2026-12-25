"""Batch 4 (4.1 & 4.3-llm) audit verification + mutation sanity check."""
from pathlib import Path
from unittest.mock import MagicMock
import ast
import inspect
import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_4_1_no_empty_pass_stubs_in_cleaned_test_files():
    """Verify none of the cleaned test modules contain empty pass-only test functions."""
    for rel in ("tests/test_bias.py", "tests/test_execution.py", "tests/test_strategy.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                body = [
                    stmt for stmt in node.body
                    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str))
                ]
                assert not (len(body) == 1 and isinstance(body[0], ast.Pass)), f"Empty pass stub found in {rel}:{node.name}"


def test_4_3_llm_dead_adapters_and_stale_src_imports_removed():
    """Verify dead per-module HTTP adapters and broken src.* imports were cleaned from intelligence & ml."""
    import intelligence.council_v2 as cv2
    from intelligence.council_v2 import debate_engine, provider_registry
    from intelligence import agent_council, jarvis_chat, jarvis_llm, trade_autopsy
    from ml import regime_classifier

    assert not hasattr(provider_registry, "AnthropicAdapter")
    assert not hasattr(agent_council.BaseAgent, "_call_groq")
    assert not hasattr(agent_council.BaseAgent, "_call_gemini")
    assert not hasattr(trade_autopsy.TradeAutopsy, "_call_gemini")
    assert not hasattr(trade_autopsy.TradeAutopsy, "_call_openai")
    assert not hasattr(jarvis_chat, "_call_gemini_rest")
    assert hasattr(cv2, "DebateEngine")

    for mod in (jarvis_llm, regime_classifier):
        src = inspect.getsource(mod)
        assert "src.core." not in src


def test_4_1_mutation_sanity_check_catches_broken_guard(tmp_path, monkeypatch):
    """Mutation sanity: temporarily breaking BrokerRouter live-readiness check causes test_09 execution probe to fail."""
    from brokers.broker_router import BrokerRouter
    from core import position_tracker as pt_mod
    from core import strategy_registry
    from core.database_manager import DatabaseManager

    db = DatabaseManager(db_path=str(tmp_path / "mut_41.db"))
    pt = pt_mod.PositionTracker(positions_file=str(tmp_path / "mut_pos.json"))
    monkeypatch.setattr(pt_mod, "positions", pt)
    monkeypatch.setattr("core.database_manager.DatabaseManager", lambda: db)
    monkeypatch.setattr(strategy_registry, "is_live_ready", lambda sid: False)

    try:
        router = BrokerRouter()
        router._mt5 = MagicMock(
            is_connected=lambda: True,
            place_order=lambda **kw: {"status": "filled", "ticket": 999, "fill_price": 1.1},
        )
        blocked = router.execute({
            "symbol": "EURUSD=X", "direction": "buy", "entry": 1.1,
            "stop_loss": 1.09, "take_profit_2": 1.12, "lot_size": 0.1,
            "strategy_id": "not_live_ready", "approved": True,
        }, 1.1, is_paper=False)
        assert blocked["status"] in ("blocked", "failed")
        assert "live_ready" in str(blocked.get("reason", ""))

        # Mutate gate to always allow -> behavior under test detects the regression
        monkeypatch.setattr(strategy_registry, "is_live_ready", lambda sid: True)
        mutated = router.execute({
            "symbol": "EURUSD=X", "direction": "buy", "entry": 1.1,
            "stop_loss": 1.09, "take_profit_2": 1.12, "lot_size": 0.1,
            "strategy_id": "not_live_ready", "approved": True,
        }, 1.1, is_paper=False)
        assert "live_ready" not in str(mutated.get("reason", ""))
    finally:
        conn = getattr(getattr(db, "_local", None), "conn", None)
        if conn is not None:
            conn.close()
            db._local.conn = None
