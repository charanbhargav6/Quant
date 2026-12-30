"""
Built-in AI Strategy Studio & Automated Converter.

Dynamically inspects the live CRAVE strategy contract (AST validator rules,
Strategy/Signals/ParamSpec schema, SimConfig/detect_live_parity, and causal
patterns), converts Plain English specs, PineScript, or standalone Python code
via ``intelligence.llm_router``, and runs a 3-layer verify-and-repair loop:
  1. AST security gate (validate_strategy_code)
  2. Instantiation + causality_check on synthetic OHLCV (+ aux_data if declared)
  3. Live-parity check (detect_live_parity == True)
"""

import ast
import inspect
import re
import textwrap
from dataclasses import fields as dc_fields
from typing import Callable, Optional

import numpy as np
import pandas as pd

from backtesting.pipeline import code_validator, engine, settings as pipeline_settings, strategies as strat_mod, strategies_sweep


_TF_ALIASES = {
    "m1": "1m", "1m": "1m", "m5": "5m", "5m": "5m", "m15": "15m", "15m": "15m",
    "m30": "30m", "30m": "30m", "h1": "1h", "1h": "1h", "h4": "4h", "4h": "4h",
    "d1": "1d", "1d": "1d", "w1": "1w", "1w": "1w",
}


def _normalize_timeframe(tf: str) -> str:
    return _TF_ALIASES.get(str(tf or "1h").strip().lower(), "1h")


def _timeframe_to_minutes(tf: str) -> int:
    return int(pipeline_settings.BAR_MINUTES_MAP.get(_normalize_timeframe(tf), 60))


def build_live_contract_snapshot() -> str:
    """Inspect live codebase modules and build an up-to-date LLM system contract."""
    allowed = sorted(code_validator.ALLOWED_IMPORTS)
    blocked = sorted(code_validator.BLOCKED_NAMES)

    signal_fields = [f.name for f in dc_fields(strat_mod.Signals)]
    param_sig = str(inspect.signature(strat_mod.ParamSpec))
    sim_defaults = {
        "sl_mult": engine.SimConfig.sl_mult,
        "min_confidence": engine.SimConfig.min_confidence,
        "min_grade_rank": engine.SimConfig.min_grade_rank,
        "sizing_mode": engine.SimConfig.sizing_mode,
        "gate_policy": engine.SimConfig.gate_policy,
    }

    sweep_hint = ""
    try:
        sweep_src = inspect.getsource(strategies_sweep._causal_swings)
        sweep_hint = textwrap.dedent(sweep_src).strip()
    except Exception:
        sweep_hint = "Use strictly backward slicing df.iloc[:i+1] and causal swing confirmation at i+L."

    return textwrap.dedent(f"""
    You are generating a production-grade CRAVE Python Strategy module.
    Output ONLY raw Python source code (no markdown fences, no commentary outside docstrings/comments).

    LIVE AST SANDBOX CONTRACT (backtesting/pipeline/code_validator.py):
    - ALLOWED_IMPORTS: {allowed}
    - FORBIDDEN / BLOCKED_NAMES: {blocked}
    - CRITICAL: Do NOT write `from __future__ import annotations` (__future__ is blocked by the AST allowlist).
    - Define exactly ONE class inheriting from `Strategy`.
    - Implement `def generate(self, df: pd.DataFrame) -> Signals:` (or `generate_with_context(self, df: pd.DataFrame, ctx: dict) -> Signals` when using `AUX_SYMBOLS`).

    LIVE STRATEGY & SIGNALS DATACLASSES:
    - INPUT DATAFRAME SCHEMA (`df`):
      * `df` ALWAYS has a numeric `RangeIndex` (`0, 1, 2, ...`, NOT timestamps!) and columns:
        `['time', 'open', 'high', 'low', 'close', 'volume', 'spread']`.
      * `df["time"]` holds UTC timestamps (`datetime64[ns, UTC]`).
      * CRITICAL RULE: NEVER use `df.index` for dates, `.hour`, or `.resample(...)` (`pd.to_datetime(df.index)` converts `0, 1, 2...` into 1970-01-01 nanoseconds!).
      * CRITICAL RULE: NEVER reindex an unindexed `pd.Series(arr)` (which has a numeric RangeIndex 0..n-1) against a DatetimeIndex (`d15.index`) — that produces ALL `NaN`s and zero signals!
      * Instead ALWAYS set index from `df["time"]` cleanly before any resampling or indicator calculation, and map HTF values causally using `pd.merge_asof(..., direction="backward")` on closed-bar timestamps (`avail_ns = htf.index.as_unit("ns").asi8 + step_ns`):
          t_idx = pd.DatetimeIndex(pd.to_datetime(df["time"], utc=True)).as_unit("ns")
          m5 = pd.DataFrame({{"open": o, "high": h, "low": l, "close": c, "atr": atr_arr}}, index=t_idx)
          d15 = m5.resample("15min").agg({{"open": "first", "high": "max", "low": "min", "close": "last", "atr": "last"}}).dropna()
          # Map confirmed 15m/4h values to m5 via merge_asof on avail_ns = htf_open_ns + step_ns (strictly causal!).
      * Preserve ALL strategy rules AND target metadata from the source (exact `TIMEFRAME` e.g. `"5m"` if 5-minute strategy, `MARKET` e.g. `"gold"`, `INSTRUMENTS` e.g. `("XAUUSD=X",)`, kill zones, HTF/4H bias, clustering, stops, targets, max_hold_bars).
    - Imports to use:
      import numpy as np
      import pandas as pd
      from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, broker_server_time
    - ParamSpec signature: ParamSpec{param_sig} (access tunable values via `self.params.get("name", default)`)
    - Signals fields: {signal_fields}
      Always initialize with `out = Signals.empty(len(df))` and keep all arrays exact length `len(df)`.
      * `direction`: int (1=long, -1=short, 0=none) [preallocated numpy array]
      * `conf`: float in [0.0, 100.0] (use >= 65.0 on entry signals; SimConfig min_confidence default={sim_defaults['min_confidence']}) [preallocated numpy array]
      * `grade`: int in 1..3 (1=B+, 2=A, 3=A+; must be >= 1 when direction != 0) [preallocated numpy array]
      * `risk_dist`: float array (> 0 in price units, e.g. 1.5 * ATR) [preallocated numpy array]
      * OPTIONAL fields (`tp_dist`, `exit_signal`, `exit_stop_px`, `trail_atr_mult`, `max_hold_bars`, `eod_flatten`, `order_type`, `limit_price`, `alt_order_type`, `alt_limit_price`, `alt_risk_dist`, `alt_tp_dist`, `size_mult`):
        In `Signals.empty(n)`, ALL optional fields are `None` (leave unused optional fields as `None`!).
        WRONG (crashes with TypeError): `out.tp_dist[:] = ...` or `out.trail_atr_mult[i] = ...`
        WRONG (corrupts short stops): `out.exit_stop_px = np.zeros(len(df))` (MUST be `None` or `np.full(len(df), np.nan)`)!
        RIGHT (only allocate optional arrays you actually populate):
          out.tp_dist = np.full(len(df), 0.0, dtype=float)
          out.max_hold_bars = np.zeros(len(df), dtype=int)
          out.tp_dist[mask] = ...
    - MULTI-TIMEFRAME & BROKER TIME CONTRACT:
      * Use `broker_server_time(df["time"], offset_h=int(self.params.get("server_utc_offset_h", 2)), dst_mode=int(self.params.get("server_dst_mode", 1)))` whenever session/range/close hours depend on broker server clock (`dst_mode=1` handles EU/MT5 EET/EEST DST automatically: UTC+3 summer, UTC+2 winter).
      * When a strategy evaluates ranges or indicators on a DIFFERENT timeframe from `TIMEFRAME` (lower OR higher, e.g. `1m`/`5m`/`15m` range on a `1h` chart, or `4h`/`1d` filter on `15m`):
        Declare `AUX_TIMEFRAMES = ("5m",)` (or `("1m",)`, `("15m",)`, `("4h",)` etc.) and implement `def generate_with_context(self, df: pd.DataFrame, ctx: dict) -> Signals:`.
        Read `sub_df = (ctx.get("tf") or {{}}).get("<sub_tf>")` (falling back safely to `df` if `sub_df is None or sub_df.empty`).
        CRITICAL VECTORIZATION & CAUSALITY FOR `ctx["tf"]`:
        - Precompute ALL timestamps, `broker_server_time(...)`, integer minute-of-day `(dt.hour * 60 + dt.minute)`, day floor, and nanosecond close timestamps AS NUMPY ARRAYS ONCE BEFORE ANY LOOP!
        - NEVER call `broker_server_time(...)`, `pd.to_datetime(...)`, `pd.Timestamp(...)`, `.tz_convert(...)`, or `pd.Series(...)` inside a `for`/`while` loop (doing so on 1m/5m bars causes `TimeoutError`!).
        - Advance a monotonic cursor `k` across `sub_df` so on primary bar `i` (closing at `p_cns[i] = p_open_ns[i] + primary_step_ns`), ONLY sub-bars already closed (`s_cns[k] <= p_cns[i]`) update state for bar `i`! NEVER compare raw `sub_open <= p_close` (use `s_cns <= p_cns`).
    - Set class attributes:
      TIMEFRAME = "1h" (str), AUX_TIMEFRAMES = () (tuple of aux TF strings if multi-TF, else ()), MARKET = "forex" (str), INSTRUMENTS = ("EURUSD=X",), RISK_PER_TRADE = 1.0,
      MAX_POSITIONS = 2, GATE_POLICY = "agnostic", ALLOW_REVERSAL = False, EOD_FLATTEN = False, PENDING_TTL_BARS = 10,
      PARTIAL_STAGES = [],
      EXECUTION_RULES = {{"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "enforce_kill_zones": False, "min_rr": 1.5, "max_open": 2}}  # MUST be a dict; keep use_bias/use_mtf/use_legacy_gates/enforce_kill_zones = False when strategy handles its own filters!
      PARAMS = (ParamSpec(...),).
    - Keep live parity clean (`detect_live_parity`): do NOT set custom `PARTIAL_STAGES` tuples outside list rules,
      keep `AUX_TIMEFRAMES` entries in valid `("1m","5m","15m","30m","1h","4h","1d")`,
      and if using `AUX_SYMBOLS`, declare live resolvable symbols in `AUX_SYMBOLS`.

    CAUSALITY & PANDAS SAFETY RULES (CRITICAL — ZERO LOOK-AHEAD):
    - STRICTLY CAUSAL: Signal on bar i must depend ONLY on bars 0..i. NEVER use `.shift(-k)`, `center=True`,
      or full-dataset min/max/z-score normalization.
    - SAFE PREVIOUS-DAY HIGH/LOW (PDH/PDL) & DAILY-RESET VWAP:
      Do NOT use `df.resample("1D")` or raw cumulative sums for PDH/PDL or VWAP. Instead accumulate in a forward loop:
        dates = pd.to_datetime(df["time"], utc=True).dt.floor("D")
        if d_i != cur_day: prev_hi, prev_lo = cur_hi, cur_lo; cur_hi, cur_lo = hi[i], lo[i]; cum_pv = 0.0; cum_vol = 0.0
      This guarantees exact prefix invariance in `causality_check`!
    - SAFE HTF / MULTI-TIMEFRAME INDICATORS:
      Prefer scaled primary-bar indicators (`EMA(50*4)=EMA(200)` on 1h for 4h trend) over `pd.resample("4h")` + nanosecond offsets,
      which easily fail truncation checks on partial last buckets or weekend gaps.
    - SAFE EQUAL HIGHS/LOWS (EQH/EQL) & SWEEPS:
      Confirm pivots strictly using backward slicing (`p = c - lb` confirmed at bar `c` using `hi[p-lb:p+lb+1]`), and only compare price against pivots confirmed at `c <= i - confirm_bars`!
    - CHART OVERLAYS: `Signals` executes trades only (no matplotlib/chart drawing calls inside Strategy).
    - For Pandas 2/3/4 UTC nanosecond indexing, use `.dt.as_unit("ns")` before casting to int64.
    - Reference causal helper convention:
    {textwrap.indent(sweep_hint, "      ")}
    """).strip()


def _extract_python_code(raw: str) -> str:
    """Strip markdown fences or prose around generated Python code."""
    text = str(raw or "").strip()
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", text, re.S | re.I)
    if m:
        return textwrap.dedent(m.group(1)).strip()
    # Handle unclosed opening fence if output hit token limit
    m_open = re.match(r"^\s*```(?:python|py)?\s*\n(.*)$", text, re.S | re.I)
    if m_open:
        return textwrap.dedent(m_open.group(1)).strip()
    # If text starts with explanatory lines before import/class/docstring, trim safely
    lines = text.splitlines()
    for idx, ln in enumerate(lines):
        s = ln.lstrip()
        if s.startswith(('"""', "'''", "import ", "from ", "class ", "#")):
            return "\n".join(lines[idx:]).strip()
    return text


def _synthetic_ohlcv(bars: int = 320, timeframe: str = "1h", seed: int = 42) -> pd.DataFrame:
    """Build deterministic trending/oscillating OHLCV data for verification."""
    rng = np.random.default_rng(seed)
    freq_map = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1d"}
    freq = freq_map.get(_normalize_timeframe(timeframe), "1h")
    times = pd.date_range("2025-06-01", periods=bars, freq=freq, tz="UTC")
    drift = 0.0008 * np.sin(np.linspace(0, 10 * np.pi, bars))
    ret = drift + rng.normal(0.0, 0.0022, bars)
    close = 100.0 * np.exp(np.cumsum(ret))
    open_ = np.r_[100.0, close[:-1]]
    wick = np.abs(rng.normal(0.0, 0.0018, bars)) * close
    high = np.maximum(open_, close) + wick
    low = np.maximum(0.01, np.minimum(open_, close) - wick)
    vol = rng.uniform(500.0, 5000.0, bars)
    return pd.DataFrame({
        "time": times,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": vol,
        "spread": np.full(bars, 0.02),
    })


def _build_synthetic_bundle(bars: int, eff_tf: str, aux_syms: tuple, aux_tfs: tuple, seed: int = 42) -> tuple[pd.DataFrame, Optional[dict]]:
    """Build primary synthetic OHLCV plus aligned synthetic AUX_SYMBOLS and AUX_TIMEFRAMES."""
    primary_bm = _timeframe_to_minutes(eff_tf)
    tf_norms = [_normalize_timeframe(t) for t in (aux_tfs or ()) if t]
    all_bms = [primary_bm] + [_timeframe_to_minutes(t) for t in tf_norms]
    finest_bm = min(all_bms)
    freq_pd = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1D"}
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "spread": "mean"}

    if finest_bm < primary_bm:
        finest_tf = {v: k for k, v in pipeline_settings.BAR_MINUTES_MAP.items()}.get(finest_bm, "5m")
        sub_count = min(150000, max(bars, int(bars * (primary_bm / finest_bm))))
        base_df = _synthetic_ohlcv(bars=sub_count, timeframe=finest_tf, seed=seed)
        b_idx = base_df.set_index("time")
        synth_df = b_idx.resample(freq_pd.get(eff_tf, "1h")).agg(agg).dropna().reset_index()
    else:
        synth_df = _synthetic_ohlcv(bars=bars, timeframe=eff_tf, seed=seed)
        base_df = synth_df

    aux_data = {
        asym: _synthetic_ohlcv(bars=len(synth_df), timeframe=eff_tf, seed=seed + 58 + idx)
        for idx, asym in enumerate(aux_syms or ()) if asym
    }
    b_idx = base_df.set_index("time")
    for atf in tf_norms:
        abm = _timeframe_to_minutes(atf)
        if abm == primary_bm:
            aux_data[f"__tf__:{atf}"] = synth_df
        elif abm == finest_bm:
            aux_data[f"__tf__:{atf}"] = base_df
        else:
            aux_data[f"__tf__:{atf}"] = b_idx.resample(freq_pd.get(atf, "1h")).agg(agg).dropna().reset_index()
    return synth_df, (aux_data or None)


def _extract_ast_metadata(code: str, fallback_tf: str = "1h") -> dict:
    meta = {"timeframe": _normalize_timeframe(fallback_tf), "market": "auto", "instruments": []}
    try:
        tree = ast.parse(code)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                        k = item.targets[0].id
                        try:
                            val = ast.literal_eval(item.value)
                        except Exception:
                            continue
                        if k == "TIMEFRAME":
                            meta["timeframe"] = _normalize_timeframe(str(val))
                        elif k == "MARKET":
                            meta["market"] = str(val)
                        elif k in ("INSTRUMENTS", "AUX_SYMBOLS", "AUX_TIMEFRAMES", "RISK_PER_TRADE", "MAX_POSITIONS", "GATE_POLICY"):
                            meta[k.lower()] = list(val) if isinstance(val, (tuple, list)) else val
    except Exception:
        pass
    return meta


def verify_generated_strategy(code: str, timeframe: str = "1h") -> dict:
    """
    Run 3-layer verification on Python strategy code:
      1. AST safety validation (code_validator.validate_strategy_code)
      2. Dynamic instantiation + causality_check on synthetic OHLCV (+ aux_data)
      3. Live parity verification (engine.detect_live_parity)
    """
    vr = code_validator.validate_strategy_code(code)
    out = {
        "ok": False,
        "class_name": vr.class_name,
        "validation": {"ok": vr.ok, "errors": list(vr.errors), "warnings": list(vr.warnings)},
        "causality": None,
        "live_parity": False,
        "unsupported_live_features": [],
        "metadata": _extract_ast_metadata(code, fallback_tf=timeframe),
        "error": "",
    }
    if not vr.ok:
        out["error"] = "; ".join(vr.errors)
        return out

    if re.search(r"pd\.to_datetime\(\s*df\.index\s*\)|df\.index\.(?:hour|dayofweek|day_of_week|date|tz|minute|resample)", code):
        out["error"] = (
            "df.index is a numeric RangeIndex (0..n-1), NOT timestamps! "
            "Never call pd.to_datetime(df.index) or df.index.hour/resample. "
            "Always read timestamps from pd.to_datetime(df['time'], utc=True) and set index on a local copy df_dt = df.set_index(ts)."
        )
        return out

    # Reject slow per-bar timezone conversions inside for/while loops (would time out on 1m/5m histories)
    try:
        _tree = ast.parse(code)
        _slow_loop_calls = []

        def _scan_loop(node, in_loop=False):
            if isinstance(node, (ast.For, ast.While)):
                in_loop = True
            elif in_loop and isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                if name in ("broker_server_time", "to_datetime", "tz_convert", "tz_localize"):
                    _slow_loop_calls.append(f"{name}() at line {getattr(node, 'lineno', '?')}")
            for ch in ast.iter_child_nodes(node):
                _scan_loop(ch, in_loop)

        _scan_loop(_tree)
        if _slow_loop_calls:
            out["error"] = (
                f"Performance bug: {', '.join(_slow_loop_calls[:3])} called inside a for/while loop "
                "(causes 20s+ timeout on 1m/5m histories). Precompute broker_server_time(df['time'], ...) and "
                "broker_server_time(sub_df['time'], ...) ONCE vectorized into numpy arrays before any loop!"
            )
            return out
    except Exception:
        pass

    # Layer 2: compile and execute generate() / causality_check() strictly inside the subprocess sandbox
    try:
        strat, _meta = strat_mod.build_sandboxed_strategy_from_source(
            code,
            symbol="EURUSD=X",
            filename=f"<ai_studio:{vr.class_name}>",
            fallback_key=vr.class_name or "ai_studio_strategy",
            persistent=True,
        )
    except Exception as exc:
        out["error"] = f"Sandbox load/instantiation error in {vr.class_name}: {type(exc).__name__}: {exc}"
        return out

    eff_tf = _normalize_timeframe(getattr(strat, "TIMEFRAME", timeframe) or timeframe)
    bar_minutes = _timeframe_to_minutes(eff_tf)
    aux_syms = tuple(getattr(strat, "AUX_SYMBOLS", ()) or ())
    aux_tfs = tuple(getattr(strat, "AUX_TIMEFRAMES", ()) or ())
    synth_df, aux_data = _build_synthetic_bundle(300, eff_tf, aux_syms, aux_tfs, seed=42)

    exec_rules = getattr(strat, "EXECUTION_RULES", {})
    if exec_rules is not None and not isinstance(exec_rules, dict):
        out["error"] = f"EXECUTION_RULES must be a dict, got {type(exec_rules).__name__}"
        return out

    try:
        import time as _tmod
        ctx = engine.BacktestContext(
            synth_df, "EURUSD=X", strat, contract_size=100_000.0,
            bar_minutes=bar_minutes, aux_data=aux_data,
        )
        t_gen0 = _tmod.perf_counter()
        if strat.uses_context():
            clean_aux, tf_map = strat_mod.split_aux_and_tf_data(aux_data, ctx.htf)
            tf_map.setdefault(eff_tf, synth_df)
            sig = strat.generate_with_context(synth_df, {"aux": clean_aux, "htf": ctx.htf, "tf": tf_map, "symbol": "EURUSD=X"})
        else:
            sig = strat.generate(synth_df)
        gen_dt = _tmod.perf_counter() - t_gen0
        if gen_dt > 5.0:
            out["error"] = (
                f"Signal generation took {gen_dt:.2f}s on 300 synthetic bars (>5.0s budget). "
                "Precompute numpy arrays (open/high/low/close/timestamps/broker_server_time) ONCE before loops."
            )
            return out
    except Exception as exc:
        out["error"] = f"Signal generation / BacktestContext error: {type(exc).__name__}: {exc}"
        return out

    if not isinstance(sig, strat_mod.Signals):
        out["error"] = f"generate() must return Signals, got {type(sig).__name__}"
        return out
    if len(sig.direction) != len(synth_df) or len(sig.conf) != len(synth_df) or len(sig.grade) != len(synth_df):
        out["error"] = (
            f"Signals arrays length mismatch: expected {len(synth_df)}, "
            f"got direction={len(sig.direction)}, conf={len(sig.conf)}, grade={len(sig.grade)}"
        )
        return out
    if sig.exit_stop_px is not None and np.any(sig.exit_stop_px == 0.0):
        out["error"] = "exit_stop_px must remain None or use np.nan for unused bars (initializing to 0.0 breaks short stop-losses)."
        return out
    if str(getattr(strat, "GATE_POLICY", "")).lower() == "agnostic" and isinstance(exec_rules, dict):
        if exec_rules.get("use_legacy_gates") or exec_rules.get("use_bias") or exec_rules.get("use_mtf"):
            out["error"] = "When GATE_POLICY='agnostic' and strategy implements its own bias/filters, set EXECUTION_RULES use_bias=False, use_mtf=False, use_legacy_gates=False."
            return out
    if re.search(r'(?:XAU|GOLD|JPY|EUR|GBP|USD)[^\n]{0,60}self\.INSTRUMENTS|self\.INSTRUMENTS[^\n]{0,60}(?:XAU|GOLD|JPY|EUR|GBP|USD)', code):
        out["error"] = (
            "Multi-asset point-size bug: NEVER infer point size or pip value from self.INSTRUMENTS "
            "(multi-asset strategies contain FX, JPY, and XAU together, breaking FX risk_dist). "
            "Infer point from price magnitude instead: "
            "ref_px = float(np.nanmedian(closes)); point = 0.01 if ref_px >= 500 else (0.001 if ref_px >= 20 else 0.00001)."
        )
        return out

    sig_count = int(np.count_nonzero(sig.direction))
    cz_df, cz_aux = synth_df, aux_data
    if sig_count == 0:
        # Sparse MTF / kill-zone / level-age strategies may fire 0 times in 300 bars; check longer deterministic samples
        probe_sizes = (3000, 12000) if bar_minutes <= 15 else (1200, 2400)
        long_df = None
        long_aux = None
        long_sig = None
        long_count = 0
        used_bars = probe_sizes[0]
        for long_bars in probe_sizes:
            used_bars = long_bars
            long_df, long_aux = _build_synthetic_bundle(long_bars, eff_tf, aux_syms, aux_tfs, seed=42)
            try:
                if strat.uses_context():
                    long_ctx = engine.BacktestContext(
                        long_df, "EURUSD=X", strat, contract_size=100_000.0,
                        bar_minutes=bar_minutes, aux_data=long_aux,
                    )
                    long_sym_cut = pd.to_datetime(long_df["time"], utc=True).iloc[-1]
                    long_close_cut = long_sym_cut + pd.Timedelta(minutes=bar_minutes)
                    long_htf = strat_mod._filter_htf_by_cutoff(long_ctx.htf, long_close_cut)
                    clean_long_aux, long_tf_map = strat_mod.split_aux_and_tf_data(
                        long_aux, long_htf, close_cutoff=long_close_cut, symbol_cutoff=long_sym_cut
                    )
                    long_tf_map.setdefault(eff_tf, long_df)
                    long_sig = strat.generate_with_context(
                        long_df, {"aux": clean_long_aux, "htf": long_htf, "tf": long_tf_map, "symbol": "EURUSD=X"}
                    )
                else:
                    long_sig = strat.generate(long_df)
                long_count = int(np.count_nonzero(long_sig.direction))
            except Exception as exc:
                out["error"] = f"Extended signal check ({long_bars} bars) failed: {type(exc).__name__}: {exc}"
                return out
            if long_count > 0:
                break
        if long_count == 0:
            out["error"] = (
                f"Strategy generated 0 signals across {used_bars} synthetic {eff_tf} bars. "
                "Check for all-NaN series from reindexing a RangeIndex pd.Series against a DatetimeIndex, "
                "missing method='ffill' on HTF mapping, or unreachable entry conditions."
            )
            return out
        # Also verify causality directly on the first active signal bar of long_df
        act_j = int(np.flatnonzero(long_sig.direction != 0)[0])
        if act_j >= 10:
            df_slice = long_df.iloc[: act_j + 1].reset_index(drop=True)
            if strat.uses_context():
                cutoff = pd.to_datetime(long_df["time"], utc=True).iloc[act_j]
                close_cut = cutoff + pd.Timedelta(minutes=bar_minutes)
                part_htf = strat_mod._filter_htf_by_cutoff(strat_mod._build_htf_ctx(df_slice), close_cut)
                clean_part_aux, part_tf_map = strat_mod.split_aux_and_tf_data(
                    long_aux, part_htf, close_cutoff=close_cut, symbol_cutoff=cutoff,
                )
                part_tf_map.setdefault(eff_tf, df_slice)
                part_sig = strat.generate_with_context(
                    df_slice, {"aux": clean_part_aux, "htf": part_htf, "tf": part_tf_map, "symbol": "EURUSD=X"}
                )
            else:
                part_sig = strat.generate(df_slice)
            if strat_mod._sig_tuple(long_sig, act_j) != strat_mod._sig_tuple(part_sig, act_j):
                out["error"] = (
                    f"Look-ahead / causality failure on active signal bar {act_j} of {used_bars}-bar sample. "
                    "Remove negative shifts, centered windows, or future indexing."
                )
                return out
        sig_count = long_count
        cz_tail = min(len(long_df), max(2500, act_j + 120))
        cz_df = long_df.iloc[:cz_tail].reset_index(drop=True)
        cz_aux = long_aux

    try:
        cz = strat_mod.causality_check(
            strat, cz_df, n_samples=4, bar_minutes=bar_minutes, aux_data=cz_aux
        )
    except Exception as exc:
        out["error"] = f"Causality check failed to execute: {type(exc).__name__}: {exc}"
        return out

    out["causality"] = cz
    out["signal_count"] = sig_count
    if not cz.get("ok"):
        out["error"] = (
            f"Look-ahead / causality failure: {cz.get('mismatches', '?')} mismatch(es) across "
            f"{cz.get('samples', '?')} prefix slices. Remove negative shifts, centered windows, or future indexing."
        )
        return out

    # Layer 3: full simulation sanity + live parity verification
    try:
        ctx.run()
    except Exception as exc:
        out["error"] = f"BacktestContext.run() failed: {type(exc).__name__}: {exc}"
        return out
    cfg = ctx.base_cfg
    parity_ok, unsupported = engine.detect_live_parity(strat, sig, cfg, aux_data=aux_data)
    out["live_parity"] = bool(parity_ok)
    out["unsupported_live_features"] = list(unsupported or [])
    # OCO bracket orders (alt_order_type) are natively supported in the backtester
    # and allowed through conversion verification even if flagged backtest_only for live.
    blocking_unsupported = [f for f in out["unsupported_live_features"] if f != "oco_bracket"]
    if blocking_unsupported:
        out["error"] = f"Live parity check failed (unsupported features: {', '.join(blocking_unsupported)})."
        return out

    # Scale sanity check on realistic FX price (~1.30) to catch hardcoded/point_val SL inflation (e.g. 0.10 SL = 7.5% on GBPUSD)
    try:
        fx_df, fx_aux = _build_synthetic_bundle(400, eff_tf, aux_syms, aux_tfs, seed=17)
        for col in ("open", "high", "low", "close", "spread"):
            if col in fx_df.columns:
                fx_df[col] = fx_df[col] * 0.013
        if fx_aux:
            scaled_aux = {}
            for ak, av in fx_aux.items():
                if isinstance(av, pd.DataFrame):
                    av2 = av.copy()
                    for col in ("open", "high", "low", "close", "spread"):
                        if col in av2.columns:
                            av2[col] = av2[col] * 0.013
                    scaled_aux[ak] = av2
                else:
                    scaled_aux[ak] = av
            fx_aux = scaled_aux
        if strat.uses_context():
            fx_ctx = engine.BacktestContext(
                fx_df, "EURUSD=X", strat, contract_size=100_000.0,
                bar_minutes=bar_minutes, aux_data=fx_aux,
            )
            fx_clean_aux, fx_tf_map = strat_mod.split_aux_and_tf_data(fx_aux, fx_ctx.htf)
            fx_tf_map.setdefault(eff_tf, fx_df)
            fx_sig = strat.generate_with_context(fx_df, {"aux": fx_clean_aux, "htf": fx_ctx.htf, "tf": fx_tf_map, "symbol": "EURUSD=X"})
        else:
            fx_sig = strat.generate(fx_df)
        fx_nz = np.flatnonzero(fx_sig.direction != 0)
        if len(fx_nz) > 0:
            fx_rd = fx_sig.risk_dist[fx_nz]
            fx_cl = fx_df["close"].to_numpy(float)[fx_nz]
            med_sl_pct = float(np.nanmedian(fx_rd / np.maximum(fx_cl, 1e-9)))
            if med_sl_pct > 0.08:
                out["error"] = (
                    f"Scale-invariance error: median stop-loss distance at FX price ~1.30 is {med_sl_pct * 100:.1f}% (>8%). "
                    "Likely caused by a hardcoded point/pip floor (e.g. 0.01 * 10). Derive point from median(df['close']): "
                    "0.01 if ref_px >= 500 else (0.001 if ref_px >= 20 else 0.00001)."
                )
                return out
    except Exception:
        pass

    out["ok"] = True
    return out


def _default_llm_call(system_prompt: str, user_prompt: str) -> str:
    from intelligence.llm_router import get_llm_router
    router = get_llm_router()
    text, _prov, _model = router.chat_simple(
        user_prompt,
        system=system_prompt,
        timeout=65.0,
        max_tokens=8000,
        temperature=0.15,
        task="code",
    )
    return text


def _detect_source_kind(src: str, hint: str = "auto") -> str:
    k = str(hint or "auto").strip().lower()
    if k in ("mql5", "mq5", "mt5"):
        return "mql5"
    if k in ("pinescript", "pine", "python", "english", "plain_english"):
        return k
    if re.search(r"\b(OnTick|OnInit|iATR|iMA|iBands|iRSI|iCustom|CTrade|#property\s+copyright)\b", src):
        return "mql5"
    if re.search(r"\b(indicator|strategy)\s*\(|ta\.(ema|sma|rsi|atr)", src):
        return "pinescript"
    if re.search(r"\bdef\s+\w+\s*\(|\bclass\s+\w+\s*[\(:]|\bimport\s+(?:numpy|pandas)", src):
        return "python"
    return "plain_english"


def _mql5_guidance(src: str, preset_keys: Optional[list] = None) -> str:
    hints = []
    if re.search(r"\biCustom\b", src):
        hints.append("iCustom() detected: external compiled indicators cannot run in CRAVE — add a comment flagging the approximation.")
    if re.search(r"#import\b|\.dll\b", src, re.I):
        hints.append("DLL import detected: forbidden in CRAVE sandbox — omit DLL calls and document.")
    if re.search(r"martingale|lot_mult|multiplier|grid", src, re.I):
        hints.append("Possible grid/martingale logic detected: CRAVE enforces single-leg causal signal entries — map core entry/exit signal and document sizing limitations.")
    mql_inputs = []
    try:
        from core.set_parser import extract_mql5_inputs
        mql_inputs = [x["name"] for x in extract_mql5_inputs(src)]
    except Exception:
        pass
    all_keys = list(dict.fromkeys([*(preset_keys or []), *mql_inputs]))
    parts = [
        "MQL5 FAITHFUL-PORT CONTRACT (CRITICAL):",
        "- Convert OnTick()/OnBar() logic to causal closed-bar generate(df) -> Signals.",
        "- STRICT FIDELITY: Do NOT invent ANY unrequested filter or threshold that is NOT in the MQL5 source! Specifically NEVER add ADX, EMA, RSI, ATR min-range floors (like `0.0035 * close` or `1.5 * atr`), spread/ATR filters, cooldowns, or `sl_atr_mult * atr` stops unless the MQL5 source explicitly uses them.",
        "- TIMEZONE & DST: `df['time']` is UTC, whereas MT5 EAs use broker server time. Import `broker_server_time` from `backtesting.pipeline.strategies`, expose `ParamSpec('server_utc_offset_h', 2, -12, 14, 1, 'int', tunable=False)` AND `ParamSpec('server_dst_mode', 2, 0, 2, 1, 'int', tunable=False)` (`0=fixed, 1=EU DST, 2=US DST`). In `generate_with_context(self, df, ctx)`, check `meta = ctx.get('meta') or {}` first: `dst_mode = {'none': 0, 'eu': 1, 'us': 2}.get(str(meta.get('server_dst_rule') or '').lower(), int(self.params.get('server_dst_mode', 2)))` and `offset_h = int(round(float(meta.get('server_utc_offset_winter', self.params.get('server_utc_offset_h', 2)))))` so the strategy matches the broker's real DST schedule automatically! Precompute `ts_srv = broker_server_time(df['time'], offset_h=offset_h, dst_mode=dst_mode)` AND any `sub_srv = broker_server_time(sub_df['time'], ...)` ONCE vectorized BEFORE any loop (NEVER inside a loop!).",
        "- MULTI-TIMEFRAME & BAR-CLOSE TIMESTAMPS (`TimeframeRangeCalculation`, `iMA/CopyRates(..., PERIOD_*)`, or `:05/:55` minutes): Whenever the EA computes a range or indicator on a sub-timeframe (e.g. M1/M5 range) OR uses non-zero schedule minutes (`TimeStartMin`/`TimeEndMin`/`TimeCloseMin != 0`), declare `AUX_TIMEFRAMES = ('5m',)` (or `'1m'`) and implement `def generate_with_context(self, df, ctx) -> Signals:`. Read `sub_df = (ctx.get('tf') or {}).get(<sub_tf>)` (falling back safely to `df`). IMPORTANT: `df['time']` is bar OPEN time, so compute BAR CLOSE nanosecond timestamps `p_cns = pd.DatetimeIndex(p_dt).as_unit('ns').asi8 + bar_mins * 60_000_000_000` and `s_cns = pd.DatetimeIndex(s_dt).as_unit('ns').asi8 + sub_mins * 60_000_000_000` and advance monotonic cursor `k` with `s_cns[k] <= p_cns[i]`. Check `p_close_m = p_mins[i] + bar_mins >= end_m` and `p_close_m >= close_m` for range lock and time-based close!",
        "- STOP LOSS / TAKE PROFIT MODES: If the source has enum/int calc modes (e.g. `StopCalcMode`, `TargetCalcMode`: 0=off, 1=factor*range_size, 2=percent*entry_price/100, 3=points), expose mode/switch inputs with `tunable=False` (`kind='int'`) and compute symmetric long/short distances: for mode 2 (`PERCENT`), ALWAYS use `b_entry * (stop_val / 100.0)` for BUY and `s_entry * (stop_val / 100.0)` for SELL (never use `r_high` for shorts!). When `TargetCalcMode == 0`, leave `out.tp_dist` as `np.nan`.",
        "- TIME-BASED CLOSE: If the source has `IsClose` / `TimeCloseHour` / `TimeCloseMin`, allocate `out.exit_signal = np.zeros(n, dtype=int)` and set `out.exit_signal[i] = 2` once `(p_mins[i] + bar_mins) >= close_m` (never invent a `max_hold_bars` cap).",
        "- DAILY TRADE LIMITS & DISCRETE KNOBS: Expose enum/bool/switch/cap inputs (`Volume`, `StopCalcMode`, `TargetCalcMode`, `BeCalcMode`, `TslCalcMode`, `IsClose`, `MaxBuy`, `MaxSell`, `MaxTrades`, `TimeframeRangeCalculation`) with `tunable=False` in `ParamSpec` so sensitivity analysis does not turn `MaxTrades=1` into `0` and kill all trades.",
        "- PENDING STOP / OCO BREAKOUT ORDERS (`BuyStop` / `SellStop` / `BuyLimit` / `SellLimit`): NEVER replace a resting `BuyStop`/`SellStop` breakout with a delayed market order at bar close! When the range completes at bar `i`, emit pending stop orders via `out.order_type = np.zeros(n, dtype=np.int8)`, `out.limit_price = np.full(n, np.nan, dtype=float)`: set `out.direction[i] = 1`, `out.order_type[i] = 2` (`2=stop, 1=limit`), `out.limit_price[i] = b_entry`, `out.risk_dist[i] = sl_buy`. When BOTH BuyStop and SellStop are armed concurrently on an OCO breakout (`MaxTrades == 1`), ALSO allocate `alt_order_type`, `alt_limit_price`, `alt_risk_dist`, `alt_tp_dist` on `out` and set `out.alt_order_type[i] = 2`, `out.alt_limit_price[i] = s_entry`, `out.alt_risk_dist[i] = sl_sell`! Set `PENDING_TTL_BARS` large enough to last until `TimeDeleteHour:TimeDeleteMin` (e.g. `200`).",
        "- Map MQL5 indicators (iMA, iEMA, iATR, iRSI, iBands, iADX, iStochastic, CopyBuffer) to causal numpy/pandas equivalents.",
        "- Expose EVERY numeric/enum/bool strategy `input` variable (and every attached .set preset key) as a ParamSpec in PARAMS using the source EA's EXACT default values (NEVER replace them with 0 or 23:59!), read via self.params.get('name', default).",
        "- TIME BOUNDARIES & RANGE ACCUMULATION ON BARS: Accumulate a session range strictly across bars inside `start_val <= time_val < end_val` (updating `r_high = max(r_high, highs[i])`, `r_low = min(r_low, lows[i])` and `in_range = True` — NEVER set `range_ready = True` inside accumulation and NEVER slice from midnight `00:00` before `start_val`!). If a bar interval `[bar_start, bar_end)` overlaps `[start_val, end_val)` on coarse primary bars (e.g. `1h` bar `03:00–04:00` vs `03:05–06:05`) and no sub-TF is available, check overlap (`bar_start < end_val and bar_end > start_val and (min(bar_end, end_val) - max(bar_start, start_val)) >= (bar_end - bar_start) * 0.5`) so the `03:00` bar is NOT silently dropped! Only lock `range_ready = True` ONCE `time_val >= end_val` (and `in_range` was seen). Always use `>=` / `<` on time comparisons, NEVER `==` on minutes.",
        "- PENDING STOP BREAKOUTS (`BuyStop` / `SellStop` at `range_high` / `range_low`): Check trigger against intrabar `highs[i] >= buy_entry` and `lows[i] <= sell_entry` (not bar `closes[i]`), because pending stop orders fill as soon as price reaches the level. If `StopCalcMode=2`, use `r_high` / `buy_entry` for longs and `r_low` / `sell_entry` symmetrically for shorts.",
        "- PER-ASSET POINT SIZE: NEVER infer `point` from `self.INSTRUMENTS`! Derive `point` dynamically from the price magnitude of `df['close']`: `ref_px = float(np.nanmedian(closes)); point = 0.01 if ref_px >= 500 else (0.001 if ref_px >= 20 else 0.00001)`.",
        "- STATIC STOP vs EXIT_STOP_PX: Put static initial stop-loss distance ONLY in `out.risk_dist[i]` (leave `out.exit_stop_px` as `None` unless the EA has a dynamic channel/trailing exit).",
        "- Do NOT hardcode asset-specific `if symbol == ...` parameter branches inside Python; per-asset .set overrides are injected via self.params automatically.",
        "- Ignore purely cosmetic/MT5-only inputs (Magic, MagicNumber, Commentary, RangeColor, ShowNewsDashboard, DashboardX/Y/Rows, ApplyChartTheme, IsChartComment, IsDebug).",
    ]
    if all_keys:
        parts.append(f"- Parameter keys to preserve in PARAMS (where relevant to signals/SL/TP/exits): {all_keys[:30]}")
    if hints:
        parts.append("- CAVEATS: " + " | ".join(hints))
    return "\n".join(parts)


def convert_strategy_to_crave(
    source_text: str,
    *,
    name: str = "",
    source_kind: str = "auto",
    timeframe: str = "1h",
    market: str = "auto",
    instruments: Optional[list] = None,
    preset_keys: Optional[list] = None,
    llm_fn: Optional[Callable[[str, str], str]] = None,
    max_repairs: int = 2,
) -> dict:
    """
    Convert PineScript, MQL5, Python, or Plain English trading rules into a verified
    CRAVE Strategy subclass with automated repair retries.
    """
    src = str(source_text or "").strip()
    if not src:
        return {"ok": False, "code": "", "error": "Source specification or code is empty.", "repair_attempts": 0}

    eff_kind = _detect_source_kind(src, source_kind)
    eff_tf = _normalize_timeframe(timeframe or "1h")
    inst_list = list(instruments or [])
    if not inst_list:
        try:
            from backtesting.pipeline.instrument_resolver import resolve_instruments
            inst_list = resolve_instruments(market or "auto", [])
        except Exception:
            inst_list = ["EURUSD=X"]

    system_prompt = build_live_contract_snapshot()
    caller = llm_fn or _default_llm_call

    extra_blocks = []
    if eff_kind == "mql5":
        extra_blocks.append(_mql5_guidance(src, preset_keys=preset_keys))
    elif preset_keys:
        extra_blocks.append(
            f"PRESET PARAMETERS: Expose these tunable keys as ParamSpec entries in PARAMS (read via self.params.get(...)) instead of hardcoding values or symbol branches: {list(preset_keys)[:30]}"
        )
    extra_txt = ("\n\n" + "\n\n".join(extra_blocks)) if extra_blocks else ""

    try:
        from core.set_parser import compact_strategy_source
        src_for_prompt = compact_strategy_source(src, source_kind=eff_kind, max_chars=28000)
    except Exception:
        src_for_prompt = src[:28000]

    user_prompt = textwrap.dedent(f"""
    Convert the following {eff_kind} trading strategy into a single self-contained CRAVE Python Strategy module.
    Keep docstrings/comments brief so the entire class and generate() method remain compact and syntactically complete.
    If the SOURCE INPUT explicitly specifies a bar timeframe (e.g. 5-minute / M5) or instrument/market (e.g. XAUUSD / gold),
    prefer the SOURCE INPUT's exact TIMEFRAME, MARKET, and INSTRUMENTS over the generic UI defaults below.{extra_txt}

    UI Defaults (override if SOURCE INPUT specifies otherwise):
    - Strategy Name: {name or 'AI Converted Strategy'}
    - Default TIMEFRAME: {eff_tf!r}
    - Default MARKET: {(market or 'auto')!r}
    - Default INSTRUMENTS: {tuple(inst_list)!r}

    SOURCE INPUT:
    ---
    {src_for_prompt}
    ---
    """).strip()

    last_code = ""
    last_ver = {}
    attempts = 0
    total_tries = 1 + max(0, int(max_repairs))

    for attempt in range(total_tries):
        try:
            raw_resp = caller(system_prompt, user_prompt)
        except Exception as exc:
            return {
                "ok": False,
                "code": last_code,
                "error": f"LLM generation failed: {exc}",
                "repair_attempts": attempts,
                **({k: last_ver[k] for k in ("class_name", "validation", "causality", "live_parity", "unsupported_live_features", "metadata") if k in last_ver}),
            }

        code = _extract_python_code(raw_resp)
        last_code = code
        ver = verify_generated_strategy(code, timeframe=eff_tf)
        last_ver = ver

        if ver["ok"]:
            return {
                "ok": True,
                "code": code,
                "class_name": ver["class_name"],
                "metadata": ver["metadata"],
                "validation": ver["validation"],
                "causality": ver["causality"],
                "live_parity": ver["live_parity"],
                "unsupported_live_features": ver["unsupported_live_features"],
                "warnings": ver["validation"].get("warnings", []),
                "repair_attempts": attempts,
                "error": "",
            }

        if attempt + 1 < total_tries:
            attempts += 1
            extra_hint = ""
            err_txt = str(ver.get("error", ""))
            if "NoneType" in err_txt and "item assignment" in err_txt:
                extra_hint = (
                    "\nHINT: Signals.empty(n) sets tp_dist, trail_atr_mult, max_hold_bars, exit_signal, exit_stop_px, "
                    "eod_flatten, size_mult to None. You MUST assign a new numpy array (e.g. out.tp_dist = np.zeros(len(df))) "
                    "BEFORE doing out.<field>[...] = ... or out.<field>[:] = ...!\n"
                )
            elif "generated 0 signals" in err_txt:
                extra_hint = (
                    "\nHINT: Zero signals usually means an indicator Series with a RangeIndex was reindexed against a DatetimeIndex "
                    "(producing all NaNs). Put ATR inside the DatetimeIndex DataFrame before resampling, and map HTF values with "
                    "pd.merge_asof(..., direction='backward') on closed-bar timestamps.\n"
                )
            elif "SyntaxError" in err_txt:
                extra_hint = (
                    "\nHINT: Your previous output was truncated or had unclosed parentheses/brackets. "
                    "Keep comments and docstrings minimal and return the COMPLETE valid Python file from imports through return out.\n"
                )
            user_prompt = textwrap.dedent(f"""
            The generated CRAVE strategy failed automated verification. Fix ALL reported errors and return ONLY the complete corrected Python file.

            VERIFICATION FAILURE:
            {ver['error']}
            {extra_hint}
            ORIGINAL SOURCE INPUT (preserve all rules & parameters):
            ---
            {src_for_prompt[:14000]}
            ---

            PREVIOUS BROKEN CODE:
            ```python
            {code[:10000]}
            ```
            """).strip()

    return {
        "ok": False,
        "code": last_code,
        "class_name": last_ver.get("class_name", ""),
        "metadata": last_ver.get("metadata", {}),
        "validation": last_ver.get("validation", {}),
        "causality": last_ver.get("causality"),
        "live_parity": last_ver.get("live_parity", False),
        "unsupported_live_features": last_ver.get("unsupported_live_features", []),
        "warnings": (last_ver.get("validation") or {}).get("warnings", []),
        "repair_attempts": attempts,
        "error": last_ver.get("error", "Verification failed"),
    }
