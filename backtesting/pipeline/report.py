"""
Firm-level Backtest Tear Sheet & Institutional Export Generator.

Assembles a complete audit-ready report for any backtest job from:
  - store.get_job(job_id) & store.read_snapshot(job_id)
  - State/backtests/<job_id>/trades.json
  - State/backtests/<job_id>/provenance.json

Includes:
  - Overall, Long-only, and Short-only performance breakdown (wins, losses, WR, PF, R, return %)
  - Timestamped trade-by-trade & USD equity curve + drawdown series
  - In-Sample / Out-of-Sample split + single-use holdout audit
  - Monte Carlo (IID, block, missed fills, cost stress), WFO windows, Sensitivity, DSR & CSCV PBO
  - Quantitative Capital & Leverage suitability recommendation
  - Exporters for JSON, self-contained HTML Tear Sheet (with SVG equity curve), and CSV Trade Ledger
"""
from __future__ import annotations

import csv
import html as _html
import io
import json
from datetime import datetime, timezone
import numpy as np
import pandas as pd

from . import settings as S, store
from .engine import quote_to_account_rate


def _iso_ts(val) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)) and val > 1e15:
        return pd.Timestamp(int(val), tz="UTC").strftime("%Y-%m-%d %H:%M:%S UTC")
    return str(val)


def _trade_exit_ns(tr: dict) -> int:
    for k in ("x", "t"):
        v = tr.get(k)
        if v is None:
            continue
        if isinstance(v, (int, float)):
            iv = int(v)
            return iv if iv > 1e14 else int(iv * 1e9)
        try:
            return int(pd.Timestamp(str(v), tz="UTC").as_unit("ns").value)
        except Exception:
            pass
    return 0


def _trade_usd_series(trades: list[dict], deposit: float, risk: float, use_gross: bool = False) -> list[tuple[int, float, float]]:
    """Return list of (exit_ns, cum_r, equity_usd) in chronological order."""
    ordered = sorted(trades, key=lambda tr: (_trade_exit_ns(tr), int(tr.get("t", 0) or 0)))
    cum_r = 0.0
    eq_usd = float(deposit)
    out = []
    for tr in ordered:
        r_net = float(tr.get("r", 0.0))
        r_val = float(tr.get("rg", r_net)) if use_gross else r_net
        cum_r += r_val
        if (not use_gross) and tr.get("pnl_usd") is not None:
            pnl_usd = float(tr["pnl_usd"])
            eq_usd = float(tr.get("equity_after") or (eq_usd + pnl_usd))
        elif use_gross and tr.get("pnl_usd") is not None and abs(r_net) > 1e-6:
            pnl_usd = float(tr["pnl_usd"]) * (r_val / r_net)
            eq_usd = eq_usd + pnl_usd
        else:
            pnl_usd = r_val * float(risk) * (eq_usd if tr.get("pnl_usd") is not None else float(deposit))
            eq_usd = eq_usd + pnl_usd
        out.append((_trade_exit_ns(tr), round(cum_r, 4), round(eq_usd, 2)))
    return out


def _downsample_points(points: list[dict], max_points: int = 650) -> list[dict]:
    n = len(points)
    if n <= max_points or max_points < 10:
        return points
    keep = {0, n - 1}
    for idx, p in enumerate(points):
        if p.get("is_boundary"):
            keep.add(idx)
            if idx > 0:
                keep.add(idx - 1)
    # preserve global min/max equity points
    net_vals = [float(p.get("net_usd", 0.0)) for p in points]
    keep.add(int(np.argmin(net_vals)))
    keep.add(int(np.argmax(net_vals)))
    step = (n - 1) / float(max_points - len(keep))
    pos = 0.0
    while len(keep) < max_points and int(round(pos)) < n:
        keep.add(int(round(pos)))
        pos += step
    return [points[i] for i in sorted(keep)]


def build_equity_timeline(
    trades_cost: list[dict],
    trades_nocost: list[dict] | None = None,
    *,
    oos_trades_cost: list[dict] | None = None,
    oos_trades_nocost: list[dict] | None = None,
    deposit: float = 10_000.0,
    risk: float = 0.01,
    split_ts_ns: int | None = None,
    oos_source: str = "none",
    oos_reason: str | None = None,
    is_pct: float = 70.0,
    max_points: int = 650,
) -> dict:
    """Build combined dual-cost (With Costs vs Without Costs) + IS/OOS timeline metadata."""
    dep = float(deposit or 10_000.0)
    r_frac = float(risk or 0.01)

    is_cost_sorted = sorted(list(trades_cost or []), key=_trade_exit_ns)
    oos_cost_sorted = sorted(list(oos_trades_cost or []), key=_trade_exit_ns)

    has_oos_list = len(oos_cost_sorted) > 0
    if has_oos_list:
        all_cost = is_cost_sorted + oos_cost_sorted
        if trades_nocost is not None:
            all_nc_trades = sorted(list(trades_nocost), key=_trade_exit_ns) + sorted(list(oos_trades_nocost or []), key=_trade_exit_ns)
            nc_series = _trade_usd_series(all_nc_trades, dep, r_frac, use_gross=False)
        else:
            nc_series = _trade_usd_series(all_cost, dep, r_frac, use_gross=True)
        eff_split_ns = _trade_exit_ns(oos_cost_sorted[0]) if split_ts_ns is None else int(split_ts_ns)
        if not oos_source or oos_source == "none":
            oos_source = "holdout"
    else:
        all_cost = is_cost_sorted
        if trades_nocost is not None:
            nc_series = _trade_usd_series(list(trades_nocost), dep, r_frac, use_gross=False)
        else:
            nc_series = _trade_usd_series(all_cost, dep, r_frac, use_gross=True)
        eff_split_ns = int(split_ts_ns) if split_ts_ns is not None else None

    cost_series = _trade_usd_series(all_cost, dep, r_frac, use_gross=False)
    if not cost_series:
        return {
            "points": [],
            "has_dual": False,
            "has_oos": False,
            "oos_source": oos_source,
            "oos_reason": oos_reason,
            "split_idx": None,
            "split_ts": _iso_ts(eff_split_ns) if eff_split_ns else None,
            "is_pct": is_pct,
            "deposit": round(dep, 2),
            "is_trades": 0,
            "oos_trades": 0,
            "final_net_usd": round(dep, 2),
            "final_nocost_usd": round(dep, 2),
            "cost_drag_usd": 0.0,
            "final_net_r": 0.0,
            "final_nocost_r": 0.0,
            "cost_drag_r": 0.0,
        }

    # Build monotonic step-aligned curve over all cost-trade exits (+ terminal no-cost tail if any)
    start_ns = _trade_exit_ns({"x": all_cost[0].get("t") or all_cost[0].get("x")}) if all_cost else cost_series[0][0]
    points = [{
        "idx": 0,
        "t": _iso_ts(start_ns),
        "t_short": _iso_ts(start_ns)[:10],
        "ns": int(start_ns),
        "phase": "IS",
        "is_boundary": False,
        "net_r": 0.0,
        "nocost_r": 0.0,
        "net_usd": round(dep, 2),
        "nocost_usd": round(dep, 2),
    }]

    nc_ptr = 0
    cur_nc_r, cur_nc_usd = 0.0, round(dep, 2)
    is_count = 0
    oos_count = 0
    split_pt_idx = None

    for k, (x_ns, net_r, net_usd) in enumerate(cost_series, start=1):
        while nc_ptr < len(nc_series) and nc_series[nc_ptr][0] <= x_ns:
            cur_nc_r = nc_series[nc_ptr][1]
            cur_nc_usd = nc_series[nc_ptr][2]
            nc_ptr += 1
        if has_oos_list:
            phase = "OOS" if k > len(is_cost_sorted) else "IS"
        elif eff_split_ns is not None and oos_source == "chronological_split":
            phase = "OOS" if x_ns >= eff_split_ns else "IS"
        else:
            phase = "IS"
        if phase == "OOS":
            oos_count += 1
        else:
            is_count += 1
        is_bound = (phase == "OOS" and split_pt_idx is None)
        if is_bound:
            split_pt_idx = len(points)
        points.append({
            "idx": k,
            "t": _iso_ts(x_ns),
            "t_short": _iso_ts(x_ns)[:10],
            "ns": int(x_ns),
            "phase": phase,
            "is_boundary": is_bound,
            "net_r": round(net_r, 4),
            "nocost_r": round(cur_nc_r, 4),
            "net_usd": round(net_usd, 2),
            "nocost_usd": round(cur_nc_usd, 2),
        })

    # If no-cost run ended at a slightly later trade exit, incorporate final zero-cost endpoint
    if nc_ptr < len(nc_series):
        cur_nc_r = nc_series[-1][1]
        cur_nc_usd = nc_series[-1][2]
        last_pt = dict(points[-1])
        last_pt["nocost_r"] = round(cur_nc_r, 4)
        last_pt["nocost_usd"] = round(cur_nc_usd, 2)
        points[-1] = last_pt

    final_net_usd = points[-1]["net_usd"]
    final_nc_usd = points[-1]["nocost_usd"]
    final_net_r = points[-1]["net_r"]
    final_nc_r = points[-1]["nocost_r"]

    ds_points = _downsample_points(points, max_points=max_points)
    ds_split_idx = next((i for i, p in enumerate(ds_points) if p.get("is_boundary")), None)

    return {
        "points": ds_points,
        "has_dual": True,
        "has_oos": oos_count > 0,
        "oos_source": oos_source,
        "oos_reason": oos_reason,
        "split_idx": ds_split_idx,
        "split_ts": _iso_ts(eff_split_ns) if eff_split_ns else None,
        "is_pct": is_pct,
        "deposit": round(dep, 2),
        "is_trades": is_count,
        "oos_trades": oos_count,
        "final_net_usd": round(final_net_usd, 2),
        "final_nocost_usd": round(final_nc_usd, 2),
        "cost_drag_usd": round(final_nc_usd - final_net_usd, 2),
        "final_net_r": round(final_net_r, 3),
        "final_nocost_r": round(final_nc_r, 3),
        "cost_drag_r": round(final_nc_r - final_net_r, 3),
    }


def _side_stats(subset: list[dict], risk: float) -> dict:
    n = len(subset)
    if n == 0:
        return {
            "trades": 0, "wins": 0, "losses": 0, "breakeven": 0,
            "win_rate_pct": 0.0, "total_r": 0.0, "gross_r": 0.0, "avg_cost_r": 0.0,
            "expectancy_r": 0.0, "profit_factor": 0.0, "avg_win_r": 0.0, "avg_loss_r": 0.0,
            "payoff_ratio": 0.0, "return_pct": 0.0,
        }
    r = np.array([float(t.get("r", 0.0)) for t in subset], dtype=float)
    rg = np.array([float(t.get("rg", t.get("r", 0.0))) for t in subset], dtype=float)
    c = np.array([float(t.get("c", 0.0)) for t in subset], dtype=float)
    wins = int((r > 0).sum())
    losses = int((r < 0).sum())
    be = int((r == 0).sum())
    gp = float(r[r > 0].sum())
    gl = float(-r[r < 0].sum())
    avg_win = float(r[r > 0].mean()) if wins > 0 else 0.0
    avg_loss = float(r[r < 0].mean()) if losses > 0 else 0.0
    pf = round(gp / gl, 3) if gl > 0 else (999.0 if gp > 0 else 0.0)
    payoff = round(abs(avg_win / avg_loss), 3) if avg_loss < 0 else (999.0 if avg_win > 0 else 0.0)
    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "breakeven": be,
        "win_rate_pct": round((wins / n) * 100.0, 2),
        "total_r": round(float(r.sum()), 4),
        "gross_r": round(float(rg.sum()), 4),
        "avg_cost_r": round(float(c.mean()), 4),
        "expectancy_r": round(float(r.mean()), 4),
        "profit_factor": pf,
        "avg_win_r": round(avg_win, 4),
        "avg_loss_r": round(avg_loss, 4),
        "payoff_ratio": payoff,
        "return_pct": round(float(r.sum() * risk * 100.0), 2),
    }


def _compute_capital_suitability(
    trades: list[dict],
    deposit: float,
    leverage: int,
    risk: float,
    contract_size: float | None,
    bt_metrics: dict,
    mc_metrics: dict,
) -> dict:
    """Estimate minimum viable capital, recommended capital, and safe leverage from trade & DD stats."""
    hist_dd = float(bt_metrics.get("mtm_max_dd_pct") or bt_metrics.get("max_dd_pct") or 0.0)
    mc_iid_dd95 = float(((mc_metrics.get("iid") or {}).get("dd_p95")) or 0.0)
    mc_blk_dd95 = float(((mc_metrics.get("block") or {}).get("dd_p95")) or 0.0)
    worst_dd_pct = round(max(hist_dd, mc_iid_dd95, mc_blk_dd95), 2)

    csize = float(contract_size) if (contract_size and float(contract_size) > 0) else None
    sl_dists = [float(t["sl_dist"]) for t in trades if t.get("sl_dist") and float(t["sl_dist"]) > 0]
    entries = [float(t["ep"]) for t in trades if t.get("ep") and float(t["ep"]) > 0]

    min_cap = 500.0
    rec_cap = max(2000.0, deposit)
    peak_notional_mult = 1.0

    if csize and sl_dists and entries:
        p75_sl = float(np.percentile(sl_dists, 75))
        med_ep = float(np.median(entries))
        # Estimate quote->USD factor (USD-base FX: 1/px; non-USD FX crosses like EURJPY: approx USD(base)/px)
        sym = str((trades[0] or {}).get("sym") or "").upper().replace("/", "").replace("=X", "").strip()
        q_explicit = next(
            (float(t["quote_ccy_rate"]) for t in trades if t.get("quote_ccy_rate") and float(t["quote_ccy_rate"]) > 0),
            None,
        )
        q_rate = quote_to_account_rate(sym, med_ep, q_explicit)
        min_lot_risk_usd = 0.01 * p75_sl * csize * q_rate
        min_cap = max(250.0, round(min_lot_risk_usd / max(1e-4, risk), -2))
        # Recommended capital supports >= 0.05 lot granularity and comfortable DD headroom
        rec_lot_risk_usd = 0.05 * p75_sl * csize * q_rate
        dd_scale = max(1.0, worst_dd_pct / 15.0)
        rec_cap = max(min_cap * 2.0, round((rec_lot_risk_usd / max(1e-4, risk)) * dd_scale, -2))
        notional_per_1r = (risk * med_ep) / max(1e-9, p75_sl)
        peak_notional_mult = max(1.0, notional_per_1r)

    # Safe leverage = peak notional per open trade * concurrent factor * 3x margin buffer
    raw_safe_lev = max(5.0, peak_notional_mult * 3.0)
    tiers = (10, 20, 30, 50, 100, 200)
    rec_lev = next((t for t in tiers if t >= raw_safe_lev), 200)
    max_safe_lev = min(int(leverage or 100), rec_lev * 2)

    return {
        "tested_deposit_usd": round(float(deposit), 2),
        "tested_leverage": int(leverage),
        "risk_per_trade_pct": round(float(risk) * 100.0, 2),
        "contract_size": csize,
        "minimum_viable_capital_usd": round(float(min_cap), 2),
        "recommended_capital_usd": round(float(rec_cap), 2),
        "recommended_leverage": int(rec_lev),
        "max_safe_leverage": int(max_safe_lev),
        "worst_expected_dd_pct": worst_dd_pct,
        "prop_firm_10pct_dd_compatible": bool(worst_dd_pct > 0 and worst_dd_pct < 10.0) if trades else False,
        "sizing_note": (
            f"Sized for {round(risk*100, 2)}% risk/trade. Recommended capital (${rec_cap:,.0f}) provides >=0.05 lot "
            f"granularity and keeps worst expected DD ({worst_dd_pct:.2f}%) within institutional tolerance."
        ),
    }


def build_firm_report(job_id: str) -> dict | None:
    """Assemble full firm-level backtest report dict for `job_id`, or None if job not found."""
    job = store.get_job(job_id)
    if not job:
        return None
    snap = store.read_snapshot(job_id) or {}
    jdir = store.job_dir(job_id)

    trades = []
    tpath = jdir / "trades.json"
    if tpath.exists():
        try:
            trades = json.loads(tpath.read_text(encoding="utf-8"))
        except Exception:
            trades = []

    trades_nocost = None
    nc_path = jdir / "trades_nocost.json"
    if nc_path.exists():
        try:
            trades_nocost = json.loads(nc_path.read_text(encoding="utf-8"))
        except Exception:
            trades_nocost = None

    oos_trades = None
    oos_path = jdir / "trades_oos.json"
    if oos_path.exists():
        try:
            oos_trades = json.loads(oos_path.read_text(encoding="utf-8"))
        except Exception:
            oos_trades = None

    oos_trades_nocost = None
    oos_nc_path = jdir / "trades_oos_nocost.json"
    if oos_nc_path.exists():
        try:
            oos_trades_nocost = json.loads(oos_nc_path.read_text(encoding="utf-8"))
        except Exception:
            oos_trades_nocost = None

    prov = dict(job.get("provenance") or snap.get("provenance") or {})
    ppath = jdir / "provenance.json"
    if not prov and ppath.exists():
        try:
            prov = json.loads(ppath.read_text(encoding="utf-8"))
        except Exception:
            prov = {}

    opts = job.get("params") or {}
    deposit = float(prov.get("deposit") or opts.get("deposit") or 10_000.0)
    leverage = int(prov.get("leverage") or opts.get("leverage") or 100)
    risk = float((prov.get("settings") or {}).get("risk_per_trade") or S.RISK_PER_TRADE)
    csize = prov.get("contract_size") or opts.get("contract_size")

    phases = snap.get("phases") or {}
    bt_phase = phases.get("backtest") or {}
    bt_metrics = dict(bt_phase.get("metrics") or job.get("summary") or {})
    bt_detail = dict(bt_phase.get("detail") or {})
    mc_phase = phases.get("monte_carlo") or {}
    wfo_phase = phases.get("wfo") or {}
    sens_phase = phases.get("sensitivity") or {}

    # Chronological sorting & equity curve construction
    ordered = sorted(trades, key=lambda t: (int(t.get("x", 0)), int(t.get("t", 0))))
    eq_curve = []
    cum_r = 0.0
    peak_r = 0.0
    eq_usd = deposit
    win_streak = cur_w = lose_streak = cur_l = 0
    exit_outcomes = {}
    for idx, t in enumerate(ordered, start=1):
        r_val = float(t.get("r", 0.0))
        cum_r += r_val
        peak_r = max(peak_r, cum_r, 0.0)
        dd_r = max(0.0, peak_r - cum_r)
        if t.get("pnl_usd") is not None:
            pnl_usd = float(t["pnl_usd"])
            eq_usd = float(t.get("equity_after") or (eq_usd + pnl_usd))
        else:
            pnl_usd = r_val * risk * deposit
            eq_usd = deposit + cum_r * risk * deposit
        if r_val > 0:
            cur_w += 1; cur_l = 0; win_streak = max(win_streak, cur_w)
        elif r_val < 0:
            cur_l += 1; cur_w = 0; lose_streak = max(lose_streak, cur_l)
        out_lbl = str(t.get("o") or "unknown")
        eo = exit_outcomes.setdefault(out_lbl, {"count": 0, "total_r": 0.0})
        eo["count"] += 1
        eo["total_r"] = round(eo["total_r"] + r_val, 4)

        eq_curve.append({
            "trade_no": idx,
            "symbol": t.get("sym") or job.get("symbol"),
            "direction": "LONG" if int(t.get("d", 1)) > 0 else "SHORT",
            "entry_time": _iso_ts(t.get("t")),
            "exit_time": _iso_ts(t.get("x")),
            "entry_price": t.get("ep"),
            "exit_price": t.get("xp"),
            "sl_price": t.get("sl"),
            "sl_dist": t.get("sl_dist"),
            "size_lots": t.get("size"),
            "gross_r": round(float(t.get("rg", r_val)), 4),
            "cost_r": round(float(t.get("c", 0.0)), 4),
            "net_r": round(r_val, 4),
            "pnl_usd": round(pnl_usd, 2),
            "cum_r": round(cum_r, 4),
            "equity_usd": round(eq_usd, 2),
            "drawdown_r": round(dd_r, 4),
            "drawdown_pct": round(dd_r * risk * 100.0, 2),
            "mae_r": t.get("mae_r"),
            "mfe_r": t.get("mfe_r"),
            "bars_held": t.get("bars"),
            "outcome": out_lbl,
        })

    longs = [t for t in ordered if int(t.get("d", 0)) > 0]
    shorts = [t for t in ordered if int(t.get("d", 0)) < 0]
    overall_stats = _side_stats(ordered, risk)
    overall_stats.update({
        "max_dd_r": bt_metrics.get("max_dd_r", round(max((p["drawdown_r"] for p in eq_curve), default=0.0), 3)),
        "max_dd_pct": bt_metrics.get("max_dd_pct", round(max((p["drawdown_pct"] for p in eq_curve), default=0.0), 2)),
        "mtm_max_dd_pct": bt_metrics.get("mtm_max_dd_pct"),
        "sharpe": bt_metrics.get("sharpe"),
        "sortino": bt_metrics.get("sortino"),
        "calmar": bt_metrics.get("calmar"),
        "cagr_pct": bt_metrics.get("cagr_pct"),
        "t_stat": bt_metrics.get("t_stat"),
        "longest_win_streak": win_streak,
        "longest_losing_streak": lose_streak,
        "net_profit_usd": bt_metrics.get("net_profit_usd", round(eq_usd - deposit, 2)),
        "ending_balance_usd": bt_metrics.get("ending_balance_usd", round(eq_usd, 2)),
    })

    suitability = _compute_capital_suitability(
        ordered, deposit, leverage, risk, csize, bt_metrics, mc_phase.get("metrics") or {}
    )

    # Combine IS + optional Holdout/OOS timeline with dual cost comparison
    eq_timeline = bt_detail.get("equity_timeline")
    if not eq_timeline or not eq_timeline.get("points"):
        _io_det = bt_detail.get("is_oos") or {}
        _ho_snap = snap.get("holdout") or {}
        _ho_stat = str(_ho_snap.get("status") or "").upper()
        _oos_src = (
            "holdout" if oos_trades
            else ("chronological_split" if _ho_stat == "HOLDOUT_SKIPPED" else "holdout_untouched")
        )
        _split_ns = _io_det.get("split_ts_ns")
        if _split_ns is None and _io_det.get("holdout_plan") and (_io_det["holdout_plan"] or {}).get("holdout_start"):
            try:
                _split_ns = int(pd.Timestamp(str(_io_det["holdout_plan"]["holdout_start"]), tz="UTC").as_unit("ns").value)
            except Exception:
                _split_ns = None
        eq_timeline = build_equity_timeline(
            ordered,
            trades_nocost,
            oos_trades_cost=oos_trades,
            oos_trades_nocost=oos_trades_nocost,
            deposit=deposit,
            risk=risk,
            split_ts_ns=_split_ns,
            oos_source=_oos_src,
            oos_reason=_ho_snap.get("reason"),
            is_pct=float(_io_det.get("is_pct") or opts.get("is_pct") or 70.0),
        )

    return {
        "report_version": "1.1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "job_id": job_id,
            "strategy_ref": job.get("strategy_ref"),
            "strategy_name": job.get("strategy_name"),
            "symbol": job.get("symbol"),
            "timeframe": prov.get("timeframe") or opts.get("timeframe") or "15m",
            "days": job.get("days"),
            "status": job.get("status"),
            "verdict": job.get("verdict"),
            "verdict_detail": snap.get("verdict_detail"),
            "created_at": job.get("created_at"),
            "finished_at": job.get("finished_at"),
            "live_parity": prov.get("live_parity", bt_metrics.get("live_parity")),
            "deployable": prov.get("deployable", False),
            "friction_profile": prov.get("friction_profile", opts.get("friction_profile") or "zero"),
            "code_hash": prov.get("code_hash"),
            "data_hash": prov.get("data_hash"),
        },
        "capital_and_leverage_suitability": suitability,
        "trade_breakdown": {
            "overall": overall_stats,
            "longs": _side_stats(longs, risk),
            "shorts": _side_stats(shorts, risk),
            "exit_outcomes": exit_outcomes,
            "yearly_breakdown": bt_metrics.get("yearly_breakdown") or {},
        },
        "is_oos": bt_detail.get("is_oos") or {},
        "holdout": snap.get("holdout") or {},
        "backtest": {
            "status": bt_phase.get("status"),
            "checks": bt_phase.get("checks") or [],
            "metrics": bt_metrics,
            "skipped": bt_detail.get("skipped") or {},
        },
        "monte_carlo": {
            "status": mc_phase.get("status"),
            "checks": mc_phase.get("checks") or [],
            "metrics": mc_phase.get("metrics") or {},
        },
        "wfo": {
            "status": wfo_phase.get("status"),
            "checks": wfo_phase.get("checks") or [],
            "metrics": wfo_phase.get("metrics") or {},
            "windows": (wfo_phase.get("detail") or {}).get("windows") or [],
        },
        "sensitivity": {
            "status": sens_phase.get("status"),
            "checks": sens_phase.get("checks") or [],
            "metrics": sens_phase.get("metrics") or {},
            "params": (sens_phase.get("detail") or {}).get("params") or [],
            "regimes": (sens_phase.get("detail") or {}).get("regimes") or [],
            "heatmap": (sens_phase.get("detail") or {}).get("heatmap"),
            "multiple_testing": (sens_phase.get("detail") or {}).get("multiple_testing") or {},
            "price_path": (sens_phase.get("detail") or {}).get("price_path") or {},
        },
        "robustness_scorecard": (sens_phase.get("detail") or {}).get("scorecard") or (sens_phase.get("metrics") or {}).get("scorecard") or {},
        "equity_timeline": eq_timeline,
        "equity_curve": eq_curve,
    }


def render_markdown_report(report: dict) -> str:
    """Render a structured Markdown tear sheet (Notion / GitHub compatible)."""
    meta = report.get("metadata") or {}
    tb = report.get("trade_breakdown") or {}
    ov = tb.get("overall") or {}
    lg = tb.get("longs") or {}
    sh = tb.get("shorts") or {}
    sc = report.get("robustness_scorecard") or {}
    mc = report.get("monte_carlo") or {}
    mcm = mc.get("metrics") or {}
    perm = mcm.get("permutation") or {}
    cs = mcm.get("cost_stress_curve") or {}
    sz = mcm.get("sizing_compare") or {}
    wfo = report.get("wfo") or {}
    wfm = wfo.get("metrics") or {}
    sens = report.get("sensitivity") or {}
    mt = sens.get("multiple_testing") or {}
    pp = sens.get("price_path") or {}
    dsr = mt.get("dsr") or {}
    pbo = mt.get("pbo") or {}

    lines = [
        f"# CRAVE Robustness Report — {meta.get('strategy_name')} ({meta.get('symbol')})",
        f"- **Job:** `{meta.get('job_id')}` | **TF:** `{meta.get('timeframe')}` | **Verdict:** **{meta.get('verdict')}** | **Friction:** `{meta.get('friction_profile')}`",
    ]
    if sc.get("total") is not None:
        lines.append(f"- **Robustness Score:** **{sc['total']:.1f}/100 — {sc.get('grade', '')}**")
    lines += [
        f"- **Summary:** {ov.get('trades', 0)} trades | Net `{ov.get('return_pct', 0):+.2f}%` (`{ov.get('total_r', 0):+.2f}R`) | PF `{ov.get('profit_factor', 0)}` | Max DD `{ov.get('max_dd_pct', 0)}%` | Sharpe `{ov.get('sharpe')}`",
        f"- **Statistical Rigor:** Perm p = `{perm.get('p_value', '–')}` | DSR = `{dsr.get('dsr', '–')}` (trials=`{dsr.get('n_trials', '–')}`) | CSCV PBO = `{pbo.get('pbo', '–')}` | Breakeven Cost = `{cs.get('breakeven_cost_multiple', '–')}x`",
        "",
    ]
    if sc.get("components"):
        lines += ["## Robustness Scorecard", "| Component | Score | Weight (%) | Points |", "|---|---:|---:|---:|"]
        for k, v in sc["components"].items():
            lines.append(f"| {k} | {v.get('score', 0):.2f} | {v.get('weight', 0):.1f} | {v.get('points', 0):.1f} |")
        lines.append("")

    lines += ["## Trade Breakdown", "| Segment | Trades | Win Rate | Total R | Expectancy | PF | Return % |", "|---|---:|---:|---:|---:|---:|---:|"]
    for label, row in (("Overall", ov), ("Longs", lg), ("Shorts", sh)):
        lines.append(
            f"| {label} | {row.get('trades', 0)} | {row.get('win_rate_pct', 0)}% | "
            f"{row.get('total_r', 0):+.2f}R | {row.get('expectancy_r', 0):+.3f}R | {row.get('profit_factor', 0)} | {row.get('return_pct', 0):+.2f}% |"
        )
    lines.append("")

    if cs.get("rows"):
        lines += ["## Cost Stress Curve", "| Multiplier | Expectancy (R) | Total (R) | PF | Max DD % |", "|---|---:|---:|---:|---:|"]
        for k, v in cs["rows"].items():
            lines.append(f"| {k} | {v.get('expectancy_r')} | {v.get('total_r')} | {v.get('profit_factor')} | {v.get('max_dd_pct')}% |")
        lines.append("")

    if sz:
        lines += ["## Position Sizing Comparison (Block MC)", "| Method | Median Mult | P5 Mult | Worst-5% DD % | Ruin Prob |", "|---|---:|---:|---:|---:|"]
        for k, v in sz.items():
            lines.append(f"| {k} | {v.get('median_mult')}x | {v.get('p5_mult')}x | {v.get('worst5_dd_pct')}% | {round(float(v.get('ruin_prob', 0)) * 100, 2)}% |")
        lines.append("")

    if pp and not pp.get("skipped") and pp.get("n_paths"):
        lines += [
            "## Price-Path Null Benchmark",
            f"- Real Expectancy: `{pp.get('real_expectancy_r')}R` vs Block-Resampled Median: `{pp.get('synth_median_r')}R` (P95: `{pp.get('synth_p95_r')}R`) — beats **{round(float(pp.get('real_percentile', 0)) * 100, 1)}%** of synthetic paths (`n={pp.get('n_paths')}`).",
            "",
        ]

    if wfo.get("windows"):
        lines += [f"## Walk-Forward Folds (WFE={wfm.get('wfe', '–')}, Stability={wfm.get('param_stability', '–')})", "| # | OOS Window | IS Exp (R) | OOS Exp (R) | Trades |", "|---:|---|---:|---:|---:|"]
        for w in wfo["windows"]:
            lines.append(f"| {w.get('window')} | {w.get('oos_start')} → {w.get('oos_end')} | {w.get('is_exp')} | {w.get('oos_exp')} | {w.get('oos_trades')} |")
    return "\n".join(lines)


def render_workbench_payload(report: dict) -> dict:
    """Adapt a CRAVE firm report into the compact JSON workbench export schema."""
    meta = report.get("metadata") or {}
    tb = (report.get("trade_breakdown") or {}).get("overall") or {}
    wfo = report.get("wfo") or {}
    wfm = wfo.get("metrics") or {}
    mc = report.get("monte_carlo") or {}
    mcm = mc.get("metrics") or {}
    sens = report.get("sensitivity") or {}
    mt = sens.get("multiple_testing") or {}
    pp = sens.get("price_path") or {}
    sc = report.get("robustness_scorecard") or {}
    cap = report.get("capital_and_leverage_suitability") or {}
    risk = float(cap.get("risk_per_trade_pct") or 1.0) / 100.0
    trades = report.get("equity_curve") or []

    folds_out = []
    for w in wfo.get("windows") or []:
        is_exp = float(w.get("is_exp") or 0.0)
        oos_exp = float(w.get("oos_exp") or 0.0)
        folds_out.append({
            "fold": w.get("window"),
            "is_start": w.get("is_start"),
            "is_end": w.get("oos_start"),
            "oos_start": w.get("oos_start"),
            "oos_end": w.get("oos_end"),
            "params": w.get("chosen") or {},
            "oos_trades": w.get("oos_trades") or 0,
            "oos_return": oos_exp * risk * max(1, int(w.get("oos_trades") or 0)),
            "is_return": is_exp * risk * max(1, int(w.get("is_trades") or 0)),
            "wfe": round(oos_exp / is_exp, 3) if is_exp > 0 else None,
        })
    oos_rets = [f["oos_return"] for f in folds_out if f["oos_trades"] > 0]
    hm = sens.get("heatmap") or {}
    nudge_out = None
    if hm.get("ok") and hm.get("grid"):
        raw_grid = hm["grid"]
        base_r = float((hm.get("baseline") or {}).get("expectancy_r") or 0.0)
        flat = [v for row in raw_grid for v in row if v is not None]
        robust_sc = sum(1 for v in flat if base_r > 0 and v >= 0.5 * base_r and v > 0) / max(1, len(flat))
        nudge_out = {
            "center": {hm.get("param1", "p1"): (hm.get("baseline") or {}).get("p1"),
                       hm.get("param2", "p2"): (hm.get("baseline") or {}).get("p2")},
            "axes": [hm.get("param1", "p1"), hm.get("param2", "p2")],
            "row_labels": hm.get("labels1") or [],
            "col_labels": hm.get("labels2") or [],
            "factors": [-0.2, -0.1, 0.0, 0.1, 0.2][:len(raw_grid)],
            "base_return": base_r * risk,
            "returns": [[(v * risk if v is not None else None) for v in row] for row in raw_grid],
            "robust_score": robust_sc,
            "verdict": "ROBUST plateau" if robust_sc >= 0.7 else ("FRAGILE" if robust_sc >= 0.4 else "SPIKE"),
        }

    cs_raw = mcm.get("cost_stress_curve") or {}
    cs_out = None
    if cs_raw.get("rows"):
        cs_out = {
            "breakeven_cost_multiple": cs_raw.get("breakeven_cost_multiple"),
            "rows": {
                k: {"total": float(v.get("total_r") or 0.0) * risk, "max_dd": -abs(float(v.get("max_dd_pct") or 0.0)) / 100.0}
                for k, v in cs_raw["rows"].items()
            },
        }
    sz_raw = mcm.get("sizing_compare") or {}
    sz_out = {
        k: {
            "median_final": v.get("median_mult", 1.0),
            "p5_final": v.get("p5_mult", 1.0),
            "worst5_dd": -abs(float(v.get("worst5_dd_pct") or 0.0)) / 100.0,
            "ruin": v.get("ruin_prob", 0.0),
        }
        for k, v in sz_raw.items()
    } if sz_raw else None

    return {
        "config": {"strategy": meta.get("strategy_name") or meta.get("strategy_ref"), "symbol": meta.get("symbol"), "timeframe": meta.get("timeframe")},
        "folds": folds_out,
        "oos_metrics": {
            "n": tb.get("trades", 0),
            "total": float(tb.get("return_pct") or 0.0) / 100.0,
            "max_dd": -abs(float(tb.get("max_dd_pct") or 0.0)) / 100.0,
            "sharpe": tb.get("sharpe"),
            "win": float(tb.get("win_rate_pct") or 0.0) / 100.0,
        },
        "buy_hold_return": 0.0,
        "overall_wfe": wfm.get("wfe"),
        "pct_profitable_folds": (sum(1 for x in oos_rets if x > 0) / len(oos_rets)) if oos_rets else 0.0,
        "stitched_trades": [
            {"entry_time": t.get("entry_time"), "exit_time": t.get("exit_time"),
             "pnl_pct": float(t.get("net_r") or 0.0) * risk, "mae_pct": float(t.get("mae_r") or 0.0) * risk}
            for t in trades
        ],
        "nudge": nudge_out,
        "permutation": mcm.get("permutation"),
        "convergence": mcm.get("convergence"),
        "cost_stress": cs_out,
        "price_path": (
            {"real_return": float(pp.get("real_expectancy_r") or 0.0),
             "synth_median": float(pp.get("synth_median_r") or 0.0),
             "synth_p95": float(pp.get("synth_p95_r") or 0.0),
             "real_percentile": float(pp.get("real_percentile") or 0.0)}
            if pp and not pp.get("skipped") and pp.get("n_paths") else None
        ),
        "sizing": sz_out,
        "deflated_sharpe": mt.get("dsr"),
        "pbo": mt.get("pbo"),
        "scorecard": sc if sc.get("components") else None,
    }


def render_trades_csv(report: dict) -> str:
    """Render trade ledger + equity curve as CSV."""
    buf = io.StringIO()
    cols = [
        "trade_no", "symbol", "direction", "entry_time", "exit_time",
        "entry_price", "exit_price", "sl_price", "sl_dist", "size_lots",
        "gross_r", "cost_r", "net_r", "pnl_usd", "cum_r", "equity_usd",
        "drawdown_r", "drawdown_pct", "mae_r", "mfe_r", "bars_held", "outcome",
    ]
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for row in report.get("equity_curve") or []:
        w.writerow({k: row.get(k, "") for k in cols})
    return buf.getvalue()


def _svg_equity_chart(eq_curve: list[dict], eq_timeline: dict | None = None) -> str:
    tl = eq_timeline or {}
    pts_tl = tl.get("points") or []
    if len(pts_tl) >= 2:
        W, H, PL, PR, PT, PB = 920, 290, 72, 20, 24, 34
        net_y = [float(p.get("net_usd", 0.0)) for p in pts_tl]
        nc_y = [float(p.get("nocost_usd", p.get("net_usd", 0.0))) for p in pts_tl]
        dep = float(tl.get("deposit") or net_y[0] or 10000.0)
        mn = min(dep, min(net_y), min(nc_y))
        mx = max(dep + 1.0, max(net_y), max(nc_y))
        pad = max(1.0, (mx - mn) * 0.06)
        mn -= pad; mx += pad
        X = lambda i: PL + (W - PL - PR) * i / (len(pts_tl) - 1)
        Y = lambda v: H - PB - (H - PT - PB) * (v - mn) / ((mx - mn) or 1.0)
        net_pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(net_y))
        nc_pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(nc_y))
        dep_y = Y(dep)
        net_col = "#059669" if net_y[-1] >= dep else "#dc2626"
        nc_col = "#0284c7"

        split_idx = tl.get("split_idx")
        oos_svg = ""
        if split_idx is not None and 0 < int(split_idx) < len(pts_tl):
            sx = X(int(split_idx))
            oos_lbl = "Holdout OOS" if tl.get("oos_source") == "holdout" else "OOS"
            oos_svg = (
                f'<rect x="{sx:.1f}" y="{PT}" width="{max(0, W-PR-sx):.1f}" height="{H-PT-PB}" fill="rgba(245,158,11,0.08)"/>'
                f'<line x1="{sx:.1f}" y1="{PT}" x2="{sx:.1f}" y2="{H-PB}" stroke="#d97706" stroke-width="1.6" stroke-dasharray="5 4"/>'
                f'<text x="{sx+6:.1f}" y="{PT+13}" font-size="11" font-weight="700" fill="#b45309">IS | {_html.escape(oos_lbl)} &rarr;</text>'
            )

        y_ticks = [mn + (mx - mn) * f for f in (0.0, 0.25, 0.5, 0.75, 1.0)]
        grid = "".join(
            f'<line x1="{PL}" y1="{Y(yv):.1f}" x2="{W-PR}" y2="{Y(yv):.1f}" stroke="#e2e8f0" stroke-width="1"/>'
            f'<text x="{PL-8}" y="{Y(yv)+4:.1f}" text-anchor="end" font-size="10.5" fill="#64748b">${yv:,.0f}</text>'
            for yv in y_ticks
        )
        t_first = _html.escape(str(pts_tl[0].get("t_short") or ""))
        t_last = _html.escape(str(pts_tl[-1].get("t_short") or ""))
        drag_usd = float(tl.get("cost_drag_usd") or (nc_y[-1] - net_y[-1]))
        return (
            f'<div class="chart-legend">'
            f'<span><i style="background:{net_col}"></i> With Costs (Net): <b>${net_y[-1]:,.2f}</b> ({float(tl.get("final_net_r") or 0):+.2f}R)</span>'
            f'<span><i style="background:{nc_col};border-style:dashed"></i> Without Costs (Gross): <b>${nc_y[-1]:,.2f}</b> ({float(tl.get("final_nocost_r") or 0):+.2f}R)</span>'
            f'<span>Cost Drag: <b style="color:#b45309">-${abs(drag_usd):,.2f}</b></span>'
            f'</div>'
            f'<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;max-height:310px;border:1px solid #cbd5e1;border-radius:10px;background:#ffffff">'
            f'{grid}{oos_svg}'
            f'<line x1="{PL}" y1="{dep_y:.1f}" x2="{W-PR}" y2="{dep_y:.1f}" stroke="#94a3b8" stroke-dasharray="3 4"/>'
            f'<polyline fill="none" stroke="{nc_col}" stroke-width="1.9" stroke-dasharray="6 4" points="{nc_pts}"/>'
            f'<polyline fill="none" stroke="{net_col}" stroke-width="2.6" points="{net_pts}"/>'
            f'<text x="{PL}" y="{H-10}" font-size="10.5" fill="#64748b">{t_first}</text>'
            f'<text x="{W-PR}" y="{H-10}" text-anchor="end" font-size="10.5" fill="#64748b">{t_last}</text>'
            f'</svg>'
        )
    if len(eq_curve) < 2:
        return '<div class="empty-box">No executed trades recorded for an equity curve on this run. Check Verdict / Error Banner above for details.</div>'
    W, H, PL, PR, PT, PB = 760, 210, 56, 16, 16, 24
    ys = [0.0] + [float(p["cum_r"]) for p in eq_curve]
    mn, mx = min(0.0, min(ys)), max(0.01, max(ys))
    X = lambda i: PL + (W - PL - PR) * i / (len(ys) - 1)
    Y = lambda v: H - PB - (H - PT - PB) * (v - mn) / ((mx - mn) or 1.0)
    pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(ys))
    color = "#059669" if ys[-1] >= 0 else "#dc2626"
    zero_y = Y(0.0)
    return (
        f'<svg viewBox="0 0 {W} {H}" style="width:100%;max-width:860px;height:210px;border:1px solid #cbd5e1;border-radius:8px;background:#fff">'
        f'<line x1="{PL}" y1="{zero_y:.1f}" x2="{W-PR}" y2="{zero_y:.1f}" stroke="#cbd5e1" stroke-dasharray="4 4"/>'
        f'<text x="{PL-6}" y="{Y(mx)+4:.1f}" text-anchor="end" font-size="11" fill="#475569">+{mx:.1f}R</text>'
        f'<text x="{PL-6}" y="{zero_y+4:.1f}" text-anchor="end" font-size="11" fill="#475569">0R</text>'
        f'<text x="{PL-6}" y="{Y(mn)+4:.1f}" text-anchor="end" font-size="11" fill="#475569">{mn:.1f}R</text>'
        f'<polyline fill="none" stroke="{color}" stroke-width="2.2" points="{pts}"/></svg>'
    )


def _svg_mc_hist(dd_hist: dict | None, ruin_pct: float = 10.0) -> str:
    h = dd_hist or {}
    cnt = h.get("block_counts") or []
    icnt = h.get("iid_counts") or []
    edges = h.get("edges_pct") or []
    if not cnt or not edges:
        return ""
    W, H, PL, PR, PT, PB = 880, 175, 44, 16, 16, 26
    mx = max(1, *(cnt + icnt))
    bw = (W - PL - PR) / max(1, len(cnt))
    bars = []
    for i, v in enumerate(cnt):
        x = PL + i * bw
        bh = ((H - PT - PB) * v) / mx
        if i < len(icnt) and icnt[i]:
            ibh = ((H - PT - PB) * icnt[i]) / mx
            bars.append(f'<rect x="{x+1:.1f}" y="{H-PB-ibh:.1f}" width="{max(2, bw*0.42):.1f}" height="{ibh:.1f}" fill="#3b82f6" opacity="0.65" rx="2"/>')
        bars.append(f'<rect x="{x+bw*0.46:.1f}" y="{H-PB-bh:.1f}" width="{max(2, bw*0.44):.1f}" height="{bh:.1f}" fill="#f59e0b" opacity="0.85" rx="2"/>')
    max_edge = float(edges[-1] or 1.0)
    ruin_x = PL + (W - PL - PR) * min(1.0, float(ruin_pct) / max(1e-6, max_edge))
    return (
        f'<div class="chart-legend"><span><i style="background:#3b82f6"></i> IID Resampled DD</span>'
        f'<span><i style="background:#f59e0b"></i> Block-Clustered DD</span>'
        f'<span>Max X: {max_edge:.1f}% · Limit: {ruin_pct:.1f}%</span></div>'
        f'<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;max-height:190px;border:1px solid #cbd5e1;border-radius:10px;background:#ffffff">'
        f'{"".join(bars)}'
        f'<line x1="{ruin_x:.1f}" y1="{PT}" x2="{ruin_x:.1f}" y2="{H-PB}" stroke="#dc2626" stroke-width="1.5" stroke-dasharray="4 3"/>'
        f'<text x="{ruin_x+4:.1f}" y="{PT+11}" font-size="10" font-weight="700" fill="#dc2626">Limit {ruin_pct:.0f}%</text>'
        f'<text x="{PL}" y="{H-8}" font-size="10" fill="#64748b">0%</text>'
        f'<text x="{W-PR}" y="{H-8}" text-anchor="end" font-size="10" fill="#64748b">{max_edge:.1f}% DD</text></svg>'
    )


def render_firm_html(report: dict) -> str:
    """Render an institutional, print-ready HTML Tear Sheet."""
    e = lambda v: _html.escape("" if v is None else str(v))
    meta = report["metadata"]
    tb = report["trade_breakdown"]
    ov, lg, sh = tb["overall"], tb["longs"], tb["shorts"]
    cap = report["capital_and_leverage_suitability"]
    io = report.get("is_oos") or {}
    ho = report.get("holdout") or {}
    im, om = io.get("is_metrics") or {}, (ho.get("metrics") or io.get("oos_metrics") or {})
    ho_audit = ho.get("audit") or io.get("holdout_audit")
    mc = report.get("monte_carlo") or {}
    mcm = mc.get("metrics") or {}
    wfo = report.get("wfo") or {}
    wfom = wfo.get("metrics") or {}
    sens = report.get("sensitivity") or {}
    mt = sens.get("multiple_testing") or {}
    sc = report.get("robustness_scorecard") or {}
    perm = mcm.get("permutation") or {}
    cs = mcm.get("cost_stress_curve") or {}
    pp = sens.get("price_path") or {}
    eq_tl = report.get("equity_timeline") or {}

    verdict = str(meta.get("verdict") or meta.get("status") or "PENDING")
    v_cls = "ok" if verdict == "ROBUST" or verdict == "MT5_NATIVE_PASS" else ("bad" if verdict in ("NEGATIVE", "ERROR", "NO_DATA", "LOOKAHEAD_DETECTED") or verdict.startswith("FAILED") else "mid")
    sc_bars = ""
    if sc.get("components"):
        sc_bars = '<div class="sc-grid">' + "".join(
            f'<div class="sc-row"><span>{e(k)} ({float(v.get("weight", 0)):.0f}%)</span>'
            f'<div class="bar"><i style="width:{round(max(0.0, min(1.0, float(v.get("score", 0)))) * 100)}%"></i></div>'
            f'<b>{float(v.get("points", 0)):.1f}</b></div>'
            for k, v in sc["components"].items()
        ) + "</div>"

    wfo_rows = "".join(
        f"<tr><td>{e(w.get('window'))}</td><td>{e(w.get('is_start'))}</td><td>{e(w.get('oos_start'))} &rarr; {e(w.get('oos_end'))}</td>"
        f"<td>{e(w.get('is_exp'))}</td><td>{e(w.get('oos_exp'))}</td><td>{e(w.get('oos_trades'))}</td></tr>"
        for w in (wfo.get("windows") or [])
    )
    ledger_rows = "".join(
        f"<tr><td>{e(r['trade_no'])}</td><td>{e(r['direction'])}</td><td>{e(r['entry_time'])}</td><td>{e(r['exit_time'])}</td>"
        f"<td>{e(r['entry_price'])}</td><td>{e(r['exit_price'])}</td><td>{e(r['size_lots'])}</td>"
        f"<td>{e(r['net_r'])}</td><td>{e(r['pnl_usd'])}</td><td>{e(r['equity_usd'])}</td><td>{e(r['outcome'])}</td></tr>"
        for r in (report.get("equity_curve") or [])[:500]
    )
    diag_banner = ""
    if meta.get("verdict_detail"):
        diag_banner = f'<div class="verdict {v_cls}"><b>{e(verdict)}</b> &mdash; {e(meta.get("verdict_detail"))}</div>'
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CRAVE Quant Tear Sheet — {e(meta['strategy_name'])} ({e(meta['job_id'])})</title>
<style>
  *{{box-sizing:border-box}}
  body{{font-family:-apple-system,BlinkMacSystemFont,'Inter','Segoe UI',Roboto,sans-serif;margin:0;padding:28px 20px;color:#0f172a;background:#f1f5f9;line-height:1.5}}
  .wrap{{max-width:1100px;margin:0 auto;background:#fff;border:1px solid #cbd5e1;border-radius:14px;padding:28px 30px;box-shadow:0 12px 32px -12px rgba(15,23,42,.12)}}
  h1{{font-size:22px;margin:0 0 6px;letter-spacing:-.02em}} h2{{font-size:13px;margin:24px 0 10px;border-bottom:1px solid #e2e8f0;padding-bottom:6px;text-transform:uppercase;letter-spacing:.06em;color:#334155}}
  .meta{{font-size:12px;color:#475569;margin-bottom:14px}}
  .verdict{{padding:10px 14px;border-radius:8px;font-size:12.5px;margin-bottom:14px;border:1px solid #cbd5e1;background:#f8fafc}}
  .verdict.ok{{background:#ecfdf5;border-color:#6ee7b7;color:#065f46}}
  .verdict.bad{{background:#fef2f2;border-color:#fca5a5;color:#991b1b}}
  .verdict.mid{{background:#fffbeb;border-color:#fcd34d;color:#92400e}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin:12px 0}}
  .card{{background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:11px 13px}}
  .card .k{{font-size:10.5px;font-weight:700;color:#64748b;text-transform:uppercase;letter-spacing:.04em}}
  .card .v{{font-size:17px;font-weight:700;margin-top:3px;font-variant-numeric:tabular-nums}}
  .chart-legend{{display:flex;flex-wrap:wrap;gap:16px;font-size:12px;color:#334155;margin-bottom:8px;align-items:center}}
  .chart-legend span{{display:inline-flex;align-items:center;gap:6px}}
  .chart-legend i{{display:inline-block;width:16px;height:3px;border-radius:2px}}
  .empty-box{{padding:16px;border:1px dashed #cbd5e1;border-radius:8px;background:#f8fafc;color:#475569;font-size:12.5px}}
  .sc-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:8px;margin:10px 0}}
  .sc-row{{display:flex;align-items:center;gap:8px;font-size:12px;padding:6px 10px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px}}
  .sc-row span{{min-width:120px;color:#334155}}
  .sc-row .bar{{flex:1;height:6px;background:#e2e8f0;border-radius:99px;overflow:hidden}}
  .sc-row .bar i{{display:block;height:100%;background:linear-gradient(90deg,#2563eb,#059669)}}
  table{{width:100%;border-collapse:collapse;background:#fff;font-size:12px;margin-top:8px}}
  th,td{{border:1px solid #e2e8f0;padding:6px 8px;text-align:right}} th:first-child,td:first-child{{text-align:left}}
  th{{background:#f1f5f9;font-weight:700;color:#334155;font-size:11px;text-transform:uppercase;letter-spacing:.03em}}
  .badge{{display:inline-block;padding:2px 8px;border-radius:99px;font-weight:700;font-size:11px;background:#e2e8f0}}
  @media print{{body{{background:#fff;padding:0}} .wrap{{border:none;box-shadow:none;padding:8px}}}}
</style></head><body><div class="wrap">
<h1>CRAVE Quantitative Strategy Tear Sheet — {e(meta['strategy_name'])}</h1>
<div class="meta">Job: <b>{e(meta['job_id'])}</b> | Symbol: <b>{e(meta['symbol'])}</b> | TF: <b>{e(meta['timeframe'])}</b> |
Verdict: <span class="badge">{e(verdict)}</span> | Friction: <b>{e(meta['friction_profile'])}</b> |
Live Parity: <b>{e(meta['live_parity'])}</b> | Generated: {e(report['generated_at'])}</div>
{diag_banner}
<div class="grid">
  <div class="card"><div class="k">Total Trades</div><div class="v">{e(ov['trades'])}</div></div>
  <div class="card"><div class="k">Net Return (With Costs)</div><div class="v">{e(ov['return_pct'])}% (${e(ov['net_profit_usd'])})</div></div>
  <div class="card"><div class="k">Profit Factor</div><div class="v">{e(ov['profit_factor'])}</div></div>
  <div class="card"><div class="k">Max Drawdown</div><div class="v">{e(ov['max_dd_pct'])}% (MTM: {e(ov['mtm_max_dd_pct'])}%)</div></div>
  <div class="card"><div class="k">Expectancy / Sharpe</div><div class="v">{e(ov['expectancy_r'])}R / {e(ov['sharpe'])}</div></div>
  <div class="card"><div class="k">Suitable Capital / Lev</div><div class="v">${e(cap['recommended_capital_usd'])} @ 1:{e(cap['recommended_leverage'])}</div></div>
</div>

<h2>1. Dual Equity Curve (With Costs vs Without Costs &amp; IS/OOS Split)</h2>
{_svg_equity_chart(report.get('equity_curve') or [], eq_tl)}

<h2>2. Trade Breakdown (Overall / Longs / Shorts)</h2>
<table><thead><tr><th>Category</th><th>Trades</th><th>Winning</th><th>Losing</th><th>Win Rate</th><th>Total R</th><th>Expectancy</th><th>Profit Factor</th><th>Avg Win</th><th>Avg Loss</th><th>Return %</th></tr></thead><tbody>
<tr><td><b>Overall</b></td><td>{e(ov['trades'])}</td><td>{e(ov['wins'])}</td><td>{e(ov['losses'])}</td><td>{e(ov['win_rate_pct'])}%</td><td>{e(ov['total_r'])}R</td><td>{e(ov['expectancy_r'])}R</td><td>{e(ov['profit_factor'])}</td><td>{e(ov['avg_win_r'])}R</td><td>{e(ov['avg_loss_r'])}R</td><td>{e(ov['return_pct'])}%</td></tr>
<tr><td><b>Longs</b></td><td>{e(lg['trades'])}</td><td>{e(lg['wins'])}</td><td>{e(lg['losses'])}</td><td>{e(lg['win_rate_pct'])}%</td><td>{e(lg['total_r'])}R</td><td>{e(lg['expectancy_r'])}R</td><td>{e(lg['profit_factor'])}</td><td>{e(lg['avg_win_r'])}R</td><td>{e(lg['avg_loss_r'])}R</td><td>{e(lg['return_pct'])}%</td></tr>
<tr><td><b>Shorts</b></td><td>{e(sh['trades'])}</td><td>{e(sh['wins'])}</td><td>{e(sh['losses'])}</td><td>{e(sh['win_rate_pct'])}%</td><td>{e(sh['total_r'])}R</td><td>{e(sh['expectancy_r'])}R</td><td>{e(sh['profit_factor'])}</td><td>{e(sh['avg_win_r'])}R</td><td>{e(sh['avg_loss_r'])}R</td><td>{e(sh['return_pct'])}%</td></tr>
</tbody></table>

<h2>3. Capital &amp; Leverage Suitability</h2>
<table><tbody>
<tr><td>Tested Deposit / Leverage</td><td>${e(cap['tested_deposit_usd'])} / 1:{e(cap['tested_leverage'])}</td><td>Minimum Viable Capital</td><td>${e(cap['minimum_viable_capital_usd'])}</td></tr>
<tr><td>Recommended Capital</td><td><b>${e(cap['recommended_capital_usd'])}</b></td><td>Recommended / Max Safe Leverage</td><td><b>1:{e(cap['recommended_leverage'])}</b> (max 1:{e(cap['max_safe_leverage'])})</td></tr>
<tr><td>Worst Expected DD (Hist / MC95)</td><td>{e(cap['worst_expected_dd_pct'])}%</td><td>Prop-Firm 10% DD Compatible</td><td>{e(cap['prop_firm_10pct_dd_compatible'])}</td></tr>
</tbody></table>
<p class="meta">{e(cap['sizing_note'])}</p>

<h2>4. In-Sample vs Out-of-Sample Split</h2>
<table><thead><tr><th>Split</th><th>Trades</th><th>Expectancy R</th><th>Profit Factor</th><th>Win Rate</th><th>Return %</th><th>Max DD %</th></tr></thead><tbody>
<tr><td>In-Sample ({e(io.get('is_pct', 70))}%)</td><td>{e(im.get('trades'))}</td><td>{e(im.get('expectancy_r'))}</td><td>{e(im.get('profit_factor'))}</td><td>{e(im.get('win_rate'))}%</td><td>{e(im.get('return_pct'))}%</td><td>{e(im.get('max_dd_pct'))}%</td></tr>
<tr><td>Out-of-Sample</td><td>{e(om.get('trades'))}</td><td>{e(om.get('expectancy_r'))}</td><td>{e(om.get('profit_factor'))}</td><td>{e(om.get('win_rate'))}%</td><td>{e(om.get('return_pct'))}%</td><td>{e(om.get('max_dd_pct'))}%</td></tr>
</tbody></table>
<p class="meta">WFE (OOS/IS): <b>{e(wfom.get('wfe') if wfom.get('wfe') is not None else io.get('wfe'))}</b> | Holdout Status: <b>{e(ho.get('status') or '–')}</b> | Holdout Audit: {e(ho_audit)}</p>

<h2>5. Monte Carlo, WFO &amp; Robustness Scorecard</h2>
<div class="grid">
  <div class="card"><div class="k">Monte Carlo</div><div class="v">{e(mc.get('status'))}</div><div class="meta">IID P(&le;0): {e((mcm.get('iid') or {}).get('p_expectancy_le_0'))} | DD95: {e((mcm.get('iid') or {}).get('dd_p95'))}%</div></div>
  <div class="card"><div class="k">Walk-Forward (WFO)</div><div class="v">{e(wfo.get('status'))}</div><div class="meta">WFE: {e(wfom.get('wfe'))} | Windows: {e(wfom.get('windows'))}</div></div>
  <div class="card"><div class="k">Sensitivity</div><div class="v">{e(sens.get('status'))}</div><div class="meta">Classes: {e((sens.get('metrics') or {}).get('class_counts'))}</div></div>
  <div class="card"><div class="k">DSR / CSCV PBO</div><div class="v">{e((mt.get('dsr') or {}).get('dsr'))} / {e((mt.get('pbo') or {}).get('pbo'))}</div><div class="meta">Trials: {e((mt.get('dsr') or {}).get('n_trials'))}</div></div>
  <div class="card"><div class="k">Robustness Score</div><div class="v">{e(sc.get('total', '–'))}/100</div><div class="meta">{e(sc.get('grade', ''))} · Perm p={e(perm.get('p_value', '–'))}</div></div>
  <div class="card"><div class="k">Cost Break-Even / Price-Path</div><div class="v">{e(cs.get('breakeven_cost_multiple', '–'))}x</div><div class="meta">{f"Beats {round(float(pp.get('real_percentile', 0))*100, 1)}% null paths" if (pp and not pp.get('skipped') and pp.get('n_paths')) else 'Price-path N/A'}</div></div>
</div>
{sc_bars}
{_svg_mc_hist(mcm.get('dd_hist'))}
{f"<table><thead><tr><th>Window</th><th>IS Start</th><th>OOS Window</th><th>IS Exp R</th><th>OOS Exp R</th><th>OOS Trades</th></tr></thead><tbody>{wfo_rows}</tbody></table>" if wfo_rows else ""}

<h2>6. Trade Ledger (up to 500 trades; full list in CSV/JSON)</h2>
{f'<table><thead><tr><th>#</th><th>Side</th><th>Entry Time</th><th>Exit Time</th><th>Entry</th><th>Exit</th><th>Lots</th><th>Net R</th><th>PnL $</th><th>Equity $</th><th>Outcome</th></tr></thead><tbody>{ledger_rows}</tbody></table>' if ledger_rows else '<div class="empty-box">No closed trades recorded in ledger.</div>'}
</div></body></html>"""
