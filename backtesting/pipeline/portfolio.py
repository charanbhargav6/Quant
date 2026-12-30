"""
Synchronized Multi-Asset Portfolio Simulator (`backtest_only` until live multi-asset parity exists).
====================================================================================================
Simulates multiple BacktestContext instances sharing one equity pool, enforcing:
  - Total concurrent portfolio positions cap (`max_total_open`)
  - Portfolio risk heat cap (`max_portfolio_heat_r`)
  - Rolling causal cross-asset return correlation guard (`max_corr`)
  - Optional equity compounding & margin across symbols (requires explicit `contract_size`)
"""
from __future__ import annotations

import re
import numpy as np
import pandas as pd
from .engine import BacktestContext, _accumulate_mtm_r, compute_mtm_bar_returns, quote_to_account_rate, summarize
from . import settings as S


class _PortfolioSummaryCtx:
    """Lightweight calendar context for portfolio-level summarize() annualization & span."""
    def __init__(self, t_ns: np.ndarray, bar_minutes: int):
        self.t = np.asarray(t_ns, dtype="int64")
        self.n = len(self.t)
        self.bar_minutes = int(bar_minutes)


def _compute_portfolio_mtm_stats(accepted: list, contexts: dict[str, BacktestContext],
                                 ret_ns: np.ndarray, risk: float, deposit: float,
                                 sizing_mode: str) -> dict | None:
    """Compute portfolio-wide bar-by-bar MTM drawdown and Sharpe/Sortino across heterogeneous TF legs."""
    n_grid = len(ret_ns)
    if n_grid < 2 or not accepted:
        return None
    ts_days = pd.to_datetime(ret_ns, unit="ns", utc=True).normalize()
    is_comp = (sizing_mode == "compounding") and any(t.get("pnl_usd") is not None for t in accepted)
    by_sym_trades: dict[str, list] = {}
    for tr in accepted:
        by_sym_trades.setdefault(str(tr["sym"]), []).append(tr)

    if is_comp:
        init_eq = max(1e-9, float(deposit))
        realized_usd = np.zeros(n_grid, dtype=float)
        flt_usd = np.zeros(n_grid, dtype=float)
        worst_usd = np.zeros(n_grid, dtype=float)
        for sym, trs in by_sym_trades.items():
            lctx = contexts.get(sym)
            if lctx is None or lctx.n == 0:
                continue
            r_leg = np.zeros(lctx.n, dtype=float)
            f_leg = np.zeros(lctx.n, dtype=float)
            w_leg = np.zeros(lctx.n, dtype=float)
            for t in trs:
                eb = max(0, min(lctx.n - 1, int(t.get("e", int(t["i"]) + 1))))
                xb = max(eb, min(lctx.n - 1, int(t.get("xb", eb))))
                r_leg[xb] += float(t["pnl_usd"])
                ep = float(t.get("ep") or lctx.O[eb])
                rd = float(t.get("sl_dist") or 0.0)
                d = int(t["d"])
                if rd > 0 and xb > eb and getattr(lctx, "contract_size", None) and t.get("size"):
                    q_rate = quote_to_account_rate(getattr(lctx, "symbol", sym), ep, t.get("quote_ccy_rate"))
                    usd_per_px = float(t["size"]) * float(lctx.contract_size) * q_rate
                    sl = slice(eb, xb)
                    f_leg[sl] += d * (lctx.C[sl] - ep) * usd_per_px
                    adv_px = lctx.L[sl] if d > 0 else lctx.H[sl]
                    w_leg[sl] += d * (adv_px - ep) * usd_per_px
            idx_l = np.searchsorted(ret_ns, lctx.t, side="left")
            idx_l = np.clip(idx_l, 0, n_grid - 1)
            np.add.at(realized_usd, idx_l, r_leg)
            # Forward-fill floating leg values onto shared grid while trades are open
            s_f = pd.Series(f_leg, index=lctx.t).groupby(level=0).last().reindex(ret_ns).ffill().fillna(0.0).to_numpy()
            s_w = pd.Series(w_leg, index=lctx.t).groupby(level=0).last().reindex(ret_ns).ffill().fillna(0.0).to_numpy()
            flt_usd += s_f
            worst_usd += s_w
        eq_close = init_eq + np.cumsum(realized_usd) + flt_usd
        eq_low = init_eq + np.cumsum(realized_usd) + np.minimum(flt_usd, worst_usd)
        eq_low[0] = min(init_eq, eq_low[0])
        peak = np.maximum.accumulate(np.maximum(eq_close, init_eq))
        mtm_dd_pct = float(np.max((peak - np.minimum(eq_close, eq_low)) / np.maximum(1e-9, peak)) * 100.0)
        mtm_dd_r = mtm_dd_pct / max(1e-9, risk * 100.0)
        s_eq = pd.Series(eq_close, index=ts_days).groupby(level=0).last()
        s_ret = s_eq.pct_change().fillna((s_eq.iloc[0] - init_eq) / init_eq)
    else:
        realized_grid = np.zeros(n_grid, dtype=float)
        flt_grid = np.zeros(n_grid, dtype=float)
        worst_grid = np.zeros(n_grid, dtype=float)
        for sym, trs in by_sym_trades.items():
            lctx = contexts.get(sym)
            if lctx is None or lctx.n == 0:
                continue
            r_leg, f_leg, w_leg, _ = _accumulate_mtm_r(trs, lctx, include_worst=True)
            idx_l = np.clip(np.searchsorted(ret_ns, lctx.t, side="left"), 0, n_grid - 1)
            np.add.at(realized_grid, idx_l, r_leg)
            s_f = pd.Series(f_leg, index=lctx.t).groupby(level=0).last().reindex(ret_ns).ffill().fillna(0.0).to_numpy()
            s_w = pd.Series(w_leg, index=lctx.t).groupby(level=0).last().reindex(ret_ns).ffill().fillna(0.0).to_numpy()
            flt_grid += s_f
            worst_grid += s_w
        eq_close = np.cumsum(realized_grid) + flt_grid
        eq_low = np.cumsum(realized_grid) + np.minimum(flt_grid, worst_grid)
        eq_low[0] = min(0.0, eq_low[0])
        peak = np.maximum.accumulate(np.maximum(eq_close, 0.0))
        mtm_dd_r = float(np.max(peak - np.minimum(eq_close, eq_low)))
        mtm_dd_pct = mtm_dd_r * risk * 100.0
        s_eq = pd.Series(eq_close * risk, index=ts_days).groupby(level=0).last()
        s_ret = s_eq.diff().fillna(s_eq.iloc[0])

    has_weekends = bool(len(s_ret) > 5 and (s_ret.index.dayofweek >= 5).mean() > 0.22)
    if has_weekends:
        ann_periods = 365.0
    else:
        if len(s_ret) > 5:
            s_ret = s_ret[s_ret.index.dayofweek < 5]
        ann_periods = 252.0
    mtm_sd = float(s_ret.std(ddof=1)) if len(s_ret) > 1 else 0.0
    mtm_sharpe = float(s_ret.mean() / mtm_sd * np.sqrt(ann_periods)) if mtm_sd > 0 else 0.0
    down = s_ret[s_ret < 0]
    down_dev = float(np.sqrt(np.mean(down ** 2))) if len(down) > 0 else 0.0
    mtm_sortino = float(s_ret.mean() / down_dev * np.sqrt(ann_periods)) if down_dev > 0 else (99.0 if s_ret.mean() > 0 else 0.0)
    return {
        "mtm_max_dd_r": round(mtm_dd_r, 3),
        "mtm_max_dd_pct": round(mtm_dd_pct, 2),
        "mtm_sharpe": round(mtm_sharpe, 2),
        "mtm_sortino": round(mtm_sortino, 2),
    }


class PortfolioBacktest:
    def __init__(
        self,
        contexts: dict[str, BacktestContext],
        *,
        deposit: float = 10_000.0,
        leverage: int = 100,
        max_total_open: int = 5,
        max_portfolio_heat_r: float = 4.0,
        max_corr: float = 0.85,
        corr_window_bars: int = 96,
        sizing_mode: str = "additive_r",
        corr_mode: str = "auto",
    ):
        if not contexts:
            raise ValueError("PortfolioBacktest requires at least one BacktestContext")
        self.contexts = dict(contexts)
        self.deposit = float(deposit)
        self.leverage = int(leverage)
        self.max_total_open = int(max_total_open)
        self.max_portfolio_heat_r = float(max_portfolio_heat_r)
        self.max_corr = float(max_corr)
        self.corr_window_bars = max(10, int(corr_window_bars))
        self.sizing_mode = sizing_mode
        self.corr_mode = str(corr_mode or "auto").lower()
        self._base_sym = {k: getattr(c, "symbol", k) for k, c in self.contexts.items()}
        if sizing_mode == "compounding":
            for sym, c in self.contexts.items():
                if c.contract_size is None:
                    raise ValueError(f"contract_size is required for portfolio compounding on {sym}")

    def run(self, params_by_symbol: dict = None, **over) -> dict:
        params_by_symbol = params_by_symbol or {}
        per_sym_raw = {}
        close_series = {}
        strat_ret_series = {}
        for sym, ctx in self.contexts.items():
            run_kw = dict(over)
            # Extract pure unit-R trades; PortfolioBacktest handles shared equity, margin & lot rounding
            run_kw["sizing_mode"] = "additive_r"
            res = ctx.run(params=params_by_symbol.get(sym), **run_kw)
            per_sym_raw[sym] = res
            t_idx = pd.to_datetime(ctx.t, unit="ns", utc=True)
            s = pd.Series(ctx.C, index=t_idx)
            s = s[~s.index.duplicated(keep="last")]
            close_series[sym] = s
            # Build causal bar-level strategy return series for same-symbol orthogonal strategy correlation
            bar_r, _ = compute_mtm_bar_returns(res["trades"], ctx)
            s_r = pd.Series(bar_r, index=t_idx)
            strat_ret_series[sym] = s_r[~s_r.index.duplicated(keep="last")]

        close_df = pd.DataFrame(close_series).sort_index()
        ret_ns = close_df.index.asi8
        close_cols = {col: close_df[col].to_numpy(dtype=float) for col in close_df.columns}
        sret_df = pd.DataFrame(strat_ret_series).reindex(close_df.index)
        sret_cols = {col: sret_df[col].to_numpy(dtype=float) for col in sret_df.columns}
        bar_mins = {sym: int(getattr(ctx, "bar_minutes", S.BAR_MINUTES) or S.BAR_MINUTES) for sym, ctx in self.contexts.items()}
        aligned_sret_cache = {}
        cand = []
        for sym, res in per_sym_raw.items():
            c_sz = self.contexts[sym].contract_size
            cfg = res["cfg"]
            for t in res["trades"]:
                cand.append({
                    **t, "sym": sym, "_csize": c_sz, "_risk_f": float(cfg.risk_per_trade),
                    "_vol_step": float(cfg.volume_step), "_vol_min": float(cfg.volume_min),
                    "_vol_max": float(cfg.volume_max), "_q_rate": cfg.quote_ccy_rate,
                })
        cand.sort(key=lambda t: (t["t"], t["sym"]))

        active = []
        accepted = []
        skipped_portfolio = {"max_total_open": 0, "portfolio_heat": 0, "correlation": 0, "margin": 0}
        equity = float(self.deposit)

        peer_prices = {
            re.sub(r"[^A-Z0-9]", "", str(self._base_sym.get(osym, osym) or "").upper().split("=")[0]): float(octx.C[-1])
            for osym, octx in self.contexts.items()
            if len(octx.C) and float(octx.C[-1]) > 0
        }

        def _quote_rate(sym: str, px: float, explicit_rate) -> float:
            base_s = self._base_sym.get(sym, sym)
            return quote_to_account_rate(base_s, px, explicit_rate, peer_prices=peer_prices)

        def _corr(sym_a: str, sym_b: str, ts_ns: int) -> float:
            if sym_a == sym_b:
                return 1.0
            use_strat = (
                self.corr_mode == "strategy_returns"
                or (self.corr_mode == "auto" and self._base_sym.get(sym_a) == self._base_sym.get(sym_b))
            )
            win = max(self.corr_window_bars, 500) if use_strat else self.corr_window_bars
            end_i = int(np.searchsorted(ret_ns, int(ts_ns), side="right"))
            if use_strat:
                bm_a = bar_mins.get(sym_a, 15)
                bm_b = bar_mins.get(sym_b, 15)
                if bm_a != bm_b:
                    pair_key = (min(sym_a, sym_b), max(sym_a, sym_b))
                    if pair_key not in aligned_sret_cache:
                        target_m = max(bm_a, bm_b)
                        freq_map = {1: "1min", 5: "5min", 15: "15min", 30: "30min", 60: "1h", 240: "4h", 1440: "1D", 10080: "1W"}
                        per = freq_map.get(target_m, f"{target_m}min")
                        sa_r = strat_ret_series[sym_a].resample(per).sum() if bm_a < target_m else strat_ret_series[sym_a]
                        sb_r = strat_ret_series[sym_b].resample(per).sum() if bm_b < target_m else strat_ret_series[sym_b]
                        joined = pd.concat({"a": sa_r, "b": sb_r}, axis=1).dropna()
                        aligned_sret_cache[pair_key] = (
                            joined.index.asi8,
                            joined["a"].to_numpy(dtype=float),
                            joined["b"].to_numpy(dtype=float),
                            sym_a,
                        )
                    j_ns, ja, jb, first_s = aligned_sret_cache[pair_key]
                    j_end = int(np.searchsorted(j_ns, int(ts_ns), side="right"))
                    xa = (ja if first_s == sym_a else jb)[:j_end][-win:]
                    xb = (jb if first_s == sym_a else ja)[:j_end][-win:]
                else:
                    a_arr = sret_cols.get(sym_a); b_arr = sret_cols.get(sym_b)
                    if a_arr is None or b_arr is None:
                        return 0.0
                    mask = np.isfinite(a_arr[:end_i]) & np.isfinite(b_arr[:end_i])
                    xa = a_arr[:end_i][mask][-win:]
                    xb = b_arr[:end_i][mask][-win:]
                if len(xa) < 10 or int(np.count_nonzero(xa)) < 5 or int(np.count_nonzero(xb)) < 5:
                    return 0.0
            else:
                ca = close_cols.get(sym_a); cb = close_cols.get(sym_b)
                if ca is None or cb is None:
                    return 0.0
                mask = np.isfinite(ca[:end_i]) & np.isfinite(cb[:end_i])
                ca_c = ca[:end_i][mask][-(win + 1):]
                cb_c = cb[:end_i][mask][-(win + 1):]
                if len(ca_c) < 11:
                    return 0.0
                xa = np.diff(ca_c) / np.maximum(ca_c[:-1], 1e-12)
                xb = np.diff(cb_c) / np.maximum(cb_c[:-1], 1e-12)
            sa = float(np.std(xa, ddof=1)); sb = float(np.std(xb, ddof=1))
            if sa <= 1e-12 or sb <= 1e-12:
                return 0.0
            v = float(np.corrcoef(xa, xb)[0, 1])
            return 0.0 if np.isnan(v) else abs(v)

        for t in cand:
            t_open = int(t["t"])
            # Retire strictly earlier closed positions before evaluating new candidate (same-bar exits remain open)
            still = []
            for act in active:
                if act["x"] < t_open:
                    if self.sizing_mode == "compounding":
                        equity = max(0.0, equity + act["_pnl_usd"])
                else:
                    still.append(act)
            active = still

            if len(active) >= self.max_total_open:
                skipped_portfolio["max_total_open"] += 1
                continue
            cand_heat = float(t.get("size_mult", 1.0))
            cur_heat = sum(float(a.get("size_mult", 1.0)) for a in active)
            if cur_heat + cand_heat > self.max_portfolio_heat_r + 1e-9:
                skipped_portfolio["portfolio_heat"] += 1
                continue
            if any(_corr(t["sym"], a["sym"], t_open) > self.max_corr for a in active):
                skipped_portfolio["correlation"] += 1
                continue

            rec = dict(t)
            if self.sizing_mode == "compounding":
                c_sz = float(t["_csize"])
                q_rate = _quote_rate(t["sym"], t["ep"], t.get("_q_rate"))
                used_m = sum(
                    a["_lots"] * a["ep"] * a["_csize"] * _quote_rate(a["sym"], a["ep"], a.get("_q_rate")) / max(1, self.leverage)
                    for a in active
                )
                free_m = max(0.0, equity - used_m)
                raw_lots = (equity * t["_risk_f"] * cand_heat) / (max(1e-9, t["sl_dist"]) * c_sz * q_rate)
                max_lots = (free_m * max(1, self.leverage)) / (max(1e-9, t["ep"]) * c_sz * q_rate)
                capped = min(raw_lots, max_lots, t["_vol_max"])
                step = max(1e-6, t["_vol_step"])
                lots = round(int(capped / step) * step, 6)
                if lots < t["_vol_min"]:
                    skipped_portfolio["margin"] += 1
                    continue
                unit_r = float(t["r"]) / max(1e-9, cand_heat)
                unit_rg = float(t["rg"]) / max(1e-9, cand_heat)
                unit_c = float(t["c"]) / max(1e-9, cand_heat)
                risk_denom = max(1e-9, equity * t["_risk_f"])
                pos_risk_usd = lots * t["sl_dist"] * c_sz * q_rate
                pnl_usd = unit_r * pos_risk_usd
                rec["_lots"] = lots
                rec["size"] = lots
                rec["_pnl_usd"] = round(pnl_usd, 2)
                rec["pnl_usd"] = round(pnl_usd, 2)
                rec["r"] = round(pnl_usd / risk_denom, 4)
                rec["rg"] = round((unit_rg * pos_risk_usd) / risk_denom, 4)
                rec["c"] = round((unit_c * pos_risk_usd) / risk_denom, 4)
            active.append(rec)
            accepted.append({k: v for k, v in rec.items() if not k.startswith("_")})

        for act in active:
            if self.sizing_mode == "compounding":
                equity = max(0.0, equity + act["_pnl_usd"])

        default_risk = float(getattr(next(iter(per_sym_raw.values()))["cfg"], "risk_per_trade", S.RISK_PER_TRADE))
        eff_risk = float(over.get("risk_per_trade", default_risk))
        min_bm = min(bar_mins.values()) if bar_mins else S.BAR_MINUTES
        pf_ctx = _PortfolioSummaryCtx(ret_ns, min_bm) if len(ret_ns) >= 2 else None
        metrics = summarize(accepted, risk=eff_risk, ctx=pf_ctx)
        pf_mtm = _compute_portfolio_mtm_stats(accepted, self.contexts, ret_ns, eff_risk, self.deposit, self.sizing_mode)
        if pf_mtm:
            metrics.update(pf_mtm)
            eff_dd_pct = pf_mtm["mtm_max_dd_pct"] if pf_mtm["mtm_max_dd_pct"] > 0 else metrics.get("max_dd_pct", 0.0)
            if eff_dd_pct > 0:
                metrics["calmar"] = round(float(metrics.get("cagr_pct", 0.0)) / float(eff_dd_pct), 2)
        metrics["live_parity"] = False
        metrics["backtest_only"] = True
        metrics["unsupported_live_features"] = ["portfolio_simulation"]
        if self.sizing_mode == "compounding":
            metrics["ending_equity"] = round(equity, 2)
            metrics["compounded_return_pct"] = round(((equity - self.deposit) / max(1e-9, self.deposit)) * 100.0, 2)
            metrics["return_pct"] = metrics["compounded_return_pct"]
        by_symbol = {
            sym: summarize([t for t in accepted if t["sym"] == sym], risk=eff_risk, ctx=self.contexts.get(sym))
            for sym in self.contexts
        }
        return {
            "trades": accepted,
            "metrics": metrics,
            "by_symbol": by_symbol,
            "skipped_portfolio": skipped_portfolio,
            "live_parity": False,
            "backtest_only": True,
            "unsupported_live_features": ["portfolio_simulation"],
        }
