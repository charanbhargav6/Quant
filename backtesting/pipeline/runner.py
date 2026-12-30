"""
Pipeline runner. ALWAYS executed as its own process:
    python -m backtesting.pipeline.runner --job-id bt_...        (spawned by core/backtest_endpoints.py)
    python -m backtesting.pipeline.runner --run --strategy trend_pa_forex --symbol EURUSD=X --days 180   (CLI)

State machine
  Phase 0 data  -> Phase 1 backtest --(negative)--> Council + Telegram                         [status=negative]
                                    --(<MIN_TRADES)-> Telegram                                  [status=inconclusive]
                                    --(positive)--> Phase 2 Monte Carlo -> Phase 3 WFO -> Phase 4 Sensitivity
                                                    -> verdict ROBUST | FAILED_<phase> | INCONCLUSIVE  [status=completed]
Nothing here ever edits core/strategy_registry.py: promotion to live_ready stays a human decision.
"""
import argparse, hashlib, inspect, json, logging, math, os, sys, time, traceback
from datetime import datetime, timezone
from pathlib import Path
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env", override=False)
except Exception:
    pass
import numpy as np
import pandas as pd
from . import settings as S, store, notify
from . import PHASES
from .store import JobState, Cancelled
from .strategies import resolve, causality_check, StrategyNotBacktestable, ParamSpec, _norm_tf
from . import holdout as HO
from .strategy_lint import lint_strategy_source, has_blocking_issues
from .engine import BacktestContext, daily_sharpe_from_trades, summarize
from . import phases as P
from . import mt5_downloader as dl, data_store as ds

log = logging.getLogger("crave.bt.runner")

def _compute_data_hash(bars) -> str:
    """Deterministic full-content digest of the exact OHLCV+spread bar table fed into the run."""
    return ds.compute_dataset_hash(bars)

def _compute_code_hash(strat) -> str:
    try:
        src = inspect.getsource(type(strat))
        return hashlib.sha256(src.encode("utf-8", errors="replace")).hexdigest()[:16]
    except Exception:
        return hashlib.sha256(type(strat).__qualname__.encode("utf-8")).hexdigest()[:16]

def _settings_snapshot() -> dict:
    return {
        "risk_per_trade": S.RISK_PER_TRADE, "max_open_trades": S.MAX_OPEN_TRADES,
        "lookahead_bars": S.LOOKAHEAD_BARS, "slippage_frac": S.SLIPPAGE_SPREAD_FRAC,
        "commission_per_lot": S.COMMISSION_PER_LOT_RT, "max_cost_r": S.MAX_COST_R,
        "min_trades": S.MIN_TRADES, "use_mtf_gate": S.USE_MTF_GATE, "use_bias_gate": S.USE_BIAS_GATE,
        "HOLDOUT_ISOLATE": S.HOLDOUT_ISOLATE, "ENABLE_DSR_PBO_GATES": S.ENABLE_DSR_PBO_GATES,
        "ALLOW_SESSION_GAPS": S.ALLOW_SESSION_GAPS, "ASK_SHORT_TRIGGERS": S.ASK_SHORT_TRIGGERS,
        "USE_EXIT_SPREAD": S.USE_EXIT_SPREAD, "SCALE_WINDOWS_BY_TF": S.SCALE_WINDOWS_BY_TF,
        "D1_ROLLOVER_MODE": S.D1_ROLLOVER_MODE, "WFO": dict(S.WFO),
    }

def _gate_backtest(m):
    from .phases import check
    checks = [check("trades ≥ minimum", m["trades"], ">=", S.MIN_TRADES),
              check("net expectancy (R)", m["expectancy_r"], ">", 0.0),
              check("net total return (R)", m["total_r"], ">", 0.0),
              check("profit factor", m["profit_factor"], ">", 1.0)]
    return checks

def _diagnostics(ctx, res, m):
    tr = res["trades"]; out = {}
    out["skipped_signals"] = res["skipped"]
    mix = {k: 0 for k in ("sl", "trailing_sl", "full_target", "timeout")}
    for t in tr:
        lbl = str(t.get("o") or "unknown")
        mix[lbl] = mix.get(lbl, 0) + 1
    out["exit_mix"] = mix
    for name, f in (("buy", lambda t: t["d"] > 0), ("sell", lambda t: t["d"] < 0)):
        xs = [t["r"] for t in tr if f(t)]
        out[f"{name}_expectancy_r"] = round(float(np.mean(xs)), 4) if xs else None; out[f"{name}_trades"] = len(xs)
    out["by_regime"] = {ctx.regime_names[r]: {"trades": sum(1 for t in tr if t["rg_"] == r),
                                               "expectancy_r": round(float(np.mean([t["r"] for t in tr if t["rg_"] == r])), 4)}
                        for r in range(len(ctx.regime_names)) if any(t["rg_"] == r for t in tr)}
    out["cost_share_of_gross"] = round(m["avg_cost_r"] / abs(m["expectancy_gross_r"]), 3) if m["expectancy_gross_r"] else None
    out["gross_expectancy_r"] = m["expectancy_gross_r"]; out["avg_cost_r"] = m["avg_cost_r"]
    return out

def _patch_custom_params_source(code: str, params: dict) -> str:
    """Update ParamSpec defaults in a cloned custom strategy .py file."""
    import re as _re
    out = code
    for pname, pval in (params or {}).items():
        pat_pos = _re.compile(rf'(ParamSpec\(\s*["\']{_re.escape(str(pname))}["\']\s*,\s*)([-+]?\d*\.?\d+)')
        out_new = pat_pos.sub(lambda m: f"{m.group(1)}{pval}", out, count=1)
        if out_new == out:
            pat_kw = _re.compile(
                rf'(ParamSpec\(\s*(?:name\s*=\s*)?["\']{_re.escape(str(pname))}["\']\s*,[^)]*?default\s*=\s*)([-+]?\d*\.?\d+)'
            )
            out_new = pat_kw.sub(lambda m: f"{m.group(1)}{pval}", out, count=1)
        out = out_new
    return out


def _child_candidate(job, strat, info, suggestions, council_resp):
    """Create an UNAPPROVED child candidate from validated council suggestions. Never runs automatically."""
    params, applied = dict(strat.params), []
    specs = {p.name: p for p in strat.PARAMS}
    for s in suggestions:
        pname = str(s.get("param") or "").strip()
        if pname not in specs:
            low_p = pname.lower()
            if low_p in ("risk_reward_ratio", "rr_ratio", "reward_risk_ratio", "tp_rr", "target_rr"):
                pname = next((cand for cand in ("rr", "rr_target") if cand in specs), pname)
        sp = specs.get(pname)
        try:
            v = float(s["value"])
        except Exception:
            continue
        if sp is None:
            continue
        v = min(sp.hi, max(sp.lo, v))
        v = int(round(v)) if sp.kind == "int" else round(float(v), 6)
        params[sp.name] = v
        applied.append({**s, "param": sp.name, "value": v})
    if not applied or not S.COUNCIL_CREATE_CHILD:
        return None

    parent_ref = str(job.get("strategy_ref") or getattr(strat, "adapter_key", strat.key) or "")
    parent_sdef = None
    try:
        from core.strategy_registry import get_strategy, list_strategies
        parent_cid = parent_ref.split(":", 1)[1] if parent_ref.startswith("custom:") else parent_ref
        parent_sdef = get_strategy(parent_cid) or get_strategy(parent_ref)
        if not parent_sdef:
            for item in list_strategies():
                if item.get("adapter") == parent_ref or item.get("id") == parent_cid:
                    parent_sdef = item
                    break
    except Exception:
        parent_sdef = None

    cid = "strat_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "_c"
    eff_adapter = str((parent_sdef or {}).get("adapter") or parent_ref or getattr(strat, "adapter_key", strat.key))
    if eff_adapter.startswith("adapter:"):
        eff_adapter = eff_adapter.split(":", 1)[1]

    child_py_file = None
    if eff_adapter.startswith("custom:"):
        parent_cid = eff_adapter.split(":", 1)[1]
        custom_dir = Path(__file__).resolve().parent.parent / "strategies_custom"
        src_path = Path((parent_sdef or {}).get("py_file") or (custom_dir / f"{parent_cid}.py"))
        if src_path.exists():
            try:
                from .code_validator import validate_strategy_code
                cloned_code = _patch_custom_params_source(src_path.read_text(encoding="utf-8"), params)
                vr = validate_strategy_code(cloned_code)
                _lint = lint_strategy_source(cloned_code)
                if has_blocking_issues(_lint):
                    log.warning("child %s rejected by temporal lint: %s", cid, _lint[:3])
                elif vr.ok:
                    custom_dir.mkdir(parents=True, exist_ok=True)
                    dest_path = custom_dir / f"{cid}.py"
                    dest_path.write_text(cloned_code, encoding="utf-8")
                    eff_adapter = f"custom:{cid}"
                    child_py_file = str(dest_path)
            except Exception as exc:
                log.warning("Could not clone custom strategy file for child %s: %s", cid, exc)

    entry = {
        "id": cid,
        "name": f"{info['name']} (council v{store.lineage_count(job['lineage_id']) + 1})",
        "status": "council_suggested",
        "adapter": eff_adapter,
        "params": params,
        "instruments": [job["symbol"]],
        "timeframe": (parent_sdef or {}).get("timeframe") or getattr(strat, "TIMEFRAME", None) or "15m",
        "market": (parent_sdef or {}).get("market") or getattr(strat, "MARKET", "auto"),
        "risk_per_trade": (parent_sdef or {}).get("risk_per_trade", getattr(strat, "RISK_PER_TRADE", None)),
        "max_positions": (parent_sdef or {}).get("max_positions", getattr(strat, "MAX_POSITIONS", 1)),
        "gate_policy": (parent_sdef or {}).get("gate_policy") or getattr(strat, "GATE_POLICY", "legacy"),
        "execution_rules": dict((parent_sdef or {}).get("execution_rules") or getattr(strat, "EXECUTION_RULES", {}) or {}),
        "partial_stages": (parent_sdef or {}).get("partial_stages") if (parent_sdef or {}).get("partial_stages") is not None else getattr(strat, "PARTIAL_STAGES", None),
        "class_name": (parent_sdef or {}).get("class_name") or type(strat).__name__,
        "parent_id": job["strategy_ref"],
        "lineage_id": job["lineage_id"],
        "suggested_changes": applied,
        "source_job": job["id"],
        "created_at": store.now(),
        "enabled": True,
        "live_ready": False,
        "source": "council",
        "note": "Advisory council suggestion. NOT approved. Must pass the full pipeline on data it has not seen.",
    }
    if child_py_file:
        entry["py_file"] = child_py_file
    try:
        from core.strategy_registry import add_strategy
        add_strategy(entry)
    except Exception:
        path = S.CANDIDATES_FILE
        try: cands = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        except Exception: cands = []
        cands.append(entry)
        tmp = path.with_suffix(".tmp"); tmp.write_text(json.dumps(cands, indent=2), encoding="utf-8"); os.replace(tmp, path)
    return cid

def _resolve_friction(symbol: str, opts: dict, has_contract_size: bool) -> dict:
    """Resolve effective commission, slippage, and swap from explicit opts or named friction profile."""
    prof_name = opts.get("friction_profile")
    prof = S.get_friction_profile(symbol, prof_name) if (prof_name or S.DEFAULT_FRICTION_PROFILE != "zero") else None
    comm = opts.get("commission_per_lot")
    if comm is None and prof is not None:
        comm = prof["commission_per_lot"]
    slip = opts.get("slippage_frac")
    if slip is None and prof is not None:
        slip = prof["slippage_frac"]
    if opts.get("tca_calibrate") and opts.get("slippage_frac") is None:
        try:
            from core.database_manager import db as _tca_db
            cal = _tca_db.get_calibrated_slippage_frac(symbol, default_frac=float(slip or 0.25))
            if cal.get("calibrated"):
                slip = cal["slippage_frac"]
        except Exception:
            pass
    sw_l = opts.get("swap_long_r_day")
    if sw_l is None and prof is not None:
        sw_l = prof["swap_long_r_day"]
    sw_s = opts.get("swap_short_r_day")
    if sw_s is None and prof is not None:
        sw_s = prof["swap_short_r_day"]
    return {
        "profile": (prof["profile"] if prof else "zero"),
        "commission_per_lot": comm,
        "slippage_frac": slip,
        "swap_long_r_day": sw_l,
        "swap_short_r_day": sw_s,
    }


def _swap_cost_kwargs(fric: dict) -> dict:
    """Adapt signed FRICTION_PROFILES swap (<0 cost, >0 credit) to engine positive-as-cost."""
    sw_l = fric.get("swap_long_r_day")
    sw_s = fric.get("swap_short_r_day")
    return {
        "swap_long_per_day_r": (-float(sw_l) if sw_l is not None else None),
        "swap_short_per_day_r": (-float(sw_s) if sw_s is not None else None),
    }


def _load_symbol_data(symbol: str, days: int, opts: dict, data_path: str, bar_minutes: int, d1_mode: str,
                      contract_override, start_date, end_date, cancel, progress_cb=None):
    """Load bars + quality + meta for one symbol from explicit file or MT5/cache."""
    dsum = {"mt5_used": False}
    if data_path:
        bars, q, meta = ds.load_ohlcv_file(
            data_path, symbol=symbol, target_minutes=bar_minutes,
            contract_size=contract_override, d1_mode=d1_mode,
            spread_units=str(opts.get("spread_units") or "auto"),
            point=(float(opts["point"]) if opts.get("point") not in (None, "") else None),
        )
        dsum["source_file"] = data_path
    else:
        if not opts.get("cache_only"):
            try:
                dsum = dl.download(
                    symbol, days, mode=opts.get("data_mode", "ticks"), cancel=cancel,
                    end=end_date, progress=progress_cb or (lambda **k: None),
                )
            except dl.MT5Unavailable as ex:
                dsum = {"mt5_used": False, "warning": str(ex)}
        bars, q, meta = ds.load_bars(symbol, days, end=end_date, start=start_date, bar_minutes=bar_minutes, d1_mode=d1_mode)
    return bars, q, meta, dsum


def preflight_wfo_days(days: int, bar_minutes: int = None) -> dict:
    """Validate whether calendar `days` spans enough history for >= MIN_WINDOWS WFO folds at `bar_minutes`."""
    bm = int(bar_minutes or S.BAR_MINUTES)
    is_d, oos_d = S.wfo_window_days_for_tf(bm)
    min_w = int(S.WFO.get("MIN_WINDOWS", 3))
    warmup_d = max(1, int(math.ceil((300 * bm) / 1440.0)))
    min_days_needed = is_d + min_w * oos_d + warmup_d
    ok = int(days) >= min_days_needed
    msg = (
        f"WFO history OK ({days}d >= {min_days_needed}d at {bm}m)"
        if ok
        else f"WFO requires >= {min_days_needed} days at {bm}m (IS {is_d}d + {min_w}x{oos_d}d OOS + {warmup_d}d warmup); got {days}d"
    )
    return {
        "ok": ok,
        "days": int(days),
        "bar_minutes": bm,
        "is_days": is_d,
        "oos_days": oos_d,
        "min_windows": min_w,
        "min_days_needed": min_days_needed,
        "message": msg,
    }


def _load_aux_data_for_strategy(
    symbol: str, strat, days: int, opts: dict, bar_minutes: int, d1_mode: str,
    contract_override, start_date, end_date, cancel, st=None,
) -> dict:
    """Load declared AUX_SYMBOLS and economic blackout events for a single strategy/symbol context."""
    aux_data = {}
    aux_syms = list(opts.get("aux_symbols") or getattr(strat, "AUX_SYMBOLS", ()) or ())
    for asym in aux_syms:
        if not asym or asym == symbol:
            continue
        try:
            a_dp = (opts.get("data_paths") or {}).get(asym) if isinstance(opts.get("data_paths"), dict) else None
            abars, _, _, _ = _load_symbol_data(
                asym, days, opts, a_dp, bar_minutes, d1_mode, contract_override, start_date, end_date, cancel
            )
            if abars is not None and not abars.empty:
                aux_data[asym] = abars
        except Exception as _ax:
            if st is not None:
                st.log(f"aux symbol {asym} load failed: {_ax}", "warn")
    aux_tfs = list(opts.get("aux_timeframes") or getattr(strat, "AUX_TIMEFRAMES", ()) or ())
    for raw_tf in aux_tfs:
        atf = _norm_tf(raw_tf, str(raw_tf or "").strip().lower())
        abm = S.BAR_MINUTES_MAP.get(atf)
        if not abm or abm == int(bar_minutes):
            continue
        try:
            a_tf_bars, _, _, _ = _load_symbol_data(
                symbol, days, opts, None, abm, d1_mode, contract_override, start_date, end_date, cancel
            )
            if a_tf_bars is not None and not a_tf_bars.empty:
                aux_data[f"__tf__:{atf}"] = a_tf_bars
        except Exception as _atx:
            if st is not None:
                st.log(f"aux timeframe {atf} load failed: {_atx}", "warn")
    if opts.get("econ_events"):
        aux_data["econ_events"] = list(opts["econ_events"])
    elif opts.get("use_econ_events") or opts.get("enforce_econ_blackout") or (getattr(strat, "EXECUTION_RULES", {}) or {}).get("enforce_econ_blackout"):
        try:
            econ_ev = ds.load_econ_events(symbol, start=start_date, end=end_date)
            if econ_ev:
                aux_data["econ_events"] = econ_ev
        except Exception as _ex:
            if st is not None:
                st.log(f"econ_events load failed: {_ex}", "warn")
    return aux_data


def _legs_individually_validated(leg_info_map: dict) -> bool:
    """Return True only if every leg matches a completed ROBUST full job on code_hash, params, timeframe, and holdout_hash."""
    try:
        jobs = store.list_jobs(1000)
    except Exception:
        return False
    robust_jobs = [
        j for j in jobs
        if j.get("status") == "completed"
        and j.get("verdict") == "ROBUST"
        and ((j.get("summary") or {}).get("validation_level") in (None, "full"))
    ]
    for leg in leg_info_map.values():
        matched = False
        leg_tf = leg.get("timeframe")
        leg_ch = leg.get("code_hash")
        leg_ph = store._hash_obj(leg.get("params") or {}) if leg.get("params") is not None else None
        leg_hh = leg.get("holdout_hash")
        req_ho = bool(leg.get("require_holdout", False))
        for j in robust_jobs:
            if j.get("strategy_ref") != leg.get("strategy_ref") or j.get("symbol") != leg.get("symbol"):
                continue
            prov = j.get("provenance") or {}
            if leg_tf is not None and prov.get("timeframe") != leg_tf:
                continue
            if leg_ch is not None and prov.get("code_hash") != leg_ch:
                continue
            if leg_ph is not None:
                j_params = prov.get("resolved_strategy_params")
                if j_params is None or store._hash_obj(j_params) != leg_ph:
                    continue
            if leg_hh is not None or req_ho:
                j_hh = prov.get("holdout_hash")
                snap = None
                if j_hh is None:
                    snap = store.read_snapshot(j["id"]) or {}
                    j_hh = ((snap.get("holdout") or {}).get("audit") or {}).get("holdout_hash")
                if not j_hh:
                    continue
                if leg_hh is not None and j_hh != leg_hh:
                    continue
                if snap is None:
                    snap = store.read_snapshot(j["id"]) or {}
                if snap and (snap.get("holdout") or {}).get("status") != "PASS":
                    continue
            matched = True
            break
        if not matched:
            return False
    return True


def _run_portfolio_job(st: JobState, job: dict, strat, info: dict, opts: dict, symbols: list[str], cancel, strategy_refs: list[str] = None):
    """Execute multi-asset / multi-strategy PortfolioBacktest through the 5-phase job lifecycle."""
    from datetime import date as _date
    import pandas as _pd
    from .portfolio import PortfolioBacktest

    jid = job["id"]
    srefs = [str(x).strip() for x in (strategy_refs or [job["strategy_ref"]]) if str(x).strip()]
    multi_strat = len(srefs) >= 2
    _deposit = float(opts.get("deposit", 10000))
    _leverage = int(opts.get("leverage", 100))
    _sizing_mode = str(opts.get("sizing_mode") or "additive_r")
    _max_open = int(opts["max_total_open"]) if opts.get("max_total_open") is not None else max(5, len(srefs) * 2)
    _max_heat = float(opts["max_portfolio_heat_r"]) if opts.get("max_portfolio_heat_r") is not None else max(4.0, float(_max_open))
    _max_corr = float(opts["max_corr"]) if opts.get("max_corr") is not None else 0.85
    _d1_mode = opts.get("d1_mode") or S.D1_ROLLOVER_MODE
    _contract_override = opts.get("contract_size")
    _tf_raw = str(opts.get("timeframe") or "").strip().lower()
    _tf_opt = "" if _tf_raw in ("", "auto") else _norm_tf(_tf_raw, _tf_raw)
    days = int(job["days"])
    _start_date = _date.fromisoformat(str(opts["start_date"])) if opts.get("start_date") else None
    _end_date = _date.fromisoformat(str(opts["end_date"])) if opts.get("end_date") else None
    if _start_date and _end_date:
        days = (_end_date - _start_date).days
    data_paths = opts.get("data_paths") or {}

    explicit_sym = str(job.get("symbol") or "").strip()
    legs = []
    for sref in srefs:
        s0, i0 = resolve(sref, symbols[0] if symbols else (None if explicit_sym in ("", "AUTO") else explicit_sym))
        if symbols:
            leg_syms = list(symbols)
        elif explicit_sym and explicit_sym != "AUTO":
            leg_syms = [explicit_sym]
        else:
            leg_syms = list(getattr(s0, "INSTRUMENTS", None) or [i0.get("symbol") or "EURUSD=X"])
        for sym in leg_syms:
            legs.append((sref, sym))

    st.phase_start("data", f"loading {len(legs)} portfolio legs ({len(srefs)} strategies)")
    contexts, qual_map, bars_map, leg_info_map = {}, {}, {}, {}
    primary_tf_label = None
    primary_bar_minutes = S.BAR_MINUTES
    for idx, (sref, sym) in enumerate(legs):
        cancel()
        sym_strat, sym_info = resolve(sref, sym)
        st.phase_progress("data", idx / max(1, len(legs)) * 0.85, f"loading {sym_info['name']} · {sym}")
        decl_raw = getattr(sym_strat, "TIMEFRAME", None) or sym_info.get("timeframe") or "15m"
        decl_tf = _norm_tf(decl_raw, str(decl_raw).strip().lower()) or "15m"
        tf_label = decl_tf if not _tf_opt else _tf_opt
        if tf_label not in S.BAR_MINUTES_MAP:
            tf_label = decl_tf if decl_tf in S.BAR_MINUTES_MAP else "15m"
        bar_minutes = S.BAR_MINUTES_MAP[tf_label]
        if primary_tf_label is None:
            primary_tf_label = tf_label
            primary_bar_minutes = bar_minutes

        dp = data_paths.get(sym) if isinstance(data_paths, dict) else None
        bars, q, meta, dsum = _load_symbol_data(
            sym, days, opts, dp, bar_minutes, _d1_mode, _contract_override, _start_date, _end_date, cancel
        )
        leg_key = f"{sref}::{sym}" if multi_strat else sym
        qual_map[leg_key] = q
        if not q.get("ok"):
            st.phase_done("data", "fail", metrics={"quality": qual_map},
                          checks=[{"name": f"{sym} ({tf_label}) coverage", "value": q.get("coverage"), "op": ">=", "threshold": S.MIN_COVERAGE, "ok": False}])
            for p in PHASES[1:]: st.phase_done(p, "skipped")
            st.finish("failed", "NO_DATA", f"Insufficient data for {sym} ({tf_label}) in portfolio backtest", error="insufficient data")
            return
        try:
            eff_csize = _contract_override if _contract_override is not None else meta.get("contract_size")
            fric = _resolve_friction(sym, opts, eff_csize is not None and float(eff_csize) > 0)
            leg_aux = _load_aux_data_for_strategy(
                sym, sym_strat, days, opts, bar_minutes, _d1_mode, _contract_override, _start_date, _end_date, cancel, st=st
            )
            ctx = BacktestContext(
                bars, sym, sym_strat, contract_size=eff_csize,
                deposit=_deposit, leverage=_leverage,
                commission_per_lot=fric["commission_per_lot"], slippage_frac=fric["slippage_frac"],
                bar_minutes=bar_minutes, d1_mode=_d1_mode,
                aux_data=leg_aux or None,
            )
            _econ_over = {"enforce_econ_blackout": bool(opts["enforce_econ_blackout"])} if "enforce_econ_blackout" in opts else {}
            ctx.base_cfg = ctx.config(**_swap_cost_kwargs(fric), **_econ_over)
        except ValueError as _cex:
            st.phase_done("data", "fail", metrics={"quality": qual_map},
                          checks=[{"name": f"{sym} contract metadata", "value": 0, "op": "==", "threshold": 1, "ok": False, "note": str(_cex)}])
            for p in PHASES[1:]: st.phase_done(p, "skipped")
            st.finish("failed", "MISSING_CONTRACT_SIZE", str(_cex), error=str(_cex))
            return
        cz_tail = max(400, min(len(bars), S.scale_bars_from_15m(3000, bar_minutes, min_bars=120)))
        _cz_seed = int(hashlib.sha256(f"{job['id']}|{sym}|{len(bars)}".encode()).hexdigest()[:8], 16) % (2 ** 31)
        cz = causality_check(sym_strat, bars.iloc[-cz_tail:].reset_index(drop=True), n_samples=10, seed=_cz_seed,
                             bar_minutes=bar_minutes, aux_data=leg_aux or None)
        if not cz["ok"]:
            st.phase_done("data", "fail", metrics={"quality": qual_map, "causality": {leg_key: cz}})
            for p in PHASES[1:]: st.phase_done(p, "skipped")
            st.finish("failed", "LOOKAHEAD_DETECTED", f"Look-ahead detected in {sym_info['name']} on {sym}", error=json.dumps(cz["details"]))
            return
        contexts[leg_key] = ctx
        bars_map[leg_key] = bars
        _fr = store.get_frozen_holdout(sym, tf_label)
        _hh = HO.holdout_key(sym, tf_label, _fr["holdout_start"], _fr["holdout_end"]) if _fr else None
        leg_info_map[leg_key] = {
            "strategy_ref": sref,
            "strategy_name": sym_info["name"],
            "symbol": sym,
            "timeframe": tf_label,
            "code_hash": _compute_code_hash(sym_strat),
            "params": dict(sym_strat.params),
            "holdout_hash": _hh,
            "require_holdout": bool(opts.get("holdout_isolate", S.HOLDOUT_ISOLATE)),
        }

    tf_label = primary_tf_label or "15m"
    bar_minutes = primary_bar_minutes
    leg_keys = list(contexts.keys())
    primary_leg = leg_keys[0]
    primary_sym = leg_info_map[primary_leg]["symbol"]

    st.phase_done("data", "pass", metrics={"legs": leg_keys, "symbols": sorted(set(v["symbol"] for v in leg_info_map.values())), "quality": qual_map},
                  checks=[{"name": "portfolio legs ready", "value": len(contexts), "op": ">=", "threshold": 2, "ok": True}])

    cancel(); st.phase_start("backtest", f"PortfolioBacktest across {len(contexts)} legs")
    pf = PortfolioBacktest(
        contexts, deposit=_deposit, leverage=_leverage,
        max_total_open=_max_open, max_portfolio_heat_r=_max_heat,
        max_corr=_max_corr, sizing_mode=_sizing_mode, corr_mode="auto",
    )
    pf_res = pf.run()
    m = pf_res["metrics"]
    m["deposit"] = _deposit
    m["leverage"] = _leverage
    m["by_symbol"] = pf_res["by_symbol"]
    m["skipped_portfolio"] = pf_res["skipped_portfolio"]
    if "ending_equity" in m:
        m["ending_balance_usd"] = round(float(m["ending_equity"]), 2)
        m["net_profit_usd"] = round(float(m["ending_balance_usd"]) - _deposit, 2)
    else:
        m["net_profit_usd"] = round(_deposit * (m.get("return_pct", 0.0) / 100.0), 2)
        m["ending_balance_usd"] = round(_deposit + m["net_profit_usd"], 2)

    # Build per-strategy metrics, correlation matrix, and comparable daily-return diversification benefit
    by_strategy = {}
    daily_by_leg = {}
    single_leg_dds, leg_trades_map = [], {}
    all_bar_days = set()
    for lkey, lctx in contexts.items():
        if len(lctx.t):
            all_bar_days.update(int(x) for x in np.unique(lctx.t // 86_400_000_000_000))
        linfo = leg_info_map[lkey]
        s_res = lctx.run()
        leg_trades_map[lkey] = s_res["trades"]
        sm = summarize(s_res["trades"], ctx=lctx)
        single_leg_dds.append(float(sm.get("max_dd_pct") or 0.0))
        by_strategy[lkey] = {**linfo, **{k: sm.get(k) for k in ("trades", "win_rate", "profit_factor", "expectancy_r", "max_dd_pct", "sharpe", "return_pct")}}
        dmap = {}
        for tr in s_res["trades"]:
            d_ord = int(int(tr["x"]) // 86_400_000_000_000)
            dmap[d_ord] = dmap.get(d_ord, 0.0) + float(tr["r"])
        daily_by_leg[lkey] = _pd.Series(dmap, dtype=float)
    corr_matrix = {}
    if len(contexts) >= 2:
        df_c = _pd.DataFrame(daily_by_leg).sort_index().fillna(0.0)
        if len(df_c) >= 5:
            cm = df_c.corr().fillna(0.0)
            corr_matrix = {k1: {k2: round(float(cm.loc[k1, k2]), 3) for k2 in cm.columns} for k1 in cm.columns}
    cal_days = sorted(all_bar_days) if all_bar_days else sorted({int(int(tr["x"]) // 86_400_000_000_000) for tr in pf_res["trades"]})
    single_leg_daily_sh = [daily_sharpe_from_trades(leg_trades_map[lk], cal_days, default_risk=1.0) for lk in contexts]
    comb_daily_sh = daily_sharpe_from_trades(pf_res["trades"], cal_days, default_risk=1.0)
    worst_dd = max(single_leg_dds) if single_leg_dds else 0.0
    best_sh = max(single_leg_daily_sh) if single_leg_daily_sh else 0.0
    diversification = {
        "combined_max_dd_pct": round(float(m.get("max_dd_pct") or 0.0), 2),
        "worst_single_max_dd_pct": round(worst_dd, 2),
        "dd_reduction_pct": round(worst_dd - float(m.get("max_dd_pct") or 0.0), 2),
        "combined_sharpe": round(comb_daily_sh, 2),
        "best_single_sharpe": round(best_sh, 2),
        "sharpe_uplift": round(comb_daily_sh - best_sh, 2),
        "sharpe_basis": "daily_252",
    }
    m["by_strategy"] = by_strategy
    m["diversification"] = diversification

    _data_hash = store._hash_obj({k: ds.compute_dataset_hash(b) for k, b in bars_map.items()})
    _code_hash = _compute_code_hash(strat)
    provenance = {
        "job_id": jid, "strategy_ref": job["strategy_ref"], "strategy_refs": srefs, "strategy_name": info["name"],
        "lineage_id": job["lineage_id"], "legs": leg_keys, "symbols": sorted(set(v["symbol"] for v in leg_info_map.values())),
        "symbol": job["symbol"], "timeframe": tf_label, "bar_minutes": bar_minutes, "code_hash": _code_hash,
        "data_hash": _data_hash, "settings": _settings_snapshot(),
        "live_parity": False, "backtest_only": True, "deployable": False,
        "unsupported_live_features": ["portfolio_simulation"],
    }
    jdir = store.job_dir(jid)
    (jdir / "provenance.json").write_text(json.dumps(provenance, indent=2, default=str), encoding="utf-8")
    (jdir / "trades.json").write_text(json.dumps(pf_res["trades"], default=str), encoding="utf-8")
    st.snap["provenance"] = provenance
    store.update_job(jid, provenance=provenance)

    checks = _gate_backtest(m)
    low = m["trades"] < S.MIN_TRADES
    positive = (not low) and all(c["ok"] for c in checks)
    bt_status = "inconclusive" if low else ("pass" if positive else "fail")
    st.phase_done("backtest", bt_status, checks=checks, metrics=m,
                  detail={"skipped_portfolio": pf_res["skipped_portfolio"], "by_symbol": pf_res["by_symbol"],
                          "by_strategy": by_strategy, "correlation_matrix": corr_matrix, "diversification": diversification})
    summary = {k: m[k] for k in ("trades", "return_pct", "max_dd_pct", "profit_factor", "expectancy_r",
                                 "expectancy_gross_r", "avg_cost_r", "win_rate", "sharpe", "t_stat", "total_r",
                                 "live_parity", "backtest_only", "unsupported_live_features") if k in m}
    summary["deployable"] = False
    summary["validation_level"] = "portfolio_partial"
    summary["symbols"] = sorted(set(v["symbol"] for v in leg_info_map.values()))
    summary["strategy_refs"] = srefs
    if low:
        for p in PHASES[2:]: st.phase_done(p, "skipped")
        st.finish("inconclusive", "INCONCLUSIVE_LOW_SAMPLE", f"Only {m['trades']} portfolio trades (< {S.MIN_TRADES}).", summary)
        return
    if not positive:
        for p in PHASES[2:]: st.phase_done(p, "skipped")
        st.finish("negative", "NEGATIVE", "Portfolio net expectancy is non-positive.", summary)
        return

    cancel(); st.phase_start("monte_carlo", "portfolio trade-sequence bootstrap")
    _pf_risk = float(opts.get("risk_per_trade") or next(iter(contexts.values())).base_cfg.risk_per_trade)
    mc = P.run_monte_carlo(pf_res["trades"], lambda f, msg="": st.phase_progress("monte_carlo", f, msg), cancel, risk=_pf_risk)
    st.phase_done("monte_carlo", mc["status"].lower(), checks=mc["checks"], metrics=mc.get("metrics", {}), reason=mc.get("reason"))

    p_ctx = contexts[primary_leg]
    cancel(); st.phase_start("wfo", f"walk-forward on primary leg ({primary_leg})")
    wf = P.run_wfo(p_ctx, lambda f, msg="": st.phase_progress("wfo", f, msg), cancel)
    st.phase_done("wfo", wf["status"].lower(), checks=wf["checks"], metrics=wf.get("metrics", {}), reason=wf.get("reason"), detail={"windows": wf.get("windows", [])})

    cancel(); st.phase_start("sensitivity", f"parameter sensitivity on primary leg ({primary_leg})")
    se = P.run_sensitivity(p_ctx, lambda f, msg="": st.phase_progress("sensitivity", f, msg), cancel)
    st.phase_done("sensitivity", se["status"].lower(), checks=se["checks"], metrics=se.get("metrics", {}), reason=se.get("reason"), detail={"params": se.get("params", []), "regimes": se.get("regimes", [])})

    stat = {"monte_carlo": mc["status"], "wfo": wf["status"], "sensitivity": se["status"]}
    failed = [k for k, v in stat.items() if v == "FAIL"]
    inc = [k for k, v in stat.items() if v == "INCONCLUSIVE"]
    legs_validated = _legs_individually_validated(leg_info_map)
    summary["legs_validated"] = legs_validated
    if not failed and not inc:
        if legs_validated:
            verdict = "ROBUST"
            text = "Portfolio + primary WFO/sensitivity passed and all legs individually validated (backtest_only=True)."
        else:
            verdict = "PORTFOLIO_PARTIAL"
            text = "Portfolio MC + primary-leg WFO/sensitivity passed, but holdout/DSR/PBO/scorecard and per-leg full validations were not run (backtest_only=True)."
    elif failed:
        verdict, text = "FAILED_" + "+".join(x.upper() for x in failed), "Failed: " + ", ".join(failed)
    else:
        verdict, text = "INCONCLUSIVE", "Not enough data to judge: " + ", ".join(inc)
    st.finish("completed", verdict, text, summary)


def run_job(jid):
    job = store.get_job(jid)
    if not job: raise SystemExit(f"job {jid} not found")
    store.update_job(jid, status="running", started_at=store.now(), pid=os.getpid())
    st = JobState(jid, {"created_at": job["created_at"], "strategy_ref": job["strategy_ref"],
                        "strategy_name": job["strategy_name"], "symbol": job["symbol"], "days": job["days"]})
    cancel = lambda: (_ for _ in ()).throw(Cancelled()) if store.cancel_requested(jid) else None
    opts = job.get("params") or {}
    # ── user-configurable parameters ─────────────────────────────────────────
    _deposit         = float(opts.get("deposit", 10000))
    _leverage        = int(opts.get("leverage", 100))
    _commission_lot  = opts.get("commission_per_lot")          # None → engine/profile default
    _slippage_frac   = opts.get("slippage_frac")               # None → settings/profile default
    _is_pct          = max(10, min(95, float(opts.get("is_pct", 70))))  # IS split %
    _holdout_isolate = bool(opts.get("holdout_isolate", S.HOLDOUT_ISOLATE))
    _mt5_trigger     = bool(opts.get("mt5_trigger", False))
    _mt5_ea          = (opts.get("mt5_ea") or "").strip() or None
    _mt5_terminal    = (opts.get("mt5_terminal") or "").strip() or None
    _mt5_relaunch    = bool(opts.get("mt5_relaunch", True))
    try:
        symbols = opts.get("symbols") or []
        if isinstance(symbols, str):
            symbols = [s.strip() for s in symbols.split(",") if s.strip()]
        strategy_refs = opts.get("strategy_refs") or []
        if isinstance(strategy_refs, str):
            strategy_refs = [s.strip() for s in strategy_refs.split(",") if s.strip()]
        primary_sym = symbols[0] if symbols else job["symbol"]
        strat, info = resolve(job["strategy_ref"], None if primary_sym == "AUTO" else primary_sym)
        if len(strategy_refs) >= 2:
            info = dict(info, name=job.get("strategy_name") or info["name"])
        symbol, days = primary_sym, int(job["days"])
        eff_lineage = job["lineage_id"] if (job.get("lineage_id") and job["lineage_id"] != job["strategy_ref"]) else info.get("lineage_id", jid)
        st.snap["strategy_name"] = info["name"]; store.update_job(jid, strategy_name=info["name"], lineage_id=eff_lineage)
        job["strategy_name"] = info["name"]; job["lineage_id"] = eff_lineage
        if len(symbols) >= 2 or len(strategy_refs) >= 2:
            _run_portfolio_job(st, job, strat, info, opts, symbols, cancel, strategy_refs=strategy_refs or [job["strategy_ref"]])
            return

        # Date range: explicit start/end overrides days rolling window
        from datetime import date as _date
        _start_date = None; _end_date = None
        if opts.get("start_date"):
            try: _start_date = _date.fromisoformat(str(opts["start_date"]))
            except ValueError: pass
        if opts.get("end_date"):
            try: _end_date = _date.fromisoformat(str(opts["end_date"]))
            except ValueError: pass
        if _start_date and _end_date:
            days = (_end_date - _start_date).days

        # Timeframe: resolve preset -> declared TIMEFRAME -> 15m (never leave 'auto' or unnormalized labels)
        decl_raw = info.get("timeframe") or getattr(strat, "TIMEFRAME", None)
        decl_tf = _norm_tf(decl_raw, str(decl_raw or "").strip().lower()) or None
        raw_opt_tf = str(opts.get("timeframe") or "").strip().lower()
        if raw_opt_tf in ("", "auto"):
            tf_label = decl_tf or "15m"
        else:
            tf_label = _norm_tf(raw_opt_tf, raw_opt_tf)
        if tf_label not in S.BAR_MINUTES_MAP:
            tf_label = decl_tf if (decl_tf in S.BAR_MINUTES_MAP) else "15m"
        tf_mismatch = bool(decl_tf and tf_label != decl_tf)
        if tf_mismatch:
            st.log(f"Timeframe mismatch: job runs '{tf_label}' while strategy declares TIMEFRAME='{decl_tf}'", "warn")
        bar_minutes = S.BAR_MINUTES_MAP.get(tf_label, S.BAR_MINUTES)
        _wfo_pre = preflight_wfo_days(days, bar_minutes)
        if not _wfo_pre["ok"]:
            st.log(_wfo_pre["message"], "warn")

        # ── Native MT5 Strategy Tester Execution Mode (100% MT5 tick parity) ──
        if str(opts.get("engine_mode") or "crave").strip().lower() == "mt5_native":
            from datetime import timedelta as _td
            from backtesting import mt5_tester as _mt5t
            st.phase_start("data", "preparing MT5 terminal & EA preset")
            _cid_mt5 = job["strategy_ref"].split(":", 1)[1] if ":" in job["strategy_ref"] else job["strategy_ref"]
            _sdef_mt5 = None
            try:
                from core.strategy_registry import get_strategy
                _sdef_mt5 = get_strategy(_cid_mt5)
            except Exception:
                _sdef_mt5 = None
            _ea_name = _mt5_ea or (_sdef_mt5 or {}).get("mt5_ea")
            _mq5_file = (_sdef_mt5 or {}).get("mql5_file")
            if not _ea_name and _mq5_file and Path(str(_mq5_file)).exists():
                _comp = _mt5t.compile_and_deploy_ea(str(_mq5_file), f"crave_{_cid_mt5}", terminal_path=_mt5_terminal)
                if not _comp.get("ok"):
                    for p in PHASES[1:]: st.phase_done(p, "skipped")
                    st.finish("failed", "MT5_NATIVE_ERROR", f"MQL5 compile failed: {_comp.get('error')}", error=_comp.get("error"))
                    return
                _ea_name = _comp["ea_name"]
            if not _ea_name:
                for p in PHASES[1:]: st.phase_done(p, "skipped")
                st.finish("failed", "MT5_NATIVE_UNAVAILABLE", "No compiled .ex5 EA or .mq5 source attached to this strategy for MT5 Native mode.", error="missing_ex5")
                return
            _set_res = _mt5t.write_tester_set_file(dict(strat.params), f"crave_{jid}", terminal_path=_mt5_terminal)
            if not _set_res.get("ok"):
                for p in PHASES[1:]: st.phase_done(p, "skipped")
                st.finish("failed", "MT5_NATIVE_UNAVAILABLE", _set_res.get("error", "Could not write MT5 .set file"), error=_set_res.get("error"))
                return
            _end_d = _end_date or datetime.now(timezone.utc).date()
            _start_d = _start_date or (_end_d - _td(days=days))
            _tf_mt5 = _mt5t.TIMEFRAME_MAP.get(tf_label, "M15")
            _risk_over = opts.get("risk_per_trade")
            _rf = (float(_risk_over) / 100.0 if (_risk_over and float(_risk_over) > 1.0) else float(_risk_over or S.RISK_PER_TRADE))
            if _risk_over is None and (getattr(strat, "params", {}) or {}).get("RiskPercent"):
                _rf = max(0.001, float(strat.params["RiskPercent"]) / 100.0)
            st.phase_done("data", "pass", checks=[{"name": "MT5 EA compiled/ready", "value": 1, "op": "==", "threshold": 1, "ok": True, "note": _ea_name}])
            cancel(); st.phase_start("backtest", f"running MT5 Strategy Tester ({_ea_name} · {symbol} {_tf_mt5})")
            _mt5_run = _mt5t.run_mt5_native_backtest(
                symbol, _ea_name, _start_d.isoformat(), _end_d.isoformat(),
                deposit=_deposit, leverage=_leverage, timeframe=_tf_mt5,
                data_mode=opts.get("data_mode", "ticks"),
                expert_parameters=_set_res["set_filename"],
                terminal_path=_mt5_terminal, relaunch=_mt5_relaunch,
                job_id=jid, risk_frac=_rf, cancel=cancel,
            )
            if not _mt5_run.get("ok"):
                for p in PHASES[2:]: st.phase_done(p, "skipped")
                st.finish("failed", "MT5_NATIVE_ERROR", f"MT5 Strategy Tester error: {_mt5_run.get('error')}", error=_mt5_run.get("error"))
                return
            _trades = _mt5_run.get("trades") or []
            _msum = _mt5_run.get("summary") or {}
            m = summarize(_trades)
            m["deposit"] = _deposit
            m["leverage"] = _leverage
            m["return_pct"] = _msum.get("return_pct", m["return_pct"])
            m["net_profit_usd"] = _msum.get("net_profit_usd", round(_deposit * m["return_pct"] / 100.0, 2))
            m["ending_balance_usd"] = _msum.get("ending_balance", round(_deposit + m["net_profit_usd"], 2))
            if _msum.get("mt5_profit_factor"):
                m["profit_factor"] = round(float(_msum["mt5_profit_factor"]), 3)
            m["engine_mode"] = "mt5_native"
            provenance = {
                "job_id": jid, "strategy_ref": job["strategy_ref"], "strategy_name": info["name"],
                "lineage_id": job["lineage_id"], "symbol": symbol, "timeframe": tf_label,
                "declared_timeframe": decl_tf, "timeframe_mismatch": tf_mismatch,
                "bar_minutes": bar_minutes, "engine_mode": "mt5_native",
                "mt5_ea": _ea_name, "mt5_report_path": _mt5_run.get("report_path"),
                "resolved_strategy_params": dict(strat.params),
                "deposit": _deposit, "leverage": _leverage,
            }
            jdir = store.job_dir(jid)
            (jdir / "provenance.json").write_text(json.dumps(provenance, indent=2, default=str), encoding="utf-8")
            (jdir / "trades.json").write_text(json.dumps(_trades, default=str), encoding="utf-8")
            st.snap["provenance"] = provenance; store.update_job(jid, provenance=provenance)
            checks = _gate_backtest(m)
            st.phase_done("backtest", "pass" if all(c["ok"] for c in checks) else "fail", checks=checks, metrics=m,
                          detail={"mt5_native": _msum, "report_path": _mt5_run.get("report_path"), "deposit": _deposit, "leverage": _leverage})
            cancel(); st.phase_start("monte_carlo", "bootstrap on exact MT5 trade sequence")
            mc = P.run_monte_carlo(_trades, lambda f, msg="": st.phase_progress("monte_carlo", f, msg), cancel, risk=_rf)
            st.phase_done("monte_carlo", mc["status"].lower(), checks=mc["checks"], metrics=mc.get("metrics", {}))
            st.phase_done("wfo", "skipped", reason="MT5 Native mode replays Strategy Tester directly; run CRAVE engine for Python WFO/Sensitivity.")
            st.phase_done("sensitivity", "skipped", reason="MT5 Native mode replays Strategy Tester directly.")
            summary = {k: m[k] for k in ("trades", "return_pct", "max_dd_pct", "profit_factor", "expectancy_r", "win_rate", "sharpe", "total_r") if k in m}
            summary["engine_mode"] = "mt5_native"
            summary["validation_level"] = "mt5_native"
            summary["period_first"] = _start_d.isoformat(); summary["period_last"] = _end_d.isoformat()
            verdict = "MT5_NATIVE_PASS" if (m["trades"] >= S.MIN_TRADES and all(c["ok"] for c in checks) and mc["status"] == "PASS") else "MT5_NATIVE_REVIEW"
            st.finish("completed", verdict, f"MT5 Strategy Tester executed ({len(_trades)} trades, {m['return_pct']:+.2f}%, PF {m['profit_factor']}).", summary)
            return

        # ── Phase 0 · data ────────────────────────────────────────────────
        _data_path = (opts.get("data_path") or "").strip() or None
        _d1_mode = opts.get("d1_mode") or S.D1_ROLLOVER_MODE
        _contract_override = opts.get("contract_size")
        st.phase_start("data", "loading external file" if _data_path else "connecting to MT5")
        dsum = {"mt5_used": False}
        if _data_path:
            bars, q, meta = ds.load_ohlcv_file(
                _data_path, symbol=symbol, target_minutes=bar_minutes,
                contract_size=_contract_override, d1_mode=_d1_mode,
                spread_units=str(opts.get("spread_units") or "auto"),
                point=(float(opts["point"]) if opts.get("point") not in (None, "") else None),
            )
            dsum["source_file"] = _data_path
        else:
            if not opts.get("cache_only"):
                try:
                    dsum = dl.download(symbol, days, mode=opts.get("data_mode", "ticks"), cancel=cancel,
                                       end=_end_date,
                                       progress=lambda **k: (st.phase_progress("data", (k.get("done", 0) / max(1, k.get("total", 1))) * 0.9,
                                                                               k.get("message", ""), day=k.get("day"), ticks=k.get("ticks")),
                                                             st.set_live(download_day=k.get("day"))))
                except dl.MT5Unavailable as ex:
                    st.log(f"MT5 not available ({ex}) - using cached data if present", "warn"); dsum = {"mt5_used": False, "warning": str(ex)}
            bars, q, meta = ds.load_bars(symbol, days, end=_end_date, start=_start_date, bar_minutes=bar_minutes, d1_mode=_d1_mode)
        st.phase_progress("data", 0.93, "quality checks")
        if not q.get("ok"):
            st.phase_done("data", "fail", metrics={"quality": q, "download": dsum},
                          checks=[{"name": "data coverage", "value": q.get("coverage"), "op": ">=", "threshold": S.MIN_COVERAGE, "ok": False, "note": q.get("reason", "")}])
            for p in PHASES[1:]: st.phase_done(p, "skipped")
            st.finish("failed", "NO_DATA", f"Insufficient MT5 data for {symbol}: coverage {q.get('coverage')}. {dsum.get('warning','')}".strip(), error="insufficient data")
            notify.send_telegram(f"❌ <b>Backtest could not run</b>\n{notify.e(info['name'])} · {notify.e(symbol)}\nData coverage {q.get('coverage')} (need ≥ {S.MIN_COVERAGE}).")
            return
        try:
            eff_csize = _contract_override if _contract_override is not None else meta.get("contract_size")
            _fric = _resolve_friction(symbol, opts, eff_csize is not None and float(eff_csize) > 0)
            _commission_lot = _fric["commission_per_lot"]
            _slippage_frac = _fric["slippage_frac"]
            # Auto-align broker DST / UTC offset from MT5 cache meta unless explicitly overridden by preset/opts
            _param_names = {getattr(sp, "name", "") for sp in (getattr(strat, "PARAMS", ()) or ())}
            _dst_rule_map = {"none": 0.0, "eu": 1.0, "us": 2.0}
            _meta_dst = _dst_rule_map.get(str(meta.get("server_dst_rule") or "").strip().lower())
            _meta_off = meta.get("server_utc_offset_winter")
            _explicit_params = set((opts.get("params") or {}).keys())
            try:
                from core.strategy_registry import get_strategy, get_symbol_preset
                _cid_meta = job["strategy_ref"].split(":", 1)[1] if ":" in job["strategy_ref"] else job["strategy_ref"]
                _sdef_meta = get_strategy(_cid_meta)
                if _sdef_meta:
                    _ep_meta = (_sdef_meta.get("params") or {})
                    _explicit_params.update(_ep_meta.keys())
                    _pbs_meta = get_symbol_preset(_sdef_meta, symbol)
                    if _pbs_meta and isinstance(_pbs_meta.get("params"), dict):
                        _explicit_params.update(_pbs_meta["params"].keys())
            except Exception:
                pass
            _meta_updates = {}
            if "server_dst_mode" in _param_names and _meta_dst is not None and "server_dst_mode" not in _explicit_params:
                _meta_updates["server_dst_mode"] = _meta_dst
            if "server_utc_offset_h" in _param_names and _meta_off is not None and "server_utc_offset_h" not in _explicit_params:
                _meta_updates["server_utc_offset_h"] = float(_meta_off)
            if _meta_updates:
                strat = strat.with_params(**_meta_updates)
            _sizing_mode = str(opts.get("sizing_mode") or "additive_r").strip()
            if _sizing_mode not in ("additive_r", "compounding"):
                _sizing_mode = "additive_r"
            _risk_over = opts.get("risk_per_trade")
            if _risk_over is not None:
                _risk_over = float(_risk_over)
                if _risk_over > 1.0:
                    _risk_over = _risk_over / 100.0
            elif _sizing_mode == "compounding":
                _sp = getattr(strat, "params", {}) or {}
                if _sp.get("RiskPercent") is not None and float(_sp.get("RiskPercent") or 0) > 0:
                    _risk_over = min(0.25, max(0.001, float(_sp["RiskPercent"]) / 100.0))
            aux_data = _load_aux_data_for_strategy(
                symbol, strat, days, opts, bar_minutes, _d1_mode, _contract_override, _start_date, _end_date, cancel, st=st
            )
            ctx = BacktestContext(bars, symbol, strat, contract_size=eff_csize,
                                 deposit=_deposit, leverage=_leverage,
                                 commission_per_lot=_commission_lot, slippage_frac=_slippage_frac,
                                 bar_minutes=bar_minutes, d1_mode=_d1_mode,
                                 aux_data=aux_data or None, meta=meta)
            _econ_over = {"enforce_econ_blackout": bool(opts["enforce_econ_blackout"])} if "enforce_econ_blackout" in opts else {}
            _run_over = {"sizing_mode": _sizing_mode}
            if _risk_over is not None:
                _run_over["risk_per_trade"] = _risk_over
            ctx.base_cfg = ctx.config(**_swap_cost_kwargs(_fric), **_econ_over, **_run_over)
        except ValueError as _cex:
            st.phase_done("data", "fail", metrics={"quality": q, "download": dsum},
                          checks=[{"name": "contract metadata", "value": 0, "op": "==", "threshold": 1, "ok": False, "note": str(_cex)}])
            for p in PHASES[1:]: st.phase_done(p, "skipped")
            st.finish("failed", "MISSING_CONTRACT_SIZE", str(_cex), error=str(_cex))
            return
        if ctx.contract_size_missing:
            st.log("contract_size missing in symbol meta; commission=0 assumed unverified for USD/lot sizing", "warn")
        st.phase_progress("data", 0.96, "look-ahead guard (signals must not change with future data)")
        cz_tail = max(400, min(len(bars), S.scale_bars_from_15m(3000, bar_minutes, min_bars=120)))
        _cz_seed = int(hashlib.sha256(f"{jid}|{len(bars)}|{bars['time'].iloc[-1]}".encode()).hexdigest()[:8], 16) % (2 ** 31)
        _strict_cz = bool(opts.get("strict_causality", getattr(S, "STRICT_CAUSALITY", False)))
        cz = causality_check(strat, bars.iloc[-cz_tail:].reset_index(drop=True), n_samples=10, seed=_cz_seed,
                             bar_minutes=bar_minutes, aux_data=aux_data or None,
                             strict_non_vacuous=_strict_cz)
        if cz.get("vacuous") and not _strict_cz:
            st.log("WARNING: causality check in trailing slice was VACUOUS (0 signals fired); will re-verify if trades occur earlier.", "warn")
        dchecks = [{"name": "look-ahead guard mismatches", "value": cz["mismatches"], "op": "==", "threshold": 0, "ok": cz["ok"], "note": f"{cz['samples']} bars ({cz.get('signal_bars_tested', 0)} signal bars) + {cz.get('poison_tested', 0)} poison tests" + (" - VACUOUS: no signals fired in the checked tail" if cz.get("vacuous") else "")},
                   {"name": "data coverage", "value": q["coverage"], "op": ">=", "threshold": S.MIN_COVERAGE, "ok": True, "note": f"volume = {q['volume_kind']}"}]
        if _strict_cz and cz.get("vacuous"):
            dchecks.append({"name": "causality non-vacuous coverage", "value": 0, "op": ">=", "threshold": 1, "ok": False, "note": "0 signals fired in checked slice under strict_causality"})
        if ctx.contract_size_missing:
            dchecks.append({"name": "contract metadata", "value": 1, "op": "==", "threshold": 1, "ok": True,
                            "note": "WARNING: contract_size unknown (commission=0 only)"})
        st.phase_done("data", "pass" if cz["ok"] else "fail", metrics={"quality": q, "download": dsum, "causality": cz,
                                                                        "contract_size": meta.get("contract_size")}, checks=dchecks)
        if not cz["ok"]:
            for p in PHASES[1:]: st.phase_done(p, "skipped")
            if cz.get("vacuous") and _strict_cz and cz["mismatches"] == 0:
                st.finish("failed", "VACUOUS_CAUSALITY", "Causality check fired 0 signals in the checked slice under strict_causality=True.", error="vacuous causality check")
                return
            st.finish("failed", "LOOKAHEAD_DETECTED", "Strategy signals change when future bars are added - look-ahead bias. Fix the strategy before backtesting.",
                      error=json.dumps(cz["details"]))
            notify.send_telegram(f"🚨 <b>Look-ahead detected</b> in {notify.e(info['name'])}. Backtest aborted — requesting AI Council analysis.")
            _council_flow(st, job, info, strat, {"verdict": "LOOKAHEAD_DETECTED"}, {"lookahead_details": cz["details"]}, {"return_pct": 0, "trades": 0})
            return

        # ── MT5 trigger happens AFTER Phase 1 (see below) ────────────────────────
        mt5_trigger_result = None

        # ── Phase 1 · backtest (strict IS holdout isolation when enabled) ──
        _ho_plan = HO.plan_split(symbol, tf_label, bars, _is_pct, S.WFO.get("EMBARGO_BARS", 5), jid) if _holdout_isolate else None
        if _ho_plan and _ho_plan.get("available"):
            # frozen once per (symbol, timeframe); in-sample = everything before it; later bars are reserved for forward testing
            split_idx = _ho_plan["is_end_idx"]
            _holdout_bars = bars.iloc[_ho_plan["ho_start_idx"]:_ho_plan["ho_end_idx"]].reset_index(drop=True)
        else:
            split_idx = max(1, int(len(bars) * _is_pct / 100))
            _holdout_bars = None
            if _holdout_isolate:
                st.log("WARNING: frozen holdout unavailable (%s): holdout verdict will be INCONCLUSIVE" % ((_ho_plan or {}).get("reason")), "warn")
        _is_ctx = ctx
        if _holdout_bars is not None:
            _is_bars = bars.iloc[:split_idx].reset_index(drop=True)
            _is_ctx = BacktestContext(
                _is_bars, symbol, strat, contract_size=ctx.contract_size,
                deposit=_deposit, leverage=_leverage,
                commission_per_lot=_commission_lot, slippage_frac=_slippage_frac,
                bar_minutes=bar_minutes, d1_mode=_d1_mode,
                aux_data=aux_data or None, meta=meta,
            )
            _is_ctx.base_cfg = _is_ctx.config(**_swap_cost_kwargs(_fric), **_econ_over, **_run_over)

        cancel(); st.phase_start("backtest", f"{len(_is_ctx.df):,} bars · real spread costs" + (" · isolated IS" if _holdout_bars is not None else ""))
        def onp(frac, ntr, cum): st.phase_progress("backtest", frac, f"{ntr} trades so far"); st.set_live(trades=ntr, cum_r=round(cum, 2), progress=round(frac, 3))
        res = _is_ctx.run(on_progress=onp, cancel=cancel); m = summarize(res["trades"], ctx=_is_ctx)
        try:
            _res_nc = _is_ctx.run(
                apply_costs=False, commission_px=0.0, slippage_frac=0.0,
                ask_short_triggers=False, use_exit_spread=False, use_spread_max=False,
                swap_long_per_day_r=0.0, swap_short_per_day_r=0.0,
            )
            _trades_nc = _res_nc.get("trades") or []
        except Exception as _ncex:
            log.warning("Zero-cost comparison pass failed: %s", _ncex)
            _trades_nc = []
        if cz.get("vacuous") and m["trades"] > 0 and len(bars) > cz_tail:
            # Re-verify causality on the earlier IS window containing actual trades so lookahead outside cz_tail cannot slip past
            cz_is = causality_check(strat, _is_ctx.df.iloc[-min(len(_is_ctx.df), max(cz_tail, 3000)):].reset_index(drop=True),
                                    n_samples=10, seed=_cz_seed + 1, bar_minutes=bar_minutes, aux_data=aux_data or None)
            if not cz_is["ok"]:
                for p in PHASES[2:]: st.phase_done(p, "skipped")
                st.finish("failed", "LOOKAHEAD_DETECTED", "Strategy signals change when future bars are added - look-ahead bias.",
                          error=json.dumps(cz_is["details"]))
                return
            cz = cz_is
        _live_parity = bool(res.get("live_parity", True))
        _unsupported_live = list(res.get("unsupported_live_features", []))
        m["deposit"] = _deposit
        m["leverage"] = _leverage
        m["live_parity"] = _live_parity
        m["backtest_only"] = not _live_parity
        m["unsupported_live_features"] = _unsupported_live
        m["net_profit_usd"] = round(_deposit * (m.get("return_pct", 0.0) / 100.0), 2)
        m["ending_balance_usd"] = round(_deposit + m["net_profit_usd"], 2)
        _med_sp = float(np.nanmedian(ctx.SP)) if len(ctx.SP) else 0.0
        _med_atr = float(np.nanmedian(ctx.ATR)) if len(ctx.ATR) else 0.0
        _atr_sp_ratio = round(_med_atr / _med_sp, 2) if _med_sp > 1e-12 else None
        if _atr_sp_ratio is not None:
            m["atr_spread_ratio"] = _atr_sp_ratio
            if _atr_sp_ratio < 10.0:
                st.log(f"High cost-drag warning: median ATR/Spread ratio is {_atr_sp_ratio:.1f} (< 10x) on {symbol} {tf_label}", "warn")

        # ── Provenance + persistent trades.json + cumulative trial registry ──
        _data_hash = _compute_data_hash(bars)
        _code_hash = _compute_code_hash(strat)
        _settings_snap = _settings_snapshot()
        _settings_hash = store._hash_obj(_settings_snap)
        provenance = {
            "job_id": jid, "strategy_ref": job["strategy_ref"], "strategy_name": info["name"],
            "lineage_id": job["lineage_id"], "symbol": symbol, "timeframe": tf_label,
            "declared_timeframe": decl_tf, "timeframe_mismatch": tf_mismatch,
            "atr_spread_ratio": _atr_sp_ratio,
            "bar_minutes": bar_minutes, "code_hash": _code_hash, "data_hash": _data_hash,
            "settings_hash": _settings_hash, "settings": _settings_snap,
            "friction_profile": _fric["profile"],
            "resolved_strategy_params": dict(strat.params), "gate_policy": getattr(strat, "GATE_POLICY", "legacy"),
            "live_parity": _live_parity, "backtest_only": not _live_parity,
            "deployable": (_live_parity and _holdout_isolate), "holdout_isolated": _holdout_isolate,
            "causality_vacuous": bool(cz.get("vacuous")),
            "unsupported_live_features": _unsupported_live,
            "contract_size": ctx.contract_size, "deposit": _deposit, "leverage": _leverage,
        }
        jdir = store.job_dir(jid)
        (jdir / "provenance.json").write_text(json.dumps(provenance, indent=2, default=str), encoding="utf-8")
        (jdir / "trades.json").write_text(json.dumps(res["trades"], default=str), encoding="utf-8")
        if _trades_nc:
            (jdir / "trades_nocost.json").write_text(json.dumps(_trades_nc, default=str), encoding="utf-8")
        st.snap["provenance"] = provenance
        store.update_job(jid, provenance=provenance)
        try:
            store.record_trial(
                job_id=jid, lineage_id=job["lineage_id"], strategy_ref=job["strategy_ref"],
                code_hash=_code_hash, params=dict(strat.params), symbol=symbol, timeframe=tf_label,
                data_hash=_data_hash, window_key="full", split="full",
                expectancy_r=m["expectancy_r"], trades=m["trades"], sharpe=m["sharpe"],
                returns=[t["r"] for t in res["trades"]],
            )
        except Exception as _tex:
            log.exception("trial registry write failed (full)")
            raise RuntimeError(f"trial registry write failed: {_tex}") from _tex
        checks = _gate_backtest(m); low = m["trades"] < S.MIN_TRADES
        positive = (not low) and all(c["ok"] for c in checks)
        st.set_live(trades=m["trades"], cum_r=m["total_r"], equity=m["equity"], progress=1.0)
        bt_status = "inconclusive" if low else ("pass" if positive else "fail")

        # ── Export crave_replay.csv for CraveReplayEA (always, even on negative/inconclusive) ──
        replay_export_result = None
        if res.get("trades"):
            try:
                from backtesting.mt5_replay_export import export_crave_replay
                replay_export_result = export_crave_replay(
                    trades=res["trades"], symbol=symbol,
                    deposit=_deposit, leverage=_leverage, meta=meta, ctx=ctx,
                    job_id=jid, strategy_name=info.get("name", ""),
                    bar_minutes=bar_minutes,
                )
                if replay_export_result.get("ok"):
                    st.log(f"crave_replay.csv exported: {replay_export_result['trade_count']} trades")
                else:
                    st.log(f"crave_replay export skipped: {replay_export_result.get('error')}", "warn")
            except Exception as _rex:
                log.warning("crave_replay export failed: %s", _rex)
                replay_export_result = {"ok": False, "error": str(_rex)}

        # ── MT5 trigger: fires after Phase 1 so CSV is ready ─────────────────────
        if _mt5_trigger:
            try:
                from backtesting.mt5_tester import trigger_mt5_backtest
                # Auto-select CraveReplayEA when user left EA field empty or explicitly chose it
                _ea_name = _mt5_ea or "CraveReplayEA"
                _mt5_sym = meta.get("mt5_symbol") or symbol
                _tf_map = {"1m":"M1","5m":"M5","15m":"M15","30m":"M30","1h":"H1","4h":"H4","1d":"D1","1w":"W1"}
                _tf_mt5 = _tf_map.get(tf_label, "M15")
                _from_str = (_start_date or (bars["time"].iloc[0].date() if hasattr(bars["time"].iloc[0], "date") else str(bars["time"].iloc[0])[:10]))
                _to_str   = (_end_date   or (bars["time"].iloc[-1].date() if hasattr(bars["time"].iloc[-1], "date") else str(bars["time"].iloc[-1])[:10]))
                mt5_trigger_result = trigger_mt5_backtest(
                    _mt5_sym, _ea_name, str(_from_str), str(_to_str),
                    deposit=_deposit, leverage=_leverage, timeframe=_tf_mt5,
                    data_mode=opts.get("data_mode", "ticks"),
                    terminal_path=_mt5_terminal, relaunch=_mt5_relaunch,
                )
                st.snap["mt5_trigger"] = mt5_trigger_result
                if mt5_trigger_result.get("ok"):
                    st.log(f"MT5 launched ({mt5_trigger_result.get('terminal_name')}, EA={_ea_name}, {mt5_trigger_result.get('symbol')})")
                else:
                    st.log(f"MT5 trigger failed: {mt5_trigger_result.get('error')}", "warn")
                st.flush(True)
            except Exception as _ex:
                log.warning("MT5 trigger failed: %s", _ex)
                mt5_trigger_result = {"ok": False, "error": str(_ex)}
                st.snap["mt5_trigger"] = mt5_trigger_result; st.flush(True)

        # ── In-sample descriptive block only. The frozen holdout is evaluated ONCE, after Phases 2-4 pass (see below). ──
        from .report import build_equity_timeline
        _holdout_audit = None; _holdout_res = None
        _split_ts_ns = (
            int(_is_ctx.t[split_idx]) if (not _holdout_isolate and split_idx < len(_is_ctx.t))
            else (int(pd.Timestamp(str(_ho_plan["holdout_start"]), tz="UTC").as_unit("ns").value)
                  if (_ho_plan and _ho_plan.get("available") and _ho_plan.get("holdout_start")) else None)
        )
        _eq_timeline = build_equity_timeline(
            res["trades"], _trades_nc or None,
            deposit=_deposit, risk=_is_ctx.base_cfg.risk_per_trade,
            split_ts_ns=_split_ts_ns,
            oos_source=("chronological_split" if not _holdout_isolate else "holdout_untouched"),
            oos_reason=("Holdout untouched until In-Sample phases pass" if _holdout_isolate else None),
            is_pct=_is_pct,
        )
        is_oos = {"is_pct": _is_pct, "split_idx": split_idx, "split_ts_ns": _split_ts_ns,
                  "is_metrics": {k: m[k] for k in ("trades", "expectancy_r", "profit_factor", "win_rate", "return_pct", "max_dd_pct") if k in m}}
        if _holdout_isolate:
            is_oos["holdout_plan"] = ({k: _ho_plan[k] for k in ("holdout_start", "holdout_end", "frozen_now", "key")}
                                      if (_ho_plan and _ho_plan.get("available")) else {"available": False, "reason": (_ho_plan or {}).get("reason")})

        st.phase_done("backtest", bt_status, checks=checks, metrics=m,
                      detail={"skipped": res["skipped"], "data_period": [q["first"], q["last"]],
                              "is_oos": is_oos, "deposit": _deposit, "leverage": _leverage,
                              "equity_timeline": _eq_timeline,
                              "mt5_trigger": mt5_trigger_result, "replay_export": replay_export_result})
        summary = {k: m[k] for k in ("trades", "return_pct", "max_dd_pct", "profit_factor", "expectancy_r", "expectancy_gross_r",
                                     "avg_cost_r", "win_rate", "sharpe", "t_stat", "total_r",
                                     "live_parity", "backtest_only", "unsupported_live_features") if k in m}
        summary["deployable"] = bool(_live_parity and _holdout_isolate)
        summary["holdout_isolated"] = _holdout_isolate
        summary["causality_vacuous"] = bool(cz.get("vacuous"))
        summary["validation_level"] = "full"
        summary.update(period_first=q["first"][:10], period_last=q["last"][:10], volume_kind=q["volume_kind"])
        diag = _diagnostics(ctx, res, m)

        if low:
            for p in PHASES[2:]: st.phase_done(p, "skipped")
            st.finish("inconclusive", "INCONCLUSIVE_LOW_SAMPLE", f"Only {m['trades']} trades (< {S.MIN_TRADES}). Use a longer period or a more active configuration.", summary)
            notify.send_telegram(notify.fmt_result(info["name"], symbol, m, "⚪ <b>Backtest inconclusive</b> (too few trades)")); return
        if not positive:
            for p in PHASES[2:]: st.phase_done(p, "skipped")
            _council_on_fail = bool(opts.get("council_review")) if ("council_review" in opts) else True
            st.finish("negative", "NEGATIVE", "Net of real spread the strategy does not make money." + (" Forwarded to the AI Council." if _council_on_fail else ""), summary)
            if _council_on_fail:
                _negative_flow(st, job, info, strat, summary, diag, m)
            else:
                notify.send_telegram(notify.fmt_result(info["name"], symbol, m, "📉 <b>Backtest NEGATIVE</b>"))
            return

        # ── Phases 2-4 (use _is_ctx so final holdout stays untouched when holdout_isolate=True) ──
        notify_progress = lambda ph: (lambda f, msg="": st.phase_progress(ph, f, msg))
        cancel(); st.phase_start("monte_carlo", "bootstrap · block bootstrap · missed fills · cost stress")
        mc = P.run_monte_carlo(res["trades"], notify_progress("monte_carlo"), cancel, risk=_is_ctx.base_cfg.risk_per_trade)
        st.phase_done("monte_carlo", mc["status"].lower(), checks=mc["checks"], metrics=mc.get("metrics", {}), reason=mc.get("reason"))
        cancel(); st.phase_start("wfo", "rolling in-sample optimisation → out-of-sample test")
        def _wfo_trial_cb(window, split, params, metrics, trades):
            store.record_trial(
                job_id=jid, lineage_id=job["lineage_id"], strategy_ref=job["strategy_ref"],
                code_hash=_code_hash, params=params, symbol=symbol, timeframe=tf_label,
                data_hash=_data_hash, window_key=f"wfo_{window}", split=split,
                is_sharpe=metrics.get("sharpe"), expectancy_r=metrics.get("expectancy_r"),
                trades=metrics.get("trades", 0), sharpe=metrics.get("sharpe"),
                returns=[float(t["r"]) for t in trades],
            )
        wf = P.run_wfo(
            _is_ctx, notify_progress("wfo"), cancel,
            trial_hook=_wfo_trial_cb,
            plateau_selection=bool(opts.get("wfo_plateau", False)),
        )
        st.phase_done("wfo", wf["status"].lower(), checks=wf["checks"], metrics=wf.get("metrics", {}), reason=wf.get("reason"), detail={"windows": wf.get("windows", [])})
        cancel(); st.phase_start("sensitivity", "nudging every parameter · plateau vs spike · regimes")
        se = P.run_sensitivity(_is_ctx, notify_progress("sensitivity"), cancel)
        # ── Sensitivity Heatmap (2-D grid over top 2 params) ──────────────
        heatmap = None
        try:
            heatmap = P.run_sensitivity_heatmap(_is_ctx, notify_progress("sensitivity"), cancel, steps=5)
        except Exception as _hex:
            log.warning("Sensitivity heatmap failed: %s", _hex)
            heatmap = {"ok": False, "error": str(_hex)}
        _all_lin_trials = store.get_lineage_trials(job["lineage_id"])
        _filtered_lin = [
            tr for tr in _all_lin_trials
            if (not tr.get("symbol") or tr.get("symbol") == symbol)
            and (not tr.get("timeframe") or tr.get("timeframe") == tf_label)
            and (bool(opts.get("include_wfo_in_dsr")) or tr.get("split") != "is")
        ]
        _mt_audit = P.run_multiple_testing_audit(_is_ctx, res["trades"], lineage_trials=_filtered_lin, code_hash=_code_hash)
        _price_path = None
        if opts.get("price_path_mc", True):
            try:
                _pp_n = max(5, min(100, int(opts.get("price_path_n", 20))))
                _price_path = P.run_price_path_mc(
                    _is_ctx, n_paths=_pp_n, block_bars=20, seed=101,
                    progress=notify_progress("sensitivity"), cancel=cancel, baseline_res=res,
                )
            except Exception as _ppx:
                log.warning("Price-path MC failed: %s", _ppx)
                _price_path = {"skipped": True, "reason": str(_ppx), "n_paths": 0}
        _scorecard = P.compute_robustness_scorecard(m, mc, wf, se, _mt_audit, price_path_res=_price_path)
        st.phase_done("sensitivity", se["status"].lower(), checks=se["checks"] + _mt_audit.get("checks", []),
                      metrics={**se.get("metrics", {}), "dsr": _mt_audit["dsr"], "pbo": _mt_audit["pbo"], "scorecard": _scorecard},
                      reason=se.get("reason"),
                      detail={"params": se.get("params", []), "regimes": se.get("regimes", []), "heatmap": heatmap,
                              "multiple_testing": _mt_audit, "price_path": _price_path, "scorecard": _scorecard})
        stat = {"monte_carlo": mc["status"], "wfo": wf["status"], "sensitivity": se["status"]}
        if _mt_audit.get("status") in ("FAIL", "INCONCLUSIVE"):
            stat["multiple_testing"] = _mt_audit["status"]
        _is_pass = all(stat.get(k) == "PASS" for k in ("monte_carlo", "wfo", "sensitivity")) and stat.get("multiple_testing") not in ("FAIL", "INCONCLUSIVE")
        if _holdout_isolate:
            if _holdout_bars is None:
                stat["holdout"] = "INCONCLUSIVE"
                st.snap["holdout"] = {"status": "INCONCLUSIVE", "reason": (_ho_plan or {}).get("reason") or "frozen holdout unavailable"}
            elif not _is_pass:
                stat["holdout"] = "NOT_EVALUATED"     # never spend the single look on a strategy that already failed in-sample
                st.snap["holdout"] = {"status": "NOT_EVALUATED", "reason": "in-sample phases did not all pass; holdout left untouched"}
            else:
                st.phase_progress("sensitivity", 1.0, "evaluating frozen holdout (single use)")
                _full_ctx = BacktestContext(
                    bars.iloc[:_ho_plan["ho_end_idx"]].reset_index(drop=True), symbol, strat, contract_size=ctx.contract_size,
                    deposit=_deposit, leverage=_leverage, commission_per_lot=_commission_lot, slippage_frac=_slippage_frac,
                    bar_minutes=bar_minutes, d1_mode=_d1_mode, aux_data=aux_data or None, meta=meta)
                _full_ctx.base_cfg = _full_ctx.config(**_swap_cost_kwargs(_fric), **_econ_over, **_run_over)
                _holdout_res = HO.run_holdout(_full_ctx, _ho_plan, job=job, code_hash=_code_hash, symbol=symbol, timeframe=tf_label)
                _holdout_audit = _holdout_res["audit"]
                stat["holdout"] = _holdout_res["status"]
                st.snap["holdout"] = {k: _holdout_res[k] for k in ("status", "checks", "metrics", "audit", "reason")}
                _ho_trades = _holdout_res.get("trades") or []
                if _holdout_res["status"] in ("PASS", "FAIL") and _ho_trades:
                    try:
                        _ho_nc_res = _full_ctx.run(
                            apply_costs=False, commission_px=0.0, slippage_frac=0.0,
                            ask_short_triggers=False, use_exit_spread=False, use_spread_max=False,
                            swap_long_per_day_r=0.0, swap_short_per_day_r=0.0,
                            start=_ho_plan["ho_start_idx"], end=_ho_plan["ho_end_idx"], exit_end=_ho_plan["ho_end_idx"],
                        )
                        _ho_trades_nc = _ho_nc_res.get("trades") or []
                    except Exception:
                        _ho_trades_nc = []
                    (jdir / "trades_oos.json").write_text(json.dumps(_ho_trades, default=str), encoding="utf-8")
                    if _ho_trades_nc:
                        (jdir / "trades_oos_nocost.json").write_text(json.dumps(_ho_trades_nc, default=str), encoding="utf-8")
                    st.snap["phases"]["backtest"]["detail"]["equity_timeline"] = build_equity_timeline(
                        res["trades"], _trades_nc or None,
                        oos_trades_cost=_ho_trades, oos_trades_nocost=_ho_trades_nc or None,
                        deposit=_deposit, risk=_is_ctx.base_cfg.risk_per_trade,
                        split_ts_ns=_split_ts_ns, oos_source="holdout",
                        oos_reason=_holdout_res.get("reason"), is_pct=_is_pct,
                    )
                if _holdout_audit and _holdout_audit.get("holdout_hash"):
                    provenance["holdout_hash"] = _holdout_audit["holdout_hash"]
                    store.update_job(jid, provenance=provenance)
                if _holdout_audit["tainted"]:
                    st.log(f"WARNING: holdout {_holdout_audit['holdout_hash']} already used by this lineage (peek #{_holdout_audit['eval_index']})", "warn")
            st.flush(True)
        else:
            stat["holdout"] = "HOLDOUT_SKIPPED"
            st.snap["holdout"] = {"status": "HOLDOUT_SKIPPED", "reason": "holdout_isolate=False; frozen holdout was not isolated or evaluated"}
            summary["deployable"] = False
            provenance["deployable"] = False
            store.update_job(jid, provenance=provenance)
            st.flush(True)
        failed = [k for k, v in stat.items() if v == "FAIL"]; inc = [k for k, v in stat.items() if v == "INCONCLUSIVE"]
        if not failed and not inc and stat.get("holdout") == "HOLDOUT_SKIPPED":
            verdict, text = "HOLDOUT_SKIPPED", "In-sample phases passed, but holdout_isolate=False skipped frozen holdout validation (not deployable)."
        elif not failed and not inc:
            verdict, text = "ROBUST", "All four phases passed. Candidate ready for review — live_ready stays gated until manually approved."
        elif failed: verdict, text = "FAILED_" + "+".join(x.upper() for x in failed), "Failed: " + ", ".join(failed)
        else: verdict, text = "INCONCLUSIVE", "Not enough data to judge: " + ", ".join(inc)
        summary.update(mc_p_neg=mc.get("metrics", {}).get("iid", {}).get("p_expectancy_le_0"),
                       wfe=wf.get("metrics", {}).get("wfe"),
                       wfo_param_stability=wf.get("metrics", {}).get("param_stability"),
                       sens_spikes=se.get("metrics", {}).get("class_counts", {}).get("SPIKE"),
                       sens_coverage=se.get("metrics", {}).get("coverage"),
                       dsr=(_mt_audit.get("dsr") or {}).get("dsr"),
                       pbo=(_mt_audit.get("pbo") or {}).get("pbo"),
                       robustness_score=_scorecard["total"],
                       robustness_grade=_scorecard["grade"],
                       perm_p_value=(mc.get("metrics", {}).get("permutation") or {}).get("p_value"),
                       cost_breakeven_mult=(mc.get("metrics", {}).get("cost_stress_curve") or {}).get("breakeven_cost_multiple"),
                       price_path_percentile=(_price_path or {}).get("real_percentile") if (_price_path and not _price_path.get("skipped")) else None,
                       holdout_tainted=bool(_holdout_audit and _holdout_audit.get("tainted")), holdout_status=stat.get("holdout"))
        st.finish("completed", verdict, text, summary)
        head = {"ROBUST": "✅ <b>Backtest ROBUST - all 4 phases passed</b>"}.get(verdict, "⚠️ <b>Backtest finished: " + notify.e(verdict) + "</b>")
        notify.send_telegram(notify.fmt_result(info["name"], symbol, m, head) + f"\nMC {mc['status']} · WFO {wf['status']} · Sens {se['status']}" +
                             ("\n<i>Sensitivity covered universal parameters only.</i>" if se.get("metrics", {}).get("coverage") == "universal_only" else ""))
        _council_on_fail = bool(opts.get("council_review")) if ("council_review" in opts) else S.COUNCIL_ON_PHASE_FAILURE
        if [k for k in failed if k != "holdout"] and _council_on_fail:   # never iterate on a holdout failure
            pf = {k: [c for c in r["checks"] if not c["ok"]] for k, r in (("monte_carlo", mc), ("wfo", wf), ("sensitivity", se)) if k in failed}
            _council_flow(st, job, info, strat, summary, {**diag, "phase_failures": pf}, m)
    except Cancelled:
        st.log("cancelled by user", "warn")
        for p in PHASES:
            if st.snap["phases"][p]["status"] in ("pending", "running"): st.phase_done(p, "skipped")
        st.finish("cancelled", "CANCELLED", "Cancelled by user")
    except StrategyNotBacktestable as ex:
        st.finish("failed", "NOT_BACKTESTABLE", str(ex), error=str(ex))
    except Exception as ex:
        log.exception("runner crashed")
        st.finish("failed", "ERROR", f"{type(ex).__name__}: {ex}", error=traceback.format_exc()[-1500:])
        notify.send_telegram(f"❌ <b>Backtest crashed</b>: {notify.e(type(ex).__name__)}: {notify.e(str(ex)[:200])}")
    finally:
        if (not os.environ.get("PYTEST_CURRENT_TEST")) and st.snap.get("status") in ("completed", "negative", "inconclusive"):
            try:
                from dashboard.supabase_pusher import get_pusher
                get_pusher().push_backtest_result(st.snap)
            except Exception:
                pass
        st.close()

def _negative_flow(st, job, info, strat, summary, diag, m):
    notify.send_telegram(notify.fmt_result(info["name"], job["symbol"], m, "📉 <b>Backtest NEGATIVE</b>") +
                         f"\nCosts took {summary['avg_cost_r']:.3f}R/trade of {summary['expectancy_gross_r']:+.3f}R gross.\n→ forwarding to AI Council.")
    _council_flow(st, job, info, strat, summary, diag, m, notified=True)

def _council_flow(st, job, info, strat, summary, diag, m, notified=False):
    jid = job["id"]
    if store.lineage_count(job["lineage_id"]) > S.COUNCIL_MAX_LINEAGE_ITER:
        st.snap["council"] = {"status": "lineage_exhausted"}; store.update_job(jid, council_status="lineage_exhausted"); st.flush(True)
        notify.send_telegram(f"🛑 {notify.e(info['name'])}: {S.COUNCIL_MAX_LINEAGE_ITER} council iterations already used on this strategy line. "
                             "Further tuning on the same data is curve-fitting; needs new data or a new idea."); return
    st.snap["council"] = {"status": "pending"}; store.update_job(jid, council_status="pending"); st.flush(True)
    out = notify.forward_to_council(job, summary, diag, strat=strat)
    council = {"status": out["status"], "endpoint": out.get("endpoint"), "error": out.get("error")}
    if out["status"] == "received":
        txt = notify.summarize_council(out["response"]); sugg = notify.extract_suggestions(out["response"])
        child = _child_candidate(job, strat, info, sugg, out["response"]) if sugg else None
        council.update(summary=txt, suggestions=sugg, child_candidate=child)
        tg_msg = notify.format_council_telegram(f"AI Council Backtest Review — {info['name']}", out["response"])
        if child:
            tg_msg += f"\n\nSaved unapproved candidate: <code>{notify.e(child)}</code>"
        notify.send_telegram(tg_msg)
    else:
        notify.send_telegram(f"🧠 Council review for {notify.e(info['name'])} is {notify.e(out['status'])}: {notify.e(out.get('error',''))}")
    (store.job_dir(jid) / "council_inbox.json").write_text(json.dumps({"job": jid, "payload": notify.council_payload(job, summary, diag, strat=strat), "result": out}, default=str, indent=1), encoding="utf-8")
    st.snap["council"] = council; store.update_job(jid, council_status=out["status"]); st.emit("council", **council); st.flush(True)

def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument("--job-id"); ap.add_argument("--run", action="store_true")
    ap.add_argument("--strategy"); ap.add_argument("--symbol"); ap.add_argument("--symbols"); ap.add_argument("--days", type=int, default=S.DEFAULT_DAYS)
    ap.add_argument("--cache-only", action="store_true"); ap.add_argument("--data-mode", default="ticks")
    ap.add_argument("--friction-profile", default=None)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    jid = a.job_id
    if a.run:
        syms = [s.strip() for s in a.symbols.split(",") if s.strip()] if a.symbols else None
        primary = (syms[0] if syms else a.symbol)
        strat, info = resolve(a.strategy, primary)
        disp_sym = ",".join(syms) if (syms and len(syms) >= 2) else (primary or info["symbol"])
        opts = {"cache_only": a.cache_only, "data_mode": a.data_mode}
        if syms and len(syms) >= 2:
            opts["symbols"] = syms
        if a.friction_profile:
            opts["friction_profile"] = a.friction_profile
        jid = store.create_job(a.strategy, disp_sym, a.days, opts, info["name"], info.get("lineage_id"))
        print("job:", jid)
    if not jid: ap.error("--job-id or --run required")
    run_job(jid); return 0

if __name__ == "__main__":
    sys.exit(main())
