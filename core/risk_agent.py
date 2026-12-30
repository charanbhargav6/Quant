"""
CRAVE Phase 9.1 - Capital Protection Engine
============================================
FIXES vs v9.0:
  🔧 Daily loss limit now resets at NY session close (21:00 UTC), not calendar midnight
     → Critical for traders in UTC+5:30 (Mumbai) trading US markets
  🔧 validate_trade_signal now stores ATR in the returned packet
     → Required so ExecutionAgent can use ATR-based trailing SL (not % trail)
  No other changes — v9.0 risk logic was otherwise correct.
"""

import logging
import os
import pandas as pd
import numpy as np
from datetime import datetime, date, timezone, timedelta
from typing import Optional

logger = logging.getLogger("crave.trading.risk")


def wilder_atr_series(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute Wilder's smoothed ATR series over an OHLC DataFrame."""
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift()).abs()
    low_close = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / max(1, int(period)), adjust=False).mean()


def wilder_atr(df: pd.DataFrame, period: int = 14, default: Optional[float] = None) -> float:
    """Return latest Wilder ATR value with consistent short-DataFrame fallback."""
    if len(df) < period + 1:
        if default is not None:
            return float(default)
        return float((df["high"] - df["low"]).mean()) if len(df) > 0 else 0.001
    val = wilder_atr_series(df, period=period).iloc[-1]
    if not pd.isna(val):
        return float(val)
    if default is not None:
        return float(default)
    last_close = float(df["close"].iloc[-1]) if len(df) > 0 else 0.0
    return last_close * 0.005 if last_close > 0 else 0.001


class RiskAgent:
    def __init__(self, telegram_agent=None):
        self.telegram               = telegram_agent
        self._default_max_risk      = 0.02
        self.max_risk_per_trade     = 0.02    # fallback — overridden by compound engine when USE_COMPOUNDING=true
        self.max_account_drawdown   = 0.05    # 5% trailing DD kill switch
        self.daily_loss_limit       = 0.02    # 2% max loss per session day
        self.min_rr_ratio           = 1.5     # Minimum acceptable R:R
        self.max_consecutive_losses = 3       # Kill switch after 3 L's in a row

        # ── v10.5: Compounding engine ─────────────────────────────────────
        # Risk % scales automatically with account size:
        #   <$500   → 0.5%  (micro — small $ risk, protects tiny accounts)
        #   <$2000  → 0.75% (small)
        #   <$5000  → 1.0%  (standard)
        #   <$20000 → 1.5%  (growth)
        #   $20000+ → 2.0%  (professional)
        try:
            from engines.compounding_engine import get_compound_engine
            self._compound = get_compound_engine()
            logger.info("[RiskAgent] Compounding engine loaded.")
        except Exception as e:
            self._compound = None
            logger.debug(f"[RiskAgent] Compound engine unavailable (non-fatal): {e}")

        # ── State tracking ──
        self.equity_peak          = None
        self.daily_start_equity   = None
        self._session_day_start   = None   # FIX: tracks NY session day, not calendar day
        self.trade_log            = []
        self.consecutive_losses   = 0
        self.open_positions       = []

    # ─────────────────────────────────────────────────────────────────────────
    # FIX: SESSION-AWARE DAILY RESET
    # ─────────────────────────────────────────────────────────────────────────

    def _get_ny_session_day(self) -> datetime:
        """
        FIX v9.1: Returns the current NY trading session "day" as a date.
        A new session day starts at 21:00 UTC (NY close), not at midnight local time.

        WHY THIS MATTERS:
        A Mumbai-based trader (UTC+5:30) has midnight at 18:30 UTC — right in
        the middle of the US session. Without this fix, a 1.5% loss before midnight
        + another 1.5% loss after midnight never triggers the 2% daily limit
        because the counter resets at midnight. That's a 3% loss in one effective
        trading session, which violates the intended protection.

        Using NY close (21:00 UTC) as the session boundary means the daily reset
        happens when markets are genuinely closed, regardless of local timezone.
        """
        now_utc = datetime.now(timezone.utc)
        # If current UTC hour is >= 21, we're in a new session day (use tomorrow's date)
        # If current UTC hour is < 21, we're still in today's session
        if now_utc.hour >= 21:
            # Session starts at 21:00 UTC — next calendar day in UTC terms
            session_day = now_utc.date() + timedelta(days=1)
        else:
            session_day = now_utc.date()
        return session_day

    # ─────────────────────────────────────────────────────────────────────────
    # DRAWDOWN & DAILY LOSS CHECKS
    # ─────────────────────────────────────────────────────────────────────────

    def check_drawdown_limit(self, current_equity: float) -> tuple:
        """
        Returns (allowed: bool, reason: str).
        Checks BOTH trailing drawdown AND daily loss limit.
        """
        if current_equity is None or float(current_equity) <= 0:
            return False, "Invalid current equity (<= 0)."
        current_equity = float(current_equity)

        # FIX: Use NY session day instead of calendar day
        session_day = self._get_ny_session_day()
        if self._session_day_start != session_day:
            is_first_init = self._session_day_start is None
            self.daily_start_equity = current_equity
            self._session_day_start = session_day
            if not is_first_init:
                self.consecutive_losses = 0
            logger.info(f"[RiskAgent] New session day {session_day}. "
                        f"Daily baseline set to ${current_equity:,.2f}")

        # ── Trailing drawdown ──
        if self.equity_peak is None or current_equity > self.equity_peak:
            self.equity_peak = current_equity

        dd_pct = (self.equity_peak - current_equity) / self.equity_peak if self.equity_peak > 0 else 0.0
        if dd_pct >= self.max_account_drawdown:
            msg = (f"🚨 TRAILING DRAWDOWN BREACHED: {dd_pct*100:.2f}% "
                   f"from peak ${self.equity_peak:,.2f}")
            logger.critical(msg)
            self._notify(msg)
            return False, f"Trailing drawdown {dd_pct*100:.1f}% exceeds 5% limit."

        # ── Daily loss limit ──
        if self.daily_start_equity and self.daily_start_equity > 0:
            daily_loss_pct = (self.daily_start_equity - current_equity) / self.daily_start_equity
            if daily_loss_pct >= self.daily_loss_limit:
                msg = (f"🚨 DAILY LOSS LIMIT HIT: -{daily_loss_pct*100:.2f}% "
                       f"this session. Trading paused until next session (21:00 UTC).")
                logger.critical(msg)
                self._notify(msg)
                return False, f"Daily loss limit {daily_loss_pct*100:.1f}% hit."

        # ── Consecutive loss kill switch ──
        if self.consecutive_losses >= self.max_consecutive_losses:
            msg = (f"⚠️ {self.max_consecutive_losses} consecutive losses. "
                   f"Cooling off — no new trades this session.")
            logger.warning(msg)
            self._notify(msg)
            return False, f"{self.max_consecutive_losses} consecutive losses. Cooldown active."

        return True, "OK"

    # ─────────────────────────────────────────────────────────────────────────
    # ATR (Wilder's Smoothed) — unchanged from v9.0
    # ─────────────────────────────────────────────────────────────────────────

    def calculate_atr(self, df: pd.DataFrame, period: int = 14) -> float:
        return wilder_atr(df, period=period)

    # ─────────────────────────────────────────────────────────────────────────
    # POSITION SIZING — unchanged from v9.0
    # ─────────────────────────────────────────────────────────────────────────

    def size_position(self, current_equity: float, entry_price: float,
                      stop_loss_price: float, use_kelly: bool = False,
                      win_rate: float = 0.55,
                      risk_pct: Optional[float] = None) -> float:
        price_risk = abs(entry_price - stop_loss_price)
        if price_risk == 0:
            logger.warning(
                f"[RiskAgent] size_position: price_risk=0 "
                f"(entry={entry_price}, sl={stop_loss_price}) — sizing skipped"
            )
            return 0.0

        # Priority: explicit risk_pct > caller-customized max_risk_per_trade >
        # compounding engine (only when USE_COMPOUNDING=true) > Kelly > default.
        if risk_pct is not None:
            risk_fraction = float(risk_pct)
        elif self.max_risk_per_trade != self._default_max_risk:
            risk_fraction = float(self.max_risk_per_trade)
        elif self._compound and os.environ.get("USE_COMPOUNDING", "false").lower() == "true":
            risk_fraction = self._compound.get_risk_pct(current_equity)
        elif use_kelly and len(self.trade_log) >= 20:
            wins  = [t for t in self.trade_log if t['result'] == 'W']
            loss_ = [t for t in self.trade_log if t['result'] == 'L']
            if wins and loss_:
                avg_win  = np.mean([t['r_multiple'] for t in wins])
                avg_loss = abs(np.mean([t['r_multiple'] for t in loss_]))
                w        = len(wins) / len(self.trade_log)
                rr       = avg_win / avg_loss if avg_loss > 0 else 1.5
                kelly_f  = w - (1 - w) / rr
                risk_fraction = min(max(kelly_f * 0.5, 0.005), self.max_risk_per_trade)
                logger.info(f"[RiskAgent] Kelly fraction={kelly_f:.3f}, using half={risk_fraction:.3f}")
            else:
                risk_fraction = self.max_risk_per_trade
        else:
            risk_fraction = self.max_risk_per_trade

        risk_amount   = current_equity * risk_fraction
        position_size = risk_amount / price_risk
        return round(position_size, 4)

    # ─────────────────────────────────────────────────────────────────────────
    # MAIN VALIDATION GATE
    # ─────────────────────────────────────────────────────────────────────────

    def check_bar_freshness_and_drift(self, bar_time, ref_price: float,
                                      live_price: Optional[float],
                                      direction: str, sl_price: float,
                                      tp_price: Optional[float] = None,
                                      max_bar_age_s: Optional[int] = 900,
                                      max_entry_drift_r: Optional[float] = 0.35,
                                      min_rr: Optional[float] = None) -> tuple[bool, str, float]:
        """Verify latest closed bar isn't stale and live price hasn't drifted away from setup."""
        if max_bar_age_s and max_bar_age_s > 0 and bar_time is not None:
            try:
                bt = pd.Timestamp(bar_time)
                if bt.tzinfo is None:
                    bt = bt.tz_localize("UTC")
                else:
                    bt = bt.tz_convert("UTC")
                age_s = (datetime.now(timezone.utc) - bt.to_pydatetime()).total_seconds()
                if age_s > max_bar_age_s:
                    return False, f"Stale bar ({int(age_s)}s > max {int(max_bar_age_s)}s)", 0.0
            except Exception:
                pass

        if live_price is None or live_price <= 0:
            return True, "OK", 0.0

        sl_dist = abs(float(ref_price) - float(sl_price))
        if sl_dist <= 0:
            return False, "Zero stop-loss distance", 0.0

        drift = abs(float(live_price) - float(ref_price)) / sl_dist
        if max_entry_drift_r and max_entry_drift_r > 0 and drift > max_entry_drift_r:
            return False, f"Entry price drifted {drift:.2f}R > {max_entry_drift_r:.2f}R", drift

        # Re-check R:R using live entry price when trade has an explicit TP
        eff_min_rr = self.min_rr_ratio if min_rr is None else float(min_rr)
        if tp_price and tp_price > 0 and eff_min_rr > 0:
            live_sl_dist = abs(float(live_price) - float(sl_price))
            is_buy = direction in ("buy", "long")
            live_tp_dist = (float(tp_price) - float(live_price)) if is_buy else (float(live_price) - float(tp_price))
            live_rr = (live_tp_dist / live_sl_dist) if live_sl_dist > 0 else 0.0
            if live_rr < eff_min_rr:
                return False, f"Live R:R degraded to {live_rr:.2f}:1 < {eff_min_rr:.2f}:1", drift

        return True, "OK", drift

    def validate_trade_signal(self, current_equity: float, signal: dict,
                               df: pd.DataFrame, confidence_pct: int = 50,
                               risk_pct: Optional[float] = None) -> dict:
        """
        Master trade validation.

        v11.0: Structural SL/TP priority — uses signal's pre-computed stop_loss
        if present (from strategy engine's structure-based levels), falling back
        to the ATR formula only when the signal has no structural levels.

        PREVIOUS BUG: SL and TP were ALWAYS computed as entry ± (atr × sl_mult),
        making actual_rr = sl_mult×rr×atr / (sl_mult×atr) = rr = 2.0 always.
        The 1.5 minimum check was a mathematical identity — it never fired.
        A structural SL placed beyond the signal's natural invalidation point
        could produce a genuinely bad RR that is now correctly caught.

        v10.6: Uses ASSET_PARAMS for sl_mult and rr to match backtest exactly.
        """
        allowed, reason = self.check_drawdown_limit(current_equity)
        if not allowed:
            return {"approved": False, "reason": reason}

        min_conf_req = signal.get("min_confidence_override")
        eff_min_conf = 40 if min_conf_req is None else float(min_conf_req)
        if confidence_pct < eff_min_conf:
            return {
                "approved": False,
                "reason":   f"Setup confidence {confidence_pct}% below {eff_min_conf:.0f}% threshold.",
            }

        direction   = signal.get("action", "").lower()
        entry_price = float(signal.get("price", df['close'].iloc[-1]))
        is_swing    = signal.get("is_swing_trade", False)
        symbol      = signal.get("symbol", "UNKNOWN")

        atr = self.calculate_atr(df)

        # Asset params fallback (used ONLY if strategy didn't provide SL/TP/rules)
        try:
            from config.config import get_asset_params
            asset_p = get_asset_params(symbol)
            sl_mult = asset_p["sl_mult"]
            rr      = asset_p["rr"]
        except Exception:
            sl_mult = 2.0
            rr      = 2.0

        if signal.get("sl_mult_override") is not None:
            sl_mult = float(signal["sl_mult_override"])
        if signal.get("rr_override") is not None:
            rr = float(signal["rr_override"])

        # Override for swing trades only
        if is_swing:
            sl_mult = 3.5
            rr      = 3.0

        allow_no_tp = bool(signal.get("allow_no_fixed_tp", False))
        min_rr_override = signal.get("min_rr_override", "__UNSET__")
        eff_min_rr = self.min_rr_ratio if min_rr_override == "__UNSET__" else (0.0 if min_rr_override is None else float(min_rr_override))

        # ── Structural / Strategy-Declared SL/TP priority ───────────────────────
        structural_sl = signal.get("stop_loss")
        structural_tp = signal.get("take_profit") or signal.get("take_profit_2")

        if structural_sl and structural_sl > 0:
            sl_price = float(structural_sl)
            sl_dist = abs(entry_price - sl_price)
            if structural_tp and structural_tp > 0:
                tp2_price = float(structural_tp)
                tp1_price = (entry_price + sl_dist) if direction in ("buy", "long") else (entry_price - sl_dist)
            elif allow_no_tp:
                # Strategy exits dynamically via exit_signal / trail / channel stop / partial ladder
                tp2_price = None
                tp1_price = None
            else:
                if direction in ("buy", "long"):
                    tp2_price = entry_price + sl_dist * rr
                    tp1_price = entry_price + sl_dist
                else:
                    tp2_price = entry_price - sl_dist * rr
                    tp1_price = entry_price - sl_dist
            source = "structural"
        else:
            if direction in ("buy", "long"):
                sl_price = entry_price - (atr * sl_mult)
                tp2_price = None if allow_no_tp else (entry_price + (atr * sl_mult * rr))
                tp1_price = None if allow_no_tp else (entry_price + (atr * sl_mult * 1.0))
            elif direction in ("sell", "short"):
                sl_price = entry_price + (atr * sl_mult)
                tp2_price = None if allow_no_tp else (entry_price - (atr * sl_mult * rr))
                tp1_price = None if allow_no_tp else (entry_price - (atr * sl_mult * 1.0))
            else:
                return {"approved": False, "reason": f"Invalid direction: '{direction}'"}
            source = "atr_formula"

        if direction not in ("buy", "long", "sell", "short"):
            return {"approved": False, "reason": f"Invalid direction: '{direction}'"}

        sl_dist = abs(entry_price - sl_price)
        if sl_dist <= 0:
            return {"approved": False, "reason": "Stop loss distance must be positive"}

        if tp2_price is not None:
            tp_dist = (tp2_price - entry_price) if direction in ("buy", "long") else (entry_price - tp2_price)
            actual_rr = tp_dist / sl_dist if sl_dist > 0 else 0.0
            if eff_min_rr > 0 and actual_rr < eff_min_rr:
                return {
                    "approved": False,
                    "reason":   (
                        f"RR {actual_rr:.2f}:1 below strategy minimum {eff_min_rr:.2f}:1 "
                        f"(entry={entry_price}, sl={sl_price:.5f}, tp={tp2_price:.5f}, "
                        f"source={source})"
                    ),
                }
        else:
            actual_rr = 0.0

        lot_size        = self.size_position(current_equity, entry_price, sl_price, risk_pct=risk_pct)
        price_risk      = sl_dist
        capital_risked  = round(lot_size * price_risk, 2)
        sl_distance_pct = round(sl_dist / entry_price * 100, 3)

        return {
            "approved":         True,
            "symbol":           symbol,
            "direction":        direction,
            "entry":            round(entry_price, 5),
            "stop_loss":        round(sl_price, 5),
            "take_profit_1":    round(tp1_price, 5) if tp1_price is not None else None,
            "take_profit_2":    round(tp2_price, 5) if tp2_price is not None else None,
            "take_profit":      round(tp2_price, 5) if tp2_price is not None else None,
            "lot_size":         lot_size,
            "rr_ratio":         round(actual_rr, 2),
            "sl_distance_pct":  sl_distance_pct,
            "capital_risked":   capital_risked,
            "atr":              round(atr, 5),
            "atr_value":        atr,
            "sl_multiplier":    sl_mult,
            "confidence_pct":   confidence_pct,
            "sl_source":        source,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # TRADE RESULT LOGGING — unchanged from v9.0
    # ─────────────────────────────────────────────────────────────────────────

    def log_trade_result(self, result: str, r_multiple: float):
        if self._session_day_start is None:
            self._session_day_start = self._get_ny_session_day()
        self.trade_log.append({
            "result":     result,
            "r_multiple": r_multiple,
            "ts":         datetime.now(timezone.utc),
        })

        if result == "L":
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        recent = self.trade_log[-50:]
        if len(recent) >= 10:
            expectancy = np.mean([t['r_multiple'] for t in recent])
            win_rate   = sum(1 for t in recent if t['result'] == 'W') / len(recent)
            logger.info(
                f"[RiskAgent] Expectancy(50)={expectancy:.2f}R | WR={win_rate*100:.1f}%"
            )

    # ─────────────────────────────────────────────────────────────────────────
    # STATS DASHBOARD — unchanged from v9.0
    # ─────────────────────────────────────────────────────────────────────────

    def get_stats(self) -> dict:
        if not self.trade_log:
            return {"trades": 0, "message": "No trades logged yet."}

        recent = self.trade_log[-50:] if len(self.trade_log) >= 50 else self.trade_log
        total  = len(recent)
        wins   = sum(1 for t in recent if t['result'] == 'W')
        r_vals = [t['r_multiple'] for t in recent]

        win_rate      = wins / total * 100
        expectancy    = np.mean(r_vals)
        profit_factor = (
            sum(r for r in r_vals if r > 0) /
            abs(sum(r for r in r_vals if r < 0))
            if any(r < 0 for r in r_vals) else 999
        )

        return {
            "total_trades":       total,
            "win_rate":           f"{win_rate:.1f}%",
            "expectancy_per_R":   f"{expectancy:.2f}R",
            "profit_factor":      f"{profit_factor:.2f}",
            "consecutive_losses": self.consecutive_losses,
            "equity_peak":        self.equity_peak,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────────────────────

    def _notify(self, msg: str):
        if self.telegram:
            try:
                self.telegram.send_message_sync(msg)
            except Exception as e:
                logger.error(f"Telegram notify failed: {e}")
