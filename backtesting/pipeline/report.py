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


def _iso_ts(val) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)) and val > 1e15:
        return pd.Timestamp(int(val), tz="UTC").strftime("%Y-%m-%d %H:%M:%S UTC")
    return str(val)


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
        _fx_usd = {
            "USD": 1.0, "EUR": 1.08, "GBP": 1.27, "CHF": 1.13,
            "CAD": 0.72, "AUD": 0.65, "NZD": 0.60, "JPY": 1.0 / 150.0,
            "SGD": 0.74, "HKD": 1.0 / 7.8, "CNH": 1.0 / 7.2,
            "SEK": 0.095, "NOK": 0.093,
        }
        q_explicit = next(
            (float(t["quote_ccy_rate"]) for t in trades if t.get("quote_ccy_rate") and float(t["quote_ccy_rate"]) > 0),
            None,
        )
        if q_explicit is not None:
            q_rate = q_explicit
        elif len(sym) == 6 and sym.isalpha() and med_ep > 0 and (sym[:3] in _fx_usd or sym[3:] in _fx_usd):
            base_ccy, quote_ccy = sym[:3], sym[3:]
            if quote_ccy == "USD":
                q_rate = 1.0
            elif base_ccy == "USD":
                q_rate = 1.0 / med_ep
            else:
                q_rate = _fx_usd.get(base_ccy, 1.0) / med_ep
        else:
            q_rate = 1.0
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

    return {
        "report_version": "1.0",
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
    """Adapt a CRAVE firm report into the interactive schema consumed by `dashboard/robustness_desk.html`."""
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


def _svg_equity_chart(eq_curve: list[dict]) -> str:
    if len(eq_curve) < 2:
        return "<p>Insufficient trades for equity curve.</p>"
    W, H, PL, PR, PT, PB = 760, 200, 56, 16, 16, 24
    ys = [0.0] + [float(p["cum_r"]) for p in eq_curve]
    mn, mx = min(0.0, min(ys)), max(0.01, max(ys))
    X = lambda i: PL + (W - PL - PR) * i / (len(ys) - 1)
    Y = lambda v: H - PB - (H - PT - PB) * (v - mn) / ((mx - mn) or 1.0)
    pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(ys))
    color = "#059669" if ys[-1] >= 0 else "#dc2626"
    zero_y = Y(0.0)
    return (
        f'<svg viewBox="0 0 {W} {H}" style="width:100%;max-width:860px;height:210px;border:1px solid #e2e8f0;border-radius:6px;background:#fff">'
        f'<line x1="{PL}" y1="{zero_y:.1f}" x2="{W-PR}" y2="{zero_y:.1f}" stroke="#cbd5e1" stroke-dasharray="4 4"/>'
        f'<text x="{PL-6}" y="{Y(mx)+4:.1f}" text-anchor="end" font-size="11" fill="#475569">+{mx:.1f}R</text>'
        f'<text x="{PL-6}" y="{zero_y+4:.1f}" text-anchor="end" font-size="11" fill="#475569">0R</text>'
        f'<text x="{PL-6}" y="{Y(mn)+4:.1f}" text-anchor="end" font-size="11" fill="#475569">{mn:.1f}R</text>'
        f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{pts}"/></svg>'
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
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>CRAVE Quant Tear Sheet — {e(meta['job_id'])}</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;margin:28px auto;max-width:1040px;color:#0f172a;background:#f8fafc;line-height:1.45}}
  h1,h2,h3{{margin:0 0 8px}} h1{{font-size:22px}} h2{{font-size:15px;margin-top:22px;border-bottom:2px solid #cbd5e1;padding-bottom:4px;text-transform:uppercase;letter-spacing:.04em;color:#334155}}
  .meta{{font-size:12px;color:#475569;margin-bottom:16px}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin:12px 0}}
  .card{{background:#fff;border:1px solid #e2e8f0;border-radius:6px;padding:10px 12px}}
  .card .k{{font-size:11px;color:#64748b;text-transform:uppercase}} .card .v{{font-size:17px;font-weight:700;margin-top:2px}}
  table{{width:100%;border-collapse:collapse;background:#fff;font-size:12px;margin-top:8px}}
  th,td{{border:1px solid #e2e8f0;padding:6px 8px;text-align:right}} th:first-child,td:first-child{{text-align:left}}
  th{{background:#f1f5f9;font-weight:600;color:#334155}}
  .badge{{display:inline-block;padding:2px 8px;border-radius:4px;font-weight:700;font-size:12px;background:#e2e8f0}}
  @media print{{body{{background:#fff;margin:10px}}}}
</style></head><body>
<h1>CRAVE Quantitative Strategy Tear Sheet — {e(meta['strategy_name'])}</h1>
<div class="meta">Job: <b>{e(meta['job_id'])}</b> | Symbol: <b>{e(meta['symbol'])}</b> | TF: <b>{e(meta['timeframe'])}</b> |
Verdict: <span class="badge">{e(meta['verdict'])}</span> | Friction: <b>{e(meta['friction_profile'])}</b> |
Live Parity: <b>{e(meta['live_parity'])}</b> | Generated: {e(report['generated_at'])}</div>

<div class="grid">
  <div class="card"><div class="k">Total Trades</div><div class="v">{e(ov['trades'])}</div></div>
  <div class="card"><div class="k">Net Return</div><div class="v">{e(ov['return_pct'])}% (${e(ov['net_profit_usd'])})</div></div>
  <div class="card"><div class="k">Profit Factor</div><div class="v">{e(ov['profit_factor'])}</div></div>
  <div class="card"><div class="k">Max Drawdown</div><div class="v">{e(ov['max_dd_pct'])}% (MTM: {e(ov['mtm_max_dd_pct'])}%)</div></div>
  <div class="card"><div class="k">Expectancy / Sharpe</div><div class="v">{e(ov['expectancy_r'])}R / {e(ov['sharpe'])}</div></div>
  <div class="card"><div class="k">Suitable Capital / Lev</div><div class="v">${e(cap['recommended_capital_usd'])} @ 1:{e(cap['recommended_leverage'])}</div></div>
</div>

<h2>1. Equity Curve</h2>
{_svg_equity_chart(report.get('equity_curve') or [])}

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

<h2>5. Monte Carlo, WFO &amp; Multiple-Testing Audit</h2>
<div class="grid">
  <div class="card"><div class="k">Monte Carlo</div><div class="v">{e(mc.get('status'))}</div><div class="meta">IID P(&le;0): {e((mcm.get('iid') or {}).get('p_expectancy_le_0'))} | DD95: {e((mcm.get('iid') or {}).get('dd_p95'))}%</div></div>
  <div class="card"><div class="k">Walk-Forward (WFO)</div><div class="v">{e(wfo.get('status'))}</div><div class="meta">WFE: {e(wfom.get('wfe'))} | Windows: {e(wfom.get('windows'))}</div></div>
  <div class="card"><div class="k">Sensitivity</div><div class="v">{e(sens.get('status'))}</div><div class="meta">Classes: {e((sens.get('metrics') or {}).get('class_counts'))}</div></div>
  <div class="card"><div class="k">DSR / CSCV PBO</div><div class="v">{e((mt.get('dsr') or {}).get('dsr'))} / {e((mt.get('pbo') or {}).get('pbo'))}</div><div class="meta">Trials: {e((mt.get('dsr') or {}).get('n_trials'))}</div></div>
  <div class="card"><div class="k">Robustness Score</div><div class="v">{e(sc.get('total', '–'))}/100</div><div class="meta">{e(sc.get('grade', ''))} · Perm p={e(perm.get('p_value', '–'))}</div></div>
  <div class="card"><div class="k">Cost Break-Even / Price-Path</div><div class="v">{e(cs.get('breakeven_cost_multiple', '–'))}x</div><div class="meta">{f"Beats {round(float(pp.get('real_percentile', 0))*100, 1)}% null paths" if (pp and not pp.get('skipped') and pp.get('n_paths')) else 'Price-path N/A'}</div></div>
</div>
{f"<table><thead><tr><th>Window</th><th>IS Start</th><th>OOS Window</th><th>IS Exp R</th><th>OOS Exp R</th><th>OOS Trades</th></tr></thead><tbody>{wfo_rows}</tbody></table>" if wfo_rows else ""}

<h2>6. Trade Ledger (up to 500 trades; full list in CSV/JSON)</h2>
<table><thead><tr><th>#</th><th>Side</th><th>Entry Time</th><th>Exit Time</th><th>Entry</th><th>Exit</th><th>Lots</th><th>Net R</th><th>PnL $</th><th>Equity $</th><th>Outcome</th></tr></thead>
<tbody>{ledger_rows}</tbody></table>
</body></html>"""
