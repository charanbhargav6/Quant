import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtesting.mt5_tester import parse_mt5_html_report
from backtesting.pipeline import engine, phases as P
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, is_param_tunable


def test_is_param_tunable_skips_switches_and_inactive_ea_groups():
    base = {
        "StopCalcMode": 2,
        "StopValue": 1.0,
        "TargetCalcMode": 0,
        "TargetValue": 0.0,
        "BeCalcMode": 0,
        "BeTriggerValue": 400.0,
        "TslCalcMode": 0,
        "TslValue": 200.0,
        "IsClose": 1,
        "MaxTrades": 1,
        "MaxBuy": 1,
        "TimeStartHour": 3,
        "TimeEndHour": 6,
        "server_dst_mode": 2,
    }
    specs = [
        ParamSpec("StopCalcMode", 2, 0, 3, 1, "int"),
        ParamSpec("StopValue", 1.0, 0.2, 5.0, 0.2, "float"),
        ParamSpec("TargetCalcMode", 0, 0, 3, 1, "int"),
        ParamSpec("TargetValue", 0.0, 0.0, 100.0, 5.0, "float"),
        ParamSpec("BeCalcMode", 0, 0, 2, 1, "int"),
        ParamSpec("BeTriggerValue", 400.0, 50.0, 1000.0, 50.0, "float"),
        ParamSpec("TslCalcMode", 0, 0, 2, 1, "int"),
        ParamSpec("TslValue", 200.0, 50.0, 1000.0, 50.0, "float"),
        ParamSpec("IsClose", 1, 0, 1, 1, "int"),
        ParamSpec("MaxTrades", 1, 0, 10, 1, "int"),
        ParamSpec("MaxBuy", 1, 0, 10, 1, "int"),
        ParamSpec("TimeStartHour", 3, 0, 10, 1, "int"),
        ParamSpec("TimeEndHour", 6, 4, 12, 1, "int"),
        ParamSpec("server_dst_mode", 2, 0, 2, 1, "int"),
        ParamSpec("explicit_off", 5.0, 1.0, 10.0, 1.0, "float", tunable=False),
    ]
    tunable_names = {s.name for s in specs if is_param_tunable(s, base)}
    assert tunable_names == {"StopValue", "TimeStartHour", "TimeEndHour"}


def test_sandbox_forwards_broker_meta_in_generate_with_context():
    src = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class MetaProbeStrategy(Strategy):
    TIMEFRAME = "1h"
    AUX_TIMEFRAMES = ("15m",)
    GATE_POLICY = "agnostic"
    PARAMS = (
        ParamSpec("server_dst_mode", 1.0, 0.0, 2.0, 1.0, "int", tunable=False),
    )
    def generate_with_context(self, df: pd.DataFrame, ctx: dict) -> Signals:
        out = Signals.empty(len(df))
        rule = str((ctx.get("meta") or {}).get("server_dst_rule") or "")
        if len(df) > 2 and rule == "us":
            out.direction[1] = 1
            out.conf[1] = 80.0
            out.grade[1] = 2
        return out
    def generate(self, df: pd.DataFrame) -> Signals:
        return Signals.empty(len(df))
"""
    from backtesting.pipeline.strategies import build_sandboxed_strategy_from_source

    strat, _ = build_sandboxed_strategy_from_source(src, symbol="XAUUSD=X", persistent=False)
    t15 = pd.date_range("2026-03-10", periods=40, freq="15min", tz="UTC")
    df15 = pd.DataFrame({"time": t15, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 100.0, "spread": 0.02})
    t1h = pd.date_range("2026-03-10", periods=10, freq="1h", tz="UTC")
    df1h = pd.DataFrame({"time": t1h, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 400.0, "spread": 0.02})
    ctx = engine.BacktestContext(
        df1h, "XAUUSD=X", strat, contract_size=100.0, bar_minutes=60,
        aux_data={"__tf__:15m": df15}, meta={"server_dst_rule": "us", "server_utc_offset_winter": 2.0},
    )
    sig = ctx.signals()
    assert int(sig.direction[1]) == 1


def test_parse_mt5_html_report_utf16(tmp_path):
    html = """<html><body><table>
    <tr><td>Initial Deposit:</td><td>5000.00</td></tr>
    <tr><td>Total Net Profit:</td><td>1000.00</td></tr>
    <tr><td>Profit Factor:</td><td>1.75</td></tr>
    <tr><td>Time</td><td>Deal</td><td>Symbol</td><td>Type</td><td>Direction</td><td>Volume</td><td>Price</td><td>Order</td><td>Commission</td><td>Swap</td><td>Profit</td><td>Balance</td><td>Comment</td></tr>
    <tr><td>2026.01.05 08:23:42</td><td>2</td><td>GOLD</td><td>buy</td><td>in</td><td>0.05</td><td>4420.84</td><td>2</td><td>0.00</td><td>0.00</td><td>0.00</td><td>5000.00</td><td></td></tr>
    <tr><td>2026.01.05 18:55:00</td><td>3</td><td>GOLD</td><td>sell</td><td>out</td><td>0.05</td><td>4452.50</td><td>3</td><td>-1.00</td><td>0.00</td><td>158.30</td><td>5157.30</td><td>close</td></tr>
    </table></body></html>"""
    p = tmp_path / "mt5_report.html"
    p.write_bytes(html.encode("utf-16"))
    res = parse_mt5_html_report(p, risk_frac=0.05, deposit=5000.0, symbol="XAUUSD=X")
    assert res["ok"] is True
    assert len(res["trades"]) == 1
    tr = res["trades"][0]
    assert tr["d"] == 1
    assert tr["ep"] == pytest.approx(4420.84)
    assert tr["xp"] == pytest.approx(4452.50)
    assert tr["balance_after"] == pytest.approx(5157.30)
    assert res["summary"]["mt5_profit_factor"] == pytest.approx(1.75)


def test_ui_token_and_capabilities_endpoints(tmp_path, monkeypatch):
    from flask import Flask
    from core import backtest_endpoints as be
    from backtesting.pipeline import settings as S

    app = Flask(__name__)
    monkeypatch.setattr(S, "ROOT", tmp_path)
    tok = be._load_or_create_local_ui_token()
    assert len(tok) >= 24
    # Re-reading returns the persisted token cleanly
    assert be._load_or_create_local_ui_token() == tok

    # Prevent JobManager background thread from spawning during test
    monkeypatch.setattr(be.JobManager, "start", lambda self: None)
    be.register_backtest_routes(app)

    @app.route("/api/ui_token", methods=["GET"])
    def _ui_tok():
        return {"ok": True, "token": be.get_local_ui_token()}

    client = app.test_client()
    r_tok = client.get("/api/ui_token")
    assert r_tok.status_code == 200
    assert r_tok.get_json()["ok"] is True

    r_cap = client.get("/api/backtests/capabilities")
    assert r_cap.status_code == 200
    cap = r_cap.get_json()
    assert isinstance(cap["strategies"], list)
    for item in cap["strategies"]:
        if item.get("name") == "Prop EA" and item.get("symbol_timeframes"):
            assert item["symbol_timeframes"].get("XAUUSD=X") == "5m"
            assert item["symbol_risk_pct"].get("XAUUSD=X") == pytest.approx(5.0)


def test_build_equity_timeline_dual_cost_and_is_oos():
    from backtesting.pipeline.report import build_equity_timeline

    base_ns = int(pd.Timestamp("2026-01-05T00:00:00Z").as_unit("ns").value)
    day_ns = 86_400 * 10**9
    is_cost = [
        {"t": base_ns, "x": base_ns + day_ns, "r": 0.9, "rg": 1.0, "pnl_usd": 450.0, "equity_after": 10450.0},
        {"t": base_ns + 2 * day_ns, "x": base_ns + 3 * day_ns, "r": 0.85, "rg": 1.0, "pnl_usd": 444.0, "equity_after": 10894.0},
    ]
    is_nc = [
        {"t": base_ns, "x": base_ns + day_ns, "r": 1.0, "rg": 1.0, "pnl_usd": 500.0, "equity_after": 10500.0},
        {"t": base_ns + 2 * day_ns, "x": base_ns + 3 * day_ns, "r": 1.0, "rg": 1.0, "pnl_usd": 525.0, "equity_after": 11025.0},
    ]
    oos_cost = [
        {"t": base_ns + 5 * day_ns, "x": base_ns + 6 * day_ns, "r": 0.9, "rg": 1.0, "pnl_usd": 490.0, "equity_after": 11384.0},
    ]
    oos_nc = [
        {"t": base_ns + 5 * day_ns, "x": base_ns + 6 * day_ns, "r": 1.0, "rg": 1.0, "pnl_usd": 551.25, "equity_after": 11576.25},
    ]

    tl = build_equity_timeline(
        is_cost, is_nc,
        oos_trades_cost=oos_cost, oos_trades_nocost=oos_nc,
        deposit=10_000.0, risk=0.05, oos_source="holdout",
    )
    assert tl["has_dual"] is True
    assert tl["has_oos"] is True
    assert tl["oos_source"] == "holdout"
    assert tl["is_trades"] == 2
    assert tl["oos_trades"] == 1
    assert tl["split_idx"] == 3
    assert tl["points"][3]["phase"] == "OOS"
    assert tl["points"][3]["is_boundary"] is True
    assert tl["final_nocost_usd"] > tl["final_net_usd"]
    assert tl["cost_drag_usd"] > 0


def test_render_firm_html_dual_chart_and_empty_diagnostic():
    from backtesting.pipeline.report import build_equity_timeline, render_firm_html

    base_ns = int(pd.Timestamp("2026-02-01T00:00:00Z").as_unit("ns").value)
    day_ns = 86_400 * 10**9
    tl = build_equity_timeline(
        [{"t": base_ns, "x": base_ns + day_ns, "r": 1.2, "rg": 1.4, "pnl_usd": 120.0, "equity_after": 10120.0},
         {"t": base_ns + day_ns, "x": base_ns + 2 * day_ns, "r": 0.8, "rg": 1.0, "pnl_usd": 80.0, "equity_after": 10200.0}],
        [{"t": base_ns, "x": base_ns + day_ns, "r": 1.4, "rg": 1.4, "pnl_usd": 140.0, "equity_after": 10140.0},
         {"t": base_ns + day_ns, "x": base_ns + 2 * day_ns, "r": 1.0, "rg": 1.0, "pnl_usd": 100.0, "equity_after": 10240.0}],
        oos_trades_cost=[{"t": base_ns + 3 * day_ns, "x": base_ns + 4 * day_ns, "r": 0.9, "rg": 1.0, "pnl_usd": 90.0, "equity_after": 10290.0}],
        oos_trades_nocost=[{"t": base_ns + 3 * day_ns, "x": base_ns + 4 * day_ns, "r": 1.0, "rg": 1.0, "pnl_usd": 100.0, "equity_after": 10340.0}],
        deposit=10_000.0, risk=0.01, oos_source="holdout",
    )
    rep = {
        "generated_at": "2026-12-31T00:00:00Z",
        "metadata": {
            "job_id": "bt_test_html", "strategy_name": "DualTest", "symbol": "XAUUSD=X",
            "timeframe": "5m", "verdict": "ROBUST", "verdict_detail": "All phases passed.",
            "friction_profile": "ecn", "live_parity": True,
        },
        "trade_breakdown": {
            "overall": {"trades": 3, "wins": 3, "losses": 0, "win_rate_pct": 100.0, "total_r": 2.9, "expectancy_r": 0.967, "profit_factor": 999.0, "avg_win_r": 0.967, "avg_loss_r": 0.0, "return_pct": 2.9, "net_profit_usd": 290.0, "max_dd_pct": 0.0, "mtm_max_dd_pct": 0.0, "sharpe": 3.1},
            "longs": {"trades": 2, "wins": 2, "losses": 0, "win_rate_pct": 100.0, "total_r": 2.0, "expectancy_r": 1.0, "profit_factor": 999.0, "avg_win_r": 1.0, "avg_loss_r": 0.0, "return_pct": 2.0},
            "shorts": {"trades": 1, "wins": 1, "losses": 0, "win_rate_pct": 100.0, "total_r": 0.9, "expectancy_r": 0.9, "profit_factor": 999.0, "avg_win_r": 0.9, "avg_loss_r": 0.0, "return_pct": 0.9},
        },
        "capital_and_leverage_suitability": {
            "tested_deposit_usd": 10000.0, "tested_leverage": 100, "minimum_viable_capital_usd": 500.0,
            "recommended_capital_usd": 5000.0, "recommended_leverage": 50, "max_safe_leverage": 100,
            "worst_expected_dd_pct": 3.2, "prop_firm_10pct_dd_compatible": True, "sizing_note": "OK",
        },
        "is_oos": {"is_pct": 70, "is_metrics": {"trades": 2}},
        "holdout": {"status": "PASS", "metrics": {"trades": 1}},
        "monte_carlo": {"status": "pass", "metrics": {"dd_hist": {"edges_pct": [0.0, 5.0, 10.0], "block_counts": [80, 20], "iid_counts": [85, 15]}}},
        "wfo": {"status": "pass", "metrics": {"wfe": 0.8}, "windows": []},
        "sensitivity": {"status": "pass", "metrics": {}, "multiple_testing": {"dsr": {"dsr": 0.98, "n_trials": 1}, "pbo": {"pbo": 0.1}}},
        "robustness_scorecard": {"total": 88.5, "grade": "INSTITUTIONAL", "components": {"Edge": {"score": 0.9, "weight": 30, "points": 27.0}}},
        "equity_timeline": tl,
        "equity_curve": [],
    }
    html = render_firm_html(rep)
    assert "With Costs (Net):" in html
    assert "Without Costs (Gross):" in html
    assert "IS | Holdout OOS" in html
    assert "<svg viewBox=" in html

    # Empty-trade diagnostic HTML should not feel blank
    rep_empty = {**rep, "equity_timeline": {"points": []}, "equity_curve": [], "metadata": {**rep["metadata"], "verdict": "ERROR", "verdict_detail": "TimeoutError: Sandbox exceeded"}}
    html_empty = render_firm_html(rep_empty)
    assert "No executed trades recorded" in html_empty
    assert "TimeoutError: Sandbox exceeded" in html_empty


def test_dashboard_delete_invalidation_and_ui_wiring():
    root = Path(__file__).resolve().parents[1] / "dashboard"
    idx_txt = (root / "index.html").read_text(encoding="utf-8")
    bt_txt = (root / "js" / "pages" / "backtest-page.js").read_text(encoding="utf-8")
    csel_txt = (root / "js" / "components" / "crave-select.js").read_text(encoding="utf-8")

    # Confirm confirmDeleteStrategy invalidates cached getStrategies before reloading
    fn_start = idx_txt.index("async function confirmDeleteStrategy(sid)")
    fn_body = idx_txt[fn_start:fn_start + 1400]
    assert "DS.invalidate('getStrategies')" in fn_body
    assert "BacktestPage.refreshCaps" in fn_body

    # Check CraveSelect and Chart.js interactive canvases are wired
    assert 'src="js/components/crave-select.js"' in idx_txt
    assert "craveThemeChanged" in idx_txt
    assert "bt-eq-canvas" in bt_txt
    assert "bt-mc-fan-canvas" in bt_txt
    assert "bt-mc-hist-canvas" in bt_txt
    assert "bt-wfo-canvas" in bt_txt
    assert "bt-holdout-isolate" in bt_txt
    assert "CraveSelect" in csel_txt

