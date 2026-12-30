"""Tests for DST broker time, multi-timeframe AUX_TIMEFRAMES, pending/OCO execution, and .set precision detection."""
import numpy as np
import pandas as pd

from backtesting.pipeline.engine import BacktestContext, detect_live_parity
from backtesting.pipeline.strategies import (
    ParamSpec,
    Signals,
    Strategy,
    broker_server_time,
    build_sandboxed_strategy_from_source,
    causality_check,
)
from core.set_parser import infer_precision_timeframe, normalize_timeframe_label, parse_set_text
from intelligence.strategy_converter import verify_generated_strategy


def test_broker_server_time_dst_modes():
    ts = pd.to_datetime(
        ["2026-01-05 01:05:00Z", "2026-07-02 00:05:00Z", "2026-12-04 01:05:00Z"],
        utc=True,
    )
    eu = broker_server_time(ts, offset_h=2, dst_mode=1)
    assert list(eu.dt.hour) == [3, 3, 3]
    assert list(eu.dt.minute) == [5, 5, 5]

    fixed = broker_server_time(ts, offset_h=2, dst_mode=0)
    assert list(fixed.dt.hour) == [3, 2, 3]

    us = broker_server_time(ts, offset_h=-5, dst_mode=2)
    assert list(us.dt.hour) == [20, 20, 20]  # Jan 05 01:05-5h=20:05 prev day, Jul 02 00:05-4h=20:05, Dec 04 01:05-5h=20:05


def test_aux_timeframes_sandbox_causality_and_live_parity():
    src = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, broker_server_time

class MTFBoxBreakout(Strategy):
    TIMEFRAME = "1h"
    AUX_TIMEFRAMES = ("5m",)
    MARKET = "gold"
    INSTRUMENTS = ("XAUUSD=X",)
    GATE_POLICY = "agnostic"
    EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "enforce_kill_zones": False, "min_rr": 0.0, "max_open": 1}
    PARAMS = (
        ParamSpec("server_utc_offset_h", 2.0, -12.0, 14.0, 1.0, "int"),
        ParamSpec("server_dst_mode", 1.0, 0.0, 2.0, 1.0, "int"),
        ParamSpec("TimeStartHour", 3.0, 0.0, 23.0, 1.0, "int"),
        ParamSpec("TimeStartMin", 5.0, 0.0, 59.0, 1.0, "int"),
        ParamSpec("TimeEndHour", 6.0, 0.0, 23.0, 1.0, "int"),
        ParamSpec("TimeEndMin", 5.0, 0.0, 59.0, 1.0, "int"),
        ParamSpec("TimeCloseHour", 18.0, 0.0, 23.0, 1.0, "int"),
        ParamSpec("TimeCloseMin", 55.0, 0.0, 59.0, 1.0, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        return self.generate_with_context(df, {"tf": {"5m": df}, "htf": {}, "aux": {}})

    def generate_with_context(self, df: pd.DataFrame, ctx: dict) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        if n == 0:
            return out
        off = int(self.params.get("server_utc_offset_h", 2))
        dst = int(self.params.get("server_dst_mode", 1))
        sub_df = (ctx.get("tf") or {}).get("5m")
        if sub_df is None or sub_df.empty:
            sub_df = df
            sub_step = pd.Timedelta(minutes=60)
        else:
            sub_step = pd.Timedelta(minutes=5)

        p_open = pd.to_datetime(df["time"], utc=True)
        p_close = p_open + pd.Timedelta(minutes=60)
        s_open = pd.to_datetime(sub_df["time"], utc=True)
        s_close = s_open + sub_step
        s_srv = broker_server_time(s_open, offset_h=off, dst_mode=dst)
        p_srv = broker_server_time(p_open, offset_h=off, dst_mode=dst)

        s_hi = sub_df["high"].to_numpy(float)
        s_lo = sub_df["low"].to_numpy(float)
        s_day = s_srv.dt.floor("D").to_numpy()
        s_min = (s_srv.dt.hour * 60 + s_srv.dt.minute).to_numpy()
        s_cns = s_close.dt.as_unit("ns").astype("int64").to_numpy()

        p_hi = df["high"].to_numpy(float)
        p_lo = df["low"].to_numpy(float)
        p_day = p_srv.dt.floor("D").to_numpy()
        p_min = (p_srv.dt.hour * 60 + p_srv.dt.minute).to_numpy()
        p_cns = p_close.dt.as_unit("ns").astype("int64").to_numpy()

        s_m = int(self.params.get("TimeStartHour", 3)) * 60 + int(self.params.get("TimeStartMin", 5))
        e_m = int(self.params.get("TimeEndHour", 6)) * 60 + int(self.params.get("TimeEndMin", 5))
        c_m = int(self.params.get("TimeCloseHour", 18)) * 60 + int(self.params.get("TimeCloseMin", 55))

        out.exit_signal = np.zeros(n, dtype=int)
        k = 0
        m = len(sub_df)
        cur_day = None
        rh = -np.inf
        rl = np.inf
        traded = False
        sub_day_cur = None

        for i in range(n):
            d_i = p_day[i]
            if cur_day != d_i:
                cur_day = d_i
                rh = -np.inf
                rl = np.inf
                traded = False
            while k < m and s_cns[k] <= p_cns[i]:
                sd_k = s_day[k]
                if sub_day_cur != sd_k:
                    sub_day_cur = sd_k
                    if sd_k == d_i:
                        rh = -np.inf
                        rl = np.inf
                if sd_k == d_i and s_m <= s_min[k] < e_m:
                    rh = max(rh, s_hi[k])
                    rl = min(rl, s_lo[k])
                k += 1
            if p_min[i] >= c_m:
                out.exit_signal[i] = 2
                continue
            if not traded and p_min[i] >= e_m and rh > rl:
                if p_hi[i] >= rh:
                    out.direction[i] = 1
                    out.conf[i] = 80.0
                    out.grade[i] = 2
                    out.risk_dist[i] = max(0.05, rh * 0.01)
                    traded = True
                elif p_lo[i] <= rl:
                    out.direction[i] = -1
                    out.conf[i] = 80.0
                    out.grade[i] = 2
                    out.risk_dist[i] = max(0.05, rl * 0.01)
                    traded = True
        return out
"""
    ver = verify_generated_strategy(src, timeframe="1h")
    assert ver["ok"] is True, f"{ver.get('error')} | {ver}"
    assert ver["live_parity"] is True, ver
    assert ver["unsupported_live_features"] == []
    assert ver["metadata"].get("aux_timeframes") == ["5m"]

    strat, _ = build_sandboxed_strategy_from_source(src, symbol="XAUUSD=X", persistent=True)
    # Construct 10 days of 5m + 1h bars where 03:05 spike occurs in 03:05..03:55
    t5 = pd.date_range("2026-07-02 00:00", periods=10 * 288, freq="5min", tz="UTC")
    base = 4000.0 + np.zeros(len(t5))
    hi5 = base + 5.0
    lo5 = base - 5.0
    # At 03:10 UTC (=06:10 server DST, after 06:05!) push breakout on all days
    srv = broker_server_time(t5, offset_h=2, dst_mode=1)
    srv_min = (srv.dt.hour * 60 + srv.dt.minute).to_numpy()
    hi5[srv_min == 370] = 4050.0
    df5 = pd.DataFrame({
        "time": t5, "open": base, "high": hi5, "low": lo5, "close": base + 1.0,
        "volume": np.full(len(t5), 100.0), "spread": np.full(len(t5), 0.2),
    })
    df1h = df5.set_index("time").resample("1h").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "spread": "mean"
    }).dropna().reset_index()

    aux = {"__tf__:5m": df5}
    cz = causality_check(strat, df1h, n_samples=4, bar_minutes=60, aux_data=aux)
    assert cz["ok"] is True, cz
    assert cz["mismatches"] == 0

    ctx = BacktestContext(df1h, "XAUUSD=X", strat, contract_size=100.0, bar_minutes=60, aux_data=aux)
    res = ctx.run()
    assert res["live_parity"] is True
    assert len(res["trades"]) >= 5


def test_pending_cancel_and_oco_bracket():
    class _PendingStrat(Strategy):
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []
        PENDING_TTL_BARS = 8
        EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "enforce_kill_zones": False, "min_rr": 0.0}

        def __init__(self, params=None, use_oco=True, **meta):
            super().__init__(params=params, **meta)
            self.use_oco = use_oco

        def with_params(self, **kw):
            return type(self)(params={**self.params, **kw}, use_oco=self.use_oco, **self.meta)

        def generate(self, df):
            n = len(df)
            out = Signals.empty(n)
            out.order_type = np.zeros(n, dtype=np.int8)
            out.limit_price = np.full(n, np.nan)
            out.exit_signal = np.zeros(n, dtype=int)
            if self.use_oco:
                out.alt_order_type = np.zeros(n, dtype=np.int8)
                out.alt_limit_price = np.full(n, np.nan)
                out.alt_risk_dist = np.full(n, np.nan)
            # Bar 3: queue Buy Stop @ 105 (and Sell Stop @ 95 if OCO)
            out.direction[3] = 1
            out.conf[3] = 85.0
            out.grade[3] = 2
            out.risk_dist[3] = 2.0
            out.order_type[3] = 2
            out.limit_price[3] = 105.0
            if self.use_oco:
                out.alt_order_type[3] = 2
                out.alt_limit_price[3] = 95.0
                out.alt_risk_dist[3] = 2.0
            # Bar 6: exit_signal=2 cancels resting pending orders if single-leg unfilled
            out.exit_signal[6] = 2
            return out

    t = pd.date_range("2026-07-02 00:00", periods=15, freq="1h", tz="UTC")
    o = np.full(15, 100.0)
    h = np.full(15, 102.0)
    l = np.full(15, 98.0)
    c = np.full(15, 100.0)
    # Bar 5 hits Buy Stop (105); Bar 6 hits Sell Stop (95) -> OCO must ignore Bar 6 sibling!
    h[5] = 106.0
    l[6] = 94.0
    df = pd.DataFrame({"time": t, "open": o, "high": h, "low": l, "close": c, "volume": np.full(15, 100.0), "spread": np.zeros(15)})

    ctx_oco = BacktestContext(df, "EURUSD=X", _PendingStrat(use_oco=True), contract_size=100000.0, bar_minutes=60)
    res_oco = ctx_oco.run(apply_costs=False)
    assert len(res_oco["trades"]) == 1
    assert res_oco["trades"][0]["d"] == 1
    assert abs(res_oco["trades"][0]["ep"] - 105.0) < 1e-6
    assert res_oco["live_parity"] is False
    assert "oco_bracket" in res_oco["unsupported_live_features"]

    # Single-leg resting Buy Stop cancelled by exit_signal[6]=2 before price hits 105 on bar 8
    h2 = np.full(15, 102.0)
    h2[8] = 108.0
    df2 = pd.DataFrame({"time": t, "open": o, "high": h2, "low": l, "close": c, "volume": np.full(15, 100.0), "spread": np.zeros(15)})
    ctx_single = BacktestContext(df2, "EURUSD=X", _PendingStrat(use_oco=False), contract_size=100000.0, bar_minutes=60)
    res_single = ctx_single.run(apply_costs=False)
    assert len(res_single["trades"]) == 0
    assert res_single["live_parity"] is True


def test_set_parser_precision_and_enum_tf():
    raw = (
        "TimeframeRangeCalculation=1\n"
        "TimeStartHour=3\nTimeStartMin=5\n"
        "TimeEndHour=6\nTimeEndMin=5\n"
        "TimeCloseHour=18\nTimeCloseMin=55\n"
        "MinRangePoints=0\nMinRangePercent=0.1\n"
    )
    parsed = parse_set_text(raw, filename="xauusd.set")
    assert parsed["symbol_guess"] == "XAUUSD=X"
    assert parsed["calc_timeframe_guess"] == "1m"
    assert parsed["precision_timeframe_guess"] == "5m"
    assert parsed["recommended_timeframe"] == "5m"
    assert parsed["timeframe_guess"] == "5m"

    warn_info = infer_precision_timeframe(parsed["params"], chart_tf="1h")
    assert warn_info["timeframe_warning"] != ""
    assert "5m" in warn_info["timeframe_warning"]

    assert normalize_timeframe_label("16385") == "1h"
    assert normalize_timeframe_label("16388") == "4h"
    assert normalize_timeframe_label("16408") == "1d"


def test_trading_loop_loads_aux_timeframes(monkeypatch):
    import core.trading_loop as tl_mod

    class _CtxStrat(Strategy):
        TIMEFRAME = "1h"
        AUX_TIMEFRAMES = ("5m",)
        def generate(self, df):
            return Signals.empty(len(df))
        def generate_with_context(self, df, ctx):
            assert "tf" in ctx and "5m" in ctx["tf"]
            assert len(ctx["tf"]["5m"]) == 2  # only closed 5m bars <= 1h close
            out = Signals.empty(len(df))
            out.direction[-1] = 1
            out.conf[-1] = 90.0
            out.grade[-1] = 2
            out.risk_dist[-1] = 10.0
            return out

    t1h = pd.date_range("2026-07-02 00:00", periods=3, freq="1h", tz="UTC")
    df1h = pd.DataFrame({"time": t1h, "open": [100, 101, 102], "high": [102, 103, 104], "low": [99, 100, 101], "close": [101, 102, 103], "volume": [10, 10, 10]})
    # 3 bars of 5m: first two close before 03:00 (1h close of bar index 2 opening at 02:00), third is 03:05 (>03:00)
    t5 = pd.to_datetime(["2026-07-02 02:00Z", "2026-07-02 02:55Z", "2026-07-02 03:05Z"], utc=True)
    df5 = pd.DataFrame({"time": t5, "open": [100, 101, 102], "high": [101, 102, 103], "low": [99, 100, 101], "close": [100, 102, 103], "volume": [5, 5, 5]})

    monkeypatch.setattr(tl_mod, "_get_ohlcv_with_ws_fallback", lambda sym, tf, limit: df5 if tf == "5m" else None)
    loop = tl_mod.TradingLoop.__new__(tl_mod.TradingLoop)
    sig = loop._generate_strategy_signals(_CtxStrat(), df1h, "XAUUSD=X", "1h")
    assert int(sig.direction[-1]) == 1


def test_rejects_slow_loop_tz_calls_and_caches_ctx_in_sandbox():
    from backtesting.pipeline.code_validator import run_strategy_in_sandbox

    slow_src = """
import numpy as np, pandas as pd
from backtesting.pipeline.strategies import Signals, Strategy, broker_server_time
class SlowLoopStrat(Strategy):
    TIMEFRAME = "1h"
    def generate(self, df):
        out = Signals.empty(len(df))
        for i in range(len(df)):
            _ = broker_server_time(pd.Series([df["time"].iloc[i]]), 2, 1)
        out.direction[-1] = 1; out.conf[-1] = 80; out.grade[-1] = 2; out.risk_dist[-1] = 1.0
        return out
"""
    ver = verify_generated_strategy(slow_src, timeframe="1h")
    assert ver["ok"] is False
    assert "loop" in ver["error"].lower()

    fast_ctx_src = """
import numpy as np, pandas as pd
from backtesting.pipeline.strategies import Signals, Strategy
class FastCtxStrat(Strategy):
    TIMEFRAME = "1h"
    AUX_TIMEFRAMES = ("5m",)
    def generate(self, df): return Signals.empty(len(df))
    def generate_with_context(self, df, ctx):
        sub = (ctx.get("tf") or {}).get("5m")
        assert sub is not None and len(sub) > 0
        out = Signals.empty(len(df))
        out.direction[10] = 1; out.conf[10] = 80; out.grade[10] = 2; out.risk_dist[10] = 1.0
        return out
"""
    t = pd.date_range("2026-07-02", periods=30, freq="1h", tz="UTC")
    df1 = pd.DataFrame({"time": t, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0, "spread": 0.1})
    t5 = pd.date_range("2026-07-02", periods=360, freq="5min", tz="UTC")
    df5 = pd.DataFrame({"time": t5, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0, "spread": 0.1})
    d_ctx = {"symbol": "EURUSD=X", "aux": {}, "htf": {}, "tf": {"5m": df5}}
    # 1st call caches df and ctx["tf"]["5m"], 2nd call reuses cached frames cleanly
    r1 = run_strategy_in_sandbox(fast_ctx_src, df1, class_name="FastCtxStrat", mode="generate_with_context", data_ctx=d_ctx, persistent=True)
    r2 = run_strategy_in_sandbox(fast_ctx_src, df1, class_name="FastCtxStrat", mode="generate_with_context", data_ctx=d_ctx, persistent=True)
    assert r1["direction"][10] == 1 and r2["direction"][10] == 1
