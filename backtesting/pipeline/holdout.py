"""
Frozen, single-use holdout.

Problems this replaces (runner.py, old behaviour):
  * the holdout was "last 30% of the last N days ending today": the window moved daily, so the hash (which included the
    first/last timestamp and a content hash) changed and the peek counter silently reset;
  * the holdout was evaluated in the backtest phase of EVERY job (even NEGATIVE ones), so a council retry was a 2nd peek;
  * it ran on a cold-started context (no indicator warm-up, no embargo after the in-sample slice);
  * pass = expectancy > 0 and PF > 1 with >= 20 trades: no confidence requirement.

New rules:
  1. The first run for (symbol, timeframe) freezes [holdout_start, holdout_end] in `holdout_registry`. Everyone reuses it.
     Bars after holdout_end are reserved for forward testing and are never used.
  2. In-sample = every bar before holdout_start. The holdout is evaluated ONCE the in-sample phases have all passed.
  3. Evaluated on the full bar history (indicators warm) with an embargo after holdout_start.
  4. Peeks are counted per lineage (taint) and globally (multiplicity): the required t-statistic is Bonferroni-adjusted
     for the number of times anyone has looked at this holdout.
"""
import hashlib
from statistics import NormalDist
import pandas as pd
from . import settings as S, store


def _cfg(name, default):
    return getattr(S, name, default)


def holdout_key(symbol, timeframe, start, end) -> str:
    return hashlib.sha256(f"{symbol}|{timeframe}|{start}|{end}".encode()).hexdigest()[:16]


def plan_split(symbol, timeframe, bars: pd.DataFrame, is_pct: float, embargo_bars: int = 5, job_id: str = "") -> dict:
    """Locate the frozen holdout inside `bars` (freezing it on first use). Never raises for data problems."""
    n = len(bars)
    t = pd.to_datetime(bars["time"], utc=True).reset_index(drop=True)
    fr = store.get_frozen_holdout(symbol, timeframe)
    frozen_now = False
    if fr is None:
        split = max(1, int(n * float(is_pct) / 100.0))
        if split >= n - 20:
            return {"available": False, "reason": "not enough bars to freeze a holdout"}
        fr = store.freeze_holdout(symbol, timeframe, t.iloc[split].isoformat(), t.iloc[-1].isoformat(), job_id)
        frozen_now = True
    hs, he = pd.Timestamp(fr["holdout_start"]), pd.Timestamp(fr["holdout_end"])
    is_end = int(t.searchsorted(hs, side="left"))
    ho_end = int(t.searchsorted(he, side="right"))        # exclusive: later bars stay untouched for forward testing
    ho_start = min(is_end + max(0, int(embargo_bars)), ho_end - 1)
    if is_end < 50:
        return {"available": False, "reason": f"frozen holdout starts at {hs.date()} which is outside the loaded window "
                                              f"(only {is_end} in-sample bars before it); load more days"}
    if ho_end - ho_start < 20:
        return {"available": False, "reason": "frozen holdout slice has < 20 bars in the loaded data"}
    fr_span_s = max(1.0, (he - hs).total_seconds())
    cov_s = max(0.0, (min(he, t.iloc[-1]) - max(hs, t.iloc[0])).total_seconds())
    if cov_s < 0.95 * fr_span_s:
        return {"available": False, "reason": f"loaded window covers only {cov_s / fr_span_s * 100:.0f}% of frozen holdout ({hs.date()}..{he.date()}); load full holdout range"}
    return {"available": True, "is_end_idx": is_end, "ho_start_idx": ho_start, "ho_end_idx": ho_end,
            "holdout_start": fr["holdout_start"], "holdout_end": fr["holdout_end"], "frozen_now": frozen_now,
            "key": holdout_key(symbol, timeframe, fr["holdout_start"], fr["holdout_end"])}


def required_t(global_peeks: int, alpha: float = None) -> float:
    """One-sided t (normal approx.) needed to pass, Bonferroni-adjusted for every look anyone has taken."""
    alpha = float(_cfg("HOLDOUT_ALPHA", 0.10) if alpha is None else alpha)
    return NormalDist().inv_cdf(1.0 - alpha / max(1, int(global_peeks)))


def gate(m: dict, req_t: float, min_trades: int, tainted: bool) -> dict:
    from .phases import check
    n = int(m.get("trades", 0) or 0)
    checks = [check("holdout trades >= minimum", n, ">=", min_trades),
              check("holdout expectancy (R)", m.get("expectancy_r", 0.0), ">", 0.0),
              check("holdout profit factor", m.get("profit_factor", 0.0), ">", 1.0),
              check("holdout t-stat >= peek-adjusted bar", m.get("t_stat", 0.0), ">=", round(req_t, 3),
                    "bar rises with every look at this holdout by any strategy")]
    if tainted:
        return {"status": "FAIL", "checks": checks, "reason": "holdout already used by this lineage (single-use)"}
    if n < min_trades:
        return {"status": "INCONCLUSIVE", "checks": checks, "reason": f"only {n} holdout trades (< {min_trades})"}
    return {"status": "PASS" if all(c["ok"] for c in checks) else "FAIL", "checks": checks, "reason": None}


def run_holdout(ctx_full, plan: dict, *, job: dict, code_hash: str, symbol: str, timeframe: str, params: dict = None) -> dict:
    """Evaluate once. `ctx_full` = BacktestContext over bars[:ho_end_idx] (in-sample + holdout, indicators warm)."""
    from .engine import summarize
    res = ctx_full.run(params, start=plan["ho_start_idx"], end=plan["ho_end_idx"], exit_end=plan["ho_end_idx"])
    m = summarize(res["trades"], ctx=ctx_full)
    min_tr = max(int(S.WFO.get("MIN_OOS_TRADES", 20)), int(_cfg("HOLDOUT_MIN_TRADES", 30)))
    n = int(m.get("trades", 0) or 0)
    max_evals = int(_cfg("HOLDOUT_MAX_EVALS", 1))
    prior_evals = store.count_holdout_evals(job["lineage_id"], plan["key"])
    if n < min_tr:
        peeks = store.count_holdout_peeks_global(symbol, timeframe, plan["key"])
        if prior_evals >= max_evals:
            req = required_t(peeks)
            return {"status": "FAIL", "checks": [], "reason": f"holdout already used by this lineage (single-use; only {n} holdout trades < {min_tr})",
                    "metrics": {"trades": n},
                    "audit": {"isolated": True, "holdout_hash": plan["key"], "eval_index": prior_evals, "max_evals": max_evals,
                              "tainted": True, "peek_recorded": False, "global_peeks": peeks, "required_t": round(req, 3),
                              "holdout_start": plan["holdout_start"], "holdout_end": plan["holdout_end"]}}
        prior_probes = store.count_holdout_probes(job["lineage_id"], plan["key"])
        if prior_probes >= 1:
            # Repeated sub-threshold probing consumes a formal holdout look so it cannot be abused to tune trade count
            idx = store.record_holdout_eval(
                job_id=job["id"], lineage_id=job["lineage_id"], strategy_ref=job["strategy_ref"],
                code_hash=code_hash, holdout_hash=plan["key"], symbol=symbol, timeframe=timeframe,
                start_ts=str(plan["holdout_start"]), end_ts=str(plan["holdout_end"]),
                metrics={"trades": n, "inconclusive_probe": True},
            )
            peeks = store.count_holdout_peeks_global(symbol, timeframe, plan["key"])
            tainted = idx > max_evals
            req = required_t(peeks)
            return {"status": "FAIL", "checks": [], "reason": f"repeated holdout probing ({n} < {min_tr} trades) consumed holdout allowance",
                    "metrics": {"trades": n},
                    "audit": {"isolated": True, "holdout_hash": plan["key"], "eval_index": idx, "max_evals": max_evals,
                              "tainted": tainted, "peek_recorded": True, "global_peeks": peeks, "required_t": round(req, 3),
                              "holdout_start": plan["holdout_start"], "holdout_end": plan["holdout_end"]}}
        store.record_holdout_probe(
            job_id=job["id"], lineage_id=job["lineage_id"], holdout_hash=plan["key"],
            symbol=symbol, timeframe=timeframe, trades=n,
        )
        # First sub-threshold check: do NOT spend the single look and do NOT expose performance numbers
        # (only the trade count). Repeated probes are blocked above.
        return {"status": "INCONCLUSIVE", "checks": [], "reason": f"only {n} holdout trades (< {min_tr}); holdout NOT consumed",
                "metrics": {"trades": n},
                "audit": {"isolated": True, "holdout_hash": plan["key"], "eval_index": None, "tainted": False, "peek_recorded": False,
                          "global_peeks": peeks,
                          "holdout_start": plan["holdout_start"], "holdout_end": plan["holdout_end"]}}
    keep = {k: m[k] for k in ("trades", "expectancy_r", "profit_factor", "win_rate", "return_pct", "max_dd_pct", "t_stat", "sharpe") if k in m}
    idx = store.record_holdout_eval(job_id=job["id"], lineage_id=job["lineage_id"], strategy_ref=job["strategy_ref"],
                                    code_hash=code_hash, holdout_hash=plan["key"], symbol=symbol, timeframe=timeframe,
                                    start_ts=str(plan["holdout_start"]), end_ts=str(plan["holdout_end"]), metrics=keep)
    peeks = store.count_holdout_peeks_global(symbol, timeframe, plan["key"])
    tainted = idx > int(_cfg("HOLDOUT_MAX_EVALS", 1))
    req = required_t(peeks)
    g = gate(keep, req, min_tr, tainted)
    g.update(metrics=keep, trades=res.get("trades") or [],
             audit={"isolated": True, "holdout_hash": plan["key"], "eval_index": idx, "max_evals": int(_cfg("HOLDOUT_MAX_EVALS", 1)),
                    "tainted": tainted, "global_peeks": peeks, "required_t": round(req, 3),
                    "holdout_start": plan["holdout_start"], "holdout_end": plan["holdout_end"]})
    return g
