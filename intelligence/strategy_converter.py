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
      from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy
    - ParamSpec signature: ParamSpec{param_sig} (access tunable values via `self.params.get("name", default)`)
    - Signals fields: {signal_fields}
      Always initialize with `out = Signals.empty(len(df))` and keep all arrays exact length `len(df)`.
      * `direction`: int (1=long, -1=short, 0=none) [preallocated numpy array]
      * `conf`: float in [0.0, 100.0] (use >= 65.0 on entry signals; SimConfig min_confidence default={sim_defaults['min_confidence']}) [preallocated numpy array]
      * `grade`: int in 1..3 (1=B+, 2=A, 3=A+; must be >= 1 when direction != 0) [preallocated numpy array]
      * `risk_dist`: float array (> 0 in price units, e.g. 1.5 * ATR) [preallocated numpy array]
      * OPTIONAL fields (`tp_dist`, `exit_signal`, `exit_stop_px`, `trail_atr_mult`, `max_hold_bars`, `eod_flatten`, `order_type`, `limit_price`, `size_mult`):
        In `Signals.empty(n)`, ALL optional fields are `None` (leave unused optional fields as `None`!).
        WRONG (crashes with TypeError): `out.tp_dist[:] = ...` or `out.trail_atr_mult[i] = ...`
        WRONG (corrupts short stops): `out.exit_stop_px = np.zeros(len(df))` (MUST be `None` or `np.full(len(df), np.nan)`)!
        RIGHT (only allocate optional arrays you actually populate):
          out.tp_dist = np.full(len(df), 0.0, dtype=float)
          out.max_hold_bars = np.zeros(len(df), dtype=int)
          out.tp_dist[mask] = ...
    - Set class attributes:
      TIMEFRAME = "1h" (str), MARKET = "forex" (str), INSTRUMENTS = ("EURUSD=X",), RISK_PER_TRADE = 1.0,
      MAX_POSITIONS = 2, GATE_POLICY = "agnostic", ALLOW_REVERSAL = False, EOD_FLATTEN = False,
      PARTIAL_STAGES = [],
      EXECUTION_RULES = {{"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "enforce_kill_zones": False, "min_rr": 1.5, "max_open": 2}}  # MUST be a dict; keep use_bias/use_mtf/use_legacy_gates/enforce_kill_zones = False when strategy handles its own filters!
      PARAMS = (ParamSpec(...),).
    - Keep live parity clean (`detect_live_parity`): do NOT set custom `PARTIAL_STAGES` tuples outside list rules,
      and if overriding `generate_with_context`, declare live resolvable symbols in `AUX_SYMBOLS`.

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
    freq_map = {"5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1d"}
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
                        elif k in ("INSTRUMENTS", "AUX_SYMBOLS", "RISK_PER_TRADE", "MAX_POSITIONS", "GATE_POLICY"):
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

    # Layer 2: compile and execute generate() / causality_check()
    ns: dict = {}
    try:
        compiled = compile(code, f"<ai_studio:{vr.class_name}>", "exec")
        exec(compiled, ns, ns)
    except Exception as exc:
        out["error"] = f"Compile/import error: {type(exc).__name__}: {exc}"
        return out

    cls = ns.get(vr.class_name)
    if cls is None or not isinstance(cls, type) or not issubclass(cls, strat_mod.Strategy):
        out["error"] = f"Class '{vr.class_name}' is not a valid Strategy subclass after execution."
        return out

    try:
        strat = cls()
    except Exception as exc:
        out["error"] = f"Instantiation error in {vr.class_name}(): {type(exc).__name__}: {exc}"
        return out

    eff_tf = _normalize_timeframe(getattr(strat, "TIMEFRAME", timeframe) or timeframe)
    bar_minutes = _timeframe_to_minutes(eff_tf)
    synth_df = _synthetic_ohlcv(bars=300, timeframe=eff_tf, seed=42)
    aux_syms = tuple(getattr(strat, "AUX_SYMBOLS", ()) or ())
    aux_data = {asym: _synthetic_ohlcv(bars=300, timeframe=eff_tf, seed=100 + idx)
                for idx, asym in enumerate(aux_syms) if asym} or None

    exec_rules = getattr(strat, "EXECUTION_RULES", {})
    if exec_rules is not None and not isinstance(exec_rules, dict):
        out["error"] = f"EXECUTION_RULES must be a dict, got {type(exec_rules).__name__}"
        return out

    try:
        ctx = engine.BacktestContext(
            synth_df, "EURUSD=X", strat, contract_size=100_000.0,
            bar_minutes=bar_minutes, aux_data=aux_data,
        )
        if strat.uses_context():
            sig = strat.generate_with_context(synth_df, {"aux": aux_data or {}, "htf": ctx.htf, "symbol": "EURUSD=X"})
        else:
            sig = strat.generate(synth_df)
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

    sig_count = int(np.count_nonzero(sig.direction))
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
            long_df = _synthetic_ohlcv(bars=long_bars, timeframe=eff_tf, seed=42)
            long_aux = {asym: _synthetic_ohlcv(bars=long_bars, timeframe=eff_tf, seed=100 + idx)
                        for idx, asym in enumerate(aux_syms) if asym} or None
            try:
                if strat.uses_context():
                    long_ctx = engine.BacktestContext(
                        long_df, "EURUSD=X", strat, contract_size=100_000.0,
                        bar_minutes=bar_minutes, aux_data=long_aux,
                    )
                    long_sig = strat.generate_with_context(long_df, {"aux": long_aux or {}, "htf": long_ctx.htf, "symbol": "EURUSD=X"})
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
                aux_slice = {
                    ak: av[pd.to_datetime(av["time"], utc=True) <= cutoff].reset_index(drop=True)
                    for ak, av in (long_aux or {}).items()
                }
                part_sig = strat.generate_with_context(df_slice, {"aux": aux_slice, "symbol": "EURUSD=X"})
            else:
                part_sig = strat.generate(df_slice)
            if strat_mod._sig_tuple(long_sig, act_j) != strat_mod._sig_tuple(part_sig, act_j):
                out["error"] = (
                    f"Look-ahead / causality failure on active signal bar {act_j} of {used_bars}-bar sample. "
                    "Remove negative shifts, centered windows, or future indexing."
                )
                return out
        sig_count = long_count

    try:
        cz = strat_mod.causality_check(
            strat, synth_df, n_samples=4, bar_minutes=bar_minutes, aux_data=aux_data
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
    if not parity_ok:
        out["error"] = f"Live parity check failed (unsupported features: {', '.join(out['unsupported_live_features'])})."
        return out

    out["ok"] = True
    return out


def _default_llm_call(system_prompt: str, user_prompt: str) -> str:
    from intelligence.llm_router import get_llm_router
    router = get_llm_router()
    text, _prov, _model = router.chat_simple(
        user_prompt,
        system=system_prompt,
        timeout=60.0,
        max_tokens=6000,
        temperature=0.2,
    )
    return text


def convert_strategy_to_crave(
    source_text: str,
    *,
    name: str = "",
    source_kind: str = "auto",
    timeframe: str = "1h",
    market: str = "auto",
    instruments: Optional[list] = None,
    llm_fn: Optional[Callable[[str, str], str]] = None,
    max_repairs: int = 2,
) -> dict:
    """
    Convert PineScript, Python, or Plain English trading rules into a verified
    CRAVE Strategy subclass with automated repair retries.
    """
    src = str(source_text or "").strip()
    if not src:
        return {"ok": False, "code": "", "error": "Source specification or code is empty.", "repair_attempts": 0}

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

    user_prompt = textwrap.dedent(f"""
    Convert the following {source_kind} trading strategy into a single self-contained CRAVE Python Strategy module.
    Keep docstrings/comments brief so the entire class and generate() method remain compact and syntactically complete.
    If the SOURCE INPUT explicitly specifies a bar timeframe (e.g. 5-minute / M5) or instrument/market (e.g. XAUUSD / gold),
    prefer the SOURCE INPUT's exact TIMEFRAME, MARKET, and INSTRUMENTS over the generic UI defaults below.

    UI Defaults (override if SOURCE INPUT specifies otherwise):
    - Strategy Name: {name or 'AI Converted Strategy'}
    - Default TIMEFRAME: {eff_tf!r}
    - Default MARKET: {(market or 'auto')!r}
    - Default INSTRUMENTS: {tuple(inst_list)!r}

    SOURCE INPUT:
    ---
    {src[:12000]}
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
            {src[:6000]}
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
