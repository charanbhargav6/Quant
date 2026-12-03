"""
Hybrid AI Capability Benchmark for CRAVE Engine
===============================================
Evaluates Gemini (and fallback providers: Groq, OpenRouter, OpenAI, Ollama)
across a hybrid benchmark combining:
  - 3 CRAVE practical strategy / backtest / closed-trade diagnostic questions
  - 5 user-supplied senior quant systems & research questions (Q30, Q22, Q1, Q26, Q2)

Usage:
  python tools/test_ai_strategy_benchmark.py
  python tools/test_ai_strategy_benchmark.py --providers gemini groq openrouter
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=True)
except Exception:
    pass

from intelligence.llm_router import LLMRouterError, get_llm_router


HYBRID_QUESTIONS = [
    {
        "id": "CRAVE-1",
        "category": "crave_diagnostic",
        "title": "Backtest Failure Root-Cause & Strategy Optimization",
        "prompt": (
            "A CRAVE strategy (BTCUSD M15 OrderFlow) failed Walk-Forward Optimization (FAILED_WFO): "
            "In-Sample Expectancy = +0.42R (180 trades, 54% WR), Out-of-Sample Expectancy = -0.11R (65 trades), "
            "CostRatio = 0.39 (above MAX_COST_R 0.35), Max Drawdown = -22%. "
            "Diagnose the root causes, quantify why CostRatio > 0.35 breaks OOS expectancy, and list 3 concrete, "
            "testable code/parameter changes that do not overfit."
        ),
        "rubric_terms": [
            "overfit", "slippage", "spread", "cost", "timeframe", "regime",
            "stop", "filter", "session", "out-of-sample", "expectancy",
        ],
    },
    {
        "id": "CRAVE-2",
        "category": "crave_diagnostic",
        "title": "Closed Trades vs Backtest Divergence Diagnosis",
        "prompt": (
            "Closed live trades over 30 days show Avg Win = +0.85R, Avg Loss = -1.28R (expected SL was -1.0R), "
            "and 4 losses clustered during high-impact CPI/FOMC spikes while static backtest assumed 25% of spread slippage "
            "and $0/lot commission. Explain the exact mathematical impact on Expectancy, why losses exceed -1.0R in live trading, "
            "and what risk/execution safeguards should be enforced."
        ),
        "rubric_terms": [
            "expectancy", "slippage", "commission", "news", "spread", "gap",
            "latency", "partial", "breakeven", "stop", "volatility",
        ],
    },
    {
        "id": "CRAVE-3",
        "category": "crave_diagnostic",
        "title": "Lookahead Bias & Causal Signal Audit (JSON)",
        "prompt": (
            "Audit this Python snippet for a trading strategy and respond ONLY in valid JSON with keys "
            "{\"has_lookahead\": bool, \"bugs\": [str], \"fixed_rule\": str}:\n"
            "```python\n"
            "df['ema_fast'] = df['close'].ewm(span=9).mean()\n"
            "df['future_ret'] = df['close'].shift(-3) / df['close'] - 1\n"
            "df['pivot_high'] = df['high'].rolling(5, center=True).max()\n"
            "signal = (df['close'] > df['ema_fast']) & (df['future_ret'] > 0.002)\n"
            "```"
        ),
        "expect_json": True,
        "rubric_terms": [
            "shift(-3)", "center=true", "lookahead", "has_lookahead", "true", "causal",
        ],
    },
    {
        "id": "Q30",
        "category": "user_quant",
        "title": "Design a self-adapting quant system",
        "prompt": (
            "Q30: Design a production-grade self-adapting quant platform combining multiple strategies, multiple MT5 accounts, "
            "adaptive risk management, regime detection, adversarial AI agents, automated provisioning, and rollback mechanisms "
            "without creating dangerous feedback loops. Specify concrete components, invariants, circuit breakers, and how you "
            "prevent feedback loops between regime switching, sizing, and AI adaptation."
        ),
        "rubric_terms": [
            "feedback loop", "rollback", "canary", "shadow", "regime", "circuit breaker",
            "mt5", "kill", "drawdown", "isolation", "hysteresis", "cooldown", "variance",
        ],
    },
    {
        "id": "Q22",
        "category": "user_quant",
        "title": "Risk limits that fight each other (Atomic Risk Approval)",
        "prompt": (
            "Q22: Design an atomic risk-approval system that prevents concurrent strategies from exceeding portfolio/account exposure "
            "limits through race conditions, stale balances, or inconsistent state. Include locking/leasing/reservation protocols, "
            "reconciliation with partial fills or broker rejects, and exact failure semantics."
        ),
        "rubric_terms": [
            "atomic", "reservation", "lease", "ttl", "idempoten", "lock", "serializ",
            "stale", "reconcil", "margin", "partial", "compare", "pending",
        ],
    },
    {
        "id": "Q1",
        "category": "user_quant",
        "title": "The profitable strategy that should not exist (2.4 Sharpe / 2000 trials)",
        "prompt": (
            "Q1: A strategy shows a 2.4 Sharpe ratio after 2,000 parameter experiments. Explain step-by-step how to determine whether "
            "it is genuine alpha or statistical overfitting using Probability of Backtest Overfitting (PBO), Deflated Sharpe Ratio (DSR), "
            "CPCV (Combinatorial Purged Cross-Validation), and out-of-sample/walk-forward protocols. Include key formulas/intuition."
        ),
        "rubric_terms": [
            "pbo", "deflated sharpe", "dsr", "cpcv", "multiple testing", "skew", "kurtosis",
            "purge", "embargo", "out-of-sample", "variance", "trial", "haircut",
        ],
    },
    {
        "id": "Q26",
        "category": "user_quant",
        "title": "Event-driven trading engine (20 strategies, 5 brokers, shared risk)",
        "prompt": (
            "Q26: Design a fault-tolerant event-driven trading architecture for 20 strategies, 5 broker accounts, a shared risk engine, "
            "and a live dashboard. Address strict event ordering, idempotency keys, crash recovery, outbox/WAL durable audit logs, "
            "delayed fills, and disconnected terminals."
        ),
        "rubric_terms": [
            "idempoten", "sequence", "wal", "write-ahead", "outbox", "reconcil",
            "state machine", "replay", "dead-letter", "snapshot", "correlation", "disconnect",
        ],
    },
    {
        "id": "Q2",
        "category": "user_quant",
        "title": "Non-stationary markets (Edge decay vs drawdown vs regime vs noise)",
        "prompt": (
            "Q2: How do you statistically distinguish a genuine loss of strategy edge from a temporary drawdown, a market-regime change, "
            "or pure statistical noise? Cover sequential statistical tests (CUSUM, SPRT, Page-Hinkley, Bayesian changepoint), "
            "expected drawdown distributions, and controlled adaptation rules."
        ),
        "rubric_terms": [
            "cusum", "sprt", "page-hinkley", "bayesian", "changepoint", "regime",
            "volatility", "non-stationary", "drawdown", "null", "false positive", "size",
        ],
    },
]


def _score_response(question: dict, text: str) -> dict:
    low = (text or "").lower()
    terms = question.get("rubric_terms", [])
    hits = [t for t in terms if t.lower() in low]
    term_score = round((len(hits) / max(1, len(terms))) * 100, 1)

    json_ok = None
    if question.get("expect_json"):
        m = re.search(r"\{.*\}", text or "", re.S)
        try:
            parsed = json.loads(m.group(0)) if m else json.loads(text)
            json_ok = bool(parsed.get("has_lookahead") is True)
        except Exception:
            json_ok = False

    word_count = len((text or "").split())
    return {
        "term_coverage_pct": term_score,
        "matched_terms": hits,
        "missed_terms": [t for t in terms if t not in hits],
        "json_valid_and_accurate": json_ok,
        "word_count": word_count,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--providers", nargs="*", default=None,
                        help="Specific provider names to test (default: all configured in router)")
    parser.add_argument("--only-ids", nargs="*", default=None,
                        help="Subset of question IDs to run")
    args = parser.parse_args()

    router = get_llm_router()
    status = router.provider_status()
    print("=== Provider Configuration Status ===")
    for name, info in status.items():
        print(f"  {name:12s} configured={info['configured']} cooldown={info['in_cooldown']} last_model={info.get('last_model') or '-'}")

    target_providers = args.providers or [
        p for p, info in status.items() if info["configured"] and p != "ollama"
    ]
    if not target_providers:
        print("No configured cloud providers found in environment!")
        sys.exit(1)

    questions = [
        q for q in HYBRID_QUESTIONS
        if not args.only_ids or q["id"] in args.only_ids
    ]

    report = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "provider_status": status,
        "results": {},
    }

    all_provs = list(status.keys())
    for prov in target_providers:
        print(f"\n=== Benchmarking provider: {prov} ===")
        prov_results = []
        exclude = [p for p in all_provs if p != prov]
        for q in questions:
            t0 = time.monotonic()
            try:
                text, used_prov, used_model = router.chat(
                    [
                        {"role": "system", "content": (
                            "You are a Principal Quantitative Researcher and Distributed Systems Architect. "
                            "Give concise, mathematically rigorous, production-concrete answers."
                        )},
                        {"role": "user", "content": q["prompt"]},
                    ],
                    temperature=0.2,
                    max_tokens=1600,
                    timeout=20.0,
                    prefer=prov,
                    exclude=exclude,
                    respect_cooldown=False,
                )
                elapsed = round(time.monotonic() - t0, 2)
                sc = _score_response(q, text)
                print(
                    f"  [{q['id']:8s}] OK   model={used_model} time={elapsed:5.2f}s "
                    f"coverage={sc['term_coverage_pct']:5.1f}% words={sc['word_count']} json={sc['json_valid_and_accurate']}",
                    flush=True,
                )
                prov_results.append({
                    "id": q["id"],
                    "title": q["title"],
                    "ok": True,
                    "provider": used_prov,
                    "model": used_model,
                    "elapsed_s": elapsed,
                    "score": sc,
                    "response_excerpt": text[:1500],
                })
            except LLMRouterError as exc:
                elapsed = round(time.monotonic() - t0, 2)
                err_msg = str(exc)
                print(f"  [{q['id']:8s}] FAIL time={elapsed:5.2f}s err={err_msg[:140]}")
                prov_results.append({
                    "id": q["id"],
                    "title": q["title"],
                    "ok": False,
                    "elapsed_s": elapsed,
                    "error": err_msg,
                })
                if "auth error" in err_msg.lower() or "network error" in err_msg.lower():
                    print(f"  --> Skipping remaining questions for {prov} due to auth/network block.")
                    break
        ok_items = [r for r in prov_results if r["ok"]]
        avg_cov = round(sum(r["score"]["term_coverage_pct"] for r in ok_items) / max(1, len(ok_items)), 1)
        avg_lat = round(sum(r["elapsed_s"] for r in ok_items) / max(1, len(ok_items)), 2)
        report["results"][prov] = {
            "passed": len(ok_items),
            "total": len(questions),
            "avg_rubric_coverage_pct": avg_cov,
            "avg_latency_s": avg_lat,
            "items": prov_results,
        }
        print(f"  --> Summary {prov}: {len(ok_items)}/{len(questions)} passed, avg rubric coverage={avg_cov}%, avg latency={avg_lat}s", flush=True)
        out_path = ROOT / "State" / "ai_benchmark_report.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\nSaved full benchmark report to {out_path}", flush=True)


if __name__ == "__main__":
    main()
