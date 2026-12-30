"""
Strategy layer for the pipeline.

Contract (what a NEW generated or uploaded strategy must provide to be backtestable):
    class MyStrategy(Strategy):
        key = "my_strategy"
        PARAMS = (ParamSpec("period", 14, 5, 40, 1, "int"), ...)      # tunable parameters (sensitivity/WFO nudge these)
        def generate(self, df) -> Signals                            # CAUSAL: signal[j] may use bars <= j only
    register_strategy(MyStrategy)
A signal at bar j is decided at the CLOSE of bar j; the engine enters at the OPEN of bar j+1.

Built-in:
  liquidity_sweep   Causal stop-hunt / liquidity-sweep reversal (QuantPilot-Pro parity + WFO/live parity)
Custom uploaded .py strategies live in backtesting/strategies_custom/ (`custom:<id>`).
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
    tunable: bool = True
    def at(self, base, k):
        v = min(self.hi, max(self.lo, base + k * self.step))
        return int(round(v)) if self.kind == "int" else round(float(v), 6)


_NON_TUNABLE_EXACT = {
    "magic", "magicnumber", "server_utc_offset_h", "server_dst_mode",
    "timeframerangecalculation", "volume", "stopcalcmode", "targetcalcmode",
    "becalcmode", "tslcalcmode", "isclose", "usenewsfilter", "newssource",
    "newsrefreshhours", "newsminimportance", "newsclosepositions", "newsrearmafter",
    "shownewsdashboard", "dashboardrows", "dashboardx", "dashboardy",
    "ischartcomment", "applycharttheme", "isdebug", "rangecolor",
}


def is_param_tunable(sp: ParamSpec, base_params: Optional[dict] = None) -> bool:
    """Return False for enum/bool switches, magic IDs, trade-count zeros, or disabled EA sub-modules."""
    if not getattr(sp, "tunable", True):
        return False
    nl = str(sp.name or "").strip().lower()
    if nl in _NON_TUNABLE_EXACT:
        return False
    if sp.kind == "int" and (sp.hi - sp.lo) <= 5 and (
        nl.startswith(("is", "use", "enable", "show", "apply", "allow"))
        or nl.endswith(("mode", "type", "rule"))
    ):
        return False
    bp = base_params or {}
    val = bp.get(sp.name, sp.default)
    # Caps like MaxTrades=1, MaxBuy=1, MaxSell=1 must not be nudged down to 0 (kills all trading)
    if nl in ("maxtrades", "maxbuy", "maxsell", "max_open", "max_positions") and float(val) <= 1.0 and sp.lo <= 0.0:
        return False
    # Inactive feature groups based on EA mode switches
    vol_mode = bp.get("Volume")
    if vol_mode is not None:
        vm = int(round(float(vol_mode)))
        if nl == "lots" and vm != 0:
            return False
        if nl == "lotspermoney" and vm != 1:
            return False
        if nl == "riskpercent" and vm != 2:
            return False
        if nl == "riskmoney" and vm != 3:
            return False
    if bp.get("TargetCalcMode") is not None and int(round(float(bp["TargetCalcMode"]))) == 0 and nl == "targetvalue":
        return False
    if bp.get("StopCalcMode") is not None and int(round(float(bp["StopCalcMode"]))) == 0 and nl == "stopvalue":
        return False
    if bp.get("BeCalcMode") is not None and int(round(float(bp["BeCalcMode"]))) == 0 and nl in ("betriggervalue", "bebuffervalue"):
        return False
    if bp.get("TslCalcMode") is not None and int(round(float(bp["TslCalcMode"]))) == 0 and nl in ("tsltriggervalue", "tslvalue", "tslstepvalue"):
        return False
    return True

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
    alt_order_type: Optional[np.ndarray] = None   # optional opposite-side OCO leg (0=none, 1=limit, 2=stop)
    alt_limit_price: Optional[np.ndarray] = None  # trigger price for opposite-side OCO leg
    alt_risk_dist: Optional[np.ndarray] = None    # SL distance for opposite-side OCO leg (falls back to risk_dist)
    alt_tp_dist: Optional[np.ndarray] = None      # TP distance for opposite-side OCO leg (falls back to tp_dist)
    size_mult: Optional[np.ndarray] = None        # relative risk multiplier (NaN/None => 1.0)
    slippage_px: Optional[np.ndarray] = None      # dynamic per-bar slippage in price units (optional override)

    @staticmethod
    def empty(n):
        return Signals(np.zeros(n, np.int8), np.zeros(n), np.zeros(n, np.int8), np.full(n, np.nan))

OPTIONAL_SIGNAL_FIELDS = (
    "risk_dist", "exit_signal", "exit_stop_px", "tp_dist", "trail_atr_mult",
    "max_hold_bars", "eod_flatten", "order_type", "limit_price",
    "alt_order_type", "alt_limit_price", "alt_risk_dist", "alt_tp_dist",
    "size_mult", "slippage_px",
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
    if sig.alt_order_type is not None and np.any(sig.alt_order_type != 0):
        used.append("oco_bracket")
    if sig.size_mult is not None and np.any(np.isfinite(sig.size_mult) & (np.abs(sig.size_mult - 1.0) > 1e-6)):
        used.append("size_mult")
    return used

class StrategyNotBacktestable(ValueError): ...

class Strategy:
    key = "base"; label = "base"; PARAMS: tuple = ()
    TIMEFRAME: Optional[str] = None
    AUX_TIMEFRAMES: tuple = ()
    MARKET: Optional[str] = None
    INSTRUMENTS: tuple = ()
    AUX_SYMBOLS: tuple = ()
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
        inst = type(self)(params={**self.params, **kw}, **self.meta)
        for attr in ("TIMEFRAME", "AUX_TIMEFRAMES", "INSTRUMENTS", "AUX_SYMBOLS", "MARKET"):
            if attr in self.__dict__:
                setattr(inst, attr, getattr(self, attr))
        return inst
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


def _norm_tf(tf, fallback: str = "") -> str:
    raw = str(tf or "").strip()
    if not raw:
        return fallback
    try:
        from core.set_parser import normalize_timeframe_label
        return normalize_timeframe_label(raw, fallback)
    except Exception:
        low = raw.lower()
        aliases = {"m1": "1m", "m5": "5m", "m15": "15m", "m30": "30m", "h1": "1h", "h4": "4h", "d1": "1d", "w1": "1w"}
        return aliases.get(low, low if low in S.BAR_MINUTES_MAP else fallback)

def wilder_atr(high, low, close, period: int = 14) -> np.ndarray:
    """Compute Wilder-smoothed ATR (alpha=1/period) causally from OHLC arrays."""
    hi = np.asarray(high, dtype=float)
    lo = np.asarray(low, dtype=float)
    cl = np.asarray(close, dtype=float)
    if len(cl) == 0:
        return np.zeros(0, dtype=float)
    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    return pd.Series(tr).ewm(alpha=1.0 / max(1, int(period)), adjust=False).mean().to_numpy(dtype=float)


def broker_server_time(times, offset_h: int = 2, dst_mode: int = 1) -> pd.Series:
    """Convert UTC timestamps to timezone-naive broker server wall-clock time.

    dst_mode:
      0 = fixed UTC + offset_h hours
      1 = EU/MT5 EET/EEST DST (adds +1h during Europe/Athens summer DST; standard for XM/IC/FTMO/Pepperstone)
      2 = US EST/EDT DST (adds +1h during America/New_York summer DST)
    """
    utc = pd.DatetimeIndex(pd.to_datetime(times, utc=True))
    base = pd.Timedelta(hours=int(offset_h))
    dm = int(dst_mode or 0)
    if dm == 1:
        loc = utc.tz_convert("Europe/Athens")
        is_dst = ((loc.tz_localize(None) - utc.tz_localize(None)).total_seconds() > 2 * 3600 + 60).astype(int)
        wall = utc.tz_localize(None) + base + pd.to_timedelta(is_dst, unit="h")
    elif dm == 2:
        loc = utc.tz_convert("America/New_York")
        is_dst = ((utc.tz_localize(None) - loc.tz_localize(None)).total_seconds() < 5 * 3600 - 60).astype(int)
        wall = utc.tz_localize(None) + base + pd.to_timedelta(is_dst, unit="h")
    else:
        wall = utc.tz_localize(None) + base
    return pd.Series(wall)

# ── Built-in causal strategy (only LiquiditySweepStrategy is bundled; all others live in strategies_custom/ + State/strategies.json) ──
try:
    from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy
    register_strategy(LiquiditySweepStrategy)
except Exception:
    pass

# ═════════════════════════════════════════════════════════════════════════════
CANDIDATE_ADAPTERS = {"liquidity_sweep"}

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
    try:
        from .instrument_resolver import default_symbol as _resolve_default_symbol
        return _resolve_default_symbol(
            sdef.get("market", "auto"),
            sdef.get("instruments") or [],
            preferred_symbols=SYMBOL_MAP,
        )
    except Exception:
        ins = sdef.get("instruments") or []
        return ins[0] if ins else "EURUSD=X"

def _load_candidates():
    try:
        from core.strategy_registry import list_strategies
        return list_strategies()
    except Exception:
        try:
            return json.loads(S.CANDIDATES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []

def build(key, params=None):
    if key in _REG:
        return _REG[key](params=params)
    raise StrategyNotBacktestable(f"Adapter '{key}' is not registered (only liquidity_sweep or uploaded custom strategies are supported).")

def _signals_from_sandbox_dict(d: dict) -> Signals:
    dir_arr = np.asarray([0 if v is None else int(v) for v in d["direction"]], dtype=np.int8)
    conf_arr = np.asarray([0.0 if v is None else float(v) for v in d["conf"]], dtype=np.float64)
    grade_arr = np.asarray([0 if v is None else int(v) for v in d["grade"]], dtype=np.int8)
    rd_arr = np.asarray([np.nan if v is None else float(v) for v in d["risk_dist"]], dtype=np.float64)
    sig = Signals(direction=dir_arr, conf=conf_arr, grade=grade_arr, risk_dist=rd_arr)
    int_fields = {"exit_signal", "eod_flatten", "order_type", "alt_order_type"}
    for fn in OPTIONAL_SIGNAL_FIELDS:
        if fn == "risk_dist" or fn not in d or d[fn] is None:
            continue
        if fn in int_fields:
            setattr(sig, fn, np.asarray([0 if v is None else int(v) for v in d[fn]], dtype=np.int8))
        else:
            setattr(sig, fn, np.asarray([np.nan if v is None else float(v) for v in d[fn]], dtype=np.float64))
    return sig


class SandboxedStrategy(Strategy):
    """Proxy Strategy executing untrusted custom code exclusively inside an isolated subprocess."""
    _source: str = ""
    _filename: str = "<sandbox_strategy>"
    _class_name: str = ""
    _uses_context_flag: bool = False

    def uses_context(self) -> bool:
        return bool(self._uses_context_flag)

    def generate(self, df) -> Signals:
        from .code_validator import run_strategy_in_sandbox
        res = run_strategy_in_sandbox(
            self._source, df, class_name=self._class_name, params=self.params,
            meta=self.meta, mode="generate", filename=self._filename, persistent=True,
        )
        return _signals_from_sandbox_dict(res)

    def generate_with_context(self, df, data_ctx: dict) -> Signals:
        if not self._uses_context_flag:
            return self.generate(df)
        from .code_validator import run_strategy_in_sandbox
        res = run_strategy_in_sandbox(
            self._source, df, class_name=self._class_name, params=self.params,
            meta=self.meta, mode="generate_with_context", data_ctx=data_ctx,
            filename=self._filename, persistent=True,
        )
        return _signals_from_sandbox_dict(res)


def build_sandboxed_strategy_from_source(
    src: str,
    *,
    symbol: str = "EURUSD=X",
    params: dict = None,
    filename: str = "<sandbox_strategy>",
    fallback_key: str = "custom_strategy",
    persistent: bool = True,
) -> tuple["SandboxedStrategy", dict]:
    """Validate untrusted strategy Python source via AST gate and instantiate a SandboxedStrategy proxy."""
    import hashlib as _hl
    from .code_validator import run_strategy_in_sandbox, validate_strategy_code

    vr = validate_strategy_code(src)
    if not vr.ok:
        raise StrategyNotBacktestable(f"Custom strategy failed AST safety gate: {'; '.join(vr.errors[:3])}")
    try:
        meta_info = run_strategy_in_sandbox(
            src, None, class_name=vr.class_name, mode="meta",
            filename=filename, persistent=persistent,
        )
    except Exception as exc:
        raise StrategyNotBacktestable(f"Custom strategy failed sandbox load: {exc}") from exc

    src_sha = _hl.sha256(src.encode("utf-8", errors="replace")).hexdigest()[:16]
    cls_name = str(meta_info.get("class_name") or vr.class_name or fallback_key)
    param_specs = tuple(
        ParamSpec(
            str(p["name"]), float(p["default"]), float(p["lo"]),
            float(p["hi"]), float(p["step"]), str(p.get("kind") or "float"),
            bool(p.get("tunable", True)),
        )
        for p in (meta_info.get("params") or [])
    )
    cls_attrs = {
        "__qualname__": f"{cls_name}:{src_sha}",
        "key": meta_info.get("key") or fallback_key,
        "label": meta_info.get("label") or cls_name,
        "PARAMS": param_specs,
        "TIMEFRAME": _norm_tf(meta_info.get("timeframe"), "") or meta_info.get("timeframe"),
        "MARKET": meta_info.get("market"),
        "INSTRUMENTS": tuple(meta_info.get("instruments") or ()),
        "AUX_SYMBOLS": tuple(meta_info.get("aux_symbols") or ()),
        "AUX_TIMEFRAMES": tuple(
            _norm_tf(t, str(t or "").strip().lower())
            for t in (meta_info.get("aux_timeframes") or ())
            if str(t or "").strip()
        ),
        "GATE_POLICY": str(meta_info.get("gate_policy") or "legacy"),
        "ALLOW_REVERSAL": bool(meta_info.get("allow_reversal", False)),
        "EOD_FLATTEN": bool(meta_info.get("eod_flatten", False)),
        "PENDING_TTL_BARS": int(meta_info.get("pending_ttl_bars", 10)),
        "EXIT_STOP_LABEL": str(meta_info.get("exit_stop_label") or "channel_exit"),
        "EXECUTION_RULES": dict(meta_info.get("execution_rules") or {}),
        "PARTIAL_STAGES": meta_info.get("partial_stages"),
        "_source": src,
        "_filename": filename,
        "_class_name": cls_name,
        "_uses_context_flag": bool(meta_info.get("uses_context", False)),
    }
    proxy_cls = type(cls_name, (SandboxedStrategy,), cls_attrs)
    strat_inst = proxy_cls(params=params, symbol=symbol)
    return strat_inst, meta_info


def resolve(ref: str, symbol: str = None, params: dict = None):
    """ref: unified strategy id | 'candidate:<id>' | 'adapter:<key>' | 'custom:<id>'  ->  (strategy, info)"""
    # ── custom uploaded Python strategy ──────────────────────────────────────
    if ref.startswith("custom:"):
        cid = ref.split(":", 1)[1]
        import pathlib as _pl
        py_path = _pl.Path(__file__).parent.parent / "strategies_custom" / f"{cid}.py"
        if not py_path.exists():
            raise StrategyNotBacktestable(f"Custom strategy file not found: {py_path}")
        src = py_path.read_text(encoding="utf-8")

        sym = symbol or "EURUSD=X"
        # Preserve the registry's human-readable name & lineage instead of overwriting with raw class name
        sdef = _registry_def(cid)
        if not sdef:
            for cand in _load_candidates():
                if str(cand.get("adapter") or "") == ref or str(cand.get("id") or "") == cid:
                    sdef = cand
                    break
        # Resolve per-symbol preset params & timeframe when sdef uses params_by_symbol
        preset_tf = None
        base_params = (sdef or {}).get("params")
        has_pbs = bool(sdef and isinstance(sdef.get("params_by_symbol"), dict) and sdef["params_by_symbol"])
        if has_pbs:
            try:
                from core.strategy_registry import get_symbol_preset
                _preset = get_symbol_preset(sdef, sym)
                if _preset:
                    preset_tf = _preset.get("timeframe") or None
                    if _preset.get("params"):
                        base_params = {**(base_params or {}), **(_preset.get("params") or {})}
            except Exception:
                pass
        eff_params = params if params is not None else base_params
        strat_inst, meta_info = build_sandboxed_strategy_from_source(
            src, symbol=sym, params=eff_params, filename=str(py_path), fallback_key=cid, persistent=True,
        )
        cls_name = str(meta_info.get("class_name") or cid)
        disp_name = (sdef or {}).get("name") or meta_info.get("label") or cls_name
        lineage = (sdef or {}).get("lineage_id") or (sdef or {}).get("parent_id") or cid
        eff_info = {"name": disp_name, "symbol": sym, "kind": "custom", "lineage_id": lineage}
        eff_tf_raw = preset_tf or ((sdef or {}).get("timeframe") if (sdef and not has_pbs) else None)
        eff_tf = _norm_tf(eff_tf_raw, "")
        if eff_tf:
            eff_info["timeframe"] = eff_tf
            try:
                strat_inst.TIMEFRAME = eff_tf
                if isinstance(getattr(strat_inst, "meta", None), dict):
                    strat_inst.meta["timeframe"] = eff_tf
            except Exception:
                pass
        if sdef and sdef.get("instruments"):
            try:
                inst_tup = tuple(sdef["instruments"])
                strat_inst.INSTRUMENTS = inst_tup
                if isinstance(getattr(strat_inst, "meta", None), dict):
                    strat_inst.meta["instruments"] = inst_tup
            except Exception:
                pass
        return strat_inst, eff_info

    if ref.startswith("adapter:"):
        key = ref.split(":", 1)[1]
        if key not in CANDIDATE_ADAPTERS: raise StrategyNotBacktestable(f"unknown adapter '{key}'")
        sym = symbol or "EURUSD=X"
        strat = build(key)
        if isinstance(getattr(strat, "meta", None), dict):
            strat.meta.setdefault("symbol", sym)
        return strat, {"name": f"adapter:{key}", "symbol": sym, "kind": "adapter"}

    if ref in _REG:
        strat = _REG[ref]()
        sym = symbol or ((getattr(strat, "INSTRUMENTS", None) or ["XAUUSD=X"])[0])
        if isinstance(getattr(strat, "meta", None), dict):
            strat.meta.setdefault("symbol", sym)
        return strat, {"name": getattr(strat, "label", ref), "symbol": sym, "kind": "native", "lineage_id": ref}

    # ── unified registry lookup (handles seeded, candidate:<id>, strat_*, custom_*) ──
    cid = ref.split(":", 1)[-1] if (ref.startswith("candidate:") or ref.startswith("strat_")) else ref
    sdef = _registry_def(cid) or _registry_def(ref)
    if sdef:
        ad = str(sdef.get("adapter") or "")
        sym = symbol or default_symbol(sdef)
        if ad.startswith("custom:"):
            eff_params = params
            preset_tf = None
            has_pbs = bool(isinstance(sdef.get("params_by_symbol"), dict) and sdef["params_by_symbol"])
            if has_pbs:
                try:
                    from core.strategy_registry import get_symbol_preset
                    _preset = get_symbol_preset(sdef, sym)
                    if _preset:
                        preset_tf = _preset.get("timeframe") or None
                        if eff_params is None:
                            eff_params = {**(sdef.get("params") or {}), **(_preset.get("params") or {})}
                except Exception:
                    if eff_params is None:
                        eff_params = sdef.get("params")
            elif eff_params is None:
                eff_params = sdef.get("params")
            strat, info = resolve(ad, sym, params=eff_params)
            info["name"] = sdef.get("name", info["name"])
            info["lineage_id"] = sdef.get("lineage_id") or sdef.get("parent_id") or cid
            eff_tf_raw = preset_tf or (sdef.get("timeframe") if not has_pbs else None)
            eff_tf = _norm_tf(eff_tf_raw, "")
            if eff_tf:
                info["timeframe"] = eff_tf
                try:
                    strat.TIMEFRAME = eff_tf
                    if isinstance(getattr(strat, "meta", None), dict):
                        strat.meta["timeframe"] = eff_tf
                except Exception:
                    pass
            if sdef.get("instruments"):
                try:
                    strat.INSTRUMENTS = tuple(sdef["instruments"])
                    if isinstance(getattr(strat, "meta", None), dict):
                        strat.meta["instruments"] = tuple(sdef["instruments"])
                except Exception:
                    pass
            return strat, info
        if ad in CANDIDATE_ADAPTERS:
            eff_params = params
            preset_tf = None
            has_pbs = bool(isinstance(sdef.get("params_by_symbol"), dict) and sdef["params_by_symbol"])
            if has_pbs:
                try:
                    from core.strategy_registry import get_symbol_preset
                    _preset = get_symbol_preset(sdef, sym)
                    if _preset:
                        preset_tf = _preset.get("timeframe") or None
                        if eff_params is None:
                            eff_params = {**(sdef.get("params") or {}), **(_preset.get("params") or {})}
                except Exception:
                    if eff_params is None:
                        eff_params = sdef.get("params")
            elif eff_params is None:
                eff_params = sdef.get("params")
            strat = build(ad, eff_params)
            if isinstance(getattr(strat, "meta", None), dict):
                strat.meta.setdefault("symbol", sym)
            eff_tf = _norm_tf(preset_tf or sdef.get("timeframe") or getattr(strat, "TIMEFRAME", None) or "", "")
            if eff_tf:
                try:
                    strat.TIMEFRAME = eff_tf
                    if isinstance(getattr(strat, "meta", None), dict):
                        strat.meta["timeframe"] = eff_tf
                except Exception:
                    pass
            if sdef.get("instruments"):
                try:
                    strat.INSTRUMENTS = tuple(sdef["instruments"])
                except Exception:
                    pass
            info_out = {
                "name": sdef.get("name", cid),
                "symbol": sym,
                "kind": "registry" if sdef.get("live_ready") else "candidate",
                "lineage_id": sdef.get("lineage_id") or sdef.get("parent_id") or cid,
                "live_ready_flag": sdef.get("live_ready"),
                "candidate": sdef,
            }
            if eff_tf:
                info_out["timeframe"] = eff_tf
            return strat, info_out
        raise StrategyNotBacktestable(
            f"strategy '{sdef.get('name', cid)}' has status '{sdef.get('status')}' and no executable adapter. "
            f"Attach adapter (one of {sorted(CANDIDATE_ADAPTERS)}) or upload Python code before backtesting."
        )

    raise StrategyNotBacktestable(f"strategy '{ref}' not found or has no backtest adapter configured.")

def list_backtestable():
    out = []
    for c in _load_candidates():
        sid = str(c.get("id") or "")
        ad = str(c.get("adapter") or "")
        sym = default_symbol(c)
        tf = _norm_tf(c.get("timeframe"), "") or None
        if ad.startswith("custom:"):
            import pathlib as _pl
            cid = ad.split(":", 1)[1]
            ok = (_pl.Path(__file__).parent.parent / "strategies_custom" / f"{cid}.py").exists()
            if ok and not tf:
                try:
                    st_obj, _ = resolve(ad, sym)
                    tf = _norm_tf(getattr(st_obj, "TIMEFRAME", None), "") or None
                except Exception:
                    pass
            out.append({"ref": ad, "id": sid, "name": c.get("name", sid), "kind": "custom", "backtestable": ok,
                        "symbol": sym, "timeframe": tf or "15m", "live_ready": bool(c.get("live_ready")), "enabled": bool(c.get("enabled", True)),
                        "reason": None if ok else f"custom file {cid}.py missing"})
        elif ad in CANDIDATE_ADAPTERS:
            is_live = bool(c.get("live_ready"))
            out.append({"ref": sid, "id": sid, "name": c.get("name", sid),
                        "kind": "registry" if is_live else "candidate", "backtestable": True,
                        "symbol": sym, "timeframe": tf or "15m", "live_ready": is_live, "enabled": bool(c.get("enabled", True)),
                        "reason": None})
        else:
            out.append({"ref": sid, "id": sid, "name": c.get("name", sid), "kind": "candidate", "backtestable": False,
                        "symbol": sym, "timeframe": tf or "15m", "live_ready": False, "enabled": bool(c.get("enabled", True)),
                        "reason": f"status={c.get('status')}: no executable adapter attached"})
    if "liquidity_sweep" in _REG and not any(x.get("ref") in ("liquidity_sweep", "adapter:liquidity_sweep") for x in out):
        out.append({"ref": "adapter:liquidity_sweep", "id": "liquidity_sweep", "name": "Liquidity Sweep (Stop-Hunt Reversal)",
                    "kind": "candidate", "backtestable": True, "symbol": "XAUUSD=X", "live_ready": False, "enabled": True, "reason": None})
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

def _parse_item_ts(ev):
    raw_ts = ev.get("event_utc") or ev.get("datetime") or ev.get("time_utc") if isinstance(ev, dict) else ev
    if not raw_ts:
        return None
    try:
        t = pd.Timestamp(raw_ts)
        return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    except Exception:
        return None


def _tf_step_timedelta(tf_label: str) -> pd.Timedelta:
    mins = S.BAR_MINUTES_MAP.get(str(tf_label or "").strip().lower(), 60)
    return pd.Timedelta(minutes=int(mins))


def _filter_htf_by_cutoff(htf: dict = None, close_cutoff=None) -> dict:
    """Filter HTF frames by closed-bar avail_ns <= close_cutoff so in-progress buckets never leak."""
    if not htf:
        return {}
    if close_cutoff is None:
        return dict(htf)
    ts_c = pd.Timestamp(close_cutoff)
    ts_c = ts_c.tz_localize("UTC") if ts_c.tzinfo is None else ts_c.tz_convert("UTC")
    cut_ns = int(ts_c.as_unit("ns").value)
    out = {}
    for k, v in htf.items():
        if isinstance(v, pd.DataFrame) and "avail_ns" in v.columns and len(v):
            out[k] = v[v["avail_ns"].to_numpy(dtype="int64") <= cut_ns].reset_index(drop=True)
        else:
            out[k] = v
    return out


def split_aux_and_tf_data(aux_data: dict = None, htf: dict = None, close_cutoff=None, symbol_cutoff=None) -> tuple[dict, dict]:
    """Separate symbol aux_data vs '__tf__:<tf>' entries and filter BOTH symbol aux and sub-TFs causally."""
    clean_aux = {}
    tf_map = _filter_htf_by_cutoff(htf, close_cutoff)
    sym_cut_ts = None
    if symbol_cutoff is not None:
        sc = pd.Timestamp(symbol_cutoff)
        sym_cut_ts = sc.tz_localize("UTC") if sc.tzinfo is None else sc.tz_convert("UTC")
    close_cut_ts = None
    if close_cutoff is not None:
        cc = pd.Timestamp(close_cutoff)
        close_cut_ts = cc.tz_localize("UTC") if cc.tzinfo is None else cc.tz_convert("UTC")

    for k, v in (aux_data or {}).items():
        if isinstance(k, str) and k.startswith("__tf__:"):
            raw_lbl = k.split(":", 1)[1].strip()
            tf_lbl = _norm_tf(raw_lbl, raw_lbl.lower())
            if isinstance(v, pd.DataFrame):
                df_tf = v
                if close_cut_ts is not None and "time" in df_tf.columns and len(df_tf):
                    t_open = pd.to_datetime(df_tf["time"], utc=True)
                    step = _tf_step_timedelta(tf_lbl)
                    df_tf = df_tf[(t_open + step) <= close_cut_ts].reset_index(drop=True)
                tf_map[tf_lbl] = df_tf
        elif isinstance(v, pd.DataFrame) and "time" in v.columns and len(v):
            df_sym = v
            if sym_cut_ts is not None:
                df_sym = df_sym[pd.to_datetime(df_sym["time"], utc=True) <= sym_cut_ts].reset_index(drop=True)
            elif close_cut_ts is not None:
                df_sym = df_sym[pd.to_datetime(df_sym["time"], utc=True) < close_cut_ts].reset_index(drop=True)
            clean_aux[k] = df_sym
        elif isinstance(v, list) and (close_cut_ts is not None or sym_cut_ts is not None):
            ev_cut = close_cut_ts if close_cut_ts is not None else sym_cut_ts
            clean_aux[k] = [
                ev for ev in v
                if (_parse_item_ts(ev) is None or _parse_item_ts(ev) <= ev_cut)
            ]
        else:
            clean_aux[k] = v
    return clean_aux, tf_map


def _build_htf_ctx(df: pd.DataFrame) -> dict:
    """Build causal higher-timeframe bars matching BacktestContext._build_htf()."""
    if df is None or df.empty or "time" not in df.columns:
        return {}
    x = df.copy()
    x["time"] = pd.to_datetime(x["time"], utc=True)
    x = x.set_index("time")
    if "volume" not in x.columns:
        x["volume"] = x["tick_count"] if "tick_count" in x.columns else 0.0
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    htf = {}
    for name, per in (("1h", "1h"), ("4h", "4h"), ("1d", "1D")):
        if name == "1d" and getattr(S, "D1_ROLLOVER_MODE", "utc") == "broker":
            from .data_store import _resample_ohlcv
            fb = _resample_ohlcv(df, 1440, d1_mode="broker")
            t_ns = pd.to_datetime(fb["time"], utc=True).dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]").astype("int64")
            fb["avail_ns"] = t_ns + int(pd.Timedelta("1D").value)
            htf[name] = fb
        else:
            f = x.resample(per).agg(agg).dropna().reset_index()
            t_ns = f["time"].dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]").astype("int64")
            f["avail_ns"] = t_ns + int(pd.Timedelta(per).value)
            htf[name] = f
    return htf


def _poison_future(df: pd.DataFrame, j: int, rng, aux_data: dict = None, cutoff=None, close_cutoff=None):
    """Copy of df where every bar AFTER j is randomly rescaled. A causal signal at j cannot notice."""
    p = df.copy()
    m = len(p) - (j + 1)
    if m > 0:
        for c in ("open", "high", "low", "close", "volume", "spread", "spread_max", "slippage"):
            if c in p.columns:
                v = p[c].to_numpy(float).copy()
                v[j + 1:] = v[j + 1:] * rng.uniform(0.5, 2.0, m)
                p[c] = v
    aux_p = aux_data
    if aux_data and cutoff is not None:
        aux_p = {}
        eff_close = close_cutoff if close_cutoff is not None else cutoff
        for k, v in aux_data.items():
            if isinstance(v, pd.DataFrame) and "time" in v.columns:
                v2 = v.copy()
                t_col = pd.to_datetime(v2["time"], utc=True)
                if isinstance(k, str) and k.startswith("__tf__:"):
                    tf_lbl = k.split(":", 1)[1].strip().lower()
                    late = ((t_col + _tf_step_timedelta(tf_lbl)) > eff_close).to_numpy()
                else:
                    late = (t_col > cutoff).to_numpy()
                for c in ("open", "high", "low", "close", "volume"):
                    if c in v2.columns and late.any():
                        a = v2[c].to_numpy(float).copy()
                        a[late] = a[late] * rng.uniform(0.5, 2.0, int(late.sum()))
                        v2[c] = a
                aux_p[k] = v2
            elif isinstance(v, list):
                kept = []
                for ev in v:
                    ts = _parse_item_ts(ev)
                    if ts is None or ts <= cutoff:
                        kept.append(dict(ev) if isinstance(ev, dict) else ev)
                aux_p[k] = kept
            else:
                aux_p[k] = v.copy() if hasattr(v, "copy") else v
    return p, aux_p


def causality_check(strategy: Strategy, df: pd.DataFrame, n_samples=8, seed=1, bar_minutes: int = None,
                    aux_data: dict = None, signal_samples: int = 24, poison_samples: int = 12,
                    strict_non_vacuous: bool = False):
    """Look-ahead guard. For every sampled bar j the signal tuple (ALL signal fields) must be identical when
      (a) the strategy only sees df[:j+1] (+ aux data <= t[j])      -> truncation test
      (b) bars after j are replaced by random rescaled values       -> poison test (same length, no slicing artefacts)
    Sampling is stratified: `n_samples` random bars + up to `signal_samples` bars where the full-data run FIRES a signal
    (random bars are almost always signal-free, which makes the comparison vacuous) + the bar before some of them
    (a leak can also suppress or delay a signal). Pass a per-job `seed`; the default seed makes the same bars repeat."""
    df_in = df.copy()
    n = len(df_in); rng = np.random.default_rng(seed)
    base_warm = S.scale_bars_from_15m(260, bar_minutes, min_bars=15) if bar_minutes else 260
    lo = min(base_warm, max(5, n // 3))
    hi = max(lo + 1, n - 2)
    uses_ctx = strategy.uses_context()
    sym = strategy.meta.get("symbol") or (getattr(strategy, "INSTRUMENTS", None) or [None])[0]
    times = pd.to_datetime(df_in["time"], utc=True) if "time" in df_in.columns else None
    strat_tf_norm = _norm_tf(getattr(strategy, "TIMEFRAME", "1h") or "1h", "1h")
    eff_bm = int(bar_minutes or S.BAR_MINUTES_MAP.get(strat_tf_norm, 60))
    primary_lbl = next((k for k, v in S.BAR_MINUTES_MAP.items() if int(v) == eff_bm), None)
    primary_step = pd.Timedelta(minutes=eff_bm)
    full_sym_cut = times.iloc[-1] if (times is not None and len(times)) else None
    full_close = (times.iloc[-1] + primary_step) if (times is not None and len(times)) else None
    raw_full_htf = _build_htf_ctx(df_in) if uses_ctx else {}
    full_htf = _filter_htf_by_cutoff(raw_full_htf, full_close) if uses_ctx else {}
    full_aux_clean, full_tf_map = split_aux_and_tf_data(aux_data, full_htf, close_cutoff=full_close, symbol_cutoff=full_sym_cut)
    if uses_ctx and primary_lbl:
        full_tf_map.setdefault(primary_lbl, df_in)
    full_ctx = {"aux": full_aux_clean, "htf": full_htf, "tf": full_tf_map, "symbol": sym}
    full = strategy.generate_with_context(df_in, full_ctx) if uses_ctx else strategy.generate(df_in)
    fired = np.flatnonzero(np.asarray(full.direction) != 0)
    fired = fired[(fired >= lo) & (fired < hi)]
    pick = rng.choice(fired, size=min(int(signal_samples), len(fired)), replace=False) if len(fired) else np.array([], dtype=int)
    idx = sorted(set(rng.integers(lo, hi, n_samples).tolist()) | set(int(x) for x in pick)
                 | set(int(x) - 1 for x in pick[: max(1, len(pick) // 3)] if int(x) - 1 >= lo))
    bad = []

    def _cmp(j, part, kind):
        a, b = _sig_tuple(full, j), _sig_tuple(part, j)
        if a != b:
            diff_fields = [nm for nm, va, vb in zip(("direction", "conf", "grade") + OPTIONAL_SIGNAL_FIELDS, a, b) if va != vb]
            bad.append({"bar": int(j), "test": kind, "fields": diff_fields, "full": a, "causal": b})

    for j in idx:                                                     # (a) truncation
        df_slice = df_in.iloc[: j + 1].reset_index(drop=True)
        if uses_ctx:
            cutoff = times.iloc[j] if times is not None else None
            close_cut = (cutoff + primary_step) if cutoff is not None else None
            part_htf = _filter_htf_by_cutoff(_build_htf_ctx(df_slice), close_cut)
            if times is not None and aux_data:
                clean_aux, part_tf = split_aux_and_tf_data(aux_data, part_htf, close_cutoff=close_cut, symbol_cutoff=cutoff)
            else:
                clean_aux, part_tf = {}, dict(part_htf)
            if primary_lbl:
                part_tf.setdefault(primary_lbl, df_slice)
            part = strategy.generate_with_context(
                df_slice, {"aux": clean_aux, "htf": part_htf, "tf": part_tf, "symbol": sym}
            )
        else:
            part = strategy.generate(df_slice)
        _cmp(j, part, "truncate")
    poison_idx = sorted(set(int(x) for x in pick[:poison_samples]) | set(idx[: max(0, poison_samples - len(pick))]))[:poison_samples]
    for j in poison_idx:                                              # (b) poison the future
        cutoff = times.iloc[j] if times is not None else None
        close_cut = (cutoff + primary_step) if cutoff is not None else None
        dfp, auxp = _poison_future(df_in, j, rng, aux_data, cutoff, close_cutoff=close_cut)
        p_htf = _filter_htf_by_cutoff(_build_htf_ctx(dfp), close_cut) if uses_ctx else {}
        # Keep poisoned future __tf__:* bars in p_tf (close_cutoff=None) so strategies peeking past close_cut fail!
        clean_aux_p, p_tf = split_aux_and_tf_data(auxp, p_htf, close_cutoff=None, symbol_cutoff=None) if uses_ctx else ({}, {})
        if uses_ctx and primary_lbl:
            p_tf.setdefault(primary_lbl, dfp)
        part = (
            strategy.generate_with_context(dfp, {"aux": clean_aux_p, "htf": p_htf, "tf": p_tf, "symbol": sym})
            if uses_ctx else strategy.generate(dfp)
        )
        _cmp(j, part, "poison")
    vacuous = (len(fired) == 0)
    ok = (not bad) and (not (strict_non_vacuous and vacuous))
    return {"samples": len(idx), "signal_bars_tested": int(sum(1 for j in idx if j in set(int(x) for x in fired))),
            "poison_tested": len(poison_idx), "vacuous": vacuous, "mismatches": len(bad),
            "details": bad[:5], "ok": ok}
