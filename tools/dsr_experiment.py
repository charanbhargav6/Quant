"""DSR-only discrimination: for edge series and data-mined noise series, capture the exact (returns, n_trials, var) the audit
feeds to compute_deflated_sharpe, then re-score under alternative designs. Output: share with DSR >= 0.95 per variant."""
import sys, json, pathlib, numpy as np
sys.path[:0] = [str(pathlib.Path(__file__).resolve().parents[1]), str(pathlib.Path(__file__).resolve().parents[1] / "tests"), str(pathlib.Path(__file__).parent)]
import validator_calibration as V
from backtesting.pipeline import phases as P
orig = P.compute_deflated_sharpe; cap = {}
def wrap(rets, n_trials, var_sharpe_trials=None):
    cap.update(r=rets, n=n_trials, v=var_sharpe_trials); return orig(rets, n_trials, var_sharpe_trials=var_sharpe_trials)
P.compute_deflated_sharpe = wrap
VARIANTS = {"current (N=24, empirical var)": lambda c: (c["n"], c["v"]), "null var 1/(T-1), N=24": lambda c: (24, None),
            "null var, N=12": lambda c: (12, None), "null var, N=6": lambda c: (6, None)}
def score(scn, seeds, drift):
    out = {k: [] for k in VARIANTS}; ts = []
    for s in seeds:
        bars = V.make_series(12000, s, drift); is_b = bars.iloc[:8400]
        params = V.mine_params(is_b) if scn == "mined" else {}
        ctx = V.make_ctx(is_b, V.MACross(params)); res = ctx.run()
        if len(res["trades"]) < 30: continue
        P.run_multiple_testing_audit(ctx, res["trades"], lineage_trials=[], code_hash="x")
        ts.append(V.summarize(res["trades"], ctx=ctx)["t_stat"])
        for k, f in VARIANTS.items():
            n, v = f(cap); out[k].append(orig(cap["r"], n, var_sharpe_trials=v)["dsr"])
    return out, ts
if __name__ == "__main__":
    scn, drift, n0, cnt = sys.argv[1], float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    o, ts = score(scn, range(n0, n0 + cnt), drift)
    print(f"{scn} drift={drift:g} n={len(ts)} mean_t={np.mean(ts):.2f}")
    for k, v in o.items(): print(f"  {k:<32} share DSR>=0.95: {np.mean(np.asarray(v) >= .95):5.1%}   median DSR {np.median(v):.2f}")
