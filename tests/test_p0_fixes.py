"""Regression tests for the P0 fixes. Each test fails on the pre-patch code."""
import re, numpy as np, pytest
from backtesting.pipeline import settings as S, store, phases as P, holdout as HO, engine
from backtesting.pipeline.strategies import causality_check
from backtesting.pipeline.strategy_lint import lint_strategy_source, has_blocking_issues
from p0_harness import make_bars, make_ctx, MACross, LeakyStrategy

NOOP = (lambda f, msg="": None, lambda: None)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt.db")
    store._schema_ready.clear()
    return tmp_path


@pytest.fixture()
def low_min_trades(monkeypatch):
    """Harness holdouts have ~13 trades; lower the trade floor so the single-look / taint logic is exercised."""
    monkeypatch.setattr(S, "HOLDOUT_MIN_TRADES", 5, raising=False)
    monkeypatch.setitem(S.WFO, "MIN_OOS_TRADES", 5)


@pytest.fixture(scope="module")
def bars():
    return make_bars()


# ── 1. scorecard: unassessed != pass ───────────────────────────────────────────────
def test_zero_cost_run_is_unassessed_and_caps_grade(bars):
    ctx = make_ctx(bars); res = ctx.run(); m = engine.summarize(res["trades"], ctx=ctx)
    mc = P.run_monte_carlo(res["trades"]); wf = P.run_wfo(ctx, *NOOP); se = P.run_sensitivity(ctx, *NOOP)
    mt = P.run_multiple_testing_audit(ctx, res["trades"], lineage_trials=[], code_hash="c")
    sc = P.compute_robustness_scorecard(m, mc, wf, se, mt, price_path_res=None)
    assert any("Cost" in n for n in sc["unassessed"]), "zero modelled cost must be unassessed, not full marks"
    assert any("Price-Path" in n for n in sc["unassessed"])
    assert not sc["grade"].startswith("A") and sc["coverage"] < 1.0


# ── 2. Kelly units ────────────────────────────────────────────────────────────────
def test_half_kelly_multiple_is_f_star_over_risk():
    r = np.tile([1.02, -0.98], 200)                       # mean 0.02R, var ~1.0 -> f*/2 ~ 0.01 = exactly 1x of a 1% risk
    out = P.run_sizing_comparison(np.tile(r, (50, 1)), r, risk=0.01)
    k = [x for x in out if x.startswith("Half-Kelly")][0]
    assert float(re.search(r"\(([\d.]+)x\)", k).group(1)) == pytest.approx(1.0, abs=0.02)   # old code: 0.01x


# ── 3. joint nudge: dead draws are failures ────────────────────────────────────────
def test_joint_nudge_counts_non_trading_draws_as_failures(bars):
    class Dead(type(make_ctx(bars))):
        def run(self, params=None, **kw):
            res = super().run(params, **kw)
            if (params or {}).get("slow", 40) >= 50:       # strategy "stops trading" under this nudge
                res = {**res, "trades": res["trades"][:3]}
            return res
    se = P.run_sensitivity(Dead(bars.reset_index(drop=True), "TESTFX", MACross(), commission_per_lot=0.0,
                                bar_minutes=60, d1_mode="utc"), *NOOP)
    mm = se["metrics"]; draws = 40
    assert mm["joint_inactive_draws"] > 0
    assert mm["joint_positive_share"] <= 1 - mm["joint_inactive_draws"] / draws + 1e-9


# ── 4. registry write failures are never silent ────────────────────────────────────
def test_trial_hook_failure_aborts_validation(bars):
    def boom(**kw): raise OSError("disk full")
    with pytest.raises(RuntimeError, match="trial registry write failed"):
        P.run_wfo(make_ctx(bars), *NOOP, trial_hook=boom)


# ── 5. DSR trial identity + units ──────────────────────────────────────────────────
def test_trial_identity_ignores_window_and_never_uses_annualised_sharpe(bars):
    ctx = make_ctx(bars); res = ctx.run()
    rows = [dict(code_hash="old", params_hash="h1", trades=40, sharpe=500.0, returns_json=None, window_key=f"wfo_{i}") for i in range(5)]
    rows += [dict(code_hash="old", params_hash="h2", trades=40, sharpe=500.0, returns_json=None, window_key="wfo_1"),
             dict(code_hash="new", params_hash="h1", trades=40, sharpe=500.0, returns_json=None, window_key="wfo_1")]
    mt = P.run_multiple_testing_audit(ctx, res["trades"], lineage_trials=rows, code_hash="cur")
    d = mt["dsr"]
    assert d["registry_trials"] == 3                       # 7 rows, 3 distinct (code_hash, params_hash)
    assert d["n_trials"] == 3 + d["candidate_trials"]
    assert d["sr_star"] < 1.0                              # annualised 500 must not leak into the per-trade variance
    assert d["var_source"] == "default 1/(T-1)"            # PBO perturbations must not contaminate DSR variance
    assert mt["pbo"]["purge_bars"] >= S.WFO.get("PURGE_BARS", 5)


def test_dsr_uses_null_var_without_registry_and_calibration_harness(bars):
    ctx = make_ctx(bars); res = ctx.run()
    mt = P.run_multiple_testing_audit(ctx, res["trades"], lineage_trials=[], code_hash="c")
    expected_null_var = round(1.0 / max(2.0, len(res["trades"]) - 1.0), 6)
    assert mt["dsr"]["var_source"] == "default 1/(T-1)"
    assert mt["dsr"]["var_sr"] == pytest.approx(expected_null_var, abs=1e-6)

    from tools import validator_calibration as vc
    out = vc.pipeline_once(vc.make_series(12000, seed=0, drift=0.0), {})
    assert out["verdict"] != "ROBUST"


# ── 6. causality: signal-bar sampling + poison test ────────────────────────────────
def _legacy_check(strategy, df, n_samples=6, seed=1):
    """The OLD behaviour: 6 random bars, truncation only."""
    rng = np.random.default_rng(seed); n = len(df); lo = min(260, max(5, n // 3))
    full = strategy.generate(df); bad = 0
    for j in rng.integers(lo, max(lo + 1, n - 2), n_samples):
        part = strategy.generate(df.iloc[: j + 1].reset_index(drop=True))
        if (int(full.direction[j]), float(full.conf[j])) != (int(part.direction[j]), float(part.conf[j])): bad += 1
    return bad


def test_causality_check_catches_rare_lookahead_that_old_check_missed(bars):
    tail = bars.iloc[-3000:].reset_index(drop=True); leak = LeakyStrategy()
    old_caught = sum(_legacy_check(leak, tail, seed=s) > 0 for s in range(20))
    new_caught = sum(not causality_check(leak, tail, n_samples=10, seed=s)["ok"] for s in range(20))
    assert new_caught == 20, "new check must catch the leak on every seed"
    assert old_caught < 20


def test_causality_check_passes_clean_strategy_and_reports_signal_coverage(bars):
    r = causality_check(MACross(), bars.iloc[-3000:].reset_index(drop=True), n_samples=10, seed=7)
    assert r["ok"] and r["signal_bars_tested"] > 0 and r["poison_tested"] > 0 and not r["vacuous"]


# ── 7. lint ───────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("src,rule", [
    ("x = df.close.shift(-1)", "future-shift"), ("x = df.close.rolling(5, center=True).mean()", "centered-window"),
    ("x = df.close.bfill()", "backfill"), ("import os", "import"), ("open('f')", "call")])
def test_lint_blocks_unsafe_patterns(src, rule):
    iss = lint_strategy_source(src)
    assert has_blocking_issues(iss) and any(i["rule"] == rule for i in iss)


def test_lint_allows_causal_code():
    assert not has_blocking_issues(lint_strategy_source("x = df.close.shift(1)\ny = df.close.rolling(5).mean().shift(1)"))


# ── 8. frozen, single-use holdout ──────────────────────────────────────────────────
def test_holdout_is_frozen_across_new_data_and_rolled_windows(db, bars):
    p1 = HO.plan_split("TESTFX", "1h", bars, 70, 5, "j1"); assert p1["available"] and p1["frozen_now"]
    ext = make_bars(6600, seed=9)                                    # a later run: "today" moved, more bars exist
    p2 = HO.plan_split("TESTFX", "1h", ext, 70, 5, "j2")
    assert not p2["frozen_now"] and p2["holdout_start"] == p1["holdout_start"] and p2["key"] == p1["key"]
    assert p2["ho_end_idx"] == p1["ho_end_idx"], "bars after the frozen end are reserved for forward testing"
    rolled = bars.iloc[100:].reset_index(drop=True)                  # data window slid forward by 100 bars
    p3 = HO.plan_split("TESTFX", "1h", rolled, 70, 5, "j3")
    assert p3["available"] and p3["key"] == p1["key"] and p3["is_end_idx"] == p1["is_end_idx"] - 100


def test_holdout_unavailable_when_frozen_start_not_in_window(db, bars):
    HO.plan_split("TESTFX", "1h", bars, 70, 5, "j1")
    assert not HO.plan_split("TESTFX", "1h", bars.iloc[:300].reset_index(drop=True), 70, 5, "j2")["available"]


def test_holdout_peeks_taint_per_lineage_and_raise_bar_globally(db, bars, low_min_trades):
    plan = HO.plan_split("TESTFX", "1h", bars, 70, 5, "j1")
    full = make_ctx(bars.iloc[: plan["ho_end_idx"]])
    kw = dict(code_hash="c", symbol="TESTFX", timeframe="1h")
    a = HO.run_holdout(full, plan, job={"id": "j1", "lineage_id": "LA", "strategy_ref": "s"}, **kw)
    assert a["audit"]["eval_index"] == 1 and not a["audit"]["tainted"] and a["audit"]["global_peeks"] == 1
    a2 = HO.run_holdout(full, plan, job={"id": "j2", "lineage_id": "LA", "strategy_ref": "s"}, **kw)
    assert a2["audit"]["tainted"] and a2["status"] == "FAIL"           # same lineage looking twice
    b = HO.run_holdout(full, plan, job={"id": "j3", "lineage_id": "LB", "strategy_ref": "s"}, **kw)
    assert not b["audit"]["tainted"] and b["audit"]["global_peeks"] == 3
    assert b["audit"]["required_t"] > a["audit"]["required_t"] + 0.4   # multiplicity: bar rises with every look


def test_inconclusive_holdout_does_not_spend_the_look_or_leak_performance(db, bars, low_min_trades):
    plan = HO.plan_split("TESTFX", "1h", bars, 70, 5, "j1")
    short = {**plan, "ho_end_idx": plan["ho_start_idx"] + 80}               # ~80 bars -> far fewer than the minimum trades
    full = make_ctx(bars.iloc[: short["ho_end_idx"]]); kw = dict(code_hash="c", symbol="TESTFX", timeframe="1h")
    r = HO.run_holdout(full, short, job={"id": "j1", "lineage_id": "LA", "strategy_ref": "s"}, **kw)
    assert r["status"] == "INCONCLUSIVE" and set(r["metrics"]) == {"trades"} and r["audit"]["peek_recorded"] is False
    assert store.count_holdout_peeks_global("TESTFX", "1h", plan["key"]) == 0     # nothing recorded
    ok = HO.run_holdout(make_ctx(bars.iloc[: plan["ho_end_idx"]]), plan, job={"id": "j2", "lineage_id": "LA", "strategy_ref": "s"}, **kw)
    assert ok["audit"]["eval_index"] == 1 and not ok["audit"]["tainted"]          # the lineage still has its one look


def test_holdout_requires_confidence_not_just_positive_expectancy():
    m = dict(trades=40, expectancy_r=0.01, profit_factor=1.02, t_stat=0.2)
    assert HO.gate(m, HO.required_t(1), 30, False)["status"] == "FAIL"     # old gate: PASS
    assert HO.gate({**m, "trades": 12}, HO.required_t(1), 30, False)["status"] == "INCONCLUSIVE"


# ── 9. store ───────────────────────────────────────────────────────────────────────
def test_with_conn_closes_connection(db):
    import sqlite3
    c = store.conn()
    with c: pass
    with pytest.raises(sqlite3.ProgrammingError): c.execute("select 1")
