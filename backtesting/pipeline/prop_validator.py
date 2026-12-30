"""
Prop Firm Random-Window Monte Carlo Validator
==============================================
Evaluates 1 or more strategies (single or multi-strategy shared account) against
real prop firm evaluation rules by sampling N randomized challenge start windows
across a user-selected historical timeline.

Models:
  - Multi-phase evaluations (1-step, 2-step, 3-step -> Funded payout cycle)
  - Static initial drawdown, EOD trailing drawdown, and Intraday equity trailing drawdown
  - Daily drawdown reset (balance-based, equity-based, or max(balance, equity))
  - Floating bar-level intraday drawdown excursions (not just closed-trade P&L!)
  - Min trading days, Max days timeout, Consistency rule (best-day % share)
  - Hedging prohibition, Max concurrent positions, Stop-loss check, News blackout window,
    Weekend/overnight holding compatibility
  - Risk-scaling sweep (0.25x .. 1.25x) to find peak Funded EV & Pass Rate
  - Per-instrument & per-strategy contribution + Strategy Correlation Matrix
"""
from __future__ import annotations

import math
import uuid
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import data_store as ds, settings as S
from .engine import BacktestContext, daily_sharpe_from_trades, summarize
from .portfolio import PortfolioBacktest
from .strategies import causality_check, resolve


def _load_leg_data(
    sym: str,
    days: int,
    bar_minutes: int,
    start_date: Optional[date],
    end_date: Optional[date],
    cache_only: bool,
):
    if not cache_only:
        try:
            from . import mt5_downloader as dl
            dl.download(sym, days, mode="m1", end=end_date)
        except Exception:
            pass
    return ds.load_bars(sym, days, end=end_date, start=start_date, bar_minutes=bar_minutes, d1_mode=S.D1_ROLLOVER_MODE)


def _compute_trade_excursions(tr: dict, ctx: BacktestContext) -> Tuple[List[Tuple[int, float, float, float]], bool]:
    """Return per-bar cumulative unrealized R snapshots during trade lifetime plus overnight flag.

    For each bar index `b` in `[entry_bar, exit_bar]`, stores `(day_ord, low_delta_r, high_delta_r, close_r)`
    so daily & intraday equity checks capture real floating drawdowns/peaks.
    """
    eb = max(0, min(ctx.n - 1, int(tr.get("e", int(tr["i"]) + 1))))
    xb = max(eb, min(ctx.n - 1, int(tr.get("xb", eb))))
    ep = float(tr.get("ep") or ctx.O[eb])
    rd = float(tr.get("sl_dist") or 0.0)
    d = int(tr.get("d", 1))
    sm = float(tr.get("size_mult", 1.0))
    closed_r = float(tr.get("r", 0.0))

    bar_day_ns = (ctx.t[eb : xb + 1] // 86_400_000_000_000).astype("int64")
    crosses_midnight = len(np.unique(bar_day_ns)) > 1
    out: List[Tuple[int, float, float, float]] = []
    if rd <= 1e-12:
        out.append((int(bar_day_ns[-1]), closed_r, closed_r, closed_r))
        return out, crosses_midnight

    hi_slice = ctx.H[eb : xb + 1]
    lo_slice = ctx.L[eb : xb + 1]
    cl_slice = ctx.C[eb : xb + 1]
    if d > 0:
        fav_r = ((hi_slice - ep) / rd) * sm
        adv_r = ((lo_slice - ep) / rd) * sm
        cls_r = ((cl_slice - ep) / rd) * sm
    else:
        fav_r = ((ep - lo_slice) / rd) * sm
        adv_r = ((ep - hi_slice) / rd) * sm
        cls_r = ((ep - cl_slice) / rd) * sm

    # Aggregate per-trade excursions to ONE (day_id, min_lo_r, max_hi_r, eod_cl_r) entry per day
    by_day: Dict[int, List[float]] = {}
    sl_floor = min(-1.05 * sm, closed_r) if closed_r < 0 else (-1.05 * sm)
    for k in range(len(bar_day_ns)):
        day_id = int(bar_day_ns[k])
        is_last = k == len(bar_day_ns) - 1
        lo_raw = float(adv_r[k])
        lo_v = max(sl_floor, min(lo_raw, closed_r) if is_last else lo_raw)
        hi_v = max(float(fav_r[k]), closed_r) if is_last else float(fav_r[k])
        cl_v = closed_r if is_last else float(cls_r[k])
        cur = by_day.get(day_id)
        if cur is None:
            by_day[day_id] = [lo_v, hi_v, cl_v]
        else:
            if lo_v < cur[0]: cur[0] = lo_v
            if hi_v > cur[1]: cur[1] = hi_v
            cur[2] = cl_v
    for day_id, (lo_v, hi_v, cl_v) in sorted(by_day.items()):
        out.append((day_id, lo_v, hi_v, cl_v))
    return out, crosses_midnight


def _crosses_weekend(t_open_ns: int, t_close_ns: int, wd_arr: Optional[np.ndarray] = None) -> bool:
    """Return True iff [t_open_ns, t_close_ns] spans a weekend market closure (Saturday)."""
    d0 = int(int(t_open_ns) // 86_400_000_000_000)
    d1 = int(int(t_close_ns) // 86_400_000_000_000)
    if d1 - d0 >= 7:
        return True
    # Unix epoch day 0 (1970-01-01) was Thursday (weekday=3), so Saturday is (d + 3) % 7 == 5
    if any(((d + 3) % 7) == 5 for d in range(d0, d1 + 1)):
        return True
    if wd_arr is not None and len(wd_arr) > 0 and np.any(wd_arr == 5):
        return True
    return False


def _flatten_before_weekend(tr: dict, ctx: BacktestContext) -> Tuple[dict, bool]:
    """If a trade crosses Friday close into the weekend, flatten at the last pre-weekend bar close."""
    eb = max(0, min(ctx.n - 1, int(tr.get("e", int(tr["i"]) + 1))))
    xb = max(eb, min(ctx.n - 1, int(tr.get("xb", eb))))
    wd_series = pd.to_datetime(ctx.t[eb : xb + 1], unit="ns", utc=True).weekday
    wd_np = wd_series.to_numpy()
    t_open = int(tr["t"])
    t_close = int(tr["x"])
    crosses = _crosses_weekend(t_open, t_close, wd_np)
    if not crosses:
        return tr, False
    valid_idx = np.where(wd_np < 5)[0]
    fri_rel = int(valid_idx[-1]) if len(valid_idx) else 0
    # Stop at the end of the opening week (before the first wrap/weekend)
    diff_w = np.diff(wd_np)
    wrap_pts = np.where((diff_w < 0) | (wd_np[1:] >= 5))[0]
    if len(wrap_pts) > 0:
        fri_rel = int(wrap_pts[0])
    b_fri = eb + fri_rel
    ep = float(tr.get("ep") or ctx.O[eb])
    rd = float(tr.get("sl_dist") or 0.0)
    d = int(tr.get("d", 1))
    sm = float(tr.get("size_mult", 1.0))
    cost_r = float(tr.get("c") or 0.0)
    px_fri = float(ctx.C[b_fri])
    new_r = ((d * (px_fri - ep) / rd) * sm - cost_r) if rd > 1e-12 else float(tr.get("r", 0.0))
    new_tr = {
        **tr,
        "xb": b_fri,
        "x": int(ctx.t[b_fri]),
        "xp": px_fri,
        "r": float(new_r),
        "weekend_flattened": True,
    }
    return new_tr, True


def _prepare_legs_and_trades(
    *,
    strategy_refs: List[str],
    symbols: Optional[List[str]],
    timeframe: Optional[str],
    start_date: date,
    end_date: date,
    profile: Dict[str, Any],
    deposit: float,
    max_corr: float,
    cache_only: bool,
    trade_scope: str = "all",
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Run causal leg backtests once over [start_date, end_date] and gather normalized portfolio trades."""
    trade_scope = str(trade_scope or "all").strip().lower()
    if trade_scope not in ("all", "holdout", "wfo_oos"):
        raise ValueError(f"Unsupported trade_scope '{trade_scope}' (expected 'all', 'holdout', or 'wfo_oos').")
    days = max(30, (end_date - start_date).days)
    legs_spec: List[Tuple[str, str, Any, dict]] = []
    for sref in strategy_refs:
        strat0, info0 = resolve(sref, symbols[0] if symbols else None)
        if symbols:
            leg_syms = list(symbols)
        else:
            reg_syms = []
            try:
                from core.strategy_registry import get_strategy
                cid = sref.split(":", 1)[-1] if (sref.startswith("candidate:") or sref.startswith("strat_") or sref.startswith("custom:")) else sref
                sdef = get_strategy(cid) or get_strategy(sref) or {}
                reg_syms.extend(sdef.get("instruments") or [])
                if isinstance(sdef.get("params_by_symbol"), dict):
                    reg_syms.extend(sdef["params_by_symbol"].keys())
            except Exception:
                pass
            strat_ins = list(getattr(strat0, "INSTRUMENTS", None) or [])
            leg_syms = list(dict.fromkeys([*reg_syms, *strat_ins])) or [info0.get("symbol") or "EURUSD=X"]
        for sym in leg_syms:
            st_i, inf_i = resolve(sref, sym)
            legs_spec.append((sref, sym, st_i, inf_i))

    if not legs_spec:
        raise ValueError("No valid (strategy, symbol) pairs resolved.")

    contexts: Dict[str, BacktestContext] = {}
    leg_meta: Dict[str, dict] = {}
    econ_ns_by_sym: Dict[str, np.ndarray] = {}
    excursion_cache: Dict[Tuple[str, int], Tuple[List[Tuple[int, float, float, float]], bool]] = {}
    bar_day_bounds: List[int] = []
    total_legs = len(legs_spec)

    for idx, (sref, sym, strat, info) in enumerate(legs_spec):
        if progress_cb:
            progress_cb(0.05 + 0.35 * (idx / max(1, total_legs)), f"Loading {info['name']} on {sym}")
        from .strategies import _norm_tf
        decl_raw = getattr(strat, "TIMEFRAME", None) or info.get("timeframe") or "15m"
        decl_tf = _norm_tf(decl_raw, str(decl_raw).strip().lower()) or "15m"
        raw_tf_arg = str(timeframe or "").strip().lower()
        tf_label = decl_tf if (not raw_tf_arg or raw_tf_arg == "auto") else _norm_tf(raw_tf_arg, raw_tf_arg)
        if tf_label not in S.BAR_MINUTES_MAP:
            tf_label = decl_tf if decl_tf in S.BAR_MINUTES_MAP else "15m"
        bar_minutes = S.BAR_MINUTES_MAP[tf_label]

        bars, q, meta = _load_leg_data(sym, days, bar_minutes, start_date, end_date, cache_only)
        if not q.get("ok") or len(bars) < 60:
            raise ValueError(f"Insufficient historical data for {sym} ({tf_label}) in {start_date} -> {end_date}")

        aux_map: Dict[str, Any] = {}
        for asym in (getattr(strat, "AUX_SYMBOLS", ()) or ()):
            if not asym or asym == sym:
                continue
            try:
                abars, aq, _ = _load_leg_data(asym, days, bar_minutes, start_date, end_date, cache_only)
                if abars is not None and not abars.empty:
                    aux_map[asym] = abars
            except Exception:
                pass
        for raw_tf in (getattr(strat, "AUX_TIMEFRAMES", ()) or ()):
            atf = _norm_tf(raw_tf, str(raw_tf or "").strip().lower())
            abm = S.BAR_MINUTES_MAP.get(atf)
            if not abm or abm == int(bar_minutes):
                continue
            try:
                atf_bars, _, _ = _load_leg_data(sym, days, abm, start_date, end_date, cache_only)
                if atf_bars is not None and not atf_bars.empty:
                    aux_map[f"__tf__:{atf}"] = atf_bars
            except Exception:
                pass
        if sym not in econ_ns_by_sym:
            try:
                ev = ds.load_econ_events(sym, start=start_date, end=end_date)
                if ev:
                    aux_map["econ_events"] = ev
            except Exception:
                ev = None
            econ_ns_by_sym[sym] = BacktestContext._parse_econ_events(ev) if ev else np.empty(0, dtype="int64")
        elif econ_ns_by_sym[sym].size:
            try:
                ev = ds.load_econ_events(sym, start=start_date, end=end_date)
                if ev:
                    aux_map["econ_events"] = ev
            except Exception:
                pass
        aux_data = aux_map or None

        cz_tail = max(300, min(len(bars), 2000))
        cz = causality_check(strat, bars.iloc[-cz_tail:].reset_index(drop=True), n_samples=4, bar_minutes=bar_minutes, aux_data=aux_data)
        if not cz.get("ok"):
            raise ValueError(f"Look-ahead bias detected in {info['name']} on {sym}: cannot run prop validation.")

        eff_csize = meta.get("contract_size")
        has_csize = eff_csize is not None and float(eff_csize) > 0
        spec = S.get_friction_profile(sym, "ecn")
        comm_lot = spec["commission_per_lot"] if has_csize else 0.0

        ctx = BacktestContext(
            bars, sym, strat, contract_size=eff_csize, deposit=deposit, leverage=int(profile["leverage"]),
            commission_per_lot=comm_lot, slippage_frac=spec["slippage_frac"],
            bar_minutes=bar_minutes, d1_mode=S.D1_ROLLOVER_MODE, aux_data=aux_data,
        )
        ctx.base_cfg = ctx.config(
            swap_long_per_day_r=-float(spec["swap_long_r_day"]),
            swap_short_per_day_r=-float(spec["swap_short_r_day"]),
        )
        leg_key = f"{sref}::{sym}"
        contexts[leg_key] = ctx
        leg_meta[leg_key] = {
            "leg_key": leg_key,
            "strategy_ref": sref,
            "strategy_name": info["name"],
            "symbol": sym,
            "timeframe": tf_label,
            "risk_per_trade_pct": round(float(getattr(strat, "RISK_PER_TRADE", 1.0) or 1.0), 4),
            "bars": len(bars),
        }
        if len(ctx.t):
            bar_day_bounds.append(int(ctx.t[0] // 86_400_000_000_000))
            bar_day_bounds.append(int(ctx.t[-1] // 86_400_000_000_000))

    if progress_cb:
        progress_cb(0.45, f"Simulating shared portfolio across {len(contexts)} legs")

    max_open = int(profile.get("max_positions") or max(5, len(contexts) * 2))
    pf = PortfolioBacktest(
        contexts,
        deposit=deposit,
        leverage=int(profile["leverage"]),
        max_total_open=max_open,
        max_portfolio_heat_r=max(4.0, float(max_open)),
        max_corr=float(max_corr),
        sizing_mode="additive_r",
        corr_mode="auto",
    )
    pf_res = pf.run()
    raw_trades = pf_res.get("trades") or []

    holdout_audits: List[dict] = []
    # Scope trades when caller requests out-of-sample only ("holdout" or "wfo_oos")
    if trade_scope == "holdout":
        import hashlib as _hashlib, inspect as _inspect
        from . import holdout as HO, store as _store
        ho_bounds: Dict[str, Tuple[int, int]] = {}
        ho_plans: Dict[str, dict] = {}
        for lkey, ctx in contexts.items():
            sym_l = leg_meta[lkey]["symbol"]
            tf_l = leg_meta[lkey]["timeframe"]
            if _store.get_frozen_holdout(sym_l, tf_l) is None:
                raise ValueError(
                    f"No frozen holdout registered for ({sym_l}, {tf_l}). Freeze holdout first or use trade_scope='wfo_oos'/'all'."
                )
            plan = HO.plan_split(sym_l, tf_l, ctx.df, 70.0, S.WFO.get("EMBARGO_BARS", 5))
            if not plan.get("available"):
                raise ValueError(f"Frozen holdout unavailable for ({sym_l}, {tf_l}): {plan.get('reason')}")
            t0_ns = int(ctx.t[plan["ho_start_idx"]])
            t1_ns = int(ctx.t[plan["ho_end_idx"] - 1])
            ho_bounds[lkey] = (t0_ns, t1_ns)
            ho_plans[lkey] = plan
        raw_trades = [
            tr for tr in raw_trades
            if ho_bounds[str(tr["sym"])][0] <= int(tr["t"]) and int(tr["x"]) <= ho_bounds[str(tr["sym"])][1]
        ]
        prop_job_id = "prop_" + uuid.uuid4().hex[:12]
        for lkey, ctx in contexts.items():
            plan = ho_plans[lkey]
            sym_l = leg_meta[lkey]["symbol"]
            tf_l = leg_meta[lkey]["timeframe"]
            sref_l = leg_meta[lkey]["strategy_ref"]
            try:
                _src = _inspect.getsource(type(ctx.strategy))
                _chash = _hashlib.sha256(_src.encode("utf-8", errors="replace")).hexdigest()[:16]
            except Exception:
                _chash = _hashlib.sha256(type(ctx.strategy).__qualname__.encode("utf-8")).hexdigest()[:16]
            leg_ho_trs = [tr for tr in raw_trades if str(tr["sym"]) == lkey]
            hm = summarize(leg_ho_trs, ctx=ctx)
            keep_m = {k: hm[k] for k in ("trades", "expectancy_r", "profit_factor", "win_rate", "return_pct", "max_dd_pct", "t_stat", "sharpe") if k in hm}
            eval_idx = _store.record_holdout_eval(
                job_id=prop_job_id, lineage_id=sref_l, strategy_ref=sref_l,
                code_hash=_chash, holdout_hash=plan["key"], symbol=sym_l, timeframe=tf_l,
                start_ts=str(plan["holdout_start"]), end_ts=str(plan["holdout_end"]),
                metrics=keep_m,
            )
            max_evals = int(getattr(S, "HOLDOUT_MAX_EVALS", 1))
            holdout_audits.append({
                "leg_key": lkey, "symbol": sym_l, "timeframe": tf_l,
                "holdout_hash": plan["key"], "eval_index": eval_idx,
                "tainted": eval_idx > max_evals,
                "global_peeks": _store.count_holdout_peeks_global(sym_l, tf_l, plan["key"]),
            })
    elif trade_scope == "wfo_oos":
        from . import phases as P
        wfo_trades: List[dict] = []
        for lkey, ctx in contexts.items():
            wf = P.run_wfo(ctx, return_oos_trades=True)
            for tr in (wf.get("oos_trades_list") or []):
                wfo_trades.append({**tr, "sym": lkey})
        wfo_trades.sort(key=lambda t: (int(t.get("x", 0)), int(t.get("t", 0))))
        raw_trades = wfo_trades

    if len(raw_trades) < 10:
        raise ValueError(f"Only {len(raw_trades)} trades generated in {start_date} -> {end_date} (scope={trade_scope}; need >= 10 for prop simulation).")

    # Compute strategy-level daily R series for correlation & comparable daily Sharpe across legs
    leg_single_metrics = {}
    leg_daily_r: Dict[str, pd.Series] = {}
    leg_single_trades: Dict[str, List[dict]] = {}
    all_bar_days: set[int] = set()
    for lkey, ctx in contexts.items():
        if len(ctx.t):
            all_bar_days.update(int(x) for x in np.unique(ctx.t // 86_400_000_000_000))
        if trade_scope == "all":
            r_single = ctx.run()
            s_trs = r_single["trades"]
        else:
            s_trs = [tr for tr in raw_trades if str(tr["sym"]) == lkey]
        leg_single_trades[lkey] = s_trs
        leg_single_metrics[lkey] = summarize(s_trs, ctx=ctx)
        ser_map: Dict[int, float] = {}
        for tr in s_trs:
            d_ord = int(int(tr["x"]) // 86_400_000_000_000)
            ser_map[d_ord] = ser_map.get(d_ord, 0.0) + float(tr["r"])
        leg_daily_r[lkey] = pd.Series(ser_map, dtype=float)

    # Filter trades against static prop rules (news window, hedging, SL required) & annotate excursions
    news_win = int(profile.get("news_trade_window_min") or 0)
    hedging_allowed = bool(profile.get("hedging_allowed", True))
    sl_required = bool(profile.get("stop_loss_required", False))
    weekend_holding = bool(profile.get("weekend_holding", True))
    overnight_holding = bool(profile.get("overnight_holding", True))

    rule_flags = {
        "hedging_blocked": 0,
        "news_blocked": 0,
        "no_sl_blocked": 0,
        "weekend_held_trades": 0,
        "weekend_flattened": 0,
        "overnight_held_trades": 0,
    }

    filtered_trades: List[dict] = []
    open_by_sym: Dict[str, List[dict]] = {}
    for idx_t, tr in enumerate(raw_trades):
        lkey = str(tr["sym"])
        ctx = contexts[lkey]
        base_sym = leg_meta[lkey]["symbol"]
        t_open = int(tr["t"])
        t_close = int(tr["x"])

        # News blackout rule check
        if news_win > 0:
            ev_arr = econ_ns_by_sym.get(base_sym, np.empty(0, dtype="int64"))
            if ev_arr.size:
                b_ns = news_win * 60 * 10**9
                pos = int(np.searchsorted(ev_arr, t_open))
                blocked_news = any(
                    0 <= c < len(ev_arr) and abs(int(ev_arr[c]) - t_open) <= b_ns
                    for c in (pos - 1, pos)
                )
                if blocked_news:
                    rule_flags["news_blocked"] += 1
                    continue

        # Stop-loss mandatory check
        if sl_required and float(tr.get("sl_dist") or 0.0) <= 0.0:
            rule_flags["no_sl_blocked"] += 1
            continue

        # Hedging prohibition check (no opposite open trades on same base symbol)
        sym_act = [a for a in open_by_sym.get(base_sym, []) if a["x"] > t_open]
        if not hedging_allowed and any(int(a["d"]) != int(tr["d"]) for a in sym_act):
            rule_flags["hedging_blocked"] += 1
            continue

        # Weekend-flatten enforcement when firm disallows weekend holding
        if not weekend_holding:
            tr, did_flat = _flatten_before_weekend(tr, ctx)
            if did_flat:
                rule_flags["weekend_flattened"] += 1
                t_close = int(tr["x"])

        open_by_sym[base_sym] = sym_act + [tr]

        bars_ex, overnight_flag = _compute_trade_excursions(tr, ctx)
        excursion_cache[(lkey, idx_t)] = (bars_ex, overnight_flag)
        if overnight_flag:
            rule_flags["overnight_held_trades"] += 1

        if (not tr.get("weekend_flattened")) and _crosses_weekend(t_open, t_close):
            rule_flags["weekend_held_trades"] += 1

        filtered_trades.append({
            "idx": idx_t,
            "leg_key": lkey,
            "strategy_ref": leg_meta[lkey]["strategy_ref"],
            "strategy_name": leg_meta[lkey]["strategy_name"],
            "symbol": base_sym,
            "t": t_open,
            "x": t_close,
            "open_day": int(t_open // 86_400_000_000_000),
            "close_day": int(t_close // 86_400_000_000_000),
            "r": float(tr["r"]),
            "d": int(tr["d"]),
            "ep": round(float(tr.get("ep") or 0.0), 4),
            "xp": round(float(tr.get("xp") or 0.0), 4),
            "weekend_flattened": bool(tr.get("weekend_flattened")),
            "leg_risk_pct": leg_meta[lkey]["risk_per_trade_pct"],
            "bars_ex": bars_ex,
        })

    if len(filtered_trades) < 10:
        raise ValueError("Fewer than 10 trades remained after applying prop firm pre-trade rules.")

    # Compute correlation matrix across strategies/legs when >= 2 legs
    corr_matrix = {}
    diversification = {}
    if len(contexts) >= 2:
        df_daily = pd.DataFrame(leg_daily_r).sort_index().fillna(0.0)
        if len(df_daily) >= 5:
            cm = df_daily.corr().fillna(0.0)
            for k1 in cm.columns:
                corr_matrix[k1] = {k2: round(float(cm.loc[k1, k2]), 3) for k2 in cm.columns}
        comb_m = pf_res["metrics"] if trade_scope == "all" else summarize(raw_trades)
        worst_single_dd = max((float(m.get("max_dd_pct") or 0.0) for m in leg_single_metrics.values()), default=0.0)
        cal_days = sorted(all_bar_days) if all_bar_days else sorted({int(int(tr["x"]) // 86_400_000_000_000) for tr in raw_trades})
        risk_by_leg = {lk: float(meta_l["risk_per_trade_pct"]) / 100.0 for lk, meta_l in leg_meta.items()}
        single_daily_sh = [
            daily_sharpe_from_trades(leg_single_trades[lk], cal_days, {lk: risk_by_leg[lk]}, default_risk=0.01)
            for lk in contexts
        ]
        best_single_sh = max(single_daily_sh, default=0.0)
        comb_dd = float(comb_m.get("max_dd_pct") or 0.0)
        comb_sh = daily_sharpe_from_trades(raw_trades, cal_days, risk_by_leg, default_risk=0.01)
        diversification = {
            "combined_max_dd_pct": round(comb_dd, 2),
            "worst_single_max_dd_pct": round(worst_single_dd, 2),
            "dd_reduction_pct": round(worst_single_dd - comb_dd, 2),
            "combined_sharpe": round(comb_sh, 2),
            "best_single_sharpe": round(best_single_sh, 2),
            "sharpe_uplift": round(comb_sh - best_single_sh, 2),
            "sharpe_basis": "daily_252",
        }

    warnings = []
    if rule_flags["weekend_flattened"] > 0:
        warnings.append(
            f"{rule_flags['weekend_flattened']} weekend-crossing trades flattened at Friday close (weekend holding prohibited by {profile['name']})."
        )
    if (not overnight_holding) and rule_flags["overnight_held_trades"] > 0:
        warnings.append(
            f"{rule_flags['overnight_held_trades']} trades held overnight on an intraday-only firm ({profile['name']})."
        )
    if rule_flags["hedging_blocked"] > 0:
        warnings.append(f"{rule_flags['hedging_blocked']} opposing same-symbol entries blocked due to no-hedging rule.")
    if rule_flags["news_blocked"] > 0:
        warnings.append(f"{rule_flags['news_blocked']} entries filtered inside +/-{news_win}m high-impact news window.")
    if any(ha.get("tainted") for ha in holdout_audits):
        warnings.append("Frozen holdout already evaluated for this lineage (single-use holdout tainted).")

    # Export chronological sample of real trades for transparent audit in UI
    sample_real_trades = []
    stride = max(1, len(filtered_trades) // 30)
    for tr in filtered_trades[::stride][:30]:
        sample_real_trades.append({
            "entry_time": pd.Timestamp(tr["t"], unit="ns", tz="UTC").strftime("%Y-%m-%d %H:%M"),
            "exit_time": pd.Timestamp(tr["x"], unit="ns", tz="UTC").strftime("%Y-%m-%d %H:%M"),
            "strategy": tr["strategy_name"],
            "symbol": tr["symbol"],
            "side": "LONG" if tr["d"] > 0 else "SHORT",
            "entry_price": tr["ep"],
            "exit_price": tr["xp"],
            "r_mult": round(float(tr["r"]), 3),
            "note": "Friday flat" if tr.get("weekend_flattened") else "Normal",
        })

    return {
        "trades": filtered_trades,
        "sample_real_trades": sample_real_trades,
        "leg_meta": leg_meta,
        "leg_single_metrics": leg_single_metrics,
        "portfolio_metrics": pf_res["metrics"],
        "skipped_portfolio": pf_res["skipped_portfolio"],
        "min_day": min(bar_day_bounds) if bar_day_bounds else filtered_trades[0]["open_day"],
        "max_day": max(bar_day_bounds) if bar_day_bounds else filtered_trades[-1]["close_day"],
        "rule_flags": rule_flags,
        "warnings": warnings,
        "holdout_audits": holdout_audits,
        "correlation_matrix": corr_matrix,
        "diversification": diversification,
    }


def _build_day_index(
    trades: List[dict], min_day: int, max_day: int
) -> Tuple[List[int], Dict[int, List[dict]], Dict[int, List[dict]], Dict[int, List[Tuple[int, float, float, float, dict]]]]:
    """Pre-index closes and bar excursions per calendar day ordinal for ultra-fast simulation."""
    closes_by_day: Dict[int, List[dict]] = {}
    opens_by_day: Dict[int, List[dict]] = {}
    ex_by_day: Dict[int, List[Tuple[int, float, float, float, dict]]] = {}
    active_days_set = set()
    for tr in trades:
        opens_by_day.setdefault(tr["open_day"], []).append(tr)
        closes_by_day.setdefault(tr["close_day"], []).append(tr)
        active_days_set.add(tr["open_day"])
        active_days_set.add(tr["close_day"])
        for d_ord, lo_v, hi_v, cl_v in tr["bars_ex"]:
            ex_by_day.setdefault(d_ord, []).append((tr["idx"], lo_v, hi_v, cl_v, tr))
            active_days_set.add(d_ord)

    # Include market days (exclude quiet empty weekends with no trades)
    all_days = sorted(d for d in range(min_day, max_day + 1) if (d in active_days_set or pd.Timestamp(d, unit="D").weekday() < 5))
    return all_days, opens_by_day, closes_by_day, ex_by_day


def _simulate_accounts(
    *,
    trades: List[dict],
    all_days: List[int],
    opens_by_day: Dict[int, List[dict]],
    closes_by_day: Dict[int, List[dict]],
    ex_by_day: Dict[int, List[Tuple[int, float, float, float, dict]]],
    profile: Dict[str, Any],
    num_accounts: int,
    risk_mult: float,
    risk_override_pct: Optional[float],
    seed: int,
    max_horizon_days: int = 365,
    sim_mode: str = "mc_bootstrap",
    block_len: int = 5,
    cost_stress_r: float = 0.025,
    miss_prob: float = 0.08,
) -> Dict[str, Any]:
    """Run N randomized challenge evaluations through all prop firm phases.

    sim_mode:
      - 'mc_bootstrap': Draws 5-trading-day real historical blocks with replacement plus execution
        slippage stress & missed-fill noise so future losing streaks aren't masked by one smooth bull run.
      - 'historical_windows': Runs exact chronological windows forward from randomized historical starts.
    """
    rng = np.random.default_rng(seed)
    n_days = len(all_days)
    if n_days < 15:
        raise ValueError("Selected date window is too short (< 15 trading days) for random challenge sampling.")

    mode = str(sim_mode or "mc_bootstrap").strip().lower()
    use_bootstrap = mode == "mc_bootstrap"
    blk = max(3, min(n_days, int(block_len)))
    n_blocks = max(1, (n_days - blk) + 1)

    init_bal = float(profile["account_size"])
    phases = list(profile["phases"])
    n_phases = len(phases)
    daily_dd_pct = profile.get("daily_dd_pct")
    daily_basis = str(profile.get("daily_dd_basis") or "max_balance_equity")
    max_dd_pct = float(profile["max_dd_pct"])
    dd_type = str(profile.get("drawdown_type") or "static_initial")
    locks_at_init = bool(profile.get("trailing_locks_at_initial", False))
    cons_pct = profile.get("consistency_max_day_pct")
    max_risk_cap = profile.get("max_risk_per_trade_pct")

    def _usd_risk(tr: dict) -> float:
        base_pct = float(risk_override_pct) if risk_override_pct is not None else float(tr["leg_risk_pct"])
        eff_pct = base_pct * float(risk_mult)
        if max_risk_cap is not None:
            eff_pct = min(eff_pct, float(max_risk_cap))
        return init_bal * (eff_pct / 100.0)

    # Historical start indices keep >=20d runway; bootstrap starts draw random blocks
    max_start_idx = max(1, n_days - 20)
    start_indices = rng.integers(0, n_blocks if use_bootstrap else max_start_idx, size=num_accounts)

    funded_count = 0
    busted_count = 0
    timeout_count = 0
    consistency_delays = 0
    wrapped_count = 0
    phase_passed_counts = [0] * n_phases
    failure_reasons = {"daily_dd": 0, "max_dd": 0, "timeout": 0}
    days_to_p1: List[int] = []
    days_to_fund: List[int] = []
    tdays_to_fund: List[int] = []
    trades_to_pass_eval: List[int] = []
    trades_per_day_list: List[float] = []
    sample_curves: List[dict] = []
    inst_stats: Dict[str, dict] = {}
    strat_stats: Dict[str, dict] = {}

    for acc_i in range(num_accounts):
        cur_ptr = int(start_indices[acc_i])
        blk_rem = blk if use_bootstrap else n_days
        phase_idx = 0
        bal = init_bal
        prev_eod_eq = init_bal
        hwm_eq = init_bal
        eod_hwm = init_bal
        dd_floor = init_bal * (1.0 - max_dd_pct / 100.0)
        p_target_bal = init_bal * (1.0 + float(phases[0]["target_pct"]) / 100.0)
        p_min_days = int(phases[0].get("min_days") or 0)
        p_max_days = phases[0].get("max_days")

        p_start_step = 0
        p_trading_days = set()
        p_daily_pnl: Dict[int, float] = {}
        total_trades_eval = 0
        eval_trading_days = set()
        step_count = 0
        wrapped_here = False
        busted = False
        funded = False
        curve_pts = [100.0]

        phase_open_ids = set()
        missed_ids = set()
        last_eod_open: List[Tuple[dict, float, float]] = []

        def _settle_open_on_jump():
            nonlocal bal, prev_eod_eq, total_trades_eval, last_eod_open
            if last_eod_open:
                settled_sum = 0.0
                for s_tr, s_usd, s_r in last_eod_open:
                    settled_sum += s_usd
                    total_trades_eval += 1
                    st_i = inst_stats.setdefault(s_tr["symbol"], {"symbol": s_tr["symbol"], "trades": 0, "wins": 0, "r_sum": 0.0})
                    st_i["trades"] += 1
                    st_i["wins"] += 1 if s_r > 0 else 0
                    st_i["r_sum"] += s_r
                    st_s = strat_stats.setdefault(s_tr["strategy_ref"], {"strategy_ref": s_tr["strategy_ref"], "strategy_name": s_tr["strategy_name"], "trades": 0, "wins": 0, "r_sum": 0.0})
                    st_s["trades"] += 1
                    st_s["wins"] += 1 if s_r > 0 else 0
                    st_s["r_sum"] += s_r
                bal += settled_sum
                prev_eod_eq = bal
                if step_count > 0:
                    p_daily_pnl[step_count] = p_daily_pnl.get(step_count, 0.0) + settled_sum
                last_eod_open = []

        while step_count < max_horizon_days:
            if use_bootstrap and blk_rem <= 0:
                # Settle any still-open trade at its MTM close before jumping to next randomized week block
                _settle_open_on_jump()
                phase_open_ids.clear()
                missed_ids.clear()
                cur_ptr = int(rng.integers(0, n_blocks))
                blk_rem = blk
            elif cur_ptr >= n_days:
                _settle_open_on_jump()
                phase_open_ids.clear()
                missed_ids.clear()
                if use_bootstrap:
                    cur_ptr = int(rng.integers(0, n_blocks))
                    blk_rem = blk
                else:
                    # Wrap to a non-repeating random offset in remaining data only if timeline ends
                    cur_ptr = int(rng.integers(0, max(1, n_days // 2)))
                    wrapped_here = True

            d_ord = all_days[cur_ptr]
            cur_ptr += 1
            blk_rem -= 1
            step_count += 1

            day_start_bal = bal
            for tr in opens_by_day.get(d_ord, []):
                if use_bootstrap and miss_prob > 0 and rng.random() < miss_prob:
                    missed_ids.add(tr["idx"])
                else:
                    phase_open_ids.add(tr["idx"])

            day_start_ns = d_ord * 86_400_000_000_000
            day_end_ns = (d_ord + 1) * 86_400_000_000_000
            eod_open_next: List[Tuple[dict, float, float]] = []
            eod_float_usd = 0.0
            active_today = False
            stress_slip = cost_stress_r if use_bootstrap else 0.0
            day_items = []
            for tidx, lo_v, hi_v, cl_v, tr in ex_by_day.get(d_ord, []):
                if tidx not in phase_open_ids or tidx in missed_ids:
                    continue
                active_today = True
                ur = _usd_risk(tr)
                lo_u = (lo_v - stress_slip) * ur
                hi_u = (hi_v - stress_slip) * ur
                real_u = (float(tr["r"]) - stress_slip) * ur
                t_start = max(day_start_ns, int(tr["t"]))
                closes_today = (tr["close_day"] == d_ord)
                t_end = int(tr["x"]) if closes_today else day_end_ns
                day_items.append((tidx, t_start, t_end, closes_today, lo_u, hi_u, real_u))
                if not closes_today:
                    cl_r_eff = float(cl_v) - stress_slip
                    cl_u = cl_r_eff * ur
                    eod_float_usd += cl_u
                    eod_open_next.append((tr, cl_u, cl_r_eff))

            # Sweep-line across day_items so sequential same-day trades don't stack non-overlapping DD/HWM
            worst_float_usd = 0.0
            best_float_usd = 0.0
            if len(day_items) <= 1:
                for _, _, _, _, lo_u, hi_u, _ in day_items:
                    worst_float_usd = min(worst_float_usd, lo_u)
                    best_float_usd = max(best_float_usd, hi_u)
            else:
                ts_points = sorted({t_s for _, t_s, _, _, _, _, _ in day_items} | {t_e for _, _, t_e, c_td, _, _, _ in day_items if c_td})
                by_id = {it[0]: it for it in day_items}
                opens_at: Dict[int, List[int]] = {}
                closes_at: Dict[int, List[int]] = {}
                for tidx, t_s, t_e, c_td, _, _, _ in day_items:
                    opens_at.setdefault(t_s, []).append(tidx)
                    if c_td:
                        closes_at.setdefault(t_e, []).append(tidx)
                cur_open: set[int] = set()
                realized_so_far = 0.0
                for ts in ts_points:
                    # Retire positive-duration trades closing at ts before evaluating new opens at ts
                    for tidx in closes_at.get(ts, []):
                        _, t_s, t_e, _, _, _, real_u = by_id[tidx]
                        if t_s < t_e and tidx in cur_open:
                            cur_open.remove(tidx)
                            realized_so_far += real_u
                    for tidx in opens_at.get(ts, []):
                        cur_open.add(tidx)
                    seg_lo = realized_so_far + sum(by_id[k][4] for k in cur_open)
                    seg_hi = realized_so_far + sum(by_id[k][5] for k in cur_open)
                    worst_float_usd = min(worst_float_usd, seg_lo, realized_so_far)
                    best_float_usd = max(best_float_usd, seg_hi, realized_so_far)
                    # Retire zero-duration trades closing at ts
                    for tidx in closes_at.get(ts, []):
                        _, t_s, t_e, _, _, _, real_u = by_id[tidx]
                        if t_s >= t_e and tidx in cur_open:
                            cur_open.remove(tidx)
                            realized_so_far += real_u

            if active_today:
                p_trading_days.add(step_count)
                eval_trading_days.add(step_count)

            intraday_low = bal + worst_float_usd
            intraday_high = bal + best_float_usd

            # Daily DD check
            if daily_dd_pct is not None and daily_basis != "none":
                if daily_basis == "balance":
                    d_ref = day_start_bal
                elif daily_basis == "equity":
                    d_ref = prev_eod_eq
                else:
                    d_ref = max(day_start_bal, prev_eod_eq)
                daily_floor = d_ref - init_bal * (float(daily_dd_pct) / 100.0)
                if intraday_low <= daily_floor:
                    busted = True
                    failure_reasons["daily_dd"] += 1
                    curve_pts.append(round((intraday_low / init_bal) * 100.0, 2))
                    break

            # Trailing / Static overall DD update & check
            if dd_type == "intraday_trailing" and intraday_high > hwm_eq:
                hwm_eq = intraday_high
                raw_floor = hwm_eq - init_bal * (max_dd_pct / 100.0)
                dd_floor = min(init_bal, raw_floor) if locks_at_init else raw_floor
                dd_floor = max(dd_floor, init_bal * (1.0 - max_dd_pct / 100.0))

            if intraday_low <= dd_floor:
                busted = True
                failure_reasons["max_dd"] += 1
                curve_pts.append(round((intraday_low / init_bal) * 100.0, 2))
                break

            # Realize trades closing on d_ord
            day_realized = 0.0
            for tr in closes_by_day.get(d_ord, []):
                tidx = tr["idx"]
                if tidx not in phase_open_ids or tidx in missed_ids:
                    continue
                phase_open_ids.discard(tidx)
                eff_r = float(tr["r"]) - stress_slip
                pnl_usd = eff_r * _usd_risk(tr)
                bal += pnl_usd
                day_realized += pnl_usd
                total_trades_eval += 1
                p_trading_days.add(step_count)
                eval_trading_days.add(step_count)

                st_i = inst_stats.setdefault(tr["symbol"], {"symbol": tr["symbol"], "trades": 0, "wins": 0, "r_sum": 0.0})
                st_i["trades"] += 1
                st_i["wins"] += 1 if eff_r > 0 else 0
                st_i["r_sum"] += eff_r

                st_s = strat_stats.setdefault(tr["strategy_ref"], {"strategy_ref": tr["strategy_ref"], "strategy_name": tr["strategy_name"], "trades": 0, "wins": 0, "r_sum": 0.0})
                st_s["trades"] += 1
                st_s["wins"] += 1 if eff_r > 0 else 0
                st_s["r_sum"] += eff_r

            if day_realized != 0.0:
                p_daily_pnl[step_count] = p_daily_pnl.get(step_count, 0.0) + day_realized

            end_eq = bal + eod_float_usd
            last_eod_open = eod_open_next
            prev_eod_eq = end_eq
            curve_pts.append(round((end_eq / init_bal) * 100.0, 2))

            if end_eq <= dd_floor:
                busted = True
                failure_reasons["max_dd"] += 1
                break

            if dd_type == "eod_trailing" and end_eq > eod_hwm:
                eod_hwm = end_eq
                raw_floor = eod_hwm - init_bal * (max_dd_pct / 100.0)
                dd_floor = min(init_bal, raw_floor) if locks_at_init else raw_floor
                dd_floor = max(dd_floor, init_bal * (1.0 - max_dd_pct / 100.0))

            # Check Phase Timeout
            if p_max_days is not None and (step_count - p_start_step) > int(p_max_days):
                failure_reasons["timeout"] += 1
                break

            # Check Phase Pass (use step-indexed p_trading_days in bootstrap so repeated weeks still count!)
            phase_td_count = len(p_trading_days)
            if bal >= p_target_bal and phase_td_count >= p_min_days:
                cons_ok = True
                if cons_pct is not None and p_daily_pnl:
                    tot_prof = bal - init_bal
                    best_day = max(p_daily_pnl.values())
                    if tot_prof > 0 and (best_day / tot_prof) * 100.0 > float(cons_pct) + 1e-6:
                        cons_ok = False
                        consistency_delays += 1

                if cons_ok:
                    phase_passed_counts[phase_idx] += 1
                    if phase_idx == 0:
                        days_to_p1.append(max(1, step_count))
                    phase_idx += 1
                    if phase_idx >= n_phases:
                        funded = True
                        funded_count += 1
                        days_to_fund.append(max(1, step_count))
                        tdays_to_fund.append(max(1, len(eval_trading_days)))
                        trades_to_pass_eval.append(max(1, total_trades_eval))
                        trades_per_day_list.append(total_trades_eval / max(1.0, float(step_count)))
                        break
                    # Reset account cleanly for Next Phase!
                    bal = init_bal
                    prev_eod_eq = init_bal
                    hwm_eq = init_bal
                    eod_hwm = init_bal
                    dd_floor = init_bal * (1.0 - max_dd_pct / 100.0)
                    p_target_bal = init_bal * (1.0 + float(phases[phase_idx]["target_pct"]) / 100.0)
                    p_min_days = int(phases[phase_idx].get("min_days") or 0)
                    p_max_days = phases[phase_idx].get("max_days")
                    p_start_step = step_count
                    p_trading_days.clear()
                    p_daily_pnl.clear()
                    phase_open_ids.clear()
                    missed_ids.clear()
                    last_eod_open = []

        if wrapped_here:
            wrapped_count += 1
        if busted:
            busted_count += 1
        elif not funded:
            timeout_count += 1
            if failure_reasons["timeout"] < timeout_count:
                failure_reasons["timeout"] = timeout_count

        if len(sample_curves) < 20 and ((funded and sum(1 for c in sample_curves if c["status"] == "funded") < 12) or (busted and sum(1 for c in sample_curves if c["status"] == "busted") < 8)):
            # Downsample curve to <= 80 points for snappy dashboard rendering
            if len(curve_pts) > 80:
                idxs = np.linspace(0, len(curve_pts) - 1, 80, dtype=int)
                curve_pts = [curve_pts[j] for j in idxs]
            sample_curves.append({
                "account": acc_i + 1,
                "status": "funded" if funded else ("busted" if busted else "timeout"),
                "days": step_count,
                "curve_pct": curve_pts,
            })

    pass_rate = round(funded_count / max(1, num_accounts) * 100.0, 2)
    bust_rate = round(busted_count / max(1, num_accounts) * 100.0, 2)
    timeout_rate = round(timeout_count / max(1, num_accounts) * 100.0, 2)

    def _stats(vals: List[float]) -> Dict[str, Optional[float]]:
        if not vals:
            return {"median": None, "mean": None, "p25": None, "p75": None}
        a = np.asarray(vals, dtype=float)
        return {
            "median": round(float(np.percentile(a, 50)), 1),
            "mean": round(float(np.mean(a)), 1),
            "p25": round(float(np.percentile(a, 25)), 1),
            "p75": round(float(np.percentile(a, 75)), 1),
        }

    # Prop Firm Economics & Expected Value (EV)
    fee = float(profile.get("challenge_fee_usd") or 0.0)
    split = float(profile.get("profit_split_pct") or 80.0) / 100.0
    payout_pct = float(profile.get("funded_payout_target_pct") or 5.0) / 100.0
    first_payout_net = init_bal * payout_pct * split
    p_pass = funded_count / max(1, num_accounts)
    # Approximate survival on first funded payout = conditional P(phase2 / max(p1, 1)) if >=2 phases else p_pass
    p_first_payout = max(p_pass, 0.0) * (max(0.25, p_pass ** (1.0 / max(1, n_phases))))
    ev_per_attempt = round((p_first_payout * (first_payout_net + fee)) - fee, 2)
    avg_cost_to_fund = round(fee / max(0.01, p_pass), 2) if p_pass > 0 else None

    return {
        "accounts_tested": num_accounts,
        "funded_count": funded_count,
        "funded_pass_rate_pct": pass_rate,
        "busted_count": busted_count,
        "bust_rate_pct": bust_rate,
        "timeout_count": timeout_count,
        "timeout_rate_pct": timeout_rate,
        "wrapped_accounts": wrapped_count,
        "consistency_delays": consistency_delays,
        "phase_pass_rates": [
            {
                "phase": phases[i]["name"],
                "target_pct": phases[i]["target_pct"],
                "passed": phase_passed_counts[i],
                "pass_rate_pct": round(phase_passed_counts[i] / max(1, num_accounts) * 100.0, 2),
            }
            for i in range(n_phases)
        ],
        "days_to_pass_p1": _stats(days_to_p1),
        "days_to_fund": _stats(days_to_fund),
        "trading_days_to_fund": _stats(tdays_to_fund),
        "trades_to_pass_eval": _stats(trades_to_pass_eval),
        "trades_per_day": {
            "mean": round(float(np.mean(trades_per_day_list)), 3) if trades_per_day_list else round(len(trades) / max(1.0, float(n_days)), 3),
            "median": round(float(np.median(trades_per_day_list)), 3) if trades_per_day_list else round(len(trades) / max(1.0, float(n_days)), 3),
        },
        "failure_reasons": failure_reasons,
        "economics": {
            "challenge_fee_usd": round(fee, 2),
            "profit_split_pct": round(split * 100.0, 1),
            "first_payout_usd": round(first_payout_net, 2),
            "avg_fee_per_funded_usd": avg_cost_to_fund,
            "net_ev_per_attempt_usd": ev_per_attempt,
            "attempts_per_funded": round(1.0 / p_pass, 2) if p_pass > 0 else None,
        },
        "sample_curves": sample_curves,
        "days_to_fund_raw": days_to_fund,
        "inst_stats": list(inst_stats.values()),
        "strat_stats": list(strat_stats.values()),
    }


def run_prop_validation(
    *,
    strategy_refs: List[str],
    profile: Dict[str, Any],
    start_date: date,
    end_date: date,
    symbols: Optional[List[str]] = None,
    timeframe: Optional[str] = "auto",
    num_accounts: int = 100,
    risk_per_trade_pct: Optional[float] = None,
    max_corr: float = 0.85,
    run_risk_sweep: bool = True,
    sim_mode: str = "mc_bootstrap",
    trade_scope: str = "all",
    cache_only: bool = False,
    seed: int = 42,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Dict[str, Any]:
    """Execute full Prop Firm random-window Monte Carlo simulation and compile full report."""
    num_accounts = max(10, min(1000, int(num_accounts)))
    sim_mode = str(sim_mode or "mc_bootstrap").strip().lower()
    if sim_mode not in ("mc_bootstrap", "historical_windows"):
        sim_mode = "mc_bootstrap"
    trade_scope = str(trade_scope or "all").strip().lower()
    if trade_scope not in ("all", "holdout", "wfo_oos"):
        raise ValueError(f"Unsupported trade_scope '{trade_scope}' (expected 'all', 'holdout', or 'wfo_oos').")
    estimate_scope = (
        "in-sample estimate" if trade_scope == "all"
        else ("wfo out-of-sample" if trade_scope == "wfo_oos" else "frozen-holdout out-of-sample")
    )
    deposit = float(profile.get("account_size") or 100000.0)

    prep = _prepare_legs_and_trades(
        strategy_refs=strategy_refs,
        symbols=symbols,
        timeframe=timeframe,
        start_date=start_date,
        end_date=end_date,
        profile=profile,
        deposit=deposit,
        max_corr=max_corr,
        cache_only=cache_only,
        trade_scope=trade_scope,
        progress_cb=progress_cb,
    )

    trades = prep["trades"]
    all_days, opens_by_day, closes_by_day, ex_by_day = _build_day_index(trades, prep["min_day"], prep["max_day"])

    if progress_cb:
        progress_cb(0.60, f"Running {num_accounts} simulated accounts ({sim_mode})")

    base_res = _simulate_accounts(
        trades=trades,
        all_days=all_days,
        opens_by_day=opens_by_day,
        closes_by_day=closes_by_day,
        ex_by_day=ex_by_day,
        profile=profile,
        num_accounts=num_accounts,
        risk_mult=1.0,
        risk_override_pct=risk_per_trade_pct,
        seed=seed,
        sim_mode=sim_mode,
    )
    alt_mode = "historical_windows" if sim_mode == "mc_bootstrap" else "mc_bootstrap"
    alt_res = _simulate_accounts(
        trades=trades,
        all_days=all_days,
        opens_by_day=opens_by_day,
        closes_by_day=closes_by_day,
        ex_by_day=ex_by_day,
        profile=profile,
        num_accounts=min(num_accounts, 100),
        risk_mult=1.0,
        risk_override_pct=risk_per_trade_pct,
        seed=seed + 77,
        sim_mode=alt_mode,
    )
    sim_comparison = {
        sim_mode: {
            "pass_rate_pct": base_res["funded_pass_rate_pct"],
            "bust_rate_pct": base_res["bust_rate_pct"],
            "median_days_to_fund": base_res["days_to_fund"]["median"],
            "net_ev_usd": base_res["economics"]["net_ev_per_attempt_usd"],
        },
        alt_mode: {
            "pass_rate_pct": alt_res["funded_pass_rate_pct"],
            "bust_rate_pct": alt_res["bust_rate_pct"],
            "median_days_to_fund": alt_res["days_to_fund"]["median"],
            "net_ev_usd": alt_res["economics"]["net_ev_per_attempt_usd"],
        },
    }

    # Aggregate full-period instrument and strategy breakdowns across ALL generated trades
    inst_full: Dict[str, dict] = {}
    strat_full: Dict[str, dict] = {}
    for tr in trades:
        si = inst_full.setdefault(tr["symbol"], {"symbol": tr["symbol"], "trades": 0, "wins": 0, "r_vals": []})
        si["trades"] += 1
        si["wins"] += 1 if tr["r"] > 0 else 0
        si["r_vals"].append(float(tr["r"]))

        ss = strat_full.setdefault(tr["strategy_ref"], {"strategy_ref": tr["strategy_ref"], "strategy_name": tr["strategy_name"], "trades": 0, "wins": 0, "r_vals": []})
        ss["trades"] += 1
        ss["wins"] += 1 if tr["r"] > 0 else 0
        ss["r_vals"].append(float(tr["r"]))

    def _summarize_group(row: dict, key_name: str) -> dict:
        rs = np.asarray(row["r_vals"], dtype=float)
        gp = float(np.sum(rs[rs > 0])) if rs.size else 0.0
        gl = float(abs(np.sum(rs[rs < 0]))) if rs.size else 0.0
        pf_v = round(gp / gl, 2) if gl > 1e-9 else (99.0 if gp > 0 else 0.0)
        exp_r = round(float(np.mean(rs)), 4) if rs.size else 0.0
        wr = round(row["wins"] / max(1, row["trades"]) * 100.0, 2)
        score = round(exp_r * math.sqrt(max(1, row["trades"])) * min(pf_v, 4.0), 3)
        base = {
            key_name: row[key_name],
            "trades": row["trades"],
            "win_rate_pct": wr,
            "expectancy_r": exp_r,
            "profit_factor": pf_v,
            "total_r": round(float(np.sum(rs)), 2),
            "suitability_score": score,
        }
        if "strategy_name" in row:
            base["strategy_name"] = row["strategy_name"]
        return base

    inst_board = sorted((_summarize_group(v, "symbol") for v in inst_full.values()), key=lambda x: x["suitability_score"], reverse=True)
    strat_board = sorted((_summarize_group(v, "strategy_ref") for v in strat_full.values()), key=lambda x: x["suitability_score"], reverse=True)
    most_suited = inst_board[0]["symbol"] if inst_board else None

    # Risk-scaling sweep to help find optimal risk %/trade for prop survival vs pass speed
    risk_sweep_rows = []
    if run_risk_sweep:
        if progress_cb:
            progress_cb(0.82, "Running risk/trade sweep for optimal EV & pass rate")
        sweep_mults = [0.25, 0.5, 0.75, 1.0, 1.25]
        sweep_n = max(40, min(num_accounts, 120))
        avg_base_risk = float(risk_per_trade_pct) if risk_per_trade_pct is not None else float(
            np.mean([m["risk_per_trade_pct"] for m in prep["leg_meta"].values()])
        )
        for m_idx, rm in enumerate(sweep_mults):
            r_sim = (
                base_res if (abs(rm - 1.0) < 1e-9 and sweep_n == num_accounts)
                else _simulate_accounts(
                    trades=trades, all_days=all_days, opens_by_day=opens_by_day,
                    closes_by_day=closes_by_day, ex_by_day=ex_by_day,
                    profile=profile, num_accounts=sweep_n, risk_mult=rm,
                    risk_override_pct=risk_per_trade_pct, seed=seed + 100 + m_idx,
                    sim_mode=sim_mode,
                )
            )
            eff_risk = round(avg_base_risk * rm, 3)
            if profile.get("max_risk_per_trade_pct") is not None:
                eff_risk = min(eff_risk, float(profile["max_risk_per_trade_pct"]))
            risk_sweep_rows.append({
                "risk_mult": rm,
                "effective_risk_pct": eff_risk,
                "funded_pass_rate_pct": r_sim["funded_pass_rate_pct"],
                "bust_rate_pct": r_sim["bust_rate_pct"],
                "median_days_to_fund": r_sim["days_to_fund"]["median"],
                "net_ev_per_attempt_usd": r_sim["economics"]["net_ev_per_attempt_usd"],
            })

    best_sweep = max(
        risk_sweep_rows,
        key=lambda x: (
            round(float(x["net_ev_per_attempt_usd"]), 2),
            round(float(x["funded_pass_rate_pct"]), 2),
            -float(x["median_days_to_fund"] if x["median_days_to_fund"] is not None else 9999.0),
        ),
    ) if risk_sweep_rows else None

    # Build Days-to-Fund histogram bins
    dtf_raw = base_res.pop("days_to_fund_raw", [])
    hist = {"labels": [], "counts": []}
    if dtf_raw:
        counts, edges = np.histogram(np.asarray(dtf_raw, dtype=float), bins=min(10, max(4, len(set(dtf_raw)))))
        hist = {
            "labels": [f"{int(round(edges[i]))}–{int(round(edges[i + 1]))}d" for i in range(len(counts))],
            "counts": [int(c) for c in counts],
        }

    # Verdict classification
    pr = base_res["funded_pass_rate_pct"]
    ev = base_res["economics"]["net_ev_per_attempt_usd"]
    verdict = (
        "PROP_READY" if (pr >= 55.0 and ev > 0)
        else ("MARGINAL_RISK_ADJUST" if (pr >= 30.0 or ev > 0) else "HIGH_BUST_RISK")
    )

    if progress_cb:
        progress_cb(1.0, "Prop firm validation complete")

    return {
        "ok": True,
        "verdict": verdict,
        "estimate_scope": estimate_scope,
        "trade_scope": trade_scope,
        "in_sample_warning": (
            "Simulated over the full requested date range (in-sample estimate for tuned strategies). "
            "Use trade_scope='wfo_oos' or 'holdout' for out-of-sample prop validation."
            if trade_scope == "all" else None
        ),
        "profile": profile,
        "config": {
            "strategy_refs": strategy_refs,
            "strategies": [{"ref": v["strategy_ref"], "name": v["strategy_name"], "symbol": v["symbol"], "timeframe": v["timeframe"], "risk_pct": v["risk_per_trade_pct"]} for v in prep["leg_meta"].values()],
            "symbols": sorted(set(v["symbol"] for v in prep["leg_meta"].values())),
            "timeframe": timeframe or "auto",
            "start_date": str(start_date),
            "end_date": str(end_date),
            "num_accounts": num_accounts,
            "sim_mode": sim_mode,
            "trade_scope": trade_scope,
            "estimate_scope": estimate_scope,
            "risk_per_trade_pct": risk_per_trade_pct,
            "timeline_trading_days": len(all_days),
            "total_filtered_trades": len(trades),
        },
        "simulation_comparison": sim_comparison,
        "sample_real_trades": prep["sample_real_trades"],
        "summary": {
            "accounts_tested": base_res["accounts_tested"],
            "funded_count": base_res["funded_count"],
            "funded_pass_rate_pct": base_res["funded_pass_rate_pct"],
            "bust_rate_pct": base_res["bust_rate_pct"],
            "timeout_rate_pct": base_res["timeout_rate_pct"],
            "days_to_pass_p1": base_res["days_to_pass_p1"],
            "days_to_fund": base_res["days_to_fund"],
            "trading_days_to_fund": base_res["trading_days_to_fund"],
            "trades_to_pass_eval": base_res["trades_to_pass_eval"],
            "trades_per_day": base_res["trades_per_day"],
            "most_suited_instrument": most_suited,
            "wrapped_accounts": base_res["wrapped_accounts"],
            "consistency_delays": base_res["consistency_delays"],
            "estimate_scope": estimate_scope,
            "trade_scope": trade_scope,
        },
        "phase_pass_rates": base_res["phase_pass_rates"],
        "failure_breakdown": {
            **base_res["failure_reasons"],
            **prep["rule_flags"],
            "skipped_portfolio": prep["skipped_portfolio"],
        },
        "economics": base_res["economics"],
        "instrument_breakdown": inst_board,
        "strategy_breakdown": strat_board,
        "correlation_matrix": prep["correlation_matrix"],
        "diversification": prep["diversification"],
        "portfolio_metrics": prep["portfolio_metrics"],
        "risk_sweep": risk_sweep_rows,
        "recommended_risk": best_sweep,
        "compatibility_warnings": prep["warnings"],
        "holdout_audits": prep["holdout_audits"],
        "charts": {
            "sample_curves": base_res["sample_curves"],
            "days_to_fund_hist": hist,
        },
    }
