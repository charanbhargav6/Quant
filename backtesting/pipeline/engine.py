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
import re
from dataclasses import dataclass, field, replace
import numpy as np
import pandas as pd
from . import settings as S
from .gates import get_struct_dir as _get_struct_dir, in_kill_zone as _in_kill_zone
from .strategies import Strategy, Signals, has_custom_execution_fields, split_aux_and_tf_data, _filter_htf_by_cutoff, _norm_tf

_APPROX_USD_PER_CCY = {
    "USD": 1.0,
    "EUR": 1.08,
    "GBP": 1.27,
    "AUD": 0.65,
    "NZD": 0.60,
    "CHF": 1.13,
    "CAD": 0.73,
    "JPY": 1.0 / 150.0,
    "SGD": 0.74,
    "HKD": 1.0 / 7.8,
    "NOK": 0.095,
    "SEK": 0.096,
    "MXN": 0.052,
    "ZAR": 0.055,
    "TRY": 0.030,
    "CNH": 0.138,
    "CNY": 0.138,
}


def quote_to_account_rate(symbol: str, entry_px: float, explicit_rate=None, peer_prices: dict = None) -> float:
    """Convert 1 unit of instrument quote currency into USD account currency."""
    if explicit_rate is not None and float(explicit_rate) > 0:
        return float(explicit_rate)
    sym_u = str(symbol or "").upper().strip()
    for sfx in ("=X", "/", "-", "#"):
        sym_u = sym_u.replace(sfx, "")
    sym_u = re.sub(r"\.(M|R|PRO|RAW|ECN)$", "", sym_u)
    if sym_u.endswith(("USDT", "USDC")):
        return 1.0
    if len(sym_u) == 6 and sym_u.isalpha():
        base, quote = sym_u[:3], sym_u[3:6]
        if quote == "USD":
            return 1.0
        if base == "USD":
            return (1.0 / float(entry_px)) if entry_px > 0 else 1.0
        if peer_prices:
            p_uq = peer_prices.get(f"USD{quote}")
            if p_uq is not None and float(p_uq) > 0:
                return 1.0 / float(p_uq)
            p_qu = peer_prices.get(f"{quote}USD")
            if p_qu is not None and float(p_qu) > 0:
                return float(p_qu)
        if base in _APPROX_USD_PER_CCY and entry_px > 0:
            return _APPROX_USD_PER_CCY[base] / float(entry_px)
        if quote in _APPROX_USD_PER_CCY:
            return _APPROX_USD_PER_CCY[quote]
    return 1.0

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
    reverse_on_signal: bool = False
    eod_flatten: bool = False
    pending_ttl_bars: int = 10
    ask_short_triggers: bool = S.ASK_SHORT_TRIGGERS
    use_exit_spread: bool = S.USE_EXIT_SPREAD
    use_spread_max: bool = False
    swap_long_per_day_r: float = S.SWAP_LONG_R_DAY
    swap_short_per_day_r: float = S.SWAP_SHORT_R_DAY
    triple_wednesday_swap: bool = S.TRIPLE_WED_SWAP
    sizing_mode: str = "additive_r"       # "additive_r" (default/legacy) or "compounding"
    quote_ccy_rate: float = None        # quote->account FX rate (None => auto: 1/px for USD-base FX, else 1.0)
    max_vol_participation: float = 0.0  # >0 caps lot size as fraction of bar volume
    volume_min: float = 0.01
    volume_step: float = 0.01
    volume_max: float = 100.0
    enforce_lookahead_with_strategy_exit: bool = False
    enforce_econ_blackout: bool = False
    econ_before_min: int = 30
    econ_after_min: int = 30

def _is_live_resolvable_aux_symbol(sym: str) -> bool:
    try:
        from config.config import INSTRUMENTS
        if sym in INSTRUMENTS:
            return True
    except Exception:
        pass
    try:
        from brokers.mt5_agent import SYMBOL_MAP
        if sym in SYMBOL_MAP:
            return True
    except Exception:
        pass
    return False


def detect_live_parity(strategy: Strategy, sig: Signals, cfg: SimConfig, aux_data: dict = None) -> tuple[bool, list[str]]:
    """
    Determine whether this backtest run uses ONLY execution capabilities mirrored
    in the live trading engine, or must be marked backtest_only (deployable=False).

    TradingLoop + MT5Agent support strategy risk_dist, tp_dist, exit_signal,
    exit_stop_px, trail_atr_mult, max_hold_bars, eod_flatten, limit/stop orders,
    size_mult, and live AUX_SYMBOLS via generate_with_context(). Remaining
    backtest-only features are reverse_on_signal, non-additive sizing modes,
    and undeclared/non-live multi_asset_context.
    """
    reasons: list[str] = []
    if getattr(strategy, "ALLOW_REVERSAL", False) or cfg.reverse_on_signal:
        reasons.append("reverse_on_signal")
    if getattr(cfg, "sizing_mode", "additive_r") != "additive_r":
        reasons.append(f"sizing_mode:{cfg.sizing_mode}")
    if sig.alt_order_type is not None and np.any(sig.alt_order_type != 0):
        reasons.append("oco_bracket")
    non_cal_aux = {
        k: v for k, v in (aux_data or {}).items()
        if k != "econ_events" and not (isinstance(k, str) and k.startswith("__tf__:"))
    }
    declared_tfs = tuple(
        _norm_tf(t, str(t or "").strip().lower())
        for t in (getattr(strategy, "AUX_TIMEFRAMES", ()) or ())
        if str(t or "").strip()
    )
    tf_keys = [
        _norm_tf(k.split(":", 1)[1], k.split(":", 1)[1].strip().lower())
        for k in (aux_data or {})
        if isinstance(k, str) and k.startswith("__tf__:")
    ]
    if any(tf not in S.BAR_MINUTES_MAP for tf in (*declared_tfs, *tf_keys)):
        reasons.append("unsupported_aux_timeframe")
    declared_aux = tuple(getattr(strategy, "AUX_SYMBOLS", ()) or ())
    if declared_aux or non_cal_aux:
        aux_keys = tuple(non_cal_aux.keys())
        has_declared_live_aux = bool(declared_aux) and all(_is_live_resolvable_aux_symbol(s) for s in declared_aux)
        keys_match_live = (not aux_keys) or all(_is_live_resolvable_aux_symbol(k) for k in aux_keys)
        if not (has_declared_live_aux and keys_match_live):
            reasons.append("multi_asset_context")
    return (len(reasons) == 0), sorted(set(reasons))

def _count_rollover_days(entry_ns: int, exit_ns: int, triple_wed: bool = True) -> float:
    """Count UTC midnight rollover events between entry and exit (3x for Wednesday FX rollover)."""
    if exit_ns <= entry_ns:
        return 0.0
    d_start = pd.Timestamp(int(entry_ns), tz="UTC").normalize()
    d_end = pd.Timestamp(int(exit_ns), tz="UTC").normalize()
    if d_end <= d_start:
        return 0.0
    days = pd.date_range(d_start, d_end - pd.Timedelta(days=1), freq="D", tz="UTC")
    total = 0.0
    for dt in days:
        total += 3.0 if (triple_wed and dt.dayofweek == 2) else 1.0
    return total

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
                 bar_minutes: int = None, d1_mode: str = None, aux_data: dict = None,
                 meta: dict = None):
        self.df = df.reset_index(drop=True); self.symbol = symbol; self.strategy = strategy
        self.deposit = float(deposit) if deposit is not None else 10000.0
        self.leverage = int(leverage) if leverage is not None else 100
        self.d1_mode = d1_mode or S.D1_ROLLOVER_MODE
        self.aux_data = dict(aux_data) if aux_data else None
        self.meta = dict(meta) if isinstance(meta, dict) else {}
        d = self.df; self.n = len(d)
        self.t = _ns(d["time"]); self.O = d["open"].to_numpy(float); self.H = d["high"].to_numpy(float)
        self.L = d["low"].to_numpy(float); self.C = d["close"].to_numpy(float)
        self.VOL = (d["volume"].to_numpy(float) if "volume" in d else np.zeros(self.n))
        self.SP = (d["spread"].to_numpy(float) if "spread" in d else np.zeros(self.n))
        self.SP_MAX = (d["spread_max"].to_numpy(float) if "spread_max" in d else None)
        self.BAR_SLIPPAGE = (d["slippage"].to_numpy(float) if "slippage" in d else None)
        nz_sp = self.SP[self.SP > 0]
        med_c = float(np.nanmedian(self.C)) if self.n else 0.0
        if len(nz_sp) and med_c > 0 and float(np.median(nz_sp)) > 0.02 * med_c:
            raise ValueError(
                f"Spread values (median={float(np.median(nz_sp)):.4g}) exceed 2% of price ({med_c:.4g}); "
                "convert MT5 points to price units before backtesting."
            )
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
            reverse_on_signal=bool(getattr(strategy, "ALLOW_REVERSAL", False)),
            eod_flatten=bool(getattr(strategy, "EOD_FLATTEN", False)),
            pending_ttl_bars=int(getattr(strategy, "PENDING_TTL_BARS", 10)),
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
        self.stages = (
            [(float(s[0]), float(s[1]), float(s[2])) for s in strategy.PARTIAL_STAGES]
            if getattr(strategy, "PARTIAL_STAGES", None) is not None
            else [(float(s["r_level"]), s["close_pct"] / 100.0, _parse_sl(s["sl_move_to"]))
                  for s in sorted(PARTIAL_BOOKING, key=lambda s: s["r_level"])]
        )
        rules = dict(getattr(strategy, "EXECUTION_RULES", {}) or {})
        if rules:
            valid_fields = {f for f in self.base_cfg.__dataclass_fields__}
            self.base_cfg = replace(self.base_cfg, **{k: v for k, v in rules.items() if k in valid_fields and v is not None})
        self._sig_cache = {}
        self._build_htf(); self._kz = None
        self.regime, self.regime_names = regime_labels(self.df, bar_minutes=self.bar_minutes)
        self._econ_ns = self._parse_econ_events(self.aux_data.get("econ_events") if self.aux_data else None)

    @staticmethod
    def _parse_econ_events(events) -> np.ndarray:
        if not events:
            return np.empty(0, dtype="int64")
        ts_list = []
        for ev in events:
            raw_ts = ev.get("event_utc") or ev.get("datetime") or ev.get("time_utc") if isinstance(ev, dict) else ev
            if not raw_ts:
                continue
            try:
                t = pd.Timestamp(raw_ts)
                if t.tzinfo is None:
                    t = t.tz_localize("UTC")
                else:
                    t = t.tz_convert("UTC")
                ts_list.append(int(t.as_unit("ns").value))
            except Exception:
                continue
        if not ts_list:
            return np.empty(0, dtype="int64")
        arr = np.asarray(sorted(set(ts_list)), dtype="int64")
        return arr

    def econ_blackout_ok(self, t_ns: int, before_min: int = 30, after_min: int = 30) -> bool:
        """Return True if timestamp ``t_ns`` is outside high-impact economic event blackout windows."""
        if self._econ_ns.size == 0:
            return True
        b_ns = int(before_min) * 60 * 10**9
        a_ns = int(after_min) * 60 * 10**9
        idx = int(np.searchsorted(self._econ_ns, t_ns))
        for cand in (idx - 1, idx):
            if 0 <= cand < len(self._econ_ns):
                ev_ns = int(self._econ_ns[cand])
                if (ev_ns - b_ns) <= t_ns <= (ev_ns + a_ns):
                    return False
        return True

    # ── causal higher-timeframe frames ──────────────────────────────────────
    def _build_htf(self):
        x = self.df.set_index("time")
        if "volume" not in x.columns:
            x["volume"] = x["tick_count"] if "tick_count" in x.columns else 0.0
        agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
        self.htf = {}
        for name, per in (("1h", "1h"), ("4h", "4h"), ("1d", "1D")):
            if name == "1d" and self.d1_mode == "broker":
                from .data_store import _resample_ohlcv
                fb = _resample_ohlcv(self.df, 1440, d1_mode="broker")
                fb["avail_ns"] = _ns(fb["time"]) + int(pd.Timedelta("1D").value)
                self.htf[name] = fb
            else:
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
            st_inst = self.strategy.with_params(**dict(key))
            if st_inst.uses_context():
                sym_cut = pd.Timestamp(int(self.t[-1]), tz="UTC") if len(self.t) else None
                close_cut = pd.Timestamp(int(self.t[-1]) + int(self.bar_ns), tz="UTC") if len(self.t) else None
                htf_clean = _filter_htf_by_cutoff(self.htf, close_cut)
                clean_aux, tf_map = split_aux_and_tf_data(self.aux_data, htf_clean, close_cutoff=close_cut, symbol_cutoff=sym_cut)
                primary_lbl = next((k for k, v in S.BAR_MINUTES_MAP.items() if int(v) == int(self.bar_minutes)), None)
                if primary_lbl:
                    tf_map.setdefault(primary_lbl, self.df)
                d_ctx = {"aux": clean_aux, "htf": htf_clean, "tf": tf_map, "symbol": self.symbol, "meta": self.meta}
                self._sig_cache[key] = st_inst.generate_with_context(self.df, d_ctx)
            else:
                self._sig_cache[key] = st_inst.generate(self.df)
        return self._sig_cache[key]

    def config(self, **over) -> SimConfig:
        return replace(self.base_cfg, **{k: v for k, v in over.items() if v is not None})

    def _passes_signal_gates(self, sig: Signals, cfg: SimConfig, j: int, e: int, d: int, skipped: dict) -> bool:
        dt_ns = self.t[e] - self.t[j]
        if dt_ns > 2 * self.bar_ns:
            is_weekend_gap = False
            if cfg.allow_session_gaps:
                ts_j = pd.Timestamp(int(self.t[j]), tz="UTC")
                ts_e = pd.Timestamp(int(self.t[e]), tz="UTC")
                if self.bar_ns >= 86_400 * 10**9:
                    is_weekend_gap = dt_ns <= max(4 * 86_400 * 10**9, 2 * self.bar_ns)
                elif ts_j.dayofweek == 4 and ts_e.dayofweek in (6, 0, 1) and dt_ns <= 84 * 3_600 * 10**9:
                    is_weekend_gap = True
                elif ts_j.date() != ts_e.date() and dt_ns <= 20 * 3_600 * 10**9:
                    is_weekend_gap = True
            if not is_weekend_gap:
                skipped["data_gap"] += 1
                return False
        T = self.t[j] + self.bar_ns
        if cfg.enforce_econ_blackout and not self.econ_blackout_ok(T, cfg.econ_before_min, cfg.econ_after_min):
            skipped["econ_blackout"] = skipped.get("econ_blackout", 0) + 1
            return False
        if cfg.enforce_kill_zones and not self.kz_ok(j): skipped["kill_zone"] += 1; return False
        if cfg.use_mtf and not self.mtf_ok(d, T): skipped["mtf"] += 1; return False
        if cfg.use_bias and not self.bias_ok(d, T): skipped["bias"] += 1; return False
        if sig.conf[j] < cfg.min_confidence: skipped["confidence"] += 1; return False
        if sig.grade[j] < cfg.min_grade_rank: skipped["grade"] += 1; return False
        return True

    def _run_general(self, sig: Signals, cfg: SimConfig, start: int, end: int, max_exit_bar: int,
                     stages: list, skipped: dict, on_progress=None, cancel=None):
        """
        Event-stepped conservative bar simulator supporting:
        - Strategy-defined exits (exit_signal), tp_dist, Chandelier/ATR trailing stops, EOD flatten, time stops
        - Pending limit/stop entries with TTL expiry, signal reversal, pyramiding up to max_open, size_mult
        - Asymmetric BID/ASK short triggers & exit-bar spread + rollover swap fees
        Conservative ambiguity rule: Stop Loss is ALWAYS evaluated BEFORE Take Profit on every bar,
        including the entry fill bar for pending limit/stop orders and EOD/timeout exit bars.
        """
        sp_arr = self.SP_MAX if (cfg.use_spread_max and self.SP_MAX is not None) else self.SP
        trades, open_pos, pending = [], [], []
        day_id = (self.t // (86_400 * 10**9)).astype(np.int64)
        ask_exit_mode = bool(cfg.apply_costs and (cfg.ask_short_triggers or cfg.use_exit_spread))
        use_ask_short = bool(cfg.apply_costs and cfg.ask_short_triggers)
        is_compound = (cfg.sizing_mode == "compounding")
        if is_compound and self.contract_size is None:
            raise ValueError(
                f"contract_size is required for compounding/margin sizing on {self.symbol}; refusing to guess default."
            )
        equity = float(self.deposit)

        def _quote_to_acct(entry_px: float) -> float:
            return quote_to_account_rate(self.symbol, entry_px, cfg.quote_ccy_rate)

        def _used_margin():
            if not is_compound or not self.contract_size:
                return 0.0
            return sum(
                p["lots"] * p["entry"] * self.contract_size * _quote_to_acct(p["entry"]) / max(1, self.leverage)
                for p in open_pos
            )

        def _alloc_lots(entry_px: float, r: float, sm: float, bar_vol: float = 0.0):
            q_rate = _quote_to_acct(entry_px)
            if not is_compound:
                l_val = round(float((self.deposit * cfg.risk_per_trade * sm) / (r * self.contract_size * q_rate)), 4) if self.contract_size else None
                return l_val, True
            if equity <= 0:
                return 0.0, False
            risk_usd = equity * cfg.risk_per_trade * sm
            raw_lots = risk_usd / (r * self.contract_size * q_rate)
            free_m = max(0.0, equity - _used_margin())
            max_margin_lots = (free_m * max(1, self.leverage)) / (max(1e-9, entry_px) * self.contract_size * q_rate)
            caps = [raw_lots, max_margin_lots, cfg.volume_max]
            if cfg.max_vol_participation > 0 and bar_vol > 0 and self.contract_size > 0:
                caps.append((bar_vol * cfg.max_vol_participation) / self.contract_size)
            capped = min(caps)
            step = max(1e-6, float(cfg.volume_step))
            lots = round(int(capped / step) * step, 6)
            if lots < cfg.volume_min:
                return 0.0, False
            return lots, True

        def _close_pos(pos, exit_bar: int, raw_exit_px: float, outcome: str, final_slice: float = None):
            nonlocal equity
            rem = pos["rem"]
            fill_px = float(raw_exit_px)
            add_r = rem * (pos["d"] * (fill_px - pos["entry"]) / pos["r"])
            realized_gross = pos["realized"] + add_r
            fill_weighted = pos["fill_w"] + rem * fill_px
            # Compute cost in price units without double-counting Ask spread
            eb = pos["e"]
            if cfg.apply_costs:
                if sig.slippage_px is not None and np.isfinite(sig.slippage_px[pos["j"]]):
                    slip_px = float(sig.slippage_px[pos["j"]])
                elif self.BAR_SLIPPAGE is not None:
                    slip_px = 0.5 * (float(self.BAR_SLIPPAGE[eb]) + float(self.BAR_SLIPPAGE[exit_bar]))
                else:
                    slip_px = 0.5 * cfg.slippage_frac * (sp_arr[eb] + sp_arr[exit_bar])
                extra_spread_px = 0.0
                if ask_exit_mode:
                    # Entry spread already paid in entry Ask for longs; exit Ask paid in raw_exit_px for shorts
                    frict_base = slip_px + cfg.commission_px
                    # If not ask_short_triggers, short raw_exit_px is Bid so charge exit spread explicitly
                    if pos["d"] < 0 and not cfg.ask_short_triggers and cfg.use_exit_spread:
                        frict_base += sp_arr[exit_bar]
                    if abs(cfg.cost_mult - 1.0) > 1e-12:
                        if pos["d"] > 0:
                            extra_spread_px = (cfg.cost_mult - 1.0) * sp_arr[eb]
                        elif cfg.ask_short_triggers:
                            extra_spread_px = (cfg.cost_mult - 1.0) * sp_arr[exit_bar]
                else:
                    frict_base = sp_arr[eb] + slip_px + cfg.commission_px
            else:
                frict_base = 0.0
                extra_spread_px = 0.0
            if cfg.apply_costs:
                swap_days = _count_rollover_days(self.t[eb], self.t[exit_bar], cfg.triple_wednesday_swap)
                swap_r = swap_days * (cfg.swap_long_per_day_r if pos["d"] > 0 else cfg.swap_short_per_day_r)
            else:
                swap_r = 0.0
            cost_r = (cfg.cost_mult * frict_base + extra_spread_px) / pos["r"] + swap_r
            sm = pos["size_mult"]
            lots = pos["lots"]
            q_rate = _quote_to_acct(pos["entry"]) if (is_compound and self.contract_size and lots is not None) else 1.0
            if is_compound and self.contract_size and lots is not None:
                pnl_usd = (realized_gross - cost_r) * pos["r"] * lots * self.contract_size * q_rate
                eq_before = max(1e-9, pos["eq_entry"])
                net_r = pnl_usd / max(1e-9, eq_before * cfg.risk_per_trade)
                equity = max(0.0, equity + pnl_usd)
                rg_out = (realized_gross * pos["r"] * lots * self.contract_size * q_rate) / max(1e-9, eq_before * cfg.risk_per_trade)
                c_out = (cost_r * pos["r"] * lots * self.contract_size * q_rate) / max(1e-9, eq_before * cfg.risk_per_trade)
            else:
                pnl_usd = None
                net_r = (realized_gross - cost_r) * sm
                rg_out = realized_gross * sm
                c_out = cost_r * sm
            tr_row = {
                "i": int(pos["j"]), "e": int(eb), "xb": int(exit_bar),
                "t": int(self.t[eb]), "x": int(self.t[exit_bar]),
                "d": int(pos["d"]), "r": round(net_r, 4), "rg": round(rg_out, 4),
                "c": round(c_out, 4), "o": outcome,
                "cf": float(sig.conf[pos["j"]]), "g": int(sig.grade[pos["j"]]),
                "rg_": int(self.regime[pos["j"]]), "bars": int(exit_bar - eb + 1),
                "ep": round(float(pos["entry"]), 6), "xp": round(float(fill_weighted), 6),
                "sl": round(float(pos["entry"] - pos["d"] * pos["r"]), 6),
                "sl_dist": round(float(pos["r"]), 6),
                "mae_r": round(float(pos["mae"]), 4), "mfe_r": round(float(pos["mfe"]), 4),
                "size": lots, "size_mult": round(float(sm), 4), "sym": self.symbol,
            }
            if is_compound:
                tr_row["pnl_usd"] = round(float(pnl_usd), 2)
                tr_row["equity_after"] = round(float(equity), 2)
                tr_row["eq_entry"] = round(float(pos["eq_entry"]), 2)
                tr_row["quote_ccy_rate"] = round(float(q_rate), 8)
            trades.append(tr_row)

        def _make_pos(j: int, e: int, d: int, entry_px: float, r: float, lots, tp_override: float = None):
            tp_d = tp_override if (tp_override is not None and np.isfinite(tp_override) and tp_override > 0) else (
                float(sig.tp_dist[j]) if (sig.tp_dist is not None and np.isfinite(sig.tp_dist[j]) and sig.tp_dist[j] > 0) else None
            )
            tr_m = float(sig.trail_atr_mult[j]) if (sig.trail_atr_mult is not None and np.isfinite(sig.trail_atr_mult[j]) and sig.trail_atr_mult[j] > 0) else 0.0
            explicit_mh = (sig.max_hold_bars is not None and np.isfinite(sig.max_hold_bars[j]) and sig.max_hold_bars[j] > 0)
            has_strat_exit = (
                (tp_d is not None) or (tr_m > 0)
                or (sig.exit_signal is not None) or (sig.exit_stop_px is not None)
                or cfg.reverse_on_signal
            )
            if explicit_mh:
                mh = int(sig.max_hold_bars[j])
            elif has_strat_exit and not cfg.enforce_lookahead_with_strategy_exit:
                mh = None  # let strategy exit / channel stop manage exit without arbitrary bar cutoff
            else:
                mh = cfg.lookahead
            eod = bool(cfg.eod_flatten or (sig.eod_flatten is not None and sig.eod_flatten[j] != 0))
            sm = float(sig.size_mult[j]) if (sig.size_mult is not None and np.isfinite(sig.size_mult[j]) and sig.size_mult[j] > 0) else 1.0
            return {
                "j": j, "e": e, "d": d, "entry": float(entry_px), "r": float(r),
                "rem": 1.0, "realized": 0.0, "fill_w": 0.0, "sl_r": -1.0,
                "trail_px": float(entry_px - d * r) if tr_m > 0 else None,
                "trail_mult": tr_m, "tp_px": float(entry_px + d * tp_d) if tp_d is not None else None,
                "trig": [False] * len(stages), "max_hold": mh, "eod": eod, "size_mult": sm,
                "lots": lots, "eq_entry": float(equity),
                "mae": 0.0, "mfe": 0.0, "just_filled": False,
            }

        b0 = max(start + 1, 2)
        total = max(1, max_exit_bar - b0)
        for step_idx, b in enumerate(range(b0, max_exit_bar)):
            if cancel and step_idx % 200 == 0:
                cancel()
            j = b - 1

            # 1) Causal strategy exit_signal from completed bar j executed at bar b open (also cancels matching pending orders)
            if sig.exit_signal is not None and sig.exit_signal[j] != 0:
                es = int(sig.exit_signal[j])
                if pending:
                    pending = [po for po in pending if not (es == 2 or es == po["d"])]
                if open_pos:
                    stay = []
                    for pos in open_pos:
                        if es == 2 or es == pos["d"]:
                            ask_o = sp_arr[b] if (use_ask_short and pos["d"] < 0) else 0.0
                            _close_pos(pos, b, self.O[b] + ask_o, "signal_exit")
                        else:
                            stay.append(pos)
                    open_pos = stay

            # 2) New signal generated on completed bar j (< end) -> market at O[b] or pending order
            if j < end and sig.direction[j] != 0:
                d_sig = int(sig.direction[j])
                if self._passes_signal_gates(sig, cfg, j, b, d_sig, skipped):
                    rd = sig.risk_dist[j]
                    r = float(rd) if np.isfinite(rd) else float(self.ATR[j] * cfg.sl_mult)
                    if not np.isfinite(r) or r <= 0:
                        skipped["bad_atr"] += 1
                    else:
                        frict_est = (sp_arr[b] * (1 + cfg.slippage_frac) + cfg.commission_px) if cfg.apply_costs else 0.0
                        if frict_est / r > cfg.max_cost_r:
                            skipped["cost"] += 1
                        else:
                            otype = int(sig.order_type[j]) if sig.order_type is not None else 0
                            lpx = float(sig.limit_price[j]) if (sig.limit_price is not None and np.isfinite(sig.limit_price[j])) else np.nan
                            if otype in (1, 2) and np.isfinite(lpx):
                                a_otype = int(sig.alt_order_type[j]) if sig.alt_order_type is not None else 0
                                a_lpx = float(sig.alt_limit_price[j]) if (sig.alt_limit_price is not None and np.isfinite(sig.alt_limit_price[j])) else np.nan
                                has_alt = (a_otype in (1, 2) and np.isfinite(a_lpx))
                                oco_id = (j + 1) if has_alt else None
                                pending.append({"j": j, "d": d_sig, "otype": otype, "px": lpx, "r": r, "tp": None, "oco": oco_id, "exp": b + cfg.pending_ttl_bars - 1})
                                if has_alt:
                                    a_rd = float(sig.alt_risk_dist[j]) if (sig.alt_risk_dist is not None and np.isfinite(sig.alt_risk_dist[j]) and sig.alt_risk_dist[j] > 0) else r
                                    a_tp = float(sig.alt_tp_dist[j]) if (sig.alt_tp_dist is not None and np.isfinite(sig.alt_tp_dist[j]) and sig.alt_tp_dist[j] > 0) else None
                                    pending.append({"j": j, "d": -d_sig, "otype": a_otype, "px": a_lpx, "r": a_rd, "tp": a_tp, "oco": oco_id, "exp": b + cfg.pending_ttl_bars - 1})
                            else:
                                if cfg.reverse_on_signal and open_pos:
                                    stay = []
                                    for pos in open_pos:
                                        if pos["d"] == -d_sig:
                                            ask_o = sp_arr[b] if (use_ask_short and pos["d"] < 0) else 0.0
                                            _close_pos(pos, b, self.O[b] + ask_o, "reversal")
                                        else:
                                            stay.append(pos)
                                    open_pos = stay
                                if len(open_pos) >= cfg.max_open:
                                    skipped["position_open"] += 1
                                else:
                                    ent = self.O[b] + (sp_arr[b] if (d_sig > 0 and ask_exit_mode) else 0.0)
                                    sm_v = float(sig.size_mult[j]) if (sig.size_mult is not None and np.isfinite(sig.size_mult[j]) and sig.size_mult[j] > 0) else 1.0
                                    lots, ok_margin = _alloc_lots(ent, r, sm_v, float(self.VOL[b]))
                                    if not ok_margin:
                                        skipped["margin"] = skipped.get("margin", 0) + 1
                                    else:
                                        open_pos.append(_make_pos(j, b, d_sig, ent, r, lots))

            # 3) Check pending limit / stop orders on bar b
            next_pending = []
            filled_oco = set()
            for po in pending:
                if b > po["exp"]:
                    continue
                if po.get("oco") is not None and po["oco"] in filled_oco:
                    continue
                pd_, ot, px = po["d"], po["otype"], po["px"]
                filled_px = None
                ask_b = sp_arr[b] if (pd_ > 0 and ask_exit_mode) else 0.0
                if ot == 1:  # Limit order
                    if pd_ > 0 and (self.L[b] + ask_b) <= px:
                        filled_px = min(self.O[b] + ask_b, px)
                    elif pd_ < 0 and self.H[b] >= px:
                        filled_px = max(self.O[b], px)
                elif ot == 2:  # Stop order
                    if pd_ > 0 and (self.H[b] + ask_b) >= px:
                        filled_px = max(self.O[b] + ask_b, px)
                    elif pd_ < 0 and self.L[b] <= px:
                        filled_px = min(self.O[b], px)
                if filled_px is not None:
                    if cfg.reverse_on_signal and open_pos:
                        stay = []
                        for pos in open_pos:
                            if pos["d"] == -pd_:
                                ask_o = sp_arr[b] if (use_ask_short and pos["d"] < 0) else 0.0
                                _close_pos(pos, b, filled_px + ask_o if pd_ < 0 else filled_px, "reversal")
                            else:
                                stay.append(pos)
                        open_pos = stay
                    if len(open_pos) >= cfg.max_open:
                        skipped["position_open"] += 1
                    else:
                        sm_v = float(sig.size_mult[po["j"]]) if (sig.size_mult is not None and np.isfinite(sig.size_mult[po["j"]]) and sig.size_mult[po["j"]] > 0) else 1.0
                        lots, ok_margin = _alloc_lots(filled_px, po["r"], sm_v, float(self.VOL[b]))
                        if not ok_margin:
                            skipped["margin"] = skipped.get("margin", 0) + 1
                        else:
                            pos_new = _make_pos(po["j"], b, pd_, filled_px, po["r"], lots, tp_override=po.get("tp"))
                            pos_new["just_filled"] = True
                            open_pos.append(pos_new)
                            if po.get("oco") is not None:
                                filled_oco.add(po["oco"])
                else:
                    next_pending.append(po)
            pending = [po for po in next_pending if not (po.get("oco") is not None and po["oco"] in filled_oco)]

            # 4) Manage open positions across bar b (CONSERVATIVE: STOP BEFORE TARGET)
            still_open = []
            is_eod_bar = (b + 1 >= max_exit_bar) or (day_id[b + 1] != day_id[b])
            for pos in open_pos:
                d = pos["d"]; r = pos["r"]; ent = pos["entry"]
                ask_off = sp_arr[b] if (use_ask_short and d < 0) else 0.0
                fav_px = self.H[b] if d > 0 else (self.L[b] + ask_off)
                adv_px = self.L[b] if d > 0 else (self.H[b] + ask_off)
                pos["mfe"] = max(pos["mfe"], float(d * (fav_px - ent) / r))
                pos["mae"] = min(pos["mae"], float(d * (adv_px - ent) / r))

                stop_px = ent + d * pos["sl_r"] * r
                if pos["trail_px"] is not None:
                    stop_px = max(stop_px, pos["trail_px"]) if d > 0 else min(stop_px, pos["trail_px"])

                # Optional causal exit/channel stop level known at bar j = b - 1
                used_exit_stop = False
                if sig.exit_stop_px is not None and np.isfinite(sig.exit_stop_px[j]):
                    c_stop = float(sig.exit_stop_px[j])
                    if d > 0 and c_stop > stop_px:
                        stop_px = c_stop; used_exit_stop = True
                    elif d < 0 and c_stop < stop_px:
                        stop_px = c_stop; used_exit_stop = True

                stopped = (self.L[b] <= stop_px) if d > 0 else ((self.H[b] + ask_off) >= stop_px)
                if stopped:
                    if pos["just_filled"]:
                        fill_px = stop_px  # intrabar pending fill cannot gap-open through stop before fill
                    else:
                        o_eff = self.O[b] + ask_off
                        gapped = (o_eff <= stop_px) if d > 0 else (o_eff >= stop_px)
                        fill_px = o_eff if (cfg.gap_fills and gapped) else stop_px
                    if used_exit_stop:
                        out_lbl = str(getattr(self.strategy, "EXIT_STOP_LABEL", "channel_exit"))
                    else:
                        out_lbl = "trailing_sl" if (pos["trail_px"] is not None or pos["sl_r"] > -0.999) else "sl"
                    _close_pos(pos, b, fill_px, out_lbl)
                    continue

                # Skip legacy partial ladder if strategy relies solely on exit_signal / channel exit / trailing
                use_legacy_stages = (
                    (sig.exit_signal is None or not np.any(sig.exit_signal != 0))
                    and (sig.exit_stop_px is None or not np.any(np.isfinite(sig.exit_stop_px)))
                    and (pos["trail_mult"] <= 0)
                )
                if pos["tp_px"] is not None:
                    tp_hit = (self.H[b] >= pos["tp_px"]) if d > 0 else ((self.L[b] + ask_off) <= pos["tp_px"])
                    if tp_hit:
                        _close_pos(pos, b, pos["tp_px"], "tp")
                        continue
                elif use_legacy_stages:
                    for idx_s, (lv, frac, slt) in enumerate(stages):
                        if pos["trig"][idx_s]: continue
                        tgt = ent + d * lv * r
                        hit = (self.H[b] >= tgt) if d > 0 else ((self.L[b] + ask_off) <= tgt)
                        if hit:
                            pos["trig"][idx_s] = True
                            pos["realized"] += frac * lv
                            pos["rem"] -= frac
                            pos["fill_w"] += frac * float(tgt)
                            pos["sl_r"] = slt
                    if pos["rem"] <= 1e-9:
                        _close_pos(pos, b, pos["fill_w"], "full_target")
                        continue

                pos["just_filled"] = False
                # Causal trailing ratchet at bar b close for bar b+1
                if pos["trail_mult"] > 0:
                    cand = (self.C[b] - pos["trail_mult"] * self.ATR[b]) if d > 0 else (self.C[b] + pos["trail_mult"] * self.ATR[b])
                    pos["trail_px"] = max(pos["trail_px"], cand) if d > 0 else min(pos["trail_px"], cand)

                held = b - pos["e"] + 1
                if pos["eod"] and is_eod_bar:
                    _close_pos(pos, b, self.C[b] + ask_off, "eod_flatten")
                elif pos["max_hold"] is not None and held >= pos["max_hold"]:
                    _close_pos(pos, b, self.C[b] + ask_off, "timeout")
                elif b + 1 >= max_exit_bar:
                    _close_pos(pos, b, self.C[b] + ask_off, "end_of_data")
                else:
                    still_open.append(pos)
            open_pos = still_open

            if on_progress and (step_idx % max(1, total // 40) == 0):
                on_progress(step_idx / total, len(trades), sum(t["r"] for t in trades))

        live_parity, unsupported = detect_live_parity(self.strategy, sig, cfg, self.aux_data)
        out = {"trades": trades, "skipped": skipped, "cfg": cfg,
               "live_parity": live_parity, "unsupported_live_features": unsupported}
        if is_compound:
            out["ending_equity"] = round(equity, 2)
            out["compounded_return_pct"] = round(((equity - self.deposit) / max(1e-9, self.deposit)) * 100.0, 2)
        return out

    # ── the simulation ──────────────────────────────────────────────────────
    def run(self, params=None, start=0, end=None, exit_end=None, on_progress=None, cancel=None, **over):
        params = params or {}
        cfg = self.config(**{**{k: params[k] for k in UNIVERSAL if k in params}, **over})
        sig = self.signals(params)
        end = self.n - 6 if end is None else min(end, self.n - 6)
        max_exit_bar = self.n if exit_end is None else min(int(exit_end), self.n)
        stages = [(lv * cfg.tp_scale, fr, s * cfg.tp_scale) for lv, fr, s in self.stages] if cfg.tp_scale != 1.0 else self.stages
        skipped = dict(kill_zone=0, mtf=0, bias=0, confidence=0, grade=0, position_open=0, cost=0, data_gap=0, bad_atr=0)

        live_parity, unsupported = detect_live_parity(self.strategy, sig, cfg, self.aux_data)
        custom_exec = has_custom_execution_fields(sig)
        need_general = (
            (not live_parity)
            or bool(custom_exec)
            or cfg.eod_flatten
            or (sig.slippage_px is not None and np.any(np.isfinite(sig.slippage_px)))
            or cfg.ask_short_triggers or cfg.use_exit_spread or cfg.use_spread_max
            or cfg.swap_long_per_day_r != 0.0 or cfg.swap_short_per_day_r != 0.0
        )
        if need_general:
            return self._run_general(sig, cfg, start, end, max_exit_bar, stages, skipped, on_progress, cancel)

        idxs = np.flatnonzero(sig.direction != 0); idxs = idxs[(idxs >= max(start, 1)) & (idxs < end)]
        trades, open_exits = [], []
        total = max(1, len(idxs)); cum = 0.0
        for q, j in enumerate(idxs):
            if cancel and q % 200 == 0: cancel()
            d = int(sig.direction[j]); e = j + 1
            if e >= max_exit_bar:
                continue
            if not self._passes_signal_gates(sig, cfg, j, e, d, skipped):
                continue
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
        return {"trades": trades, "skipped": skipped, "cfg": cfg,
                "live_parity": live_parity, "unsupported_live_features": unsupported}

# ── metrics ──────────────────────────────────────────────────────────────────
def _iso(ns): return pd.Timestamp(int(ns), tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ")

def _accumulate_mtm_r(trades: list, ctx, include_worst: bool = False):
    """Accumulate per-bar realized R, open floating R, optional worst-bar R, and bar hold lengths."""
    n_bars = int(ctx.n)
    realized = np.zeros(n_bars, dtype=float)
    open_float = np.zeros(n_bars, dtype=float)
    worst_float = np.zeros(n_bars, dtype=float) if include_worst else None
    holds = []
    if n_bars <= 0:
        return realized, open_float, worst_float, holds
    for t in trades:
        eb = min(n_bars - 1, max(0, int(t.get("e", int(t["i"]) + 1))))
        default_xb = min(n_bars - 1, eb + max(0, int(t.get("bars", 1)) - 1)) if "bars" in t else int(t.get("i", eb))
        xb = max(eb, min(n_bars - 1, int(t.get("xb", default_xb))))
        holds.append(xb - eb)
        realized[xb] += float(t["r"])
        ep = float(t.get("ep") or ctx.O[eb])
        rd = float(t.get("sl_dist") or 0.0)
        d = int(t["d"])
        if rd > 0 and xb > eb:
            eff_mult = float(t.get("size_mult", 1.0))
            sl = slice(eb, xb)
            open_float[sl] += (d * (ctx.C[sl] - ep) / rd) * eff_mult
            if include_worst:
                adv_px = ctx.L[sl] if d > 0 else ctx.H[sl]
                worst_float[sl] += (d * (adv_px - ep) / rd) * eff_mult
    return realized, open_float, worst_float, holds


def compute_mtm_bar_returns(trades: list, ctx) -> tuple[np.ndarray, list[int]]:
    """Return bar-by-bar mark-to-market R-return vector and trade hold durations (bars)."""
    n_bars = int(ctx.n)
    if n_bars <= 0:
        return np.zeros(0, dtype=float), []
    realized, flt, _, holds = _accumulate_mtm_r(trades, ctx, include_worst=False)
    eq_vec = np.cumsum(realized) + flt
    bar_r = np.empty(n_bars, dtype=float)
    bar_r[0] = eq_vec[0]
    if n_bars > 1:
        bar_r[1:] = np.diff(eq_vec)
    return bar_r, holds


def daily_sharpe_from_trades(
    trades: list,
    all_day_ords: list,
    risk_by_leg: dict = None,
    default_risk: float = 1.0,
) -> float:
    """Compute annualised (252d) Sharpe over a shared calendar of day ordinals."""
    if not all_day_ords or len(all_day_ords) < 5:
        return 0.0
    day_ret = {d: 0.0 for d in all_day_ords}
    for tr in trades:
        d_ord = int(int(tr["x"]) // 86_400_000_000_000)
        if d_ord in day_ret:
            lk = str(tr.get("leg_key") or tr.get("sym") or "")
            rf = float((risk_by_leg or {}).get(lk, default_risk))
            day_ret[d_ord] += float(tr["r"]) * rf
    arr = np.asarray([day_ret[d] for d in all_day_ords], dtype=float)
    sd = float(np.std(arr, ddof=1)) if len(arr) >= 5 else 0.0
    if sd <= 1e-12:
        return 0.0
    return float((np.mean(arr) / sd) * np.sqrt(252.0))


def _compute_mtm_stats(trades, ctx, risk: float):
    """Bar-by-bar mark-to-market equity stats using open trades across bar closes."""
    n_bars = ctx.n
    if n_bars < 2 or not trades:
        return None
    is_comp = any(t.get("pnl_usd") is not None and t.get("equity_after") is not None for t in trades)
    ts_days = pd.to_datetime(ctx.t, unit="ns", utc=True).normalize()
    if is_comp:
        first_t = min(trades, key=lambda tr: int(tr.get("x", 0)))
        init_eq = float(getattr(ctx, "deposit", 0.0) or first_t.get("eq_entry") or (float(first_t["equity_after"]) - float(first_t["pnl_usd"])))
        init_eq = max(1e-9, init_eq)
        realized_usd = np.zeros(n_bars, dtype=float)
        flt_usd = np.zeros(n_bars, dtype=float)
        worst_usd = np.zeros(n_bars, dtype=float)
        for t in trades:
            eb = int(t.get("e", int(t["i"]) + 1))
            xb = int(t.get("xb", min(n_bars - 1, eb + max(0, int(t.get("bars", 1)) - 1))))
            xb = max(eb, min(n_bars - 1, xb))
            realized_usd[xb] += float(t["pnl_usd"])
            ep = float(t.get("ep") or ctx.O[eb])
            rd = float(t.get("sl_dist") or 0.0)
            d = int(t["d"])
            if rd > 0 and xb > eb and getattr(ctx, "contract_size", None) and t.get("size"):
                q_rate = quote_to_account_rate(getattr(ctx, "symbol", ""), ep, t.get("quote_ccy_rate"))
                usd_per_px = float(t["size"]) * float(ctx.contract_size) * q_rate
                sl = slice(eb, xb)
                flt_usd[sl] += d * (ctx.C[sl] - ep) * usd_per_px
                adv_px = ctx.L[sl] if d > 0 else ctx.H[sl]
                worst_usd[sl] += d * (adv_px - ep) * usd_per_px
        eq_usd_close = init_eq + np.cumsum(realized_usd) + flt_usd
        eq_usd_low = init_eq + np.cumsum(realized_usd) + np.minimum(flt_usd, worst_usd)
        eq_usd_low[0] = min(init_eq, eq_usd_low[0])
        peak_usd = np.maximum.accumulate(np.maximum(eq_usd_close, init_eq))
        mtm_dd_pct_val = float(np.max((peak_usd - np.minimum(eq_usd_close, eq_usd_low)) / np.maximum(1e-9, peak_usd)) * 100.0)
        mtm_dd_r = mtm_dd_pct_val / max(1e-9, risk * 100.0)
        s_eq = pd.Series(eq_usd_close, index=ts_days).groupby(level=0).last()
        s_ret = s_eq.pct_change().fillna((s_eq.iloc[0] - init_eq) / init_eq)
    else:
        realized_by_bar, open_float, worst_bar_float, _ = _accumulate_mtm_r(trades, ctx, include_worst=True)
        realized_cum = np.cumsum(realized_by_bar)
        eq_close = realized_cum + open_float
        eq_low = realized_cum + np.minimum(open_float, worst_bar_float)
        eq_low[0] = min(0.0, eq_low[0])
        peak = np.maximum.accumulate(np.maximum(eq_close, 0.0))
        mtm_dd_r = float(np.max(peak - np.minimum(eq_close, eq_low)))
        mtm_dd_pct_val = mtm_dd_r * risk * 100.0
        s_eq = pd.Series(eq_close * risk, index=ts_days).groupby(level=0).last()
        s_ret = s_eq.diff().fillna(s_eq.iloc[0])
    bm = int(getattr(ctx, "bar_minutes", S.BAR_MINUTES) or S.BAR_MINUTES)
    has_weekends = bool(len(s_ret) > 5 and (s_ret.index.dayofweek >= 5).mean() > 0.22)
    if bm >= 10080:
        ann_periods = 52.0
    elif has_weekends:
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
        "mtm_max_dd_pct": round(mtm_dd_pct_val, 2),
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
                "mtm_max_dd_r": 0.0, "mtm_max_dd_pct": 0.0, "mtm_sharpe": 0.0, "mtm_sortino": 0.0,
                "yearly_breakdown": {}}
    r = np.array([t["r"] for t in trades]); rg = np.array([t["rg"] for t in trades])
    order = np.argsort([t["x"] for t in trades], kind="stable"); ro = r[order]
    is_comp = any(t.get("pnl_usd") is not None and t.get("equity_after") is not None for t in trades)
    cum = np.cumsum(ro); peak = np.maximum.accumulate(np.maximum(cum, 0)); dd_r = float((peak - cum).max())
    gp, gl = r[r > 0].sum(), -r[r < 0].sum()
    sd = r.std(ddof=1) if n > 1 else 0.0
    xs = pd.to_datetime([trades[i]["x"] for i in order], unit="ns", utc=True).normalize()
    if is_comp:
        first_tr = trades[order[0]]
        eq0 = float(first_tr.get("eq_entry") or (float(first_tr["equity_after"]) - float(first_tr["pnl_usd"])))
        eq0 = max(1e-9, eq0)
        eq_end_arr = np.array([float(trades[i]["equity_after"]) for i in order], dtype=float)
        eq_curve = np.concatenate([[eq0], eq_end_arr])
        eq_peak = np.maximum.accumulate(eq_curve)
        max_dd_pct_val = round(float(np.max((eq_peak - eq_curve) / np.maximum(1e-9, eq_peak)) * 100.0), 2)
        eq_daily = pd.Series(eq_end_arr, index=xs).groupby(level=0).last()
        full_eq = eq_daily.reindex(pd.date_range(eq_daily.index.min(), eq_daily.index.max(), freq="D", tz="UTC")).ffill()
        daily = full_eq.pct_change().fillna((full_eq.iloc[0] - eq0) / eq0)
    else:
        max_dd_pct_val = round(dd_r * risk * 100, 2)
        daily = pd.Series(ro * risk, index=xs).groupby(level=0).sum()
    bm = int(getattr(ctx, "bar_minutes", S.BAR_MINUTES) or S.BAR_MINUTES) if ctx is not None else 0
    ctx_weekends = bool(ctx is not None and ctx.n > 5 and (pd.to_datetime(ctx.t, unit="ns", utc=True).dayofweek >= 5).mean() > 0.22)
    if bm >= 10080 and len(daily) > 1:
        if is_comp:
            w_eq = eq_daily.resample("W-SUN").last().reindex(pd.date_range(eq_daily.index.min(), eq_daily.index.max(), freq="W-SUN", tz="UTC")).ffill()
            full = w_eq.pct_change().fillna((w_eq.iloc[0] - eq0) / eq0)
        else:
            w_s = daily.resample("W-SUN").sum()
            full = w_s.reindex(pd.date_range(w_s.index.min(), w_s.index.max(), freq="W-SUN", tz="UTC"), fill_value=0.0)
        ann_closed = 52.0
    elif len(daily) > 1:
        full = daily if is_comp else daily.reindex(pd.date_range(daily.index.min(), daily.index.max(), freq="D", tz="UTC"), fill_value=0.0)
        if ctx is not None and ctx_weekends:
            ann_closed = 365.0
        else:
            full = full[full.index.dayofweek < 5] if len(full) > 5 else full
            ann_closed = 252.0
    else:
        full = daily
        ann_closed = 252.0
    if len(full) > 1:
        sharpe = float(full.mean() / full.std(ddof=1) * np.sqrt(ann_closed)) if full.std(ddof=1) > 0 else 0.0
        down = full[full < 0]
        down_dev = float(np.sqrt(np.mean(down ** 2))) if len(down) > 0 else 0.0
        sortino = float(full.mean() / down_dev * np.sqrt(ann_closed)) if down_dev > 0 else (99.0 if full.mean() > 0 else 0.0)
    else:
        sharpe = 0.0; sortino = 0.0
    step = max(1, len(cum) // curve_points)
    curve = [[_iso(trades[order[i]]["x"]), round(float(cum[i]), 3)] for i in range(0, len(cum), step)]
    if curve[-1][1] != round(float(cum[-1]), 3): curve.append([_iso(trades[order[-1]]["x"]), round(float(cum[-1]), 3)])
    streak = cur = 0
    for v in ro:
        cur = cur + 1 if v <= 0 else 0; streak = max(streak, cur)

    # Extended institutional metrics: CAGR, Calmar, exposure %, MAE/MFE, yearly stats, optional MTM
    if is_comp:
        tot_frac = float((float(trades[order[-1]]["equity_after"]) - eq0) / eq0)
        return_pct_val = round(tot_frac * 100.0, 2)
    else:
        tot_frac = float(r.sum() * risk)
        return_pct_val = round(float(r.sum() * risk * 100), 2)
    t_min = min(t["t"] for t in trades)
    x_max = max(t["x"] for t in trades)
    span_ns = (int(ctx.t[-1]) - int(ctx.t[0])) if (ctx is not None and ctx.n > 1) else max(1, x_max - t_min)
    span_days = max(1.0, span_ns / (86_400.0 * 1e9))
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
        if is_comp:
            yt_ord = sorted(yt, key=lambda tr: int(tr["x"]))
            y_eq0 = float(yt_ord[0].get("eq_entry") or (float(yt_ord[0]["equity_after"]) - float(yt_ord[0]["pnl_usd"])))
            y_ret_pct = round(float(((float(yt_ord[-1]["equity_after"]) - y_eq0) / max(1e-9, y_eq0)) * 100.0), 2)
        else:
            y_ret_pct = round(float(yr.sum() * risk * 100), 2)
        yearly[str(y)] = {
            "trades": len(yt),
            "win_rate": round(float((yr > 0).mean() * 100), 2),
            "total_r": round(float(yr.sum()), 3),
            "return_pct": y_ret_pct,
        }

    mtm = _compute_mtm_stats(trades, ctx, risk) if (ctx is not None and getattr(ctx, "C", None) is not None) else None
    eff_dd_pct = (mtm["mtm_max_dd_pct"] if mtm and mtm["mtm_max_dd_pct"] > 0 else max_dd_pct_val)
    calmar = (cagr_pct / eff_dd_pct) if eff_dd_pct > 0 else 0.0

    out = {"trades": n, "win_rate": round(float((r > 0).mean() * 100), 2), "expectancy_r": round(float(r.mean()), 4),
           "expectancy_gross_r": round(float(rg.mean()), 4), "avg_cost_r": round(float(np.mean([t["c"] for t in trades])), 4),
           "total_r": round(float(r.sum()), 3), "profit_factor": round(float(gp / gl), 3) if gl > 0 else 999.0,
           "return_pct": return_pct_val, "max_dd_r": round(dd_r, 3),
           "max_dd_pct": max_dd_pct_val, "sharpe": round(sharpe, 2),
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
           "mtm_sortino": mtm["mtm_sortino"] if mtm else None,
           "yearly_breakdown": yearly}
    return out
