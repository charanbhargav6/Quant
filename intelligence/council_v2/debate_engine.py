"""
CRAVE Council v2 — Adversarial Debate Engine
=============================================
Orchestrates a 3-round structured debate between 6 specialist agents.

Round 1 — Independent Analysis  (all 6 agents, no cross-talk)
Round 2 — Cross-Examination     (DevilsAdvocate + RiskManager challenge Round 1)
Round 3 — Rebuttals             (challenged agents respond briefly)
Verdict  — Director synthesises the full transcript into a recommendation

The debate is ADVISORY ONLY.  The result dict contains:
  recommendation: "proceed" | "hold" | "avoid"
  confidence:     0-100
  reasoning:      human-readable explanation
  full_transcript: complete per-round outputs for dashboard display
  providers_used: which LLM served each agent
  debate_time_s:  wall-clock seconds for the full debate
"""

import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Optional

from .agents import build_council, Director

log = logging.getLogger("crave.council_v2.debate")


class DebateEngine:

    def __init__(self):
        self._agents = build_council()
        self._director: Director = self._agents["Director"]
        self._last_result: Optional[dict] = None

    # ── Public interface ───────────────────────────────────────────────────────

    def run(self, context: dict) -> dict:
        """
        Execute a full 3-round debate and return the final result.
        context must contain at least: { "signal": {...} }
        Optional keys: session, daily_bias, regime, drawdown_pct, atr_ratio, adx, rsi, news_events
        """
        t0 = time.time()
        signal = context.get("signal", {})
        symbol = signal.get("symbol", "UNKNOWN")
        direction = signal.get("direction", "?")

        log.info(f"[Debate] Starting debate: {symbol} {direction.upper()}")

        # ── Round 1: Independent Analysis ─────────────────────────────────────
        log.info("[Debate] Round 1 — Independent analysis")
        t1 = time.time()
        round1 = self._run_round1(context)
        r1_time = time.time() - t1
        log.info(f"[Debate] Round 1 complete in {r1_time:.1f}s — "
                 f"{sum(1 for v in round1.values() if v.get('provider','none') != 'none')}/5 agents responded")

        # ── Round 2: Cross-Examination ─────────────────────────────────────────
        log.info("[Debate] Round 2 — Cross-examination")
        t2 = time.time()
        round2 = self._run_round2(round1, context)
        r2_time = time.time() - t2
        log.info(f"[Debate] Round 2 complete in {r2_time:.1f}s")

        # ── Round 3: Rebuttals ─────────────────────────────────────────────────
        log.info("[Debate] Round 3 — Rebuttals")
        t3 = time.time()
        round3 = self._run_round3(round1, round2, context)
        r3_time = time.time() - t3

        # ── Director's Verdict ─────────────────────────────────────────────────
        log.info("[Debate] Director — synthesising verdict")
        transcript = {"round1": round1, "round2": round2, "round3": round3}
        verdict = self._director.synthesise(transcript, context)

        total_time = time.time() - t0

        # Approval counting (align stances with direction)
        buy_dir = direction.lower() in ("buy", "long")
        approvals = sum(
            1 for a in round1.values()
            if (buy_dir and a.get("stance") == "bullish")
            or (not buy_dir and a.get("stance") == "bearish")
        )

        result = {
            "symbol":          symbol,
            "direction":       direction,
            "recommendation":  verdict["recommendation"],
            "confidence":      verdict["confidence"],
            "reasoning":       verdict["reasoning"],
            "key_factors":     verdict.get("key_factors", []),
            "dissent":         verdict.get("dissent", ""),
            "watch_levels":    verdict.get("watch_levels", {}),
            "approvals":       approvals,
            "total_agents":    len(round1),
            "transcript":      transcript,
            "providers_used":  {
                name: data.get("provider", "none")
                for name, data in {**round1, **round2, **{"Director": verdict}}.items()
            },
            "timing": {
                "round1_s":    round(r1_time, 1),
                "round2_s":    round(r2_time, 1),
                "round3_s":    round(r3_time, 1),
                "total_s":     round(total_time, 1),
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "advisory_only": True,  # always — Council never executes trades
        }

        self._last_result = result

        rec_emoji = {"proceed": "✅", "hold": "⏸️", "avoid": "🚫"}.get(
            verdict["recommendation"], "❓")
        log.info(
            f"[Debate] {rec_emoji} VERDICT: {verdict['recommendation'].upper()} "
            f"| {verdict['confidence']}% confident | {total_time:.1f}s"
        )
        return result

    def get_last_result(self) -> Optional[dict]:
        return self._last_result

    def _enrich_topic_context(self, topic: str, context: dict) -> dict:
        """Populate real DB, strategy, and backtest context when caller passes minimal context."""
        ctx = dict(context or {})
        sig = dict(ctx.get("signal") or {})
        sym = str(sig.get("symbol") or topic or "market").strip()
        sig.setdefault("symbol", sym)
        sig.setdefault("direction", "research")
        ctx["signal"] = sig

        market = dict(ctx.get("market") or {})
        try:
            from core.strategy_registry import list_strategies
            strats = list_strategies()
            matched = next(
                (s for s in strats if s.get("id", "").lower() == topic.lower()
                 or topic.lower() in str(s.get("name", "")).lower()
                 or sym in (s.get("instruments") or [])),
                None,
            )
            if matched:
                market["strategy"] = {
                    "id": matched.get("id"),
                    "name": matched.get("name"),
                    "adapter": matched.get("adapter"),
                    "instruments": matched.get("instruments"),
                    "timeframe": matched.get("timeframe"),
                    "enabled": matched.get("enabled"),
                    "live_ready": matched.get("live_ready"),
                    "static_backtest": matched.get("static_backtest"),
                }
        except Exception:
            pass

        try:
            from backtesting.pipeline import store as _bt_store
            jobs = _bt_store.list_jobs(15)
            rel_jobs = [
                {
                    "id": j.get("id"),
                    "strategy": j.get("strategy_name"),
                    "symbol": j.get("symbol"),
                    "verdict": j.get("verdict") or j.get("status"),
                    "summary": j.get("summary"),
                }
                for j in jobs
                if sym.lower() in str(j.get("symbol", "")).lower()
                or topic.lower() in str(j.get("strategy_ref", "")).lower()
                or topic.lower() in str(j.get("strategy_name", "")).lower()
            ]
            if rel_jobs:
                market["recent_backtests"] = rel_jobs[:3]
        except Exception:
            pass

        try:
            from core.database_manager import db
            trades = db.get_recent_trades(limit=20)
            rel_trades = [
                {
                    "symbol": t.get("symbol"),
                    "direction": t.get("direction"),
                    "r_multiple": t.get("r_multiple"),
                    "outcome": t.get("outcome"),
                }
                for t in trades
                if sym.lower() in str(t.get("symbol", "")).lower() or sym == "market"
            ]
            if rel_trades:
                market["recent_closed_trades"] = rel_trades[:8]
        except Exception:
            pass

        if market:
            ctx["market"] = market
        return ctx

    def quick_market_assessment(self, topic: str, context: dict = None, on_event=None) -> dict:
        """
        Full multi-agent assessment (Round 1 independent views -> Round 2 cross-exam ->
        Director synthesis) with real strategy/backtest/trade context.
        """
        def _emit(stage: str, data: dict):
            if on_event:
                try:
                    on_event(stage, data)
                except Exception:
                    pass

        t0 = time.time()
        ctx = self._enrich_topic_context(topic, context or {})

        round1 = self._run_round1(ctx)
        round2 = self._run_round2(round1, ctx)
        round3 = self._run_round3(round1, round2, ctx)
        transcript = {"round1": round1, "round2": round2, "round3": round3}
        verdict = self._director.synthesise(transcript, ctx)

        result = {
            "topic":          topic,
            "symbol":         ctx["signal"].get("symbol", topic),
            "direction":      ctx["signal"].get("direction", "research"),
            "recommendation": verdict["recommendation"],
            "confidence":     verdict["confidence"],
            "reasoning":      verdict["reasoning"],
            "key_factors":    verdict.get("key_factors", []),
            "dissent":        verdict.get("dissent", ""),
            "agent_views":    {k: v.get("stance", "neutral") for k, v in round1.items()},
            "transcript":     transcript,
            "providers_used": {
                name: data.get("provider", "none")
                for name, data in {**round1, **round2, "Director": verdict}.items()
            },
            "timing":         {"total_s": round(time.time() - t0, 1)},
            "timestamp":      datetime.now(timezone.utc).isoformat(),
            "advisory_only":  True,
        }
        self._last_result = result
        _emit("director_done", {"result": result})
        return result

    def review_strategy(self, payload: dict, on_event=None) -> dict:
        """
        Structured multi-agent review for:
          - backtest failures / negative runs (type='strategy_backtest_review')
          - newly added strategies (type='new_strategy_review')
          - closed-trade + backtest optimization (type='strategy_optimization')
        Returns full agent opinions, Director synthesis, and structured suggested_changes.
        Optional `on_event(stage, data)` streams per-agent lifecycle events in real time.
        """
        import json as _json
        from .agents import _safe_json

        def _emit(stage: str, data: dict):
            if on_event:
                try:
                    on_event(stage, data)
                except Exception:
                    pass

        t0 = time.time()
        review_type = str(payload.get("type") or "strategy_backtest_review")
        strat_name = str(payload.get("strategy") or payload.get("name") or "Unknown Strategy")
        symbol = str(payload.get("symbol") or ", ".join(payload.get("instruments") or []) or "multi")
        _emit("init", {"strategy": strat_name, "symbol": symbol, "review_type": review_type})

        code_excerpt = str(payload.get("code_excerpt") or "").strip()
        meta_payload = {k: v for k, v in payload.items() if k != "code_excerpt"}
        compact_payload = _json.dumps(meta_payload, default=str)[:5500]
        schema = payload.get("strategy_schema") or {}
        schema_lines = []
        if schema.get("timeframe") or schema.get("gate_policy"):
            schema_lines.append(
                f"STRATEGY CONTRACT: timeframe={schema.get('timeframe')} gate_policy={schema.get('gate_policy')} "
                f"max_positions={schema.get('max_positions')} partial_stages={schema.get('partial_stages')}"
            )
        if schema.get("tunable_params"):
            schema_lines.append("TUNABLE PARAMS (use exact 'param' name and value within [lo, hi]):")
            for tp in schema["tunable_params"]:
                schema_lines.append(
                    f"  - {tp.get('name')}: current={tp.get('current')} range=[{tp.get('lo')}, {tp.get('hi')}] kind={tp.get('kind', 'float')}"
                )
        if schema.get("execution_rules") is not None or schema.get("editable_execution_keys"):
            schema_lines.append(
                f"EDITABLE EXECUTION KEYS: {schema.get('editable_execution_keys') or list((schema.get('execution_rules') or {}).keys())}"
            )
            schema_lines.append(f"CURRENT EXECUTION_RULES: {_json.dumps(schema.get('execution_rules') or {})}")
        schema_block = ("\n".join(schema_lines) + "\n\n") if schema_lines else ""
        schema_rule = (
            "IMPORTANT: In 'suggested_changes', prefer exact param names from TUNABLE PARAMS or EDITABLE EXECUTION KEYS with concrete numeric/boolean values."
            if schema_block else ""
        )
        crave_grounding = (
            "CRAVE PLATFORM CONVENTIONS (verify before flagging):\n"
            "- RISK_PER_TRADE / risk_per_trade_pct is in PERCENTAGE units (e.g. 1.0 means 1.0% of account equity, NOT 100%).\n"
            "- Swing detection using confirmation index c with centre p = c - lb and window [p - lb : p + lb + 1] ending at c is STRICTLY CAUSAL.\n"
            "- Mapping HTF values via pd.merge_asof(..., direction='backward') on closed bar timestamps (open + step) is STRICTLY CAUSAL.\n"
            "- Signals.direction (+1/-1), risk_dist, tp_dist, max_hold_bars populated in generate(df) are executed by CRAVE BacktestContext/TradingLoop at bar j+1 open.\n"
        )
        is_new_review = (review_type == "new_strategy_review")
        if is_new_review:
            role_prompts = {
                "QuantAnalyst": (
                    "You are a senior quantitative researcher reviewing a newly submitted strategy before backtesting. "
                    "Verify signal generation completeness (direction, risk_dist, tp_dist, max_hold_bars), timeframe/instrument alignment, "
                    "true look-ahead risks (negative shifts, centered windows, unshifted HTF resample), and parameter overfitting risks. "
                    "Do NOT invent bugs or claim code is truncated/empty unless actually missing in the provided code. Reply ONLY with valid JSON: "
                    '{"stance": "approve|caution|reject", "confidence": 0-100, "analysis": "...", '
                    '"key_points": ["..."], "suggested_changes": [{"param": "name", "value": "val", "rationale": "why"}]}'
                ),
                "RiskManager": (
                    "You are a quantitative Risk Manager reviewing a newly submitted strategy's risk controls, stop/target construction, "
                    "max concurrent positions, session/volatility guards, and asset exposure. Remember CRAVE risk_per_trade_pct=1.0 is 1.0% equity. "
                    "Reply ONLY with valid JSON: "
                    '{"stance": "approve|caution|reject", "confidence": 0-100, "analysis": "...", '
                    '"key_points": ["..."], "suggested_changes": [{"param": "name", "value": "val", "rationale": "why"}]}'
                ),
                "DevilsAdvocate": (
                    "You are the Devil's Advocate. Challenge optimistic assumptions, expose potential overfitting/data-snooping, "
                    "regime fragility, spread/slippage sensitivity, or missing execution guards based strictly on the provided code and metadata. "
                    "Reply ONLY with valid JSON: "
                    '{"stance": "caution|reject", "confidence": 0-100, "analysis": "...", "key_points": ["..."]}'
                ),
            }
        else:
            role_prompts = {
                "QuantAnalyst": (
                    "You are a senior quantitative researcher reviewing a trading strategy or backtest. "
                    "Diagnose edge quality, cost drag (spread/slippage vs gross expectancy), IS/OOS WFE decay, "
                    "parameter spike/overfitting risks, or look-ahead flaws. Reply ONLY with valid JSON: "
                    '{"stance": "approve|caution|reject", "confidence": 0-100, "analysis": "...", '
                    '"key_points": ["..."], "suggested_changes": [{"param": "name", "value": "val", "rationale": "why"}]}'
                ),
                "RiskManager": (
                    "You are a quantitative Risk Manager reviewing strategy drawdown, R:R, exit mix, and regime stability. "
                    "Identify structural risk failures and concrete stop/risk fixes. Reply ONLY with valid JSON: "
                    '{"stance": "approve|caution|reject", "confidence": 0-100, "analysis": "...", '
                    '"key_points": ["..."], "suggested_changes": [{"param": "name", "value": "val", "rationale": "why"}]}'
                ),
                "DevilsAdvocate": (
                    "You are the Devil's Advocate. Challenge optimistic assumptions, expose hidden overfitting/data-snooping, "
                    "regime fragility, or missing execution guards. Reply ONLY with valid JSON: "
                    '{"stance": "caution|reject", "confidence": 0-100, "analysis": "...", "key_points": ["..."]}'
                ),
            }

        code_block = f"\nPYTHON STRATEGY CODE:\n```python\n{code_excerpt[:9500]}\n```\n" if code_excerpt else ""
        user_msg = (
            f"REVIEW TYPE: {review_type}\n"
            f"STRATEGY: {strat_name}\n"
            f"SYMBOL(S): {symbol}\n\n"
            f"{crave_grounding}\n"
            f"{schema_block}"
            f"DATA / DIAGNOSTICS:\n{compact_payload}\n"
            f"{code_block}\n"
            f"Analyze the exact numbers/rules/code given. Do NOT invent metrics. Propose concrete, testable changes. {schema_rule}"
        )

        round1: dict = {}
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = {}
            for role_name, sys_p in role_prompts.items():
                ag = self._agents.get(role_name)
                if ag:
                    _emit("agent_start", {"agent": role_name, "provider": getattr(ag, "provider", "auto")})
                    futs[ex.submit(ag._call, sys_p, user_msg, 1000)] = role_name
            for fut in as_completed(futs):
                rname = futs[fut]
                try:
                    raw, prov = fut.result(timeout=45)
                    parsed = _safe_json(raw)
                    round1[rname] = {
                        "agent": rname,
                        "stance": parsed.get("stance", "caution"),
                        "confidence": int(parsed.get("confidence", 50)),
                        "analysis": parsed.get("analysis", raw[:400]),
                        "key_points": parsed.get("key_points", [])[:4],
                        "suggested_changes": parsed.get("suggested_changes", [])[:3],
                        "provider": prov,
                    }
                except Exception as exc:
                    round1[rname] = {
                        "agent": rname,
                        "stance": "neutral",
                        "confidence": 0,
                        "analysis": f"[unavailable: {exc}]",
                        "key_points": [],
                        "suggested_changes": [],
                        "provider": "none",
                    }
                _emit("agent_done", {"agent": rname, "data": round1[rname]})

        # Director synthesises final verdict + merged suggested_changes
        _emit("director_start", {"strategy": strat_name})
        r1_text = "\n".join(
            f"[{k}] {v.get('stance','?').upper()} ({v.get('confidence',0)}%): {v.get('analysis','')[:350]}"
            for k, v in round1.items()
        )
        dir_sys = (
            "You are the Director of a quantitative research council. Synthesise the specialist reviews into a clear, "
            "concise (<= 90 word summary) verdict and up to 3 concrete parameter/logic changes. Remember CRAVE risk_per_trade_pct=1.0 means 1.0% equity. "
            "Reply ONLY with valid complete JSON (no markdown fences): "
            '{"recommendation": "proceed|revise|avoid", "confidence": 0-100, "summary": "...", '
            '"dissent": "...", "suggested_changes": [{"param": "name", "value": "val", "rationale": "why"}]}'
        )
        dir_code = f"\nCode excerpt:\n```python\n{code_excerpt[:3500]}\n```\n" if code_excerpt else ""
        dir_user = (
            f"Strategy: {strat_name} ({symbol}) | Type: {review_type}\n\n"
            f"{schema_block}"
            f"Specialist Reviews:\n{r1_text}\n\n"
            f"Metadata snippet:\n{compact_payload[:2200]}\n{dir_code}\n{schema_rule}"
        )
        try:
            raw_d, prov_d = self._director._call(dir_sys, dir_user, max_tokens=2000)
            dd = _safe_json(raw_d)
            verdict_rec = dd.get("recommendation", "revise")
            verdict_conf = int(dd.get("confidence", 60))
            verdict_summary = dd.get("summary") or dd.get("reasoning") or raw_d[:500]
            verdict_dissent = dd.get("dissent", "")
            sugg = dd.get("suggested_changes") or []
        except Exception as exc:
            prov_d = "none"
            verdict_rec = "revise"
            verdict_conf = 0
            verdict_summary = f"Director unavailable: {exc}"
            verdict_dissent = ""
            sugg = []

        if not sugg:
            for v in round1.values():
                sugg.extend(v.get("suggested_changes") or [])
            sugg = sugg[:3]

        result = {
            "type": review_type,
            "strategy": strat_name,
            "symbol": symbol,
            "recommendation": verdict_rec,
            "confidence": verdict_conf,
            "summary": verdict_summary,
            "reasoning": verdict_summary,
            "dissent": verdict_dissent,
            "suggested_changes": sugg[:3],
            "transcript": {"round1": round1, "round2": {}, "round3": {}},
            "providers_used": {**{k: v.get("provider", "none") for k, v in round1.items()}, "Director": prov_d},
            "timing": {"total_s": round(time.time() - t0, 1)},
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "advisory_only": True,
        }
        self._last_result = result
        _emit("director_done", {"result": result})
        return result

    # ── Private round runners ──────────────────────────────────────────────────

    def _run_round1(self, context: dict) -> dict:
        """Run all analysts simultaneously via thread pool."""
        analyst_names = ["QuantAnalyst", "SentimentAnalyst",
                         "MacroResearcher", "DevilsAdvocate", "RiskManager"]
        results = {}

        with ThreadPoolExecutor(max_workers=5) as ex:
            futures = {
                ex.submit(self._agents[name].analyze, context): name
                for name in analyst_names
            }
            for future in as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result(timeout=45)
                except Exception as e:
                    log.error(f"[Debate] Round 1 agent {name} crashed: {e}")
                    results[name] = {
                        "agent": name, "analysis": f"[crashed: {e}]",
                        "stance": "neutral", "confidence": 0,
                        "key_points": [], "provider": "none",
                    }
        return results

    def _run_round2(self, round1: dict, context: dict) -> dict:
        """DevilsAdvocate and RiskManager cross-examine Round 1."""
        results = {}
        with ThreadPoolExecutor(max_workers=2) as ex:
            futures = {
                ex.submit(self._agents["DevilsAdvocate"].cross_examine, round1, context):
                    "DevilsAdvocate",
                ex.submit(self._agents["RiskManager"].cross_examine, round1, context):
                    "RiskManager",
            }
            for future in as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result(timeout=35)
                except Exception as e:
                    log.error(f"[Debate] Round 2 agent {name} crashed: {e}")
                    results[name] = {
                        "agent": name, "challenge": f"[crashed: {e}]",
                        "targets": [], "severity": "low", "provider": "none",
                    }
        return results

    def _run_round3(self, round1: dict, round2: dict, context: dict) -> dict:
        """
        Agents that were directly challenged write a brief rebuttal.
        Max 2 rebuttals to keep debate time bounded.
        """
        # Collect targeted agents
        challenged = set()
        for challenge_data in round2.values():
            challenged.update(challenge_data.get("targets", []))

        rebuttals = {}
        with ThreadPoolExecutor(max_workers=3) as ex:
            futures = {}
            for name in list(challenged)[:3]:  # cap at 3 rebuttals
                agent = self._agents.get(name)
                r1_data = round1.get(name, {})
                r2_challenges = [
                    d.get("challenge", "")
                    for d in round2.values()
                    if name in d.get("targets", [])
                ]
                if agent and hasattr(agent, 'rebut') and r2_challenges:
                    combined_challenge = " | ".join(r2_challenges)
                    futures[ex.submit(agent.rebut, combined_challenge, context)] = name

            for future in as_completed(futures):
                name = futures[future]
                try:
                    result = future.result(timeout=25)
                    if result:
                        rebuttals[name] = result
                except Exception as e:
                    log.debug(f"[Debate] Round 3 rebuttal {name}: {e}")

        return rebuttals


# ── Singleton ──────────────────────────────────────────────────────────────────
_engine: Optional[DebateEngine] = None


def get_debate_engine() -> DebateEngine:
    global _engine
    if _engine is None:
        _engine = DebateEngine()
    return _engine

