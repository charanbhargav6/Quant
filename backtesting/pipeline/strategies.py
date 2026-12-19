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

# ── Built-in causal strategy (only LiquiditySweepStrategy is bundled; all others live in strategies_custom/ + State/strategies.json) ──
try:
    from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy
    register_strategy(LiquiditySweepStrategy)
except Exception:
    pass

# ═════════════════════════════════════════════════════════════════════════════
REGISTRY_MAP = {}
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
    if key in _REG:
        return _REG[key](params=params)
    raise StrategyNotBacktestable(f"Adapter '{key}' is not registered (only liquidity_sweep or uploaded custom strategies are supported).")

def resolve(ref: str, symbol: str = None, params: dict = None):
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
        # Preserve the registry's human-readable name & lineage instead of overwriting with raw class name
        sdef = _registry_def(cid)
        if not sdef:
            for cand in _load_candidates():
                if str(cand.get("adapter") or "") == ref or str(cand.get("id") or "") == cid:
                    sdef = cand
                    break
        eff_params = params if params is not None else (sdef or {}).get("params")
        try:
            strat_inst = strat_cls(params=eff_params)
        except TypeError:
            strat_inst = strat_cls()
        disp_name = (sdef or {}).get("name") or getattr(strat_cls, "label", None) or strat_cls.__name__
        lineage = (sdef or {}).get("lineage_id") or (sdef or {}).get("parent_id") or cid
        return strat_inst, {"name": disp_name, "symbol": sym, "kind": "custom", "lineage_id": lineage}

    if ref.startswith("adapter:"):
        key = ref.split(":", 1)[1]
        if key not in CANDIDATE_ADAPTERS: raise StrategyNotBacktestable(f"unknown adapter '{key}'")
        return build("native", key, symbol or "EURUSD=X"), {"name": f"adapter:{key}", "symbol": symbol or "EURUSD=X", "kind": "adapter"}

    if ref in _REG:
        strat = _REG[ref]()
        sym = symbol or ((getattr(strat, "INSTRUMENTS", None) or ["XAUUSD=X"])[0])
        return strat, {"name": getattr(strat, "label", ref), "symbol": sym, "kind": "native", "lineage_id": ref}

    # ── unified registry lookup (handles seeded, candidate:<id>, strat_*, custom_*) ──
    cid = ref.split(":", 1)[-1] if (ref.startswith("candidate:") or ref.startswith("strat_")) else ref
    sdef = _registry_def(cid) or _registry_def(ref)
    if sdef:
        ad = str(sdef.get("adapter") or "")
        sym = symbol or default_symbol(sdef)
        if ad.startswith("custom:"):
            eff_params = params if params is not None else sdef.get("params")
            strat, info = resolve(ad, sym, params=eff_params)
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
        tf = str(c.get("timeframe") or "").strip().lower() or None
        if ad.startswith("custom:"):
            import pathlib as _pl
            cid = ad.split(":", 1)[1]
            ok = (_pl.Path(__file__).parent.parent / "strategies_custom" / f"{cid}.py").exists()
            if ok and not tf:
                try:
                    st_obj, _ = resolve(ad, sym)
                    tf = str(getattr(st_obj, "TIMEFRAME", None) or "").strip().lower() or None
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

def _poison_future(df: pd.DataFrame, j: int, rng, aux_data: dict = None, cutoff=None):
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
        for k, v in aux_data.items():
            v2 = v.copy(); late = (pd.to_datetime(v2["time"], utc=True) > cutoff).to_numpy()
            for c in ("open", "high", "low", "close", "volume"):
                if c in v2.columns and late.any():
                    a = v2[c].to_numpy(float).copy(); a[late] = a[late] * rng.uniform(0.5, 2.0, int(late.sum())); v2[c] = a
            aux_p[k] = v2
    return p, aux_p


def causality_check(strategy: Strategy, df: pd.DataFrame, n_samples=8, seed=1, bar_minutes: int = None,
                    aux_data: dict = None, signal_samples: int = 24, poison_samples: int = 12):
    """Look-ahead guard. For every sampled bar j the signal tuple (ALL signal fields) must be identical when
      (a) the strategy only sees df[:j+1] (+ aux data <= t[j])      -> truncation test
      (b) bars after j are replaced by random rescaled values       -> poison test (same length, no slicing artefacts)
    Sampling is stratified: `n_samples` random bars + up to `signal_samples` bars where the full-data run FIRES a signal
    (random bars are almost always signal-free, which makes the comparison vacuous) + the bar before some of them
    (a leak can also suppress or delay a signal). Pass a per-job `seed`; the default seed makes the same bars repeat."""
    n = len(df); rng = np.random.default_rng(seed)
    base_warm = S.scale_bars_from_15m(260, bar_minutes, min_bars=15) if bar_minutes else 260
    lo = min(base_warm, max(5, n // 3))
    hi = max(lo + 1, n - 2)
    uses_ctx = strategy.uses_context()
    full_ctx = {"aux": aux_data or {}, "symbol": strategy.meta.get("symbol")}
    full = strategy.generate_with_context(df, full_ctx) if uses_ctx else strategy.generate(df)
    fired = np.flatnonzero(np.asarray(full.direction) != 0)
    fired = fired[(fired >= lo) & (fired < hi)]
    pick = rng.choice(fired, size=min(int(signal_samples), len(fired)), replace=False) if len(fired) else np.array([], dtype=int)
    idx = sorted(set(rng.integers(lo, hi, n_samples).tolist()) | set(int(x) for x in pick)
                 | set(int(x) - 1 for x in pick[: max(1, len(pick) // 3)] if int(x) - 1 >= lo))
    times = pd.to_datetime(df["time"], utc=True) if (aux_data and "time" in df.columns) else None
    bad = []

    def _cmp(j, part, kind):
        a, b = _sig_tuple(full, j), _sig_tuple(part, j)
        if a != b:
            diff_fields = [nm for nm, va, vb in zip(("direction", "conf", "grade") + OPTIONAL_SIGNAL_FIELDS, a, b) if va != vb]
            bad.append({"bar": int(j), "test": kind, "fields": diff_fields, "full": a, "causal": b})

    for j in idx:                                                     # (a) truncation
        df_slice = df.iloc[: j + 1].reset_index(drop=True)
        if uses_ctx:
            if times is not None and aux_data:
                cutoff = times.iloc[j]
                aux_slice = {k: v[pd.to_datetime(v["time"], utc=True) <= cutoff].reset_index(drop=True) for k, v in aux_data.items()}
            else:
                aux_slice = aux_data or {}
            part = strategy.generate_with_context(df_slice, {"aux": aux_slice, "symbol": strategy.meta.get("symbol")})
        else:
            part = strategy.generate(df_slice)
        _cmp(j, part, "truncate")
    poison_idx = sorted(set(int(x) for x in pick[:poison_samples]) | set(idx[: max(0, poison_samples - len(pick))]))[:poison_samples]
    for j in poison_idx:                                              # (b) poison the future
        cutoff = times.iloc[j] if times is not None else None
        dfp, auxp = _poison_future(df, j, rng, aux_data, cutoff)
        part = strategy.generate_with_context(dfp, {"aux": auxp or {}, "symbol": strategy.meta.get("symbol")}) if uses_ctx else strategy.generate(dfp)
        _cmp(j, part, "poison")
    return {"samples": len(idx), "signal_bars_tested": int(sum(1 for j in idx if j in set(int(x) for x in fired))),
            "poison_tested": len(poison_idx), "vacuous": len(fired) == 0, "mismatches": len(bad),
            "details": bad[:5], "ok": not bad}
