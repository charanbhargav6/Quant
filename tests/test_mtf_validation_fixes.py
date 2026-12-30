"""Comprehensive non-mocked regression tests for MTF, Holdout Integrity, Validation Phases, Store, and Converter/Forge fixes."""
from __future__ import annotations

import json
import pathlib
import sys
import threading

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_bars(n: int = 400, start: str = "2025-01-01", freq: str = "1h", px0: float = 1.10, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    rets = 0.0003 * np.sin(np.linspace(0, 8 * np.pi, n)) + rng.normal(0.0, 0.0009, n)
    c = px0 * np.exp(np.cumsum(rets))
    o = np.r_[px0, c[:-1]]
    wick = np.abs(rng.normal(0.0, 0.0004, n)) * c
    return pd.DataFrame({
        "time": times,
        "open": o,
        "high": np.maximum(o, c) + wick,
        "low": np.minimum(o, c) - wick,
        "close": c,
        "volume": np.full(n, 200.0),
        "spread": np.full(n, px0 * 0.0001),
    })


def test_registry_and_set_parser_timeframe_normalization():
    from core.set_parser import _TF_MINUTES_ORDER, normalize_timeframe_label
    from core.strategy_registry import _normalize_entry, get_symbol_timeframe

    assert normalize_timeframe_label("1w") == "1w"
    assert normalize_timeframe_label("W1") == "1w"
    assert normalize_timeframe_label("PERIOD_W1") == "1w"
    assert normalize_timeframe_label("32769") == "1w"
    assert _TF_MINUTES_ORDER["1w"] == 10080

    entry_h1 = _normalize_entry({"id": "s1", "timeframe": "H1", "instruments": ["EURUSD=X"]})
    assert entry_h1["timeframe"] == "1h"
    entry_def = _normalize_entry({"id": "s2", "instruments": ["EURUSD=X"]})
    assert entry_def["timeframe"] == "15m"
    assert get_symbol_timeframe({"timeframe": "H4"}, "EURUSD=X") == "4h"
    assert get_symbol_timeframe({"timeframe": "W1"}, "EURUSD=X") == "1w"


def test_with_params_and_sandbox_preserve_preset_tf_and_candidate_adapters(tmp_path, monkeypatch):
    from backtesting.pipeline import strategies as strat_mod
    from core import strategy_registry as sr

    custom_dir = tmp_path / "strategies_custom"
    custom_dir.mkdir(parents=True)
    py_file = custom_dir / "tf_probe_strat.py"
    py_file.write_text(
        '''
import numpy as np
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class TFProbeStrat(Strategy):
    key = "tf_probe_strat"
    TIMEFRAME = "1h"
    GATE_POLICY = "agnostic"
    PARAMS = (ParamSpec("len", 10, 5, 20, 5, "int"),)

    def generate(self, df):
        sig = Signals.empty(len(df))
        sig.direction[20] = 1
        sig.conf[20] = 95.0 if str(self.TIMEFRAME) == "5m" else 55.0
        sig.risk_dist[20] = 0.002
        return sig
''',
        encoding="utf-8",
    )

    monkeypatch.setattr(sr, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(sr, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
    monkeypatch.setattr(sr, "CUSTOM_STRAT_DIR", custom_dir)
    # Point strategies.py custom path lookup to tmp_path/strategies_custom
    monkeypatch.setattr(strat_mod, "__file__", str(tmp_path / "pipeline" / "strategies.py"))
    (tmp_path / "pipeline").mkdir(exist_ok=True)

    sr.save_strategies([
        {
            "id": "tf_probe_strat",
            "name": "TF Probe",
            "adapter": "custom:tf_probe_strat",
            "timeframe": "1h",
            "instruments": ["EURUSD=X", "XAUUSD=X"],
            "params_by_symbol": {
                "XAUUSD=X": {"timeframe": "5m", "params": {"len": 15}, "enabled": True, "live_ready": True}
            },
            "enabled": True,
            "live_ready": True,
        },
        {
            "id": "sweep_presets",
            "name": "Sweep Presets",
            "adapter": "liquidity_sweep",
            "timeframe": "4h",
            "instruments": ["EURUSD=X", "GBPUSD=X"],
            "params_by_symbol": {
                "GBPUSD=X": {"timeframe": "30m", "params": {"swing_lookback": 7}, "enabled": True, "live_ready": True}
            },
            "enabled": True,
            "live_ready": True,
        },
    ])

    st, info = strat_mod.resolve("tf_probe_strat", "XAUUSD=X")
    assert info["timeframe"] == "5m"
    assert st.TIMEFRAME == "5m"
    assert st.params["len"] == 15

    # Perturbing params via with_params() MUST keep preset TIMEFRAME both on host proxy and inside sandbox
    st_nudged = st.with_params(len=20)
    assert st_nudged.TIMEFRAME == "5m"
    df = _make_bars(40, freq="5min")
    sig = st_nudged.generate(df)
    assert float(sig.conf[20]) == 95.0

    # CANDIDATE_ADAPTERS respect params_by_symbol and top-level sdef["timeframe"]
    sw_gbp, sw_gbp_info = strat_mod.resolve("sweep_presets", "GBPUSD=X")
    assert sw_gbp_info["timeframe"] == "30m"
    assert sw_gbp.TIMEFRAME == "30m"
    assert sw_gbp.params["swing_lookback"] == 7
    assert sw_gbp.meta.get("symbol") == "GBPUSD=X"

    sw_eur, sw_eur_info = strat_mod.resolve("sweep_presets", "EURUSD=X")
    assert sw_eur_info["timeframe"] == "4h"
    assert sw_eur.TIMEFRAME == "4h"


def test_single_asset_runner_auto_timeframe_resolves_declared_tf(tmp_path, monkeypatch):
    from backtesting.pipeline import runner, settings as S, store
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_auto.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    class _H1Strat(Strategy):
        key = "h1_auto_test"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        PARAMS = (ParamSpec("fast", 5, 3, 9, 2, "int"),)

        def generate(self, df):
            c = df["close"]
            f = c.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
            s = c.ewm(span=18, adjust=False).mean().to_numpy()
            sig = Signals.empty(len(df))
            sig.direction[:] = np.where((f > s) & (np.r_[False, f[:-1] <= s[:-1]]), 1,
                                        np.where((f < s) & (np.r_[False, f[:-1] >= s[:-1]]), -1, 0))
            sig.conf[:] = 90.0
            return sig

    csv_1h = tmp_path / "eur_1h.csv"
    _make_bars(1000, freq="1h", seed=11).to_csv(csv_1h, index=False)
    monkeypatch.setattr(runner, "resolve", lambda ref, sym=None: (_H1Strat(), {"name": "H1Auto", "symbol": sym or "EURUSD=X", "timeframe": "1h", "lineage_id": "lin_auto"}))

    jid = store.create_job("h1_auto_test", "EURUSD=X", 40, {
        "data_path": str(csv_1h), "timeframe": "auto", "contract_size": 100_000.0,
        "friction_profile": "zero", "cache_only": True,
    }, name="H1Auto", lineage_id="lin_auto")
    runner.run_job(jid)
    job = store.get_job(jid)
    assert job["provenance"]["timeframe"] == "1h"
    assert job["provenance"]["bar_minutes"] == 60
    assert store.get_frozen_holdout("EURUSD=X", "auto") is None
    assert store.get_frozen_holdout("EURUSD=X", "1h") is not None


def test_split_aux_clips_aux_symbols_and_htf_and_poison_catches_sub_tf_leak():
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.strategies import Signals, Strategy, causality_check, split_aux_and_tf_data

    # 1) split_aux_and_tf_data must clip AUX_SYMBOLS to <= primary_open[last] (zero holdout leak)
    df_full = _make_bars(200, start="2025-01-01", freq="1h", seed=3)
    df_is = df_full.iloc[:120].reset_index(drop=True)
    df_aux = _make_bars(200, start="2025-01-01", freq="1h", px0=2000.0, seed=4)

    seen_aux_max = []

    class _AuxSpy(Strategy):
        key = "aux_spy"
        TIMEFRAME = "1h"
        AUX_SYMBOLS = ("XAUUSD=X",)
        GATE_POLICY = "agnostic"

        def generate(self, df):
            return Signals.empty(len(df))

        def generate_with_context(self, df, ctx):
            a = (ctx.get("aux") or {}).get("XAUUSD=X")
            if a is not None and len(a):
                seen_aux_max.append(pd.to_datetime(a["time"], utc=True).max())
            return Signals.empty(len(df))

    ctx_is = BacktestContext(df_is, "EURUSD=X", _AuxSpy(), contract_size=100_000.0, bar_minutes=60, aux_data={"XAUUSD=X": df_aux})
    ctx_is.signals()
    is_last_ts = pd.to_datetime(df_is["time"], utc=True).iloc[-1]
    assert seen_aux_max and seen_aux_max[0] <= is_last_ts, f"Holdout leak: aux max={seen_aux_max[0]} > is_last={is_last_ts}"

    # 2) In-progress 4h HTF bar excluded when close_cutoff is mid-bucket
    _, tf_map = split_aux_and_tf_data(
        None,
        {"4h": pd.DataFrame({
            "time": pd.to_datetime(["2025-01-01 00:00Z", "2025-01-01 04:00Z"], utc=True),
            "close": [1.1, 1.2],
            "avail_ns": [
                int(pd.Timestamp("2025-01-01 04:00Z").as_unit("ns").value),
                int(pd.Timestamp("2025-01-01 08:00Z").as_unit("ns").value),
            ],
        })},
        close_cutoff=pd.Timestamp("2025-01-01 06:00Z"),
    )
    assert len(tf_map["4h"]) == 1

    # 3) causality_check poison test catches peeking into future __tf__:5m bars
    df_5m = _make_bars(120 * 12, start="2025-01-01", freq="5min", seed=9)
    df_1h = df_5m.set_index("time").resample("1h").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "spread": "mean"
    }).dropna().reset_index()

    class _LeakySubTF(Strategy):
        key = "leaky_sub_tf"
        TIMEFRAME = "1h"
        AUX_TIMEFRAMES = ("5m",)
        GATE_POLICY = "agnostic"

        def generate(self, df):
            return Signals.empty(len(df))

        def generate_with_context(self, df, ctx):
            sig = Signals.empty(len(df))
            sub = (ctx.get("tf") or {}).get("5m")
            future_max = float(sub["close"].max()) if (sub is not None and len(sub)) else 1.0
            for j in range(15, len(df), 8):
                sig.direction[j] = 1
                sig.conf[j] = 80.0
                sig.risk_dist[j] = future_max * 0.01  # peeks at future 5m max!
            return sig

    cz_leak = causality_check(_LeakySubTF(), df_1h, n_samples=6, bar_minutes=60, aux_data={"__tf__:5m": df_5m})
    assert cz_leak["ok"] is False

    # 4) strict_non_vacuous=True rejects 0-signal strategy
    class _EmptyStrat(Strategy):
        key = "empty_strat"
        def generate(self, df):
            return Signals.empty(len(df))

    cz_vac = causality_check(_EmptyStrat(), df_1h, n_samples=4, bar_minutes=60, strict_non_vacuous=True)
    assert cz_vac["vacuous"] is True and cz_vac["ok"] is False


def test_holdout_isolate_false_never_awards_robust_or_deployable(tmp_path, monkeypatch):
    from backtesting.pipeline import runner, settings as S, store
    from tests.test_backtest_p6_validation_dsr_pbo import _make_fast_ma_strategy, _make_passing_bars

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_ho_skip.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    monkeypatch.setattr(S, "COUNCIL_ON_PHASE_FAILURE", False)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    csv_pass = tmp_path / "eur_1h_pass.csv"
    _make_passing_bars(16000, seed=5).to_csv(csv_pass, index=False)
    monkeypatch.setattr(
        runner, "resolve",
        lambda ref, sym=None: (_make_fast_ma_strategy(), {
            "name": "FastMA", "symbol": sym or "EURUSD=X", "timeframe": "1h", "lineage_id": "lin_ho_skip",
        }),
    )
    jid = store.create_job("custom:p6_fastma_pass", "EURUSD=X", 660, {
        "data_path": str(csv_pass), "timeframe": "1h", "contract_size": 100_000.0,
        "holdout_isolate": False, "cache_only": True, "friction_profile": "zero", "price_path_mc": False,
    }, name="SkipHO", lineage_id="lin_ho_skip")
    runner.run_job(jid)
    job = store.get_job(jid)
    snap = store.read_snapshot(jid)
    assert job["verdict"] != "ROBUST"
    assert job["verdict"] == "HOLDOUT_SKIPPED"
    assert job["summary"]["deployable"] is False
    assert job["provenance"]["deployable"] is False
    assert snap["holdout"]["status"] == "HOLDOUT_SKIPPED"


def test_holdout_plan_split_rejects_partial_overlap_and_blocks_repeated_free_probes(tmp_path, monkeypatch):
    from backtesting.pipeline import holdout as HO, settings as S, store
    from tests.p0_harness import make_bars, make_ctx

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_probe.db")
    store._schema_ready.clear()
    monkeypatch.setattr(S, "HOLDOUT_MIN_TRADES", 10, raising=False)
    monkeypatch.setitem(S.WFO, "MIN_OOS_TRADES", 10)

    bars = make_bars()
    plan = HO.plan_split("TESTFX", "1h", bars, 70.0, 5, "j1")
    assert plan["available"] is True

    # 60% overlap with frozen holdout MUST be rejected (previous 0.5 threshold allowed it)
    ho_span = plan["ho_end_idx"] - plan["is_end_idx"]
    partial_bars = bars.iloc[: plan["is_end_idx"] + int(ho_span * 0.60)].reset_index(drop=True)
    partial_plan = HO.plan_split("TESTFX", "1h", partial_bars, 70.0, 5, "j_partial")
    assert partial_plan["available"] is False

    # Repeated sub-threshold probes (< min_tr) are blocked on 2nd attempt and recorded in holdout_evals
    short_plan = {**plan, "ho_end_idx": plan["ho_start_idx"] + 40}
    full = make_ctx(bars.iloc[: short_plan["ho_end_idx"]])
    kw = dict(code_hash="c", symbol="TESTFX", timeframe="1h")
    r1 = HO.run_holdout(full, short_plan, job={"id": "p1", "lineage_id": "L_PROBE", "strategy_ref": "s"}, **kw)
    assert r1["status"] == "INCONCLUSIVE" and r1["audit"]["peek_recorded"] is False
    r2 = HO.run_holdout(full, short_plan, job={"id": "p2", "lineage_id": "L_PROBE", "strategy_ref": "s"}, **kw)
    assert r2["status"] == "FAIL" and r2["audit"]["peek_recorded"] is True
    assert store.count_holdout_peeks_global("TESTFX", "1h", plan["key"]) == 1


def test_runner_friction_and_portfolio_missing_contract_size(tmp_path, monkeypatch):
    from backtesting.pipeline import runner, settings as S, store
    from backtesting.pipeline.strategies import Signals, Strategy

    fric = runner._resolve_friction("EURUSD=X", {"friction_profile": "ecn"}, False)
    assert fric["commission_per_lot"] == 7.0

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_mcs.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    class _Simple(Strategy):
        key = "simple_mcs"
        TIMEFRAME = "1h"
        def generate(self, df):
            return Signals.empty(len(df))

    p1 = tmp_path / "a.csv"
    p2 = tmp_path / "b.csv"
    _make_bars(200, freq="1h", seed=1).to_csv(p1, index=False)
    _make_bars(200, freq="1h", seed=2).to_csv(p2, index=False)
    monkeypatch.setattr(runner, "resolve", lambda ref, sym=None: (_Simple(), {"name": "Simple", "symbol": sym or "EURUSD=X", "timeframe": "1h", "lineage_id": "lin_mcs"}))

    jid = store.create_job("simple_mcs", "EURUSD=X,XAUUSD=X", 20, {
        "symbols": ["EURUSD=X", "XAUUSD=X"],
        "data_paths": {"EURUSD=X": str(p1), "XAUUSD=X": str(p2)},
        "timeframe": "1h",
        "friction_profile": "ecn",
        "cache_only": True,
    }, name="PortMCS", lineage_id="lin_mcs")
    runner.run_job(jid)
    job = store.get_job(jid)
    assert job["status"] == "failed"
    assert job["verdict"] == "MISSING_CONTRACT_SIZE"


def test_phases_price_path_mc_aux_tf_inert_sensitivity_wfo_zero_oos_and_pbo_none():
    from backtesting.pipeline import phases as P, settings as S
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.strategies import Signals, Strategy

    # 1) run_price_path_mc MUST run (not skip) for AUX_TIMEFRAMES (__tf__:4h and __tf__:5m)
    df_5m = _make_bars(360 * 12, start="2025-01-01", freq="5min", seed=21)
    df_1h = df_5m.set_index("time").resample("1h").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "spread": "mean"
    }).dropna().reset_index()

    class _AuxTFStrat(Strategy):
        key = "aux_tf_pp"
        TIMEFRAME = "1h"
        AUX_TIMEFRAMES = ("5m",)
        GATE_POLICY = "agnostic"

        def generate(self, df):
            return Signals.empty(len(df))

        def generate_with_context(self, df, ctx):
            sig = Signals.empty(len(df))
            sub = (ctx.get("tf") or {}).get("5m")
            assert sub is not None and len(sub) > 0
            sig.tp_dist = np.full(len(df), 0.004)
            sig.max_hold_bars = np.full(len(df), 4.0)
            for j in range(15, len(df) - 5, 10):
                sig.direction[j] = 1
                sig.risk_dist[j] = 0.002
                sig.conf[j] = 90.0
            return sig

    ctx_mtf = BacktestContext(df_1h, "EURUSD=X", _AuxTFStrat(), contract_size=100_000.0, bar_minutes=60, aux_data={"__tf__:5m": df_5m})
    pp = P.run_price_path_mc(ctx_mtf, n_paths=3, block_bars=12, seed=5)
    assert pp["skipped"] is False and pp["n_paths"] == 3

    # 2) run_sensitivity marks custom-exit PARAMS=() strategy as INCONCLUSIVE (never fake PASS on 100% PLATEAU)
    df_4k = _make_bars(4000, freq="15min", seed=22)

    class _CustomExitNoParams(Strategy):
        key = "custom_exit_no_params"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"
        PARAMS = ()

        def generate(self, df):
            sig = Signals.empty(len(df))
            sig.tp_dist = np.full(len(df), 0.005)
            sig.exit_signal = np.zeros(len(df), dtype=np.int8)
            for j in range(20, len(df) - 10, 20):
                sig.direction[j] = 1
                sig.risk_dist[j] = 0.002
                sig.conf[j] = 90.0
                if j + 6 < len(df):
                    sig.exit_signal[j + 6] = 1
            return sig

    ctx_inert = BacktestContext(df_4k, "EURUSD=X", _CustomExitNoParams(), contract_size=100_000.0, bar_minutes=15)
    se = P.run_sensitivity(ctx_inert)
    assert se["status"] == "INCONCLUSIVE", se
    assert se["metrics"]["class_counts"]["PLATEAU"] == 0

    # 3) run_wfo includes 0-trade OOS windows in profitable OOS windows denominator
    # Use 60d IS + 20d OOS across ~130 days (3 windows), firing positive trades only in windows 1 & 2 (window 3 = 0 trades)
    n_wfo = 135 * 24
    df_wfo = _make_bars(n_wfo, start="2025-01-01", freq="1h", seed=23)
    cutoff_w3 = pd.Timestamp("2025-04-20", tz="UTC")

    class _DropLastOOS(Strategy):
        key = "drop_last_oos"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"

        def generate(self, df):
            sig = Signals.empty(len(df))
            t = pd.to_datetime(df["time"], utc=True)
            sig.tp_dist = np.full(len(df), 0.004)
            sig.max_hold_bars = np.full(len(df), 4.0)
            for j in range(20, len(df) - 6, 12):
                if t.iloc[j] < cutoff_w3:
                    sig.direction[j] = 1
                    sig.risk_dist[j] = 0.002
                    sig.conf[j] = 90.0
            return sig

    ctx_wfo = BacktestContext(df_wfo, "EURUSD=X", _DropLastOOS(), contract_size=100_000.0, bar_minutes=60)
    wf = P.run_wfo(ctx_wfo)
    if wf.get("windows"):
        zero_wins = [w for w in wf["windows"] if w["oos_trades"] == 0]
        if zero_wins:
            pos_chk = next(c for c in wf["checks"] if "profitable OOS windows" in c["name"])
            assert pos_chk["value"] < 1.0

    # 4) run_multiple_testing_audit does not return PASS when pbo is None
    class _ConstZeroStrat(Strategy):
        key = "const_zero"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            return Signals.empty(len(df))

    ctx_z = BacktestContext(df_4k.iloc[:300].reset_index(drop=True), "EURUSD=X", _ConstZeroStrat(), contract_size=100_000.0, bar_minutes=15)
    mt_z = P.run_multiple_testing_audit(ctx_z, [{"r": 0.5} for _ in range(40)], n_candidates=4)
    assert mt_z["pbo"]["pbo"] is None
    assert mt_z["status"] in ("FAIL", "INCONCLUSIVE")


def test_portfolio_mixed_tf_corr_mtm_and_strict_legs_holdout(tmp_path, monkeypatch):
    from backtesting.pipeline import portfolio as PF, runner, settings as S, store
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.strategies import Signals, Strategy

    df_15m = _make_bars(400, start="2025-01-01", freq="15min", seed=30)
    df_1h = df_15m.set_index("time").resample("1h").agg({
        "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "spread": "mean"
    }).dropna().reset_index()

    class _MixedLegStrat(Strategy):
        key = "mixed_leg"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            sig = Signals.empty(len(df))
            sig.tp_dist = np.full(len(df), 0.004)
            sig.max_hold_bars = np.full(len(df), 4.0)
            for j in range(12, len(df) - 6, 8):
                sig.direction[j] = 1
                sig.risk_dist[j] = 0.002
                sig.conf[j] = 90.0
            return sig

    c15 = BacktestContext(df_15m, "EURUSD=X", _MixedLegStrat(), contract_size=100_000.0, bar_minutes=15)
    c1h = BacktestContext(df_1h, "EURUSD=X", _MixedLegStrat(), contract_size=100_000.0, bar_minutes=60)
    pf = PF.PortfolioBacktest({"s1::EURUSD=X": c15, "s2::EURUSD=X": c1h}, max_total_open=4, max_corr=0.95)
    res = pf.run()
    assert res["metrics"]["mtm_max_dd_pct"] is not None
    assert res["metrics"]["mtm_sharpe"] is not None

    # _legs_individually_validated rejects missing holdout_hash when require_holdout=True
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_legs.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    lj = store.create_job("s1", "EURUSD=X", 100, {}, name="Leg1")
    store.update_job(lj, status="completed", verdict="ROBUST", summary={"validation_level": "full"}, provenance={"timeframe": "15m"})
    assert runner._legs_individually_validated({
        "l1": {"strategy_ref": "s1", "symbol": "EURUSD=X", "timeframe": "15m", "require_holdout": True}
    }) is False


def test_store_recreate_lineage_trials_threads_and_validator_converter_forge(tmp_path, monkeypatch):
    from backtesting.pipeline import code_validator as cv, settings as S, store
    from intelligence.strategy_converter import verify_generated_strategy
    from intelligence.strategy_forge import _evaluate_and_nudge_on_is

    db_file = tmp_path / "recreate.db"
    monkeypatch.setattr(S, "DB_PATH", db_file)
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    jid1 = store.create_job("s", "EURUSD=X", 90)
    assert store.get_job(jid1) is not None

    # Unlink & recreate DB in-process without clearing _schema_ready -> must auto-recreate schema
    db_file.unlink()
    jid2 = store.create_job("s", "XAUUSD=X", 90)
    assert store.get_job(jid2) is not None

    # get_lineage_trials keeps distinct (symbol, timeframe) separate
    store.record_trial(job_id=jid2, lineage_id="lin_mtf", strategy_ref="s", code_hash="c1", params={"p": 1}, symbol="EURUSD=X", timeframe="15m", trades=20, returns=[0.1] * 20)
    store.record_trial(job_id=jid2, lineage_id="lin_mtf", strategy_ref="s", code_hash="c1", params={"p": 1}, symbol="XAUUSD=X", timeframe="1h", trades=25, returns=[0.2] * 25)
    got = store.get_lineage_trials("lin_mtf")
    assert {(r["symbol"], r["timeframe"]) for r in got} == {("EURUSD=X", "15m"), ("XAUUSD=X", "1h")}

    # JobState.emit concurrent stress
    st = store.JobState(jid2, {"created_at": store.now(), "strategy_ref": "s", "strategy_name": "S", "symbol": "XAUUSD=X", "days": 90})
    errs = []
    def _worker(tid):
        try:
            for k in range(20):
                st.emit("log", msg=f"t{tid}-{k}")
        except Exception as e:
            errs.append(e)
    ts = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in ts: t.start()
    for t in ts: t.join()
    st.close()
    assert not errs
    lines = (store.job_dir(jid2) / "events.jsonl").read_text(encoding="utf-8").splitlines()
    seqs = [json.loads(ln)["seq"] for ln in lines]
    assert seqs == list(range(1, len(seqs) + 1))

    # code_validator.ai_review_strategy_code fails closed when offline / non-JSON
    import intelligence.agent_council as ac
    monkeypatch.setattr(ac.BaseAgent, "_call_llm", lambda self, *a, **k: "")
    rev_off = cv.ai_review_strategy_code("class A(Strategy): pass", "A")
    assert rev_off["safe"] is False
    monkeypatch.setattr(ac.BaseAgent, "_call_llm", lambda self, *a, **k: "not json at all")
    rev_bad = cv.ai_review_strategy_code("class A(Strategy): pass", "A")
    assert rev_bad["safe"] is False

    # _DF_CACHE distinguishes DataFrames with same OHLC but different spread
    src_sp = '''
import numpy as np
from backtesting.pipeline.strategies import Signals, Strategy
class SpreadReader(Strategy):
    def generate(self, df):
        sig = Signals.empty(len(df))
        sig.conf[:] = df["spread"].to_numpy(float) * 1000.0
        return sig
'''
    df_a = _make_bars(30, freq="1h")
    df_b = df_a.copy()
    df_b["spread"] = 0.005
    r_a = cv.run_strategy_in_sandbox(src_sp, df_a, class_name="SpreadReader", persistent=True)
    r_b = cv.run_strategy_in_sandbox(src_sp, df_b, class_name="SpreadReader", persistent=True)
    assert abs(r_a["conf"][0] - r_b["conf"][0]) > 1.0

    # strategy_converter extended zero-signal check uses long_df & passes eff_tf in ctx["tf"]
    src_sparse = '''
import numpy as np
from backtesting.pipeline.strategies import Signals, Strategy
class SparseCtx(Strategy):
    TIMEFRAME = "15m"
    AUX_TIMEFRAMES = ("1h",)
    GATE_POLICY = "agnostic"
    def generate(self, df):
        return Signals.empty(len(df))
    def generate_with_context(self, df, ctx):
        sig = Signals.empty(len(df))
        assert "15m" in (ctx.get("tf") or {})
        if len(df) > 450:
            sig.direction[450::20] = 1
            sig.conf[450::20] = 85.0
            sig.grade[450::20] = 2
            sig.risk_dist[450::20] = df["close"].to_numpy(float)[450::20] * 0.01
        return sig
'''
    ver = verify_generated_strategy(src_sparse, timeframe="15m")
    assert ver["ok"] is True, ver
    assert ver["causality"] and not ver["causality"]["vacuous"]

    # strategy_forge _evaluate_and_nudge_on_is resamples coarser AUX_TIMEFRAMES from is_df when cache is absent
    src_forge_mtf = '''
import numpy as np
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy
class ForgeMTF(Strategy):
    TIMEFRAME = "1h"
    AUX_TIMEFRAMES = ("4h",)
    GATE_POLICY = "agnostic"
    PARAMS = (ParamSpec("step", 12, 8, 16, 4, "int"),)
    def generate(self, df):
        return Signals.empty(len(df))
    def generate_with_context(self, df, ctx):
        sig = Signals.empty(len(df))
        h4 = (ctx.get("tf") or {}).get("4h")
        if h4 is not None and len(h4) > 0:
            st = int(self.params["step"])
            sig.direction[20::st] = 1
            sig.conf[20::st] = 80.0
            sig.grade[20::st] = 2
            sig.risk_dist[20::st] = df["close"].to_numpy(float)[20::st] * 0.01
        return sig
'''
    is_df = _make_bars(240, freq="1h", seed=55)
    res_forge = _evaluate_and_nudge_on_is(
        src_forge_mtf, "ForgeMTF", "NO_CACHE_SYM=X",
        {"timeframe": "1h", "bar_minutes": 60, "is_df": is_df, "is_days": 10.0, "is_range": "test"},
    )
    assert res_forge["ran"] is True and res_forge["baseline_metrics"]["trades"] > 0
