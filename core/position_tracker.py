"""
CRAVE v10.2 — Position Tracker (Thread-Safe)
=============================================
UPGRADE vs v10.1:

  🔧 PRIORITY 1 — RLock on all mutating methods
     _positions dict is accessed simultaneously from three threads:
       Thread 1: trading_loop      (open, has_open_position, count)
       Thread 2: dynamic_tp_engine (update_sl, update_tp, partial_close)
       Thread 3: event_hedge_manager (apply_event_hedge, restore_after_event)

     Python's GIL protects individual bytecode operations but NOT
     compound operations like:
       pos = self._positions.get(trade_id)    ← read
       pos["current_sl"] = new_sl             ← write
       self._save()                           ← write JSON

     Between the read and write, another thread can modify self._positions.
     This is a real data corruption risk, not theoretical.

     Fix: threading.RLock (re-entrant lock — safe for methods that call
     other locking methods, e.g. partial_close calls update_sl).
     All methods that read-then-modify _positions are wrapped with self._lock.
     Pure read-only methods (get, get_all, count) use the lock for
     consistency but release immediately — negligible overhead.

All v10.1 fixes (paper equity, ML backfill, signal_id, risk_pct) retained.
No logic changes — only lock addition.
"""

import json
import uuid
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict

logger = logging.getLogger("crave.positions")


class PositionTracker:

    def __init__(self, positions_file: Optional[str] = None):
        from config.config import POSITIONS_FILE
        self.positions_file = Path(positions_file or POSITIONS_FILE)
        self._closed_ids_file = self.positions_file.parent / "closed_trade_ids.json"
        self._pending_file = self.positions_file.with_name(f"{self.positions_file.stem}_pending.json")
        self._equity_file = self.positions_file.with_name(f"{self.positions_file.stem}_equity.json")
        self._positions: Dict[str, dict] = {}
        self._pending_orders: Dict[str, dict] = {}
        self._closed_ids: List[str] = []
        self._current_equity: Optional[float] = None
        self._peak_equity: Optional[float] = None

        # PRIORITY 1: RLock — re-entrant so partial_close can call update_sl
        # without deadlock. All methods that mutate _positions acquire this lock.
        self._lock = threading.RLock()

        self._load()
        self._load_pending()
        self._load_equity()
        self._load_closed_ids()
        logger.info(
            f"[Positions] Loaded {len(self._positions)} open position(s) "
            f"(thread-safe v10.2)."
        )
        if self._positions:
            for tid, p in self._positions.items():
                logger.info(
                    f"  → {p['symbol']} {p['direction'].upper()} "
                    f"entry={p['entry_price']} sl={p['current_sl']} "
                    f"tp={p.get('current_tp','?')} "
                    f"remaining={p.get('remaining_pct',100)}%"
                )

    # ─────────────────────────────────────────────────────────────────────────
    # PERSISTENCE (called under lock — no separate locking needed)
    # ─────────────────────────────────────────────────────────────────────────

    def _load(self):
        if self.positions_file.exists():
            try:
                with open(self.positions_file) as f:
                    self._positions = json.load(f)
            except Exception as e:
                logger.warning(f"[Positions] Load failed: {e}. Starting empty.")
                self._positions = {}
        else:
            self._positions = {}

    def _save(self):
        """Always called while holding self._lock."""
        try:
            self.positions_file.parent.mkdir(parents=True, exist_ok=True)
            # Atomic write: write to temp then rename to prevent partial writes
            tmp = self.positions_file.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(self._positions, f, indent=2)
            tmp.replace(self.positions_file)
        except Exception as e:
            logger.error(f"[Positions] Save failed: {e}")

    def _load_closed_ids(self):
        if self._closed_ids_file.exists():
            try:
                data = json.loads(self._closed_ids_file.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self._closed_ids = [str(x) for x in data[-500:]]
            except Exception:
                self._closed_ids = []

    def _save_closed_ids(self):
        """Always called while holding self._lock."""
        try:
            self._closed_ids_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._closed_ids_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._closed_ids[-500:]), encoding="utf-8")
            tmp.replace(self._closed_ids_file)
        except Exception as e:
            logger.debug(f"[Positions] closed_ids save failed: {e}")

    def _load_pending(self):
        if self._pending_file.exists():
            try:
                data = json.loads(self._pending_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._pending_orders = data
            except Exception as e:
                logger.warning(f"[Positions] Pending load failed: {e}. Starting empty.")
                self._pending_orders = {}
        else:
            self._pending_orders = {}

    def _save_pending(self):
        """Always called while holding self._lock."""
        try:
            self._pending_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._pending_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._pending_orders, indent=2), encoding="utf-8")
            tmp.replace(self._pending_file)
        except Exception as e:
            logger.error(f"[Positions] Pending save failed: {e}")

    def _load_equity(self):
        if self._equity_file.exists():
            try:
                data = json.loads(self._equity_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    ce = data.get("current_equity")
                    pe = data.get("peak_equity")
                    self._current_equity = float(ce) if ce is not None else None
                    self._peak_equity = float(pe) if pe is not None else None
            except Exception:
                pass

    def _save_equity(self):
        """Always called while holding self._lock."""
        try:
            self._equity_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._equity_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "current_equity": self._current_equity,
                "peak_equity": self._peak_equity,
            }), encoding="utf-8")
            tmp.replace(self._equity_file)
        except Exception as e:
            logger.debug(f"[Positions] Equity save failed: {e}")

    def update_equity(self, equity: float) -> None:
        """Update tracked current and peak equity for drawdown calculations."""
        if equity is None or float(equity) <= 0:
            return
        eq = float(equity)
        with self._lock:
            self._current_equity = eq
            if self._peak_equity is None or eq > self._peak_equity:
                self._peak_equity = eq
            self._save_equity()

    def get_current_equity(self) -> Optional[float]:
        """Return latest tracked equity (or live MT5 equity if unset)."""
        with self._lock:
            if self._current_equity is not None and self._current_equity > 0:
                return float(self._current_equity)
        try:
            from brokers.mt5_agent import get_mt5
            ag = get_mt5()
            if ag and ag.is_connected():
                info = ag.get_account_info() or {}
                eq = float(info.get("equity", 0) or 0)
                if eq > 0:
                    self.update_equity(eq)
                    return eq
        except Exception:
            pass
        return None

    def get_peak_equity(self) -> Optional[float]:
        """Return peak equity watermark (updating from current equity if higher)."""
        cur = self.get_current_equity()
        with self._lock:
            if cur is not None and (self._peak_equity is None or cur > self._peak_equity):
                self._peak_equity = cur
                self._save_equity()
            return float(self._peak_equity) if self._peak_equity is not None else cur

    def add_pending(self, order: dict) -> str:
        """Persist an unfilled pending limit/stop order until filled, cancelled, or expired."""
        pending_id = order.get("pending_id") or str(uuid.uuid4())[:8].upper()
        record = {
            "pending_id":       pending_id,
            "symbol":           order["symbol"],
            "direction":        order["direction"],
            "order_type":       order.get("order_type", "limit"),
            "limit_price":      order.get("limit_price") or order.get("entry_price") or order.get("entry"),
            "entry_price":      order.get("limit_price") or order.get("entry_price") or order.get("entry"),
            "lot_size":         order["lot_size"],
            "stop_loss":        order["stop_loss"],
            "original_sl":      order.get("original_sl", order["stop_loss"]),
            "take_profit_1":    order.get("take_profit_1"),
            "take_profit_2":    order.get("take_profit_2") or order.get("take_profit"),
            "take_profit":      order.get("take_profit_2") or order.get("take_profit"),
            "grade":            order.get("grade", "A"),
            "confidence_pct":   order.get("confidence_pct", 50),
            "atr":              order.get("atr_value") or order.get("atr"),
            "atr_value":        order.get("atr_value") or order.get("atr"),
            "sl_multiplier":    order.get("sl_multiplier", 1.5),
            "exchange":         order.get("exchange", "mt5"),
            "is_paper":         order.get("is_paper", False),
            "node":             order.get("node", "unknown"),
            "strategy_id":      order.get("strategy_id", "unknown"),
            "timeframe":        order.get("timeframe", "15m"),
            "partial_stages":   order.get("partial_stages"),
            "manage_dynamic_tp": order.get("manage_dynamic_tp", True),
            "trail_atr_mult":   order.get("trail_atr_mult"),
            "exit_stop_px":     order.get("exit_stop_px"),
            "max_hold_bars":    order.get("max_hold_bars"),
            "eod_flatten":      bool(order.get("eod_flatten", False)),
            "allow_reversal":   bool(order.get("allow_reversal", False)),
            "risk_pct":         order.get("risk_pct", 1.0),
            "capital_risked":   order.get("capital_risked"),
            "signal_id":        order.get("signal_id"),
            "mt5_ticket":       order.get("mt5_ticket") or order.get("ticket"),
            "order_ticket":     order.get("order_ticket") or order.get("mt5_ticket") or order.get("ticket"),
            "account_login":    order.get("account_login"),
            "account_id":       order.get("account_id"),
            "pending_ttl_bars": int(order.get("pending_ttl_bars") or 10),
            "placed_time":      order.get("placed_time") or datetime.now(timezone.utc).isoformat(),
            "status":           "pending",
        }
        with self._lock:
            self._pending_orders[pending_id] = record
            self._save_pending()
        logger.info(
            f"[Positions] Pending added: {record['symbol']} {record['direction'].upper()} "
            f"{record['order_type'].upper()} @ {record['limit_price']} | OrderTicket={record['order_ticket']} | ID={pending_id}"
        )
        return pending_id

    def get_pending_orders(self) -> List[dict]:
        with self._lock:
            return list(self._pending_orders.values())

    def remove_pending(self, pending_id: str) -> Optional[dict]:
        with self._lock:
            rec = self._pending_orders.pop(pending_id, None)
            if rec is not None:
                self._save_pending()
            return rec

    def promote_pending(self, pending_id: str, fill_price: float,
                        mt5_ticket: Optional[int] = None,
                        volume: Optional[float] = None) -> Optional[str]:
        """Promote a filled pending order into an active open position."""
        with self._lock:
            rec = self._pending_orders.pop(pending_id, None)
            if rec is None:
                return None
            self._save_pending()
        payload = {
            **rec,
            "entry": float(fill_price),
            "entry_price": float(fill_price),
            "lot_size": float(volume) if (volume and float(volume) > 0) else rec["lot_size"],
            "mt5_ticket": int(mt5_ticket) if mt5_ticket else rec.get("mt5_ticket"),
            "ticket": int(mt5_ticket) if mt5_ticket else rec.get("mt5_ticket"),
        }
        payload.pop("trade_id", None)
        return self.open(payload)

    def has_pending_order(self, symbol: str, strategy_id: Optional[str] = None) -> bool:
        with self._lock:
            if strategy_id is not None:
                return any(
                    p["symbol"] == symbol and p.get("strategy_id") == strategy_id
                    for p in self._pending_orders.values()
                )
            return any(p["symbol"] == symbol for p in self._pending_orders.values())

    def has_open_or_pending(self, symbol: str, strategy_id: Optional[str] = None) -> bool:
        return self.has_open_position(symbol, strategy_id=strategy_id) or self.has_pending_order(symbol, strategy_id=strategy_id)

    @staticmethod
    def risk_distance(pos: dict) -> float:
        """Initial 1R price distance using original_sl -> stop_loss -> current_sl fallback."""
        if not isinstance(pos, dict):
            return 0.0
        try:
            entry = float(pos.get("entry_price") or pos.get("entry") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        if entry <= 0.0:
            return 0.0
        for key in ("original_sl", "stop_loss", "current_sl"):
            raw = pos.get(key)
            if raw is None:
                continue
            try:
                sl = float(raw)
            except (TypeError, ValueError):
                continue
            if sl > 0.0:
                dist = abs(entry - sl)
                if dist > 0.0:
                    return dist
        return 0.0

    def set_exit_signal(self, trade_id: str, reason: str, current_r: float) -> bool:
        """Mark exit_signal once atomically. Returns True only on first transition."""
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos or pos.get("exit_signal"):
                return False
            pos["exit_signal"] = True
            pos["exit_signal_reason"] = reason
            pos["exit_signal_r"] = round(float(current_r), 2)
            pos["last_updated"] = datetime.now(timezone.utc).isoformat()
            self._save()
            return True

    # ─────────────────────────────────────────────────────────────────────────
    # OPEN
    # ─────────────────────────────────────────────────────────────────────────

    def open(self, trade: dict) -> str:
        trade_id = trade.get("trade_id") or str(uuid.uuid4())[:8].upper()

        position = {
            "trade_id":             trade_id,
            "symbol":               trade["symbol"],
            "direction":            trade["direction"],
            "entry_price":          trade.get("entry") or trade.get("entry_price"),
            "lot_size":             trade["lot_size"],
            "current_sl":           trade["stop_loss"],
            "original_sl":          trade.get("original_sl", trade["stop_loss"]),
            "tp1_price":            trade.get("take_profit_1"),
            "current_tp":           trade.get("take_profit_2") or trade.get("take_profit"),
            "original_tp2":         trade.get("take_profit_2") or trade.get("take_profit"),
            "tp1_hit":              False,
            "remaining_pct":        100.0,
            "bookings":             [],
            "tp_extensions":        [],
            "grade":                trade.get("grade", "A"),
            "confidence":           trade.get("confidence_pct", 50),
            "atr_at_open":          trade.get("atr_value") or trade.get("atr"),
            "sl_multiplier":        trade.get("sl_multiplier", 1.5),
            "exchange":             trade.get("exchange", "paper"),
            "is_paper":             trade.get("is_paper", True),
            "node":                 trade.get("node", "unknown"),
            "strategy_id":          trade.get("strategy_id", "unknown"),
            "timeframe":            trade.get("timeframe", "15m"),
            "partial_stages":       trade.get("partial_stages"),
            "manage_dynamic_tp":    trade.get("manage_dynamic_tp", True),
            "trail_atr_mult":       trade.get("trail_atr_mult"),
            "exit_stop_px":         trade.get("exit_stop_px"),
            "max_hold_bars":        trade.get("max_hold_bars"),
            "eod_flatten":          bool(trade.get("eod_flatten", False)),
            "allow_reversal":       bool(trade.get("allow_reversal", False)),
            "open_time":            datetime.now(timezone.utc).isoformat(),
            "last_updated":         datetime.now(timezone.utc).isoformat(),
            "risk_pct":             trade.get("risk_pct", 1.0),
            "capital_risked":       trade.get("capital_risked"),
            "signal_id":            trade.get("signal_id"),
            "mt5_ticket":           trade.get("mt5_ticket") or trade.get("ticket"),
            "account_login":        trade.get("account_login"),
            "account_id":           trade.get("account_id"),
            "binance_order_id":     trade.get("binance_order_id"),
            "event_hedged":         False,
            "event_hedge_pct":      0.0,
            "pre_event_lot_size":   trade["lot_size"],
            "hours_since_tp1":      0.0,
            "sl_compressed_count":  0,
        }

        with self._lock:
            self._positions[trade_id] = position
            self._save()

        # DB mirror outside lock — I/O doesn't need to hold the position lock
        try:
            from core.database_manager import db
            db.upsert_position(position)
        except Exception as e:
            logger.warning(f"[Positions] DB mirror failed: {e}")

        logger.info(
            f"[Positions] Opened: {position['symbol']} "
            f"{position['direction'].upper()} @ {position['entry_price']} "
            f"| SL={position['current_sl']} TP={position['current_tp']} "
            f"| Grade={position['grade']} Risk={position['risk_pct']}% "
            f"| ID={trade_id}"
        )
        return trade_id

    # ─────────────────────────────────────────────────────────────────────────
    # UPDATES
    # ─────────────────────────────────────────────────────────────────────────

    def update_sl(self, trade_id: str, new_sl: float,
                   reason: str = "") -> bool:
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos:
                logger.warning(f"[Positions] update_sl: {trade_id} not found.")
                return False

            old_sl    = pos["current_sl"]
            direction = pos["direction"]

            if direction in ("buy", "long") and new_sl <= old_sl:
                return False
            if direction in ("sell", "short") and new_sl >= old_sl:
                return False

            pos["current_sl"]   = round(new_sl, 5)
            pos["last_updated"] = datetime.now(timezone.utc).isoformat()
            self._save()

        logger.info(
            f"[Positions] SL updated: {pos['symbol']} {old_sl}→{new_sl} ({reason})"
        )

        # Sync SL to MT5 if this is an MT5 position
        if pos.get("exchange") == "mt5" and pos.get("mt5_ticket"):
            try:
                from brokers.mt5_agent import get_mt5
                broker = get_mt5()
                if not broker or not broker.is_connected():
                    return True
                expected_login = pos.get("account_login")
                if expected_login and broker._mt5 is not None:
                    acc_info = broker._mt5.account_info()
                    if not acc_info or str(getattr(acc_info, "login", "")) != str(expected_login):
                        logger.warning(
                            f"[Positions] Skipping MT5 SL sync for {pos['symbol']} (#{pos['mt5_ticket']}): "
                            f"active login {getattr(acc_info, 'login', None)} != {expected_login}"
                        )
                        return True
                success, actual_sl, actual_tp = broker.modify_sl(pos["mt5_ticket"], new_sl)
                if success:
                    with self._lock:
                        pos = self._positions.get(trade_id)
                        if pos:
                            pos["current_sl"] = actual_sl
                            self._save()
            except Exception as e:
                logger.warning(f"[Positions] MT5 SL sync failed: {e}")

        return True

    def update_tp(self, trade_id: str, new_tp: float,
                   reason: str = "") -> bool:
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos:
                logger.warning(f"[Positions] update_tp: {trade_id} not found.")
                return False

            old_tp    = pos["current_tp"]
            direction = pos["direction"]

            if direction in ("buy", "long") and new_tp <= old_tp:
                return False
            if direction in ("sell", "short") and new_tp >= old_tp:
                return False

            pos["current_tp"] = round(new_tp, 5)
            pos["tp_extensions"].append({
                "time":   datetime.now(timezone.utc).isoformat(),
                "old_tp": old_tp,
                "new_tp": round(new_tp, 5),
                "reason": reason,
            })
            pos["last_updated"] = datetime.now(timezone.utc).isoformat()
            symbol = pos["symbol"]
            self._save()

        logger.info(
            f"[Positions] TP EXTENDED: {symbol} {old_tp}→{new_tp} ({reason})"
        )
        self._notify(
            f"📈 TP EXTENDED: {symbol}\n"
            f"   {old_tp} → {new_tp}\n"
            f"   Reason: {reason}"
        )
        return True

    def mark_tp1_hit(self, trade_id: str):
        with self._lock:
            pos = self._positions.get(trade_id)
            if pos:
                pos["tp1_hit"]      = True
                pos["last_updated"] = datetime.now(timezone.utc).isoformat()
                self._save()

    # ─────────────────────────────────────────────────────────────────────────
    # PARTIAL CLOSE (calls update_sl → RLock re-entrant handles this)
    # ─────────────────────────────────────────────────────────────────────────

    def partial_close(self, trade_id: str, close_pct: float,
                       at_price: float, r_level: float,
                       new_sl: Optional[float] = None) -> dict:
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos:
                return {"error": f"Trade {trade_id} not found"}

            entry         = pos["entry_price"]
            old_remaining = pos["remaining_pct"]
            closed_this   = old_remaining * (close_pct / 100)
            new_remaining = old_remaining - closed_this

            if entry == 0:
                return {"error": f"Trade {trade_id} has entry_price=0 — cannot compute PnL"}
            if pos["direction"] in ("buy", "long"):
                pnl_pct = (at_price - entry) / entry * 100
            else:
                pnl_pct = (entry - at_price) / entry * 100

            booking = {
                "time":                   datetime.now(timezone.utc).isoformat(),
                "r_level":                r_level,
                "at_price":               round(at_price, 5),
                "close_pct":              round(close_pct, 2),
                "closed_pct_of_original": round(closed_this, 2),
                "pnl_pct":                round(pnl_pct, 4),
            }

            pos["remaining_pct"] = round(new_remaining, 2)
            pos["bookings"].append(booking)
            pos["last_updated"]  = datetime.now(timezone.utc).isoformat()
            symbol = pos["symbol"]
            self._save()

        # update_sl acquires the lock itself — RLock allows re-entry
        if new_sl is not None:
            self.update_sl(trade_id, new_sl,
                           reason=f"partial book at {r_level}R")

        logger.info(
            f"[Positions] Partial close: {symbol} "
            f"{close_pct}% at {at_price} ({r_level}R) | "
            f"Remaining: {new_remaining:.1f}%"
        )
        self._notify(
            f"📊 PARTIAL CLOSE: {symbol}\n"
            f"   Closed {close_pct:.0f}% at {at_price}\n"
            f"   R level: +{r_level:.1f}R\n"
            f"   Remaining: {new_remaining:.1f}%"
        )
        return booking

    # ─────────────────────────────────────────────────────────────────────────
    # EVENT HEDGING
    # ─────────────────────────────────────────────────────────────────────────

    def apply_event_hedge(self, trade_id: str,
                           reduce_pct: float = 50.0,
                           event_name: str = "") -> bool:
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos or pos.get("event_hedged"):
                return False

            reduce_pct = min(max(reduce_pct, 0.0), 99.0)  # guard against ≥100% → negative lot
            pos["pre_event_lot_size"] = pos["lot_size"]
            pos["lot_size"]           = round(
                pos["lot_size"] * (1 - reduce_pct / 100), 4
            )
            pos["event_hedged"]    = True
            pos["event_hedge_pct"] = reduce_pct
            pos["last_updated"]    = datetime.now(timezone.utc).isoformat()
            symbol = pos["symbol"]
            self._save()

        logger.info(
            f"[Positions] Event hedge: {symbol} "
            f"{pos['pre_event_lot_size']}→{pos['lot_size']} "
            f"({reduce_pct}% for {event_name})"
        )
        return True

    def restore_after_event(self, trade_id: str) -> bool:
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos or not pos.get("event_hedged"):
                return False

            pos["lot_size"]        = pos["pre_event_lot_size"]
            pos["event_hedged"]    = False
            pos["event_hedge_pct"] = 0.0
            pos["last_updated"]    = datetime.now(timezone.utc).isoformat()
            symbol = pos["symbol"]
            self._save()

        logger.info(
            f"[Positions] Event restored: {symbol} →{pos['lot_size']}"
        )
        return True

    # ─────────────────────────────────────────────────────────────────────────
    # CLOSE
    # ─────────────────────────────────────────────────────────────────────────

    def close(self, trade_id: str, exit_price: float,
               r_multiple: float, outcome: str) -> Optional[dict]:
        """
        Fully close a position.
        Lock held only for the mutation. All downstream calls (DB, streak,
        paper equity, Telegram) happen outside the lock to avoid
        holding it during potentially slow I/O operations.
        """
        with self._lock:
            pos = self._positions.get(trade_id)
            if not pos:
                logger.warning(f"[Positions] close: {trade_id} not found.")
                return None

            already_closed = trade_id in self._closed_ids
            open_time  = datetime.fromisoformat(pos["open_time"])
            close_time = datetime.now(timezone.utc)
            hold_h     = (close_time - open_time).total_seconds() / 3600
            risk_pct   = pos.get("risk_pct", 1.0)

            closed_trade = {
                **pos,
                "exit_price":      round(exit_price, 5),
                "r_multiple":      round(r_multiple, 3),
                "outcome":         outcome,
                "close_time":      close_time.isoformat(),
                "hold_duration_h": round(hold_h, 2),
                "pnl_pct":         round(r_multiple * risk_pct, 4),
            }

            del self._positions[trade_id]
            self._save()
            if not already_closed:
                self._closed_ids.append(trade_id)
                self._save_closed_ids()

        if already_closed:
            logger.info(f"[Positions] Suppressing duplicate close notifications for {trade_id}")
            try:
                from core.database_manager import db
                db.delete_position(trade_id)
            except Exception:
                pass
            return closed_trade

        # ── All downstream work outside the lock ──────────────────────────
        # This prevents holding the lock during DB writes, HTTP calls, etc.

        try:
            from core.database_manager import db
            db.save_trade(closed_trade)
            db.delete_position(trade_id)
        except Exception as e:
            logger.warning(f"[Positions] DB save failed: {e}")

        try:
            signal_id = pos.get("signal_id")
            if signal_id:
                from core.database_manager import db
                db.update_ml_outcome(signal_id, outcome, r_multiple)
        except Exception as e:
            logger.warning(f"[Positions] ML outcome backfill failed: {e}")

        try:
            from core.streak_state import streak
            streak.record_trade_result(r_multiple)
        except Exception as e:
            logger.warning(f"[Positions] Streak update failed: {e}")

        try:
            from interfaces.telegram_interface import tg
            tg.send_trade_close(closed_trade)
        except Exception:
            pass

        logger.info(
            f"[Positions] Closed: {pos['symbol']} "
            f"| {outcome} | {r_multiple:+.2f}R "
            f"| held {hold_h:.1f}h"
        )

        # ── Zone 2: Jarvis post-mortem (async, non-blocking) ──────────────
        try:
            from intelligence.jarvis_llm import get_jarvis
            get_jarvis().write_trade_postmortem(closed_trade, run_async=True)
        except Exception:
            pass

        # ── Zone 4: Content factory (async, A+ trades only) ───────────────
        try:
            from content.trade_recap import get_content_factory
            get_content_factory().generate_trade_recap(
                pos["trade_id"], run_async=True
            )
        except Exception:
            pass

        # ── v12: Trade Autopsy — self-learning from every trade ───────────
        try:
            import threading
            from intelligence.trade_autopsy import get_autopsy
            threading.Thread(
                target=get_autopsy().analyze_trade,
                args=(closed_trade,),
                daemon=True,
                name=f"Autopsy-{pos['symbol']}",
            ).start()
        except Exception:
            pass

        return closed_trade

    # ─────────────────────────────────────────────────────────────────────────
    # QUERIES (read-only — lock for consistency, released immediately)
    # ─────────────────────────────────────────────────────────────────────────

    def get_all(self) -> List[dict]:
        with self._lock:
            return list(self._positions.values())

    def get(self, trade_id: str) -> Optional[dict]:
        with self._lock:
            return self._positions.get(trade_id)

    def get_by_symbol(self, symbol: str) -> Optional[dict]:
        with self._lock:
            for p in self._positions.values():
                if p["symbol"] == symbol:
                    return p
            return None

    def has_open_position(self, symbol: str, strategy_id: Optional[str] = None) -> bool:
        with self._lock:
            if strategy_id is not None:
                return any(
                    p["symbol"] == symbol and p.get("strategy_id") == strategy_id
                    for p in self._positions.values()
                )
            return any(
                p["symbol"] == symbol for p in self._positions.values()
            )

    def count(self, strategy_id: Optional[str] = None) -> int:
        with self._lock:
            if strategy_id is not None:
                return sum(1 for p in self._positions.values() if p.get("strategy_id") == strategy_id)
            return len(self._positions)

    def count_by_strategy(self, strategy_id: str) -> int:
        """Used by the orderflow_btc concurrency limiter (core/trading_loop.py) --
        that strategy's own walk-forward validation observed up to 24
        concurrent trades per fold in backtest and its STRATEGY_DEFS entry
        explicitly flags a rate-limiter as required before live deployment.
        This is what that limiter checks against."""
        with self._lock:
            return sum(1 for p in self._positions.values() if p.get("strategy_id") == strategy_id)

    def get_summary_message(self) -> str:
        with self._lock:
            positions_snapshot = list(self._positions.values())

        try:
            from infra.node_orchestrator import orchestrator
            my_node = orchestrator.get_active_node()
        except Exception:
            my_node = "unknown"

        try:
            from data.market_data_router import get_data_router
            router = get_data_router()
        except Exception:
            router = None
            
        if not positions_snapshot:
            return f"🟢 No open positions. (Node: {my_node})"

        lines = [
            f"📊 OPEN POSITIONS ({len(positions_snapshot)}) - Node: {my_node}",
            "───────────────────────────"
        ]
        for pos in positions_snapshot:
            direction = (
                "🟢 LONG" if pos["direction"] in ("buy", "long")
                else "🔴 SHORT"
            )
            tp_ext = len(pos.get("tp_extensions", []))
            
            floating_r_str = ""
            if router:
                try:
                    price = router.get_live_price(pos["symbol"])
                    if price:
                        entry = pos["entry_price"]
                        original_sl = pos.get("original_sl", pos["current_sl"])
                        sl_dist = abs(entry - original_sl)
                        if sl_dist <= 0: sl_dist = entry * 0.001
                        
                        if pos["direction"] in ("buy", "long"):
                            r = (price - entry) / sl_dist
                        else:
                            r = (entry - price) / sl_dist
                        floating_r_str = f"  Float : {r:+.2f}R\n"
                except Exception:
                    pass

            lines.append(
                f"\n{direction} {pos['symbol']}\n"
                f"  Entry : {pos['entry_price']}\n"
                f"  SL    : {pos['current_sl']}\n"
                f"  TP    : {pos['current_tp']}\n"
                + (f"  Ext   : +{tp_ext}\n" if tp_ext else "") +
                floating_r_str +
                f"  Remain: {pos.get('remaining_pct',100):.0f}%\n"
                f"  Grade : {pos.get('grade','?')} | "
                f"Risk: {pos.get('risk_pct',1.0):.2f}%\n"
                f"  Opened: {pos.get('open_time','?')[:10]}"
            )
        return "\n".join(lines)

    def _notify(self, msg: str):
        try:
            from interfaces.telegram_interface import tg
            tg.send(msg)
        except Exception:
            pass


# ── Singleton ─────────────────────────────────────────────────────────────────
positions = PositionTracker()
