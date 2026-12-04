"""P4 unit tests: strategy exits/entries, Ask short triggers, swap, conservative intrabar, extended causality, live-parity."""
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.strategies import Signals, Strategy, causality_check


def _bars(n: int = 80, start: str = "2025-06-02T00:00:00Z", freq: str = "1h"):
    times = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    return pd.DataFrame({
        "time": times,
        "open": np.full(n, 100.0),
        "high": np.full(n, 100.2),
        "low": np.full(n, 99.8),
        "close": np.full(n, 100.0),
        "volume": np.full(n, 200.0),
        "spread": np.full(n, 0.2),
    })


def test_conservative_stop_before_target_on_ambiguous_bar():
    df = _bars(30)
    # Entry at bar 6 (signal at bar 5, entry=100.0, r=1.0 -> SL=99.0, TP=101.0).
    # Bar 7 hits BOTH high=103.0 AND low=98.5 -> conservative rule must exit at SL (-1R), NOT TP!
    df.loc[7, "high"] = 103.0
    df.loc[7, "low"] = 98.5

    class _BothHit(Strategy):
        key = "both_hit"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), np.nan)
            out.direction[5] = 1
            out.risk_dist[5] = 1.0
            out.tp_dist[5] = 1.0
            return out

    ctx = BacktestContext(df, "EURUSD=X", _BothHit(), contract_size=1000.0, bar_minutes=60)
    res = ctx.run(apply_costs=False)
    assert res["live_parity"] is False
    assert "tp_dist" in res["unsupported_live_features"]
    assert len(res["trades"]) == 1
    assert res["trades"][0]["o"] == "sl"
    assert res["trades"][0]["rg"] == -1.0


def test_exit_signal_eod_flatten_limit_reversal_size_mult_and_trailing():
    # Signal 1 at bar 5 (Limit buy @ 99.5, fills at bar 7 low=99.4, exits via exit_signal at bar 9 open=101.0, size_mult=2.0)
    df = _bars(60, start="2025-06-02T00:00:00Z", freq="1h")
    df.loc[7, ["open", "low", "close"]] = [100.0, 99.4, 100.2]
    df.loc[8, ["open", "high", "low", "close"]] = [100.3, 101.2, 100.1, 101.0]
    df.loc[9, ["open", "high", "low", "close"]] = [101.0, 101.2, 100.9, 101.1]
    # Next signal at bar 12 buys market -> reversed at bar 15 by short signal!
    df.loc[15, ["open", "high", "low", "close"]] = [102.0, 102.1, 101.8, 101.9]

    class _CustomExec(Strategy):
        key = "custom_exec"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        def generate(self, d):
            n = len(d)
            out = Signals.empty(n)
            out.exit_signal = np.zeros(n, dtype=np.int8)
            out.order_type = np.zeros(n, dtype=np.int8)
            out.limit_price = np.full(n, np.nan)
            out.size_mult = np.ones(n, dtype=float)
            out.eod_flatten = np.zeros(n, dtype=np.int8)

            # Pending buy limit filled at bar 7, exited by exit_signal[8] at bar 9 open
            out.direction[5] = 1
            out.order_type[5] = 1
            out.limit_price[5] = 99.5
            out.risk_dist[5] = 2.0
            out.size_mult[5] = 2.0
            out.exit_signal[8] = 1  # close longs at bar 9 open

            # Market buy at bar 12 -> reversed by sell at bar 14 (executes bar 15 open), EOD flattened at end of day (bar 23)
            out.direction[12] = 1
            out.risk_dist[12] = 5.0
            out.direction[14] = -1
            out.risk_dist[14] = 5.0
            out.eod_flatten[14] = 1
            return out

    ctx = BacktestContext(df, "EURUSD=X", _CustomExec(), contract_size=1000.0, bar_minutes=60)
    res = ctx.run(apply_costs=False)
    trs = res["trades"]
    assert res["live_parity"] is False
    assert set(res["unsupported_live_features"]) >= {"exit_signal", "limit_price", "size_mult", "reverse_on_signal", "eod_flatten"}
    assert trs[0]["o"] == "signal_exit"
    assert trs[0]["ep"] == 99.5 and trs[0]["xp"] == 101.0
    assert trs[0]["size_mult"] == 2.0
    assert trs[0]["rg"] == round(((101.0 - 99.5) / 2.0) * 2.0, 4)
    assert trs[1]["o"] == "reversal"
    assert trs[2]["o"] == "eod_flatten"


def test_ask_side_short_stop_and_triple_wednesday_swap():
    # Create bars around Wednesday->Thursday rollover
    df = _bars(50, start="2025-06-04T20:00:00Z", freq="1h")  # Wed 20:00 UTC -> Thu+
    # Short entry at bar 3 (23:00 UTC Wed) entry=100.0, SL=102.0 (r=2.0), spread=0.3 (cost/r = 0.1875 < 0.35).
    # At bar 5, BID high is only 101.8 (< 102.0), so Bid chart NEVER touches 102.0,
    # BUT Ask = 101.8 + 0.3 = 102.1 >= 102.0 -> MUST trigger short stop when ask_short_triggers=True!
    df["spread"] = 0.3
    df.loc[5, "high"] = 101.8

    class _ShortEntry(Strategy):
        key = "short_entry"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.direction[2] = -1
            out.risk_dist[2] = 2.0
            return out

    ctx = BacktestContext(df, "EURUSD=X", _ShortEntry(), contract_size=1000.0, bar_minutes=60)
    res_bid_only = ctx.run(ask_short_triggers=False)
    assert len(res_bid_only["trades"]) == 1
    assert res_bid_only["trades"][0]["o"] != "sl" or res_bid_only["trades"][0]["xb"] > 5

    res_ask = ctx.run(ask_short_triggers=True, swap_short_per_day_r=0.05, triple_wednesday_swap=True)
    tr = res_ask["trades"][0]
    assert tr["o"] == "sl"
    assert tr["xb"] == 5
    # Entry Wed 23:00 -> Exit Thu 01:00 counts 3x Wednesday swap rollover (0.15R + slippage)
    assert tr["c"] >= 0.15


def test_extended_causality_guard_catches_lookahead_in_tp_limit_exit_and_size():
    df = _bars(120, freq="1h")
    rng = np.random.default_rng(9)
    df["close"] = 100.0 + np.cumsum(rng.normal(0.0, 0.5, 120))

    for bad_field in ("tp_dist", "limit_price", "exit_signal", "size_mult"):
        class _Leaker(Strategy):
            key = f"leak_{bad_field}"
            GATE_POLICY = "agnostic"
            def __init__(self, field_name=bad_field):
                super().__init__()
                self.field_name = field_name
            def generate(self, d):
                n = len(d)
                out = Signals.empty(n)
                fut = d["close"].shift(-2).fillna(d["close"]).to_numpy()
                for j in range(30, n, 10):
                    out.direction[j] = 1
                if self.field_name == "tp_dist":
                    out.tp_dist = np.abs(fut - d["close"].to_numpy()) + 0.5
                elif self.field_name == "limit_price":
                    out.order_type = np.ones(n, dtype=np.int8)
                    out.limit_price = fut
                elif self.field_name == "exit_signal":
                    out.exit_signal = np.where(fut > d["close"].to_numpy(), 1, 0).astype(np.int8)
                elif self.field_name == "size_mult":
                    out.size_mult = np.where(fut > d["close"].to_numpy(), 2.0, 0.5)
                return out

        cz = causality_check(_Leaker(), df, n_samples=20, bar_minutes=60)
        assert cz["ok"] is False, f"Causality guard missed lookahead in {bad_field}!"
        detected = {f for item in cz["details"] for f in item.get("fields", [])}
        assert bad_field in detected


def test_bt_promote_symbol_blocks_backtest_only_runs(tmp_path, monkeypatch):
    from flask import Flask
    from backtesting.pipeline import settings as S, store
    from core.backtest_endpoints import register_backtest_routes

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_p4.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    jid = store.create_job("strat_bt_only", "EURUSD=X", 180, {}, name="BT Only")
    store.update_job(
        jid, status="completed", verdict="ROBUST",
        summary={"live_parity": False, "backtest_only": True, "unsupported_live_features": ["trail_atr_mult"]},
        provenance={"live_parity": False, "backtest_only": True, "unsupported_live_features": ["trail_atr_mult"]},
    )

    app = Flask(__name__)
    register_backtest_routes(app)
    resp = app.test_client().post(f"/api/backtests/{jid}/promote_symbol")
    assert resp.status_code == 422
    assert "Backtest-only" in resp.get_json()["error"]


def test_pyramiding_max_open_independent_units_and_mtm():
    from backtesting.pipeline.engine import summarize
    # 40 hourly bars: uptrend across bars 4..18, dip at bar 12, then channel stop exit at bar 18
    n = 40
    times = pd.date_range("2025-06-02T00:00:00Z", periods=n, freq="1h", tz="UTC")
    c = np.full(n, 100.0)
    c[4:18] = np.linspace(100.5, 114.5, 14)
    c[12] = 104.0  # temporary dip while 3 units are already open (MTM check)
    c[18:] = 106.0
    o = np.r_[100.0, c[:-1]]
    h = np.maximum(o, c) + 0.3
    l = np.minimum(o, c) - 0.3
    df = pd.DataFrame({"time": times, "open": o, "high": h, "low": l, "close": c,
                       "volume": np.full(n, 200.0), "spread": np.full(n, 0.1)})

    class _PyramidStrat(Strategy):
        key = "pyr_test"
        GATE_POLICY = "agnostic"
        EXECUTION_RULES = {"max_open": 3}
        def generate(self, d):
            out = Signals.empty(len(d))
            out.exit_stop_px = np.full(len(d), np.nan)
            # 4 consecutive buy signals at bars 4, 6, 8, 10 -> 4th must hit max_open=3!
            for j in (4, 6, 8, 10):
                out.direction[j] = 1
                out.risk_dist[j] = 8.0
            out.exit_stop_px[17] = 107.0  # triggers channel_exit on bar 18 for all 3 open units
            return out

    ctx = BacktestContext(df, "EURUSD=X", _PyramidStrat(), contract_size=100.0, bar_minutes=60)
    res = ctx.run(apply_costs=False)
    assert res["skipped"]["position_open"] == 1
    assert len(res["trades"]) == 3
    # Entries at bar 5, 7, 9 all exited at bar 18 via channel_exit
    assert [t["e"] for t in res["trades"]] == [5, 7, 9]
    assert all(t["xb"] == 18 and t["o"] == "channel_exit" for t in res["trades"])
    assert res["trades"][0]["ep"] < res["trades"][1]["ep"] < res["trades"][2]["ep"]

    # Overlapping 3-unit dip at bar 12 produces larger MTM drawdown than any single unit
    m = summarize(res["trades"], ctx=ctx)
    assert m["mtm_max_dd_r"] > 0.5
    assert m["exposure_pct"] > 0.0
