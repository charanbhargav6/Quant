"""
Validator-validation harness: how often does the REAL pipeline pass strategies it should not (false-pass rate) and
how often does it pass real edges (power)?  Uses the actual phases (MC, WFO, sensitivity, DSR/PBO) and the frozen-holdout
gate on synthetic data with a KNOWN truth.  Mirrors runner.run_job's verdict logic (IS gates -> single holdout look).

  python tools/validator_calibration.py run --scenario noise  --n-trials 40 --out calib.jsonl
  python tools/validator_calibration.py run --scenario mined  --n-trials 40 --out calib.jsonl
  python tools/validator_calibration.py run --scenario edge --drift 0.0002 --n-trials 40 --out calib.jsonl
  python tools/validator_calibration.py report calib.jsonl

Scenarios
  noise : pure random walk, ONE pre-chosen strategy (default params)           -> false-pass rate of a lone candidate
  mined : pure random walk, best of K parameter sets picked on in-sample data  -> false-pass rate of a data-mined strategy
  edge  : regime-switching drift of size --drift (per bar), default params     -> power vs edge size
"""
import argparse, itertools, json, math, pathlib, sys, time
import numpy as np, pandas as pd
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from backtesting.pipeline import settings as S, phases as P
try:
    from backtesting.pipeline import holdout as HO          # absent on pre-P0 trees: holdout stage is skipped there
except ImportError:
    HO = None
import inspect
from backtesting.pipeline.engine import summarize
from p0_harness import MACross, make_ctx

NOOP = (lambda f, msg="": None, lambda: None)
GRID = list(itertools.product([5, 10, 15, 20], [20, 30, 40, 50, 60, 70, 80]))


def make_series(n, seed, drift, sigma=0.0015, regime=150):
    rng = np.random.default_rng(seed)
    d = np.repeat(rng.choice([-1, 1], n // regime + 1) * drift, regime)[:n]
    c = 1.10 * np.exp(np.cumsum(d + rng.normal(0, sigma, n))); o = np.r_[c[0], c[:-1]]
    wick = np.abs(rng.normal(0, sigma * 0.5, n)) * c
    return pd.DataFrame({"time": pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC"), "open": o,
                         "high": np.maximum(o, c) + wick, "low": np.minimum(o, c) - wick, "close": c,
                         "volume": 100.0, "spread": np.zeros(n)})


def mine_params(is_bars, k=None, seed=0, collect=None):
    """k=None: legacy 28-variant grid. k=N: N random variants from a large grid (heavy data-mining).
    collect: list that receives (params, per-trade returns) for every variant tried (what a trial registry would hold)."""
    grid = GRID if k is None else [(int(f), int(s)) for f, s in np.random.default_rng(seed).choice(
        [(f, s) for f in range(3, 31) for s in range(15, 121, 3) if f < s], size=k, replace=False)]
    best, bt = None, -1e9
    for f, s in grid:
        ctx = make_ctx(is_bars, MACross({"fast": f, "slow": s})); res = ctx.run(); m = summarize(res["trades"], ctx=ctx)
        if collect is not None and m["trades"] >= 5: collect.append(({"fast": f, "slow": s}, [float(t["r"]) for t in res["trades"]]))
        if m["trades"] >= S.MIN_TRADES and m["t_stat"] > bt:
            best, bt = {"fast": f, "slow": s}, m["t_stat"]
    return best or {}


def _legacy_mine_params(is_bars):
    """Analyst behaviour: try every variant on in-sample data, keep the best t-stat (min trades respected)."""
    best, bt = None, -1e9
    for f, s in GRID:
        ctx = make_ctx(is_bars, MACross({"fast": f, "slow": s})); m = summarize(ctx.run()["trades"], ctx=ctx)
        if m["trades"] >= S.MIN_TRADES and m["t_stat"] > bt:
            best, bt = {"fast": f, "slow": s}, m["t_stat"]
    return best or {}


def pipeline_once(bars, params, is_pct=0.70, embargo=5, lineage_trials=None):
    n = len(bars); is_end = int(n * is_pct); ho_start = is_end + embargo
    ctx = make_ctx(bars.iloc[:is_end], MACross(params)); res = ctx.run(); m = summarize(res["trades"], ctx=ctx)
    out = {"is_trades": m["trades"], "is_exp": round(m["expectancy_r"], 3), "is_t": round(m["t_stat"], 2)}
    checks = [(c["name"], c["ok"]) for c in __import__("backtesting.pipeline.runner", fromlist=["_gate_backtest"])._gate_backtest(m)]
    if m["trades"] < S.MIN_TRADES: return {**out, "verdict": "INCONCLUSIVE_LOW_SAMPLE", "stage": "backtest"}
    if not all(ok for _, ok in checks): return {**out, "verdict": "NEGATIVE", "stage": "backtest"}
    mc = P.run_monte_carlo(res["trades"]); wf = P.run_wfo(ctx, *NOOP); se = P.run_sensitivity(ctx, *NOOP)
    kw = {"code_hash": "calib"} if "code_hash" in inspect.signature(P.run_multiple_testing_audit).parameters else {}
    mt = P.run_multiple_testing_audit(ctx, res["trades"], lineage_trials=lineage_trials or [], **kw)
    stat = {"monte_carlo": mc["status"], "wfo": wf["status"], "sensitivity": se["status"]}
    if mt.get("status") == "FAIL": stat["multiple_testing"] = "FAIL"
    out["stat"] = stat; out["dsr"] = mt["dsr"]["dsr"]; out["pbo"] = mt["pbo"].get("pbo")
    is_pass = all(stat.get(k) == "PASS" for k in ("monte_carlo", "wfo", "sensitivity")) and stat.get("multiple_testing") != "FAIL"
    if is_pass and HO is not None:
        full = make_ctx(bars, MACross(params)); r = full.run(None, start=ho_start, end=n, exit_end=n)
        mh = summarize(r["trades"], ctx=full)
        keep = {k: mh[k] for k in ("trades", "expectancy_r", "profit_factor", "t_stat")}
        g = HO.gate(keep, HO.required_t(1), max(int(S.WFO.get("MIN_OOS_TRADES", 20)), int(getattr(S, "HOLDOUT_MIN_TRADES", 30))), False)
        stat["holdout"] = g["status"]; out["ho_t"] = round(keep["t_stat"], 2); out["ho_trades"] = keep["trades"]
    failed = [k for k, v in stat.items() if v == "FAIL"]; inc = [k for k, v in stat.items() if v == "INCONCLUSIVE"]
    out["verdict"] = "ROBUST" if not failed and not inc else ("FAILED_" + "+".join(sorted(failed))) if failed else "INCONCLUSIVE"
    out["stage"] = "pass" if out["verdict"] == "ROBUST" else (failed or inc)[0]
    return out


def run(a):
    n = a.n_bars; t0 = time.time()
    with open(a.out, "a") as fh:
        for i in range(a.n_trials):
            seed = a.start_seed + i; drift = a.drift if a.scenario == "edge" else 0.0
            bars = make_series(n, seed, drift)
            if a.scenario == "mined" and a.mine_k:
                from backtesting.pipeline import store as _st
                col = []; params = mine_params(bars.iloc[:int(n * 0.70)], k=a.mine_k, seed=seed, collect=col)
                reg = [dict(code_hash="calib", params_hash=_st._hash_obj({**{"fast": 10, "slow": 40}, **p}), trades=len(r), returns_json=json.dumps(r)) for p, r in col]
                for label, lt in (("hidden", None), ("registered", reg)):      # same data, same winner: only the registry differs
                    row = {"scenario": f"mined_k{a.mine_k}_{label}", "drift": 0.0, "seed": seed, "params": params, **pipeline_once(bars, params, lineage_trials=lt)}
                    fh.write(json.dumps(row) + "\n")
                fh.flush()
            else:
                params = mine_params(bars.iloc[:int(n * 0.70)]) if a.scenario == "mined" else {}
                row = {"scenario": a.scenario, "drift": drift, "seed": seed, "params": params, **pipeline_once(bars, params)}
                fh.write(json.dumps(row) + "\n"); fh.flush()
            if time.time() - t0 > a.budget_s: print(f"time budget reached after {i + 1} trials"); break


def wilson(k, n, z=1.96):
    if n == 0: return (0.0, 0.0)
    p = k / n; d = 1 + z * z / n; c = p + z * z / (2 * n); w = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - w) / d, (c + w) / d)


def report(path):
    rows = [json.loads(l) for l in open(path) if l.strip()]
    df = pd.DataFrame(rows); df["key"] = df.scenario + df.drift.map(lambda x: f" drift={x:g}" if x else "")
    print(f"{'scenario':<24}{'n':>4}{'ROBUST':>8}{'rate':>7}{'95% CI':>16}   where the rest were stopped")
    for k, g in df.groupby("key"):
        n = len(g); r = int((g.verdict == "ROBUST").sum()); lo, hi = wilson(r, n)
        stages = g.stage.value_counts().to_dict(); stages.pop("pass", None)
        print(f"{k:<24}{n:>4}{r:>8}{r / n:>7.1%}   [{lo:.1%},{hi:.1%}]   {stages}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run"); r.add_argument("--scenario", choices=["noise", "mined", "edge"], required=True)
    r.add_argument("--drift", type=float, default=0.0002); r.add_argument("--n-trials", type=int, default=40)
    r.add_argument("--start-seed", type=int, default=0); r.add_argument("--out", default="calib.jsonl")
    r.add_argument("--budget-s", type=float, default=240); r.add_argument("--n-bars", type=int, default=12000); r.add_argument("--mine-k", type=int, default=0)
    p = sp.add_parser("report"); p.add_argument("path")
    a = ap.parse_args(); run(a) if a.cmd == "run" else report(a.path)
