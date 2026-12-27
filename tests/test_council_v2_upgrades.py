"""Tests for CRAVE AI Council v2 live streaming, market grounding, weighted votes, and proxies."""

import json
import time
from unittest.mock import patch


def test_symbol_extraction_and_market_snapshot_grounding():
    from intelligence.council_v2.debate_engine import DebateEngine

    assert DebateEngine._extract_symbol_from_topic("XAUUSD Monday morning direction") == "XAUUSD=X"
    assert DebateEngine._extract_symbol_from_topic("BTCUSDT") == "BTC-USD"
    assert DebateEngine._extract_symbol_from_topic("EURUSD buy (Grade A, 80%)") == "EURUSD=X"

    de = DebateEngine()
    ctx = de._enrich_topic_context("XAUUSD=X", {"side": "long", "horizon": "Swing", "style": "bal"})
    snap = (ctx.get("market") or {}).get("snapshot") or {}
    # XAUUSD cache exists in data/mt5_cache/XAUUSD_X or data/XAUUSD_H1.parquet
    assert snap.get("symbol") == "XAUUSD=X"
    assert isinstance(snap.get("last_price"), float) and snap["last_price"] > 0
    assert 0.0 <= float(snap.get("rsi14", -1)) <= 100.0
    assert float(snap.get("atr14", 0)) > 0
    assert ctx["signal"]["direction"] == "buy"


def test_quick_assessment_events_round3_vote_veto_and_trade_plan(monkeypatch):
    from intelligence.council_v2.debate_engine import DebateEngine

    de = DebateEngine()
    monkeypatch.setattr(
        de,
        "_compute_market_snapshot",
        lambda sym: {
            "symbol": sym,
            "timeframe": "1h",
            "bars_used": 200,
            "data_source": "unit_test",
            "last_bar_utc": "2026-12-24T22:00:00+00:00",
            "last_price": 2650.0,
            "change_24h_pct": 0.45,
            "ema50": 2640.0,
            "ema200": 2620.0,
            "trend_pct": 1.15,
            "trend_bias": "BULLISH",
            "rsi14": 58.2,
            "adx14": 27.5,
            "atr14": 12.5,
            "atr_pct": 0.47,
            "atr_ratio": 1.05,
            "regime": "TRENDING",
            "support": 2631.0,
            "resistance": 2664.0,
            "spread": 0.35,
        },
    )

    def _fake_analyze(name):
        def _fn(ctx):
            if name == "RiskManager":
                return {"agent": name, "stance": "caution", "confidence": 80, "analysis": "High event risk", "key_points": [], "provider": "mock"}
            if name == "DevilsAdvocate":
                return {"agent": name, "stance": "caution", "confidence": 65, "analysis": "Gap risk", "key_points": [], "provider": "mock"}
            return {"agent": name, "stance": "bullish", "confidence": 75, "analysis": "Uptrend intact", "key_points": ["Above EMA200"], "provider": "mock"}
        return _fn

    for nm in ("QuantAnalyst", "SentimentAnalyst", "MacroResearcher", "DevilsAdvocate", "RiskManager"):
        monkeypatch.setattr(de._agents[nm], "analyze", _fake_analyze(nm))

    monkeypatch.setattr(
        de._agents["DevilsAdvocate"],
        "cross_examine",
        lambda r1, ctx: {"agent": "DevilsAdvocate", "challenge": "Gap risk ahead of Monday open", "targets": ["QuantAnalyst"], "severity": "high", "provider": "mock"},
    )
    monkeypatch.setattr(
        de._agents["RiskManager"],
        "cross_examine",
        lambda r1, ctx: {"agent": "RiskManager", "challenge": "Spread widening possible", "targets": ["MacroResearcher"], "severity": "medium", "provider": "mock"},
    )
    monkeypatch.setattr(
        de._agents["QuantAnalyst"],
        "_call",
        lambda sys_p, user_p, max_tokens=320: ('{"rebuttal": "Adjusting to neutral pending open.", "revised_stance": "neutral", "confidence": 55}', "mock"),
    )
    monkeypatch.setattr(
        de._agents["MacroResearcher"],
        "_call",
        lambda sys_p, user_p, max_tokens=320: ('{"rebuttal": "Still constructive.", "revised_stance": "bullish", "confidence": 70}', "mock"),
    )
    monkeypatch.setattr(
        de._director,
        "synthesise",
        lambda tr, ctx: {"recommendation": "proceed", "confidence": 70, "reasoning": "Trend favors upside.", "key_factors": [], "dissent": "", "provider": "mock"},
    )

    events = []
    # Conservative style triggers RiskManager veto (RiskManager=caution @ 80% >= 70)
    res = de.quick_market_assessment(
        "XAUUSD Monday",
        context={"side": "long", "horizon": "Swing", "style": "cons", "risk_pct": 1.0, "capital": 10000},
        on_event=lambda st, d: events.append(st),
    )

    for required in ("brief_ready", "round1_start", "agent_done", "round2_start", "round3_start", "vote_ready", "director_start", "director_done"):
        assert required in events
    assert res["transcript"]["round3"]["QuantAnalyst"]["flipped"] == "bullish -> neutral"
    assert res["vetoed"] is True
    assert res["recommendation"] == "avoid"
    assert -1.0 <= res["weighted_net"] <= 1.0
    assert res["vote_tally"]["yes"] + res["vote_tally"]["no"] + res["vote_tally"]["abstain"] == 5
    plan = res["trade_plan"]
    assert plan is not None and plan["advisory_only"] is True
    assert plan["side"] == "LONG" and plan["stop"] < plan["entry"] < plan["target"]


def test_quant_server_council_async_stream_and_proxy_fallback(monkeypatch):
    import quant_server
    from intelligence.council_v2 import council_server as cs

    # Make async assessment immediate & deterministic without network calls
    monkeypatch.setattr(
        cs,
        "get_engine",
        lambda: type(
            "FakeEngine",
            (),
            {
                "quick_market_assessment": lambda self, topic, ctx, on_event=None: (
                    on_event and on_event("brief_ready", {"topic": topic, "snapshot": {"last_price": 100.0}}),
                    on_event and on_event("director_done", {"result": {"recommendation": "hold", "confidence": 55, "reasoning": "ok"}}),
                    {"topic": topic, "symbol": topic, "recommendation": "hold", "confidence": 55, "reasoning": "ok", "transcript": {"round1": {}, "round2": {}, "round3": {}}, "advisory_only": True},
                )[-1]
            },
        )(),
    )

    # Force fallback to in-process by ensuring :8766 port request fails quickly
    with patch("requests.post", side_effect=OSError("no 8766")), patch("requests.get", side_effect=OSError("no 8766")):
        client = quant_server.app.test_client()
        r_prov = client.get("/api/council/providers")
        assert r_prov.status_code == 200
        assert "available" in r_prov.get_json()

        r_start = client.post("/api/council/assess_async", json={"topic": "XAUUSD=X", "context": {"side": "research"}})
        assert r_start.status_code == 202
        run_id = r_start.get_json()["run_id"]

        for _ in range(30):
            r_st = client.get(f"/api/council/assess_status/{run_id}")
            assert r_st.status_code == 200
            if r_st.get_json()["status"] == "completed":
                break
            time.sleep(0.05)

        r_final = client.get(f"/api/council/assess_status/{run_id}").get_json()
        assert r_final["status"] == "completed"
        assert r_final["result"]["recommendation"] == "hold"

        r_stream = client.get(f"/api/council/stream/{run_id}")
        assert r_stream.status_code == 200
        body = r_stream.get_data(as_text=True)
        assert '"stage": "completed"' in body
