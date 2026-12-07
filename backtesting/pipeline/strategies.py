"""
Strategy layer for the pipeline.

Contract (what a NEW generated strategy must provide to be backtestable):
    class MyStrategy(Strategy):
        key = "my_strategy"
        PARAMS = (ParamSpec("period", 14, 5, 40, 1, "int"), ...)      # tunable parameters (sensitivity/WFO nudge these)
        def generate(self, df) -> Signals                            # CAUSAL: signal[j] may use bars <= j only
    register_strategy(MyStrategy)
A signal at bar j is decided at the CLOSE of bar j; the engine enters at the OPEN of bar j+1.

Shipped:
  trend_pa       parameterized twin of engines.gold_strategy (verified bar-for-bar equal at defaults)
  vol_breakout   parameterized twin of engines.volatility_breakout_engine (verified equal at defaults)
  hybrid / structure / orderflow   thin wrappers over strategy_adapters.* (no exposed params)
"""
from typing import Optional
import json
from dataclasses import dataclass, field
import numpy as np
import pandas as pd
from . import settings as S

GRADE_RANK = {"A+": 3, "A": 2, "B+": 1}

@dataclass(frozen=True)
class ParamSpec:
    name: str
    default: float
    lo: float
    hi: float
    step: float
    kind: str = "float"
    def at(self, base, k):
        v = min(self.hi, max(self.lo, base + k * self.step))
        return int(round(v)) if self.kind == "int" else round(float(v), 6)

@dataclass
class Signals:
    direction: np.ndarray            # +1 buy, -1 sell, 0 none
    conf: np.ndarray
    grade: np.ndarray                # rank 3/2/1, 0 = ungraded/B
    risk_dist: np.ndarray            # price units, NaN => engine uses ATR*sl_mult
    # Optional strategy-driven execution fields (backtest_only until live engine parity is added)
    exit_signal: Optional[np.ndarray] = None      # +1 close longs, -1 close shorts, 2 close all at next bar open
    exit_stop_px: Optional[np.ndarray] = None     # causal resting exit/channel stop level computed at bar j, active on bar j+1
    tp_dist: Optional[np.ndarray] = None          # price units, finite >0 overrides partial ladder with direct TP target
    trail_atr_mult: Optional[np.ndarray] = None   # Chandelier/ATR trailing multiple (ratcheted on completed bars)
    max_hold_bars: Optional[np.ndarray] = None    # per-signal bar timeout override
    eod_flatten: Optional[np.ndarray] = None      # non-zero = flatten open trade at day/session boundary
    order_type: Optional[np.ndarray] = None       # 0=market(O[e]), 1=limit, 2=stop
    limit_price: Optional[np.ndarray] = None      # pending trigger price when order_type in (1, 2)
    size_mult: Optional[np.ndarray] = None        # relative risk multiplier (NaN/None => 1.0)
    slippage_px: Optional[np.ndarray] = None      # dynamic per-bar slippage in price units (optional override)

    @staticmethod
    def empty(n):
        return Signals(np.zeros(n, np.int8), np.zeros(n), np.zeros(n, np.int8), np.full(n, np.nan))

OPTIONAL_SIGNAL_FIELDS = (
    "risk_dist", "exit_signal", "exit_stop_px", "tp_dist", "trail_atr_mult",
    "max_hold_bars", "eod_flatten", "order_type", "limit_price", "size_mult", "slippage_px",
)

def has_custom_execution_fields(sig: "Signals") -> list[str]:
    """Return list of backtest-only advanced execution fields actively populated on Signals."""
    used = []
    if sig.exit_signal is not None and np.any(sig.exit_signal != 0):
        used.append("exit_signal")
    if sig.exit_stop_px is not None and np.any(np.isfinite(sig.exit_stop_px)):
        used.append("exit_stop_px")
    if sig.tp_dist is not None and np.any(np.isfinite(sig.tp_dist) & (sig.tp_dist > 0)):
        used.append("tp_dist")
    if sig.trail_atr_mult is not None and np.any(np.isfinite(sig.trail_atr_mult) & (sig.trail_atr_mult > 0)):
        used.append("trail_atr_mult")
    if sig.max_hold_bars is not None and np.any(np.isfinite(sig.max_hold_bars) & (sig.max_hold_bars > 0)):
        used.append("max_hold_bars")
    if sig.eod_flatten is not None and np.any(sig.eod_flatten != 0):
        used.append("eod_flatten")
    if sig.order_type is not None and np.any(sig.order_type != 0):
        used.append("pending_order_type")
    if sig.limit_price is not None and np.any(np.isfinite(sig.limit_price)):
        used.append("limit_price")
    if sig.size_mult is not None and np.any(np.isfinite(sig.size_mult) & (np.abs(sig.size_mult - 1.0) > 1e-6)):
        used.append("size_mult")
    return used

class StrategyNotBacktestable(ValueError): ...

class Strategy:
    key = "base"; label = "base"; PARAMS: tuple = ()
    TIMEFRAME: Optional[str] = None
    # "legacy" keeps MTF/Bias/conf/grade gates; "agnostic" disables legacy gates unless opted in
    GATE_POLICY: str = "legacy"
    ALLOW_REVERSAL: bool = False
    EOD_FLATTEN: bool = False
    PENDING_TTL_BARS: int = 10
    EXIT_STOP_LABEL: str = "channel_exit"
    # Optional strategy-specific execution/risk rules overriding global defaults (e.g. max_open, sl_mult, risk_per_trade)
    EXECUTION_RULES: dict = {}
    PARTIAL_STAGES: Optional[list] = None
    def __init__(self, params=None, **meta):
        self.params = {p.name: p.default for p in self.PARAMS}
        self.params.update(params or {})
        self.meta = meta
    def with_params(self, **kw):
        return type(self)(params={**self.params, **kw}, **self.meta)
    def spec(self, name):
        return next(p for p in self.PARAMS if p.name == name)
    def generate(self, df) -> Signals:
        raise NotImplementedError
    def generate_with_context(self, df, data_ctx: dict) -> Signals:
        """Optional context-aware hook receiving {'htf': ..., 'aux': ...}. Defaults to generate(df)."""
        return self.generate(df)
    def uses_context(self) -> bool:
        return type(self).generate_with_context is not Strategy.generate_with_context

_REG = {}
def register_strategy(cls):
    _REG[cls.key] = cls
    return cls

def _arr(s): return np.asarray(s, dtype="float64")

# ═════════════════════════════════════════════════════════════════════════════
# Kept for internal unit/regression tests; not registered as an active strategy.
class TrendPAParam(Strategy):
    key = "trend_pa"; label = "Trend / Price-Action (parameterized)"
    PARAMS = (
        ParamSpec("ema_fast", 9, 5, 15, 1, "int"), ParamSpec("ema_pull", 21, 13, 34, 2, "int"),
        ParamSpec("ema_mid", 50, 34, 89, 5, "int"), ParamSpec("ema_slow", 200, 120, 300, 20, "int"),
        ParamSpec("atr_period", 14, 8, 28, 2, "int"), ParamSpec("rsi_period", 14, 8, 28, 2, "int"),
        ParamSpec("adx_period", 14, 8, 28, 2, "int"), ParamSpec("kc_period", 20, 10, 40, 2, "int"),
        ParamSpec("kc_mult", 2.0, 1.0, 3.5, 0.25), ParamSpec("adx_min", 18, 10, 30, 2),
        ParamSpec("adx_strong", 25, 18, 35, 2.5), ParamSpec("adx_vstrong", 35, 28, 45, 2.5),
        ParamSpec("pb_lookback", 5, 2, 10, 1, "int"), ParamSpec("pb_dist", 1.5, 0.8, 2.5, 0.2),
        ParamSpec("bounce_tol", 0.002, 0.0005, 0.005, 0.0005),
        ParamSpec("rsi_buy_lo", 35, 25, 45, 3), ParamSpec("rsi_buy_hi", 75, 65, 85, 3),
        ParamSpec("rsi_sell_lo", 25, 15, 35, 3), ParamSpec("rsi_sell_hi", 65, 55, 75, 3),
        ParamSpec("body_strong", 0.6, 0.4, 0.8, 0.05), ParamSpec("vol_strong", 1.2, 0.9, 1.8, 0.1),
    )
    WARMUP = 200

    def generate(self, df) -> Signals:
        from engines import gold_strategy as G           # reuse the exact indicator math
        p = self.params; n = len(df)
        c, o, h, l = (df[k] for k in ("close", "open", "high", "low"))
        ema_f = G._ema(c, int(p["ema_fast"])); ema_p = G._ema(c, int(p["ema_pull"]))
        ema_m = G._ema(c, int(p["ema_mid"]));  ema_s = G._ema(c, int(p["ema_slow"]))
        atr = G._wilder_atr(df, int(p["atr_period"])); rsi = G._rsi(c, int(p["rsi_period"]))
        adx = G._adx(df, int(p["adx_period"]))
        kc_mid, kc_up, kc_lo = G._keltner_channel(df, int(p["kc_period"]), float(p["kc_mult"]), int(p["atr_period"]))
        sk, sd = G._stochastic_rsi(rsi)
        dist = (c - ema_p) / atr.replace(0, np.nan)
        body = (c - o).abs() / (h - l).replace(0, np.nan)
        if "volume" in df.columns and df["volume"].sum() > 0:
            vr = df["volume"] / df["volume"].rolling(20).mean().replace(0, np.nan)
        else:
            vr = pd.Series(1.0, index=df.index)
        C, EP, EF, EM, ES = map(_arr, (c, ema_p, ema_f, ema_m, ema_s))
        A, R, X = _arr(atr), _arr(rsi), _arr(adx)
        KM, KU, KL = _arr(kc_mid), _arr(kc_up), _arr(kc_lo)
        SK, SD, D, B, V = _arr(sk), _arr(sd), _arr(dist), _arr(body), _arr(vr)
        sh = lambda a: np.concatenate([[np.nan], a[:-1]])
        pC, pEP, pEF, pEP2, pKM = sh(C), sh(EP), sh(EF), sh(EP), sh(KM)
        with np.errstate(invalid="ignore"):
            valid = (np.arange(n) >= self.WARMUP) & ~(np.isnan(EM) | np.isnan(ES) | np.isnan(A) | np.isnan(R) | np.isnan(X)) \
                    & (A != 0) & (X >= p["adx_min"])
            bull = (EM > ES) & (C > ES); bear = (EM < ES) & (C < ES)
            absd = np.abs(C - EP)
            win = int(p["pb_lookback"]) + 1
            pb = pd.Series(absd).rolling(win, min_periods=win).min().to_numpy() < p["pb_dist"] * A
            tol = p["bounce_tol"]
            # BUY
            b_bounce = (C > EP) & (pC <= pEP * (1 + tol)); b_near = (np.abs(D) < 1.5) & (C > EP)
            b_cross = (EF > EP) & (pEF <= pEP2); b_kc = (C > KM) & (pC <= pKM)
            b_ok = pb & (b_bounce | b_near | b_cross | b_kc) & (R >= p["rsi_buy_lo"]) & (R <= p["rsi_buy_hi"])
            # SELL
            s_bounce = (C < EP) & (pC >= pEP * (1 - tol)); s_near = (np.abs(D) < 1.5) & (C < EP)
            s_cross = (EF < EP) & (pEF >= pEP2); s_kc = (C < KM) & (pC >= pKM)
            s_ok = pb & (s_bounce | s_near | s_cross | s_kc) & (R >= p["rsi_sell_lo"]) & (R <= p["rsi_sell_hi"])
            common = 30 + 10 * (X > p["adx_strong"]) + 5 * (X > p["adx_vstrong"]) + 5 * (B > p["body_strong"]) + 5 * (V > p["vol_strong"])
            conf_b = common + np.where(b_bounce, 15, np.where(b_near, 10, 0)) + 10 * b_cross + 10 * b_kc \
                     + 5 * ((SK > SD) & (SK < 80)) + 5 * (C > KU)
            conf_s = common + np.where(s_bounce, 15, np.where(s_near, 10, 0)) + 10 * s_cross + 10 * s_kc \
                     + 5 * ((SK < SD) & (SK > 20)) + 5 * (C < KL)
        buy = valid & bull & b_ok; sell = valid & bear & s_ok & ~buy
        out = Signals.empty(n)
        out.direction[buy] = 1; out.direction[sell] = -1
        conf = np.where(buy, conf_b, np.where(sell, conf_s, 0.0))
        out.conf = np.minimum(conf, 100.0)
        out.grade = np.where(conf >= 70, 3, np.where(conf >= 55, 2, np.where(conf >= 40, 1, 0))).astype(np.int8)
        out.grade[out.direction == 0] = 0
        return out

# ═════════════════════════════════════════════════════════════════════════════
@register_strategy
class VolBreakoutParam(Strategy):
    key = "vol_breakout"; label = "Volatility Breakout (parameterized)"
    PARAMS = (
        ParamSpec("bb_period", 20, 10, 40, 2, "int"), ParamSpec("bb_std", 2.0, 1.0, 3.5, 0.25),
        ParamSpec("atr_period", 14, 8, 28, 2, "int"), ParamSpec("adx_period", 14, 8, 28, 2, "int"),
        ParamSpec("min_adx", 25, 15, 40, 2.5), ParamSpec("min_body_atr", 0.5, 0.2, 1.0, 0.1),
        ParamSpec("stop_atr", 1.2, 0.6, 2.4, 0.2), ParamSpec("rsi_long", 55, 50, 65, 2.5),
        ParamSpec("rsi_short", 45, 35, 50, 2.5),
    )
    WARMUP = 219

    def generate(self, df) -> Signals:
        p = self.params; n = len(df)
        close, open_, high, low = (pd.to_numeric(df[k], errors="coerce") for k in ("close", "open", "high", "low"))
        bb = int(p["bb_period"]); mid = close.rolling(bb).mean(); std = close.rolling(bb).std()
        upper = mid + p["bb_std"] * std; lower = mid - p["bb_std"] * std
        tr = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1 / int(p["atr_period"]), adjust=False).mean()
        pdm = high.diff().clip(lower=0); mdm = (-low.diff()).clip(lower=0)
        m = pdm > mdm; pdm = pdm.where(m, 0.0); mdm = mdm.where(~m, 0.0)
        a = 1 / int(p["adx_period"])
        pdi = 100 * pdm.ewm(alpha=a, adjust=False).mean() / atr.replace(0, np.nan)
        mdi = 100 * mdm.ewm(alpha=a, adjust=False).mean() / atr.replace(0, np.nan)
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
        adx = dx.ewm(alpha=a, adjust=False).mean()
        dlt = close.diff()
        gain = dlt.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-dlt.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
        rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
        C, O, U, L, A, X, R = map(_arr, (close, open_, upper, lower, atr, adx, rsi))
        sh = lambda v: np.concatenate([[np.nan], v[:-1]])
        pC, pU, pL = sh(C), sh(U), sh(L)
        with np.errstate(invalid="ignore"):
            finite = np.isfinite(C) & np.isfinite(O) & np.isfinite(U) & np.isfinite(L) & np.isfinite(pU) & np.isfinite(pL) \
                     & np.isfinite(A) & np.isfinite(X) & np.isfinite(R)
            body = np.abs(C - O)
            lb = (pC <= pU) & (C > U) & (C > O) & (R >= p["rsi_long"])
            sb = (pC >= pL) & (C < L) & (C < O) & (R <= p["rsi_short"])
            ok = finite & (np.arange(n) >= self.WARMUP) & (X >= p["min_adx"]) & (body >= p["min_body_atr"] * A) & (lb | sb)
            conf = np.minimum(95, np.floor(55 + np.minimum(25, np.maximum(0, X - p["min_adx"]))
                                           + np.minimum(15, np.maximum(0, body / A * 5))))
            rd = np.maximum(p["stop_atr"] * A, (U - L) * 0.25)
        out = Signals.empty(n)
        out.direction[ok & lb] = 1; out.direction[ok & sb & ~lb] = -1
        d = out.direction != 0
        out.conf = np.where(d, conf, 0.0); out.grade = np.where(d, 3, 0).astype(np.int8)
        out.risk_dist = np.where(d, rd, np.nan)
        return out

# ═════════════════════════════════════════════════════════════════════════════
class LegacyAdapterStrategy(Strategy):
    """Wraps strategy_adapters.* unchanged. No exposed internal params -> sensitivity covers universal params only."""
    key = "legacy"; label = "Legacy adapter"
    def __init__(self, params=None, adapter_key="hybrid", symbol="EURUSD=X", **meta):
        super().__init__(params, adapter_key=adapter_key, symbol=symbol, **meta)
        self.adapter_key, self.symbol = adapter_key, symbol
    def generate(self, df) -> Signals:
        from backtesting.backtest_agent import BacktestAgent, _wilder_atr
        from strategy_adapters import STRATEGY_ADAPTERS
        d = df.copy().reset_index(drop=True)
        d["atr"] = _wilder_atr(d, 14)
        d = BacktestAgent()._attach_indicators(d)
        ad = STRATEGY_ADAPTERS[self.adapter_key]()
        extra = ad.prepare(d)
        ctx = {"ticker": self.symbol, "df": extra.get("df", d), **{k: v for k, v in extra.items() if k != "df"}}
        n = len(d); out = Signals.empty(n)
        # range(200, n): include the last bar so the causality guard (which
        # truncates df to j+1 bars, making j == n-1) sees the same signal
        # as the full run. The engine never enters on the final bar anyway.
        for j in range(200, n):
            s = ad.analyze(ctx, j)
            dr = s.get("direction")
            if dr is None: continue
            out.direction[j] = 1 if dr == "buy" else -1
            out.conf[j] = s.get("confidence", 0) or 0
            out.grade[j] = GRADE_RANK.get(s.get("grade"), 0)
        return out

for _k in ("hybrid", "structure", "orderflow"):
    pass

# ── Smoke test & causal research candidates (not auto-enabled for live) ───────
try:
    from backtesting.strategies_custom.ema_cross_smoke import EmaCrossSmoke
    register_strategy(EmaCrossSmoke)
except Exception:
    pass   # not critical if import fails

try:
    from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy
    register_strategy(LiquiditySweepStrategy)
except Exception:
    pass

try:
    from backtesting.pipeline.strategies_mr import MeanReversionStrategy
    register_strategy(MeanReversionStrategy)
except Exception:
    pass

# ═════════════════════════════════════════════════════════════════════════════
REGISTRY_MAP = {}
CANDIDATE_ADAPTERS = {"vol_breakout", "hybrid", "structure", "ema_cross_smoke", "liquidity_sweep", "mean_reversion"}

def _registry_def(sid):
    try:
        from core.strategy_registry import get_strategy
        return get_strategy(sid) or {}
    except Exception:
        return {}

def default_symbol(sdef: dict) -> str:
    try:
        from brokers.mt5_agent import SYMBOL_MAP
    except Exception:
        SYMBOL_MAP = {}
    ins = sdef.get("instruments") or []
    for i in ins:
        if i in SYMBOL_MAP: return i
    if ins:
        return ins[0]
    try:
        from backtesting.pipeline.instrument_resolver import resolve_instruments
        return resolve_instruments(sdef.get("market", "auto"), [])[0]
    except Exception:
        return "EURUSD=X"

def _load_candidates():
    try:
        from core.strategy_registry import list_strategies
        return list_strategies()
    except Exception:
        try:
            return json.loads(S.CANDIDATES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []

def build(kind, key, symbol, params=None):
    if kind == "native":
        return _REG[key](params=params)
    return LegacyAdapterStrategy(params=params, adapter_key=key, symbol=symbol)

def resolve(ref: str, symbol: str = None):
    """ref: unified strategy id | 'candidate:<id>' | 'adapter:<key>' | 'custom:<id>'  ->  (strategy, info)"""
    # ── custom uploaded Python strategy ──────────────────────────────────────
    if ref.startswith("custom:"):
        cid = ref.split(":", 1)[1]
        import importlib.util as _ilu
        import pathlib as _pl
        py_path = _pl.Path(__file__).parent.parent / "strategies_custom" / f"{cid}.py"
        if not py_path.exists():
            raise StrategyNotBacktestable(f"Custom strategy file not found: {py_path}")
        spec_ml = _ilu.spec_from_file_location(f"strategies_custom.{cid}", py_path)
        mod = _ilu.module_from_spec(spec_ml)
        spec_ml.loader.exec_module(mod)   # validated by AST gate before save
        strat_cls = None
        for attr in dir(mod):
            obj = getattr(mod, attr)
            try:
                if isinstance(obj, type) and issubclass(obj, Strategy) and obj is not Strategy:
                    strat_cls = obj; break
            except Exception:
                pass
        if strat_cls is None:
            raise StrategyNotBacktestable(f"No Strategy subclass found in {py_path}")
        sym = symbol or "EURUSD=X"
        return strat_cls(), {"name": strat_cls.__name__, "symbol": sym, "kind": "custom", "lineage_id": cid}

    if ref.startswith("adapter:"):
        key = ref.split(":", 1)[1]
        if key not in CANDIDATE_ADAPTERS: raise StrategyNotBacktestable(f"unknown adapter '{key}'")
        kind = "native" if key in _REG else "legacy"
        return build(kind, key, symbol or "EURUSD=X"), {"name": f"adapter:{key}", "symbol": symbol or "EURUSD=X", "kind": "adapter"}

    # ── unified registry lookup (handles seeded, candidate:<id>, strat_*, custom_*) ──
    cid = ref.split(":", 1)[-1] if (ref.startswith("candidate:") or ref.startswith("strat_")) else ref
    sdef = _registry_def(cid) or _registry_def(ref)
    if sdef:
        ad = str(sdef.get("adapter") or "")
        sym = symbol or default_symbol(sdef)
        if ad.startswith("custom:"):
            strat, info = resolve(ad, sym)
            info["name"] = sdef.get("name", info["name"])
            info["lineage_id"] = sdef.get("lineage_id") or sdef.get("parent_id") or cid
            return strat, info
        if ad in CANDIDATE_ADAPTERS:
            kind = "native" if ad in _REG else "legacy"
            return build(kind, ad, sym, sdef.get("params")), {
                "name": sdef.get("name", cid),
                "symbol": sym,
                "kind": "registry" if sdef.get("live_ready") else "candidate",
                "lineage_id": sdef.get("lineage_id") or sdef.get("parent_id") or cid,
                "live_ready_flag": sdef.get("live_ready"),
                "candidate": sdef,
            }
        if cid in REGISTRY_MAP:
            kind, key = REGISTRY_MAP[cid]
            return build(kind, key, sym), {
                "name": sdef.get("name", cid),
                "symbol": sym,
                "kind": "registry",
                "lineage_id": cid,
                "live_ready_flag": sdef.get("live_ready"),
            }
        raise StrategyNotBacktestable(
            f"strategy '{sdef.get('name', cid)}' has status '{sdef.get('status')}' and no executable adapter. "
            f"Attach adapter (one of {sorted(CANDIDATE_ADAPTERS)}) or upload Python code before backtesting."
        )

    if ref in REGISTRY_MAP:
        kind, key = REGISTRY_MAP[ref]
        sym = symbol or "EURUSD=X"
        return build(kind, key, sym), {"name": ref, "symbol": sym, "kind": "registry", "lineage_id": ref}
    raise StrategyNotBacktestable(f"strategy '{ref}' not found or has no backtest adapter configured.")

def list_backtestable():
    out = []
    for c in _load_candidates():
        sid = str(c.get("id") or "")
        ad = str(c.get("adapter") or "")
        if not ad and sid in REGISTRY_MAP:
            ad = REGISTRY_MAP[sid][1]
        sym = default_symbol(c)
        if ad.startswith("custom:"):
            import pathlib as _pl
            cid = ad.split(":", 1)[1]
            ok = (_pl.Path(__file__).parent.parent / "strategies_custom" / f"{cid}.py").exists()
            out.append({"ref": ad, "id": sid, "name": c.get("name", sid), "kind": "custom", "backtestable": ok,
                        "symbol": sym, "live_ready": bool(c.get("live_ready")), "enabled": bool(c.get("enabled", True)),
                        "reason": None if ok else f"custom file {cid}.py missing"})
        elif ad in CANDIDATE_ADAPTERS:
            is_live = bool(c.get("live_ready"))
            out.append({"ref": sid, "id": sid, "name": c.get("name", sid),
                        "kind": "registry" if is_live else "candidate", "backtestable": True,
                        "symbol": sym, "live_ready": is_live, "enabled": bool(c.get("enabled", True)),
                        "reason": None})
        else:
            out.append({"ref": sid, "id": sid, "name": c.get("name", sid), "kind": "candidate", "backtestable": False,
                        "symbol": sym, "live_ready": False, "enabled": bool(c.get("enabled", True)),
                        "reason": f"status={c.get('status')}: no executable adapter attached"})
    if "ema_cross_smoke" in _REG and not any(x.get("ref") in ("custom:ema_cross_smoke", "adapter:ema_cross_smoke") for x in out):
        out.append({"ref": "custom:ema_cross_smoke", "name": "EMA Cross (Smoke Test)", "kind": "custom",
                    "backtestable": True, "symbol": "EURUSD=X", "live_ready": False, "enabled": True, "reason": None})
    return out

# ═════════════════════════════════════════════════════════════════════════════
def _norm_val(arr, j):
    if arr is None or j >= len(arr):
        return None
    v = float(arr[j])
    return None if np.isnan(v) else round(v, 8)

def _sig_tuple(sig: Signals, j: int) -> tuple:
    base = [
        int(sig.direction[j]),
        round(float(sig.conf[j]), 4),
        int(sig.grade[j]),
    ]
    for fn in OPTIONAL_SIGNAL_FIELDS:
        base.append(_norm_val(getattr(sig, fn, None), j))
    return tuple(base)

def causality_check(strategy: Strategy, df: pd.DataFrame, n_samples=8, seed=1, bar_minutes: int = None,
                    aux_data: dict = None):
    """Look-ahead guard: ALL signal fields at bar j computed from df[:j+1] (and causal aux_data<=t[j]) must equal full df."""
    n = len(df); rng = np.random.default_rng(seed)
    base_warm = S.scale_bars_from_15m(260, bar_minutes, min_bars=15) if bar_minutes else 260
    lo = min(base_warm, max(5, n // 3))
    hi = max(lo + 1, n - 2)
    idx = sorted(set(rng.integers(lo, hi, n_samples).tolist()))
    uses_ctx = strategy.uses_context()
    full_ctx = {"aux": aux_data or {}, "symbol": strategy.meta.get("symbol")}
    full = strategy.generate_with_context(df, full_ctx) if uses_ctx else strategy.generate(df)
    bad = []
    times = pd.to_datetime(df["time"], utc=True) if (aux_data and "time" in df.columns) else None
    for j in idx:
        df_slice = df.iloc[: j + 1].reset_index(drop=True)
        if uses_ctx:
            if times is not None and aux_data:
                cutoff = times.iloc[j]
                aux_slice = {
                    k: v[pd.to_datetime(v["time"], utc=True) <= cutoff].reset_index(drop=True)
                    for k, v in aux_data.items()
                }
            else:
                aux_slice = aux_data or {}
            part = strategy.generate_with_context(df_slice, {"aux": aux_slice, "symbol": strategy.meta.get("symbol")})
        else:
            part = strategy.generate(df_slice)
        a = _sig_tuple(full, j)
        b = _sig_tuple(part, j)
        if a != b:
            diff_fields = [
                nm for nm, va, vb in zip(("direction", "conf", "grade") + OPTIONAL_SIGNAL_FIELDS, a, b)
                if va != vb
            ]
            bad.append({"bar": int(j), "fields": diff_fields, "full": a, "causal": b})
    return {"samples": len(idx), "mismatches": len(bad), "details": bad[:5], "ok": not bad}
