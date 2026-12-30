"""P6 unit tests: DSR multiple-testing deflation, CSCV PBO, Trial Registry integration, single-use holdout isolation."""
import json
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import phases as P, runner, settings as S, store


def test_deflated_sharpe_penalizes_trial_count_and_non_normality():
    rng = np.random.default_rng(42)
    rets = rng.normal(0.55, 1.0, size=120)
    d1 = P.compute_deflated_sharpe(rets, n_trials=1)
    d50 = P.compute_deflated_sharpe(rets, n_trials=50, var_sharpe_trials=0.05)
    d2000 = P.compute_deflated_sharpe(rets, n_trials=2000, var_sharpe_trials=0.05)
    assert d1["dsr"] > d50["dsr"] > d2000["dsr"]
    assert d2000["sr_star"] > d50["sr_star"] > 0.0


def test_cscv_pbo_distinguishes_true_alpha_from_overfit_noise():
    rng = np.random.default_rng(7)
    T = 160
    # True alpha case: col 0 is consistently strong positive; cols 1..5 are zero-mean noise
    M_good = rng.normal(0.0, 1.0, size=(T, 6))
    M_good[:, 0] = rng.normal(0.5, 0.4, size=T)
    res_good = P.compute_pbo_cscv(M_good)
    assert res_good["pbo"] is not None and res_good["pbo"] == 0.0

    # Zero-alpha noise matrix with multiple noise configs has non-zero / elevated PBO
    M_noise = rng.normal(0.0, 1.0, size=(T, 20))
    res_noise = P.compute_pbo_cscv(M_noise)
    assert res_noise["pbo"] is not None and res_noise["pbo"] > 0.2


def _make_passing_bars(n: int = 16000, seed: int = 5):
    rng = np.random.default_rng(seed)
    reg = 75
    drift = np.repeat(rng.choice([-1, 1], n // reg + 1) * 0.00055, reg)[:n]
    r = drift + rng.normal(0, 0.0010, n)
    c = 1.10 * np.exp(np.cumsum(r))
    o = np.r_[c[0], c[:-1]]
    wick = np.abs(rng.normal(0, 0.0004, n)) * c
    t = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    return pd.DataFrame({
        "time": t, "open": o, "high": np.maximum(o, c) + wick, "low": np.minimum(o, c) - wick,
        "close": c, "volume": np.full(n, 100.0), "spread": np.full(n, 0.00005),
    })


def _make_fast_ma_strategy():
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

    class _FastMAPass(Strategy):
        key = "p6_fastma_pass"
        label = "P6 FastMA Pass"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        PARAMS = (
            ParamSpec("fast", 6, 4, 12, 2, "int"),
            ParamSpec("slow", 22, 14, 38, 6, "int"),
        )

        def generate(self, df):
            n = len(df)
            c = df["close"]
            f = c.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
            s = c.ewm(span=int(self.params["slow"]), adjust=False).mean().to_numpy()
            up = (f > s) & (np.r_[False, f[:-1] <= s[:-1]])
            dn = (f < s) & (np.r_[False, f[:-1] >= s[:-1]])
            sig = Signals.empty(n)
            sig.direction[:] = np.where(up, 1, np.where(dn, -1, 0))
            sig.conf[:] = 100.0
            return sig

    return _FastMAPass()


def test_single_use_holdout_audit_and_taint_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_p6.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    monkeypatch.setattr(S, "HOLDOUT_MAX_EVALS", 1)
    monkeypatch.setattr(S, "COUNCIL_ON_PHASE_FAILURE", False)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    # 1) Failed in-sample run (smoke data fails multiple testing) MUST leave holdout NOT_EVALUATED and un-peeked
    n = 18000
    rng = np.random.default_rng(2026)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    rets = 0.00022 * np.sin(np.linspace(0, 14 * np.pi, n)) + rng.normal(0.0, 0.0008, n)
    c = 1.10 * np.exp(np.cumsum(rets))
    o = np.r_[1.10, c[:-1]]
    h = np.maximum(o, c) + np.abs(rng.normal(0, 0.0004, n))
    l = np.minimum(o, c) - np.abs(rng.normal(0, 0.0004, n))
    csv_smoke = tmp_path / "eurusd_15m.csv"
    pd.DataFrame({"time": times, "open": o, "high": h, "low": l, "close": c,
                  "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001)}).to_csv(csv_smoke, index=False)

    opts_smoke = {
        "data_path": str(csv_smoke), "timeframe": "15m", "contract_size": 100_000.0,
        "holdout_isolate": True, "is_pct": 70.0, "cache_only": True, "price_path_mc": False,
    }
    jid_fail = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 150, opts_smoke, name="Smoke P6", lineage_id="lin_p6_fail")
    runner.run_job(jid_fail)
    j_fail = store.get_job(jid_fail)
    snap_fail = store.read_snapshot(jid_fail)
    assert snap_fail["holdout"]["status"] == "NOT_EVALUATED"
    assert j_fail["summary"]["holdout_tainted"] is False
    assert store.get_frozen_holdout("EURUSD=X", "15m") is not None
    with store.conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM holdout_evals").fetchone()[0] == 0
    assert store.count_trials("lin_p6_fail") >= 2

    # 2) Positive-path integration through runner.run_job: all IS gates PASS -> holdout evaluated once
    csv_pass = tmp_path / "eurusd_1h_pass.csv"
    _make_passing_bars(16000, seed=5).to_csv(csv_pass, index=False)
    monkeypatch.setattr(
        runner, "resolve",
        lambda ref, sym=None: (_make_fast_ma_strategy(), {
            "name": "P6 FastMA Pass", "symbol": sym or "EURUSD=X", "timeframe": "1h", "lineage_id": "lin_pass_a",
        }),
    )
    opts_pass = {
        "data_path": str(csv_pass), "timeframe": "1h", "contract_size": 100_000.0,
        "holdout_isolate": True, "is_pct": 70.0, "cache_only": True, "friction_profile": "zero",
        "price_path_n": 5,
    }
    jid1 = store.create_job("custom:p6_fastma_pass", "EURUSD=X", 660, opts_pass, name="P6 Pass 1", lineage_id="lin_pass_a")
    runner.run_job(jid1)
    j1 = store.get_job(jid1)
    snap1 = store.read_snapshot(jid1)
    ho1 = snap1["holdout"]
    assert ho1["status"] in ("PASS", "FAIL")
    assert ho1["status"] == "PASS"
    assert j1["verdict"] == "ROBUST"
    assert ho1["audit"]["eval_index"] == 1
    assert ho1["audit"]["tainted"] is False
    assert ho1["audit"]["global_peeks"] == 1
    assert ho1["audit"]["required_t"] > 0
    assert snap1["phases"]["backtest"]["detail"]["is_oos"]["holdout_plan"]["frozen_now"] is True
    assert (tmp_path / "runs" / jid1 / "trades.json").exists()
    assert (tmp_path / "runs" / jid1 / "provenance.json").exists()

    # 3) Second run for same lineage reuses frozen holdout -> tainted/FAIL and MUST NOT trigger council
    council_called = []
    monkeypatch.setattr(runner.notify, "forward_to_council", lambda *a, **k: council_called.append(1) or {"status": "skipped"})
    jid2 = store.create_job("custom:p6_fastma_pass", "EURUSD=X", 660, {**opts_pass, "council_review": True}, name="P6 Pass 2", lineage_id="lin_pass_a")
    runner.run_job(jid2)
    j2 = store.get_job(jid2)
    snap2 = store.read_snapshot(jid2)
    ho2 = snap2["holdout"]
    assert snap2["phases"]["backtest"]["detail"]["is_oos"]["holdout_plan"]["frozen_now"] is False
    assert ho2["audit"]["eval_index"] == 2
    assert ho2["audit"]["tainted"] is True
    assert ho2["status"] == "FAIL"
    assert j2["summary"]["holdout_tainted"] is True
    assert "HOLDOUT" in (j2["verdict"] or "")
    assert not council_called, "holdout failure must never trigger council iteration"

    # 4) Different lineage is not tainted, increments global_peeks, and raises required_t
    jid3 = store.create_job("custom:p6_fastma_pass", "EURUSD=X", 660, opts_pass, name="P6 Pass 3", lineage_id="lin_pass_b")
    runner.run_job(jid3)
    snap3 = store.read_snapshot(jid3)
    ho3 = snap3["holdout"]
    assert ho3["audit"]["tainted"] is False
    assert ho3["audit"]["eval_index"] == 1
    assert ho3["audit"]["global_peeks"] == 3
    assert ho3["audit"]["required_t"] > ho1["audit"]["required_t"]


def test_runner_aborts_on_trial_registry_write_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_err.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    csv_pass = tmp_path / "eurusd_1h_err.csv"
    _make_passing_bars(4000, seed=9).to_csv(csv_pass, index=False)
    monkeypatch.setattr(
        runner, "resolve",
        lambda ref, sym=None: (_make_fast_ma_strategy(), {
            "name": "P6 FastMA Err", "symbol": sym or "EURUSD=X", "timeframe": "1h", "lineage_id": "lin_err",
        }),
    )
    def _boom(**kw):
        raise OSError("disk full")
    monkeypatch.setattr(store, "record_trial", _boom)

    jid = store.create_job("custom:p6_fastma_pass", "EURUSD=X", 160, {
        "data_path": str(csv_pass), "timeframe": "1h", "contract_size": 100_000.0, "cache_only": True,
    }, name="TrialFail", lineage_id="lin_err")
    runner.run_job(jid)
    job = store.get_job(jid)
    assert job["status"] == "failed"
    assert "trial registry write failed" in (job.get("error") or "") or "trial registry write failed" in (store.read_snapshot(jid).get("verdict_detail") or "")


def test_full_runner_pipeline_under_new_strict_defaults_and_low_freq_inconclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_defaults.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    monkeypatch.setattr(S, "COUNCIL_ON_PHASE_FAILURE", False)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    # 1) Minimal default opts (no manual toggles!) activates all strict safety & realism defaults
    n = 18000
    rng = np.random.default_rng(31415)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    rets = 0.00022 * np.sin(np.linspace(0, 14 * np.pi, n)) + rng.normal(0.0, 0.0008, n)
    c = 1.10 * np.exp(np.cumsum(rets))
    o = np.r_[1.10, c[:-1]]
    h = np.maximum(o, c) + np.abs(rng.normal(0, 0.0004, n))
    l = np.minimum(o, c) - np.abs(rng.normal(0, 0.0004, n))
    csv_15m = tmp_path / "default_15m.csv"
    pd.DataFrame({"time": times, "open": o, "high": h, "low": l, "close": c,
                  "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001)}).to_csv(csv_15m, index=False)

    opts_default = {"data_path": str(csv_15m), "timeframe": "15m", "contract_size": 100_000.0, "cache_only": True}
    jid = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 150, opts_default, name="StrictDefaults", lineage_id="lin_def")
    runner.run_job(jid)
    job = store.get_job(jid)
    snap = store.read_snapshot(jid)
    assert job["status"] == "completed"
    st_snap = job["provenance"]["settings"]
    assert st_snap["HOLDOUT_ISOLATE"] is True
    assert st_snap["ENABLE_DSR_PBO_GATES"] is True
    assert st_snap["ALLOW_SESSION_GAPS"] is True
    assert st_snap["ASK_SHORT_TRIGGERS"] is True
    assert st_snap["USE_EXIT_SPREAD"] is True
    assert st_snap["WFO"]["CLIP_IS_EXITS"] is True
    assert st_snap["WFO"]["PURGE_BARS"] >= 5
    assert st_snap["WFO"]["EMBARGO_BARS"] >= 5
    assert snap["phases"]["backtest"]["detail"]["is_oos"]["holdout_plan"]["holdout_start"]
    assert snap["holdout"]["status"] in ("PASS", "FAIL", "NOT_EVALUATED")
    if snap["holdout"]["status"] == "NOT_EVALUATED":
        assert "did not all pass" in (snap["holdout"].get("reason") or "")
    else:
        assert snap["holdout"]["audit"]["isolated"] is True
    assert snap["phases"]["sensitivity"]["detail"]["multiple_testing"]["dsr"] is not None
    assert job["summary"]["dsr"] is not None

    # 2) Low-frequency D1 data (< MIN_TRADES) under default opts cleanly yields INCONCLUSIVE (never crash or fake PASS)
    n_d1 = 300
    d1_times = pd.date_range("2024-01-01", periods=n_d1, freq="B", tz="UTC")
    dc = 1.10 + np.linspace(0.0, 0.05, n_d1)
    do = np.r_[1.10, dc[:-1]]
    csv_d1 = tmp_path / "low_freq_d1.csv"
    pd.DataFrame({"time": d1_times, "open": do, "high": np.maximum(do, dc) + 0.002,
                  "low": np.minimum(do, dc) - 0.002, "close": dc,
                  "volume": np.full(n_d1, 1000.0), "spread": np.full(n_d1, 0.0001)}).to_csv(csv_d1, index=False)
    jid_low = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 300,
                               {"data_path": str(csv_d1), "timeframe": "1d", "contract_size": 100_000.0, "cache_only": True},
                               name="LowFreqD1", lineage_id="lin_d1")
    runner.run_job(jid_low)
    job_low = store.get_job(jid_low)
    assert job_low["status"] == "inconclusive"
    assert job_low["verdict"] == "INCONCLUSIVE_LOW_SAMPLE"
