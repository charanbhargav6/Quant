"""
Causal, cost-aware backtest engine.

Differences from the legacy harness (backtesting/verify_hybrid_backtest.py) — deliberate:
  1. NO LOOK-AHEAD in gates: 1H/4H/Daily bars are visible only after they CLOSE (legacy resamples the whole
     dataset and slices on bar-OPEN time, so the in-progress bar leaks future prices; proven in the report).
  2. Entry at the OPEN of the bar after the signal bar (legacy entered at the signal bar's close).
  3. Costs from the REAL per-bar spread (+ slippage fraction + optional commission), charged in R per trade.
  4. Stops that gap are filled at the gap price, not at the stop price.
  5. Position cap (default 1 open trade/symbol). Legacy allowed up to 23 concurrent trades at full risk.
  6. Trades whose friction exceeds MAX_COST_R of one R are skipped (untradeable in practice).
Signals are produced by Strategy.generate() once per parameter set and cached.
"""
from dataclasses import dataclass, field, replace
import numpy as np
import pandas as pd
from . import settings as S
from .gates import get_struct_dir as _get_struct_dir, in_kill_zone as _in_kill_zone
from .strategies import Strategy, Signals

try:
    from config.config import PARTIAL_BOOKING, get_asset_params, get_effective_min_confidence
except Exception:                                   # standalone use
    PARTIAL_BOOKING = [{"r_level": 1.0, "close_pct": 25, "sl_move_to": "-0.3R"},
                       {"r_level": 2.0, "close_pct": 25, "sl_move_to": "breakeven"},
                       {"r_level": 3.0, "close_pct": 25, "sl_move_to": "+1R"},
                       {"r_level": 4.0, "close_pct": 25, "sl_move_to": "+2R"}]
    get_asset_params = lambda t: {"sl_mult": 1.5, "min_grade": "B+", "label": "default"}
    get_effective_min_confidence = lambda t: 40.0

def _ns(series) -> np.ndarray:
    return series.dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]").astype("int64")

def _parse_sl(tok: str) -> float:
    if tok == "breakeven": return 0.0
    return float(tok.replace("R", ""))

@dataclass
class SimConfig:
    sl_mult: float = 1.5
    min_confidence: float = 40.0
    tp_scale: float = 1.0
    min_grade_rank: int = 1
    risk_per_trade: float = S.RISK_PER_TRADE
    enforce_kill_zones: bool = S.ENFORCE_KILL_ZONES
    use_mtf: bool = S.USE_MTF_GATE
    use_bias: bool = S.USE_BIAS_GATE
    lookahead: int = S.LOOKAHEAD_BARS
    max_open: int = S.MAX_OPEN_TRADES
    apply_costs: bool = True
    cost_mult: float = 1.0
    slippage_frac: float = S.SLIPPAGE_SPREAD_FRAC
    commission_px: float = 0.0            # price units, derived from contract size
    max_cost_r: float = S.MAX_COST_R
    gap_fills: bool = True
    allow_session_gaps: bool = S.ALLOW_SESSION_GAPS
    gate_policy: str = "legacy"

UNIVERSAL = ("sl_mult", "min_confidence", "tp_scale")

# ── exit model (same semantics as simulate_partial_booking_exit + gap fills) ──
def simulate_exit_detail(o, h, l, c, d, entry, r, stages, gap_fills=True):
    """Simulate 4-stage partial-booking exit with gap fills and MAE/MFE/exit-price telemetry."""
    remaining, realized, sl_r = 1.0, 0.0, -1.0
    trig = [False] * len(stages); outcome, used = "timeout", len(h)
    mae_r, mfe_r = 0.0, 0.0
    fill_px_weighted = 0.0
    for k in range(len(h)):
        fav = d * ((h[k] if d > 0 else l[k]) - entry) / r
        adv = d * ((l[k] if d > 0 else h[k]) - entry) / r
        if fav > mfe_r: mfe_r = float(fav)
        if adv < mae_r: mae_r = float(adv)
        stop = entry + d * sl_r * r
        stopped = (l[k] <= stop) if d > 0 else (h[k] >= stop)
        if stopped:
            gapped = (o[k] <= stop) if d > 0 else (o[k] >= stop)
            fill = o[k] if (gap_fills and gapped) else stop
            realized += remaining * (d * (fill - entry) / r)
            fill_px_weighted += remaining * float(fill)
            remaining = 0.0; outcome = "sl" if sl_r <= -0.999 else "trailing_sl"; used = k + 1
            break
        for idx, (lv, frac, slt) in enumerate(stages):
            if trig[idx]: continue
            tgt = entry + d * lv * r
            if (h[k] >= tgt) if d > 0 else (l[k] <= tgt):
                trig[idx] = True; realized += frac * lv; remaining -= frac; sl_r = slt
                fill_px_weighted += frac * float(tgt)
        if remaining <= 1e-9:
            outcome = "full_target"; used = k + 1
            break
    if remaining > 1e-9 and outcome == "timeout":
        realized += remaining * (d * (c[-1] - entry) / r)
        fill_px_weighted += remaining * float(c[-1])
    return realized, outcome, used, sum(trig), fill_px_weighted, mae_r, mfe_r

def simulate_exit(o, h, l, c, d, entry, r, stages, gap_fills=True):
    return simulate_exit_detail(o, h, l, c, d, entry, r, stages, gap_fills)[:4]

def regime_labels(df: pd.DataFrame, bar_minutes: int = None):
    """Causal 4-way regime: trend/range x high/low vol (scaled by bar_minutes; exact 96/1920/480 on 15m). -1 = warm-up."""
    c = df["close"]
    ret = np.log(c).diff()
    bm = int(bar_minutes or S.BAR_MINUTES)
    w_short = S.scale_bars_from_15m(96, bm, min_bars=5)
    w_long = S.scale_bars_from_15m(1920, bm, min_bars=max(20, w_short * 4))
    w_minp = S.scale_bars_from_15m(480, bm, min_bars=max(10, w_long // 4))
    vol = ret.rolling(w_short).std()
    hv = vol > vol.rolling(w_long, min_periods=w_minp).median()
    er = (c - c.shift(w_short)).abs() / c.diff().abs().rolling(w_short).sum()
    tr = er > er.rolling(w_long, min_periods=w_minp).median()
    ok = vol.rolling(w_long, min_periods=w_minp).median().notna() & er.rolling(w_long, min_periods=w_minp).median().notna()
    lab = (tr.astype(int) * 2 + hv.astype(int)).where(ok, -1).to_numpy().astype(int)
    return lab, ["range/low-vol", "range/high-vol", "trend/low-vol", "trend/high-vol"]

class BacktestContext:
    def __init__(self, df: pd.DataFrame, symbol: str, strategy: Strategy, contract_size=None,
                 deposit: float = None, leverage: int = None,
                 commission_per_lot: float = None, slippage_frac: float = None,
                 bar_minutes: int = None):
        self.df = df.reset_index(drop=True); self.symbol = symbol; self.strategy = strategy
        self.deposit = float(deposit) if deposit is not None else 10000.0
        self.leverage = int(leverage) if leverage is not None else 100
        d = self.df; self.n = len(d)
        self.t = _ns(d["time"]); self.O = d["open"].to_numpy(float); self.H = d["high"].to_numpy(float)
        self.L = d["low"].to_numpy(float); self.C = d["close"].to_numpy(float)
        self.SP = (d["spread"].to_numpy(float) if "spread" in d else np.zeros(self.n))
        self.bar_ns = int(np.median(np.diff(self.t))) if self.n > 2 else int((bar_minutes or S.BAR_MINUTES) * 60 * 10**9)
        self.bar_minutes = int(bar_minutes) if bar_minutes else max(1, int(round(self.bar_ns / 60e9)))
        tr = np.maximum.reduce([self.H - self.L, np.abs(self.H - np.r_[np.nan, self.C[:-1]]),
                                np.abs(self.L - np.r_[np.nan, self.C[:-1]])])
        self.ATR = pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        try: ap = get_asset_params(symbol)
        except Exception: ap = {"sl_mult": 1.5, "min_grade": "B+"}
        self.asset = ap
        try: self.eff_min_conf = float(get_effective_min_confidence(symbol))
        except Exception: self.eff_min_conf = 40.0
        gate_policy = getattr(strategy, "GATE_POLICY", "legacy")
        is_agnostic = (gate_policy == "agnostic")
        self.base_cfg = SimConfig(
            sl_mult=float(ap.get("sl_mult", 1.5)),
            min_confidence=0.0 if is_agnostic else self.eff_min_conf,
            min_grade_rank=0 if is_agnostic else max(1, {"A+": 3, "A": 2, "B+": 1}.get(ap.get("min_grade", "B+"), 1)),
            enforce_kill_zones=False if is_agnostic else S.ENFORCE_KILL_ZONES,
            use_mtf=False if is_agnostic else S.USE_MTF_GATE,
            use_bias=False if is_agnostic else S.USE_BIAS_GATE,
            lookahead=S.lookahead_bars_for_tf(self.bar_minutes),
            commission_px=0.0,
            slippage_frac=slippage_frac if slippage_frac is not None else S.SLIPPAGE_SPREAD_FRAC,
            gate_policy=gate_policy,
        )
        eff_comm = float(commission_per_lot if commission_per_lot is not None else S.COMMISSION_PER_LOT_RT)
        self.contract_size = float(contract_size) if (contract_size is not None and float(contract_size) > 0) else None
        self.contract_size_missing = self.contract_size is None
        if eff_comm > 0.0 and self.contract_size is None:
            raise ValueError(
                f"contract_size is missing or non-positive for {symbol} while commission_per_lot={eff_comm} > 0; "
                "refusing to guess a default contract size."
            )
        if self.contract_size is not None and eff_comm > 0.0:
            self.base_cfg = replace(self.base_cfg, commission_px=eff_comm / self.contract_size)
        self.stages = [(float(s["r_level"]), s["close_pct"] / 100.0, _parse_sl(s["sl_move_to"]))
                       for s in sorted(PARTIAL_BOOKING, key=lambda s: s["r_level"])]
        self._sig_cache = {}
        self._build_htf(); self._kz = None
        self.regime, self.regime_names = regime_labels(self.df, bar_minutes=self.bar_minutes)

    # ── causal higher-timeframe frames ──────────────────────────────────────
    def _build_htf(self):
        x = self.df.set_index("time")
        agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
        self.htf = {}
        for name, per in (("1h", "1h"), ("4h", "4h"), ("1d", "1D")):
            f = x.resample(per).agg(agg).dropna().reset_index()
            f["avail_ns"] = _ns(f["time"]) + int(pd.Timedelta(per).value)       # visible only once CLOSED
            self.htf[name] = f
        d = self.htf["1d"]
        self._d_close = d["close"].to_numpy(float)
        self._d_sma = pd.Series(self._d_close).rolling(20).mean().to_numpy()
        self._struct_cache = {}

    def _k(self, name, T): return int(np.searchsorted(self.htf[name]["avail_ns"].to_numpy(), T, side="right"))

    def _struct(self, name, k):
        key = (name, k)
        if key not in self._struct_cache:
            self._struct_cache[key] = _get_struct_dir(self.htf[name].iloc[max(0, k - 60):k], name)[0]
        return self._struct_cache[key]

    def mtf_ok(self, direction, T):
        want = "bullish" if direction > 0 else "bearish"
        for nm in ("1h", "4h"):
            dr = self._struct(nm, self._k(nm, T))
            if dr != "unknown" and dr != want: return False
        return True

    def bias_ok(self, direction, T):
        k = self._k("1d", T)
        if k < 21 or np.isnan(self._d_sma[k - 1]): return True              # same skip rule as legacy
        bias = 1 if self._d_close[k - 1] > self._d_sma[k - 1] else -1
        return bias == direction

    def kz_ok(self, j):
        if self._kz is None:
            self._kz = np.array([_in_kill_zone(pd.Timestamp(v, tz="UTC"), self.symbol) for v in self.t])
        return bool(self._kz[j])

    # ── signals ─────────────────────────────────────────────────────────────
    def signals(self, params=None) -> Signals:
        params = params or {}
        key = tuple(sorted((k, v) for k, v in params.items() if k not in UNIVERSAL))
        if key not in self._sig_cache:
            if len(self._sig_cache) > 400: self._sig_cache.clear()
            self._sig_cache[key] = self.strategy.with_params(**dict(key)).generate(self.df)
        return self._sig_cache[key]

    def config(self, **over) -> SimConfig:
        return replace(self.base_cfg, **{k: v for k, v in over.items() if v is not None})

    # ── the simulation ──────────────────────────────────────────────────────
    def run(self, params=None, start=0, end=None, exit_end=None, on_progress=None, cancel=None, **over):
        params = params or {}
        cfg = self.config(**{**{k: params[k] for k in UNIVERSAL if k in params}, **over})
        sig = self.signals(params)
        end = self.n - 6 if end is None else min(end, self.n - 6)
        max_exit_bar = self.n if exit_end is None else min(int(exit_end), self.n)
        stages = [(lv * cfg.tp_scale, fr, s * cfg.tp_scale) for lv, fr, s in self.stages] if cfg.tp_scale != 1.0 else self.stages
        idxs = np.flatnonzero(sig.direction != 0); idxs = idxs[(idxs >= max(start, 1)) & (idxs < end)]
        trades, open_exits = [], []
        skipped = dict(kill_zone=0, mtf=0, bias=0, confidence=0, grade=0, position_open=0, cost=0, data_gap=0, bad_atr=0)
        total = max(1, len(idxs)); cum = 0.0
        for q, j in enumerate(idxs):
            if cancel and q % 200 == 0: cancel()
            d = int(sig.direction[j]); e = j + 1
            if e >= max_exit_bar:
                continue
            T = self.t[j] + self.bar_ns
            dt_ns = self.t[e] - self.t[j]
            if dt_ns > 2 * self.bar_ns:
                is_weekend_gap = False
                if cfg.allow_session_gaps:
                    # Expected FX/metals weekend closure (Fri -> Sun/Mon, <= 60h) or daily/weekly calendar closure
                    ts_j = pd.Timestamp(int(self.t[j]), tz="UTC")
                    ts_e = pd.Timestamp(int(self.t[e]), tz="UTC")
                    if self.bar_ns >= 86_400 * 10**9:
                        is_weekend_gap = dt_ns <= 4 * 86_400 * 10**9
                    elif ts_j.dayofweek == 4 and ts_e.dayofweek in (6, 0) and dt_ns <= 60 * 3_600 * 10**9:
                        is_weekend_gap = True
                if not is_weekend_gap:
                    skipped["data_gap"] += 1; continue
            if cfg.enforce_kill_zones and not self.kz_ok(j): skipped["kill_zone"] += 1; continue
            if cfg.use_mtf and not self.mtf_ok(d, T): skipped["mtf"] += 1; continue
            if cfg.use_bias and not self.bias_ok(d, T): skipped["bias"] += 1; continue
            if sig.conf[j] < cfg.min_confidence: skipped["confidence"] += 1; continue
            if sig.grade[j] < cfg.min_grade_rank: skipped["grade"] += 1; continue
            open_exits = [x for x in open_exits if x >= e]
            if len(open_exits) >= cfg.max_open: skipped["position_open"] += 1; continue
            rd = sig.risk_dist[j]
            r = float(rd) if np.isfinite(rd) else float(self.ATR[j] * cfg.sl_mult)
            if not np.isfinite(r) or r <= 0: skipped["bad_atr"] += 1; continue
            entry = self.O[e]
            fr = min(e + cfg.lookahead, max_exit_bar)
            frict = (self.SP[e] * (1 + cfg.slippage_frac) + cfg.commission_px) if cfg.apply_costs else 0.0
            if frict / r > cfg.max_cost_r: skipped["cost"] += 1; continue
            gross, outcome, used, nst, exit_px, mae_r, mfe_r = simulate_exit_detail(
                self.O[e:fr], self.H[e:fr], self.L[e:fr], self.C[e:fr], d, entry, r, stages, cfg.gap_fills
            )
            cost_r = cfg.cost_mult * frict / r
            exit_bar = min(e + used - 1, self.n - 1)
            open_exits.append(e + used - 1)
            net = gross - cost_r; cum += net
            sl_price = round(float(entry - d * r), 6)
            lots = round(float((self.deposit * cfg.risk_per_trade) / (r * self.contract_size)), 4) if self.contract_size else None
            trades.append({
                "i": int(j), "e": int(e), "xb": int(exit_bar),
                "t": int(self.t[e]), "x": int(self.t[exit_bar]),
                "d": d, "r": round(net, 4), "rg": round(gross, 4), "c": round(cost_r, 4),
                "o": outcome, "cf": float(sig.conf[j]), "g": int(sig.grade[j]),
                "rg_": int(self.regime[j]), "bars": int(used),
                "ep": round(float(entry), 6), "xp": round(float(exit_px), 6),
                "sl": sl_price, "sl_dist": round(float(r), 6),
                "mae_r": round(float(mae_r), 4), "mfe_r": round(float(mfe_r), 4),
                "size": lots, "sym": self.symbol,
            })
            if on_progress and (q % max(1, total // 40) == 0):
                on_progress(q / total, len(trades), cum)
        return {"trades": trades, "skipped": skipped, "cfg": cfg}

# ── metrics ──────────────────────────────────────────────────────────────────
def _iso(ns): return pd.Timestamp(int(ns), tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")

def _compute_mtm_stats(trades, ctx, risk: float):
    """Bar-by-bar mark-to-market equity stats using open trades across bar closes."""
    n_bars = ctx.n
    if n_bars < 2 or not trades:
        return None
    eq_close = np.zeros(n_bars, dtype=float)
    realized_by_bar = np.zeros(n_bars, dtype=float)
    open_float = np.zeros(n_bars, dtype=float)
    worst_bar_float = np.zeros(n_bars, dtype=float)
    for t in trades:
        eb = int(t.get("e", int(t["i"]) + 1))
        xb = int(t.get("xb", min(n_bars - 1, eb + max(0, int(t.get("bars", 1)) - 1))))
        xb = max(eb, min(n_bars - 1, xb))
        realized_by_bar[xb] += float(t["r"])
        ep = float(t.get("ep") or ctx.O[eb])
        rd = float(t.get("sl_dist") or 0.0)
        d = int(t["d"])
        if rd > 0 and xb > eb:
            # Floating unrealized R while trade is open prior to exit bar xb
            sl = slice(eb, xb)
            flt_c = d * (ctx.C[sl] - ep) / rd
            open_float[sl] += flt_c
            adv_px = ctx.L[sl] if d > 0 else ctx.H[sl]
            worst_bar_float[sl] += d * (adv_px - ep) / rd
    realized_cum = np.cumsum(realized_by_bar)
    eq_close = realized_cum + open_float
    eq_low = realized_cum + np.minimum(open_float, worst_bar_float)
    eq_low[0] = min(0.0, eq_low[0])
    peak = np.maximum.accumulate(np.maximum(eq_close, 0.0))
    mtm_dd_r = float(np.max(peak - np.minimum(eq_close, eq_low)))
    ts_days = pd.to_datetime(ctx.t, unit="ns", utc=True).normalize()
    s_eq = pd.Series(eq_close * risk, index=ts_days).groupby(level=0).last()
    s_ret = s_eq.diff().fillna(s_eq.iloc[0])
    if len(s_ret) > 5:
        s_ret = s_ret[s_ret.index.dayofweek < 5]
    mtm_sd = float(s_ret.std(ddof=1)) if len(s_ret) > 1 else 0.0
    mtm_sharpe = float(s_ret.mean() / mtm_sd * np.sqrt(252)) if mtm_sd > 0 else 0.0
    down = s_ret[s_ret < 0]
    down_dev = float(np.sqrt(np.mean(down ** 2))) if len(down) > 0 else 0.0
    mtm_sortino = float(s_ret.mean() / down_dev * np.sqrt(252)) if down_dev > 0 else (99.0 if s_ret.mean() > 0 else 0.0)
    return {
        "mtm_max_dd_r": round(mtm_dd_r, 3),
        "mtm_max_dd_pct": round(mtm_dd_r * risk * 100.0, 2),
        "mtm_sharpe": round(mtm_sharpe, 2),
        "mtm_sortino": round(mtm_sortino, 2),
    }

def summarize(trades, risk=S.RISK_PER_TRADE, curve_points=200, ctx=None):
    n = len(trades)
    if n == 0:
        return {"trades": 0, "expectancy_r": 0.0, "total_r": 0.0, "profit_factor": 0.0, "win_rate": 0.0,
                "return_pct": 0.0, "max_dd_pct": 0.0, "max_dd_r": 0.0, "sharpe": 0.0, "t_stat": 0.0,
                "avg_cost_r": 0.0, "expectancy_gross_r": 0.0, "equity": [],
                "cagr_pct": 0.0, "calmar": 0.0, "sortino": 0.0, "exposure_pct": 0.0,
                "avg_bars_held": 0.0, "avg_mae_r": 0.0, "avg_mfe_r": 0.0,
                "mtm_max_dd_r": 0.0, "mtm_max_dd_pct": 0.0, "mtm_sharpe": 0.0, "yearly_breakdown": {}}
    r = np.array([t["r"] for t in trades]); rg = np.array([t["rg"] for t in trades])
    order = np.argsort([t["x"] for t in trades], kind="stable"); ro = r[order]
    cum = np.cumsum(ro); peak = np.maximum.accumulate(np.maximum(cum, 0)); dd_r = float((peak - cum).max())
    gp, gl = r[r > 0].sum(), -r[r < 0].sum()
    sd = r.std(ddof=1) if n > 1 else 0.0
    xs = pd.to_datetime([trades[i]["x"] for i in order], unit="ns", utc=True).normalize()
    daily = pd.Series(ro * risk, index=xs).groupby(level=0).sum()
    if len(daily) > 1:
        full = daily.reindex(pd.date_range(daily.index.min(), daily.index.max(), freq="D", tz="UTC"), fill_value=0.0)
        full = full[full.index.dayofweek < 5] if len(full) > 5 else full
        sharpe = float(full.mean() / full.std(ddof=1) * np.sqrt(252)) if full.std(ddof=1) > 0 else 0.0
        down = full[full < 0]
        down_dev = float(np.sqrt(np.mean(down ** 2))) if len(down) > 0 else 0.0
        sortino = float(full.mean() / down_dev * np.sqrt(252)) if down_dev > 0 else (99.0 if full.mean() > 0 else 0.0)
    else:
        sharpe = 0.0; sortino = 0.0
    step = max(1, len(cum) // curve_points)
    curve = [[_iso(trades[order[i]]["x"]), round(float(cum[i]), 3)] for i in range(0, len(cum), step)]
    if curve[-1][1] != round(float(cum[-1]), 3): curve.append([_iso(trades[order[-1]]["x"]), round(float(cum[-1]), 3)])
    streak = cur = 0
    for v in ro:
        cur = cur + 1 if v <= 0 else 0; streak = max(streak, cur)

    # Extended institutional metrics: CAGR, Calmar, exposure %, MAE/MFE, yearly stats, optional MTM
    return_pct_val = round(float(r.sum() * risk * 100), 2)
    t_min = min(t["t"] for t in trades)
    x_max = max(t["x"] for t in trades)
    span_ns = (int(ctx.t[-1]) - int(ctx.t[0])) if (ctx is not None and ctx.n > 1) else max(1, x_max - t_min)
    span_days = max(1.0, span_ns / (86_400.0 * 1e9))
    tot_frac = float(r.sum() * risk)
    if span_days >= 7.0:
        if 1.0 + tot_frac > 0:
            cagr_pct = ((1.0 + tot_frac) ** (365.25 / span_days) - 1.0) * 100.0
        else:
            cagr_pct = -100.0
    else:
        cagr_pct = 0.0

    # Time-in-market via merged holding intervals
    intervals = sorted((int(t["t"]), int(t["x"])) for t in trades)
    active_ns = 0
    cur_s, cur_e = intervals[0]
    for s0, e0 in intervals[1:]:
        if s0 <= cur_e:
            cur_e = max(cur_e, e0)
        else:
            active_ns += max(0, cur_e - cur_s); cur_s, cur_e = s0, e0
    active_ns += max(0, cur_e - cur_s)
    exposure_pct = min(100.0, (active_ns / max(1, span_ns)) * 100.0)

    # Yearly breakdown
    yearly = {}
    years = pd.to_datetime([t["x"] for t in trades], unit="ns", utc=True).year
    for y in sorted(set(int(yy) for yy in years)):
        yt = [t for t, yy in zip(trades, years) if int(yy) == y]
        yr = np.array([t["r"] for t in yt])
        yearly[str(y)] = {
            "trades": len(yt),
            "win_rate": round(float((yr > 0).mean() * 100), 2),
            "total_r": round(float(yr.sum()), 3),
            "return_pct": round(float(yr.sum() * risk * 100), 2),
        }

    mtm = _compute_mtm_stats(trades, ctx, risk) if ctx is not None else None
    eff_dd_pct = (mtm["mtm_max_dd_pct"] if mtm and mtm["mtm_max_dd_pct"] > 0 else (dd_r * risk * 100))
    calmar = (cagr_pct / eff_dd_pct) if eff_dd_pct > 0 else 0.0

    out = {"trades": n, "win_rate": round(float((r > 0).mean() * 100), 2), "expectancy_r": round(float(r.mean()), 4),
           "expectancy_gross_r": round(float(rg.mean()), 4), "avg_cost_r": round(float(np.mean([t["c"] for t in trades])), 4),
           "total_r": round(float(r.sum()), 3), "profit_factor": round(float(gp / gl), 3) if gl > 0 else 999.0,
           "return_pct": return_pct_val, "max_dd_r": round(dd_r, 3),
           "max_dd_pct": round(dd_r * risk * 100, 2), "sharpe": round(sharpe, 2),
           "t_stat": round(float(r.mean() / (sd / np.sqrt(n))), 2) if sd > 0 else 0.0,
           "avg_win_r": round(float(r[r > 0].mean()), 3) if (r > 0).any() else 0.0,
           "avg_loss_r": round(float(r[r <= 0].mean()), 3) if (r <= 0).any() else 0.0,
           "longest_losing_streak": int(streak), "equity": curve,
           "cagr_pct": round(float(cagr_pct), 2),
           "calmar": round(float(calmar), 2),
           "sortino": round(float(sortino), 2),
           "exposure_pct": round(float(exposure_pct), 2),
           "avg_bars_held": round(float(np.mean([t.get("bars", 0) for t in trades])), 2),
           "avg_mae_r": round(float(np.mean([t.get("mae_r", 0.0) for t in trades])), 4),
           "avg_mfe_r": round(float(np.mean([t.get("mfe_r", 0.0) for t in trades])), 4),
           "mtm_max_dd_r": mtm["mtm_max_dd_r"] if mtm else None,
           "mtm_max_dd_pct": mtm["mtm_max_dd_pct"] if mtm else None,
           "mtm_sharpe": mtm["mtm_sharpe"] if mtm else None,
           "yearly_breakdown": yearly}
    return out
