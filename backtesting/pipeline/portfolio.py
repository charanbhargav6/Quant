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

import numpy as np
import pandas as pd
from .engine import BacktestContext, summarize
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
        if sizing_mode == "compounding":
            for sym, c in self.contexts.items():
                if c.contract_size is None:
                    raise ValueError(f"contract_size is required for portfolio compounding on {sym}")

    def run(self, params_by_symbol: dict = None, **over) -> dict:
        params_by_symbol = params_by_symbol or {}
        per_sym_raw = {}
        close_series = {}
        for sym, ctx in self.contexts.items():
            run_kw = dict(over)
            # Extract pure unit-R trades; PortfolioBacktest handles shared equity, margin & lot rounding
            run_kw["sizing_mode"] = "additive_r"
            res = ctx.run(params=params_by_symbol.get(sym), **run_kw)
            per_sym_raw[sym] = res
            s = pd.Series(ctx.C, index=pd.to_datetime(ctx.t, unit="ns", utc=True)).pct_change()
            close_series[sym] = s

        ret_df = pd.DataFrame(close_series).sort_index().fillna(0.0)
        cand = []
        for sym, res in per_sym_raw.items():
            c_sz = self.contexts[sym].contract_size
            cfg = res["cfg"]
            for t in res["trades"]:
                cand.append({
                    **t, "sym": sym, "_csize": c_sz, "_risk_f": float(cfg.risk_per_trade),
                    "_vol_step": float(cfg.volume_step), "_vol_min": float(cfg.volume_min),
                    "_vol_max": float(cfg.volume_max),
                })
        cand.sort(key=lambda t: (t["t"], t["sym"]))

        active = []
        accepted = []
        skipped_portfolio = {"max_total_open": 0, "portfolio_heat": 0, "correlation": 0, "margin": 0}
        equity = float(self.deposit)

        def _corr(sym_a: str, sym_b: str, ts_ns: int) -> float:
            if sym_a == sym_b:
                return 1.0
            if sym_a not in ret_df.columns or sym_b not in ret_df.columns:
                return 0.0
            ts = pd.Timestamp(int(ts_ns), tz="UTC")
            sub = ret_df.loc[:ts, [sym_a, sym_b]].tail(self.corr_window_bars)
            if len(sub) < 10 or sub[sym_a].std() <= 1e-12 or sub[sym_b].std() <= 1e-12:
                return 0.0
            v = float(sub[sym_a].corr(sub[sym_b]))
            return 0.0 if np.isnan(v) else abs(v)

        for t in cand:
            t_open = int(t["t"])
            # Retire closed positions before evaluating new candidate
            still = []
            for act in active:
                if act["x"] <= t_open:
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
                used_m = sum(a["_lots"] * a["ep"] * a["_csize"] / max(1, self.leverage) for a in active)
                free_m = max(0.0, equity - used_m)
                raw_lots = (equity * t["_risk_f"] * cand_heat) / (max(1e-9, t["sl_dist"]) * c_sz)
                max_lots = (free_m * max(1, self.leverage)) / (max(1e-9, t["ep"]) * c_sz)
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
                pos_risk_usd = lots * t["sl_dist"] * c_sz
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

        eff_risk = float(over.get("risk_per_trade", S.RISK_PER_TRADE))
        metrics = summarize(accepted, risk=eff_risk)
        metrics["live_parity"] = False
        metrics["backtest_only"] = True
        metrics["unsupported_live_features"] = ["portfolio_simulation"]
        if self.sizing_mode == "compounding":
            metrics["ending_equity"] = round(equity, 2)
            metrics["compounded_return_pct"] = round(((equity - self.deposit) / max(1e-9, self.deposit)) * 100.0, 2)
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
