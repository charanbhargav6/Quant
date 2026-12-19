"""Tests for AI Strategy Studio Converter, Event Calendar, X/News Classifier, Risk Gates & Backtest Parity."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@contextmanager
def _stub_qs_deps(monkeypatch):
    if "flask_cors" not in sys.modules:
        monkeypatch.setitem(sys.modules, "flask_cors", SimpleNamespace(CORS=lambda *a, **k: None))
    if "dotenv" not in sys.modules:
        monkeypatch.setitem(sys.modules, "dotenv", SimpleNamespace(load_dotenv=lambda *a, **k: None))
    yield


_BAD_LOOKAHEAD_CODE = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class BadLeakStrat(Strategy):
    key = "bad_leak"
    TIMEFRAME = "1h"
    GATE_POLICY = "agnostic"
    def generate(self, df):
        out = Signals.empty(len(df))
        fut = df["close"].shift(-1).fillna(df["close"])
        out.direction[:] = np.where(fut > df["close"], 1, -1)
        out.conf[:] = 80.0
        out.grade[:] = 2
        out.risk_dist[:] = np.maximum(1e-4, (df["high"] - df["low"]).to_numpy(float))
        return out
"""

_GOOD_CAUSAL_CODE = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class GoodAiEmaStrat(Strategy):
    key = "good_ai_ema"
    label = "Good AI EMA"
    TIMEFRAME = "1h"
    MARKET = "forex"
    INSTRUMENTS = ("EURUSD=X",)
    RISK_PER_TRADE = 1.0
    MAX_POSITIONS = 2
    GATE_POLICY = "agnostic"
    ALLOW_REVERSAL = False
    PARTIAL_STAGES = []
    EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "min_rr": 1.5, "max_open": 2}
    PARAMS = (ParamSpec("fast", 5, 3, 15, 1, "int"),)

    def generate(self, df: pd.DataFrame) -> Signals:
        out = Signals.empty(len(df))
        c = df["close"].to_numpy(float)
        h = df["high"].to_numpy(float)
        l = df["low"].to_numpy(float)
        fast = pd.Series(c).ewm(span=int(self.params.get("fast", 5)), adjust=False).mean().to_numpy(float)
        slow = pd.Series(c).ewm(span=18, adjust=False).mean().to_numpy(float)
        atr = pd.Series(h - l).rolling(14, min_periods=1).mean().to_numpy(float)
        cross_up = (fast > slow) & (np.r_[fast[0], fast[:-1]] <= np.r_[slow[0], slow[:-1]])
        cross_dn = (fast < slow) & (np.r_[fast[0], fast[:-1]] >= np.r_[slow[0], slow[:-1]])
        out.direction[cross_up] = 1
        out.direction[cross_dn] = -1
        out.conf[out.direction != 0] = 80.0
        out.grade[out.direction != 0] = 2
        atr_v = np.maximum(atr, 1e-4)
        out.risk_dist[:] = 1.5 * atr_v
        out.tp_dist = 2.0 * out.risk_dist
        return out
"""


def test_strategy_converter_verify_and_repair_loop():
    from intelligence.strategy_converter import build_live_contract_snapshot, convert_strategy_to_crave

    snap = build_live_contract_snapshot()
    assert "ALLOWED_IMPORTS" in snap
    assert "ParamSpec" in snap
    assert "from __future__ import annotations" in snap

    calls = []

    def fake_llm(sys_p, user_p):
        calls.append(user_p)
        if len(calls) == 1:
            return f"```python\n{_BAD_LOOKAHEAD_CODE}\n```"
        return f"```python\n{_GOOD_CAUSAL_CODE}\n```"

    res = convert_strategy_to_crave(
        "Buy when fast EMA crosses above slow EMA on 1H",
        name="Good AI EMA",
        source_kind="english",
        timeframe="1h",
        market="forex",
        instruments=["EURUSD=X"],
        llm_fn=fake_llm,
        max_repairs=2,
    )
    assert res["ok"] is True
    assert res["repair_attempts"] == 1
    assert "Look-ahead" in calls[1]
    assert res["class_name"] == "GoodAiEmaStrat"
    assert res["live_parity"] is True

    # Non-dict EXECUTION_RULES must fail Layer 2/3 validation instead of passing silently
    from intelligence.strategy_converter import verify_generated_strategy
    bad_rules_code = _GOOD_CAUSAL_CODE.replace(
        'EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "min_rr": 1.5, "max_open": 2}',
        'EXECUTION_RULES = ["not_a_dict"]',
    )
    ver_bad = verify_generated_strategy(bad_rules_code)
    assert ver_bad["ok"] is False and "dict" in ver_bad["error"]

    # Default LLM wrapper must invoke LLMRouter.chat_simple() cleanly
    import intelligence.strategy_converter as sc
    import intelligence.llm_router as lr
    fake_router = MagicMock()
    fake_router.chat_simple.return_value = ("code_out", "mock", "m1")
    orig_get = lr.get_llm_router
    lr.get_llm_router = lambda: fake_router
    try:
        assert sc._default_llm_call("sys", "usr") == "code_out"
        fake_router.chat_simple.assert_called_once()
    finally:
        lr.get_llm_router = orig_get


def test_api_strategies_generate_code_endpoint(monkeypatch):
    with _stub_qs_deps(monkeypatch):
        import quant_server as qs
        import intelligence.strategy_converter as conv

        monkeypatch.setattr(conv, "_default_llm_call", lambda s, u: _GOOD_CAUSAL_CODE)
        client = qs.app.test_client()

        r_bad = client.post("/api/strategies/generate_code", json={})
        assert r_bad.status_code == 400

        r_ok = client.post(
            "/api/strategies/generate_code",
            json={"name": "AI EMA", "source": "Buy EMA cross", "timeframe": "1h", "market": "forex"},
        )
        assert r_ok.status_code == 200
        body = json.loads(r_ok.data)
        assert body["ok"] is True and body["class_name"] == "GoodAiEmaStrat" and body["live_parity"] is True


def test_database_econ_events_point_in_time_and_revisions(tmp_path):
    from core.database_manager import DatabaseManager

    dbm = DatabaseManager(db_path=str(tmp_path / "events.db"))
    n1 = dbm.upsert_econ_events([
        {
            "event_uid": "nfp_2026_12",
            "kind": "scheduled",
            "source": "forexfactory",
            "category": "labor_report",
            "title": "Non-Farm Payrolls",
            "currency": "USD",
            "impact_tier": "critical",
            "event_utc": "2026-12-04T13:30:00+00:00",
            "published_utc": "2026-12-04T13:30:00+00:00",
            "actual": "220K",
            "forecast": "180K",
            "assets": ["EURUSD=X", "XAUUSD=X"],
        },
        {
            "event_uid": "x_later",
            "kind": "breaking_x",
            "source": "x_api_v2",
            "category": "tariff_geopolitics",
            "title": "Tariff announcement",
            "impact_tier": "high",
            "event_utc": "2026-12-05T10:00:00+00:00",
            "published_utc": "2026-12-05T10:00:00+00:00",
            "assets": ["EURUSD=X"],
        },
    ])
    assert n1 == 2

    # Revision update tracks prior value
    dbm.upsert_econ_events([{
        "event_uid": "nfp_2026_12",
        "kind": "scheduled",
        "source": "forexfactory",
        "title": "Non-Farm Payrolls",
        "event_utc": "2026-12-04T13:30:00+00:00",
        "actual": "215K",
    }])
    # Point-in-time query BEFORE x_later published_utc excludes future event
    pit_rows = dbm.get_econ_events(as_of_utc="2026-12-04T18:00:00+00:00", symbol="EURUSD=X")
    assert len(pit_rows) == 1
    assert pit_rows[0]["actual"] == "215K"
    assert pit_rows[0]["revised_from"] == "220K"


def test_event_classifier_surprise_z_dedup_and_stage2_llm():
    from intelligence.event_classifier import classify_event, compute_surprise_z, deduplicate_events

    z = compute_surprise_z("280K", "180K", history_pairs=[("190K", "170K"), ("175K", "170K"), ("165K", "170K")])
    assert z is not None and z > 3.0

    ev_x = classify_event({
        "kind": "breaking_x",
        "source": "x_api_v2",
        "account": "@FirstSquawk",
        "title": "Fed Chair Powell signals emergency rate cut for USD markets",
        "event_utc": "2026-12-09T12:00:00+00:00",
    })
    ev_wire = classify_event({
        "kind": "breaking_wire",
        "source": "gdelt",
        "title": "Fed Chair Powell signals emergency rate cut for USD markets now",
        "event_utc": "2026-12-09T12:02:00+00:00",
    })
    assert "EURUSD=X" in ev_x["assets"]
    assert ev_x["category"] == "rate_decision"
    deduped = deduplicate_events([ev_wire, ev_x])
    assert len(deduped) == 1
    assert deduped[0]["source"] == "x_api_v2"  # higher credibility preserved

    upgraded = classify_event(
        {"title": "ECB keeps rates unchanged but signals inflation caution", "currency": "EUR", "source": "official_rss"},
        use_llm=True,
        llm_fn=lambda s, u: json.dumps({
            "impact_tier": "critical",
            "directional_bias": "hawkish",
            "bias_confidence": 0.88,
            "horizon": "macro_shift",
            "summary": "ECB held steady with hawkish inflation tone.",
        }),
    )
    assert upgraded["impact_tier"] == "critical"
    assert upgraded["directional_bias"] == "hawkish"
    assert upgraded["bias_confidence"] == 0.88


def test_economic_calendar_blackout_vol_scale_and_api(tmp_path, monkeypatch):
    from core.database_manager import DatabaseManager
    import engines.economic_calendar as ec

    dbm = DatabaseManager(db_path=str(tmp_path / "cal.db"))
    monkeypatch.setattr(ec, "CACHE_PATH", tmp_path / "cal_cache.json")
    cal = ec.EconomicCalendar(db_manager=dbm)
    cal._cache_ts = 1e18  # disable live network refresh in test

    ev_time = datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)
    cal.ingest_events([{
        "kind": "scheduled",
        "source": "forexfactory",
        "title": "US CPI YoY",
        "currency": "USD",
        "impact_tier": "critical",
        "event_utc": ev_time.isoformat(),
    }])

    during = cal.is_blackout_now("EURUSD=X", now_utc=ev_time - timedelta(minutes=10))
    assert during["blackout"] is True
    assert cal.get_event_volatility_scale("EURUSD=X", now_utc=ev_time - timedelta(minutes=10)) == 0.0

    warn = cal.is_blackout_now("EURUSD=X", now_utc=ev_time - timedelta(minutes=45))
    assert warn["blackout"] is False
    assert cal.get_event_volatility_scale("EURUSD=X", now_utc=ev_time - timedelta(minutes=45)) == 0.5

    clear = cal.is_blackout_now("EURUSD=X", now_utc=ev_time + timedelta(hours=3))
    assert clear["blackout"] is False and clear["minutes_until_clear"] == 0

    with _stub_qs_deps(monkeypatch):
        import quant_server as qs
        monkeypatch.setattr(ec, "_calendar_instance", cal)
        client = qs.app.test_client()
        resp = client.get("/api/events/calendar?hours=72")
        assert resp.status_code == 200
        payload = json.loads(resp.data)
        assert "events" in payload and "breaking" in payload and "vol_scale" in payload


def test_backtest_econ_blackout_parity():
    from backtesting.pipeline.engine import BacktestContext, detect_live_parity
    from backtesting.pipeline.strategies import Signals, Strategy

    class _AlwaysSignalStrat(Strategy):
        key = "always_test"
        GATE_POLICY = "agnostic"

        def generate(self, df):
            out = Signals.empty(len(df))
            out.direction[10] = 1
            out.direction[40] = 1
            out.conf[:] = 80.0
            out.grade[:] = 2
            out.risk_dist[:] = 0.0015
            out.tp_dist = np.full(len(df), 0.0030)
            return out

    times = pd.date_range("2026-06-01T10:00:00Z", periods=80, freq="15min", tz="UTC")
    close = np.linspace(1.1000, 1.1100, 80)
    df = pd.DataFrame({
        "time": times, "open": close, "high": close + 0.0005, "low": close - 0.0005,
        "close": close, "volume": np.full(80, 100.0), "spread": np.full(80, 0.0001),
    })

    # Place a critical event right on bar 11 open (signal bar 10 executes at bar 11 open)
    ev_utc = times[11].isoformat()
    strat = _AlwaysSignalStrat()
    ctx = BacktestContext(
        df, "EURUSD=X", strat, contract_size=100_000.0,
        aux_data={"econ_events": [{"event_utc": ev_utc, "impact_tier": "critical"}]},
    )
    res = ctx.run(enforce_econ_blackout=True)
    assert res["live_parity"] is True
    assert res["skipped"]["econ_blackout"] >= 1
    assert len(res["trades"]) == 1 and res["trades"][0]["i"] == 40
    lp, unsup = detect_live_parity(strat, ctx.signals(), ctx.base_cfg, aux_data=ctx.aux_data)
    assert lp is True and unsup == []


def test_news_trader_straddle_obeys_portfolio_risk_gate(monkeypatch):
    from intelligence.news_trader import NewsTrader
    import risk.portfolio_risk_engine as pre

    fake_risk = MagicMock()
    fake_risk.can_add_position.return_value = (False, "max portfolio heat exceeded")
    monkeypatch.setattr(pre, "get_portfolio_risk", lambda: fake_risk)

    fake_mt5_mod = MagicMock()
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5_mod)
    import brokers.mt5_agent as ma
    fake_agent = MagicMock()
    monkeypatch.setattr(ma, "get_mt5", lambda: fake_agent)

    nt = NewsTrader()
    nt._place_straddle_orders({
        "symbol": "EURUSD=X",
        "buy_entry": 1.1020, "sell_entry": 1.0980,
        "buy_sl": 1.0990, "sell_sl": 1.1010,
        "buy_tp": 1.1060, "sell_tp": 1.0940,
    })
    fake_risk.can_add_position.assert_called_once()
    fake_agent.ensure_connected.assert_not_called()
    fake_mt5_mod.order_send.assert_not_called()


def test_converter_rejects_df_index_timestamps_and_resolve_keeps_registry_name(tmp_path, monkeypatch):
    from intelligence.strategy_converter import verify_generated_strategy
    import core.strategy_registry as reg
    from backtesting.pipeline import strategies as strat_mod

    bad_idx_code = _GOOD_CAUSAL_CODE.replace(
        "c = df[\"close\"].to_numpy(float)",
        "hrs = pd.to_datetime(df.index).hour\n        c = df[\"close\"].to_numpy(float)",
    )
    ver = verify_generated_strategy(bad_idx_code)
    assert ver["ok"] is False and "RangeIndex" in ver["error"]

    # Backtest resolve('custom:<id>') must keep State/strategies.json['name'] instead of Python class name
    cid = "custom_nametest1"
    py_file = ROOT / "backtesting" / "strategies_custom" / f"{cid}.py"
    try:
        py_file.write_text(_GOOD_CAUSAL_CODE, encoding="utf-8")
        monkeypatch.setattr(reg, "STRATEGIES_FILE", tmp_path / "strategies.json")
        monkeypatch.setattr(reg, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
        reg.add_strategy({
            "id": cid,
            "name": "My Human Strategy Name",
            "adapter": f"custom:{cid}",
            "instruments": ["XAUUSD=X"],
            "timeframe": "5m",
        })
        _, info = strat_mod.resolve(f"custom:{cid}", "XAUUSD=X")
        assert info["name"] == "My Human Strategy Name"
    finally:
        if py_file.exists():
            py_file.unlink()


def test_converter_rejects_zero_signal_nan_strategy():
    from intelligence.strategy_converter import verify_generated_strategy

    zero_sig_code = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class ZeroSignalBrokenStrat(Strategy):
    key = "zero_sig_broken"
    TIMEFRAME = "5m"
    MARKET = "gold"
    INSTRUMENTS = ("XAUUSD=X",)
    GATE_POLICY = "agnostic"
    EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False}
    PARAMS = (ParamSpec("period", 14, 5, 30, 1, "int"),)

    def generate(self, df: pd.DataFrame) -> Signals:
        out = Signals.empty(len(df))
        # Broken RangeIndex vs DatetimeIndex reindex produces all NaNs -> 0 signals
        df_dt = df.set_index(pd.to_datetime(df["time"], utc=True))
        d15 = df_dt[["close"]].resample("15min").last().dropna()
        broken = pd.Series(df["close"].to_numpy()).reindex(d15.index).to_numpy()
        mask = np.isfinite(broken)
        if np.any(mask):
            out.direction[0] = 1
        return out
"""
    ver = verify_generated_strategy(zero_sig_code, timeframe="5m")
    assert ver["ok"] is False
    assert "0 signals" in ver["error"]


def test_new_strategy_council_payload_and_debate_no_truncation(monkeypatch):
    from intelligence.council_v2.debate_engine import DebateEngine

    long_code = _GOOD_CAUSAL_CODE + "\n" + ("# padding_comment_line_for_length_check\n" * 120) + "\n# TAIL_MARKER_PRESENT\n"
    assert len(long_code) > 4500

    with _stub_qs_deps(monkeypatch):
        import quant_server as qs
        payload = qs._build_new_strategy_council_payload({
            "id": "custom_test1",
            "name": "EHLR v2 Test",
            "instruments": ["XAUUSD=X"],
            "timeframe": "5m",
            "market": "gold",
            "risk_per_trade": 1.0,
            "max_positions": 1,
            "gate_policy": "agnostic",
            "execution_rules": {"use_bias": False, "use_mtf": False, "use_legacy_gates": False},
            "entry_conditions": "",
            "exit_conditions": "",
        }, code_snippet=long_code)

    assert "TAIL_MARKER_PRESENT" in payload["code_excerpt"]
    assert payload["risk_per_trade_pct"] == 1.0
    assert "1.0%" in payload["risk_per_trade_note"]
    assert "entry_conditions" not in payload
    assert payload["strategy_schema"]["tunable_params"][0]["name"] == "fast"

    captured_prompts = []

    class _FakeAgent:
        def _call(self, sys_p, user_p, max_tokens=700):
            captured_prompts.append((sys_p, user_p, max_tokens))
            return json.dumps({
                "stance": "approve",
                "recommendation": "proceed",
                "confidence": 82,
                "analysis": "Looks solid and causal.",
                "summary": "Looks solid and causal.",
                "key_points": ["Causal"],
                "suggested_changes": [],
            }), "mock"

    eng = DebateEngine.__new__(DebateEngine)
    eng._agents = {"QuantAnalyst": _FakeAgent(), "RiskManager": _FakeAgent(), "DevilsAdvocate": _FakeAgent()}
    eng._director = _FakeAgent()
    eng._last_result = None

    res = eng.review_strategy(payload)
    assert res["recommendation"] == "proceed"
    assert len(captured_prompts) == 4
    # Specialists receive full code beyond 4500 chars and CRAVE unit/causality grounding
    assert any("TAIL_MARKER_PRESENT" in u and "PERCENTAGE" in u and mt == 1000 for _, u, mt in captured_prompts[:3])


def test_converter_handles_unclosed_fence_and_keeps_source_on_syntax_repair():
    from intelligence.strategy_converter import _extract_python_code, convert_strategy_to_crave

    unclosed = "```python\nfrom backtesting.pipeline.strategies import Strategy\nclass X(Strategy):\n    pass"
    extracted = _extract_python_code(unclosed)
    assert not extracted.startswith("```")
    assert extracted.startswith("from backtesting.pipeline.strategies")

    repair_prompts = []

    def fake_llm(sys_p, user_p):
        repair_prompts.append(user_p)
        if len(repair_prompts) == 1:
            return "```python\nclass Broken(\n"
        return _GOOD_CAUSAL_CODE

    res = convert_strategy_to_crave(
        "SOURCE_RULE_MARKER_XYZ: Buy on 5m XAUUSD",
        name="Repair Test",
        llm_fn=fake_llm,
        max_repairs=1,
    )
    assert res["ok"] is True
    assert res["repair_attempts"] == 1
    assert "SOURCE_RULE_MARKER_XYZ" in repair_prompts[1]
    assert "unclosed parentheses" in repair_prompts[1]


def test_runner_child_candidate_clones_custom_adapter_and_delete_protects_shared_file(tmp_path, monkeypatch):
    import core.strategy_registry as reg
    from backtesting.pipeline import runner, strategies as strat_mod

    parent_id = "custom_parenttmp1"
    custom_dir = ROOT / "backtesting" / "strategies_custom"
    parent_py = custom_dir / f"{parent_id}.py"
    created_child_pys = []
    try:
        parent_py.write_text(_GOOD_CAUSAL_CODE, encoding="utf-8")
        monkeypatch.setattr(reg, "STRATEGIES_FILE", tmp_path / "strategies.json")
        monkeypatch.setattr(reg, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
        monkeypatch.setattr(runner.S, "COUNCIL_CREATE_CHILD", True)

        reg.add_strategy({
            "id": parent_id,
            "name": "Parent Custom Strat",
            "adapter": f"custom:{parent_id}",
            "instruments": ["XAUUSD=X"],
            "timeframe": "5m",
            "market": "gold",
            "gate_policy": "agnostic",
            "py_file": str(parent_py),
        })
        strat_obj, info = strat_mod.resolve(f"custom:{parent_id}", "XAUUSD=X")
        job = {"id": "bt_test_1", "strategy_ref": f"custom:{parent_id}", "symbol": "XAUUSD=X", "lineage_id": parent_id}
        cid = runner._child_candidate(job, strat_obj, info, [{"param": "fast", "value": 9, "rationale": "smooth"}], {})
        assert cid is not None

        child_entry = reg.get_strategy(cid)
        assert child_entry is not None
        assert child_entry["adapter"] == f"custom:{cid}"
        assert child_entry["timeframe"] == "5m"
        assert child_entry["params"]["fast"] == 9
        child_py = custom_dir / f"{cid}.py"
        assert child_py.exists()
        created_child_pys.append(child_py)

        # Resolved child carries tuned parameter and is backtestable
        bt = {x["id"]: x for x in strat_mod.list_backtestable()}
        assert bt[cid]["backtestable"] is True
        assert bt[cid]["kind"] == "custom"
        r_strat, _ = strat_mod.resolve(cid, "XAUUSD=X")
        assert r_strat.params["fast"] == 9

        # Shared-file protection: if a second entry references parent_py, deleting one must keep parent_py
        reg.add_strategy({
            "id": "shared_alias",
            "name": "Shared Alias",
            "adapter": f"custom:{parent_id}",
            "py_file": str(parent_py),
        })
        del_res = reg.delete_strategy("shared_alias")
        assert del_res["ok"] is True
        assert del_res["deleted_file"] is None
        assert parent_py.exists()
    finally:
        if parent_py.exists():
            parent_py.unlink()
        for cp in created_child_pys:
            if cp.exists():
                cp.unlink()

