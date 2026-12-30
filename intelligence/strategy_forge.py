"""
CRAVE 4-Agent Closed-Loop Strategy Forge
=========================================
Orchestrates 4 specialized AI & quantitative agents in a closed feedback loop
to transform plain-English trading ideas, PineScript, or external scripts into
verified, parameter-nudged, system-audited CRAVE strategies:

  1. RequirementArchitect : Parses input, detects gaps/ambiguities, adds missing
                            risk/regime/cooldown safeguards, emits structured plan.
  2. ModelResearcher      : Inspects existing CRAVE strategies, ML modules,
                            TradeAutopsy lessons, and live/cached market telemetry
                            (ATR, spread, cost drag) to select models & param priors.
  3. StrategyBuilder      : Generates CRAVE Strategy Python code, runs 3-layer
                            AST/Causality/Live-Parity checks, backtests on the
                            isolated IS slice (70% bars), and nudges parameters.
  4. SystemAuditor        : Runs deterministic system checks + LLM algorithmic audit
                            (regime coherence, cost drag, spam, deployability) and
                            feeds concrete fixes back into iteration k+1 if needed.

Holdout Discipline: StrategyBuilder & parameter nudging ONLY touch the first 70%
in-sample bars; the 30% holdout remains untouched for backtesting.pipeline.runner.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import math
import os
import re
import textwrap
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import requests

from intelligence.council_v2.agents import _safe_json
from intelligence.strategy_converter import (
    _normalize_timeframe,
    _timeframe_to_minutes,
    build_live_contract_snapshot,
    convert_strategy_to_crave,
    verify_generated_strategy,
)

log = logging.getLogger("crave.strategy_forge")


# ─────────────────────────────────────────────────────────────────────────────
# Deterministic Workspace & Telemetry Grounding (no look-ahead / IS only)
# ─────────────────────────────────────────────────────────────────────────────

def _gather_symbol_telemetry(symbol: str, timeframe: str, days: int = 165) -> dict:
    """Inspect real cached bars on ONLY the first 70% IS split (no holdout leakage)."""
    eff_tf = _normalize_timeframe(timeframe or "1h")
    bar_min = _timeframe_to_minutes(eff_tf)
    bars = None
    source = "none"

    try:
        from backtesting.pipeline import data_store as ds
        loaded, _, _ = ds.load_bars(symbol, days=days, bar_minutes=bar_min)
        if loaded is not None and len(loaded) >= 80:
            bars = loaded
            source = f"mt5_cache_{eff_tf}"
    except Exception:
        pass

    if (bars is None or len(bars) < 80) and symbol:
        try:
            pair = re.sub(r"[^A-Z0-9]", "", symbol.replace("=X", "").upper())
            root = Path(__file__).resolve().parent.parent / "data"
            for suffix in (f"{pair}_H1.parquet", f"{pair}_M15.parquet"):
                p = root / suffix
                if p.exists():
                    pdf = pd.read_parquet(p)
                    if len(pdf) >= 80:
                        if "time" not in pdf.columns:
                            pdf = pdf.reset_index().rename(columns={"index": "time", "Date": "time", "Datetime": "time"})
                        bars = pdf
                        source = f"parquet_{suffix}"
                        break
        except Exception:
            pass

    if bars is None or len(bars) < 80:
        return {
            "available": False,
            "symbol": symbol,
            "timeframe": eff_tf,
            "bar_minutes": bar_min,
            "data_source": "none",
            "bars_is": 0,
        }

    # Align IS slice strictly before the frozen holdout (freeze on first use) so
    # sliding `days` windows can never leak frozen holdout bars into Forge telemetry.
    is_end = max(60, int(len(bars) * 0.70))
    holdout_note = "fallback_70pct"
    try:
        from backtesting.pipeline import holdout as HO, settings as S, store
        embargo_bars = S.WFO.get("EMBARGO_BARS", 5) if isinstance(getattr(S, "WFO", None), dict) else 5
        ho_plan = HO.plan_split(symbol, eff_tf, bars, 70.0, embargo_bars, "forge_telemetry")
        if ho_plan and ho_plan.get("available"):
            is_end = int(ho_plan["is_end_idx"])
            holdout_note = "frozen_now" if ho_plan.get("frozen_now") else "frozen_reused"
        else:
            fr = store.get_frozen_holdout(symbol, eff_tf)
            if fr is not None and "time" in bars.columns:
                t_utc = pd.to_datetime(bars["time"], utc=True).reset_index(drop=True)
                hs = pd.Timestamp(fr["holdout_start"])
                strict_is_end = int(t_utc.searchsorted(hs, side="left"))
                if strict_is_end >= 60:
                    is_end = strict_is_end
                    holdout_note = "frozen_pre_holdout"
                else:
                    return {
                        "available": False,
                        "symbol": symbol,
                        "timeframe": eff_tf,
                        "bar_minutes": bar_min,
                        "data_source": source,
                        "bars_is": 0,
                        "holdout_status": holdout_note,
                        "reason": (ho_plan or {}).get("reason") or f"Loaded bars start inside/after frozen holdout ({hs.date()}).",
                    }
            elif ho_plan and ho_plan.get("reason"):
                return {
                    "available": False,
                    "symbol": symbol,
                    "timeframe": eff_tf,
                    "bar_minutes": bar_min,
                    "data_source": source,
                    "bars_is": 0,
                    "reason": ho_plan.get("reason"),
                }
    except Exception:
        pass

    is_df = bars.iloc[:is_end].reset_index(drop=True)
    hi = pd.to_numeric(is_df["high"], errors="coerce").to_numpy(dtype=float)
    lo = pd.to_numeric(is_df["low"], errors="coerce").to_numpy(dtype=float)
    cl = pd.to_numeric(is_df["close"], errors="coerce").to_numpy(dtype=float)
    sp = (
        pd.to_numeric(is_df["spread"], errors="coerce").to_numpy(dtype=float)
        if "spread" in is_df.columns
        else np.zeros(len(is_df), dtype=float)
    )

    prev_c = np.r_[cl[0], cl[:-1]]
    tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
    atr14 = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(dtype=float)

    med_px = float(np.nanmedian(cl)) if len(cl) else 0.0
    med_atr = float(np.nanmedian(atr14[20:])) if len(atr14) > 25 else float(np.nanmedian(atr14))
    nz_sp = sp[np.isfinite(sp) & (sp > 0)]
    med_sp = float(np.median(nz_sp)) if len(nz_sp) else 0.0
    try:
        from backtesting.pipeline import settings as S
        prof = S.get_friction_profile(symbol, "ecn")
    except Exception:
        prof = {"slippage_frac": 0.25, "commission_per_lot": 0.0}

    est_rt_cost = med_sp * (1.0 + 2.0 * float(prof.get("slippage_frac", 0.25)))
    atr_sp_ratio = round(med_atr / med_sp, 2) if med_sp > 0 else 999.0
    rec_min_sl = round(max(3.2 * med_atr, 6.0 * med_sp), 4) if med_px > 0 else 0.0

    t_first = str(pd.to_datetime(is_df["time"], utc=True).iloc[0].date()) if "time" in is_df.columns else "?"
    t_last = str(pd.to_datetime(is_df["time"], utc=True).iloc[-1].date()) if "time" in is_df.columns else "?"
    is_days = max(1.0, (pd.to_datetime(is_df["time"], utc=True).iloc[-1] - pd.to_datetime(is_df["time"], utc=True).iloc[0]).total_seconds() / 86400.0) if "time" in is_df.columns else 100.0

    return {
        "available": True,
        "symbol": symbol,
        "timeframe": eff_tf,
        "bar_minutes": bar_min,
        "data_source": source,
        "bars_total": int(len(bars)),
        "bars_is": int(len(is_df)),
        "is_days": round(is_days, 1),
        "is_range": f"{t_first} -> {t_last}",
        "median_price": round(med_px, 4),
        "median_atr14": round(med_atr, 4),
        "median_atr_pct": round((med_atr / med_px * 100.0) if med_px > 0 else 0.0, 4),
        "median_spread": round(med_sp, 4),
        "atr_spread_ratio": atr_sp_ratio,
        "est_ecn_cost_px": round(est_rt_cost, 4),
        "rec_min_sl_pct": round((rec_min_sl / med_px * 100.0) if med_px > 0 else 0.35, 3),
        "is_df": is_df,
    }


def _gather_workspace_context(symbol: str, market: str) -> dict:
    """Collect registered strategies, past backtest diagnoses, ML capabilities, and lessons."""
    strategies_summary = []
    try:
        from core.strategy_registry import list_strategies
        for s in list_strategies()[:12]:
            strategies_summary.append({
                "id": s.get("id"),
                "name": s.get("name"),
                "timeframe": s.get("timeframe"),
                "market": s.get("market"),
                "instruments": s.get("instruments"),
                "status": s.get("status"),
            })
    except Exception:
        pass

    recent_jobs = []
    try:
        from backtesting.pipeline import store as bt_store
        for j in bt_store.list_jobs(10):
            sm = j.get("summary") or {}
            if symbol.lower() in str(j.get("symbol", "")).lower() or len(recent_jobs) < 4:
                recent_jobs.append({
                    "strategy": j.get("strategy_name"),
                    "symbol": j.get("symbol"),
                    "verdict": j.get("verdict") or j.get("status"),
                    "trades": sm.get("trades"),
                    "pf": sm.get("profit_factor"),
                    "expectancy_r": sm.get("expectancy_r"),
                    "avg_cost_r": sm.get("avg_cost_r"),
                })
    except Exception:
        pass

    lessons = []
    try:
        lp = Path(__file__).resolve().parent.parent / "State" / "lessons.json"
        if lp.exists():
            raw_l = json.loads(lp.read_text(encoding="utf-8"))
            if isinstance(raw_l, list):
                lessons = [str(x.get("lesson") or x)[:140] for x in raw_l[-6:]]
    except Exception:
        pass

    return {
        "existing_strategies": strategies_summary[:8],
        "recent_backtest_runs": recent_jobs[:6],
        "autopsy_lessons": lessons,
        "available_ml_modules": [
            "ml.meta_labeler (Purged K-Fold bet-sizing filter)",
            "ml.regime_classifier (Volatility/Trend regime classification)",
            "backtesting.pipeline.strategies.wilder_atr",
            "backtesting.pipeline.strategies_sweep.LiquiditySweepStrategy (causal reference)",
        ],
    }


_INST_ALIAS = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDCAD": "USDCAD=X",
    "USDJPY": "USDJPY=X",
    "XAUUSD": "XAUUSD=X",
    "GOLD": "XAUUSD=X",
    "XAGUSD": "XAGUSD=X",
    "SILVER": "XAGUSD=X",
    "BTCUSD": "BTC-USD",
    "BTCUSDT": "BTC-USD",
    "BTC": "BTC-USD",
    "ETHUSD": "ETH-USD",
    "ETHUSDT": "ETH-USD",
    "ETH": "ETH-USD",
}


def _normalize_forge_instruments(raw_inst: Optional[list], market: str) -> list[str]:
    cleaned = []
    for item in (raw_inst or []):
        tok = str(item or "").strip()
        if not tok or tok.lower() in ("auto", "any", "none", "unknown"):
            continue
        up = tok.upper().replace("/", "")
        cleaned.append(_INST_ALIAS.get(up, tok))
    if cleaned:
        return cleaned
    try:
        from backtesting.pipeline.instrument_resolver import resolve_instruments
        resolved = resolve_instruments(market or "auto", [])
        if resolved:
            return list(resolved)
    except Exception:
        pass
    return ["EURUSD=X"]


def _fetch_online_quant_research(topic: str, archetype: str, symbol: str, timeout_s: float = 8.0) -> dict:
    """Best-effort live research via configured TAVILY_API_KEY + arXiv Atom API."""
    sources: List[dict] = []
    errors: List[str] = []
    q_clean = re.sub(r"\s+", " ", f"{archetype} {topic[:120]}").strip()

    # 1. Tavily domain-focused quantitative & TradingView strategy search
    tav_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if tav_key:
        try:
            resp = requests.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": tav_key,
                    "query": f"{q_clean} systematic trading strategy rules parameters",
                    "search_depth": "basic",
                    "include_domains": ["arxiv.org", "quantpedia.com", "papers.ssrn.com", "tradingview.com", "github.com"],
                    "max_results": 4,
                },
                timeout=timeout_s,
            )
            if resp.status_code == 200:
                for row in (resp.json().get("results") or [])[:4]:
                    sources.append({
                        "source_type": "tavily",
                        "title": str(row.get("title") or "")[:140],
                        "url": str(row.get("url") or ""),
                        "snippet": str(row.get("content") or "")[:280],
                    })
            else:
                errors.append(f"tavily_http_{resp.status_code}")
        except Exception as exc:
            errors.append(f"tavily_{type(exc).__name__}")

    # 2. Free arXiv quantitative finance Atom search (q-fin)
    try:
        arx_q = re.sub(r"[^A-Za-z0-9 ]+", " ", f"{archetype} algorithmic trading {symbol.replace('=X', '')}").strip()
        r_arx = requests.get(
            "https://export.arxiv.org/api/query",
            params={"search_query": f"cat:q-fin.* AND ({arx_q[:80]})", "start": 0, "max_results": 3},
            timeout=timeout_s,
        )
        if r_arx.status_code == 200 and "<entry>" in r_arx.text:
            root = ET.fromstring(r_arx.text)
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            for entry in root.findall("atom:entry", ns)[:3]:
                title = (entry.findtext("atom:title", "", ns) or "").strip().replace("\n", " ")
                link = (entry.findtext("atom:id", "", ns) or "").strip()
                summ = (entry.findtext("atom:summary", "", ns) or "").strip().replace("\n", " ")
                if title:
                    sources.append({
                        "source_type": "arxiv",
                        "title": title[:140],
                        "url": link,
                        "snippet": summ[:280],
                    })
    except Exception as exc:
        errors.append(f"arxiv_{type(exc).__name__}")

    return {
        "ran": True,
        "tavily_configured": bool(tav_key),
        "sources": sources[:6],
        "errors": errors,
    }


def _apply_nudged_defaults_to_code(code: str, best_params: dict) -> str:
    """Update ParamSpec(..., default=...) values inside generated code cleanly."""
    out = code
    for pname, new_val in (best_params or {}).items():
        pat = re.compile(
            rf'(ParamSpec\(\s*["\']{re.escape(str(pname))}["\']\s*,\s*)([-+]?\d+(?:\.\d+)?)(\s*,)'
        )
        rep_val = int(new_val) if isinstance(new_val, int) or (isinstance(new_val, float) and new_val.is_integer() and "." not in str(new_val)) else round(float(new_val), 6)
        out = pat.sub(rf"\g<1>{rep_val}\g<3>", out, count=1)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Agent 1: RequirementArchitect
# ─────────────────────────────────────────────────────────────────────────────

def _run_requirement_architect(
    source_text: str,
    meta: dict,
    llm_call: Optional[Callable[[str, str], str]] = None,
) -> dict:
    sys_prompt = textwrap.dedent("""
    You are the RequirementArchitect (Agent 1) in CRAVE's Strategy Forge.
    Analyze the user's strategy idea / PineScript / code snippet:
    1. Clarify ambiguous trading rules and resolve asset/timeframe/direction logic.
    2. Identify MISSING quantitative safeguards (protective stop-loss, TP/exit, max_hold_bars,
       anti-spam bar cooldown, regime filter alignment, price-invariant volatility/spread ratio).
       CRITICAL RULE: Express ALL spread/ATR/volatility guards in scale-invariant PERCENTAGES or multiples of df['spread'] / ATR (NEVER hardcode dollar amounts like 40.0!), so the strategy passes verification on both synthetic (price=100) and real (price=80000) OHLCV!
    3. Propose helpful quantitative additions that strengthen edge robustness without bloat.
    4. Output a concrete architectural plan for ModelResearcher and StrategyBuilder.

    Reply ONLY with valid JSON:
    {
      "strategy_name": "...",
      "archetype": "trend_following|mean_reversion|breakout|liquidity_sweep|volatility_squeeze|hybrid",
      "timeframe": "5m|15m|30m|1h|4h|1d",
      "market": "auto|forex|gold|crypto|india|us_stocks",
      "instruments": ["..."],
      "missing_detected": ["..."],
      "added_safeguards": ["..."],
      "clarification_notes": ["..."],
      "plan": {
        "entry_long": "...",
        "entry_short": "...",
        "regime_filter": "...",
        "exit_and_risk": "...",
        "cooldown_and_frequency": "..."
      }
    }
    """).strip()

    try:
        from core.set_parser import compact_strategy_source
        arch_src = compact_strategy_source(source_text, source_kind=str(meta.get("source_kind") or "auto"), max_chars=24000)
    except Exception:
        arch_src = source_text[:24000]

    is_exact_port = str(meta.get("source_kind") or "").lower() in ("mql5", "mq5", "mt5", "pinescript", "pine", "python") or bool(
        re.search(r"\b(OnTick|OnInit|strategy\s*\(|class\s+\w+\s*\(\s*Strategy\s*\))\b", source_text)
    )
    if is_exact_port:
        sys_prompt = textwrap.dedent("""
        You are the RequirementArchitect (Agent 1) in CRAVE's Strategy Forge performing a FAITHFUL CODE PORT.
        The user supplied concrete executable source code (.mq5 / .pine / .py).
        STRICT RULES:
        1. Document the source's EXACT entry trigger, stop-loss calc mode/value, take-profit calc mode/value (or NONE), time-close exit, daily limits (MaxBuy/MaxSell/MaxTrades), timezone basis, and ALL trading input parameters.
        2. Do NOT invent or add ANY unrequested filter (NO ADX filter, NO EMA filter, NO RSI filter, NO min-range % floor like 0.35%, NO cooldown, NO ATR stop replacement, NO max_hold_bars cap if the source uses time-close).
        3. Put `added_safeguards: []` unless a safeguard literally exists in the source code.

        Reply ONLY with valid JSON:
        {
          "strategy_name": "...",
          "archetype": "trend_following|mean_reversion|breakout|liquidity_sweep|volatility_squeeze|hybrid",
          "timeframe": "5m|15m|30m|1h|4h|1d",
          "market": "auto|forex|gold|crypto|india|us_stocks",
          "instruments": ["..."],
          "missing_detected": [],
          "added_safeguards": [],
          "clarification_notes": ["..."],
          "plan": {
            "entry_long": "...",
            "entry_short": "...",
            "regime_filter": "None (exact source rules only)",
            "exit_and_risk": "...",
            "cooldown_and_frequency": "..."
          }
        }
        """).strip()
    port_note = (
        "\nIMPORTANT (FAITHFUL PORT): Do NOT add ADX/EMA/min-range%/cooldown/ATR-stop rules not present in the source code."
        if is_exact_port else ""
    )

    user_prompt = textwrap.dedent(f"""
    UI Metadata Hints:
    - Name: {meta.get('name') or 'Auto'}
    - Source Kind: {meta.get('source_kind') or 'auto'}
    - Timeframe: {meta.get('timeframe') or '1h'}
    - Market: {meta.get('market') or 'auto'}
    - Instruments: {meta.get('instruments') or 'auto'}{port_note}

    USER INPUT:
    ---
    {arch_src}
    ---
    """).strip()

    if llm_call is not None:
        raw = llm_call(sys_prompt, user_prompt)
        prov = "custom"
    else:
        from intelligence.llm_router import get_llm_router
        raw, prov, _ = get_llm_router().chat(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            max_tokens=2400,
            prefer="groq",
        )
    parsed = _safe_json(raw)
    if not parsed:
        parsed = {
            "strategy_name": meta.get("name") or "CRAVE Forged Strategy",
            "archetype": "breakout" if is_exact_port else "hybrid",
            "timeframe": _normalize_timeframe(meta.get("timeframe") or "1h"),
            "market": meta.get("market") or "auto",
            "instruments": list(meta.get("instruments") or []),
            "missing_detected": [] if is_exact_port else ["Structured LLM parsing fallback used"],
            "added_safeguards": [] if is_exact_port else ["ATR risk_dist floor", "max_hold_bars timeout", "regime guard"],
            "clarification_notes": ["Fallback plan preserving exact source rules."] if is_exact_port else ["Fallback plan derived directly from user input and UI defaults."],
            "plan": {
                "entry_long": source_text[:300],
                "entry_short": "Symmetric opposite rule",
                "regime_filter": "None (exact source rules only)" if is_exact_port else "Causal ADX/volatility alignment",
                "exit_and_risk": "Exact source StopCalcMode/TargetCalcMode and time-based close" if is_exact_port else "ATR-scaled SL/TP with bar timeout",
                "cooldown_and_frequency": "Exact source MaxBuy/MaxSell/MaxTrades daily caps" if is_exact_port else "Signal spacing guard against overtrading",
            },
        }
    parsed["provider"] = prov
    return parsed


# ─────────────────────────────────────────────────────────────────────────────
# Agent 2: ModelResearcher
# ─────────────────────────────────────────────────────────────────────────────

def _run_model_researcher(
    source_text: str,
    arch_plan: dict,
    telemetry: dict,
    workspace_ctx: dict,
    online_findings: Optional[dict] = None,
    llm_call: Optional[Callable[[str, str], str]] = None,
) -> dict:
    sys_prompt = textwrap.dedent("""
    You are the ModelResearcher (Agent 2) in CRAVE's Strategy Forge.
    Given Agent 1's architectural plan, real cached market telemetry (ATR, spread, ECN cost),
    existing CRAVE strategies, past failed backtest diagnostics, optional online papers/strategy snippets, and ML helpers:
    1. Select the strongest causal indicator/execution model compatible with the target asset & timeframe.
    2. CRITICAL COHERENCE CHECK:
       - Mean-reversion fades MUST avoid strong trends (e.g. ADX <= max_adx, NOT ADX >= threshold!).
       - Breakout/trend strategies MUST require trend/expansion confirmation (e.g. ADX >= min_adx or EMA slope).
       - Always avoid triggering back-to-back trades on every single bar (use crossing / cooldown logic).
       - Ensure minimum risk_dist clears real spread drag using scale-invariant percentage ratios (`rec_min_sl_pct * 0.01 * close`, e.g. `max(2.5 * atr, 0.0035 * close)`) or multiples of `df['spread']` — NEVER hardcode dollar constants like `40.0` or `350.0`!
       - Keep entry conditions reachable so synthetic unit-test bars (`close=100, ATR~0.25, spread=0.02`) still trigger signals (`atr/close >= 0.0008`, `range >= 1.2 * spread`).
       - For PDH/PDL, Equal H/L, or VWAP, require forward-loop incremental accumulation (NEVER unguarded df.resample('1D') or raw full-array cumsum).
    3. Define clean ParamSpec ranges suited to sensitivity/WFO nudging.

    Reply ONLY with valid JSON:
    {
      "selected_model": "...",
      "reusable_crave_components": ["..."],
      "regime_coherence_rule": "...",
      "cost_and_spacing_rule": "...",
      "recommended_params": [
        {"name": "...", "default": 14, "lo": 5, "hi": 30, "step": 1, "kind": "int", "rationale": "..."}
      ],
      "research_notes": ["..."]
    }
    """).strip()

    compact_tel = {k: v for k, v in telemetry.items() if k != "is_df"}
    online_block = (
        f"\n    ONLINE PAPERS & STRATEGY SOURCES:\n    {json.dumps((online_findings or {}).get('sources') or [], indent=2)[:2200]}\n"
        if (online_findings or {}).get("sources")
        else ""
    )
    try:
        from core.set_parser import compact_strategy_source
        res_src = compact_strategy_source(source_text, source_kind="auto", max_chars=12000)
    except Exception:
        res_src = source_text[:12000]
    user_prompt = textwrap.dedent(f"""
    ARCHITECT PLAN:
    {json.dumps(arch_plan, indent=2)[:2800]}

    REAL IS MARKET TELEMETRY (first 70% only):
    {json.dumps(compact_tel, indent=2)}

    WORKSPACE & HISTORICAL RUNS:
    {json.dumps(workspace_ctx, indent=2)[:2200]}
    {online_block}
    ORIGINAL IDEA SNIPPET (compacted):
    {res_src}
    """).strip()

    if llm_call is not None:
        raw = llm_call(sys_prompt, user_prompt)
        prov = "custom"
    else:
        from intelligence.llm_router import get_llm_router
        raw, prov, _ = get_llm_router().chat(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            max_tokens=2400,
            prefer="groq",
        )
    parsed = _safe_json(raw)
    if not parsed:
        parsed = {
            "selected_model": f"{arch_plan.get('archetype', 'hybrid')} with causal Wilder ATR & regime guard",
            "reusable_crave_components": ["wilder_atr", "BacktestContext agnostic gate policy"],
            "regime_coherence_rule": "Align ADX polarity strictly with mean-reversion (ADX <= cap) vs trend (ADX >= floor)",
            "cost_and_spacing_rule": f"Keep stop distance >= {telemetry.get('rec_min_sl_pct', 0.4)}% of price and enforce signal spacing",
            "recommended_params": [],
            "research_notes": ["Used telemetry priors directly."],
        }
    parsed["online_sources"] = list((online_findings or {}).get("sources") or [])
    parsed["online_research_ran"] = bool((online_findings or {}).get("ran"))
    parsed["provider"] = prov
    return parsed


# ─────────────────────────────────────────────────────────────────────────────
# Agent 3 Helper: Real-Data IS Evaluation + Coordinate Parameter Nudging
# ─────────────────────────────────────────────────────────────────────────────

def _record_forge_trial(
    *,
    lineage_id: str,
    job_id: str,
    code_hash: str,
    params: dict,
    symbol: str,
    timeframe: str,
    data_hash: str,
    window_key: str,
    sm: dict,
    trades: list,
) -> bool:
    """Persist Forge IS/nudge evaluation into cumulative trial registry for honest DSR."""
    if not lineage_id:
        return False
    try:
        from backtesting.pipeline import store
        store.record_trial(
            job_id=job_id,
            lineage_id=lineage_id,
            strategy_ref=f"forge:{lineage_id}",
            code_hash=code_hash,
            params=dict(params or {}),
            symbol=symbol,
            timeframe=timeframe,
            data_hash=data_hash,
            window_key=window_key,
            split="is",
            is_sharpe=sm.get("sharpe"),
            expectancy_r=sm.get("expectancy_r"),
            trades=int(sm.get("trades") or 0),
            sharpe=sm.get("sharpe"),
            returns=[float(t.get("r", 0.0)) for t in (trades or [])],
        )
        return True
    except Exception as exc:
        log.debug("[StrategyForge] trial registry log skipped: %s", exc)
        return False


def _evaluate_and_nudge_on_is(
    code: str,
    class_name: str,
    symbol: str,
    telemetry: dict,
    *,
    lineage_id: str = "",
    iteration: int = 1,
) -> dict:
    """
    Instantiate verified strategy inside the isolated subprocess sandbox, run real-data
    causality_check + full IS BacktestContext (strictly pre-holdout), nudge top ParamSpec
    tunables (+/- 1 step), and log every evaluated candidate to the DSR trial registry.
    """
    is_df = telemetry.get("is_df")
    if is_df is None or len(is_df) < 80:
        return {"ran": False, "reason": telemetry.get("reason") or f"No cached bars for {symbol}; verified on synthetic data only."}

    from backtesting.pipeline import data_store as _ds, engine, runner as _runner, settings as S, strategies as strat_mod, store as _store

    strat, _meta = strat_mod.build_sandboxed_strategy_from_source(
        code,
        symbol=symbol,
        filename=f"<forge:{class_name}>",
        fallback_key=class_name or "forge_strategy",
        persistent=True,
    )

    eff_tf = str(telemetry.get("timeframe") or "1h")
    bar_min = int(telemetry.get("bar_minutes") or 60)
    prof = S.get_friction_profile(symbol, "ecn")
    swap_kw = _runner._swap_cost_kwargs(prof)
    code_hash = hashlib.sha256(code.encode("utf-8", errors="replace")).hexdigest()[:16]
    try:
        data_hash = _ds.dataset_hash(is_df)
    except Exception:
        data_hash = _store._hash_obj([len(is_df), str(is_df["time"].iloc[0]) if "time" in is_df.columns else ""])
    forge_job_id = f"{lineage_id or 'forge'}_i{int(iteration)}"
    meta_sym = {}
    try:
        meta_sym = _ds.load_meta(symbol) or {}
    except Exception:
        pass
    csz = meta_sym.get("contract_size")
    if not csz or float(csz) <= 0:
        su = str(symbol or "").upper()
        if any(k in su for k in ("BTC", "ETH", "SOL", "-USD", "USDT")):
            csz = 1.0
        elif any(k in su for k in ("XAU", "XAG", "GOLD", "SILVER")):
            csz = 100.0
        elif "=X" in su or len(su.replace("/", "")) == 6:
            csz = 100000.0
        else:
            csz = 1.0

    # 1. Load declared AUX_SYMBOLS & AUX_TIMEFRAMES strictly up to IS cutoff (no holdout leakage)
    def _load_parquet_fallback(sym_name: str, target_bm: int):
        pair = re.sub(r"[^A-Z0-9]", "", str(sym_name or "").replace("=X", "").upper())
        data_root = Path(__file__).resolve().parent.parent / "data"
        suf_map = {60: (f"{pair}_H1.parquet",), 15: (f"{pair}_M15.parquet",)}
        for suffix in suf_map.get(int(target_bm), (f"{pair}_H1.parquet", f"{pair}_M15.parquet")):
            p = data_root / suffix
            if p.exists():
                try:
                    pdf = pd.read_parquet(p)
                    if len(pdf) >= 20:
                        if "time" not in pdf.columns:
                            pdf = pdf.reset_index().rename(columns={"index": "time", "Date": "time", "Datetime": "time"})
                        return pdf
                except Exception:
                    pass
        return None

    aux_data = {}
    is_end_ts = pd.to_datetime(is_df["time"], utc=True).iloc[-1] if ("time" in is_df.columns and len(is_df)) else None
    primary_close_cut = (is_end_ts + pd.Timedelta(minutes=bar_min)) if is_end_ts is not None else None
    for asym in (getattr(strat, "AUX_SYMBOLS", ()) or ()):
        if not asym or asym == symbol:
            continue
        try:
            abars, _, _ = _ds.load_bars(asym, days=165, bar_minutes=bar_min)
            if abars is None or abars.empty:
                abars = _load_parquet_fallback(asym, bar_min)
            if abars is not None and not abars.empty:
                if is_end_ts is not None and "time" in abars.columns:
                    abars = abars[pd.to_datetime(abars["time"], utc=True) <= is_end_ts].reset_index(drop=True)
                aux_data[asym] = abars
        except Exception:
            pass
    for raw_tf in (getattr(strat, "AUX_TIMEFRAMES", ()) or ()):
        atf = strat_mod._norm_tf(raw_tf, str(raw_tf or "").strip().lower())
        abm = S.BAR_MINUTES_MAP.get(atf)
        if not abm or abm == bar_min:
            continue
        try:
            atf_bars, _, _ = _ds.load_bars(symbol, days=165, bar_minutes=abm)
            if (atf_bars is None or atf_bars.empty) and abm > bar_min:
                atf_bars = _ds._resample_ohlcv(is_df, abm, d1_mode=S.D1_ROLLOVER_MODE)
            elif atf_bars is None or atf_bars.empty:
                atf_bars = _load_parquet_fallback(symbol, abm)
            if atf_bars is not None and not atf_bars.empty:
                if primary_close_cut is not None and "time" in atf_bars.columns:
                    t_sub = pd.to_datetime(atf_bars["time"], utc=True)
                    atf_bars = atf_bars[(t_sub + pd.Timedelta(minutes=int(abm))) <= primary_close_cut].reset_index(drop=True)
                aux_data[f"__tf__:{atf}"] = atf_bars
        except Exception:
            pass
    eff_aux = aux_data or None

    # 2. Non-vacuous causality check on trailing IS slice (capped at 4500 bars for speed)
    causality_df = is_df.tail(min(len(is_df), 4500)).reset_index(drop=True)
    cz = strat_mod.causality_check(strat, causality_df, n_samples=6, bar_minutes=bar_min, aux_data=eff_aux)

    # 3. Baseline IS Backtest under ECN friction (with positive-as-cost swap sign)
    t0 = time.time()
    ctx = engine.BacktestContext(
        is_df,
        symbol,
        strat,
        contract_size=float(csz),
        commission_per_lot=prof.get("commission_per_lot", 0.0),
        slippage_frac=prof.get("slippage_frac", 0.25),
        bar_minutes=bar_min,
        aux_data=eff_aux,
    )
    res_base = ctx.run(**swap_kw)
    sm_base = engine.summarize(res_base["trades"], ctx=ctx)
    trials_logged = int(_record_forge_trial(
        lineage_id=lineage_id, job_id=forge_job_id, code_hash=code_hash,
        params=dict(strat.params), symbol=symbol, timeframe=eff_tf,
        data_hash=data_hash, window_key=f"forge_i{int(iteration)}_base",
        sm=sm_base, trades=res_base.get("trades") or [],
    ))

    def _score_summary(sm: dict) -> float:
        tr_n = int(sm.get("trades") or 0)
        if tr_n < 8:
            return -99.0 + tr_n
        is_days = max(1.0, float(telemetry.get("is_days") or 100.0))
        trades_per_day = tr_n / is_days
        spam_pen = max(0.0, trades_per_day - 8.0) * 0.25
        exp_r = float(sm.get("expectancy_r") or 0.0)
        pf = float(sm.get("profit_factor") or 0.0)
        dd = float(sm.get("max_dd_pct") or 0.0)
        return round(exp_r * 10.0 + (pf - 1.0) * 2.0 - max(0.0, dd - 30.0) * 0.03 - spam_pen, 4)

    base_score = _score_summary(sm_base)
    base_metrics = {
        "trades": int(sm_base.get("trades") or 0),
        "win_rate": round(float(sm_base.get("win_rate") or 0.0), 2),
        "profit_factor": round(float(sm_base.get("profit_factor") or 0.0), 3),
        "expectancy_r": round(float(sm_base.get("expectancy_r") or 0.0), 4),
        "expectancy_gross_r": round(float(sm_base.get("expectancy_gross_r") or 0.0), 4),
        "avg_cost_r": round(float(sm_base.get("avg_cost_r") or 0.0), 4),
        "return_pct": round(float(sm_base.get("return_pct") or 0.0), 2),
        "max_dd_pct": round(float(sm_base.get("max_dd_pct") or 0.0), 2),
        "sharpe": round(float(sm_base.get("sharpe") or 0.0), 2),
        "skipped": res_base.get("skipped") or {},
        "score": base_score,
    }

    # 3. Coordinate parameter nudging (+/- 1 step across up to 3 core PARAMS on IS slice)
    nudge_trials = []
    best_params = dict(strat.params)
    best_metrics = dict(base_metrics)
    best_score = base_score

    specs = list(getattr(strat, "PARAMS", ()) or ())
    for spec in specs[:4]:
        for k in (-1, 1):
            cand_val = spec.at(strat.params[spec.name], k)
            if cand_val == strat.params[spec.name]:
                continue
            trial_p = {**strat.params, spec.name: cand_val}
            try:
                res_t = ctx.run(params=trial_p, **swap_kw)
                sm_t = engine.summarize(res_t["trades"], ctx=ctx)
                trials_logged += int(_record_forge_trial(
                    lineage_id=lineage_id, job_id=forge_job_id, code_hash=code_hash,
                    params=trial_p, symbol=symbol, timeframe=eff_tf,
                    data_hash=data_hash, window_key=f"forge_i{int(iteration)}_nudge_{spec.name}_{k:+d}",
                    sm=sm_t, trades=res_t.get("trades") or [],
                ))
                sc_t = _score_summary(sm_t)
                row = {
                    "param": spec.name,
                    "delta": f"{k:+d} step ({cand_val})",
                    "value": cand_val,
                    "trades": int(sm_t.get("trades") or 0),
                    "win_rate": round(float(sm_t.get("win_rate") or 0.0), 2),
                    "profit_factor": round(float(sm_t.get("profit_factor") or 0.0), 3),
                    "expectancy_r": round(float(sm_t.get("expectancy_r") or 0.0), 4),
                    "max_dd_pct": round(float(sm_t.get("max_dd_pct") or 0.0), 2),
                    "score": sc_t,
                }
                nudge_trials.append(row)
                if sc_t > best_score:
                    best_score = sc_t
                    best_params = trial_p
                    best_metrics = {
                        **base_metrics,
                        **{kk: row[kk] for kk in ("trades", "win_rate", "profit_factor", "expectancy_r", "max_dd_pct", "score")},
                        "expectancy_gross_r": round(float(sm_t.get("expectancy_gross_r") or 0.0), 4),
                        "avg_cost_r": round(float(sm_t.get("avg_cost_r") or 0.0), 4),
                        "return_pct": round(float(sm_t.get("return_pct") or 0.0), 2),
                        "sharpe": round(float(sm_t.get("sharpe") or 0.0), 2),
                    }
            except Exception:
                continue

    return {
        "ran": True,
        "symbol": symbol,
        "lineage_id": lineage_id,
        "forge_trials_logged": trials_logged,
        "is_days": telemetry.get("is_days"),
        "is_range": telemetry.get("is_range"),
        "real_causality": cz,
        "baseline_params": dict(strat.params),
        "baseline_metrics": base_metrics,
        "nudge_trials": nudge_trials,
        "best_params": best_params,
        "best_metrics": best_metrics,
        "improved_by_nudge": bool(best_score > base_score),
        "runtime_s": round(time.time() - t0, 2),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Agent 4: SystemAuditor
# ─────────────────────────────────────────────────────────────────────────────

def _run_system_auditor(
    code: str,
    ver: dict,
    is_eval: dict,
    arch_plan: dict,
    research: dict,
    telemetry: dict,
    llm_call: Optional[Callable[[str, str], str]] = None,
) -> dict:
    """Deterministic system & algorithmic checks + LLM qualitative review."""
    checks = []
    blockers = []
    warnings = []
    score = 0

    ast_ok = bool((ver.get("validation") or {}).get("ok"))
    checks.append({"name": "AST Sandbox Gate", "ok": ast_ok, "detail": "Clean" if ast_ok else ver.get("error", "")})
    if ast_ok:
        score += 20
    else:
        blockers.append("Failed AST security/structure gate")

    parity_ok = bool(ver.get("live_parity"))
    checks.append({"name": "Live Execution Parity", "ok": parity_ok, "detail": "Parity verified" if parity_ok else ", ".join(ver.get("unsupported_live_features") or [])})
    if parity_ok:
        score += 15
    else:
        warnings.append("Uses backtest-only execution features")

    cz = is_eval.get("real_causality") or ver.get("causality") or {}
    cz_ok = bool(cz.get("ok"))
    cz_vac = bool(cz.get("vacuous", False))
    mism = int(cz.get("mismatches") or 0)
    if mism > 0:
        cz_detail = f"FAIL: {mism} look-ahead mismatches across {cz.get('signal_bars_tested', 0)} bars"
        blockers.append("Look-ahead leak detected")
    elif not cz:
        cz_detail = "Not tested (0 signals generated — remove unreachable filter or hardcoded USD threshold)"
        blockers.append("Generated 0 signals during verification")
    else:
        cz_detail = f"{cz.get('signal_bars_tested', 0)} active bars tested, 0 leaks" + (" (vacuous)" if cz_vac else "")
        score += 10 if cz_vac else 20
        if cz_vac:
            warnings.append("Causality check had 0 active signal bars in probe slice")
    checks.append({
        "name": "Causality (Zero Look-Ahead)",
        "ok": cz_ok and mism == 0 and (not cz_vac or not is_eval.get("ran")),
        "detail": cz_detail,
    })

    bm = is_eval.get("best_metrics") or {}
    if is_eval.get("ran"):
        tr_n = int(bm.get("trades") or 0)
        is_days = max(1.0, float(is_eval.get("is_days") or 100.0))
        tpd = tr_n / is_days
        freq_ok = (15 <= tr_n) and (tpd <= 8.0)
        checks.append({
            "name": "Trade Frequency & Cadence",
            "ok": freq_ok,
            "detail": f"{tr_n} IS trades ({tpd:.2f}/day over {is_days:.0f}d)",
        })
        if freq_ok:
            score += 15
        elif tr_n < 15:
            blockers.append(f"Too few IS trades ({tr_n} < 15) — signals are over-filtered")
        else:
            blockers.append(f"Excessive trade spam ({tr_n} trades, {tpd:.1f}/day) — missing cooldown/filters")

        cost_r = float(bm.get("avg_cost_r") or 0.0)
        cost_ok = cost_r <= 0.20
        checks.append({"name": "ECN Friction Drag", "ok": cost_ok, "detail": f"avg_cost_r={cost_r:.4f} (<=0.20 target)"})
        if cost_ok:
            score += 10
        else:
            warnings.append(f"High spread/cost drag ({cost_r:.3f}R/trade) — widen risk_dist vs spread")

        pf = float(bm.get("profit_factor") or 0.0)
        exp_r = float(bm.get("expectancy_r") or 0.0)
        edge_ok = pf >= 1.02 and exp_r > 0.0
        checks.append({"name": "IS ECN Expectancy", "ok": edge_ok, "detail": f"PF={pf:.3f}, netR={exp_r:+.4f}, DD={bm.get('max_dd_pct', 0):.1f}%"})
        if edge_ok:
            score += 20
        elif pf >= 0.90:
            score += 8
            warnings.append(f"Marginal IS edge (PF={pf:.3f}, netR={exp_r:+.4f})")
        else:
            blockers.append(f"Negative IS expectation under ECN friction (PF={pf:.3f}, netR={exp_r:+.4f})")
    else:
        reason_txt = str(is_eval.get("reason") or "No cache")
        checks.append({"name": "Real-Bar IS Test", "ok": False, "detail": reason_txt})
        low_r = reason_txt.lower()
        if any(k in low_r for k in ("timeout", "error", "exception", "look-ahead", "crash")):
            blockers.append(f"IS backtest runtime failure: {reason_txt[:220]}")
        else:
            score += 10

    # LLM algorithmic inspection (concise, focused on subtle logic bugs)
    sys_p = (
        "You are SystemAuditor (Agent 4). Audit the CRAVE Python strategy code + IS backtest metrics. "
        "Check strictly for: (1) regime filter polarity inversion (e.g. requiring high ADX for mean-reversion), "
        "(2) missing signal cooldown/spacing causing overtrading, (3) inadequate stop width vs spread, "
        "(4) system/data integration risks. Provide concrete actionable fixes for the next loop iteration if needed. "
        'Reply ONLY with valid JSON: {"algorithm_findings": ["..."], "strengths": ["..."], "next_loop_fix": "..."}'
    )
    user_p = textwrap.dedent(f"""
    PLAN ARCHETYPE: {arch_plan.get('archetype')} | COHERENCE RULE: {research.get('regime_coherence_rule')}
    DETERMINISTIC CHECKS: {json.dumps(checks)}
    IS BASE METRICS: {json.dumps(is_eval.get('baseline_metrics'))}
    IS NUDGED BEST: {json.dumps(is_eval.get('best_metrics'))}
    TELEMETRY: {json.dumps({k: v for k, v in telemetry.items() if k != 'is_df'})}

    CODE:
    ```python
    {code[:7500]}
    ```
    """).strip()

    llm_audit: dict = {}
    prov = "none"
    try:
        if llm_call is not None:
            raw = llm_call(sys_p, user_p)
            prov = "custom"
        else:
            from intelligence.llm_router import get_llm_router
            raw, prov, _ = get_llm_router().chat(
                [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}],
                max_tokens=2200,
                prefer="groq",
            )
        llm_audit = _safe_json(raw) or {}
    except Exception as exc:
        warnings.append(f"LLM auditor note skipped ({exc})")

    if blockers:
        verdict = "NEEDS_REFINEMENT" if score >= 50 else "REJECTED"
    elif score >= 80 and not warnings:
        verdict = "READY"
    elif score >= 68:
        verdict = "READY"
    else:
        verdict = "NEEDS_REFINEMENT"

    return {
        "verdict": verdict,
        "score": int(max(0, min(100, score))),
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "algorithm_findings": llm_audit.get("algorithm_findings") or [],
        "strengths": llm_audit.get("strengths") or [],
        "next_loop_fix": llm_audit.get("next_loop_fix") or ("; ".join(blockers + warnings)),
        "provider": prov,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Main Closed-Loop Orchestrator: StrategyForgeEngine
# ─────────────────────────────────────────────────────────────────────────────

class StrategyForgeEngine:
    """Runs Agents 1 -> 2 -> (3 <-> 4 optimization loop) with live SSE events."""

    def forge(
        self,
        source_text: str,
        *,
        name: str = "",
        source_kind: str = "auto",
        timeframe: str = "1h",
        market: str = "auto",
        instruments: Optional[list] = None,
        max_loops: int = 2,
        online_research: bool = False,
        lineage_id: str = "",
        preset_keys: Optional[list] = None,
        on_event: Optional[Callable[[str, dict], None]] = None,
        llm_fn: Optional[Callable[[str, str], str]] = None,
    ) -> dict:
        def _emit(stage: str, data: dict):
            if on_event:
                try:
                    on_event(stage, data)
                except Exception:
                    pass

        t0 = time.time()
        src = str(source_text or "").strip()
        if not src:
            return {"ok": False, "error": "Input specification or script is empty."}

        eff_lineage = re.sub(r"[^A-Za-z0-9_-]", "", str(lineage_id or "").strip())[:64] or f"forge_{uuid.uuid4().hex[:12]}"
        eff_loops = max(1, min(int(max_loops or 2), 3))
        inst_list = _normalize_forge_instruments(instruments, market) if instruments else []
        meta_hints = {
            "name": name,
            "source_kind": source_kind,
            "timeframe": timeframe,
            "market": market,
            "instruments": inst_list,
        }
        _emit("forge_start", {"max_loops": eff_loops, "name": name or "Auto", "lineage_id": eff_lineage, "online_research": bool(online_research)})

        # ── Agent 1: RequirementArchitect ─────────────────────────────────────
        _emit("architect_start", {"agent": "RequirementArchitect"})
        arch_plan = _run_requirement_architect(src, meta_hints, llm_call=llm_fn)
        resolved_tf = _normalize_timeframe(timeframe if timeframe and timeframe.lower() != "auto" else arch_plan.get("timeframe", "1h"))
        resolved_market = str(market if market and market != "auto" else arch_plan.get("market", "auto")).strip()
        resolved_inst = inst_list or _normalize_forge_instruments(arch_plan.get("instruments"), resolved_market)
        primary_sym = resolved_inst[0]
        resolved_name = name or arch_plan.get("strategy_name") or "CRAVE Forged Strategy"
        _emit("architect_done", {"plan": arch_plan, "symbol": primary_sym, "timeframe": resolved_tf})

        # ── Detect exact code port (MQL5 / PineScript / Python) ───────────────
        is_exact_port = str(source_kind or "").lower() in ("mql5", "mq5", "mt5", "pinescript", "pine", "python") or bool(
            re.search(r"\b(OnTick|OnInit|#property\s+copyright|CopyRates|CTrade)\b", src)
        )

        # ── Agent 2: ModelResearcher (skipped as creative optimizer for exact ports!) ──
        if is_exact_port:
            _emit("research_start", {"agent": "ModelResearcher", "symbol": primary_sym, "timeframe": resolved_tf, "online_research": False})
            telemetry = _gather_symbol_telemetry(primary_sym, resolved_tf, days=165)
            research = {
                "selected_model": "Exact Source Code Port (no synthetic filters or ATR overrides)",
                "reusable_crave_components": ["ParamSpec", "Signals.exit_signal"],
                "regime_coherence_rule": "NONE — strictly mirror the source code's own filters only",
                "cost_and_spacing_rule": "NONE — strictly mirror the source code's own stop/target/limit/range formulas (do NOT add 0.0035*close, ATR floors, or cooldowns)",
                "recommended_params": [],
                "research_notes": ["Exact port mode: bypassed ModelResearcher filter/SL injection so source logic is preserved verbatim."],
                "online_sources": [],
                "online_research_ran": False,
                "provider": "deterministic",
            }
        else:
            _emit("research_start", {"agent": "ModelResearcher", "symbol": primary_sym, "timeframe": resolved_tf, "online_research": bool(online_research)})
            telemetry = _gather_symbol_telemetry(primary_sym, resolved_tf, days=165)
            workspace_ctx = _gather_workspace_context(primary_sym, resolved_market)
            online_findings = (
                _fetch_online_quant_research(src, str(arch_plan.get("archetype") or ""), primary_sym)
                if (online_research and llm_fn is None)
                else None
            )
            research = _run_model_researcher(
                src, arch_plan, telemetry, workspace_ctx, online_findings=online_findings, llm_call=llm_fn
            )
        compact_tel = {k: v for k, v in telemetry.items() if k != "is_df"}
        _emit("research_done", {"research": research, "telemetry": compact_tel})

        # ── Closed Loop: Agent 3 (Build + Test + Nudge) <-> Agent 4 (Audit) ──
        # Guardrail against error compounding: always anchor next patch on `best_candidate`
        # (never a regressing loop's code), and fall back to a clean minimal rewrite after 2 regressions.
        iterations: List[dict] = []
        best_candidate: Optional[dict] = None
        critique_feedback = ""
        regressions = 0

        try:
            from core.set_parser import compact_strategy_source
            src_for_build = compact_strategy_source(src, source_kind=source_kind, max_chars=28000)
        except Exception:
            src_for_build = src[:28000]

        for loop_idx in range(1, eff_loops + 1):
            _emit("loop_start", {"iteration": loop_idx, "max_loops": eff_loops})

            clean_rewrite = (regressions >= 2)
            anchor_code = ""
            if best_candidate and not clean_rewrite and best_candidate.get("code"):
                anchor_code = str(best_candidate["code"])[:7500]

            feedback_block = ""
            if critique_feedback:
                if clean_rewrite:
                    feedback_block = (
                        "CLEAN REWRITE MODE (previous patches regressed — DISCARD broken structure and write a simple causal forward-loop version; "
                        "NO custom df.resample() merges, use scaled primary-bar EMA/ADX and forward daily rollover + daily-reset VWAP):\n"
                        + critique_feedback
                    )
                else:
                    feedback_block = (
                        f"CRITICAL FEEDBACK FROM PREVIOUS BEST ITERATION #{best_candidate['iteration'] if best_candidate else loop_idx - 1} (PATCH ONLY THE DEFECTS):\n"
                        + critique_feedback
                        + (f"\n\nPREVIOUS BEST PYTHON CODE TO PATCH (keep working parts, fix flagged bugs only):\n```python\n{anchor_code}\n```" if anchor_code else "")
                    )

            if is_exact_port:
                build_prompt = textwrap.dedent(f"""
                FAITHFUL PORT TASK — convert the EXACT source code below without adding unrequested filters,
                min-range percentage floors (like `0.0035 * close`), ADX/EMA filters, ATR stop replacements, or cooldowns.
                Preserve EVERY mode enum (e.g. `StopCalcMode`, `TargetCalcMode`), value, session/close hour-minute,
                daily trade limit (`MaxBuy`, `MaxSell`, `MaxTrades`, with `tunable=False` on discrete switches/caps),
                broker server-time offset + auto DST (`ctx.get('meta')` `server_dst_rule` → `us=2, eu=1, none=0`),
                pending stop/OCO orders (`order_type=2`, `limit_price`, `alt_order_type=2`, `alt_limit_price`, bar-close timestamps),
                and multi-timeframe logic (`AUX_TIMEFRAMES` + `generate_with_context` when computation/range TF differs from chart TF or uses sub-hour `:05/:55` times).

                ARCHITECT SUMMARY:
                {json.dumps(arch_plan.get('plan') or {}, indent=2)}

                {feedback_block}

                SOURCE CODE TO PORT VERBATIM:
                ---
                {src_for_build}
                ---
                """).strip()
            else:
                build_prompt = textwrap.dedent(f"""
                REQUIREMENTS & ARCHITECT PLAN:
                {json.dumps(arch_plan.get('plan') or {}, indent=2)}
                Safeguards to include: {json.dumps(arch_plan.get('added_safeguards') or [])}

                MODEL RESEARCH & PARAMETER PRIORS:
                Model: {research.get('selected_model')}
                Regime Rule: {research.get('regime_coherence_rule')}
                Cost/Spacing Rule: {research.get('cost_and_spacing_rule')}
                Suggested PARAMS: {json.dumps(research.get('recommended_params') or [])}
                IS Market Telemetry: {json.dumps(compact_tel)}

                {feedback_block}

                ORIGINAL USER INPUT (preserve exact trading rules, inputs, SL/TP modes, daily limits, and time exits; chart drawing overlays are ignored by Signals):
                ---
                {src_for_build}
                ---
                """).strip()

            _emit("build_start", {"iteration": loop_idx, "agent": "StrategyBuilder"})
            _eff_build_kind = (
                "mql5" if (is_exact_port and str(source_kind or "auto").lower() == "auto" and re.search(r"\b(OnTick|OnInit|#property\s+copyright|CopyRates|CTrade)\b", src))
                else source_kind
            )
            conv = convert_strategy_to_crave(
                build_prompt,
                name=resolved_name,
                source_kind=_eff_build_kind,
                timeframe=resolved_tf,
                market=resolved_market,
                instruments=resolved_inst,
                preset_keys=preset_keys,
                llm_fn=llm_fn,
                max_repairs=2,
            )

            is_eval: dict = {"ran": False, "reason": conv.get("error") or "Verification failed"}
            final_code = conv.get("code") or ""
            if conv.get("ok") and final_code and conv.get("class_name"):
                _emit("test_start", {"iteration": loop_idx, "class_name": conv["class_name"], "symbol": primary_sym})
                try:
                    is_eval = _evaluate_and_nudge_on_is(
                        final_code, conv["class_name"], primary_sym, telemetry,
                        lineage_id=eff_lineage, iteration=loop_idx,
                    )
                except Exception as exc:
                    is_eval = {"ran": False, "reason": f"IS evaluation error: {exc}"}
                _emit("test_done", {"iteration": loop_idx, "is_eval": is_eval})

                # Apply nudged parameter defaults ONLY for creative ideas (never overwrite exact code-port defaults!)
                if (not is_exact_port) and is_eval.get("improved_by_nudge") and is_eval.get("best_params"):
                    nudged_code = _apply_nudged_defaults_to_code(final_code, is_eval["best_params"])
                    recheck = verify_generated_strategy(nudged_code, timeframe=resolved_tf)
                    if recheck.get("ok"):
                        final_code = nudged_code
                        conv = {**conv, **recheck, "code": nudged_code}
            else:
                _emit("test_done", {"iteration": loop_idx, "is_eval": is_eval})

            _emit("audit_start", {"iteration": loop_idx, "agent": "SystemAuditor"})
            audit = _run_system_auditor(
                final_code, conv, is_eval, arch_plan, research, compact_tel, llm_call=llm_fn
            )
            _emit("audit_done", {"iteration": loop_idx, "audit": audit})

            cz_meta = (is_eval.get("real_causality") or conv.get("causality") or {}) if isinstance(conv, dict) else {}
            mism_cnt = int(cz_meta.get("mismatches") or (99 if "mismatch" in str(conv.get("error", "")).lower() else 0))

            iter_rec = {
                "iteration": loop_idx,
                "ok": bool(conv.get("ok")),
                "class_name": conv.get("class_name", ""),
                "code": final_code,
                "verification": {
                    "ast_ok": bool((conv.get("validation") or {}).get("ok")),
                    "causality": conv.get("causality"),
                    "live_parity": bool(conv.get("live_parity")),
                    "repair_attempts": conv.get("repair_attempts", 0),
                    "error": conv.get("error", ""),
                },
                "is_eval": is_eval,
                "audit": audit,
            }
            iterations.append(iter_rec)

            # Monotonic ranking: valid code > fewer causality leaks > higher audit score > higher IS score
            bm = is_eval.get("best_metrics") or {}
            cand_rank = (
                int(bool(conv.get("ok"))),
                -mism_cnt,
                int(audit.get("score", 0)),
                float(bm.get("score", -999.0)),
            )
            if best_candidate is None or cand_rank > best_candidate["_rank"]:
                best_candidate = {**iter_rec, "_rank": cand_rank}
                regressions = 0
            else:
                regressions += 1
                iter_rec["reverted_to_best"] = best_candidate["iteration"]

            if audit.get("verdict") == "READY" and conv.get("ok"):
                break

            # Prepare structured critique anchored to best_candidate so errors never compound
            bc = best_candidate
            bc_audit = bc["audit"]
            bc_err = (bc["verification"] or {}).get("error", "")
            critique_parts = [
                f"Audit verdict={bc_audit.get('verdict')} score={bc_audit.get('score')}/100",
                f"Verification error: {bc_err}" if bc_err else "Verification: OK",
                f"Blockers: {bc_audit.get('blockers')}",
                f"Warnings: {bc_audit.get('warnings')}",
                f"Algorithm findings: {bc_audit.get('algorithm_findings')}",
                f"Fix requested: {bc_audit.get('next_loop_fix')}",
            ]
            if (bc.get("is_eval") or {}).get("ran"):
                critique_parts.append(f"Previous IS metrics: {json.dumps(bc['is_eval'].get('best_metrics'))}")
            critique_feedback = "\n".join(critique_parts)

        best_clean = {k: v for k, v in (best_candidate or {}).items() if k != "_rank"}
        result = {
            "ok": bool(best_clean.get("ok")),
            "name": resolved_name,
            "lineage_id": eff_lineage,
            "symbol": primary_sym,
            "instruments": resolved_inst,
            "timeframe": resolved_tf,
            "market": resolved_market,
            "class_name": best_clean.get("class_name", ""),
            "code": best_clean.get("code", ""),
            "live_parity": (best_clean.get("verification") or {}).get("live_parity", False),
            "causality": (best_clean.get("is_eval") or {}).get("real_causality") or (best_clean.get("verification") or {}).get("causality"),
            "repair_attempts": (best_clean.get("verification") or {}).get("repair_attempts", 0),
            "architect": arch_plan,
            "research": research,
            "telemetry": compact_tel,
            "best_iteration": best_clean.get("iteration", 1),
            "best_is_eval": best_clean.get("is_eval") or {},
            "best_audit": best_clean.get("audit") or {},
            "iterations": [
                {
                    "iteration": it["iteration"],
                    "ok": it["ok"],
                    "class_name": it["class_name"],
                    "reverted_to_best": it.get("reverted_to_best"),
                    "verification": it["verification"],
                    "is_eval": it["is_eval"],
                    "audit": it["audit"],
                }
                for it in iterations
            ],
            "loops_executed": len(iterations),
            "elapsed_s": round(time.time() - t0, 2),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": "" if best_clean.get("ok") else ((best_clean.get("verification") or {}).get("error") or "Forge failed to build valid strategy"),
        }
        _emit("forge_done", {"result": result})
        return result


_forge: Optional[StrategyForgeEngine] = None


def get_strategy_forge() -> StrategyForgeEngine:
    global _forge
    if _forge is None:
        _forge = StrategyForgeEngine()
    return _forge
