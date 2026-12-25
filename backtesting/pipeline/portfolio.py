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
from .engine import BacktestContext, compute_mtm_bar_returns, quote_to_account_rate, summarize
from . import settings as S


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
        metrics = summarize(accepted, risk=eff_risk)
        metrics["live_parity"] = False
        metrics["backtest_only"] = True
        metrics["unsupported_live_features"] = ["portfolio_simulation"]
        if self.sizing_mode == "compounding":
            metrics["ending_equity"] = round(equity, 2)
            metrics["compounded_return_pct"] = round(((equity - self.deposit) / max(1e-9, self.deposit)) * 100.0, 2)
            metrics["return_pct"] = metrics["compounded_return_pct"]
        by_symbol = {
            sym: summarize([t for t in accepted if t["sym"] == sym], risk=eff_risk)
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
