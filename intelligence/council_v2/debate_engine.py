"""
CRAVE Council v2 — Adversarial Debate Engine
=============================================
Orchestrates a structured multi-agent debate between 6 specialist agents.

Round 1 — Independent Analysis  (all 6 agents, no cross-talk)
Round 2 — Cross-Examination     (DevilsAdvocate + RiskManager challenge Round 1)
Verdict  — Director synthesises the full transcript into a recommendation

The debate is ADVISORY ONLY.  The result dict contains:
  recommendation: "proceed" | "hold" | "avoid"
  confidence:     0-100
  reasoning:      human-readable explanation
  full_transcript: complete per-round outputs for dashboard display
  providers_used: which LLM served each agent
  debate_time_s:  wall-clock seconds for the full debate
"""

import inspect
import math
import os
import re
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Optional

import numpy as np
import pandas as pd

from .agents import build_council, Director

log = logging.getLogger("crave.council_v2.debate")

AGENT_WEIGHTS = {
    "QuantAnalyst": 1.15,
    "SentimentAnalyst": 0.90,
    "MacroResearcher": 1.00,
    "DevilsAdvocate": 0.90,
    "RiskManager": 1.30,
}

_SYMBOL_ALIASES = {
    "XAUUSD": "XAUUSD=X",
    "GOLD": "XAUUSD=X",
    "XAU": "XAUUSD=X",
    "XAGUSD": "XAGUSD=X",
    "SILVER": "XAGUSD=X",
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDCAD": "USDCAD=X",
    "BTCUSD": "BTC-USD",
    "BTCUSDT": "BTC-USD",
    "BITCOIN": "BTC-USD",
    "BTC": "BTC-USD",
    "ETHUSD": "ETH-USD",
    "ETHUSDT": "ETH-USD",
    "ETH": "ETH-USD",
}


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

        # ── Director's Verdict ─────────────────────────────────────────────────
        log.info("[Debate] Director — synthesising verdict")
        transcript = {"round1": round1, "round2": round2, "round3": {}}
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
                "round3_s":    0.0,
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

    @staticmethod
    def _extract_symbol_from_topic(topic: str) -> str:
        raw = str(topic or "").strip()
        if not raw or raw.lower() == "market":
            return "market"
        # First match explicit CRAVE symbols like XAUUSD=X, BTC-USD, GC=F
        m_exact = re.search(r"\b([A-Za-z]{2,8}(?:=X|=F|-[A-Za-z]{2,5}))\b", raw)
        if m_exact:
            tok = m_exact.group(1).upper()
            return _SYMBOL_ALIASES.get(tok, tok)
        tokens = re.findall(r"[A-Za-z0-9]{2,14}", raw.upper())
        for tok in tokens:
            if tok in _SYMBOL_ALIASES:
                return _SYMBOL_ALIASES[tok]
        for tok in tokens:
            if len(tok) >= 3 and tok not in {"THE", "FOR", "AND", "WITH", "MARKET", "MONDAY", "MORNING", "DIRECTION", "OUTLOOK", "BUY", "SELL", "LONG", "SHORT"}:
                return tok
        return raw

    @staticmethod
    def _compute_market_snapshot(sym: str) -> dict:
        """Load freshest real bars (live or mt5_cache/parquet) and compute causal TA indicators."""
        if not sym or sym.lower() == "market":
            return {}

        df = None
        source = "none"

        def _latest_ts(frame: Optional[pd.DataFrame]) -> float:
            if frame is None or frame.empty or "time" not in frame.columns:
                return -1.0
            try:
                return float(pd.to_datetime(frame["time"], utc=True).iloc[-1].timestamp())
            except Exception:
                return -1.0

        # 1. Try pipeline cache (fast local H1 bars from mt5_cache)
        try:
            from backtesting.pipeline import data_store as _ds
            bars, _, _ = _ds.load_bars(sym, days=21, bar_minutes=60)
            if bars is not None and len(bars) >= 20:
                df = bars
                source = "mt5_cache_h1"
        except Exception:
            pass

        # 2. Fallback to root data/{PAIR}_H1.parquet if cache had nothing
        if df is None or len(df) < 20:
            try:
                from pathlib import Path
                pair_clean = re.sub(r"[^A-Z0-9]", "", sym.replace("=X", "").upper())
                pq = Path(__file__).resolve().parent.parent.parent / "data" / f"{pair_clean}_H1.parquet"
                if pq.exists():
                    pdf = pd.read_parquet(pq)
                    if len(pdf) >= 20:
                        if "time" not in pdf.columns:
                            pdf = pdf.reset_index().rename(columns={"index": "time", "Date": "time", "Datetime": "time"})
                        df = pdf
                        source = f"parquet_{pq.name}"
            except Exception:
                pass

        # 3. Try live MarketDataRouter with a tight daemon-thread timeout if newer than cached data (best-effort)
        if not os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("CRAVE_SKIP_LIVE_SNAPSHOT"):
            try:
                import threading as _th
                from data.market_data_router import get_data_router
                _router = get_data_router()
                _live_holder: list = []
                def _fetch_live():
                    try:
                        _live_holder.append(_router.get_ohlcv(sym, "1h", 240))
                    except Exception:
                        pass
                _t = _th.Thread(target=_fetch_live, daemon=True)
                _t.start()
                _t.join(timeout=2.0)
                live_df = _live_holder[0] if _live_holder else None
                if live_df is not None and len(live_df) >= 20:
                    if _latest_ts(live_df) >= _latest_ts(df):
                        df = live_df
                        source = "live_router_h1"
            except Exception:
                pass

        if df is None or len(df) < 20:
            return {}

        df = df.copy()
        df["time"] = pd.to_datetime(df["time"], utc=True, errors="coerce")
        df = df.dropna(subset=["time", "close"]).sort_values("time").reset_index(drop=True)
        if len(df) < 20:
            return {}

        hi = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float)
        lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float)
        cl = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
        prev_c = np.r_[cl[0], cl[:-1]]
        tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
        atr_s = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        atr14 = float(atr_s.iloc[-1])
        atr_base = float(atr_s.tail(min(60, len(atr_s))).mean()) or atr14
        atr_ratio = round(atr14 / atr_base, 2) if atr_base > 0 else 1.0

        s_cl = pd.Series(cl)
        ema50 = float(s_cl.ewm(span=50, adjust=False).mean().iloc[-1])
        ema200 = float(s_cl.ewm(span=min(200, len(cl)), adjust=False).mean().iloc[-1])
        last_px = float(cl[-1])
        prev24_px = float(cl[-25]) if len(cl) >= 25 else float(cl[0])
        chg_24h = ((last_px - prev24_px) / prev24_px * 100.0) if prev24_px > 0 else 0.0
        trend_pct = ((last_px - ema200) / ema200 * 100.0) if ema200 > 0 else 0.0

        delta = s_cl.diff()
        up = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        dn = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        rs = up.iloc[-1] / (dn.iloc[-1] if dn.iloc[-1] > 1e-12 else 1e-12)
        rsi14 = float(100.0 - (100.0 / (1.0 + rs)))

        # Wilder ADX(14)
        up_move = np.diff(hi, prepend=hi[0])
        dn_move = -np.diff(lo, prepend=lo[0])
        plus_dm = np.where((up_move > dn_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((dn_move > up_move) & (dn_move > 0), dn_move, 0.0)
        atr_arr = np.maximum(atr_s.to_numpy(dtype=float), 1e-12)
        plus_di = 100.0 * pd.Series(plus_dm).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_arr
        minus_di = 100.0 * pd.Series(minus_dm).ewm(alpha=1.0 / 14.0, adjust=False).mean() / atr_arr
        dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-12)
        adx14 = float(dx.ewm(alpha=1.0 / 14.0, adjust=False).mean().iloc[-1])

        if atr_ratio >= 1.35:
            regime = "HIGH_VOL"
        elif adx14 >= 25.0:
            regime = "TRENDING"
        elif adx14 < 18.0:
            regime = "RANGING"
        else:
            regime = "NORMAL"

        trend_bias = "BULLISH" if last_px > ema50 and ema50 >= ema200 else ("BEARISH" if last_px < ema50 and ema50 <= ema200 else "MIXED")
        recent_hi = float(np.nanmax(hi[-24:]))
        recent_lo = float(np.nanmin(lo[-24:]))
        prec = 2 if last_px >= 50 else 4
        if "spread" in df.columns and np.isfinite(pd.to_numeric(df["spread"], errors="coerce").iloc[-1]):
            spread_val = round(float(df["spread"].iloc[-1]), 4)
        else:
            spread_val = None

        return {
            "symbol": sym,
            "timeframe": "1h",
            "bars_used": int(len(df)),
            "data_source": source,
            "last_bar_utc": df["time"].iloc[-1].isoformat(),
            "last_price": round(last_px, prec),
            "change_24h_pct": round(chg_24h, 2),
            "ema50": round(ema50, prec),
            "ema200": round(ema200, prec),
            "trend_pct": round(trend_pct, 2),
            "trend_bias": trend_bias,
            "rsi14": round(rsi14, 1),
            "adx14": round(adx14, 1),
            "atr14": round(atr14, prec),
            "atr_pct": round((atr14 / last_px * 100.0) if last_px > 0 else 0.0, 2),
            "atr_ratio": atr_ratio,
            "regime": regime,
            "support": round(recent_lo, prec),
            "resistance": round(recent_hi, prec),
            "spread": spread_val,
        }

    def _enrich_topic_context(self, topic: str, context: dict) -> dict:
        """Populate real live/cached OHLCV indicators, calendar, strategy, and backtest context."""
        ctx = dict(context or {})
        sig = dict(ctx.get("signal") or {})
        extracted = self._extract_symbol_from_topic(topic)
        sym = str(sig.get("symbol") or extracted or "market").strip()
        sig.setdefault("symbol", sym)
        side = str(ctx.get("side") or sig.get("direction") or "research").strip().lower()
        if side in ("buy", "long"):
            sig["direction"] = "buy"
        elif side in ("sell", "short"):
            sig["direction"] = "sell"
        else:
            sig.setdefault("direction", "research")
        ctx["signal"] = sig

        # Session from current UTC clock
        now_utc = datetime.now(timezone.utc)
        hr = now_utc.hour
        session = "asian" if hr < 7 else ("london" if hr < 12 else ("ny_overlap" if hr < 16 else ("new_york" if hr < 21 else "after_hours")))
        ctx.setdefault("session", session)

        market = dict(ctx.get("market") or {})
        snap = self._compute_market_snapshot(sym)
        if snap:
            market["snapshot"] = snap
            ctx.setdefault("rsi", snap["rsi14"])
            ctx.setdefault("adx", snap["adx14"])
            ctx.setdefault("atr_ratio", snap["atr_ratio"])
            ctx.setdefault("regime", snap["regime"])
            ctx.setdefault("daily_bias", snap["trend_bias"].lower())
            # Provide synthetic advisory anchor levels if directional proposal has no entry/SL/TP yet
            if sig["direction"] in ("buy", "sell") and not sig.get("entry_price"):
                px = snap["last_price"]
                atr = snap["atr14"] or (px * 0.005)
                mult_sl = 1.5
                mult_tp = 2.5
                sig["entry_price"] = px
                if sig["direction"] == "buy":
                    sig.setdefault("stop_loss", round(px - mult_sl * atr, 4))
                    sig.setdefault("take_profit_2", round(px + mult_tp * atr, 4))
                else:
                    sig.setdefault("stop_loss", round(px + mult_sl * atr, 4))
                    sig.setdefault("take_profit_2", round(px - mult_tp * atr, 4))

        try:
            from engines.economic_calendar import get_calendar
            cal = get_calendar()
            ev_list = []
            if hasattr(cal, "get_upcoming_events"):
                ev_list = cal.get_upcoming_events(hours=48, symbol=sym) or []
            elif hasattr(cal, "upcoming_events"):
                ev_list = cal.upcoming_events(symbol=sym) or []
            if ev_list:
                ctx.setdefault("news_events", ev_list[:5])
                market["upcoming_news"] = ev_list[:5]
        except Exception:
            pass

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

    @staticmethod
    def _compute_votes_and_plan(round1: dict, round3: dict, verdict: dict, ctx: dict) -> dict:
        """Compute confidence-weighted net score, individual YES/NO/ABSTAIN votes, RiskManager veto, and advisory trade plan."""
        sig = ctx.get("signal", {})
        direction = str(sig.get("direction") or "research").lower()
        style = str(ctx.get("style") or "bal").lower()
        horizon = str(ctx.get("horizon") or "Swing")
        risk_pct = float(ctx.get("risk_pct") or 1.0)
        capital = float(ctx.get("capital") or 10000.0)
        snap = (ctx.get("market") or {}).get("snapshot") or {}

        votes = {}
        w_sum = 0.0
        s_sum = 0.0
        stance_flips = {}

        for name, d in (round1 or {}).items():
            r3 = (round3 or {}).get(name) or {}
            eff_stance = str(r3.get("revised_stance") or d.get("stance") or "neutral").lower()
            init_stance = str(d.get("stance") or "neutral").lower()
            if r3.get("flipped") or (r3.get("revised_stance") and eff_stance != init_stance):
                stance_flips[name] = f"{init_stance} -> {eff_stance}"

            conf = max(0.0, min(100.0, float(r3.get("confidence", d.get("confidence", 50)) or 0)))
            w = AGENT_WEIGHTS.get(name, 1.0)

            # Polarity in thesis/directional space (-1..+1)
            if direction in ("sell", "short"):
                if eff_stance in ("bearish", "approve", "proceed"):
                    pol = 1.0
                    vote = "YES"
                elif eff_stance in ("bullish", "avoid", "reject"):
                    pol = -1.0
                    vote = "NO"
                elif eff_stance == "caution":
                    pol = -0.5
                    vote = "NO" if conf >= 65 else "ABSTAIN"
                else:
                    pol = 0.0
                    vote = "ABSTAIN"
            else:
                if eff_stance in ("bullish", "approve", "proceed"):
                    pol = 1.0
                    vote = "YES"
                elif eff_stance in ("bearish", "avoid", "reject"):
                    pol = -1.0
                    vote = "NO"
                elif eff_stance == "caution":
                    pol = -0.5
                    vote = "NO" if conf >= 65 else "ABSTAIN"
                else:
                    pol = 0.0
                    vote = "ABSTAIN"

            score = round(pol * (conf / 100.0), 3)
            votes[name] = {
                "vote": vote,
                "stance": eff_stance,
                "confidence": int(round(conf)),
                "weight": w,
                "score": score,
            }
            if conf > 0:
                w_sum += w
                s_sum += w * score

        weighted_net = round(max(-1.0, min(1.0, s_sum / w_sum)), 3) if w_sum > 0 else 0.0

        # Conservative RiskManager veto rule (mirrors Pac-Council veto guard, strictly advisory)
        rm = (round1 or {}).get("RiskManager") or {}
        rm_r3 = (round3 or {}).get("RiskManager") or {}
        rm_stance = str(rm_r3.get("revised_stance") or rm.get("stance") or "caution").lower()
        rm_conf = float(rm_r3.get("confidence", rm.get("confidence", 0)) or 0)
        vetoed = False
        veto_reason = ""
        if style.startswith("cons") and (
            rm_stance in ("avoid", "reject")
            or (rm_stance == "caution" and rm_conf >= 70)
            or (votes.get("RiskManager", {}).get("vote") == "NO" and rm_conf >= 65)
        ):
            vetoed = True
            veto_reason = f"Conservative RiskManager veto ({rm_stance.upper()} @ {int(round(rm_conf))}% conf)"

        # Advisory ATR-based Trade Plan when real snapshot price/ATR exist
        trade_plan = None
        px = snap.get("last_price")
        atr = snap.get("atr14")
        if isinstance(px, (int, float)) and px > 0 and isinstance(atr, (int, float)) and atr > 0:
            if direction in ("buy", "long"):
                plan_side = "LONG"
            elif direction in ("sell", "short"):
                plan_side = "SHORT"
            else:
                plan_side = "LONG" if weighted_net >= 0 else "SHORT"
            hor_sl_mult = {"Intraday": 1.2, "Swing": 1.8, "Position": 2.8}.get(horizon, 1.8)
            hor_tp_mult = {"Intraday": 2.2, "Swing": 3.4, "Position": 5.2}.get(horizon, 3.4)
            sl_dist = atr * hor_sl_mult
            tp_dist = atr * hor_tp_mult
            prec = 2 if px >= 50 else 4
            stop = round(px - sl_dist if plan_side == "LONG" else px + sl_dist, prec)
            target = round(px + tp_dist if plan_side == "LONG" else px - tp_dist, prec)
            risk_amt = round(capital * (risk_pct / 100.0), 2)
            units = round(risk_amt / sl_dist, 4) if sl_dist > 0 else 0.0
            trade_plan = {
                "side": plan_side,
                "horizon": horizon,
                "entry": round(px, prec),
                "stop": stop,
                "target": target,
                "rr": round(tp_dist / sl_dist, 2),
                "atr14": round(atr, prec),
                "risk_pct": round(risk_pct, 2),
                "risk_amount": risk_amt,
                "units": units,
                "notional": round(units * px, 2),
                "advisory_only": True,
            }

        tally = {
            "yes": sum(1 for v in votes.values() if v["vote"] == "YES"),
            "no": sum(1 for v in votes.values() if v["vote"] == "NO"),
            "abstain": sum(1 for v in votes.values() if v["vote"] == "ABSTAIN"),
        }
        return {
            "votes": votes,
            "vote_tally": tally,
            "weighted_net": weighted_net,
            "stance_flips": stance_flips,
            "vetoed": vetoed,
            "veto_reason": veto_reason,
            "trade_plan": trade_plan,
        }

    def quick_market_assessment(self, topic: str, context: dict = None, on_event=None) -> dict:
        """
        Full multi-agent assessment (Brief -> Round 1 independent views -> Round 2 cross-exam ->
        Round 3 rebuttals -> Weighted Vote -> Director synthesis) with real market/strategy context
        and live per-agent progress callbacks.
        """
        def _emit(stage: str, data: dict):
            if on_event:
                try:
                    on_event(stage, data)
                except Exception:
                    pass

        t0 = time.time()
        ctx = self._enrich_topic_context(topic, context or {})
        snap = (ctx.get("market") or {}).get("snapshot") or {}

        _emit("brief_ready", {
            "topic": topic,
            "symbol": ctx["signal"].get("symbol", topic),
            "direction": ctx["signal"].get("direction", "research"),
            "side": (context or {}).get("side", ctx["signal"].get("direction", "research")),
            "horizon": (context or {}).get("horizon", "Swing"),
            "style": (context or {}).get("style", "bal"),
            "snapshot": snap,
        })

        _emit("round1_start", {"agents": ["QuantAnalyst", "SentimentAnalyst", "MacroResearcher", "DevilsAdvocate", "RiskManager"]})
        if "on_event" in inspect.signature(self._run_round1).parameters:
            round1 = self._run_round1(ctx, on_event=_emit)
        else:
            round1 = self._run_round1(ctx)

        _emit("round2_start", {"agents": ["DevilsAdvocate", "RiskManager"]})
        if "on_event" in inspect.signature(self._run_round2).parameters:
            round2 = self._run_round2(round1, ctx, on_event=_emit)
        else:
            round2 = self._run_round2(round1, ctx)

        round3 = self._run_round3(round1, round2, ctx, on_event=_emit)
        transcript = {"round1": round1, "round2": round2, "round3": round3}

        vote_bundle = self._compute_votes_and_plan(round1, round3, {}, ctx)
        _emit("vote_ready", vote_bundle)

        _emit("director_start", {"topic": topic, "weighted_net": vote_bundle["weighted_net"]})
        verdict = self._director.synthesise(transcript, ctx)

        final_rec = verdict.get("recommendation", "hold")
        final_reason = verdict.get("reasoning", "")
        if vote_bundle["vetoed"]:
            final_rec = "avoid"
            final_reason = f"[VETOED: {vote_bundle['veto_reason']}] " + str(final_reason or "")

        result = {
            "topic":           topic,
            "symbol":          ctx["signal"].get("symbol", topic),
            "direction":       ctx["signal"].get("direction", "research"),
            "horizon":         (context or {}).get("horizon", "Swing"),
            "style":           (context or {}).get("style", "bal"),
            "recommendation":  final_rec,
            "confidence":      verdict.get("confidence", 50),
            "reasoning":       final_reason,
            "key_factors":     verdict.get("key_factors", []),
            "dissent":         verdict.get("dissent", ""),
            "watch_levels":    verdict.get("watch_levels", {}),
            "market_snapshot": snap or None,
            "votes":           vote_bundle["votes"],
            "vote_tally":      vote_bundle["vote_tally"],
            "weighted_net":    vote_bundle["weighted_net"],
            "stance_flips":    vote_bundle["stance_flips"],
            "vetoed":          vote_bundle["vetoed"],
            "veto_reason":     vote_bundle["veto_reason"],
            "trade_plan":      vote_bundle["trade_plan"],
            "agent_views":     {k: (round3.get(k, {}).get("revised_stance") or v.get("stance", "neutral")) for k, v in round1.items()},
            "transcript":      transcript,
            "providers_used":  {
                name: data.get("provider", "none")
                for name, data in {**round1, **round2, **round3, "Director": verdict}.items()
            },
            "timing":          {"total_s": round(time.time() - t0, 1)},
            "timestamp":       datetime.now(timezone.utc).isoformat(),
            "advisory_only":   True,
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

    def _run_round1(self, context: dict, on_event=None) -> dict:
        """Run all analysts simultaneously via thread pool, emitting live progress."""
        analyst_names = ["QuantAnalyst", "SentimentAnalyst",
                         "MacroResearcher", "DevilsAdvocate", "RiskManager"]
        results = {}

        with ThreadPoolExecutor(max_workers=5) as ex:
            futures = {}
            for name in analyst_names:
                ag = self._agents[name]
                if on_event:
                    try:
                        on_event("agent_start", {"round": 1, "agent": name, "provider": getattr(ag, "provider", "auto")})
                    except Exception:
                        pass
                futures[ex.submit(ag.analyze, context)] = name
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
                if on_event:
                    try:
                        on_event("agent_done", {"round": 1, "agent": name, "data": results[name]})
                    except Exception:
                        pass
        return results

    def _run_round2(self, round1: dict, context: dict, on_event=None) -> dict:
        """DevilsAdvocate and RiskManager cross-examine Round 1."""
        results = {}
        with ThreadPoolExecutor(max_workers=2) as ex:
            for rname in ("DevilsAdvocate", "RiskManager"):
                if on_event:
                    try:
                        on_event("agent_start", {"round": 2, "agent": rname})
                    except Exception:
                        pass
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
                if on_event:
                    try:
                        on_event("agent_done", {"round": 2, "agent": name, "data": results[name]})
                    except Exception:
                        pass
        return results

    def _run_round3(self, round1: dict, round2: dict, context: dict, on_event=None) -> dict:
        """Targeted Round 3 rebuttals & stance-flip check for specialists challenged in Round 2."""
        from .agents import _safe_json
        if not round1 or not round2:
            return {}
        # Collect up to 2 valid Round 1 targets mentioned in non-trivial Round 2 challenges
        targets = []
        challenge_notes = []
        for challenger, ch in round2.items():
            if ch.get("provider") in ("none", "skip") or not ch.get("challenge"):
                continue
            challenge_notes.append(f"[{challenger} ({ch.get('severity', 'medium')})]: {ch.get('challenge', '')[:250]}")
            for t in (ch.get("targets") or []):
                if t in round1 and t not in targets:
                    targets.append(t)
        if not challenge_notes:
            return {}
        if not targets:
            targets = [k for k in ("QuantAnalyst", "MacroResearcher") if k in round1][:2]
        targets = targets[:2]

        if on_event:
            try:
                on_event("round3_start", {"agents": targets})
            except Exception:
                pass

        sig = context.get("signal", {})
        sym = sig.get("symbol", "?")
        direction = sig.get("direction", "research")
        challenge_block = "\n".join(challenge_notes)
        sys_p = (
            "You are responding in Round 3 rebuttal after RiskManager/DevilsAdvocate challenged the council. "
            "Either defend your Round 1 thesis briefly or revise your stance/confidence. "
            "Reply ONLY with valid JSON: "
            '{"rebuttal": "...", "revised_stance": "bullish|bearish|neutral|caution", "confidence": 0-100}'
        )

        results = {}
        with ThreadPoolExecutor(max_workers=2) as ex:
            futs = {}
            for name in targets:
                ag = self._agents.get(name)
                if not ag:
                    continue
                if on_event:
                    try:
                        on_event("agent_start", {"round": 3, "agent": name})
                    except Exception:
                        pass
                r1 = round1[name]
                user_p = (
                    f"Asset: {sym} ({direction})\n"
                    f"Your Round 1: stance={r1.get('stance','neutral')} conf={r1.get('confidence',50)}% — {str(r1.get('analysis',''))[:220]}\n\n"
                    f"Round 2 Challenges:\n{challenge_block}\n\nRespond concisely."
                )
                futs[ex.submit(ag._call, sys_p, user_p, 320)] = name

            for fut in as_completed(futs):
                name = futs[fut]
                init_stance = str(round1[name].get("stance", "neutral")).lower()
                try:
                    raw, prov = fut.result(timeout=25)
                    parsed = _safe_json(raw)
                    rev = str(parsed.get("revised_stance") or init_stance).lower()
                    conf = int(parsed.get("confidence", round1[name].get("confidence", 50)))
                    flipped = f"{init_stance} -> {rev}" if rev != init_stance else ""
                    results[name] = {
                        "agent": name,
                        "rebuttal": parsed.get("rebuttal", raw[:260]),
                        "revised_stance": rev,
                        "confidence": max(0, min(100, conf)),
                        "flipped": flipped,
                        "provider": prov,
                    }
                except Exception as exc:
                    results[name] = {
                        "agent": name,
                        "rebuttal": f"[maintained {init_stance}: rebuttal timeout/unavailable ({exc})]",
                        "revised_stance": init_stance,
                        "confidence": int(round1[name].get("confidence", 50)),
                        "flipped": "",
                        "provider": "none",
                    }
                if on_event:
                    try:
                        on_event("agent_done", {"round": 3, "agent": name, "data": results[name]})
                    except Exception:
                        pass
        return results


# ── Singleton ──────────────────────────────────────────────────────────────────
_engine: Optional[DebateEngine] = None


def get_debate_engine() -> DebateEngine:
    global _engine
    if _engine is None:
        _engine = DebateEngine()
    return _engine

