"""Batch 3 regression and verification tests for engine, data, holdout, MT5 export/tester, and custom strategies."""
import builtins
import csv
import pathlib
import numpy as np
import pandas as pd
import pytest

from backtesting import mt5_tester
from backtesting.mt5_replay_export import _resolve_mt5_symbol, export_crave_replay
from backtesting.pipeline import data_store as ds, holdout as HO, settings as S, store
from backtesting.pipeline.engine import BacktestContext, summarize
from backtesting.pipeline.strategies import Signals, Strategy, causality_check, resolve


# ── 3.1: engine.py fast-path, MTM stats, _quote_to_acct, cost_mult, summarize ─
def test_3_1_engine_fast_path_respects_custom_execution_fields():
    t = pd.date_range("2025-01-06 00:00", periods=80, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "time": t, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
        "volume": 100.0, "spread": 0.05,
    })
    df.loc[12, "high"] = 101.5

    class _TpStrat(Strategy):
        key = "tp_only"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            s = Signals.empty(len(d))
            s.direction[10] = 1
            s.risk_dist[10] = 2.0
            s.tp_dist = np.full(len(d), np.nan)
            s.tp_dist[10] = 1.0  # 0.5R TP hit on bar 12
            return s

    ctx = BacktestContext(df, "EURUSD=X", _TpStrat(), contract_size=100_000.0, bar_minutes=60)
    res_fast = ctx.run(ask_short_triggers=False, use_exit_spread=False)
    assert res_fast["trades"][0]["o"] == "tp"


def test_3_1_mtm_stats_applies_quote_to_acct_on_usdjpy_compounding():
    t = pd.date_range("2025-01-06 00:00", periods=60, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "time": t, "open": 150.0, "high": 150.2, "low": 149.5, "close": 150.0,
        "volume": 1000.0, "spread": 0.02,
    })
    df.loc[11, ["high", "close"]] = [152.5, 152.0]
    df.loc[12, "close"] = 151.0

    class _LongJpy(Strategy):
        key = "long_jpy"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def generate(self, d):
            s = Signals.empty(len(d))
            s.direction[9] = 1
            s.risk_dist[9] = 1.0
            s.max_hold_bars = np.full(len(d), 3.0)
            return s

    ctx = BacktestContext(df, "USDJPY=X", _LongJpy(), contract_size=100_000.0, bar_minutes=60)
    res = ctx.run(sizing_mode="compounding", apply_costs=False)
    m = summarize(res["trades"], ctx=ctx)
    assert m["mtm_max_dd_r"] < 5.0


def test_3_1_mtm_stats_uses_252_annualization_for_fx_with_sunday_open():
    t_fx = pd.date_range("2025-01-05 22:00", periods=24 * 28, freq="1h", tz="UTC")
    t_fx = t_fx[~((t_fx.dayofweek == 5) | ((t_fx.dayofweek == 4) & (t_fx.hour >= 22)) | ((t_fx.dayofweek == 6) & (t_fx.hour < 22)))]
    n = len(t_fx)
    rng = np.random.default_rng(17)
    c = 1.10 * np.exp(np.cumsum(0.0002 + rng.normal(0, 0.0005, n)))
    o = np.r_[c[0], c[:-1]]
    df = pd.DataFrame({
        "time": t_fx, "open": o, "high": np.maximum(o, c) + 0.001, "low": np.minimum(o, c) - 0.001,
        "close": c, "volume": 100.0, "spread": 0.0001,
    })

    class _FxOne(Strategy):
        key = "fx_one"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def generate(self, d):
            s = Signals.empty(len(d))
            for idx in range(10, len(d) - 10, 48):
                s.direction[idx] = 1
                s.risk_dist[idx] = 0.01
                s.max_hold_bars = np.full(len(d), 4.0)
            return s

    ctx = BacktestContext(df, "EURUSD=X", _FxOne(), contract_size=100_000.0, bar_minutes=60)
    res = ctx.run(apply_costs=False)
    m = summarize(res["trades"], ctx=ctx)
    ts_days = pd.to_datetime(ctx.t, unit="ns", utc=True).normalize()
    realized = np.zeros(ctx.n)
    flt = np.zeros(ctx.n)
    for tr in res["trades"]:
        realized[tr["xb"]] += tr["r"]
        sl = slice(tr["e"], tr["xb"])
        flt[sl] += (ctx.C[sl] - tr["ep"]) / tr["sl_dist"]
    s_eq = pd.Series((np.cumsum(realized) + flt) * S.RISK_PER_TRADE, index=ts_days).groupby(level=0).last()
    s_ret = s_eq.diff().fillna(s_eq.iloc[0])
    s_ret = s_ret[s_ret.index.dayofweek < 5]
    expected_252 = round(float(s_ret.mean() / s_ret.std(ddof=1) * np.sqrt(252.0)), 2)
    assert abs(expected_252) > 0.5
    assert m["mtm_sharpe"] == pytest.approx(expected_252, abs=0.05)


def test_3_1_quote_to_acct_handles_non_usd_cross_pairs():
    t = pd.date_range("2025-01-06 00:00", periods=40, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "time": t, "open": 190.0, "high": 190.05, "low": 189.95, "close": 190.0,
        "volume": 1000.0, "spread": 0.02,
    })

    class _SmallRisk(Strategy):
        key = "ejpy"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def generate(self, d):
            s = Signals.empty(len(d))
            s.direction[9] = 1
            s.risk_dist[9] = 0.05
            s.max_hold_bars = np.full(len(d), 3.0)
            return s

    ctx = BacktestContext(df, "EURJPY=X", _SmallRisk(), deposit=100_000.0, contract_size=100_000.0, bar_minutes=60)
    res = ctx.run(sizing_mode="compounding", apply_costs=False)
    # $1,000 risk / (0.05 JPY * 100,000 / ~150..190) should be >> 1.0 lot, not 0.2 lots
    assert res["trades"][0]["size"] > 5.0


def test_3_1_cost_mult_scales_spread_cost_in_ask_exit_mode():
    t = pd.date_range("2025-01-06 00:00", periods=40, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "time": t, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
        "volume": 1000.0, "spread": 0.2,
    })
    df.loc[12, ["high", "close"]] = [102.0, 102.0]

    class _OneLong(Strategy):
        key = "one_long"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def generate(self, d):
            s = Signals.empty(len(d))
            s.direction[9] = 1
            s.risk_dist[9] = 1.0
            s.max_hold_bars = np.full(len(d), 3.0)
            return s

    ctx = BacktestContext(df, "EURUSD=X", _OneLong(), contract_size=100_000.0, commission_per_lot=0.0, slippage_frac=0.0, bar_minutes=60)
    r1 = ctx.run(cost_mult=1.0, apply_costs=True)["trades"][0]["r"]
    r2 = ctx.run(cost_mult=2.0, apply_costs=True)["trades"][0]["r"]
    assert r2 < r1


def test_3_1_summarize_reports_compounded_return_pct_when_compounding():
    t = pd.date_range("2025-01-06 00:00", periods=80, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "time": t, "open": 100.0, "high": 102.0, "low": 99.8, "close": 101.0,
        "volume": 1000.0, "spread": 0.0,
    })

    class _WinSeq(Strategy):
        key = "win_seq"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def generate(self, d):
            s = Signals.empty(len(d))
            s.tp_dist = np.full(len(d), np.nan)
            for j in (5, 20, 35, 50):
                s.direction[j] = 1
                s.risk_dist[j] = 0.5
                s.tp_dist[j] = 1.0
            return s

    ctx = BacktestContext(df, "EURUSD=X", _WinSeq(), contract_size=100.0, deposit=10_000.0, leverage=10, bar_minutes=60)
    res = ctx.run(apply_costs=False, risk_per_trade=0.05, sizing_mode="compounding")
    m = summarize(res["trades"], risk=0.05, ctx=ctx)
    assert m["return_pct"] == pytest.approx(res["compounded_return_pct"], abs=0.2)


# ── 3.4: holdout, data_store, mt5_replay_export, mt5_tester ─────────────────
def test_3_4_holdout_marks_already_tainted_lineage_even_below_min_trades(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "ho.db")
    store._schema_ready.clear()

    class _Sparse(Strategy):
        key = "sparse_ho"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def __init__(self, params=None, **meta):
            super().__init__(params=params, **meta)
            self.n_sig = int(meta.get("n_sig", 35))

        def generate(self, d):
            s = Signals.empty(len(d))
            s.max_hold_bars = np.full(len(d), 1.0)
            for k in range(160, min(len(d) - 10, 160 + self.n_sig * 2), 2):
                s.direction[k] = 1
                s.risk_dist[k] = 0.5
            return s

    t = pd.date_range("2025-01-01", periods=300, freq="1h", tz="UTC")
    df = pd.DataFrame({"time": t, "open": 100.0, "high": 101.0, "low": 99.8, "close": 100.5, "volume": 100.0, "spread": 0.01})
    plan = HO.plan_split("EURUSD=X", "1h", df, is_pct=50.0, embargo_bars=5, job_id="j1")
    ctx1 = BacktestContext(df.iloc[:plan["ho_end_idx"]], "EURUSD=X", _Sparse(n_sig=40), contract_size=100_000.0, bar_minutes=60)
    r1 = HO.run_holdout(ctx1, plan, job={"id": "j1", "lineage_id": "lin1", "strategy_ref": "sparse_ho"}, code_hash="h1", symbol="EURUSD=X", timeframe="1h")
    assert r1["audit"]["eval_index"] == 1
    ctx2 = BacktestContext(df.iloc[:plan["ho_end_idx"]], "EURUSD=X", _Sparse(n_sig=5), contract_size=100_000.0, bar_minutes=60)
    r2 = HO.run_holdout(ctx2, plan, job={"id": "j2", "lineage_id": "lin1", "strategy_ref": "sparse_ho"}, code_hash="h2", symbol="EURUSD=X", timeframe="1h")
    assert r2["status"] == "FAIL" and r2["audit"]["tainted"] is True


def test_3_4_data_store_load_ohlcv_auto_spread_units(tmp_path, monkeypatch):
    from backtesting.pipeline import settings as S

    monkeypatch.setattr(S, "CACHE_DIR", tmp_path / "no_meta_cache")
    t = pd.date_range("2025-01-06 00:00", periods=30, freq="15min", tz="UTC")
    p_pts = tmp_path / "xau_pts.csv"
    pd.DataFrame({
        "time": t, "open": 2650.0, "high": 2652.0, "low": 2648.0, "close": 2651.25,
        "volume": 100, "spread": 25,
    }).to_csv(p_pts, index=False)
    out_pts, _, _ = ds.load_ohlcv_file(p_pts, symbol="CUSTOM_XAU", spread_units="auto")
    assert out_pts["spread"].median() == pytest.approx(0.25, abs=0.05)

    p_px = tmp_path / "xau_px_brackets.csv"
    pd.DataFrame({
        "time": t, "open": 2650.0, "high": 2652.0, "low": 2648.0, "close": 2651.25,
        "volume": 100, "<SPREAD>": 0.25,
    }).to_csv(p_px, index=False)
    out_px, _, _ = ds.load_ohlcv_file(p_px, symbol="CUSTOM_XAU", spread_units="auto")
    assert out_px["spread"].median() == pytest.approx(0.25, abs=0.05)

    p_fx = tmp_path / "eurusd_3dec_mt5.csv"
    pd.DataFrame({
        "time": t, "open": 1.100, "high": 1.102, "low": 1.098, "close": 1.101,
        "volume": 100, "<SPREAD>": 10,
    }).to_csv(p_fx, index=False)
    out_fx, _, _ = ds.load_ohlcv_file(p_fx, symbol="EURUSD=X", spread_units="auto")
    assert out_fx["spread"].median() == pytest.approx(0.00010, abs=1e-7)


def test_3_4_compute_dataset_hash_invariant_to_numeric_dtype():
    t = pd.date_range("2025-01-06 00:00", periods=20, freq="15min", tz="UTC")
    df_int = pd.DataFrame({
        "time": t, "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.1,
        "volume": np.full(20, 100, dtype="int64"), "spread": 0.0001,
    })
    df_flt = df_int.copy()
    df_flt["volume"] = df_flt["volume"].astype("float64")
    assert ds.compute_dataset_hash(df_int) == ds.compute_dataset_hash(df_flt)


def test_3_4_load_meta_is_read_only_without_mkdir_side_effect(tmp_path):
    ds.load_meta("NONEXISTENT_SYM", cache_dir=tmp_path)
    assert not (tmp_path / "NONEXISTENT_SYM").exists()


def test_3_4_mt5_replay_export_uses_engine_size_and_quote_ccy_rate(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))

    class _JpyStrat(Strategy):
        key = "jpy_exp"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []

        def generate(self, d):
            s = Signals.empty(len(d))
            s.direction[10] = 1
            s.risk_dist[10] = 0.50
            s.max_hold_bars = np.full(len(d), 3.0)
            return s

    t = pd.date_range("2025-01-06 00:00", periods=40, freq="1h", tz="UTC")
    df = pd.DataFrame({"time": t, "open": 150.0, "high": 150.2, "low": 149.8, "close": 150.1, "volume": 100.0, "spread": 0.02})
    ctx = BacktestContext(df, "USDJPY=X", _JpyStrat(), deposit=10_000.0, contract_size=100_000.0, bar_minutes=60)
    res = ctx.run()
    assert res["trades"][0]["size"] == pytest.approx(0.3, abs=0.01)
    ex = export_crave_replay(res["trades"], "USDJPY=X", deposit=10_000.0, leverage=100, meta={"contract_size": 100_000.0}, ctx=ctx)
    rows = list(csv.DictReader(open(ex["path"], encoding="utf-8")))
    assert float(rows[0]["volume"]) == pytest.approx(0.3, abs=0.01)


def test_3_4_mt5_replay_export_fallback_maps_usdt_to_usd(monkeypatch):
    real_import = builtins.__import__

    def _block_tester(name, *args, **kwargs):
        if name == "backtesting.mt5_tester":
            raise ImportError("blocked")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_tester)
    assert _resolve_mt5_symbol("BTCUSDT") == "BTCUSD"


def test_3_4_mt5_tester_isolates_ini_paths_per_run(tmp_path, monkeypatch):
    fake_term = tmp_path / "terminal64.exe"
    fake_term.write_text("", encoding="utf-8")
    monkeypatch.setattr(mt5_tester, "_running_terminal_pids", lambda *a, **k: [])
    monkeypatch.setattr(mt5_tester, "list_terminal_eas", lambda *a, **k: [{"name": "DummyEA", "custom": True}])

    launched = []

    class _FakeProc:
        pid = 9999

    monkeypatch.setattr(mt5_tester.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd) or _FakeProc())
    r1 = mt5_tester.trigger_mt5_backtest("EURUSD=X", "DummyEA", "2025-01-01", "2025-02-01", report_dir=str(tmp_path / "rep"), terminal_path=str(fake_term))
    r2 = mt5_tester.trigger_mt5_backtest("XAUUSD=X", "DummyEA", "2025-01-01", "2025-02-01", report_dir=str(tmp_path / "rep"), terminal_path=str(fake_term))
    assert r1["ok"] and r2["ok"]
    assert r1["ini_path"] != r2["ini_path"]


def test_3_4_mt5_terminal_discovery_prefers_official_and_scans_origin_txt(tmp_path, monkeypatch):
    # Official MetaTrader 5 precedes XM Global MT5 in default candidate order
    joined = [str(p).lower() for p in mt5_tester._CANDIDATE_PATHS]
    idx_official = next(i for i, p in enumerate(joined) if "metatrader 5\\terminal64.exe" in p and "x86" not in p)
    idx_xm = next(i for i, p in enumerate(joined) if "xm global mt5\\terminal64.exe" in p)
    assert idx_official < idx_xm

    # Dynamic discovery finds terminals from %APPDATA%\MetaQuotes\Terminal\*\origin.txt
    appdata = tmp_path / "AppData"
    hash_dir = appdata / "MetaQuotes" / "Terminal" / "ABC123"
    hash_dir.mkdir(parents=True)
    ftmo_dir = tmp_path / "FTMO MT5"
    ftmo_dir.mkdir()
    ftmo_exe = ftmo_dir / "terminal64.exe"
    ftmo_exe.write_text("", encoding="utf-8")
    (hash_dir / "origin.txt").write_bytes(str(ftmo_dir).encode("utf-16"))

    monkeypatch.delenv("MT5_TERMINAL_PATH", raising=False)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty_pf"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty_pf86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
    monkeypatch.setattr(mt5_tester, "_CANDIDATE_PATHS", [])
    found = mt5_tester._dedup_paths()
    assert found == [str(ftmo_exe)]


# ── 3.5: prefix invariance (n < N_MIN guard > start) ─────────────────────────
def test_3_5_custom_4c5a65eb_causality_on_1h():
    if not (pathlib.Path(__file__).resolve().parents[2] / "backtesting" / "strategies_custom" / "custom_4c5a65eb.py").exists():
        pytest.skip("local-only custom strategy custom_4c5a65eb not present")
    rng = np.random.default_rng(42)
    n = 600
    t1h = pd.date_range("2024-12-01 00:00", periods=n, freq="1h", tz="UTC")
    cl = 2650.0 * np.exp(np.cumsum(rng.normal(0, 0.003, n)))
    op = np.r_[cl[0], cl[:-1]]
    df = pd.DataFrame({
        "time": t1h, "open": op, "high": np.maximum(op, cl) + 2.0, "low": np.minimum(op, cl) - 2.0,
        "close": cl, "volume": 500.0, "spread": 0.25,
    })
    st, _ = resolve("custom:custom_4c5a65eb", "XAUUSD=X")
    cz = causality_check(st, df, n_samples=8, seed=1, bar_minutes=60)
    assert cz["ok"] is True


def test_3_5_custom_98f3d539_causality_on_1h():
    if not (pathlib.Path(__file__).resolve().parents[2] / "backtesting" / "strategies_custom" / "custom_98f3d539.py").exists():
        pytest.skip("local-only custom strategy custom_98f3d539 not present")
    rng = np.random.default_rng(7)
    n = 300
    t1h = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    cl_eur = 1.10 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    cl_xau = 2650.0 * np.exp(np.cumsum(rng.normal(0, 0.001, n)))
    cl_xau[82:86] *= 0.90
    cl_xau[86:92] *= 1.03
    df_xau = pd.DataFrame({"time": t1h, "open": cl_xau, "high": cl_xau * 1.002, "low": cl_xau * 0.998, "close": cl_xau, "volume": 100.0, "spread": 0.2})
    df_eur = pd.DataFrame({"time": t1h, "open": cl_eur, "high": cl_eur * 1.001, "low": cl_eur * 0.999, "close": cl_eur, "volume": 100.0, "spread": 0.0001})
    st, _ = resolve("custom:custom_98f3d539", "XAUUSD=X", params={"lookback": 36})
    cz = causality_check(st, df_xau, n_samples=4, seed=1, bar_minutes=60, aux_data={"EURUSD=X": df_eur})
    assert cz["ok"] is True


def test_3_5_strategies_sweep_causality_on_1h():
    rng = np.random.default_rng(7)
    n = 300
    t1h = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    cl = 2650.0 + np.cumsum(rng.normal(0, 5.0, n))
    op = np.r_[cl[0], cl[:-1]]
    df = pd.DataFrame({"time": t1h, "open": op, "high": np.maximum(op, cl) + 3.0, "low": np.minimum(op, cl) - 3.0, "close": cl, "volume": 100.0, "spread": 0.2})
    st, _ = resolve("liquidity_sweep", "XAUUSD=X")
    cz = causality_check(st, df, n_samples=8, seed=1, bar_minutes=60)
    assert cz["ok"] is True


def test_3_1_differential_fast_vs_general_path():
    rng = np.random.default_rng(123)
    n = 200
    t1h = pd.date_range("2025-01-06 00:00", periods=n, freq="1h", tz="UTC")
    c = 1.10 * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    o = np.r_[c[0], c[:-1]]
    df = pd.DataFrame({
        "time": t1h,
        "open": np.round(o, 6),
        "high": np.round(np.maximum(o, c) + np.abs(rng.normal(0, 0.001, n)), 6),
        "low": np.round(np.minimum(o, c) - np.abs(rng.normal(0, 0.001, n)), 6),
        "close": np.round(c, 6),
        "volume": np.full(n, 500.0),
        "spread": np.full(n, 0.0001),
    })

    class _PlainStrat(Strategy):
        key = "diff_plain"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            s = Signals.empty(len(d))
            for k in range(10, len(d) - 10, 25):
                s.direction[k] = 1 if (k % 2 == 0) else -1
                s.risk_dist[k] = 0.003
            return s

    ctx = BacktestContext(df, "EURUSD=X", _PlainStrat(), contract_size=100_000.0, bar_minutes=60)
    res_fast = ctx.run(ask_short_triggers=False, use_exit_spread=False)
    sig = ctx.signals()
    cfg_gen = ctx.config(ask_short_triggers=False, use_exit_spread=False)
    skipped = dict(kill_zone=0, mtf=0, bias=0, confidence=0, grade=0, position_open=0, cost=0, data_gap=0, bad_atr=0)
    res_gen = ctx._run_general(sig, cfg_gen, 0, ctx.n - 6, ctx.n, ctx.stages, skipped)
    assert len(res_fast["trades"]) == len(res_gen["trades"]) and len(res_fast["trades"]) > 0
    for tf, tg in zip(res_fast["trades"], res_gen["trades"]):
        for k in ("i", "e", "xb", "d", "o"):
            assert tf[k] == tg[k]
        assert tf["r"] == pytest.approx(tg["r"], abs=1e-4)
        assert tf["rg"] == pytest.approx(tg["rg"], abs=1e-4)
        assert tf["c"] == pytest.approx(tg["c"], abs=1e-4)
