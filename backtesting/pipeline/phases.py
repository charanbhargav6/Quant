"""
Robustness phases. Each returns {"status": PASS|FAIL|INCONCLUSIVE, "checks": [...], "metrics": {...}, ...}.
A 'check' = {"name","value","op","threshold","ok","note"}.  Status rule: any failed check -> FAIL;
too few trades -> INCONCLUSIVE (never silently PASS).
"""
import itertools
import logging
import math
import numpy as np
import pandas as pd
from . import settings as S
_log = logging.getLogger("bt.phases")
from .engine import BacktestContext, compute_mtm_bar_returns, summarize, UNIVERSAL
from .strategies import ParamSpec

def check(name, value, op, thr, note=""):
    ok = {"<=": value <= thr, ">=": value >= thr, ">": value > thr, "<": value < thr, "==": value == thr}[op]
    return {"name": name, "value": None if value is None else round(float(value), 4), "op": op,
            "threshold": thr, "ok": bool(ok), "note": note}

def _status(checks, inconclusive=None):
    if inconclusive: return "INCONCLUSIVE"
    return "PASS" if all(c["ok"] for c in checks) else "FAIL"

# ══ Phase 2 · Monte Carlo ════════════════════════════════════════════════════
def _boot_stats(R, risk):
    n = R.shape[1]; sums = R.sum(1); exp = sums / n
    cum = R.cumsum(1); peak = np.maximum.accumulate(np.maximum(cum, 0), axis=1)
    dd = (peak - cum).max(1) * risk * 100
    return exp, dd

def run_permutation_test(trades_or_r, n_perm: int = 4000, seed: int = 7) -> dict:
    """Sign-flip permutation test on trade R-returns (H0: symmetric zero-mean returns)."""
    if trades_or_r is not None and len(trades_or_r) > 0 and isinstance(trades_or_r[0], dict):
        r = np.asarray([float(t.get("r", 0.0)) for t in trades_or_r], dtype=float)
    else:
        r = np.asarray([] if trades_or_r is None else trades_or_r, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) < 2:
        return {"observed_mean_r": float(r.mean()) if len(r) else 0.0, "p_value": 1.0, "n_perm": int(n_perm), "significant": False}
    rng = np.random.default_rng(seed)
    obs = float(r.mean())
    null = (rng.choice([-1.0, 1.0], size=(int(n_perm), len(r))) * r).mean(axis=1)
    p = float((np.sum(null >= obs) + 1) / (int(n_perm) + 1))
    return {"observed_mean_r": round(obs, 4), "p_value": round(p, 4), "n_perm": int(n_perm), "significant": bool(p < 0.05)}


def run_cost_stress_curve(trades, mults=(1.0, 2.0, 3.0, 5.0), risk: float = S.RISK_PER_TRADE) -> dict:
    """Evaluate strategy net metrics across cost multipliers and solve exact break-even cost multiple."""
    if not trades:
        return {"rows": {}, "breakeven_cost_multiple": 0.0, "breakeven_extra_r": 0.0}
    rg = np.asarray([float(t.get("rg", t.get("r", 0.0))) for t in trades], dtype=float)
    c = np.asarray([float(t.get("c", 0.0)) for t in trades], dtype=float)
    rows = {}
    for m in mults:
        rm = rg - c * float(m)
        cum = np.cumsum(rm)
        peak = np.maximum.accumulate(np.concatenate([[0.0], cum]))[1:]
        dd_pct = float((peak - cum).max() * risk * 100.0) if len(cum) else 0.0
        gp = float(rm[rm > 0].sum())
        gl = float(-rm[rm < 0].sum())
        pf = round(gp / gl, 3) if gl > 0 else (99.0 if gp > 0 else 0.0)
        rows[f"{m:g}x"] = {
            "mult": float(m),
            "expectancy_r": round(float(rm.mean()), 4),
            "total_r": round(float(rm.sum()), 3),
            "profit_factor": pf,
            "max_dd_pct": round(dd_pct, 2),
        }
    mean_c = float(c.mean())
    mean_rg = float(rg.mean())
    if mean_c <= 1e-12:
        be_mult = None
        be_extra_r = round(mean_rg, 4)
    elif mean_rg <= 0.0:
        be_mult = 0.0
        be_extra_r = 0.0
    else:
        be_mult = round(mean_rg / mean_c, 2)
        be_extra_r = round(max(0.0, mean_rg - mean_c), 4)
    return {"rows": rows, "breakeven_cost_multiple": be_mult, "breakeven_extra_r": be_extra_r}


def run_sizing_comparison(sim_r_paths: np.ndarray, base_r: np.ndarray, risk: float = S.RISK_PER_TRADE,
                          ruin_dd_pct: float = 30.0, window: int = 20) -> dict:
    """Compare Fixed 1x, Fixed 0.5x, Half-Kelly, and Vol-Targeted sizing on block-bootstrapped trade paths."""
    if sim_r_paths.size == 0 or len(base_r) < 2:
        return {}
    n_sims, N = sim_r_paths.shape
    var_r = float(np.var(base_r, ddof=1))
    mean_r = float(np.mean(base_r))
    # Fractional Kelly expressed as a risk multiplier relative to baseline R (1.0 == risk_per_trade)
    kelly_raw = (0.5 * mean_r / var_r) if var_r > 1e-12 else 0.0
    kelly_mult = float(np.clip(kelly_raw / max(risk, 1e-4), 0.0, 2.5))   # f*/risk (was f*·0.01/risk: 100x too small)
    vol_scale = np.ones_like(sim_r_paths, dtype=float)
    if N > window + 2:
        base_sd = float(np.std(base_r, ddof=1))
        if base_sd > 1e-12:
            cs = np.concatenate([np.zeros((n_sims, 1)), np.cumsum(sim_r_paths, axis=1)], axis=1)
            c2 = np.concatenate([np.zeros((n_sims, 1)), np.cumsum(sim_r_paths ** 2, axis=1)], axis=1)
            s1 = cs[:, window:N] - cs[:, :N - window]
            s2 = c2[:, window:N] - c2[:, :N - window]
            v = np.maximum((s2 - (s1 ** 2) / window) / max(1, window - 1), 1e-12)
            vol_scale[:, window:] = np.clip(base_sd / np.sqrt(v), 0.25, 2.5)
    methods = {
        "Fixed 100% (1.0x)": sim_r_paths * risk,
        "Fixed 50% (0.5x)": sim_r_paths * (0.5 * risk),
        f"Half-Kelly ({kelly_mult:.2f}x)": sim_r_paths * (kelly_mult * risk),
        "Vol-Targeted": (sim_r_paths * vol_scale) * risk,
    }
    out = {}
    ruin_frac = ruin_dd_pct / 100.0
    for label, pct_rets in methods.items():
        eq = np.cumprod(np.maximum(1.0 + pct_rets, 1e-6), axis=1)
        peaks = np.maximum.accumulate(np.maximum(eq, 1.0), axis=1)
        dd = 1.0 - (eq / peaks)
        max_dd = dd.max(axis=1)
        out[label] = {
            "median_mult": round(float(np.median(eq[:, -1])), 3),
            "p5_mult": round(float(np.percentile(eq[:, -1], 5)), 3),
            "worst5_dd_pct": round(float(np.percentile(max_dd, 95) * 100.0), 2),
            "ruin_prob": round(float((max_dd >= ruin_frac).mean()), 4),
        }
    return out


def _mc_convergence(r: np.ndarray, N_full: int, risk: float, seed: int, tol: float = 0.03) -> dict:
    """Measure quantile stability across increasing MC sample sizes (zero-div safe)."""
    n = len(r)
    if n < 2:
        return {"rows": [], "tol": tol, "min_sufficient_sims": None, "converged": False}
    sizes = sorted({max(200, N_full // 4), max(400, N_full // 2), N_full})
    rows = []
    for sz in sizes:
        rng_c = np.random.default_rng(seed + int(sz))
        ec, ddc = _boot_stats(r[rng_c.integers(0, n, (int(sz), n))], risk)
        rows.append({
            "n_sims": int(sz),
            "exp_p50": round(float(np.percentile(ec, 50)), 4),
            "exp_p5": round(float(np.percentile(ec, 5)), 4),
            "dd_p95": round(float(np.percentile(ddc, 95)), 2),
        })
    last = rows[-1]
    def _max_dev(row):
        return max(
            abs(row[k] - last[k]) / max(abs(last[k]), 1e-6)
            for k in ("exp_p50", "exp_p5", "dd_p95")
        )
    ok = [row["n_sims"] for row in rows[:-1] if _max_dev(row) <= tol]
    return {
        "rows": rows,
        "tol": tol,
        "min_sufficient_sims": ok[0] if ok else None,
        "converged": bool(ok) and _max_dev(rows[-2]) <= tol if len(rows) >= 2 else True,
    }


def run_monte_carlo(trades, progress=lambda *a, **k: None, cancel=lambda: None, risk=S.RISK_PER_TRADE):
    G = S.MC; n = len(trades)
    if n < S.MIN_TRADES:
        return {"status": "INCONCLUSIVE", "checks": [], "metrics": {"trades": n},
                "reason": f"only {n} trades (< {S.MIN_TRADES}); extend the period or loosen gates"}
    rng = np.random.default_rng(G["SEED"]); N = G["N"]
    r = np.array([t["r"] for t in trades]); rg = np.array([t["rg"] for t in trades]); cr = np.array([t["c"] for t in trades])
    out = {}
    # 1) iid bootstrap (resample WITH replacement — shuffling would leave terminal equity unchanged)
    progress(0.05, "bootstrap (iid)"); cancel()
    R_iid = r[rng.integers(0, n, (N, n))]
    e1, dd1 = _boot_stats(R_iid, risk)
    out["iid"] = {"p_expectancy_le_0": float((e1 <= 0).mean()), "exp_p5": float(np.percentile(e1, 5)),
                  "exp_p50": float(np.percentile(e1, 50)), "exp_p95": float(np.percentile(e1, 95)),
                  "dd_p50": float(np.percentile(dd1, 50)), "dd_p95": float(np.percentile(dd1, 95)),
                  "p_ruin": float((dd1 >= G["RUIN_DD_PCT"]).mean())}
    # 2) block bootstrap (keeps loss clustering)
    progress(0.35, "bootstrap (block)"); cancel()
    b = max(2, int(np.sqrt(n))); nb = int(np.ceil(n / b))
    starts = rng.integers(0, n, (N, nb)); idx = ((starts[:, :, None] + np.arange(b)[None, None, :]) % n).reshape(N, -1)[:, :n]
    R_blk = r[idx]
    e2, dd2 = _boot_stats(R_blk, risk)
    out["block"] = {"block_len": b, "p_expectancy_le_0": float((e2 <= 0).mean()), "dd_p95": float(np.percentile(dd2, 95)),
                    "p_ruin": float((dd2 >= G["RUIN_DD_PCT"]).mean())}
    # 3) missed fills: randomly drop trades
    progress(0.6, "missed-fill test"); cancel()
    keep = rng.random((N, n)) > G["DROP_FRAC"]; cnt = np.maximum(keep.sum(1), 1)
    e3 = (r[None, :] * keep).sum(1) / cnt
    out["dropped"] = {"drop_frac": G["DROP_FRAC"], "p_expectancy_le_0": float((e3 <= 0).mean())}
    # 4) cost stress
    progress(0.8, "cost stress"); cancel()
    rs = rg - cr * G["COST_MULT"]
    e4, _ = _boot_stats(rs[rng.integers(0, n, (N, n))], risk)
    out["cost_stress"] = {"cost_mult": G["COST_MULT"], "expectancy": float(rs.mean()),
                          "p_expectancy_le_0": float((e4 <= 0).mean())}

    # 5) Extended MC robustness diagnostics (independent RNG so core 1..4 checks remain bit-identical)
    rng_ext = np.random.default_rng(G["SEED"] + 101)
    n_ext = min(N, 2000)
    R_shuf = rng_ext.permuted(np.tile(r, (n_ext, 1)), axis=1)
    _, dd_shuf = _boot_stats(R_shuf, risk)
    out["shuffle"] = {
        "dd_p50": round(float(np.percentile(dd_shuf, 50)), 2),
        "dd_p95": round(float(np.percentile(dd_shuf, 95)), 2),
        "p_ruin": round(float((dd_shuf >= G["RUIN_DD_PCT"]).mean()), 4),
    }
    keep_sn = rng_ext.random((n_ext, n)) >= G["DROP_FRAC"]
    cnt_sn = np.maximum(keep_sn.sum(1), 1)
    noise_sn = rng_ext.uniform(0.0, 0.05, size=(n_ext, n))
    R_sn = (R_shuf * keep_sn) - (noise_sn * keep_sn)
    _, dd_sn = _boot_stats(R_sn, risk)
    e_sn = R_sn.sum(1) / cnt_sn
    out["skip_noise"] = {
        "drop_frac": G["DROP_FRAC"],
        "p_expectancy_le_0": round(float((e_sn <= 0).mean()), 4),
        "exp_p5": round(float(np.percentile(e_sn, 5)), 4),
        "dd_p95": round(float(np.percentile(dd_sn, 95)), 2),
        "p_ruin": round(float((dd_sn >= G["RUIN_DD_PCT"]).mean()), 4),
    }
    fan_idx = sorted(set(np.linspace(0, n - 1, min(n, 60), dtype=int).tolist()))
    cum_blk = np.cumsum(R_blk, axis=1)[:, fan_idx]
    cum_iid = np.cumsum(R_iid, axis=1)[:, fan_idx]
    out["equity_fan"] = {
        "trade_idx": [int(i + 1) for i in fan_idx],
        "block": {f"p{q}": [round(float(v), 3) for v in np.percentile(cum_blk, q, axis=0)] for q in (5, 25, 50, 75, 95)},
        "iid": {f"p{q}": [round(float(v), 3) for v in np.percentile(cum_iid, q, axis=0)] for q in (5, 25, 50, 75, 95)},
        "sample_paths": [[round(float(v), 3) for v in cum_blk[s]] for s in range(min(120, cum_blk.shape[0]))],
    }
    hi_dd = max(5.0, float(np.percentile(np.concatenate([dd1, dd2]), 99.5)))
    edges = np.linspace(0.0, hi_dd, 21)
    out["dd_hist"] = {
        "edges_pct": [round(float(e), 2) for e in edges],
        "iid_counts": np.histogram(dd1, bins=edges)[0].tolist(),
        "block_counts": np.histogram(dd2, bins=edges)[0].tolist(),
    }
    out["convergence"] = _mc_convergence(r, N, risk, G["SEED"] + 202)
    out["permutation"] = run_permutation_test(r, n_perm=4000, seed=G["SEED"] + 303)
    out["cost_stress_curve"] = run_cost_stress_curve(trades, risk=risk)
    out["sizing_compare"] = run_sizing_comparison(R_blk, r, risk=risk, ruin_dd_pct=G["RUIN_DD_PCT"])

    checks = [
        check("P(expectancy ≤ 0) — iid bootstrap", out["iid"]["p_expectancy_le_0"], "<=", G["P_NEG_MAX"]),
        check("P(expectancy ≤ 0) — block bootstrap", out["block"]["p_expectancy_le_0"], "<=", G["P_NEG_MAX"]),
        check(f"P(expectancy ≤ 0) after dropping {int(G['DROP_FRAC']*100)}% of trades", out["dropped"]["p_expectancy_le_0"], "<=", G["P_NEG_MAX"] * 1.5),
        check(f"expectancy with costs ×{G['COST_MULT']:g} (R)", out["cost_stress"]["expectancy"], ">", 0.0),
        check("95th-pct max drawdown (%)", max(out["iid"]["dd_p95"], out["block"]["dd_p95"]), "<=", G["DD95_MAX_PCT"]),
        check(f"P(drawdown ≥ {G['RUIN_DD_PCT']:g}%)", max(out["iid"]["p_ruin"], out["block"]["p_ruin"]), "<=", G["P_RUIN_MAX"]),
    ]
    progress(1.0, "done")
    return {"status": _status(checks), "checks": checks, "metrics": {"trades": n, **out}}

# ══ param spaces ═════════════════════════════════════════════════════════════
def universal_specs(ctx: BacktestContext):
    b = ctx.base_cfg
    specs = [ParamSpec("sl_mult", b.sl_mult, max(0.5, b.sl_mult * 0.5), b.sl_mult * 2.0, 0.25)]
    if getattr(b, "gate_policy", "legacy") != "agnostic":
        specs.append(ParamSpec("min_confidence", b.min_confidence, 25, 75, 5))
    specs.append(ParamSpec("tp_scale", 1.0, 0.5, 2.0, 0.25))
    return specs

def param_space(ctx):
    from .strategies import is_param_tunable
    raw_internal = list(ctx.strategy.PARAMS)
    base_p = getattr(ctx.strategy, "params", {}) or {}
    internal = [sp for sp in raw_internal if is_param_tunable(sp, base_p)]
    return internal, universal_specs(ctx)

def _base(ctx, specs):
    p = dict(ctx.strategy.params)
    for s in specs:
        if s.name not in p: p[s.name] = s.default
    return p

# ══ Phase 3 · Walk-forward (true IS-optimise / OOS-test) ═════════════════════
def _wfo_param_stability(rows: list, specs: list, base: dict) -> float:
    """Compute 0..1 stability of chosen WFO parameters across windows (1.0 = identical choices every fold)."""
    if not rows or not specs:
        return 1.0
    n_w = len(rows)
    if n_w <= 1:
        return 1.0
    vals = []
    for sp in specs:
        picked = {r.get("chosen", {}).get(sp.name, base.get(sp.name)) for r in rows}
        vals.append(1.0 - (len(picked) - 1) / float(n_w - 1))
    return round(float(np.clip(np.mean(vals), 0.0, 1.0)), 3)


def run_wfo(ctx: BacktestContext, progress=lambda *a, **k: None, cancel=lambda: None,
            clip_is_exits: bool = None, purge_bars: int = None, embargo_bars: int = None,
            trial_hook=None, plateau_selection: bool = False, return_oos_trades: bool = False):
    G = S.WFO; day = 86_400 * 10**9
    bm = int(getattr(ctx, "bar_minutes", S.BAR_MINUTES) or S.BAR_MINUTES)
    eff_risk = float(getattr(getattr(ctx, "base_cfg", None), "risk_per_trade", S.RISK_PER_TRADE) or S.RISK_PER_TRADE)
    eff_clip = bool(G.get("CLIP_IS_EXITS", False) if clip_is_exits is None else clip_is_exits)
    eff_purge = int(G.get("PURGE_BARS", 0) if purge_bars is None else purge_bars)
    eff_embargo = int(G.get("EMBARGO_BARS", 0) if embargo_bars is None else embargo_bars)
    if embargo_bars is None and bm >= 240:
        eff_embargo = 0 if eff_clip else max(1, S.scale_bars_from_15m(eff_embargo, bm, min_bars=1))
    is_days, oos_days = S.wfo_window_days_for_tf(bm)
    internal, uni = param_space(ctx); specs = internal + uni; base = _base(ctx, specs)
    warm = min(S.scale_bars_from_15m(300, bm, min_bars=15), ctx.n // 4)
    t_first, t_last = int(ctx.t[warm]), int(ctx.t[ctx.n - 6])
    wins = []; k = 0
    while True:
        s = t_first + k * oos_days * day; e = s + is_days * day; oe = e + oos_days * day
        if oe > t_last: break
        wins.append((int(np.searchsorted(ctx.t, s)), int(np.searchsorted(ctx.t, e)), int(np.searchsorted(ctx.t, oe)))); k += 1
    if len(wins) < G["MIN_WINDOWS"]:
        return {"status": "INCONCLUSIVE", "checks": [], "windows": [],
                "reason": f"{len(wins)} window(s) possible; need ≥ {G['MIN_WINDOWS']} (IS {is_days}d + OOS {oos_days}d). Use more days."}
    rng = np.random.default_rng(G["SEED"])
    trials = [dict(base)]
    while len(trials) < G["MAX_TRIALS"]:
        t = dict(base); changed = False
        for sp in specs:
            if rng.random() < 0.25:
                v = sp.at(base[sp.name], int(rng.choice([-2, -1, 1, 2])))
                if v != base[sp.name]: t[sp.name] = v; changed = True
        if changed: trials.append(t)
    rows, oos_all, oos_def_all, is_w = [], [], [], []
    for wi, (a, b, c) in enumerate(wins):
        progress(wi / len(wins), f"window {wi+1}/{len(wins)}: optimising {len(trials)} trials in-sample"); cancel()
        is_end = max(a + 1, b - max(0, eff_purge))
        is_exit_end = b if eff_clip else None
        oos_start = min(c - 1, b + max(0, eff_embargo)) if eff_embargo > 0 else b
        oos_exit_end = c if eff_clip else None
        best, best_score, best_is = None, -1e9, None
        win_cache = {}
        trial_records = []
        for tr in trials:
            tk = tuple(sorted(tr.items()))
            if tk not in win_cache:
                res = ctx.run(tr, start=a, end=is_end, exit_end=is_exit_end); m = summarize(res["trades"], curve_points=2, risk=eff_risk)
                win_cache[tk] = (res, m)
            else:
                res, m = win_cache[tk]
            if trial_hook:
                try:
                    trial_hook(window=wi + 1, split="is", params=tr, metrics=m, trades=res["trades"])
                except Exception as _hx:
                    _log.exception("trial registry write failed (window %s)", wi + 1)
                    raise RuntimeError(f"trial registry write failed: {_hx}") from _hx
            score = m["expectancy_r"] * np.sqrt(min(m["trades"], 100)) if m["trades"] >= G["MIN_IS_TRADES"] else -1e9
            trial_records.append((tr, score, m))
            if not plateau_selection and score > best_score:
                best, best_score, best_is = tr, score, m
        if plateau_selection:
            valid_recs = [(tr, sc, m) for tr, sc, m in trial_records if sc > -1e8]
            for tr, sc, m in valid_recs:
                nbr_scores = [
                    nsc for ntr, nsc, _ in valid_recs
                    if all(abs(float(tr[sp.name]) - float(ntr[sp.name])) <= 1.5 * float(sp.step or 1.0) for sp in specs)
                ]
                ps = float(np.mean(nbr_scores)) if nbr_scores else sc
                if ps > best_score:
                    best, best_score, best_is = tr, ps, m
        if best is None:
            best = trials[0]
            best_is = win_cache[tuple(sorted(best.items()))][1]
        oos = ctx.run(best, start=oos_start, end=c, exit_end=oos_exit_end); mo = summarize(oos["trades"], curve_points=2, risk=eff_risk)
        oos_d = ctx.run(trials[0], start=oos_start, end=c, exit_end=oos_exit_end); md = summarize(oos_d["trades"], curve_points=2, risk=eff_risk)
        oos_all += oos["trades"]; oos_def_all += oos_d["trades"]
        is_w.append((best_is["expectancy_r"], best_is["trades"]))
        rows.append({"window": wi + 1, "is_start": pd.Timestamp(ctx.t[a], tz="UTC").strftime("%Y-%m-%d"),
                     "oos_start": pd.Timestamp(ctx.t[min(b, ctx.n-1)], tz="UTC").strftime("%Y-%m-%d"),
                     "oos_end": pd.Timestamp(ctx.t[min(c, ctx.n-1)], tz="UTC").strftime("%Y-%m-%d"),
                     "is_exp": best_is["expectancy_r"], "is_trades": best_is["trades"],
                     "oos_exp": mo["expectancy_r"], "oos_trades": mo["trades"],
                     "oos_default_exp": md["expectancy_r"],
                     "chosen": {k2: v for k2, v in best.items() if base.get(k2) != v}})
    O, D = summarize(oos_all, curve_points=60, risk=eff_risk), summarize(oos_def_all, curve_points=2, risk=eff_risk)
    wn = sum(n for _, n in is_w); is_exp = sum(e * n for e, n in is_w) / wn if wn else 0.0
    wfe = (O["expectancy_r"] / is_exp) if is_exp > 0 else 0.0
    evald = [r for r in rows if r["oos_trades"] > 0]
    pos = (sum(1 for r in rows if r["oos_trades"] > 0 and r["oos_exp"] > 0) / len(rows)) if rows else 0.0
    checks = [
        check("OOS expectancy (R, net of costs)", O["expectancy_r"], ">", 0.0),
        check("OOS profit factor", O["profit_factor"], ">", 1.0),
        check("walk-forward efficiency (OOS÷IS)", wfe, ">=", G["WFE_MIN"], "OOS edge retained vs the in-sample optimum"),
        check("profitable OOS windows (share)", pos, ">=", G["POS_WINDOWS_MIN"]),
    ]
    inc = O["trades"] < G["MIN_OOS_TRADES"]
    progress(1.0, "done")
    out = {"status": _status(checks, inc), "checks": checks, "windows": rows,
           "reason": f"only {O['trades']} OOS trades (< {G['MIN_OOS_TRADES']})" if inc else None,
           "metrics": {"oos": {k2: O[k2] for k2 in ("trades", "expectancy_r", "profit_factor", "win_rate", "return_pct", "max_dd_pct", "equity")},
                       "oos_default_params": {k2: D[k2] for k2 in ("trades", "expectancy_r", "profit_factor")},
                       "is_expectancy_r": round(is_exp, 4), "wfe": round(wfe, 3), "windows": len(rows),
                       "param_stability": _wfo_param_stability(rows, specs, base),
                       "plateau_selection": bool(plateau_selection),
                       "trials_per_window": len(trials), "params_optimised": len(specs),
                       "selection_note": f"{len(trials)} trials x {len(rows)} windows were searched in-sample; OOS numbers are after that selection."}}
    if return_oos_trades:
        out["oos_trades_list"] = oos_all
    return out

# ══ Phase 4 · Sensitivity ════════════════════════════════════════════════════
def classify(e0, em2, em1, ep1, ep2, spike_ret=None, plateau_ret=None):
    """PLATEAU / DECAYING / CLIFF / SPIKE / NO_EDGE. None = neighbour unavailable (range boundary / too few trades)."""
    spike_ret = S.SENS["SPIKE_RET"] if spike_ret is None else spike_ret
    plateau_ret = S.SENS["PLATEAU_RET"] if plateau_ret is None else plateau_ret
    if e0 is None or e0 <= 0: return "NO_EDGE"
    adj = [x for x in (em1, ep1) if x is not None]; far = [x for x in (em2, ep2) if x is not None]
    if not adj: return "UNTESTED"
    collapsed = [(x <= 0 or x < spike_ret * e0) for x in adj]
    if len(adj) == 2 and all(collapsed): return "SPIKE"           # isolated peak: the optimiser's favourite
    if any(collapsed): return "CLIFF"                              # one side falls off
    # plateau: adjacent steps keep >= PLATEAU_RET of the edge AND the +-2 steps still keep half of that (a slow decay is not a plateau)
    if all(x >= plateau_ret * e0 for x in adj) and all(x >= 0.5 * plateau_ret * e0 for x in far): return "PLATEAU"
    return "DECAYING"

def _exp(res, min_trades=10):
    m = summarize(res["trades"], curve_points=2)
    return (m["expectancy_r"], m["trades"]) if m["trades"] >= min_trades else (None, m["trades"])

def run_sensitivity(ctx: BacktestContext, progress=lambda *a, **k: None, cancel=lambda: None):
    G = S.SENS
    internal, uni = param_space(ctx); specs = internal + uni; base = _base(ctx, specs)
    br = ctx.run(base); e0, n0 = _exp(br, 1); regs = len(ctx.regime_names)
    if n0 < S.MIN_TRADES:
        return {"status": "INCONCLUSIVE", "checks": [], "params": [], "reason": f"baseline has only {n0} trades"}
    base_sig = ctx.signals(base)
    has_custom_rd = (base_sig.risk_dist is not None and np.any(np.isfinite(base_sig.risk_dist)))
    has_custom_exit = (
        (base_sig.tp_dist is not None and np.any(np.isfinite(base_sig.tp_dist) & (base_sig.tp_dist > 0)))
        or (base_sig.exit_stop_px is not None and np.any(np.isfinite(base_sig.exit_stop_px)))
        or (base_sig.exit_signal is not None and np.any(base_sig.exit_signal != 0))
        or (base_sig.trail_atr_mult is not None and np.any(np.isfinite(base_sig.trail_atr_mult) & (base_sig.trail_atr_mult > 0)))
    )
    def by_regime(trades):
        out = {}
        for r in range(regs):
            tt = [t for t in trades if t["rg_"] == r]
            out[r] = (float(np.mean([t["r"] for t in tt])), len(tt)) if tt else (None, 0)
        return out
    base_reg = by_regime(br["trades"]); nb_reg = {r: [] for r in range(regs)}
    rows = []; steps = tuple(G.get("STEPS", (-2, -1, 1, 2)))
    for si, sp in enumerate(specs):
        cancel(); progress(si / (len(specs) + 1), f"nudging {sp.name}")
        vals = {}; shown = []; changed_any = False
        for k in steps:
            v = sp.at(base[sp.name], k)
            if v == base[sp.name]: vals[k] = None; continue
            res = ctx.run({**base, sp.name: v}); ex, nn = _exp(res); vals[k] = 0.0 if ex is None else ex
            if ex is None or nn != n0 or abs(ex - e0) > 1e-9:
                changed_any = True
            shown.append({"step": k, "value": v, "expectancy_r": None if ex is None else round(ex, 4), "trades": nn})
            if abs(k) == 1:
                for r_, (er, nr) in by_regime(res["trades"]).items():
                    if er is not None and nr >= 5: nb_reg[r_].append(er)
        is_internal = sp in internal
        bypassed_uni = (
            (not is_internal)
            and (not changed_any)
            and bool(shown)
            and (
                (not internal)
                or (sp.name == "sl_mult" and has_custom_rd)
                or (sp.name == "tp_scale" and has_custom_exit)
            )
        )
        cls = "UNTESTED" if bypassed_uni else classify(e0, vals.get(-2), vals.get(-1), vals.get(1), vals.get(2))
        rows.append({"param": sp.name, "internal": is_internal, "base": base[sp.name], "class": cls, "neighbours": shown,
                     **({"note": "universal parameter bypassed by strategy custom risk_dist/exits"} if bypassed_uni else {})})
    # joint nudge
    rng = np.random.default_rng(G["SEED"]); joint = []; joint_dead = 0
    for di in range(G["JOINT_DRAWS"]):
        cancel(); progress((len(specs) + di / G["JOINT_DRAWS"]) / (len(specs) + 1), "joint nudge of all parameters")
        p = {s.name: s.at(base[s.name], int(rng.choice([-1, 0, 1]))) for s in specs}
        ex, nn = _exp(ctx.run(p)); 
        if ex is not None: joint.append(ex)
        else: joint_dead += 1          # strategy stops trading under this nudge = no edge, not "skip"
    jpos = float(sum(x > 0 for x in joint) / max(1, len(joint) + joint_dead)) if (joint or joint_dead) else 0.0
    jmed = float(np.median(joint) / e0) if joint and e0 else 0.0
    # regime survival
    regime_rows, surv, evaluable, blow = [], 0, 0, False
    for r in range(regs):
        er, nr = base_reg[r]; nm = float(np.median(nb_reg[r])) if nb_reg[r] else None
        ev = er is not None and nr >= G["REGIME_MIN_TRADES"]
        sv = ev and er > 0 and nm is not None and nm > 0
        if ev:
            evaluable += 1; surv += int(sv); blow = blow or er < G["REGIME_BLOWUP"]
        regime_rows.append({"regime": ctx.regime_names[r], "trades": nr, "expectancy_r": None if er is None else round(er, 4),
                            "neighbour_median_r": None if nm is None else round(nm, 4), "evaluated": bool(ev), "survives": bool(sv)})
    cls_n = {c: sum(1 for r in rows if r["class"] == c) for c in ("PLATEAU", "DECAYING", "CLIFF", "SPIKE", "NO_EDGE", "UNTESTED")}
    active_testable = len(rows) - cls_n["UNTESTED"]
    testable = max(1, active_testable)
    plateau_frac = (cls_n["PLATEAU"] / testable) if active_testable > 0 else 0.0
    checks = [
        check("baseline expectancy (R)", e0, ">", 0.0),
        check("SPIKE parameters (isolated optimum)", cls_n["SPIKE"], "==", 0, "a spike dies: neighbours collapse"),
        check("share of parameters on a PLATEAU", plateau_frac, ">=", G["PLATEAU_FRAC_MIN"]),
        check("joint ±1-step nudge: share profitable", jpos, ">=", G["JOINT_POS_MIN"]),
        check("regimes evaluated (≥2 needed)", evaluable, ">=", 2),
        check("regimes where plateau survives (share)", (surv / evaluable) if evaluable else 0.0, ">=", G["REGIME_PASS_FRAC"]),
        check(f"worst-regime expectancy ≥ {G['REGIME_BLOWUP']}R (no blow-up)", 0.0 if not blow else -1.0, ">=", 0.0),
    ]
    no_active_params = (active_testable == 0)
    inc = (evaluable < 2) or no_active_params
    coverage = "none_inert" if no_active_params else ("full" if internal else "universal_only")
    reason = (
        "no active tunable parameters altered trades (custom exits/stops bypass universal parameters)"
        if no_active_params else ("fewer than 2 regimes had enough trades" if evaluable < 2 else None)
    )
    progress(1.0, "done")
    return {"status": _status(checks, inc), "checks": checks, "params": rows, "regimes": regime_rows,
            "reason": reason,
            "metrics": {"baseline_expectancy_r": round(e0, 4), "class_counts": cls_n, "joint_positive_share": round(jpos, 3), "joint_inactive_draws": joint_dead,
                        "joint_median_retention": round(jmed, 3), "coverage": coverage, "internal_params": len(internal),
                        "universal_params": len(uni),
                        "coverage_note": None if internal else
                        "Strategy exposes no internal parameters (legacy adapter): only sl_mult / min_confidence / tp_scale were nudged. "
                        "A PASS here does not prove the entry logic is robust."}}


# ══ Parameter Sensitivity Heatmap (2-D grid search) ═══════════════════════════
def run_sensitivity_heatmap(ctx: BacktestContext, progress=lambda *a, **k: None, cancel=lambda: None, steps: int = 5):
    """
    Grid search over the 2 most-sensitive (DECAYING/PLATEAU) parameters.
    Returns {param1, param2, labels1, labels2, grid: [[expectancy_r, ...], ...]}
    so the UI can render a 2-D colour heatmap.
    """
    G = S.SENS
    internal, uni = param_space(ctx)
    specs = internal + uni
    base = _base(ctx, specs)

    # quick baseline
    br = ctx.run(base)
    e0, n0 = _exp(br, 1)
    if n0 < S.MIN_TRADES or e0 is None:
        return {"ok": False, "reason": f"baseline has only {n0} trades"}

    # pick top-2 by sensitivity (prefer DECAYING/PLATEAU over SPIKE/NO_EDGE)
    priority = {"DECAYING": 0, "PLATEAU": 1, "CLIFF": 2, "SPIKE": 3, "NO_EDGE": 4, "UNTESTED": 5}
    ranked = []
    for sp in specs:
        vals = {}
        for k in (-1, 1):
            v = sp.at(base[sp.name], k)
            if v == base[sp.name]: vals[k] = None; continue
            ex, nn = _exp(ctx.run({**base, sp.name: v}), 1); vals[k] = ex
        cls = classify(e0, None, vals.get(-1), vals.get(1), None)
        ranked.append((priority.get(cls, 9), sp))
    ranked.sort(key=lambda x: x[0])

    if len(ranked) < 2:
        return {"ok": False, "reason": "fewer than 2 testable parameters"}

    sp1, sp2 = ranked[0][1], ranked[1][1]

    # build step arrays centred on base
    def _steps(sp, n):
        b = base[sp.name]; lo = sp.lo; hi = sp.hi
        step = getattr(sp, "step", 0) or 0
        if step > 0:
            raw = [sp.at(b, i - n // 2) for i in range(n)]
        else:
            step_size = (hi - lo) / max(n * 2, 1)
            raw = [min(hi, max(lo, b + step_size * (i - n // 2))) for i in range(n)]
        if sp.kind == "int": raw = sorted(set(int(round(v)) for v in raw))
        else: raw = sorted(set(round(v, 6) for v in raw))
        return raw or [b]

    vals1 = _steps(sp1, steps)
    vals2 = _steps(sp2, steps)
    total = len(vals1) * len(vals2); done = 0
    grid = []
    for v1 in vals1:
        cancel()
        row = []
        for v2 in vals2:
            cancel()
            params = {**base, sp1.name: v1, sp2.name: v2}
            ex, _ = _exp(ctx.run(params), 1)
            row.append(round(ex, 4) if ex is not None else None)
            done += 1; progress(done / total, f"{sp1.name}={v1} × {sp2.name}={v2}")
        grid.append(row)

    return {
        "ok": True, "param1": sp1.name, "param2": sp2.name,
        "labels1": vals1, "labels2": vals2, "grid": grid,
        "baseline": {"p1": base[sp1.name], "p2": base[sp2.name], "expectancy_r": round(e0, 4)}
    }


# ══ Multiple-Testing Rigor: Deflated Sharpe Ratio (DSR) & CSCV PBO ════════════
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def _norm_ppf(p: float) -> float:
    """Acklam's rational approximation for standard normal inverse CDF (zero scipy dependency)."""
    p = min(1.0 - 1e-12, max(1e-12, float(p)))
    a = (-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
         1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00)
    b = (-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
         6.680131188771972e01, -1.328068155288572e01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
         -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00)
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    q = p - 0.5; r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)

def compute_deflated_sharpe(returns, n_trials: int, var_sharpe_trials: float = None) -> dict:
    """
    Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (DSR).
    Evaluates non-annualized per-trade/per-period Sharpe corrected for skewness,
    kurtosis, sample size T, and total independent trials N (from Trial Registry).
    """
    x = np.asarray(returns, dtype=float)
    x = x[np.isfinite(x)]
    T = len(x)
    n_eff = max(1, int(n_trials))
    if T < 5:
        return {"dsr": 0.0, "sr_hat": 0.0, "sr_star": 0.0, "n_trials": n_eff, "T": T, "skew": 0.0, "kurtosis": 3.0}
    mu = float(np.mean(x))
    sd = float(np.std(x, ddof=1))
    if sd <= 1e-12:
        return {"dsr": 0.0, "sr_hat": 0.0, "sr_star": 0.0, "n_trials": n_eff, "T": T, "skew": 0.0, "kurtosis": 3.0}
    sr_hat = mu / sd
    z = (x - mu) / float(np.std(x, ddof=0))
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))  # raw kurtosis (~3.0 for normal)

    # Expected max non-annualized Sharpe across N trials under H0
    gamma_em = 0.5772156649015329
    if var_sharpe_trials is None or var_sharpe_trials <= 0:
        var_sr = 1.0 / max(2.0, T - 1.0)
    else:
        var_sr = float(var_sharpe_trials)
    if n_eff <= 1:
        sr_star = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / n_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (n_eff * math.e))
        sr_star = math.sqrt(var_sr) * ((1.0 - gamma_em) * z1 + gamma_em * z2)

    denom_sq = max(1e-8, 1.0 - skew * sr_hat + ((kurt - 1.0) / 4.0) * (sr_hat ** 2))
    z_dsr = ((sr_hat - sr_star) * math.sqrt(max(1, T - 1))) / math.sqrt(denom_sq)
    return {
        "dsr": round(_norm_cdf(z_dsr), 4),
        "z_dsr": round(z_dsr, 4),
        "sr_hat": round(sr_hat, 4),
        "sr_star": round(sr_star, 4),
        "n_trials": n_eff,
        "T": T,
        "skew": round(skew, 3),
        "kurtosis": round(kurt, 3),
        "var_sr": round(var_sr, 6),
    }

def compute_pbo_cscv(trial_matrix: np.ndarray, max_partitions: int = 8, purge_bars: int = 0) -> dict:
    """
    Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting.
    `trial_matrix` has shape (T_bars, K_trials) of aligned per-bar returns.
    `purge_bars` trims boundary bars from OOS blocks adjacent to IS blocks to avoid serial leakage.
    """
    M = np.asarray(trial_matrix, dtype=float)
    if M.ndim != 2 or M.shape[0] < 16 or M.shape[1] < 2:
        return {"pbo": None, "reason": "need >= 2 trials and >= 16 aligned bars", "splits": 0, "trials": int(M.shape[1]) if M.ndim == 2 else 0}
    if np.all(np.std(M, axis=0, ddof=1) <= 1e-12):
        return {"pbo": None, "reason": "zero-variance trials", "splits": 0, "trials": int(M.shape[1])}
    T, K = M.shape
    S_parts = min(max_partitions, max(4, (T // 4) - ((T // 4) % 2)))
    if S_parts % 2 == 1:
        S_parts -= 1
    if S_parts < 4:
        S_parts = 4
    edges = np.linspace(0, T, S_parts + 1, dtype=int)
    blocks = [M[edges[i]:edges[i + 1], :] for i in range(S_parts)]
    pb = max(0, int(purge_bars))
    logits = []
    for combo in itertools.combinations(range(S_parts), S_parts // 2):
        is_mask = set(combo)
        is_mat = np.vstack([blocks[i] for i in range(S_parts) if i in is_mask])
        oos_parts = []
        for i in range(S_parts):
            if i in is_mask:
                continue
            blk = blocks[i]
            if pb > 0 and len(blk) > 2 * pb + 2:
                left_trim = pb if (i - 1) in is_mask else 0
                right_trim = pb if (i + 1) in is_mask else 0
                blk = blk[left_trim : len(blk) - right_trim]
            oos_parts.append(blk)
        oos_mat = np.vstack(oos_parts)
        is_sd = np.maximum(np.std(is_mat, axis=0, ddof=1), 1e-12)
        oos_sd = np.maximum(np.std(oos_mat, axis=0, ddof=1), 1e-12)
        sr_is = np.mean(is_mat, axis=0) / is_sd
        sr_oos = np.mean(oos_mat, axis=0) / oos_sd
        best_k = int(np.argmax(sr_is))
        # Relative OOS mid-rank strictly in (0, 1)
        less = float(np.sum(sr_oos < sr_oos[best_k] - 1e-12))
        eq = float(np.sum(np.abs(sr_oos - sr_oos[best_k]) <= 1e-12))
        rank = (less + 0.5 * (eq + 1.0)) / float(K + 1)
        rank = min(1.0 - 1e-6, max(1e-6, rank))
        logits.append(math.log(rank / (1.0 - rank)))
    pbo = float(np.mean([l <= 0.0 for l in logits]))
    return {"pbo": round(pbo, 4), "splits": len(logits), "partitions": S_parts, "trials": K,
            "median_logit": round(float(np.median(logits)), 4)}

def run_multiple_testing_audit(ctx: BacktestContext, base_trades: list, lineage_trials: list = None,
                               n_candidates: int = 24, seed: int = 909, code_hash: str = "") -> dict:
    """DSR (trial count from the registry, Sharpe variance from per-trade returns) + CSCV PBO.
    Trial identity = (code_hash, params_hash): the same parameters evaluated in several WFO windows are ONE trial,
    while every code revision (e.g. an AI-council child) is a new trial family. The registry's `sharpe` column is
    annualised by trades/year (engine.summarize) and is never mixed into per-trade units."""
    import json as _json
    from . import store as _store
    lineage_trials = lineage_trials or []
    base_rets = [float(t["r"]) for t in base_trades]
    best_rec = {}
    ctx_sym = getattr(ctx, "symbol", "") or ""
    for r in lineage_trials:
        if ctx_sym and r.get("symbol") and r.get("symbol") != ctx_sym:
            continue
        k = (r.get("code_hash") or "", r.get("params_hash") or "", r.get("symbol") or "", r.get("timeframe") or "")
        if k not in best_rec or (r.get("trades") or 0) > (best_rec[k].get("trades") or 0):
            best_rec[k] = r
    reg_sharpes = []
    for r in best_rec.values():
        rjson = r.get("returns_json")
        if not rjson:
            continue
        try:
            rv = np.asarray(_json.loads(rjson) if isinstance(rjson, str) else rjson, dtype=float)
            rv = rv[np.isfinite(rv)]
            sd_rv = float(np.std(rv, ddof=1)) if len(rv) >= 5 else 0.0
            if sd_rv > 1e-12:
                reg_sharpes.append(float(np.mean(rv) / sd_rv))
        except Exception:
            continue
    internal, uni = param_space(ctx)
    specs = internal + uni
    base = _base(ctx, specs)
    rng = np.random.default_rng(seed)
    cands, seen = [dict(base)], {_store._hash_obj(base)}
    guard = 0
    while len(cands) < max(2, n_candidates) and guard < n_candidates * 20:
        guard += 1
        p = dict(base)
        for sp in specs:
            if rng.random() < 0.35:
                p[sp.name] = sp.at(base[sp.name], int(rng.choice([-2, -1, 1, 2])))
        h = _store._hash_obj(p)
        if h not in seen:
            seen.add(h); cands.append(p)
    col_returns, holds = [], []
    for tr in cands:
        res = ctx.run(tr)
        vec, tr_holds = compute_mtm_bar_returns(res["trades"], ctx)
        holds.extend(tr_holds)
        col_returns.append(vec)
    cand_keys = {(code_hash or "", _store._hash_obj(p)) for p in cands}
    n_total = max(1, len(set(best_rec) | cand_keys))
    # Never mix PBO's local parameter perturbations into DSR variance:
    # on true edges they induce systematic parameter variance (3-4x null) that kills power;
    # on noise they are correlated and can undercut the null sampling variance 1/(T-1).
    var_sr = (
        max(float(np.var(reg_sharpes, ddof=1)), 1.0 / max(2.0, len(base_rets) - 1.0))
        if len(reg_sharpes) >= 5 else None
    )
    dsr = compute_deflated_sharpe(base_rets, n_trials=n_total, var_sharpe_trials=var_sr)
    mat = np.column_stack(col_returns) if len(col_returns) >= 2 else np.zeros((ctx.n, 1))
    purge = max(int(S.WFO.get("PURGE_BARS", 5)), int(np.percentile(holds, 90)) if holds else 0)
    purge = int(min(purge, max(1, ctx.n // 16)))    # MTM returns are serially correlated across the holding period
    pbo = compute_pbo_cscv(mat, purge_bars=purge)
    checks = []
    mt_status = "INFO"
    if S.ENABLE_DSR_PBO_GATES:
        dsr_chk = check("Deflated Sharpe Ratio (DSR)", dsr["dsr"], ">=", S.DSR_MIN)
        checks.append(dsr_chk)
        if pbo.get("pbo") is not None:
            checks.append(check("Probability of Backtest Overfitting (PBO)", pbo["pbo"], "<=", S.PBO_MAX))
            mt_status = _status(checks)
        else:
            checks.append({
                "name": "Probability of Backtest Overfitting (PBO)",
                "value": None, "op": "<=", "threshold": S.PBO_MAX,
                "ok": False, "note": pbo.get("reason") or "PBO unavailable",
            })
            mt_status = "FAIL" if not dsr_chk["ok"] else "INCONCLUSIVE"
    dsr.update(registry_trials=len(best_rec), candidate_trials=len(cand_keys - set(best_rec)),
               sharpe_obs=len(reg_sharpes), var_source="registry" if var_sr else "default 1/(T-1)")
    pbo["purge_bars"] = purge
    return {"dsr": dsr, "pbo": pbo, "checks": checks, "status": mt_status}


def _synthesize_aux_tf_for_price_path(
    ctx: BacktestContext, sdf: pd.DataFrame, idx: np.ndarray, ts: pd.Series, tf_items: dict, sub_groups: dict
) -> dict:
    """Build causal synthetic __tf__:<tf> DataFrames aligned with block-resampled `sdf`."""
    from .strategies import _norm_tf
    s_aux = {}
    if getattr(ctx, "aux_data", None) and "econ_events" in ctx.aux_data:
        s_aux["econ_events"] = ctx.aux_data["econ_events"]
    primary_bm = int(getattr(ctx, "bar_minutes", S.BAR_MINUTES) or S.BAR_MINUTES)
    s_open = sdf["open"].to_numpy(float)
    s_close = sdf["close"].to_numpy(float)
    s_hi = sdf["high"].to_numpy(float)
    s_lo = sdf["low"].to_numpy(float)
    s_vol = sdf["volume"].to_numpy(float)
    s_sp = sdf["spread"].to_numpy(float)
    ts_ns = pd.to_datetime(ts, utc=True).dt.as_unit("ns").astype("int64").to_numpy()
    p_step_ns = primary_bm * 60 * 10**9

    for key, (atf, abm) in tf_items.items():
        if abm > primary_bm:
            try:
                from .data_store import _resample_ohlcv
                s_aux[key] = _resample_ohlcv(sdf, abm, d1_mode=ctx.d1_mode)
            except Exception:
                x = sdf.set_index("time")
                freq_map = {1: "1min", 5: "5min", 15: "15min", 30: "30min", 60: "1h", 240: "4h", 1440: "1D", 10080: "1W"}
                per = freq_map.get(abm, f"{abm}min")
                agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "spread": "mean"}
                s_aux[key] = x.resample(per).agg(agg).dropna().reset_index()
        elif abm < primary_bm and key in sub_groups:
            grp_times, grp_ohlc, orig_p_o, orig_p_c = sub_groups[key]
            sub_chunks_t, sub_chunks_o, sub_chunks_h, sub_chunks_l, sub_chunks_c, sub_chunks_v, sub_chunks_s = [], [], [], [], [], [], []
            for i, k_src in enumerate(idx):
                orig_b = int(k_src) + 1
                rel_offsets = grp_times.get(orig_b)
                if rel_offsets is None or len(rel_offsets) == 0:
                    # Synthesize uniform sub-bars covering primary bar i
                    n_sub = max(1, primary_bm // abm)
                    sub_step_ns = abm * 60 * 10**9
                    sub_chunks_t.append(ts_ns[i] + np.arange(n_sub, dtype="int64") * sub_step_ns)
                    vals = np.linspace(s_open[i], s_close[i], n_sub + 1)
                    sub_chunks_o.append(vals[:-1]); sub_chunks_c.append(vals[1:])
                    sub_chunks_h.append(np.maximum(vals[:-1], vals[1:]) + max(0.0, (s_hi[i] - max(s_open[i], s_close[i])) * 0.5))
                    sub_chunks_l.append(np.minimum(vals[:-1], vals[1:]) - max(0.0, (min(s_open[i], s_close[i]) - s_lo[i]) * 0.5))
                    sub_chunks_v.append(np.full(n_sub, s_vol[i] / n_sub))
                    sub_chunks_s.append(np.full(n_sub, s_sp[i]))
                else:
                    arr = grp_ohlc[orig_b]
                    po0 = max(1e-12, orig_p_o[orig_b])
                    scale = s_open[i] / po0
                    sub_chunks_t.append(ts_ns[i] + rel_offsets)
                    sub_chunks_o.append(arr[:, 0] * scale)
                    sub_chunks_h.append(arr[:, 1] * scale)
                    sub_chunks_l.append(arr[:, 2] * scale)
                    sub_chunks_c.append(arr[:, 3] * scale)
                    sub_chunks_v.append(arr[:, 4])
                    sub_chunks_s.append(arr[:, 5])
            if sub_chunks_t:
                all_t = pd.to_datetime(np.concatenate(sub_chunks_t), unit="ns", utc=True)
                s_aux[key] = pd.DataFrame({
                    "time": all_t,
                    "open": np.concatenate(sub_chunks_o),
                    "high": np.concatenate(sub_chunks_h),
                    "low": np.concatenate(sub_chunks_l),
                    "close": np.concatenate(sub_chunks_c),
                    "volume": np.concatenate(sub_chunks_v),
                    "spread": np.concatenate(sub_chunks_s),
                })
    return s_aux


def run_price_path_mc(ctx: BacktestContext, n_paths: int = 25, block_bars: int = 20, seed: int = 101,
                      progress=lambda *a, **k: None, cancel=lambda: None, baseline_res: dict = None) -> dict:
    """
    Re-run strategy on block-resampled synthetic bar returns preserving volatility clustering & spreads
    while destroying long-range serial structure ('no-edge synthetic world' benchmark).
    """
    from .strategies import _norm_tf
    aux_raw = getattr(ctx, "aux_data", None) or {}
    non_cal_aux = {
        k: v for k, v in aux_raw.items()
        if k != "econ_events" and not (isinstance(k, str) and k.startswith("__tf__:"))
    }
    if ctx.n < 80 or non_cal_aux:
        reason = "cross-asset aux_data strategy" if non_cal_aux else f"insufficient bars ({ctx.n})"
        return {"skipped": True, "reason": reason, "n_paths": 0}
    df = ctx.df
    pc = np.maximum(df["close"].to_numpy(float)[:-1], 1e-12)
    ro = df["open"].to_numpy(float)[1:] / pc
    rh = df["high"].to_numpy(float)[1:] / pc
    rl = df["low"].to_numpy(float)[1:] / pc
    rc = df["close"].to_numpy(float)[1:] / pc
    vol = df["volume"].to_numpy(float)[1:] if "volume" in df.columns else np.full(len(rc), 100.0)
    sp = ctx.SP[1:] if len(ctx.SP) == ctx.n else np.zeros(len(rc))
    m = len(rc)
    L = ctx.n
    s0 = float(df["close"].iloc[0])
    ts = df["time"].iloc[:L].reset_index(drop=True)
    rng = np.random.default_rng(seed)

    # Pre-index finer __tf__:* sub-bars per primary bar when present
    primary_bm = int(getattr(ctx, "bar_minutes", S.BAR_MINUTES) or S.BAR_MINUTES)
    tf_items = {}
    sub_groups = {}
    p_step_ns = primary_bm * 60 * 10**9
    for k, v in aux_raw.items():
        if isinstance(k, str) and k.startswith("__tf__:") and isinstance(v, pd.DataFrame) and not v.empty:
            atf = _norm_tf(k.split(":", 1)[1], k.split(":", 1)[1].strip().lower())
            abm = S.BAR_MINUTES_MAP.get(atf)
            if not abm or abm == primary_bm:
                continue
            tf_items[k] = (atf, int(abm))
            if int(abm) < primary_bm and "time" in v.columns:
                sub_t_ns = pd.to_datetime(v["time"], utc=True).dt.as_unit("ns").astype("int64").to_numpy()
                p_idx = np.searchsorted(ctx.t, sub_t_ns, side="right") - 1
                valid = (p_idx >= 0) & (p_idx < ctx.n) & ((sub_t_ns - ctx.t[np.clip(p_idx, 0, ctx.n - 1)]) < p_step_ns)
                sv_o = v["open"].to_numpy(float)
                sv_h = v["high"].to_numpy(float)
                sv_l = v["low"].to_numpy(float)
                sv_c = v["close"].to_numpy(float)
                sv_v = v["volume"].to_numpy(float) if "volume" in v.columns else np.zeros(len(v))
                sv_s = v["spread"].to_numpy(float) if "spread" in v.columns else np.zeros(len(v))
                grp_t, grp_ohlc = {}, {}
                for pos_i in np.flatnonzero(valid):
                    b_idx = int(p_idx[pos_i])
                    grp_t.setdefault(b_idx, []).append(int(sub_t_ns[pos_i] - ctx.t[b_idx]))
                    grp_ohlc.setdefault(b_idx, []).append([sv_o[pos_i], sv_h[pos_i], sv_l[pos_i], sv_c[pos_i], sv_v[pos_i], sv_s[pos_i]])
                sub_groups[k] = (
                    {b: np.asarray(arr, dtype="int64") for b, arr in grp_t.items()},
                    {b: np.asarray(arr, dtype=float) for b, arr in grp_ohlc.items()},
                    ctx.O,
                    ctx.C,
                )

    base_res = baseline_res or ctx.run()
    base_m = summarize(base_res["trades"], curve_points=2)
    real_exp = float(base_m.get("expectancy_r") or 0.0)
    real_tot = float(base_m.get("total_r") or 0.0)

    synth_exp, synth_tot = [], []
    blk = max(2, int(block_bars))
    nb = int(np.ceil(L / blk))
    for i in range(int(n_paths)):
        cancel()
        progress((i + 1) / max(1, int(n_paths)), f"price-path null {i + 1}/{n_paths}")
        idx = ((rng.integers(0, m, nb)[:, None] + np.arange(blk)) % m).ravel()[:L]
        close = s0 * np.cumprod(rc[idx])
        prev = np.concatenate([[s0], close[:-1]])
        o_ = prev * ro[idx]
        h_ = np.maximum.reduce([o_, close, prev * rh[idx]])
        l_ = np.minimum.reduce([o_, close, prev * rl[idx]])
        sdf = pd.DataFrame({
            "time": ts, "open": o_, "high": h_, "low": l_, "close": close,
            "volume": vol[idx], "spread": sp[idx],
        })
        s_aux = _synthesize_aux_tf_for_price_path(ctx, sdf, idx, ts, tf_items, sub_groups) if (tf_items or "econ_events" in aux_raw) else None
        eff_comm = float(ctx.base_cfg.commission_px * ctx.contract_size) if (ctx.contract_size and ctx.base_cfg.commission_px) else 0.0
        sctx = BacktestContext(
            sdf, ctx.symbol, ctx.strategy, contract_size=ctx.contract_size,
            deposit=ctx.deposit, leverage=ctx.leverage,
            commission_per_lot=eff_comm, slippage_frac=ctx.base_cfg.slippage_frac,
            bar_minutes=ctx.bar_minutes, d1_mode=ctx.d1_mode,
            aux_data=s_aux or None,
        )
        sctx.base_cfg = ctx.base_cfg
        sm = summarize(sctx.run()["trades"], curve_points=2)
        synth_exp.append(float(sm.get("expectancy_r") or 0.0))
        synth_tot.append(float(sm.get("total_r") or 0.0))

    se = np.asarray(synth_exp, dtype=float)
    st = np.asarray(synth_tot, dtype=float)
    return {
        "skipped": False,
        "n_paths": int(n_paths),
        "block_bars": blk,
        "real_expectancy_r": round(real_exp, 4),
        "real_total_r": round(real_tot, 2),
        "synth_median_r": round(float(np.median(se)), 4),
        "synth_p95_r": round(float(np.percentile(se, 95)), 4),
        "synth_median_total_r": round(float(np.median(st)), 2),
        "real_percentile": round(float((se < real_exp).mean()), 4),
    }


def compute_robustness_scorecard(bt_metrics: dict, mc_res: dict, wfo_res: dict, sens_res: dict,
                                 mt_audit: dict, price_path_res: dict = None) -> dict:
    """Weighted 0-100 Institutional Robustness Scorecard across all CRAVE pipeline phases."""
    mcm = (mc_res or {}).get("metrics") or {}
    wfm = (wfo_res or {}).get("metrics") or {}
    sem = (sens_res or {}).get("metrics") or {}
    dsr_d = (mt_audit or {}).get("dsr") or {}
    pbo_d = (mt_audit or {}).get("pbo") or {}
    perm = mcm.get("permutation") or {}
    cs = mcm.get("cost_stress_curve") or {}

    blk = mcm.get("block") or {}
    dd95 = float(blk.get("dd_p95") or (mcm.get("iid") or {}).get("dd_p95") or 30.0)
    p_ruin = float(blk.get("p_ruin") or 0.0)
    mc_tail = 0.6 * float(np.clip(1.0 - max(0.0, dd95 - 5.0) / 30.0, 0.0, 1.0)) + 0.4 * float(np.clip(1.0 - p_ruin / 0.10, 0.0, 1.0))

    wins = (wfo_res or {}).get("windows") or []
    eval_wins = [w for w in wins if (w.get("oos_trades") or 0) > 0]
    pos_wins = (sum(1 for w in eval_wins if (w.get("oos_exp") or 0.0) > 0) / len(eval_wins)) if eval_wins else 0.0
    wfe = float(wfm.get("wfe") or 0.0)
    wfo_eff = 0.6 * float(np.clip(wfe / 0.8, 0.0, 1.0)) + 0.4 * float(np.clip(pos_wins, 0.0, 1.0))
    wfo_stab = float(wfm.get("param_stability") if wfm.get("param_stability") is not None else 0.5)

    cls_cnt = sem.get("class_counts") or {}
    tot_p = max(1, sum(v for k, v in cls_cnt.items() if k != "UNTESTED"))
    plat_frac = float(cls_cnt.get("PLATEAU", 0)) / tot_p
    jpos = float(sem.get("joint_positive_share") or 0.0)
    sens_score = 0.5 * float(np.clip(plat_frac / 0.7, 0.0, 1.0)) + 0.5 * float(np.clip(jpos, 0.0, 1.0))

    pv = float(perm.get("p_value") if perm.get("p_value") is not None else 1.0)
    perm_score = 1.0 if pv < 0.01 else (0.7 if pv < 0.05 else float(np.clip(1.0 - pv, 0.0, 0.4)))

    dsr_val = float(dsr_d.get("dsr") or 0.0)
    pbo_val = pbo_d.get("pbo")
    mt_score = dsr_val if pbo_val is None else (0.6 * dsr_val + 0.4 * float(np.clip(1.0 - float(pbo_val), 0.0, 1.0)))

    be_mult = cs.get("breakeven_cost_multiple")
    cost_score = None if be_mult is None else float(np.clip((float(be_mult) - 1.0) / 2.0, 0.0, 1.0))   # None = zero modelled cost: unassessed, NOT a pass

    raw = [
        ("Walk-Forward Efficiency & Folds", wfo_eff, 15.0),
        ("WFO Parameter Stability", wfo_stab, 10.0),
        ("Sensitivity Plateau & Joint Nudge", sens_score, 15.0),
        ("Sign-Flip Permutation Edge", perm_score, 15.0),
        ("Deflated Sharpe & CSCV PBO", mt_score, 15.0),
        ("Monte Carlo Block Tail Safety", mc_tail, 10.0),
        ("Cost Stress Capacity (3x = full)", cost_score, 10.0),
    ]
    if price_path_res and not price_path_res.get("skipped") and price_path_res.get("n_paths", 0) > 0:
        pp_score = float(np.clip((float(price_path_res.get("real_percentile") or 0.0) - 0.5) * 2.0, 0.0, 1.0))
    else:
        pp_score = None
    raw.append(("Beats Price-Path Null Worlds", pp_score, 10.0))

    full_w = sum(w for _, _, w in raw) or 100.0
    assessed = [(n, s, w) for n, s, w in raw if s is not None]
    unassessed = [n for n, s, w in raw if s is None]
    total_w = sum(w for _, _, w in assessed) or 100.0
    components = {}
    total_score = 0.0
    for name, s, w in assessed:
        norm_w = round((w / total_w) * 100.0, 1)
        s_clean = float(np.clip(np.nan_to_num(s), 0.0, 1.0))
        total_score += s_clean * norm_w
        components[name] = {"score": round(s_clean, 3), "weight": norm_w, "points": round(s_clean * norm_w, 1)}
    total_score = round(min(100.0, max(0.0, total_score)), 1)
    grade = (
        "A (Deployable)" if total_score >= 80.0
        else "B (Promising)" if total_score >= 65.0
        else "C (Needs Work)" if total_score >= 50.0
        else "D (Likely Overfit)"
    )
    if unassessed and grade.startswith("A"):
        grade = "B (Promising - capped: unassessed components)"
    return {"total": total_score, "grade": grade, "components": components,
            "unassessed": unassessed, "coverage": round(total_w / full_w, 3)}
