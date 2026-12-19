"""Tests for operator feature checkboxes, live SSE AI Optimizer workflow, and NewsTrader safety fixes."""
import json
import pathlib
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_feature_toggles_persistence_and_validation(tmp_path, monkeypatch):
    from core import feature_toggles as ft

    monkeypatch.setattr(ft, "TOGGLES_FILE", tmp_path / "feature_toggles.json")
    d0 = ft.get_toggles()
    assert d0["strategy_stress_test"] is True
    assert d0["backtest_review"] is True
    assert d0["strategy_optimizer"] is True
    assert d0["market_scan"] is False
    assert d0["news_trading_mode"] == "off"

    u1 = ft.update_toggles({"market_scan": True, "news_trading_mode": "paper", "strategy_stress_test": False})
    assert u1["market_scan"] is True
    assert u1["news_trading_mode"] == "paper"
    assert u1["strategy_stress_test"] is False
    assert ft.is_enabled("market_scan") is True
    assert ft.is_enabled("news_trading_mode") is True

    try:
        ft.update_toggles({"news_trading_mode": "invalid_mode"})
        assert False, "expected ValueError for invalid news_trading_mode"
    except ValueError:
        pass


def test_streak_news_blackout_blocks_can_trade(tmp_path, monkeypatch):
    from core.streak_state import StreakStateTracker

    st = StreakStateTracker(state_file=str(tmp_path / "streak.json"))
    assert st.can_trade()[0] is True
    st.set_news_blackout("US CPI", duration_mins=5)
    ok, reason = st.can_trade()
    assert ok is False
    assert "US CPI" in reason


def test_news_trader_ppi_paper_mode_and_stop_straddle(tmp_path, monkeypatch):
    from core import feature_toggles as ft
    from intelligence.news_trader import EVENT_TRADE_MAP, NewsTrader

    monkeypatch.setattr(ft, "TOGGLES_FILE", tmp_path / "ft_news.json")
    assert "PPI" in EVENT_TRADE_MAP
    assert "CPI" in EVENT_TRADE_MAP

    nt = NewsTrader()
    monkeypatch.setattr(nt, "_get_current_price", lambda sym: 2650.0 if "XAU" in sym else 1.0800)

    # 1. Mode = off -> no signals recorded even on fired event
    ft.update_toggles({"news_trading_mode": "off"})
    nt._execute_news_trade("XAUUSD=X", "buy", 1.5, 3.0, "PPI miss", "directional_news")
    assert nt.get_status()["recent_signals"] == []

    # 2. Mode = paper -> simulates directional & straddle signals without MT5
    ft.update_toggles({"news_trading_mode": "paper"})
    nt._execute_news_trade("XAUUSD=X", "buy", 1.5, 3.0, "PPI miss", "directional_news")
    nt._deploy_straddle({"event": "US PPI m/m"})
    status = nt.get_status()
    assert status["mode"] == "paper"
    assert len(status["recent_signals"]) == 2
    assert status["recent_signals"][0]["mode"] == "paper"
    assert status["recent_signals"][0]["direction"] == "buy_stop+sell_stop"

    # 3. Verify _place_straddle_orders source uses BUY_STOP / SELL_STOP (not BUY_LIMIT / SELL_LIMIT)
    src = (ROOT / "intelligence" / "news_trader.py").read_text(encoding="utf-8")
    assert "ORDER_TYPE_BUY_STOP" in src
    assert "ORDER_TYPE_SELL_STOP" in src
    assert "ORDER_TYPE_BUY_LIMIT" not in src
    assert "ORDER_TYPE_SELL_LIMIT" not in src


def test_debate_engine_streams_per_agent_events(monkeypatch):
    from intelligence.council_v2.debate_engine import DebateEngine

    eng = DebateEngine()
    for role in ("QuantAnalyst", "RiskManager", "DevilsAdvocate"):
        monkeypatch.setattr(
            eng._agents[role],
            "_call",
            lambda sys_p, user_msg, max_tokens=1000, r=role: (
                json.dumps({"stance": "approve", "confidence": 82, "analysis": f"{r} ok", "key_points": ["plateau"]}),
                "mock",
            ),
        )
    monkeypatch.setattr(
        eng._director,
        "_call",
        lambda sys_p, user_msg, max_tokens=2000: (
            json.dumps({
                "recommendation": "proceed",
                "confidence": 85,
                "summary": "All specialists agree.",
                "dissent": "",
                "suggested_changes": [{"param": "kc_mult", "value": 2.0, "rationale": "wider plateau"}],
            }),
            "mock",
        ),
    )

    events = []
    res = eng.review_strategy(
        {"type": "strategy_optimization", "strategy": "vol squeeze v2", "symbol": "XAUUSD=X"},
        on_event=lambda stg, data: events.append((stg, data)),
    )
    assert res["recommendation"] == "proceed"
    stages = [e[0] for e in events]
    assert "init" in stages
    assert stages.count("agent_start") == 3
    assert stages.count("agent_done") == 3
    assert "director_start" in stages
    assert "director_done" in stages


def test_quant_server_features_and_async_optimizer_routes(tmp_path, monkeypatch):
    import quant_server as qs
    from core import feature_toggles as ft
    from intelligence.council_v2 import debate_engine as de_mod

    monkeypatch.setattr(ft, "TOGGLES_FILE", tmp_path / "qs_toggles.json")
    monkeypatch.setattr(de_mod, "get_debate_engine", lambda: type("_MockEng", (), {
        "review_strategy": staticmethod(lambda payload, on_event=None: (
            on_event("agent_start", {"agent": "QuantAnalyst", "provider": "mock"}) if on_event else None,
            on_event("agent_done", {"agent": "QuantAnalyst", "data": {"stance": "approve", "confidence": 88, "analysis": "Strong OOS"}}) if on_event else None,
            on_event("director_done", {"result": {"recommendation": "proceed", "confidence": 88, "summary": "Ready", "suggested_changes": []}}) if on_event else None,
            {"recommendation": "proceed", "confidence": 88, "summary": "Ready", "reasoning": "Ready", "suggested_changes": [], "transcript": {"round1": {}}},
        )[-1])
    })())

    client = qs.app.test_client()

    r_get = client.get("/api/features")
    assert r_get.status_code == 200
    assert r_get.get_json()["toggles"]["news_trading_mode"] == "off"

    r_post = client.post("/api/features", json={"news_trading_mode": "paper", "strategy_optimizer": True})
    assert r_post.status_code == 200
    assert r_post.get_json()["toggles"]["news_trading_mode"] == "paper"

    r_prop = client.get("/api/optimizer/propose")
    assert r_prop.status_code == 200
    prop_d = r_prop.get_json()
    assert "strategies" in prop_d and isinstance(prop_d["strategies"], list)

    r_run = client.post("/api/optimizer/run", json={"strategy_id": "custom_4c5a65eb", "async": True, "notify_telegram": False})
    assert r_run.status_code == 202
    run_id = r_run.get_json()["run_id"]

    # Poll status until completed
    final = None
    for _ in range(25):
        sr = client.get(f"/api/optimizer/status/{run_id}").get_json()
        if sr.get("status") == "completed":
            final = sr
            break
        time.sleep(0.05)
    assert final is not None
    assert final["review"]["recommendation"] == "proceed"
    assert final["agents"]["QuantAnalyst"]["status"] == "done"

    r_news = client.get("/api/news/trader_status")
    assert r_news.status_code == 200
    assert r_news.get_json()["mode"] == "paper"

    r_scan = client.get("/api/scanner/opportunities")
    assert r_scan.status_code == 200
    assert r_scan.get_json()["ok"] is True
