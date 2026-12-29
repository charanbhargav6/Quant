"""
CRAVE v10.1 - Trading Loop
============================
FIXES vs v10.0 (audit-driven):

  🔧 FIX 3 - ML features now complete (26 fields not 10)
             _log_signal() now calls feature_engineering.extract_features()
             Old inline dict only had 10 fields; 16 were missing entirely,
             making regime classifier training data useless.

  🔧 FIX 4 - Paper equity now used for position sizing
             _get_current_equity() now calls paper_engine.get_equity()
             Was always returning $10,000 starting equity regardless of
             compounding, making position sizes wrong after early trades.
             (Depends on FIX 1 in position_tracker_v10_1.py)

  🔧 FIX 6 - Regime filter integrated directly (not monkey-patch)
             _regime_checked_analyse() is a first-class method called
             from _run_cycle(). The monkey-patch in run_bot_final.py
             was fragile - if method names changed it silently failed open.

  🔧 M2 - Session detection now covers Asian (22:00-02:00 UTC)
           Was: "london" if 7<=h<16 else "ny" - missed Asian entirely.

  🔧 M3 - WebSocket data tried first before REST API
           ws.get_live_ohlcv() → DataAgent().get_ohlcv() fallback.
           WebSocket cache is now actually used in the signal pipeline.

  🔧 M4 - Slippage owned by paper_engine.simulate_fill() only
           Deleted duplicate slippage logic from _paper_execute().
           paper_trading.simulate_fill() does asset-class-aware slippage.
           Old code used pip_size * 2 for everything (wrong for crypto/gold).

  🔧 Audit #9 (send_trade_open exists) - confirmed tg.send_trade_open()
             call is correct; method exists in telegram_interface_v10_1.py.

  🔧 signal_id now passed into positions.open() so ML backfill works.
"""

import logging
import time
import threading
import os
import pandas as pd

import uuid
from datetime import datetime, timezone
from typing import Optional, List

logger = logging.getLogger("crave.trading_loop")

from core.prop_firm_guard import PropFirmGuard
from engines.economic_calendar import EconomicCalendar
from config.config import PROP_FIRM, ACCOUNT_SIZE, CONFIDENCE_GATES


# ── Kill Zone Helper ──────────────────────────────────────────────────────────

def is_in_kill_zone(symbol: str) -> tuple:
    try:
        from config.config import KILL_ZONES
        now_utc  = datetime.now(timezone.utc)
        now_mins = now_utc.hour * 60 + now_utc.minute

        for zone_name, zone_cfg in KILL_ZONES.items():
            instruments = zone_cfg.get("instruments", "all")
            if instruments != "all" and symbol not in instruments:
                continue

            start_h, start_m = map(int, zone_cfg["start_utc"].split(":"))
            end_h,   end_m   = map(int, zone_cfg["end_utc"].split(":"))
            start_mins = start_h * 60 + start_m
            end_mins   = end_h   * 60 + end_m

            # Handle overnight zones (e.g., Asian 23:00–02:00)
            if start_mins > end_mins:
                in_zone = now_mins >= start_mins or now_mins <= end_mins
            else:
                in_zone = start_mins <= now_mins <= end_mins

            if in_zone:
                return True, zone_name

        return False, ""

    except Exception as e:
        logger.debug(f"[Loop] Kill zone check error: {e}")
        return True, "unknown"


def _get_session_name(hour_utc: int) -> str:
    """
    FIX M2: Now includes Asian session.
    Old: "london" if 7<=h<16 else "ny" - missed 22:00-02:00 UTC entirely.
    """
    if hour_utc >= 22 or hour_utc < 2:
        return "asian"
    if 6 <= hour_utc < 12:
        return "london"
    return "ny"


# ── MTF Confluence Gate ───────────────────────────────────────────────────────

def check_mtf_confluence(symbol: str, direction: str, df_1h, df_4h) -> tuple:
    """
    Multi-timeframe gate using 1H and 4H market structure (BOS/CHoCH).
    Returns (is_approved: bool, grade_modifier: Optional[str], reason: str)
    """
    try:
        import pandas as pd
        def _get_struct_dir(df, tf_name):
            if df is None or len(df) < 20:
                return "unknown", f"{tf_name} data unavailable"
            
            window = 3
            highs, lows = [], []
            for i in range(window, len(df) - window):
                if df['high'].iloc[i] == df['high'].iloc[i - window: i + window + 1].max():
                    highs.append((i, df['high'].iloc[i]))
                if df['low'].iloc[i] == df['low'].iloc[i - window: i + window + 1].min():
                    lows.append((i, df['low'].iloc[i]))

            if len(highs) < 2 or len(lows) < 2:
                # EMA21 fallback
                close_p = df['close'].iloc[-1]
                ema21 = df['close'].ewm(span=21, adjust=False).mean().iloc[-1]
                above = close_p > ema21
                d = "bullish" if above else "bearish"
                return d, f"{tf_name} EMA21 {d}"

            last_high = highs[-1][1]
            prev_high = highs[-2][1]
            last_low = lows[-1][1]
            prev_low = lows[-2][1]
            confirmed = df['close'].iloc[-1]

            bullish_bos = confirmed > last_high
            bearish_bos = confirmed < last_low
            choch_bull = confirmed > last_high and prev_high > highs[-1][1]
            choch_bear = confirmed < last_low and prev_low < lows[-1][1]

            hh = last_high > prev_high
            ll = last_low < prev_low
            hl = last_low > prev_low
            lh = last_high < prev_high

            structure_bullish = bullish_bos or choch_bull or (hh and hl)
            structure_bearish = bearish_bos or choch_bear or (ll and lh)

            if structure_bullish and not structure_bearish: return "bullish", f"{tf_name} structure BULLISH"
            if structure_bearish and not structure_bullish: return "bearish", f"{tf_name} structure BEARISH"
            
            # Ranging - fallback to EMA
            ema21 = df['close'].ewm(span=21, adjust=False).mean().iloc[-1]
            above = confirmed > ema21
            d = "bullish" if above else "bearish"
            return d, f"{tf_name} ranging, EMA21 {d}"

        target_dir = "bullish" if direction in ("buy", "long") else "bearish"
        
        dir_1h, reason_1h = _get_struct_dir(df_1h, "1H")
        dir_4h, reason_4h = _get_struct_dir(df_4h, "4H")

        if dir_1h != "unknown" and dir_1h != target_dir:
            if "ranging" in reason_1h:
                return True, "B", f"1H is ranging ({reason_1h}) — downgraded to Grade B"
            return False, None, f"1H structure conflicts ({reason_1h})"
            
        if dir_4h != "unknown" and dir_4h != target_dir:
            return True, "B", f"1H aligns but 4H conflicts ({reason_4h}) — downgraded to Grade B"
            
        return True, None, f"MTF aligns: {reason_1h} + {reason_4h}"

    except Exception as e:
        logger.debug(f"[Loop] MTF gate error: {e}")
        return True, None, "MTF error - passing by default"


def _get_ohlcv_with_ws_fallback(symbol: str,
                                  timeframe: str,
                                  limit: int):
    """
    FIX S8: Use market_data_router as single entry point.
    The router already handles: WS cache → DB cache → primary → fallback.
    No need for a redundant fallback chain here.
    """
    try:
        from data.market_data_router import get_data_router
        df = get_data_router().get_ohlcv(symbol, timeframe, limit=limit)
        if df is not None and len(df) >= 20:
            return df
    except Exception as e:
        logger.debug(f"DataRouter unavailable: {e}")

    # Last resort: direct DataAgent call (only if router module itself fails)
    try:
        from core.data_agent import get_data_agent
        from config.config import get_instrument
        exchange = get_instrument(symbol).get("exchange", "yfinance")
        return get_data_agent().get_ohlcv(
            symbol, exchange=exchange, timeframe=timeframe, limit=limit
        )
    except Exception as e:
        logger.debug(f"[Loop] OHLCV fallback failed {symbol}: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────

class TradingLoop:

    SCAN_INTERVAL_SECS      = 120
    MAX_INSTRUMENTS_PER_DAY = 4

    def __init__(self):
        self._running         = False
        self._thread: Optional[threading.Thread] = None
        self._watchlist:      List[dict] = []
        self._trades_today    = 0
        self._last_trade_date = ""
        self._volatile_override = False
        self._last_bar_ts:    dict = {}   # (strategy_id, symbol, tf) -> pd.Timestamp
        self._last_cycle_wall: float = 0.0
        self._last_health_check_wall: float = 0.0

        guard_account_size = ACCOUNT_SIZE
        self.prop_firm_guard = PropFirmGuard(firm=PROP_FIRM, account_size=guard_account_size)
        self.calendar = EconomicCalendar()

        logger.info(
            f"[TradingLoop] Initialised. Mode: "
            f"{os.environ.get('TRADING_MODE', 'live').upper()}"
        )

    def start(self):
        self._running = True
        try:
            from infra.power_guard import keep_awake
            if os.environ.get("KEEP_AWAKE", "true").lower() == "true":
                keep_awake(True)
        except Exception:
            pass
        self._thread  = threading.Thread(
            target=self._loop, daemon=True, name="CRAVETradingLoop"
        )
        self._thread.start()
        logger.info(f"[TradingLoop] Started. Scanning every {self.SCAN_INTERVAL_SECS}s.")

        # Startup MT5 probe — connect immediately so the dashboard shows real
        # status without waiting for the first trade signal to fire.
        def _probe_mt5():
            try:
                from brokers.mt5_agent import get_mt5
                agent = get_mt5()
                if not agent.is_connected():
                    ok = agent.connect()
                    if ok:
                        info = agent.get_account_info()
                        logger.info(
                            f"[TradingLoop] MT5 startup probe: connected \u2705 "
                            f"account={info.get('login')} equity=${info.get('equity', 0):.2f}"
                        )
                    else:
                        logger.warning(
                            "[TradingLoop] MT5 startup probe: connect() returned False \u2014 "
                            "check MT5_LOGIN, MT5_PASSWORD, MT5_SERVER in .env and that "
                            "terminal.exe is running."
                        )
            except Exception as e:
                logger.warning(f"[TradingLoop] MT5 startup probe error (non-fatal): {e}")

        threading.Thread(target=_probe_mt5, daemon=True, name="MT5StartupProbe").start()

    def stop(self):
        self._running = False
        try:
            from infra.power_guard import keep_awake
            keep_awake(False)
        except Exception:
            pass
        logger.info("[TradingLoop] Stopped.")

    def _next_wakeup_delay(self) -> float:
        """Sleep until the next 1m bar-close boundary (+2s buffer), capped by SCAN_INTERVAL_SECS."""
        if os.environ.get("EVENT_DRIVEN_LOOP", "true").lower() != "true":
            return float(self.SCAN_INTERVAL_SECS)
        now_s = time.time()
        # Wake at 60s bar boundary + 2s settle delay, max SCAN_INTERVAL_SECS
        rem = 60.0 - (now_s % 60.0) + 2.0
        return float(max(5.0, min(float(self.SCAN_INTERVAL_SECS), rem)))

    def _loop(self):
        while self._running:
            try:
                self._run_cycle()
            except Exception as e:
                logger.error(f"[TradingLoop] Cycle error: {e}")
            time.sleep(self._next_wakeup_delay())

    @staticmethod
    def _norm_timeframe(tf: str) -> str:
        t = str(tf or "15m").strip().lower()
        aliases = {
            "m1": "1m", "1m": "1m",
            "m5": "5m", "5m": "5m",
            "m15": "15m", "15m": "15m",
            "m30": "30m", "30m": "30m",
            "h1": "1h", "1h": "1h", "60m": "1h",
            "h4": "4h", "4h": "4h", "240m": "4h",
            "d1": "1d", "1d": "1d", "d": "1d",
        }
        return aliases.get(t, "15m")

    @staticmethod
    def _tf_seconds(tf: str) -> int:
        return {
            "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
            "1h": 3600, "4h": 14400, "1d": 86400,
        }.get(tf, 900)

    @staticmethod
    def _get_live_quote_and_spread(symbol: str, exchange: str, direction: str) -> tuple[Optional[float], Optional[float]]:
        """Return (execution_price, spread_in_price_units) from live tick when available."""
        if exchange == "mt5":
            try:
                from brokers.mt5_agent import get_mt5
                agent = get_mt5()
                if agent.is_connected() and agent._mt5 is not None:
                    mt5_sym = agent._map_symbol(symbol)
                    tick = agent._mt5.symbol_info_tick(mt5_sym)
                    if tick and getattr(tick, "bid", 0) > 0 and getattr(tick, "ask", 0) > 0:
                        px = float(tick.ask) if direction in ("buy", "long") else float(tick.bid)
                        spr = max(0.0, float(tick.ask) - float(tick.bid))
                        return px, spr
            except Exception:
                pass
        try:
            from data.market_data_router import get_data_router
            px = get_data_router().get_live_price(symbol)
            if px and px > 0:
                return float(px), None
        except Exception:
            pass
        return None, None

    def _generate_strategy_signals(self, strat_obj, df_primary: pd.DataFrame, symbol: str,
                                 strat_tf: str, df_1h=None, df_4h=None):
        """Run generate() or generate_with_context() with causally aligned AUX_SYMBOLS."""
        if not hasattr(strat_obj, "uses_context") or not strat_obj.uses_context():
            return strat_obj.generate(df_primary)

        aux_dict = {}
        aux_syms = tuple(getattr(strat_obj, "AUX_SYMBOLS", ()) or ())
        cutoff_ts = None
        if "time" in df_primary.columns and len(df_primary):
            try:
                cutoff_ts = pd.to_datetime(df_primary["time"].iloc[-1], utc=True)
            except Exception:
                cutoff_ts = None

        for asym in aux_syms:
            if not asym or asym == symbol:
                continue
            df_aux = _get_ohlcv_with_ws_fallback(asym, strat_tf, len(df_primary))
            if df_aux is not None and not df_aux.empty:
                if cutoff_ts is not None and "time" in df_aux.columns:
                    try:
                        t_aux = pd.to_datetime(df_aux["time"], utc=True)
                        df_aux = df_aux[t_aux <= cutoff_ts].reset_index(drop=True)
                    except Exception:
                        pass
                aux_dict[asym] = df_aux

        htf = {}
        if df_1h is not None:
            htf["1h"] = df_1h
        if df_4h is not None:
            htf["4h"] = df_4h

        tf_dict = dict(htf)
        aux_tfs = tuple(getattr(strat_obj, "AUX_TIMEFRAMES", ()) or ())
        if aux_tfs:
            from backtesting.pipeline import settings as _ps
            primary_m = int(_ps.BAR_MINUTES_MAP.get(str(strat_tf or "15m").lower(), 15))
            primary_close = (cutoff_ts + pd.Timedelta(minutes=primary_m)) if cutoff_ts is not None else None
            for raw_tf in aux_tfs:
                atf = str(raw_tf or "").strip().lower()
                abm = _ps.BAR_MINUTES_MAP.get(atf)
                if not abm:
                    continue
                if atf == str(strat_tf or "").lower():
                    tf_dict[atf] = df_primary
                    continue
                sub_limit = max(len(df_primary), min(5000, int(len(df_primary) * max(1.0, primary_m / float(abm)))))
                df_sub = _get_ohlcv_with_ws_fallback(symbol, atf, sub_limit)
                if df_sub is not None and not df_sub.empty:
                    if primary_close is not None and "time" in df_sub.columns:
                        try:
                            t_sub = pd.to_datetime(df_sub["time"], utc=True)
                            df_sub = df_sub[(t_sub + pd.Timedelta(minutes=int(abm))) <= primary_close].reset_index(drop=True)
                        except Exception:
                            pass
                    tf_dict[atf] = df_sub
                    if atf in ("1h", "4h", "1d"):
                        htf[atf] = df_sub

        data_ctx = {"aux": aux_dict, "htf": htf, "tf": tf_dict, "symbol": symbol}
        return strat_obj.generate_with_context(df_primary, data_ctx)

    def _process_strategy_open_exit(self, pos: dict, high: float, low: float, current_price: float) -> Optional[tuple[float, str]]:
        """Check strategy-defined open-position exit rules (exit_signal, exit_stop_px, trail, max_hold, eod)."""
        direction = pos.get("direction", "buy")
        is_buy = direction in ("buy", "long")

        # 1) Max hold bars timeout
        max_hold = pos.get("max_hold_bars")
        if max_hold and int(max_hold) > 0 and pos.get("open_time"):
            try:
                opened = datetime.fromisoformat(str(pos["open_time"]).replace("Z", "+00:00"))
                tf_s = self._tf_seconds(self._norm_timeframe(pos.get("timeframe", "15m")))
                bars_elapsed = (datetime.now(timezone.utc) - opened).total_seconds() / max(1, tf_s)
                if bars_elapsed >= int(max_hold):
                    return current_price, "max_hold_bars"
            except Exception:
                pass

        # 2) EOD flatten
        if pos.get("eod_flatten"):
            now_utc = datetime.now(timezone.utc)
            if now_utc.hour == 21 and now_utc.minute >= 55:
                return current_price, "eod_flatten"

        # 3) Live strategy exit_signal / dynamic stop refresh on closed bar
        sid = pos.get("strategy_id")
        if sid and sid not in ("unknown", ""):
            try:
                from backtesting.pipeline.strategies import resolve as _resolve_strat
                tf = self._norm_timeframe(pos.get("timeframe", "15m"))
                df_tf = _get_ohlcv_with_ws_fallback(pos["symbol"], tf, 500)
                if df_tf is not None and len(df_tf) >= 20:
                    strat_obj, _ = _resolve_strat(sid, pos["symbol"])
                    sigs = self._generate_strategy_signals(strat_obj, df_tf, pos["symbol"], tf)
                    ex_arr = getattr(sigs, "exit_signal", None)
                    if ex_arr is not None and len(ex_arr):
                        ex = int(ex_arr[-1])
                        if ex == 2 or (is_buy and ex == 1) or ((not is_buy) and ex == -1):
                            return float(df_tf["close"].iloc[-1]), "strategy_exit_signal"
                    # Causal channel exit stop update
                    es_arr = getattr(sigs, "exit_stop_px", None)
                    if es_arr is not None and len(es_arr):
                        import math
                        new_exit_sl = float(es_arr[-1])
                        if math.isfinite(new_exit_sl) and new_exit_sl > 0:
                            from core.position_tracker import positions
                            cur_sl = float(pos.get("current_sl", 0.0) or 0.0)
                            if (is_buy and new_exit_sl > cur_sl and new_exit_sl < current_price) or (
                                (not is_buy) and (cur_sl <= 0 or new_exit_sl < cur_sl) and new_exit_sl > current_price
                            ):
                                positions.update_sl(pos["trade_id"], new_exit_sl, reason="strategy_exit_stop_px")
                    # Strategy ATR trail ratchet
                    tr_arr = getattr(sigs, "trail_atr_mult", None)
                    tr_mult = pos.get("trail_atr_mult")
                    if tr_arr is not None and len(tr_arr):
                        import math
                        v = float(tr_arr[-1])
                        if math.isfinite(v) and v > 0:
                            tr_mult = v
                    if tr_mult and float(tr_mult) > 0:
                        tr_df = df_tf.tail(20)
                        tr_s = pd.concat([
                            tr_df["high"] - tr_df["low"],
                            (tr_df["high"] - tr_df["close"].shift()).abs(),
                            (tr_df["low"] - tr_df["close"].shift()).abs(),
                        ], axis=1).max(axis=1)
                        atr_now = float(tr_s.ewm(alpha=1.0 / 14, adjust=False).mean().iloc[-1])
                        if atr_now > 0:
                            cand_sl = (current_price - float(tr_mult) * atr_now) if is_buy else (current_price + float(tr_mult) * atr_now)
                            from core.position_tracker import positions
                            positions.update_sl(pos["trade_id"], cand_sl, reason=f"strategy_trail_{tr_mult}atr")
            except Exception as exc:
                logger.debug(f"[TradingLoop] Strategy open-exit hook skip ({sid}): {exc}")
        return None

    def _process_exit_signals(self):
        try:
            from core.position_tracker import positions
            from interfaces.telegram_interface import tg
            
            open_pos = positions.get_all()
            for pos in open_pos:
                if self._reconcile_mt5_closed(pos):
                    continue
                trade_id = pos["trade_id"]
                symbol = pos["symbol"]
                direction = pos["direction"]
                entry = pos["entry_price"]
                current_sl = pos["current_sl"]
                current_tp = pos["current_tp"]
                original_sl = pos.get("original_sl", current_sl)

                # Execute Dynamic TP exit signal immediately (even if 1m feed is temporarily unavailable)
                if pos.get("exit_signal"):
                    reason = pos.get("exit_signal_reason", "Manual Close")
                    df_fb = _get_ohlcv_with_ws_fallback(symbol, "1m", 2) or _get_ohlcv_with_ws_fallback(symbol, "1h", 2)
                    exit_px = float(df_fb['close'].iloc[-1]) if (df_fb is not None and not df_fb.empty) else float(entry)
                    logger.info(f"[TradingLoop] Executing exit signal for {symbol} ({trade_id}) @ {exit_px} ({reason})")
                    try:
                        from brokers.broker_router import get_router
                        get_router().close_position(symbol, pos.get("exchange", ""), ticket=pos.get("mt5_ticket"))
                    except Exception as e:
                        logger.error(f"[TradingLoop] Exit signal live close error: {e}")
                    positions.close(
                        trade_id=trade_id,
                        exit_price=exit_px,
                        r_multiple=pos.get("exit_signal_r", 0.0),
                        outcome="exit_signal",
                    )
                    continue

                df_1m = _get_ohlcv_with_ws_fallback(symbol, "1m", 2)
                if df_1m is None or df_1m.empty:
                    try:
                        from datetime import datetime, timezone
                        last_upd = datetime.fromisoformat(pos["last_updated"])
                        if (datetime.now(timezone.utc) - last_upd).total_seconds() > 7200:
                            logger.warning(f"[TradingLoop] {symbol} stale for >2h, forcing close.")
                            fallback_df = _get_ohlcv_with_ws_fallback(symbol, "1h", 2)
                            if fallback_df is not None and not fallback_df.empty:
                                hit_price = float(fallback_df['close'].iloc[-1])
                            else:
                                hit_price = entry
                            
                            sl_dist = positions.risk_distance(pos) or (entry * 0.001)
                            r_multiple = (hit_price - entry) / sl_dist if direction in ("buy", "long") else (entry - hit_price) / sl_dist
                            
                            try:
                                from brokers.broker_router import get_router
                                get_router().close_position(symbol, pos.get("exchange", ""), ticket=pos.get("mt5_ticket"))
                            except Exception as e:
                                logger.error(f"[TradingLoop] Stale position live close error: {e}")
                            
                            positions.close(
                                trade_id=trade_id, exit_price=hit_price,
                                r_multiple=r_multiple, outcome="stale_force_close"
                            )
                    except Exception as e:
                        logger.error(f"[TradingLoop] Stale position check error: {e}")
                    continue
                    
                current_price = float(df_1m['close'].iloc[-1])
                high = float(df_1m['high'].iloc[-1])
                low = float(df_1m['low'].iloc[-1])

                strat_exit = self._process_strategy_open_exit(pos, high, low, current_price)
                if strat_exit is not None:
                    exit_px, exit_reason = strat_exit
                    sl_dist_ex = positions.risk_distance(pos) or (entry * 0.001)
                    r_mult_ex = (exit_px - entry) / sl_dist_ex if direction in ("buy", "long") else (entry - exit_px) / sl_dist_ex
                    logger.info(f"[TradingLoop] Strategy EXIT ({exit_reason}) for {symbol} @ {exit_px}")
                    try:
                        from brokers.broker_router import get_router
                        get_router().close_position(symbol, pos.get("exchange", ""), ticket=pos.get("mt5_ticket"))
                    except Exception as e:
                        logger.error(f"[TradingLoop] Strategy exit live close error: {e}")
                    positions.close(
                        trade_id=trade_id, exit_price=exit_px,
                        r_multiple=r_mult_ex, outcome=exit_reason,
                    )
                    continue

                sl_dist = positions.risk_distance(pos)
                if sl_dist <= 0:
                    sl_dist = entry * 0.001
                
                # Check Paper and Live trailing SL/TP
                sl_hit = False
                tp_hit = False
                hit_price = current_price
                
                if direction in ("buy", "long"):
                    if low <= current_sl:
                        sl_hit = True
                        hit_price = current_sl
                    elif current_tp and high >= current_tp:
                        tp_hit = True
                        hit_price = current_tp
                else:
                    if high >= current_sl:
                        sl_hit = True
                        hit_price = current_sl
                    elif current_tp and low <= current_tp:
                        tp_hit = True
                        hit_price = current_tp
                        
                if sl_hit:
                    r_multiple = (hit_price - entry) / sl_dist if direction in ("buy", "long") else (entry - hit_price) / sl_dist
                    logger.info(f"[TradingLoop] SL HIT for {symbol} @ {hit_price}")
                    try:
                        from brokers.broker_router import get_router
                        get_router().close_position(symbol, pos.get("exchange", ""), ticket=pos.get("mt5_ticket"))
                    except Exception as e:
                        logger.error(f"[TradingLoop] SL hit live close error: {e}")
                    positions.close(
                        trade_id=trade_id, exit_price=hit_price,
                        r_multiple=r_multiple, outcome="stop_loss"
                    )
                    continue
                    
                if tp_hit:
                    r_multiple = (hit_price - entry) / sl_dist if direction in ("buy", "long") else (entry - hit_price) / sl_dist
                    logger.info(f"[TradingLoop] TP HIT for {symbol} @ {hit_price}")
                    try:
                        from brokers.broker_router import get_router
                        get_router().close_position(symbol, pos.get("exchange", ""), ticket=pos.get("mt5_ticket"))
                    except Exception as e:
                        logger.error(f"[TradingLoop] TP hit live close error: {e}")
                    positions.close(
                        trade_id=trade_id, exit_price=hit_price,
                        r_multiple=r_multiple, outcome="take_profit"
                    )
                    continue
        except Exception as e:
            logger.error(f"[TradingLoop] Error processing exit signals: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # MAIN CYCLE
    # ─────────────────────────────────────────────────────────────────────────

    def _run_cycle(self):
        # Detect host PC sleep gaps (e.g. laptop lid closed while MT5/loop paused)
        try:
            from infra.power_guard import detect_sleep_gap
            gap_s = detect_sleep_gap(self._last_cycle_wall, self.SCAN_INTERVAL_SECS)
            if gap_s > 0:
                logger.warning(f"[TradingLoop] Host sleep/pause gap detected ({gap_s:.0f}s) — refreshing MT5 offset & reconciling positions")
                try:
                    from brokers.mt5_agent import get_mt5
                    mt5_ag = get_mt5()
                    if mt5_ag.is_connected():
                        mt5_ag.refresh_server_offset()
                except Exception:
                    pass
        except Exception:
            pass
        self._last_cycle_wall = time.time()

        self._process_exit_signals()

        # ── v12: Weekend Market Guard ─────────────────────────────────────
        # Forex/Gold/Commodities: CLOSED Fri 22:00 UTC → Sun 22:00 UTC
        # Crypto: trades 24/7 — exempt
        # Without this check, yfinance returns stale Friday prices on
        # Saturday/Sunday, and the bot generates fake signals on dead data.
        now_utc = datetime.now(timezone.utc)
        weekday = now_utc.weekday()  # 0=Mon ... 6=Sun
        hour    = now_utc.hour

        # Saturday all day (weekday=5) or Sunday before 22:00 UTC (weekday=6)
        # or Friday after 22:00 UTC (weekday=4, hour>=22)
        is_forex_closed = (
            weekday == 5 or                          # Saturday
            (weekday == 6 and hour < 22) or           # Sunday before 22:00
            (weekday == 4 and hour >= 22)              # Friday after 22:00
        )

        if is_forex_closed:
            # Only log once per hour to avoid spam
            if not hasattr(self, '_last_weekend_log') or \
               (now_utc - self._last_weekend_log).total_seconds() > 3600:
                logger.info(
                    f"[TradingLoop] 🚫 Markets closed (weekend). "
                    f"Day={now_utc.strftime('%A')} {hour}:00 UTC. "
                    f"Forex/Gold/Commodities paused. Crypto still active."
                )
                self._last_weekend_log = now_utc
            # Skip the entire scan — no point running bias/scanner on stale data
            return

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._last_trade_date:
            self._trades_today    = 0
            self._last_trade_date = today

            # ── FIX B1: Run bias engine on startup / new day ───────────────
            # Bias engine normally runs at 06:30 UTC via scheduler.
            # If bot starts after 06:30 (e.g. 10:36) bias was never computed
            # → bias_score = 0 for ALL instruments → zero trades all day.
            # Fix: always run bias analysis on first cycle of each day.
            try:
                from engines.daily_bias_engine import bias_engine
                from engines.instrument_scanner import scanner
                logger.info("[TradingLoop] New day — running startup bias analysis...")
                bias_engine.run_daily_analysis()
                scanner.run_daily_scan()
                logger.info("[TradingLoop] Startup bias analysis complete.")
            except Exception as e:
                logger.warning(f"[TradingLoop] Startup bias run failed (non-fatal): {e}")

        equity = self._get_current_equity()
        self.prop_firm_guard.update_equity(equity)

        from core.streak_state import streak
        can_trade, reason = streak.can_trade()
        if not can_trade:
            logger.debug(f"[TradingLoop] Gate blocked: {reason}")
            return

        try:
            from infra.node_orchestrator import orchestrator
            if not orchestrator.is_active():
                return
        except Exception:
            pass

        from core.position_tracker import positions
        current_open = positions.count()
        if current_open >= self.MAX_INSTRUMENTS_PER_DAY:
            return

        # ── Gate 5: Portfolio risk engine ─────────────────────────────────
        # Checks total heat, per-market heat, currency exposure.
        # Blocks entry if any limit would be breached.
        # Also triggers emergency SL tightening if heat is elevated.
        try:
            from risk.portfolio_risk_engine import get_portfolio_risk
            pr = get_portfolio_risk()

            # Emergency SL tighten (5-6.5% range)
            pr.tighten_stops_if_overheated()

            # Emergency close (> 6.5%)
            if pr.check_emergency_close():
                logger.warning("[TradingLoop] Emergency close triggered. Skipping new entries.")
                return

        except Exception as e:
            logger.debug(f"[TradingLoop] Portfolio risk check error (non-fatal): {e}")

        self._process_watchlist()

        # ── Gate 4: Filter instruments to enabled markets only ────────────
        # Instruments whose market is disabled in MARKETS config are excluded.
        # This is how you turn US stocks or India on/off without touching
        # individual instrument configs.
        # (Already handled by get_tradeable_symbols() in config.py -
        #  no code change needed here, just documentation.)

        # Gather symbols from active live_ready strategies FIRST so user-added strategies
        # are never silently dropped by scanner filtering, then supplement from scanner.
        scan_symbols: List[tuple[str, dict]] = []
        seen_syms = set()
        try:
            from core.strategy_registry import list_strategies, get_symbol_preset
            for st in list_strategies():
                if not st.get("enabled"):
                    continue
                pbs = st.get("params_by_symbol")
                if isinstance(pbs, dict) and pbs:
                    for sym, pcfg in pbs.items():
                        if not pcfg.get("enabled", True) or not pcfg.get("live_ready", False):
                            continue
                        if sym not in seen_syms:
                            seen_syms.add(sym)
                            scan_symbols.append((sym, {"symbol": sym, "score": 100}))
                    continue
                if not st.get("live_ready"):
                    continue
                for sym in (st.get("instruments") or []):
                    if sym not in seen_syms:
                        seen_syms.add(sym)
                        scan_symbols.append((sym, {"symbol": sym, "score": 100}))
        except Exception:
            pass

        from engines.instrument_scanner import scanner
        tradeable = scanner.get_tradeable_today() or []
        for inst_data in tradeable:
            sym = inst_data["symbol"]
            if sym not in seen_syms:
                seen_syms.add(sym)
                scan_symbols.append((sym, inst_data))

        if not scan_symbols:
            return

        # Periodic strategy live health check & auto-demotion (hourly)
        now_w = time.time()
        if now_w - self._last_health_check_wall >= 3600.0:
            self._last_health_check_wall = now_w
            try:
                from core.feature_toggles import is_enabled as _ft_on
                _health_on = _ft_on("strategy_health_monitor", True)
            except Exception:
                _health_on = True
            if _health_on:
                try:
                    from core.strategy_health import check_all_strategy_health
                    check_all_strategy_health(auto_demote=True)
                except Exception as _he:
                    logger.debug(f"[TradingLoop] Strategy health check skip: {_he}")

        slots_available = self.MAX_INSTRUMENTS_PER_DAY - current_open
        if slots_available <= 0:
            self._run_options_cycle()
            return

        # ── Ranked Batch Evaluation (replaces FIFO slot filling) ──────────
        prepared_candidates: List[dict] = []
        for symbol, inst_data in scan_symbols:
            try:
                from core.strategy_registry import get_strategies_for_symbol
                cand_strats = get_strategies_for_symbol(symbol, only_active=True)
                if cand_strats:
                    if all(positions.has_open_position(symbol, strategy_id=s["id"]) for s in cand_strats):
                        continue
                elif positions.has_open_position(symbol):
                    continue
            except Exception:
                if positions.has_open_position(symbol):
                    continue

            in_kz, kz_name = is_in_kill_zone(symbol)
            if not in_kz:
                kz_name = _get_session_name(datetime.now(timezone.utc).hour)
                logger.info(f"[TradingLoop] {symbol}: Outside kill zone — running analysis ({kz_name})")

            cands = self._regime_checked_collect(symbol, kz_name, scanner_score=float(inst_data.get("score", 50)))
            if cands:
                prepared_candidates.extend(cands)

        # Rank all ready candidates globally by composite quality score descending
        prepared_candidates.sort(key=lambda c: c.get("rank_score", 0.0), reverse=True)
        for cand in prepared_candidates:
            if slots_available <= 0:
                break
            res = self._execute_prepared_candidate(cand)
            if res and res.get("executed"):
                slots_available -= 1

        self._run_options_cycle()

    def _run_options_cycle(self):
        """
        Options signal check. Runs after regular SMC signal check.
        Only active when MARKETS["options"]["enabled"] = True.
        """
        from config.config import is_market_enabled
        if not is_market_enabled("options"):
            return

        from config.config import get_symbols_for_market
        option_symbols = get_symbols_for_market("options")
        if not option_symbols:
            return

        try:
            from options.options_engine import get_options_engine

            # Use NIFTY and BANKNIFTY as primary options candidates
            for symbol in ["NIFTY_FUT", "BANKNIFTY_FUT"]:
                from core.data_agent import get_data_agent
                df = get_data_agent().get_ohlcv(symbol, exchange="zerodha", timeframe="1h", limit=100)
                if df is None or len(df) < 20:
                    continue

                # Get SMC direction if any signal exists
                smc_direction = None
                try:
                    from engines.daily_bias_engine import bias_engine
                    bias = bias_engine.get_bias(symbol)
                    if bias and bias.get("bias") != "NO_TRADE":
                        smc_direction = ("buy"
                                         if bias.get("bias") == "BUY"
                                         else "sell")
                except Exception:
                    pass

                strategy = get_options_engine().select_strategy(
                    symbol, df, smc_direction
                )
                if strategy:
                    logger.info(
                        f"[TradingLoop] Options signal: "
                        f"{strategy['name']} on {strategy['symbol']}"
                    )
                    # Send to Telegram for manual review (options require
                    # human confirmation until auto-execution is validated)
                    self._notify_options_signal(strategy)

        except Exception as e:
            logger.error(f"[TradingLoop] Options cycle error: {e}")

    def _notify_options_signal(self, strategy: dict):
        """Send options signal to Telegram for review."""
        try:
            from interfaces.telegram_interface import tg
            strikes = strategy.get("strikes", {})
            strike_str = " | ".join(f"{k}={v}" for k, v in strikes.items()
                                     if isinstance(v, (int, float)))
            tg.send(
                f"⚙️ <b>OPTIONS SIGNAL</b>\n"
                f"Strategy : {strategy['name'].upper()}\n"
                f"Symbol   : {strategy['symbol']}\n"
                f"Spot     : {strategy.get('spot', '?')}\n"
                f"Strikes  : {strike_str}\n"
                f"DTE      : {strategy.get('dte', '?')}\n"
                f"IV Rank  : {strategy.get('iv_rank', '?')}\n"
                f"Regime   : {strategy.get('regime', '?')}\n"
                f"Reason   : {strategy.get('reason', '?')}\n\n"
                f"⚠️ Manual confirmation required.\n"
                f"Reply /options_confirm to execute."
            )
        except Exception:
            pass

    # ─────────────────────────────────────────────────────────────────────────
    # FIX 6 - Regime check integrated directly
    # ─────────────────────────────────────────────────────────────────────────

    def _regime_checked_collect(self, symbol: str,
                                kz_name: str = "",
                                scanner_score: float = 50.0) -> List[dict]:
        """Run Calendar, PropFirm, and Regime gates and return ranked trade candidates."""
        blackout_status = self.calendar.is_blackout_now(symbol)
        if blackout_status.get("blackout"):
            logger.info(f"[TradingLoop] {symbol}: Blocked by Economic Calendar - {blackout_status.get('reason')}")
            return []

        guard_result = self.prop_firm_guard.check_trade(risk_pct=1.0, symbol=symbol)
        if not guard_result["allowed"]:
            logger.info(f"[TradingLoop] {symbol}: Prop Firm Guard blocked: {guard_result['reason']}")
            return []

        prop_risk_multiplier = guard_result["scaled_risk_pct"]
        try:
            ev_scale = float(self.calendar.get_event_volatility_scale(symbol))
            if ev_scale > 0:
                prop_risk_multiplier *= ev_scale
        except Exception:
            pass

        regime = "UNKNOWN"
        try:
            from ml.regime_classifier import regime_model
            df_1h = _get_ohlcv_with_ws_fallback(symbol, "1h", 100)
            if df_1h is not None:
                regime = regime_model.predict(symbol, df_1h)
                self._volatile_override = regime_model.should_reduce_size(regime)
            else:
                self._volatile_override = False
        except Exception as e:
            logger.debug(f"[TradingLoop] Regime check error (non-fatal): {e}")
            self._volatile_override = False

        if self._volatile_override:
            prop_risk_multiplier *= 0.5

        from core.strategy_registry import get_strategies_for_symbol, get_strategy_for_symbol
        try:
            matching_strats = get_strategies_for_symbol(symbol, only_active=True)
        except Exception:
            matching_strats = []
        if not matching_strats:
            single = get_strategy_for_symbol(symbol, only_active=True)
            matching_strats = [single] if single else []

        cands: List[dict] = []
        for active_strat in matching_strats:
            cand = self._prepare_trade_candidate(
                symbol, active_strat, kz_name, prop_risk_multiplier,
                regime=regime, scanner_score=scanner_score,
            )
            if cand is not None:
                cands.append(cand)
        return cands

    def _regime_checked_analyse(self, symbol: str,
                                  kz_name: str = "") -> Optional[dict]:
        """Single-symbol gate + immediate execution wrapper (used by watchlist/tests)."""
        cands = self._regime_checked_collect(symbol, kz_name)
        if not cands:
            logger.info(f"[TradingLoop] {symbol}: No live setup found. Skipping.")
            return None
        cands.sort(key=lambda c: c.get("rank_score", 0.0), reverse=True)
        for cand in cands:
            res = self._execute_prepared_candidate(cand)
            if res and res.get("executed"):
                return res
        return None

    def _reconcile_mt5_closed(self, pos: dict) -> bool:
        """Close local position tracker record if broker already closed its MT5 ticket."""
        if pos.get("exchange") != "mt5" or not pos.get("mt5_ticket"):
            return False
        try:
            from brokers.mt5_agent import get_mt5
            mt5_agent = get_mt5()
            if not mt5_agent or not mt5_agent.is_connected():
                return False
            mt5_raw = mt5_agent._mt5
            if not mt5_raw:
                return False
            ticket = int(pos["mt5_ticket"])
            open_on_broker = mt5_raw.positions_get(ticket=ticket)
            # Only act if MT5 returned an empty tuple/list (not None on IPC error)
            if open_on_broker is None or len(open_on_broker) > 0:
                return False
            # Look up closing OUT deal for this position in MT5 history
            from core.position_tracker import positions
            exit_px = float(pos.get("entry_price", 0.0) or 0.0)
            outcome = "broker_closed"
            deals = mt5_agent.get_closed_trades(days=30) or []
            for d in deals:
                if int(d.get("position_id", 0) or 0) == ticket or int(d.get("ticket", 0) or 0) == ticket:
                    exit_px = float(d.get("exit_price", exit_px) or exit_px)
                    cc = str(d.get("close_comment", "")).lower()
                    if "[tp" in cc:
                        outcome = "take_profit"
                    elif "[sl" in cc:
                        outcome = "stop_loss"
                    else:
                        outcome = "win" if (d.get("profit", 0) or 0) > 0 else "loss"
                    break
            entry = float(pos.get("entry_price", 0.0) or 0.0)
            from core.position_tracker import PositionTracker as _PT
            sl_dist = _PT.risk_distance(pos) or (entry * 0.001)
            r_mult = ((exit_px - entry) / sl_dist) if pos.get("direction") in ("buy", "long") else ((entry - exit_px) / sl_dist)
            # Reconcile net profit (including commission, swap, fee) into outcome metadata
            net_pnl_usd = None
            for d in deals:
                if int(d.get("position_id", 0) or 0) == ticket or int(d.get("ticket", 0) or 0) == ticket:
                    net_pnl_usd = d.get("net_profit")
                    if net_pnl_usd is None:
                        net_pnl_usd = float(d.get("profit", 0) or 0) + float(d.get("commission", 0) or 0) + float(d.get("swap", 0) or 0) + float(d.get("fee", 0) or 0)
                    risk_usd = float(pos.get("capital_risked", 0) or 0)
                    if risk_usd > 0 and net_pnl_usd is not None:
                        r_mult = float(net_pnl_usd) / risk_usd
                    break
            positions.close(
                trade_id=pos["trade_id"],
                exit_price=exit_px,
                r_multiple=round(r_mult, 4),
                outcome=outcome,
            )
            try:
                from core.database_manager import db
                db.record_tca(
                    symbol=pos["symbol"],
                    direction=pos.get("direction", "buy"),
                    expected_price=float(pos.get("current_tp") if outcome == "take_profit" and pos.get("current_tp") else (pos.get("current_sl") if outcome == "stop_loss" and pos.get("current_sl") else exit_px)),
                    fill_price=float(exit_px),
                    side="exit",
                    trade_id=pos["trade_id"],
                    signal_id=pos.get("signal_id"),
                    strategy_id=pos.get("strategy_id"),
                    risk_dist=sl_dist,
                    exchange=pos.get("exchange"),
                )
            except Exception:
                pass
            logger.info(f"[TradingLoop] Reconciled closed MT5 position {pos['symbol']} (#{ticket}) → {outcome} ({r_mult:+.2f}R)")
            return True
        except Exception as e:
            logger.debug(f"[TradingLoop] MT5 close reconcile skip: {e}")
            return False

    def _analyse_and_execute(self, symbol: str,
                              kz_name: str = "",
                              prop_risk_multiplier: float = 1.0) -> Optional[dict]:
        logger.info(f"[TradingLoop] Analysing {symbol} ({kz_name})...")

        # Resolve ALL enabled live-ready strategies for this symbol (supports 2+ strategies per account/symbol)
        from core.strategy_registry import get_strategies_for_symbol, get_strategy_for_symbol, is_live_ready
        try:
            matching_strats = get_strategies_for_symbol(symbol, only_active=True)
        except Exception:
            matching_strats = []
        if not matching_strats:
            single = get_strategy_for_symbol(symbol, only_active=True)
            matching_strats = [single] if single else []
        if not matching_strats:
            logger.info(f"[TradingLoop] {symbol}: No enabled live-ready strategy — skipping")
            return None

        executed_results = []
        for active_strat in matching_strats:
            res = self._evaluate_single_strategy(symbol, active_strat, kz_name, prop_risk_multiplier)
            if res and res.get("executed"):
                executed_results.append(res)
        return executed_results[0] if executed_results else None

    def _evaluate_single_strategy(self, symbol: str, active_strat: dict,
                                  kz_name: str = "",
                                  prop_risk_multiplier: float = 1.0) -> Optional[dict]:
        cand = self._prepare_trade_candidate(symbol, active_strat, kz_name, prop_risk_multiplier)
        if cand is None:
            return None
        return self._execute_prepared_candidate(cand)

    def _prepare_trade_candidate(self, symbol: str, active_strat: dict,
                                 kz_name: str = "",
                                 prop_risk_multiplier: float = 1.0,
                                 regime: str = "UNKNOWN",
                                 scanner_score: float = 50.0) -> Optional[dict]:
        from core.strategy_registry import is_live_ready, get_symbol_preset, get_symbol_timeframe
        strategy_id_for_signal = active_strat["id"]
        try:
            _live_ok = is_live_ready(strategy_id_for_signal, symbol=symbol)
        except TypeError:
            _live_ok = is_live_ready(strategy_id_for_signal)
        if not _live_ok:
            logger.info(f"[TradingLoop] {symbol}: Strategy '{strategy_id_for_signal}' disabled or not live-ready for {symbol} — skipping")
            return None

        # Per-(strategy, symbol) uniqueness + per-strategy max_positions check
        try:
            from core.position_tracker import positions
            if positions.has_open_position(symbol, strategy_id=strategy_id_for_signal):
                logger.info(f"[TradingLoop] {symbol}: strategy '{strategy_id_for_signal}' already has open position — skipping")
                return None
            max_pos = int(active_strat.get("max_positions") or 1)
            if max_pos > 0 and positions.count(strategy_id=strategy_id_for_signal) >= max_pos:
                logger.info(f"[TradingLoop] {symbol}: strategy '{strategy_id_for_signal}' reached max_positions={max_pos} — skipping")
                return None
        except Exception as e:
            logger.error(f"[TradingLoop] Position uniqueness check failed: {e!r}")
            return None

        # Resolve strategy object FIRST so its own timeframe, rules, TP/SL, and gates drive everything
        try:
            from backtesting.pipeline.strategies import resolve as _resolve_strat
            strat_obj, _ = _resolve_strat(strategy_id_for_signal, symbol)
        except Exception as _re:
            logger.warning(f"[TradingLoop] {symbol}: Strategy '{strategy_id_for_signal}' resolve failed: {_re}")
            return None

        raw_tf = get_symbol_timeframe(active_strat, symbol, getattr(strat_obj, "TIMEFRAME", "15m"))
        strat_tf = self._norm_timeframe(raw_tf)
        df_primary = _get_ohlcv_with_ws_fallback(symbol, strat_tf, 500)
        if df_primary is None or len(df_primary) < 60:
            logger.warning(f"[TradingLoop] Insufficient {strat_tf} data for {symbol}")
            return None

        # Bar-close deduplication watermark: do not re-score the same closed bar repeatedly
        last_bar_time = df_primary["time"].iloc[-1] if "time" in df_primary.columns else None
        wm_key = (strategy_id_for_signal, symbol, strat_tf)
        if last_bar_time is not None and self._last_bar_ts.get(wm_key) == str(last_bar_time):
            logger.debug(f"[TradingLoop] {symbol} {strat_tf}: bar {last_bar_time} already evaluated — skipping")
            return None
        if last_bar_time is not None:
            self._last_bar_ts[wm_key] = str(last_bar_time)

        gate_policy = getattr(strat_obj, "GATE_POLICY", active_strat.get("gate_policy", "legacy"))
        is_agnostic = (str(gate_policy).lower() == "agnostic")
        exec_rules = {
            **(dict(getattr(strat_obj, "EXECUTION_RULES", {}) or {})),
            **(dict(active_strat.get("execution_rules") or {})),
        }
        strat_partial_stages = active_strat.get("partial_stages")
        if strat_partial_stages is None:
            strat_partial_stages = getattr(strat_obj, "PARTIAL_STAGES", None)

        df_1h = df_primary if strat_tf == "1h" else _get_ohlcv_with_ws_fallback(symbol, "1h", 250)
        df_4h = df_primary if strat_tf == "4h" else _get_ohlcv_with_ws_fallback(symbol, "4h", 60)

        # Unified dynamic execution for all live-ready Strategy subclasses (uploaded or registered)
        import math
        try:
            sigs = self._generate_strategy_signals(
                strat_obj, df_primary, symbol, strat_tf, df_1h=df_1h, df_4h=df_4h
            )
            last_dir = int(sigs.direction[-1]) if len(sigs.direction) else 0
            if last_dir == 0:
                return None

            def _opt_pos(arr):
                if arr is None or len(arr) == 0:
                    return None
                v = float(arr[-1])
                return v if (math.isfinite(v) and v > 0) else None

            def _opt_float(arr):
                if arr is None or len(arr) == 0:
                    return None
                v = float(arr[-1])
                return v if math.isfinite(v) else None

            sig_risk_dist = _opt_pos(getattr(sigs, "risk_dist", None))
            sig_tp_dist = _opt_pos(getattr(sigs, "tp_dist", None))
            sig_trail_mult = _opt_pos(getattr(sigs, "trail_atr_mult", None))
            sig_exit_stop_px = _opt_pos(getattr(sigs, "exit_stop_px", None))
            sig_max_hold = _opt_pos(getattr(sigs, "max_hold_bars", None))
            sig_eod_arr = getattr(sigs, "eod_flatten", None)
            sig_eod = bool(int(sig_eod_arr[-1]) != 0) if (sig_eod_arr is not None and len(sig_eod_arr)) else bool(getattr(strat_obj, "EOD_FLATTEN", False))
            sig_otype_arr = getattr(sigs, "order_type", None)
            sig_otype_code = int(sig_otype_arr[-1]) if (sig_otype_arr is not None and len(sig_otype_arr)) else 0
            sig_order_type = {0: "market", 1: "limit", 2: "stop"}.get(sig_otype_code, "market")
            sig_limit_px = _opt_pos(getattr(sigs, "limit_price", None))
            sig_size_mult = _opt_pos(getattr(sigs, "size_mult", None)) or 1.0
            if exec_rules.get("use_meta_labeler", False):
                try:
                    from ml.meta_labeler import MetaLabeler
                    _ml = MetaLabeler()
                    if _ml.model is not None:
                        _prob, _ml_mult = _ml.predict_bet_size(df_primary, signal_dir=last_dir)
                        sig_size_mult = round(float(sig_size_mult) * float(_ml_mult), 4)
                except Exception as _mlx:
                    logger.debug(f"[TradingLoop] MetaLabeler skip: {_mlx}")

            g_rank = int(sigs.grade[-1]) if len(sigs.grade) else 1
            g_label = {3: "A+", 2: "A", 1: "B+"}.get(g_rank, "B")
            conf_raw = float(sigs.conf[-1]) if (len(sigs.conf) and float(sigs.conf[-1]) > 0) else (100.0 if is_agnostic else 60.0)
            bar_close_px = float(df_primary["close"].iloc[-1])

            context = {
                "Confidence_Pct":  conf_raw,
                "Structure_Score": f"Grade {g_label}",
                "Macro_Trend":     "Bullish" if last_dir > 0 else "Bearish",
                "Current_Price":   bar_close_px,
                "signal_time":     last_bar_time,
                "Is_Swing_Trade":  False,
                "Liquidity_Sweep": {"sweep_detected": False},
                "Order_Blocks":    [],
            }
        except Exception as _se:
            logger.warning(f"[TradingLoop] {symbol}: Strategy '{strategy_id_for_signal}' dispatch failed: {_se}")
            return None

        if "error" in context:
            return None

        confidence    = context.get("Confidence_Pct", 0)
        grade_str     = context.get("Structure_Score", "B+")
        macro_trend   = context.get("Macro_Trend", "Unknown")
        current_price = context.get("Current_Price", df_primary['close'].iloc[-1])
        direction     = "buy" if macro_trend == "Bullish" else "sell"

        # ── Gate Enforcement Strictly Respects Strategy GATE_POLICY & EXECUTION_RULES ──
        use_bias = bool(exec_rules.get("use_bias", not is_agnostic))
        use_mtf = bool(exec_rules.get("use_mtf", not is_agnostic))
        use_legacy_gates = bool(exec_rules.get("use_legacy_gates", not is_agnostic))

        if use_bias:
            from engines.daily_bias_engine import bias_engine
            bias_data = bias_engine.get_bias(symbol)
            bias_dir  = bias_data.get("bias", "NO_TRADE") if bias_data else "NO_TRADE"
            if bias_dir in ("BUY", "SELL"):
                expected_dir = "buy" if bias_dir == "BUY" else "sell"
                if direction != expected_dir:
                    if grade_str in ("Grade A+", "A+", "A", "Grade A") and confidence >= 80:
                        logger.info(f"[TradingLoop] {symbol}: High confidence {grade_str} overrides bias conflict")
                    else:
                        self._log_signal(symbol, "skip",
                                         f"Bias conflict: bias={bias_dir} signal={direction}",
                                         confidence, grade_str, context, df_1h=df_primary)
                        return None
            elif bias_dir == "NO_TRADE":
                if not bias_engine.is_tradeable_today(symbol, direction):
                    self._log_signal(symbol, "skip",
                                     f"Bias=NO_TRADE for {symbol} today",
                                     confidence, grade_str, context, df_1h=df_primary)
                    return None

        grade = None
        for g in ("A+", "A", "B+", "B"):
            if g in grade_str:
                grade = g
                break
        if grade is None:
            grade = "B+"

        from config.config import get_asset_params, RISK as _RISK_CFG
        asset_p = get_asset_params(symbol)

        if use_legacy_gates:
            asset_min_grade = asset_p.get("min_grade", "B+")
            allowed_grades = {"A+": ["A+"], "A": ["A+", "A"], "B+": ["A+", "A", "B+"]}
            if grade not in allowed_grades.get(asset_min_grade, ["A+", "A", "B+"]):
                logger.info(f"[TradingLoop] {symbol}: Grade {grade} rejected (min required: {asset_min_grade})")
                return None

            asset_min_conf = asset_p.get("min_conf", 50)
            inst_conf_gate = CONFIDENCE_GATES.get(symbol, CONFIDENCE_GATES.get("default", 0.50)) * 100
            min_conf = float(exec_rules.get("min_confidence", max(asset_min_conf, inst_conf_gate)))
            if confidence < min_conf:
                logger.info(f"[TradingLoop] {symbol}: Confidence {confidence}% below gate {min_conf}%")
                return None
        elif exec_rules.get("min_confidence") is not None:
            strat_min_conf = float(exec_rules["min_confidence"])
            if confidence < strat_min_conf:
                logger.info(f"[TradingLoop] {symbol}: Confidence {confidence}% below strategy min {strat_min_conf}%")
                return None

        if use_mtf and df_1h is not None and df_4h is not None:
            mtf_ok, mtf_modifier, mtf_reason = check_mtf_confluence(symbol, direction, df_1h, df_4h)
            if not mtf_ok:
                self._log_signal(symbol, "skip", f"MTF conflict: {mtf_reason}",
                                 confidence, grade_str, context, df_1h=df_primary)
                return None
            if mtf_modifier and grade in ("A+", "A", "B+"):
                grade = mtf_modifier
                grade_str = f"Grade {grade}"

        # ── Zone 1: Order Flow Delta Confirmation ─────────────────────────
        # If price is at an OB, check delta confirms the direction.
        # Dead OBs have negative delta at the level — skip them.
        try:
            from intelligence.order_flow import (
                check_delta_confirmation
            )
            obs = context.get("Order_Blocks", [])
            if obs:
                ob_zone = obs[0].get("zone", [0, 0])
                if ob_zone[0] > 0:
                    df_5m = _get_ohlcv_with_ws_fallback(symbol, "5m", 50)
                    if df_5m is None or len(df_5m) < 10:
                        logger.info(f"[TradingLoop] {symbol}: Delta gate WAIT — no usable 5m feed")
                        return None
                    delta_check = check_delta_confirmation(
                        df_5m, ob_zone, direction
                    )
                    if delta_check.get("signal") in ("SKIP", "WAIT"):
                        logger.info(
                            f"[TradingLoop] {symbol}: "
                            f"Delta gate ({delta_check.get('signal')}) — {delta_check['reason']}"
                        )
                        # No real/confirmed delta means no entry. The
                        # OHLCV approximation is evidence, not a substitute
                        # for an unavailable footprint feed.
                        return None
        except Exception as e:
            logger.warning(f"[TradingLoop] Delta gate error — rejecting signal: {e}")
            return None

        # ── Zone 2: Jarvis Sentiment Override ────────────────────────────
        # Check macro narrative before executing signal (disabled by default to save LLM tokens).
        self._jarvis_half_size = False
        if os.environ.get("ENABLE_JARVIS_SENTIMENT", "false").lower() == "true":
            try:
                from intelligence.jarvis_llm import get_jarvis
                jarvis = get_jarvis()
                if jarvis.is_ready():
                    override = jarvis.get_sentiment_override(symbol, direction)
                    action   = override.get("action", "PROCEED")
                    if action == "NO_TRADE":
                        logger.info(
                            f"[TradingLoop] {symbol}: Jarvis veto — {override['reason']}"
                        )
                        return None
                    elif action == "HALF_SIZE":
                        self._jarvis_half_size = True
                        logger.info(
                            f"[TradingLoop] {symbol}: Jarvis half-size — "
                            f"{override['reason']}"
                        )
            except Exception as e:
                logger.debug(f"[TradingLoop] Jarvis check error (non-fatal): {e}")
                self._jarvis_half_size = False

        # Pre-calculate risk % honoring strategy's stored risk_per_trade + Signals.size_mult
        from core.risk_agent import RiskAgent
        from core.streak_state import streak

        _sym_preset = get_symbol_preset(active_strat, symbol)
        if _sym_preset and _sym_preset.get("risk_per_trade") is not None:
            risk_pct = float(_sym_preset["risk_per_trade"]) * float(sig_size_mult)
        elif active_strat.get("risk_per_trade") is not None:
            risk_pct = float(active_strat["risk_per_trade"]) * float(sig_size_mult)
        elif exec_rules.get("risk_per_trade") is not None:
            risk_pct = float(exec_rules["risk_per_trade"]) * 100.0 * float(sig_size_mult)
        else:
            risk_pct = streak.get_current_risk_pct(grade) * float(sig_size_mult)
        
        # If volatile regime → halve size
        if getattr(self, "_volatile_override", False):
            risk_pct = round(risk_pct * 0.5, 4)
            logger.info(
                f"[TradingLoop] {symbol}: Volatile regime - "
                f"size halved to {risk_pct:.2f}%"
            )
        
        # If Jarvis flagged half-size (sentiment conflict)
        if getattr(self, "_jarvis_half_size", False):
            risk_pct = round(risk_pct * 0.5, 4)
            logger.info(
                f"[TradingLoop] {symbol}: Jarvis override - "
                f"size halved to {risk_pct:.2f}%"
            )

        # Apply Prop Firm scaling
        if prop_risk_multiplier != 1.0:
            risk_pct = round(risk_pct * prop_risk_multiplier, 4)
            logger.info(f"[TradingLoop] {symbol}: Prop Firm guard scaled risk by {prop_risk_multiplier}x to {risk_pct}%")

        # Apply empirical correlation size adjustment (0.5x on moderate corr; 0.7x same-symbol multi-strategy)
        corr_scale = 1.0
        try:
            import inspect as _insp
            from risk.portfolio_risk_engine import get_portfolio_risk
            pr = get_portfolio_risk()

            def _call_pr(fn, *args):
                try:
                    sig_p = _insp.signature(fn).parameters
                    if "strategy_id" in sig_p or any(p.kind == _insp.Parameter.VAR_KEYWORD for p in sig_p.values()):
                        return fn(*args, strategy_id=strategy_id_for_signal)
                except Exception:
                    pass
                return fn(*args)

            if hasattr(pr, "get_size_adjustment"):
                corr_scale, corr_msg = _call_pr(pr.get_size_adjustment, symbol, direction)
                if 0.0 < corr_scale < 1.0:
                    risk_pct = round(risk_pct * corr_scale, 4)
                    logger.info(f"[TradingLoop] {symbol}: {corr_msg} -> risk={risk_pct:.2f}%")
            pr_ok, pr_reason = _call_pr(pr.can_add_position, symbol, risk_pct, direction)
            if not pr_ok:
                logger.info(f"[TradingLoop] {symbol}: Portfolio gate - {pr_reason}")
                self._log_signal(symbol, "skip", f"Portfolio: {pr_reason}",
                                 confidence, grade_str, context, df_1h=df_primary)
                return None
        except Exception as e:
            logger.error(
                f"[TradingLoop] {symbol}: Portfolio gate raised "
                f"{type(e).__name__}: {e!r} — failing closed, skipping trade",
                exc_info=True,
            )
            self._log_signal(symbol, "skip",
                             f"Portfolio gate error: {type(e).__name__}: {e}",
                             confidence, grade_str, context, df_1h=df_primary)
            return None

        risk_agent = RiskAgent()

        equity = self._get_current_equity()

        # Live quote check for freshness + entry price drift + spread before order sizing
        exchange_name = self._get_exchange_for(symbol)
        live_px, live_spread = self._get_live_quote_and_spread(symbol, exchange_name, direction)
        entry_ref = sig_limit_px if (sig_order_type in ("limit", "stop") and sig_limit_px) else (live_px or current_price)

        # Strategy-exact SL/TP construction (NO hardcoded TP/RR overrides if strategy specifies its own)
        strat_sl_px = None
        if sig_risk_dist:
            strat_sl_px = (entry_ref - sig_risk_dist) if direction == "buy" else (entry_ref + sig_risk_dist)

        strat_tp_px = None
        if sig_tp_dist:
            strat_tp_px = (entry_ref + sig_tp_dist) if direction == "buy" else (entry_ref - sig_tp_dist)

        uses_dynamic_exit = bool(
            sig_trail_mult or sig_exit_stop_px or sig_max_hold or sig_eod
            or (strat_partial_stages is not None and len(strat_partial_stages) > 0)
            or exec_rules.get("allow_no_fixed_tp", False)
        )
        # If agnostic strategy omits tp_dist (e.g. signal-exit or custom partial ladder), do NOT invent a hardcoded TP/RR!
        allow_no_fixed_tp = bool(sig_tp_dist is None and (is_agnostic or uses_dynamic_exit))
        min_rr_override = exec_rules.get("min_rr", 0.0 if (is_agnostic and sig_tp_dist is None) else (None if not is_agnostic else 0.0))

        signal_dict = {
            "action":                  direction,
            "price":                   entry_ref,
            "symbol":                  symbol,
            "stop_loss":               strat_sl_px,
            "take_profit":             strat_tp_px,
            "is_swing_trade":          context.get("Is_Swing_Trade", False),
            "sl_mult_override":        exec_rules.get("sl_mult"),
            "rr_override":             exec_rules.get("rr"),
            "min_rr_override":         min_rr_override,
            "allow_no_fixed_tp":       allow_no_fixed_tp,
            "min_confidence_override": exec_rules.get("min_confidence", 0.0 if is_agnostic else None),
        }

        validated = risk_agent.validate_trade_signal(
            current_equity = equity,
            signal         = signal_dict,
            df             = df_primary,
            confidence_pct = confidence,
            risk_pct       = risk_pct / 100.0,
        )

        if not validated.get("approved"):
            self._log_signal(symbol, "skip", f"Risk: {validated.get('reason')}",
                             confidence, grade_str, context, df_1h=df_primary)
            return None

        # Pre-trade freshness + live price-drift + live-R:R gate (only for market orders)
        if sig_order_type == "market":
            max_age_s = int(exec_rules.get("max_bar_age_s") or _RISK_CFG.get("max_bar_age_s") or max(2 * self._tf_seconds(strat_tf), 600))
            max_drift_r = float(exec_rules.get("max_entry_drift_r", _RISK_CFG.get("max_entry_drift_r", 0.35)))
            fresh_ok, fresh_reason, _ = risk_agent.check_bar_freshness_and_drift(
                bar_time=last_bar_time,
                ref_price=current_price,
                live_price=live_px,
                direction=direction,
                sl_price=validated["stop_loss"],
                tp_price=validated.get("take_profit_2"),
                max_bar_age_s=max_age_s,
                max_entry_drift_r=max_drift_r,
                min_rr=min_rr_override,
            )
            if not fresh_ok:
                logger.info(f"[TradingLoop] {symbol}: Freshness/Drift gate rejected — {fresh_reason}")
                self._log_signal(symbol, "skip", f"Drift/Freshness: {fresh_reason}",
                                 confidence, grade_str, context, df_1h=df_primary)
                return None

        max_spread = exec_rules.get("max_spread_px") or active_strat.get("max_spread_px")
        if max_spread and live_spread is not None and live_spread > float(max_spread):
            logger.info(f"[TradingLoop] {symbol}: Spread {live_spread:.5f} > max {float(max_spread):.5f}")
            self._log_signal(symbol, "skip", f"Spread {live_spread:.5f} too wide",
                             confidence, grade_str, context, df_1h=df_primary)
            return None

        # Relative spread-spike deferral gate against rolling historical median spread
        try:
            from core.feature_toggles import is_enabled as _ft_on
            _sp_guard_on = _ft_on("spread_spike_guard", True)
        except Exception:
            _sp_guard_on = True
        max_sp_mult = float(exec_rules.get("max_spread_median_mult", 2.5) or 0.0) if _sp_guard_on else 0.0
        if max_sp_mult > 0 and live_spread is not None and live_spread > 0 and "spread" in df_primary.columns:
            sp_vals = pd.to_numeric(df_primary["spread"], errors="coerce").dropna()
            sp_pos = sp_vals[sp_vals > 0]
            if len(sp_pos) >= 20:
                med_sp = float(sp_pos.tail(200).median())
                if med_sp > 0 and live_spread > max_sp_mult * med_sp:
                    logger.info(f"[TradingLoop] {symbol}: Spread spike {live_spread:.5f} > {max_sp_mult:.1f}x median {med_sp:.5f}")
                    self._log_signal(symbol, "skip", f"Spread spike {live_spread:.5f} > {max_sp_mult:.1f}x median",
                                     confidence, grade_str, context, df_1h=df_primary)
                    return None

        validated["grade"]                = grade
        validated["risk_pct"]             = risk_pct
        validated["exchange"]             = exchange_name
        validated["node"]                 = self._get_node_name()
        validated["strategy_id"]          = strategy_id_for_signal
        validated["timeframe"]            = strat_tf
        validated["partial_stages"]       = strat_partial_stages
        # Disable generic DynamicTPEngine overrides when strategy explicitly defines TP/partials/trailing/exits or is agnostic
        validated["manage_dynamic_tp"]    = bool(exec_rules.get("use_dynamic_tp", (not is_agnostic and sig_tp_dist is None and not uses_dynamic_exit)))
        validated["trail_atr_mult"]       = sig_trail_mult
        validated["exit_stop_px"]         = sig_exit_stop_px
        validated["max_hold_bars"]        = int(sig_max_hold) if sig_max_hold else None
        validated["eod_flatten"]          = sig_eod
        validated["allow_reversal"]       = bool(getattr(strat_obj, "ALLOW_REVERSAL", False))
        validated["order_type"]           = sig_order_type
        validated["limit_price"]          = round(sig_limit_px, 5) if sig_limit_px else None
        validated["max_minlot_risk_mult"] = float(exec_rules.get("max_minlot_risk_mult", _RISK_CFG.get("max_minlot_risk_multiplier", 1.5)))

        # Derived reason for MT5 execution tab
        _ls_val = context.get("Liquidity_Sweep")
        _ls_hit = bool(_ls_val.get("sweep_detected")) if isinstance(_ls_val, dict) else bool(_ls_val)
        if _ls_hit:
            validated["reason"] = "Liquidity Sweep"
        elif context.get("Recent_FVGs"):
            validated["reason"] = "FVG"
        elif context.get("Order_Blocks"):
            validated["reason"] = "Order Block"
        elif context.get("Market_Structure"):
            validated["reason"] = "Market Structure"
        else:
            validated["reason"] = "Crave AI"

        # Respect explicit limit/stop order_type from Signals; only infer OB limit for legacy SMC setups
        obs = context.get("Order_Blocks", [])
        ob_limit_price = None
        if obs and validated.get("order_type", "market") == "market":
            nearest_ob = obs[0]
            ob_zone = nearest_ob.get("zone", [0, 0])
            if ob_zone[0] > 0:
                ob_limit_price = float(ob_zone[1]) if direction in ("buy", "long") else float(ob_zone[0])

        node_name = self._get_node_name()
        is_cloud = node_name in ("aws", "gcp", "oracle")

        if validated.get("order_type") in ("limit", "stop") and validated.get("limit_price"):
            validated["strict_post_only"] = False
        elif ob_limit_price and ob_limit_price > 0:
            validated["order_type"]       = "limit"
            validated["limit_price"]      = round(ob_limit_price, 5)
            validated["strict_post_only"] = is_cloud
            logger.info(
                f"[TradingLoop] {symbol}: Limit @ {ob_limit_price:.5f} "
                f"({'postOnly' if is_cloud else 'standard'})"
            )
        else:
            validated["order_type"]       = "market"
            validated["strict_post_only"] = False

        logger.info(
            f"[TradingLoop] SIGNAL: {symbol} {direction.upper()} "
            f"grade={grade} conf={confidence}% risk={risk_pct:.2f}% "
            f"[{os.environ.get('TRADING_MODE', 'live').upper()}]"
        )

        # Generate signal_id BEFORE execution so it can be stored in position
        signal_id = str(uuid.uuid4())[:8].upper()
        validated["signal_id"] = signal_id

        # Composite batch ranking score: confidence * grade_weight * expected_rr * regime_fit * corr_scale
        grade_w = {"A+": 1.3, "A": 1.15, "B+": 1.0, "B": 0.85}.get(grade, 1.0)
        sl_d_rank = abs(float(entry_ref) - float(validated["stop_loss"]))
        tp_ref_rank = validated.get("take_profit_2") or validated.get("take_profit")
        rr_rank = (abs(float(tp_ref_rank) - float(entry_ref)) / sl_d_rank) if (tp_ref_rank and sl_d_rank > 0) else 2.0
        regime_fit = 0.85 if regime == "RANGING" else (0.90 if regime == "VOLATILE" else 1.05)
        rank_score = float(confidence) * grade_w * min(4.0, max(1.0, rr_rank)) * regime_fit * float(corr_scale) * (0.8 + 0.004 * float(scanner_score))

        return {
            "rank_score": round(rank_score, 4),
            "symbol": symbol,
            "direction": direction,
            "risk_pct": risk_pct,
            "validated": validated,
            "current_price": current_price,
            "entry_ref": entry_ref,
            "live_spread": live_spread,
            "exchange_name": exchange_name,
            "strategy_id": strategy_id_for_signal,
            "confidence": confidence,
            "grade_str": grade_str,
            "context": context,
            "df_primary": df_primary,
            "df_1h": df_1h,
            "signal_id": signal_id,
        }

    def _execute_prepared_candidate(self, cand: dict) -> Optional[dict]:
        symbol = cand["symbol"]
        direction = cand["direction"]
        risk_pct = cand["risk_pct"]
        validated = cand["validated"]
        current_price = cand["current_price"]
        entry_ref = cand["entry_ref"]
        live_spread = cand["live_spread"]
        exchange_name = cand["exchange_name"]
        strategy_id_for_signal = cand["strategy_id"]
        confidence = cand["confidence"]
        grade_str = cand["grade_str"]
        context = cand["context"]
        df_1h = cand["df_1h"]
        signal_id = cand["signal_id"]

        # Re-check portfolio heat & correlation immediately before execution
        # (earlier candidates in the same ranked batch may have opened positions)
        try:
            import inspect as _insp
            from risk.portfolio_risk_engine import get_portfolio_risk
            _pr = get_portfolio_risk()
            _sig_p = _insp.signature(_pr.can_add_position).parameters
            if "strategy_id" in _sig_p or any(p.kind == _insp.Parameter.VAR_KEYWORD for p in _sig_p.values()):
                pr_ok, pr_reason = _pr.can_add_position(symbol, risk_pct, direction, strategy_id=strategy_id_for_signal)
            else:
                pr_ok, pr_reason = _pr.can_add_position(symbol, risk_pct, direction)
            if not pr_ok:
                logger.info(f"[TradingLoop] {symbol}: Batch re-check blocked - {pr_reason}")
                self._log_signal(symbol, "skip", f"Portfolio(batch): {pr_reason}",
                                 confidence, grade_str, context, df_1h=cand["df_primary"])
                return None
        except Exception as e:
            logger.error(f"[TradingLoop] {symbol}: Batch portfolio check failed: {e!r}")
            return None

        # ── v12: Multi-Agent Council Gate (opt-in via ENABLE_PRETRADE_COUNCIL) ─
        # When disabled (default), deterministic Quant strategies trade normally with 0 LLM tokens.
        if os.environ.get("ENABLE_PRETRADE_COUNCIL", "false").lower() == "true":
            try:
                from intelligence.agent_council import get_council
                council_context = {
                    "regime":       context.get("regime", "unknown") if isinstance(context, dict) else "unknown",
                    "daily_bias":   context.get("daily_bias", "neutral") if isinstance(context, dict) else "neutral",
                    "session":      self._get_session(),
                    "drawdown_pct": self._get_drawdown_pct(),
                    "atr_ratio":    context.get("atr_ratio", 1.0) if isinstance(context, dict) else 1.0,
                    "adx":          context.get("adx", 0) if isinstance(context, dict) else 0,
                    "rsi":          context.get("rsi", 50) if isinstance(context, dict) else 50,
                }
                council_result = get_council().deliberate(validated, council_context)

                if os.environ.get("COUNCIL_ADVISORY_ONLY", "true").lower() == "true":
                    council_result["decision"]      = "execute"
                    council_result["sl_multiplier"] = 1.0
                    council_result["tp_multiplier"] = 1.0
                    logger.info(
                        f"[TradingLoop] COUNCIL_ADVISORY_ONLY=true — debate logged, "
                        f"original verdict={council_result.get('_original_decision','?')} "
                        f"overridden to execute."
                    )
                else:
                    council_result["_original_decision"] = council_result.get("decision", "reject")

                if str(council_result.get("decision", "reject")).lower() != "execute":
                    logger.info(
                        f"[TradingLoop] ❌ COUNCIL REJECTED: {symbol} {direction.upper()} "
                        f"({council_result['approvals']}/6 approve) — {council_result['reasoning']}"
                    )
                    try:
                        from quant_server import push_council
                        for v in council_result.get("votes", []):
                            push_council(v["agent"], f"Vote: {v['vote'].upper()} | {v['reasoning']}")
                        push_council("Director", f"Verdict: REJECTED | {council_result['reasoning']}")
                    except Exception:
                        pass
                    self._log_signal(
                        symbol, "council_rejected", council_result["reasoning"],
                        confidence, grade_str, context if isinstance(context, dict) else {},
                    )
                    try:
                        from interfaces.telegram_interface import tg
                        tg.send(get_council().get_telegram_summary(council_result))
                    except Exception:
                        pass
                    return None
                else:
                    logger.info(
                        f"[TradingLoop] ✅ COUNCIL APPROVED: {symbol} {direction.upper()} "
                        f"({council_result.get('approvals', 6)}/6 approve)"
                    )
                    try:
                        from quant_server import push_council
                        for v in council_result.get("votes", []):
                            push_council(v["agent"], f"Vote: {v['vote'].upper()} | {v['reasoning']}")
                        push_council("Director", f"Verdict: APPROVED | {council_result['reasoning']}")
                    except Exception:
                        pass
                    sl_mult = council_result.get("sl_multiplier", 1.0)
                    tp_mult = council_result.get("tp_multiplier", 1.0)
                    if sl_mult != 1.0 or tp_mult != 1.0:
                        entry = validated.get("limit_price") or current_price
                        sl = validated["stop_loss"]
                        sl_dist = abs(entry - sl)
                        new_sl_dist = sl_dist * sl_mult
                        if direction in ("buy", "long"):
                            validated["stop_loss"] = entry - new_sl_dist
                            validated["take_profit_1"] = entry + (new_sl_dist * tp_mult)
                            validated["take_profit_2"] = entry + (new_sl_dist * tp_mult * 1.5)
                        else:
                            validated["stop_loss"] = entry + new_sl_dist
                            validated["take_profit_1"] = entry - (new_sl_dist * tp_mult)
                            validated["take_profit_2"] = entry - (new_sl_dist * tp_mult * 1.5)
                        logger.info(f"[TradingLoop] Council adjusted risk: SLx{sl_mult} TPx{tp_mult}")
                        _entry_ref = validated.get("limit_price") or current_price
                        _sl_dist   = abs(validated["stop_loss"] - _entry_ref)
                        _tp_dist   = abs(validated.get("take_profit_2", _entry_ref) - _entry_ref)
                        if _sl_dist > 0 and (_tp_dist / _sl_dist) < 1.5:
                            logger.warning(
                                f"[TradingLoop] {symbol}: Council adjustment produced "
                                f"RR {_tp_dist / _sl_dist:.2f}:1 < 1.5 minimum — rejecting trade."
                            )
                            return None
            except Exception as e:
                logger.warning(f"[TradingLoop] Council gate error — rejecting signal: {e}")
                self._log_signal(
                    symbol, "council_error", str(e), confidence, grade_str,
                    context if isinstance(context, dict) else {}, df_1h=df_1h,
                    signal_id=signal_id,
                )
                return None
        else:
            logger.debug(f"[TradingLoop] {symbol}: Pre-trade AI council bypassed (ENABLE_PRETRADE_COUNCIL=false)")

        validated["expected_price"]       = entry_ref
        validated["expected_spread"]      = live_spread
        exec_t0 = time.perf_counter()
        result = self._execute(validated, current_price)
        exec_latency_ms = (time.perf_counter() - exec_t0) * 1000.0

        if result and result.get("status") in ("filled", "paper_filled"):
            self._trades_today += 1
            try:
                from core.database_manager import db
                fill_px = float(result.get("fill_price") or entry_ref or current_price)
                sl_px = float(validated.get("stop_loss") or 0.0)
                rd_val = abs(float(entry_ref) - sl_px) if sl_px > 0 else None
                db.record_tca(
                    symbol=symbol,
                    direction=direction,
                    expected_price=float(entry_ref),
                    fill_price=fill_px,
                    side="entry",
                    trade_id=result.get("trade_id"),
                    signal_id=signal_id,
                    strategy_id=strategy_id_for_signal,
                    expected_spread=live_spread,
                    risk_dist=rd_val,
                    latency_ms=exec_latency_ms,
                    exchange=exchange_name,
                )
            except Exception:
                pass
            self._log_signal(symbol, "traded", "Executed",
                             confidence, grade_str, context,
                             validated=validated, df_1h=df_1h,
                             signal_id=signal_id)
                             
            # Notify Telegram
            try:
                from core.position_tracker import positions
                from interfaces.telegram_interface import tg
                pos = positions.get(result.get("trade_id"))
                if pos:
                    tg.send_trade_open(pos)
            except Exception as e:
                logger.error(f"[TradingLoop] Failed to send Telegram trade open: {e}")
                
            return {"executed": True, "trade_id": result.get("trade_id")}

        self._log_signal(symbol, "failed",
                         result.get("reason", "execution failed") if result else "no result",
                         confidence, grade_str, context, df_1h=df_1h)
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # EXECUTION
    # ─────────────────────────────────────────────────────────────────────────

    def _execute(self, validated: dict, current_price: float) -> dict:
        """Route directly through broker_router (no virtual paper ledger)."""
        try:
            from brokers.broker_router import get_router
            return get_router().execute(validated, current_price, is_paper=False)
        except Exception as e:
            logger.error(
                f"[TradingLoop] Broker router error: {type(e).__name__}: {e!r}",
                exc_info=True,
            )
            return {"status": "failed", "reason": f"Broker router error: {type(e).__name__}: {e}"}

    def _live_execute(self, validated: dict, current_price: float) -> dict:
        """Execute only through the centralized, account-aware router.

        The previous implementation instantiated the legacy global-credential
        ExecutionAgent, which caused Binance ``apiKey`` crashes and could use a
        different account from the one verified in onboarding. Keeping one live
        boundary prevents that split-brain behavior.
        """
        try:
            from brokers.broker_router import get_router
            return get_router().execute(validated, current_price, is_paper=False)
        except Exception as e:
            logger.error(
                f"[TradingLoop] Live router execution error: "
                f"{type(e).__name__}: {e!r}", exc_info=True
            )
            return {"status": "failed", "reason": f"Live router error: {type(e).__name__}: {e}"}

    # ─────────────────────────────────────────────────────────────────────────
    # FIX 4 - Paper equity used for sizing
    # ─────────────────────────────────────────────────────────────────────────

    def _get_current_equity(self) -> float:
        """Get real equity from connected broker accounts (MT5 -> Alpaca -> Binance -> Zerodha -> ACCOUNT_SIZE)."""
        # 1. MT5 first — primary broker in this engine (supports MT5 Demo & Real)
        try:
            from brokers.mt5_agent import get_mt5
            agent = get_mt5()
            if agent.is_connected():
                info = agent.get_account_info()
                if info and info.get("equity", 0) > 0:
                    return float(info["equity"])
        except Exception:
            pass

        # 2. Alpaca fallback
        try:
            from core.data_agent import get_data_agent
            da      = get_data_agent()
            account = da.alpaca.get_account() if getattr(da, "alpaca", None) else None
            if account and float(getattr(account, "equity", 0) or 0) > 0:
                return float(account.equity)
        except Exception:
            pass

        # 3. Binance & 4. Zerodha connected accounts via MultiTenantBrokerManager
        try:
            from core.database_manager import get_db
            from core.multi_tenant_broker_manager import get_multi_tenant_manager
            db = get_db()
            mgr = get_multi_tenant_manager(db)
            accounts = db.get_accounts() or []
            for target_broker in ("binance", "zerodha"):
                total_eq = 0.0
                for acc in accounts:
                    if (acc.get("broker") or "").lower() != target_broker or acc.get("status") != "connected":
                        continue
                    ag = mgr.get_agent(acc["id"])
                    if ag and hasattr(ag, "get_account_info"):
                        info = ag.get_account_info()
                        if info and float(info.get("equity", 0) or 0) > 0:
                            total_eq += float(info["equity"])
                if total_eq > 0:
                    return total_eq
        except Exception:
            pass

        # 4b. Singleton Zerodha fallback
        try:
            from brokers.zerodha_agent import get_zerodha
            zr = get_zerodha()
            if zr and hasattr(zr, "is_authenticated") and zr.is_authenticated() and hasattr(zr, "get_margins"):
                m = zr.get_margins() or {}
                eq = float(m.get("net", 0) or 0)
                if eq > 0:
                    return eq
        except Exception:
            pass

        try:
            import config.config as cfg_mod
            fallback = ACCOUNT_SIZE if ACCOUNT_SIZE else getattr(cfg_mod, "ACCOUNT_SIZE", 10000.0)
            if float(fallback) > 0:
                return float(fallback)
        except Exception:
            pass
        return float(ACCOUNT_SIZE)

    # ─────────────────────────────────────────────────────────────────────────
    # FIX 3 - ML features complete (26 fields)
    # ─────────────────────────────────────────────────────────────────────────

    def _log_signal(self, symbol: str, status: str, reason: str,
                     confidence: int, grade: str, context: dict,
                     validated: dict = None,
                     df_1h=None,
                     signal_id: str = None):
        """
        FIX 3: Now calls feature_engineering.extract_features() for full
        26-field feature set. Old inline dict only had 10 fields.

        Missing fields were: atr_pct, atr_expansion, above_ema21/50/200,
        ema21_above_ema50, dist_to_swing_high/low_atr, pd_position,
        rsi_divergence_type, volume_signal, volume_expanding,
        structure_event, asset_class, funding_rate, day_of_week.

        All 16 missing fields are now captured automatically.
        """
        try:
            from core.database_manager import db

            # Generate signal_id if not provided
            sid = signal_id or str(uuid.uuid4())[:8].upper()

            # Resolve the market-bar timestamp when the feed provides one;
            # fall back to wall clock only when the feed has no timestamp.
            signal_dt = datetime.now(timezone.utc)
            raw_signal_time = context.get("signal_time") if isinstance(context, dict) else None
            if not raw_signal_time and df_1h is not None and "time" in df_1h.columns:
                raw_signal_time = df_1h["time"].iloc[-1]
            try:
                if raw_signal_time:
                    parsed = pd.Timestamp(raw_signal_time).to_pydatetime()
                    signal_dt = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
            except Exception:
                logger.debug("[TradingLoop] Invalid feed timestamp; using current UTC time")
            h            = signal_dt.hour
            session_name = _get_session_name(h)
            feature_context = dict(context) if isinstance(context, dict) else {}
            feature_context["signal_time"] = signal_dt.isoformat()
            raw_ls = feature_context.get("Liquidity_Sweep")
            if isinstance(raw_ls, bool):
                feature_context["Liquidity_Sweep"] = {"sweep_detected": raw_ls}
            elif not isinstance(raw_ls, dict):
                feature_context["Liquidity_Sweep"] = {"sweep_detected": False}

            rsi_div_obj = feature_context.get("RSI_Divergence")
            vol_delta_obj = feature_context.get("Volume_Delta")
            mkt_struct_obj = feature_context.get("Market_Structure")
            fvgs_obj = feature_context.get("Recent_FVGs") or []
            obs_obj = feature_context.get("Order_Blocks") or []

            db.save_signal({
                "signal_id":       sid,
                "symbol":          symbol,
                "direction":       "buy" if feature_context.get("Macro_Trend") == "Bullish" else "sell",
                "confidence":      confidence,
                "grade":           grade,
                "was_traded":      status == "traded",
                "skip_reason":     reason if status != "traded" else None,
                "entry_price":     feature_context.get("Current_Price"),
                "atr":             validated.get("atr") if validated else None,
                "session":         session_name,
                "macro_trend":     feature_context.get("Macro_Trend"),
                "fvg_hit":         any(
                    f.get("price_inside")
                    for f in fvgs_obj if isinstance(f, dict)
                ),
                "ob_hit":          any(
                    ob.get("zone", [0, 0])[0] <=
                    (feature_context.get("Current_Price") or 0) <=
                    ob.get("zone", [0, 1])[1]
                    for ob in obs_obj if isinstance(ob, dict)
                ),
                "sweep_detected":  bool(feature_context["Liquidity_Sweep"].get("sweep_detected", False)),
                "rsi_divergence":  rsi_div_obj.get("divergence", "none") if isinstance(rsi_div_obj, dict) else "none",
                "volume_signal":   vol_delta_obj.get("signal", "") if isinstance(vol_delta_obj, dict) else "",
                "structure_event": mkt_struct_obj.get("event", "") if isinstance(mkt_struct_obj, dict) else "",
                "signal_time":     signal_dt.isoformat(),
            })

            # FIX 3: Use feature_engineering for complete ML feature set
            if df_1h is not None:
                try:
                    from ml.feature_engineering import extract_features
                    features = extract_features(symbol, df_1h, feature_context, session_name)
                except Exception as fe:
                    logger.debug(f"[TradingLoop] Feature extraction failed: {fe}")
                    # Fallback to basic features if extraction fails
                    features = {
                        "confidence":  confidence,
                        "grade":       grade,
                        "macro_trend": context.get("Macro_Trend"),
                        "utc_hour":    h,
                    }
            else:
                features = {"confidence": confidence, "utc_hour": h}

            db.save_ml_features(
                signal_id   = sid,
                symbol      = symbol,
                signal_time = signal_dt.isoformat(),
                features    = features,
            )

        except Exception as e:
            logger.debug(f"[TradingLoop] Signal log error: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # WATCHLIST
    # ─────────────────────────────────────────────────────────────────────────

    def _add_to_watchlist(self, symbol: str, inst_data: dict):
        if any(w["symbol"] == symbol for w in self._watchlist):
            return
        self._watchlist.append({
            "symbol":   symbol,
            "added_at": datetime.now(timezone.utc).isoformat(),
            "score":    inst_data.get("score", 0),
        })
        logger.debug(f"[TradingLoop] Added {symbol} to watchlist (outside KZ)")

    def _process_watchlist(self):
        if not self._watchlist:
            return

        still_pending = []
        for item in self._watchlist:
            symbol = item["symbol"]
            in_kz, kz_name = is_in_kill_zone(symbol)

            if in_kz:
                from core.position_tracker import positions
                if not positions.has_open_position(symbol):
                    self._regime_checked_analyse(symbol, f"{kz_name} (watchlist)")
            else:
                added = datetime.fromisoformat(item["added_at"])
                age_h = (datetime.now(timezone.utc) - added).total_seconds() / 3600
                if age_h < 4:
                    still_pending.append(item)

        self._watchlist = still_pending

    # ─────────────────────────────────────────────────────────────────────────
    # HELPERS
    # ─────────────────────────────────────────────────────────────────────────

    def _get_exchange_for(self, symbol: str) -> str:
        from config.config import get_instrument
        return get_instrument(symbol).get("exchange", "paper")

    def _get_node_name(self) -> str:
        import socket
        hostname = socket.gethostname().upper()
        from config.config import NODES
        for name, cfg in NODES.items():
            if any(p.upper() in hostname for p in cfg.get("hostname_patterns", [])):
                return name
        return "unknown"

    def _get_session(self) -> str:
        """Get current trading session name."""
        h = datetime.now(timezone.utc).hour
        return _get_session_name(h)

    def _get_drawdown_pct(self) -> float:
        """Get current drawdown percentage."""
        try:
            from core.position_tracker import positions
            equity = positions.get_current_equity()
            peak   = positions.get_peak_equity()
            if peak and peak > 0:
                return round((peak - equity) / peak * 100, 2)
        except Exception:
            pass
        return 0.0


# ── Singleton ─────────────────────────────────────────────────────────────────
trading_loop = TradingLoop()

