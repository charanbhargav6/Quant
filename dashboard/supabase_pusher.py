"""
CRAVE v10.4 — Supabase Pusher
==============================
Server-side writer that syncs engine state → Supabase.
Uses the SERVICE ROLE KEY — never exposed to the browser.

WHAT IT PUSHES
──────────────
  Realtime (every 30 s):  crave_system_status, crave_nodes
  On change (every 5 s):  crave_open_positions (diff-detected)
  On trade close:         crave_trades
  On session close:       crave_daily_pnl
  Periodic (60 s):        crave_paper_equity, crave_portfolio_heat

SECURITY
────────
  Uses SUPABASE_SERVICE_KEY from .env — bypasses RLS for writes.
  Browser only receives SUPABASE_URL + SUPABASE_KEY (anon) via
  GET /api/supabase/config — service key is never sent to browser.

USAGE
─────
  from dashboard.supabase_pusher import get_pusher

  pusher = get_pusher()
  pusher.start()              # background thread
  pusher.push_trade(trade)    # call on trade close
  pusher.push_alert(alert)    # call on alert change
  pusher.stop()
"""

import os
import json
import logging
import threading
import time
import psutil
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger("crave.supabase_pusher")


class SupabasePusher:
    """
    Manages all Supabase writes from the engine.
    Thread-safe. Non-blocking (uses background thread).
    All writes are fire-and-forget with error logging.
    """

    HEARTBEAT_INTERVAL_S   = 30   # crave_system_status + crave_nodes
    POSITION_INTERVAL_S    = 5    # crave_open_positions (diff-detected)
    HEAT_INTERVAL_S        = 60   # crave_portfolio_heat
    TRADE_SYNC_INTERVAL_S  = 60   # crave_trades + crave_daily_pnl (live MT5 sync)

    def __init__(self):
        self._sb          = None        # supabase client
        self._running     = False
        self._thread: Optional[threading.Thread] = None
        self._pos_snapshot: dict = {}   # trade_id → profit snapshot for diff
        self._synced_closed: set = set()
        self._positions_cleaned_once = False
        self._start_time  = time.time()
        self._last_health_ts = 0.0
        self._last_health = None
        self._last_full_sync_ts = None
        self._synced_counts = {"trades": 0, "backtests": 0, "prop_evals": 0, "accounts": 0, "strategies": 0}

    # ─────────────────────────────────────────────────────────────────────────
    # CLIENT
    # ─────────────────────────────────────────────────────────────────────────

    def _get_client(self):
        """Lazy-init Supabase client using SERVICE role key."""
        if self._sb:
            return self._sb
        try:
            from supabase import create_client
            url = os.environ.get("SUPABASE_URL") or os.environ.get("NEXT_PUBLIC_SUPABASE_URL", "")
            # Service key first — bypasses RLS for writes
            key = (
                os.environ.get("SUPABASE_SERVICE_KEY")
                or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
                or os.environ.get("SUPABASE_KEY", "")
            )
            if not url or not key or "YOUR_PROJECT" in url:
                return None
            self._sb = create_client(url, key)
            logger.info("[Pusher] Supabase client initialised")
            return self._sb
        except ImportError:
            logger.warning("[Pusher] supabase-py not installed — run: pip install supabase")
        except Exception as e:
            logger.warning(f"[Pusher] Client init failed: {e}")
        return None

    def _upsert(self, table: str, row: dict, on_conflict: str = "id"):
        """Upsert a single row. Non-fatal on error."""
        sb = self._get_client()
        if not sb:
            return
        try:
            sb.table(table).upsert(row, on_conflict=on_conflict).execute()
        except Exception as e:
            logger.debug(f"[Pusher] upsert {table} failed: {e}")

    def _upsert_safe(self, table: str, row: dict, match_col: str, match_val: Any):
        """Upsert by conflict column or fall back to select-then-update/insert when no UNIQUE index exists."""
        sb = self._get_client()
        if not sb:
            return False
        try:
            sb.table(table).upsert(row, on_conflict=match_col).execute()
            return True
        except Exception:
            try:
                existing = sb.table(table).select("id").eq(match_col, match_val).limit(1).execute()
                if existing.data:
                    sb.table(table).update(row).eq(match_col, match_val).execute()
                else:
                    sb.table(table).insert(row).execute()
                return True
            except Exception as e2:
                logger.debug(f"[Pusher] _upsert_safe {table} failed: {e2}")
                return False

    def _insert(self, table: str, row: dict):
        """Insert a single row. Non-fatal on error."""
        sb = self._get_client()
        if not sb:
            return
        try:
            sb.table(table).insert(row).execute()
        except Exception as e:
            logger.debug(f"[Pusher] insert {table} failed: {e}")

    def _delete_where(self, table: str, column: str, values: list):
        """Delete rows no longer needed (e.g., closed positions)."""
        sb = self._get_client()
        if not sb or not values:
            return
        try:
            sb.table(table).delete().in_(column, values).execute()
        except Exception as e:
            logger.debug(f"[Pusher] delete {table} failed: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # SYSTEM STATUS / HEARTBEAT
    # ─────────────────────────────────────────────────────────────────────────

    def _push_system_status(self):
        """Push bot health row — one row per node, upserted on node_name."""
        try:
            from quant_server import check_conn, get_broker_agent
            conn   = check_conn()
            mt5    = get_broker_agent()
            info   = mt5.get_account_info() if (mt5 and conn.get("mt5")) else {}
            equity = info.get("equity", 0.0) if info else 0.0
            profit = info.get("profit",  0.0) if info else 0.0
        except Exception:
            conn = {}; equity = 0.0; profit = 0.0

        try:
            from core.streak_state import streak
            st  = streak.get_status()
            cb  = bool(st.get("circuit_breaker_active", False))
            dd  = float(str(st.get("today_pnl_pct", 0)).replace("%", ""))
        except Exception:
            cb = False; dd = 0.0

        try:
            pos_count = len(get_broker_agent().get_positions()) if get_broker_agent() else 0
        except Exception:
            pos_count = 0

        uptime = int(time.time() - self._start_time)

        row = {
            "node_name":        os.environ.get("NODE_NAME", "laptop"),
            "active_node":      os.environ.get("NODE_NAME", "laptop"),
            "bot_running":      True,
            "engine_mode":      "LIVE",
            "engine_version":   "v10.4",
            "trading_mode":     "live",
            "mt5_connected":    bool(conn.get("mt5", False)),
            "binance_connected":bool(conn.get("binance", False)),
            "zerodha_connected":bool(conn.get("zerodha", False)),
            "open_positions":   pos_count,
            "today_pnl":        round(profit, 2),
            "today_pnl_pct":    round(dd, 4),
            "total_equity":     round(equity, 2),
            "circuit_breaker":  cb,
            "cpu_pct":          round(psutil.cpu_percent(interval=None), 2),
            "ram_pct":          round(psutil.virtual_memory().percent, 2),
            "uptime_seconds":   uptime,
            "last_heartbeat":   datetime.now(timezone.utc).isoformat(),
            "updated_at":       datetime.now(timezone.utc).isoformat(),
        }
        self._upsert("crave_system_status", row, on_conflict="node_name")

    # ─────────────────────────────────────────────────────────────────────────
    # NODE HEALTH
    # ─────────────────────────────────────────────────────────────────────────

    def _push_node_health(self):
        """Push this node's health metrics."""
        try:
            disk = psutil.disk_usage("/").percent
        except Exception:
            disk = 0.0
        row = {
            "node_name":       os.environ.get("NODE_NAME", "laptop"),
            "status":          "active",
            "cpu_pct":         round(psutil.cpu_percent(interval=None), 2),
            "ram_pct":         round(psutil.virtual_memory().percent, 2),
            "disk_pct":        round(disk, 2),
            "uptime_seconds":  int(time.time() - self._start_time),
            "last_heartbeat":  datetime.now(timezone.utc).isoformat(),
        }
        self._upsert("crave_nodes", row, on_conflict="node_name")

    # ─────────────────────────────────────────────────────────────────────────
    # OPEN POSITIONS  (diff-detected)
    # ─────────────────────────────────────────────────────────────────────────

    def _push_positions(self):
        """
        Push open positions to Supabase.
        Only upserts rows where profit changed ≥ $0.50.
        Deletes rows for positions that closed since last poll.
        """
        try:
            from quant_server import get_broker_agent, check_conn, live_price
            conn = check_conn()
            mt5  = get_broker_agent()
            if not conn.get("mt5") or not mt5:
                return

            info    = mt5.get_account_info() or {}
            balance = info.get("balance", 1.0)
            positions = mt5.get_positions()

            live_ids = set()
            for pos in positions:
                trade_id = str(pos.get("ticket") or pos.get("id", ""))
                if not trade_id:
                    continue
                live_ids.add(trade_id)

                profit = round(pos.get("profit", 0), 2)
                prev   = self._pos_snapshot.get(trade_id)
                if prev is not None and abs(profit - prev) < 0.50:
                    continue  # no meaningful change — skip

                self._pos_snapshot[trade_id] = profit

                sym = pos.get("symbol", "")
                price = live_price(mt5, sym) if sym else 0.0
                entry = pos.get("entry_price", 0)
                sym_up = sym.upper()
                if "JPY" in sym_up:                        mult = 100
                elif "XAU" in sym_up:                     mult = 10
                elif any(c in sym_up for c in ("BTC","ETH","SOL")): mult = 1
                else:                                     mult = 10000
                direction = pos.get("direction", "buy")
                pips = round((price - entry) * mult, 1) if direction == "buy" \
                       else round((entry - price) * mult, 1)

                row = {
                    "trade_id":     trade_id,
                    "ticket":       pos.get("ticket"),
                    "account_id":   "mt5",
                    "symbol":       sym,
                    "direction":    direction,
                    "volume":       pos.get("volume", 0),
                    "entry_price":  entry,
                    "current_price":round(price, 6),
                    "stop_loss":    pos.get("current_sl") or pos.get("stop_loss") or 0,
                    "take_profit":  pos.get("current_tp") or pos.get("take_profit") or 0,
                    "tp1_price":    pos.get("tp1_price"),
                    "tp1_hit":      bool(pos.get("tp1_hit", False)),
                    "remaining_pct":float(pos.get("remaining_pct", 100)),
                    "profit":       profit,
                    "profit_pct":   round(profit / max(balance, 1) * 100, 4),
                    "pips_moved":   pips,
                    "swap":         pos.get("swap", 0),
                    "strategy_id":  pos.get("strategy_id") or pos.get("comment", ""),
                    "grade":        pos.get("grade"),
                    "confidence":   pos.get("confidence"),
                    "exchange":     "mt5",
                    "is_paper":     bool(pos.get("is_paper", False)),
                    "node":         os.environ.get("NODE_NAME", "laptop"),
                    "open_time":    pos.get("open_time", datetime.now(timezone.utc).isoformat()),
                    "atr_at_open":  pos.get("atr_at_open"),
                    "last_updated": datetime.now(timezone.utc).isoformat(),
                }
                self._upsert("crave_open_positions", row, on_conflict="trade_id")

            # Clean up rows for positions that closed (including leftovers from prior runs)
            closed_ids = set(self._pos_snapshot.keys()) - live_ids
            if not self._positions_cleaned_once:
                sb = self._get_client()
                if sb:
                    try:
                        existing = sb.table("crave_open_positions").select("trade_id").execute()
                        stale_ids = [
                            str(r["trade_id"]) for r in (existing.data or [])
                            if str(r.get("trade_id", "")) not in live_ids
                        ]
                        closed_ids |= set(stale_ids)
                        self._positions_cleaned_once = True
                    except Exception as e:
                        logger.debug(f"[Pusher] stale open-position cleanup error: {e}")
            if closed_ids:
                self._delete_where("crave_open_positions", "trade_id", list(closed_ids))
                for cid in closed_ids:
                    self._pos_snapshot.pop(cid, None)

        except Exception as e:
            logger.debug(f"[Pusher] _push_positions: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # LIVE CLOSED TRADES SYNC (MT5 → crave_trades)
    # ─────────────────────────────────────────────────────────────────────────

    def _sync_mt5_closed_trades(self):
        """Sync recent MT5 closed deals into Supabase crave_trades and SQLite."""
        try:
            from quant_server import get_broker_agent, check_conn, _resolve_strategy_label, get_db_agent
            conn = check_conn()
            mt5  = get_broker_agent()
            if not conn.get("mt5") or not mt5:
                return
            info = mt5.get_account_info() or {}
            bal  = float(info.get("balance", 0) or 0)
            acct_id = str(info.get("login", "mt5") or "mt5")
            closed = mt5.get_closed_trades(days=60) or []
            db = get_db_agent()

            try:
                from core.strategy_registry import list_strategies as _list_strats
                _canon_ids = {str(s.get("id")): s for s in _list_strats() if s.get("id")}
            except Exception:
                _canon_ids = {}

            for t in closed:
                tid = f"MT5_{t['ticket']}"
                if tid in self._synced_closed:
                    continue
                net_profit = float(t.get("net_profit") if t.get("net_profit") is not None else (t.get("profit", 0) or 0))
                pct = round(net_profit / bal * 100, 4) if bal > 0 else 0.0
                r_est = round(net_profit / (bal * 0.01), 3) if bal > 0 else 0.0
                cmt_raw = str(t.get("comment") or "")
                cmt_prefix = cmt_raw.split("|", 1)[0].strip() if "|" in cmt_raw else ""
                if cmt_prefix and cmt_prefix in _canon_ids:
                    strat_id = cmt_prefix
                else:
                    strat_id = _resolve_strategy_label(
                        t.get("magic", 0), cmt_raw, t.get("symbol", "")
                    )
                close_cmt = str(t.get("close_comment", "")).lower()
                if "[tp" in close_cmt:
                    outcome = "take_profit"
                elif "[sl" in close_cmt:
                    outcome = "stop_loss"
                else:
                    outcome = "win" if net_profit > 0 else "loss" if net_profit < 0 else "breakeven"

                entry_px = float(t.get("entry_price", 0) or 0)
                stop_loss_px = float(t.get("sl") or t.get("stop_loss") or entry_px or 0.0)
                row = {
                    "trade_id":       tid,
                    "ticket":         t.get("ticket"),
                    "account_id":     acct_id,
                    "symbol":         t.get("symbol", ""),
                    "direction":      t.get("direction", ""),
                    "volume":         float(t.get("volume", 0) or 0),
                    "entry_price":    entry_px,
                    "exit_price":     float(t.get("exit_price", 0) or 0),
                    "stop_loss":      stop_loss_px,
                    "profit_dollars": round(net_profit, 2),
                    "profit_pct":     pct,
                    "pnl_pct":        pct,
                    "r_multiple":     r_est,
                    "outcome":        outcome,
                    "strategy_id":    strat_id,
                    "node":           os.environ.get("NODE_NAME", "laptop"),
                    "exchange":       "mt5",
                    "is_paper":       False,
                    "open_time":      t.get("open_time") or t.get("close_time", ""),
                    "close_time":     t.get("close_time", ""),
                    "created_at":     datetime.now(timezone.utc).isoformat(),
                }
                self._upsert("crave_trades", row, on_conflict="trade_id")
                if db:
                    try:
                        # Avoid duplicating trades already logged by PositionTracker.close()
                        existing = db.query_one(
                            "SELECT 1 FROM trades WHERE trade_id=? OR "
                            "(symbol=? AND direction=? AND is_paper=0 "
                            "AND ABS(strftime('%s', close_time) - strftime('%s', ?)) <= 120)",
                            (tid, row["symbol"], row["direction"], row["close_time"]),
                        )
                        if not existing:
                            db.save_trade({**row, "lot_size": row["volume"]})
                    except Exception as e:
                        logger.debug(f"[Pusher] DB save_trade error for {tid}: {e}")
                self._synced_closed.add(tid)
        except Exception as e:
            logger.debug(f"[Pusher] _sync_mt5_closed_trades: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # PORTFOLIO HEAT
    # ─────────────────────────────────────────────────────────────────────────

    def _push_portfolio_heat(self):
        """Snapshot exposure heatmap → crave_portfolio_heat."""
        try:
            from quant_server import get_broker_agent, check_conn
            conn = check_conn()
            mt5  = get_broker_agent()
            if not conn.get("mt5") or not mt5:
                return
            info    = mt5.get_account_info() or {}
            equity  = info.get("equity", 0.0)
            positions = mt5.get_positions()

            exposure_map: dict = {}
            for pos in positions:
                sym = pos.get("symbol", "")
                vol = pos.get("volume", 0)
                exposure_map[sym] = exposure_map.get(sym, 0) + vol

            total_vol = sum(exposure_map.values())
            items = [
                {
                    "symbol": k,
                    "direction": "mixed",
                    "volume": round(v, 4),
                    "pct_of_equity": round(v / total_vol * 100, 2) if total_vol else 0,
                    "floating_pnl": 0,
                }
                for k, v in exposure_map.items()
            ] if exposure_map else [{"symbol": "No Open Risk", "pct_of_equity": 100}]

            row = {
                "account_id":   "mt5",
                "snapshot_ts":  datetime.now(timezone.utc).isoformat(),
                "total_equity": round(equity, 2),
                "items":        json.dumps(items),
                "corr_groups":  "[]",
            }
            self._insert("crave_portfolio_heat", row)
        except Exception as e:
            logger.debug(f"[Pusher] _push_portfolio_heat: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # PUBLIC: PUSH TRADE ON CLOSE
    # Call this from the trade close path (does not touch execution logic)
    # ─────────────────────────────────────────────────────────────────────────

    def push_trade(self, trade: dict):
        """
        Push a closed trade to crave_trades.
        Call after recording to SQLite — this is an async mirror, not the source.
        """
        try:
            row = {
                "trade_id":      str(trade.get("trade_id") or trade.get("ticket", "")),
                "ticket":        trade.get("ticket"),
                "account_id":    str(trade.get("account_id", "mt5")),
                "symbol":        trade.get("symbol", ""),
                "direction":     trade.get("direction", ""),
                "volume":        float(trade.get("volume") or trade.get("lot_size") or 0),
                "entry_price":   trade.get("entry_price"),
                "exit_price":    trade.get("exit_price"),
                "stop_loss":     trade.get("stop_loss"),
                "tp1_price":     trade.get("tp1_price"),
                "tp2_price":     trade.get("tp2_price"),
                "profit_dollars":trade.get("profit_dollars") or trade.get("profit"),
                "profit_pct":    trade.get("profit_pct") or trade.get("pnl_pct"),
                "r_multiple":    trade.get("r_multiple"),
                "outcome":       trade.get("outcome"),
                "grade":         trade.get("grade"),
                "confidence":    trade.get("confidence"),
                "strategy_id":   trade.get("strategy_id") or trade.get("node"),
                "node":          trade.get("node") or os.environ.get("NODE_NAME", "laptop"),
                "exchange":      trade.get("exchange", "mt5"),
                "is_paper":      bool(trade.get("is_paper", False)),
                "open_time":     trade.get("open_time", ""),
                "close_time":    trade.get("close_time", datetime.now(timezone.utc).isoformat()),
                "hold_duration_h": trade.get("hold_duration_h"),
                "notes":         json.dumps(trade.get("notes", {})) if trade.get("notes") else None,
                "created_at":    datetime.now(timezone.utc).isoformat(),
            }
            # Run in thread so it doesn't block the trading loop
            threading.Thread(
                target=self._upsert,
                args=("crave_trades", row, "trade_id"),
                daemon=True
            ).start()
        except Exception as e:
            logger.debug(f"[Pusher] push_trade failed: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # PUBLIC: PUSH ALERT
    # ─────────────────────────────────────────────────────────────────────────

    def push_alert(self, alert: dict):
        """Push or update a risk/news alert."""
        try:
            row = {
                "alert_id":       alert.get("alert_id", f"alrt_{int(time.time())}"),
                "level":          alert.get("level", "info"),
                "category":       alert.get("category", "system"),
                "text":           alert.get("text", ""),
                "symbol":         alert.get("symbol"),
                "account_id":     alert.get("account_id"),
                "action_required":bool(alert.get("action_required", False)),
                "auto_action":    alert.get("auto_action"),
                "is_active":      bool(alert.get("is_active", True)),
                "ts":             alert.get("ts", datetime.now(timezone.utc).isoformat()),
                "expires_at":     alert.get("expires_at"),
            }
            threading.Thread(
                target=self._upsert,
                args=("crave_alerts", row, "alert_id"),
                daemon=True
            ).start()
        except Exception as e:
            logger.debug(f"[Pusher] push_alert failed: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # PUBLIC: PUSH DAILY P&L  (call at session close)
    # ─────────────────────────────────────────────────────────────────────────

    def push_daily_pnl(self, account_id: str = "mt5"):
        """Snapshot today's session P&L into crave_daily_pnl."""
        try:
            from quant_server import check_conn, get_broker_agent, get_db_agent
            conn = check_conn()
            mt5  = get_broker_agent()
            db   = get_db_agent()

            info    = mt5.get_account_info() if (mt5 and conn.get("mt5")) else {}
            equity  = info.get("equity", 0.0) if info else 0.0
            balance = info.get("balance", 0.0) if info else 0.0

            today_real = 0.0; wins = 0; losses = 0
            if db:
                rows = db.query(
                    "SELECT pnl_pct, r_multiple FROM trades "
                    "WHERE date(close_time)=date('now') AND is_paper=0", ()
                )
                for r in rows:
                    pnl = (r.get("pnl_pct") or 0) * balance / 100
                    today_real += pnl
                    rm = r.get("r_multiple") or 0
                    if rm > 0: wins += 1
                    else: losses += 1
            if (wins + losses) == 0 and mt5 and conn.get("mt5"):
                today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                for ct in (mt5.get_closed_trades(days=2) or []):
                    if str(ct.get("close_time", "")).startswith(today_iso):
                        p = float(ct.get("profit", 0) or 0)
                        today_real += p
                        if p > 0: wins += 1
                        else: losses += 1

            from core.streak_state import streak
            st  = streak.get_status()
            cb  = bool(st.get("circuit_breaker_active", False))
            cld = int(st.get("consecutive_loss_days", 0))
            dd  = float(str(st.get("today_pnl_pct", 0)).replace("%", ""))

            from datetime import date as date_cls
            session_date = date_cls.today().isoformat()

            row = {
                "account_id":             account_id,
                "session_date":           session_date,
                "close_equity":           round(equity, 2),
                "pnl_dollars":            round(today_real, 2),
                "pnl_pct":                round(dd, 4),
                "realized_pnl":           round(today_real, 2),
                "unrealized_pnl":         round(info.get("profit", 0), 2) if info else 0,
                "trades_count":           wins + losses,
                "wins":                   wins,
                "losses":                 losses,
                "max_drawdown_pct":       round(min(dd, 0), 4),
                "circuit_breaker_fired":  cb,
                "consecutive_loss_days":  cld,
                "created_at":             datetime.now(timezone.utc).isoformat(),
            }
            self._upsert("crave_daily_pnl", row, on_conflict="account_id, session_date")
        except Exception as e:
            logger.debug(f"[Pusher] push_daily_pnl failed: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # BACKGROUND LOOP
    # ─────────────────────────────────────────────────────────────────────────

    def push_backtest_result(self, snap: dict):
        """Sync a completed backtest job summary into ml_backtest_results (dataset='backtest')."""
        try:
            if not self._get_client() or not isinstance(snap, dict):
                return
            jid = str(snap.get("job_id") or snap.get("id") or "")
            if not jid:
                return
            ph = snap.get("phases") or {}
            bt_m = (ph.get("backtest") or {}).get("metrics") or snap.get("summary") or {}
            sen = ph.get("sensitivity") or {}
            sc = ((sen.get("detail") or {}).get("scorecard") or (sen.get("metrics") or {}).get("scorecard") or {})
            def _num64(val: Any) -> float:
                try:
                    return round(max(-99.0, min(99.0, float(val or 0.0))), 4)
                except Exception:
                    return 0.0

            row = {
                "run_id": jid,
                "symbol": str(snap.get("symbol") or ""),
                "dataset": "backtest",
                "rows": int(bt_m.get("trades") or 0),
                "mean_acc": _num64(float(bt_m.get("win_rate") or 0.0) / 100.0),
                "max_acc": _num64(bt_m.get("profit_factor")),
                "min_acc": _num64(bt_m.get("expectancy_r")),
                "degradation": _num64(float(bt_m.get("max_dd_pct") or 0.0) / 100.0),
                "details": {
                    "verdict": snap.get("verdict"),
                    "status": snap.get("status"),
                    "strategy_ref": snap.get("strategy_ref"),
                    "strategy_name": snap.get("strategy_name"),
                    "return_pct": bt_m.get("return_pct"),
                    "sharpe": bt_m.get("sharpe"),
                    "robustness_score": sc.get("total"),
                    "robustness_grade": sc.get("grade"),
                    "timeframe": (snap.get("provenance") or {}).get("timeframe"),
                },
                "created_at": snap.get("finished_at") or snap.get("created_at") or datetime.now(timezone.utc).isoformat(),
            }
            if self._upsert_safe("ml_backtest_results", row, "run_id", jid):
                self._synced_counts["backtests"] += 1
        except Exception as e:
            logger.debug(f"[Pusher] push_backtest_result failed: {e}")

    def push_prop_eval(self, doc: dict):
        """Sync a completed Prop Firm Validation report into ml_backtest_results (dataset='prop_eval')."""
        try:
            if not self._get_client() or not isinstance(doc, dict):
                return
            jid = str(doc.get("job_id") or "")
            if not jid:
                return
            s = doc.get("summary") or {}
            rep = doc.get("report") or {}
            row = {
                "run_id": jid,
                "symbol": ",".join(doc.get("symbols") or ["auto"]),
                "dataset": "prop_eval",
                "rows": int(s.get("accounts_tested") or doc.get("num_accounts") or 0),
                "mean_acc": round(max(0.0, min(1.0, float(s.get("funded_pass_rate_pct") or 0.0) / 100.0)), 4),
                "degradation": round(max(0.0, min(1.0, float(s.get("bust_rate_pct") or 0.0) / 100.0)), 4),
                "details": {
                    "verdict": doc.get("verdict"),
                    "profile_id": doc.get("profile_id"),
                    "profile_name": doc.get("profile_name"),
                    "strategy_refs": doc.get("strategy_refs"),
                    "strategy_names": doc.get("strategy_names"),
                    "start_date": doc.get("start_date"),
                    "end_date": doc.get("end_date"),
                    "summary": s,
                    "economics": rep.get("economics"),
                    "most_suited_instrument": s.get("most_suited_instrument"),
                },
                "created_at": doc.get("finished_at") or doc.get("created_at") or datetime.now(timezone.utc).isoformat(),
            }
            if self._upsert_safe("ml_backtest_results", row, "run_id", jid):
                self._synced_counts["prop_evals"] += 1
        except Exception as e:
            logger.debug(f"[Pusher] push_prop_eval failed: {e}")

    def push_daily_bias(self, symbol: str, bias: str, strength: float, reason: str, day_iso: str = None):
        """Sync daily directional bias into crave_daily_bias."""
        try:
            if not self._get_client():
                return
            d_str = str(day_iso or datetime.now(timezone.utc).date().isoformat())[:10]
            row = {
                "date": d_str,
                "symbol": str(symbol),
                "bias": str(bias),
                "strength": float(strength or 0.0),
                "reason": str(reason or ""),
            }
            self._insert("crave_daily_bias", row)
        except Exception as e:
            logger.debug(f"[Pusher] push_daily_bias failed: {e}")

    def push_accounts_snapshot(self, accounts: list):
        """Sync sanitized trading accounts configuration to ml_backtest_results."""
        try:
            if not self._get_client():
                return
            safe = [{
                "id": a.get("id"),
                "login": a.get("login"),
                "server": a.get("server"),
                "account_type": a.get("account_type"),
                "capital": a.get("capital"),
                "broker": a.get("broker"),
                "strategies_enabled": a.get("strategies_enabled"),
                "daily_dd_limit_pct": a.get("daily_dd_limit_pct"),
                "max_dd_limit_pct": a.get("max_dd_limit_pct"),
                "status": a.get("process_status") or a.get("status"),
            } for a in (accounts or [])]
            row = {
                "run_id": "snapshot::accounts",
                "symbol": "ALL",
                "dataset": "accounts_config",
                "rows": len(safe),
                "details": {"accounts": safe, "updated_at": datetime.now(timezone.utc).isoformat()},
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if self._upsert_safe("ml_backtest_results", row, "run_id", "snapshot::accounts"):
                self._synced_counts["accounts"] = len(safe)
        except Exception as e:
            logger.debug(f"[Pusher] push_accounts_snapshot failed: {e}")

    def push_strategies_snapshot(self, strategies: list):
        """Sync strategy registry & live/enabled flags to ml_backtest_results."""
        try:
            if not self._get_client():
                return
            safe = [{
                "id": s.get("id"),
                "name": s.get("name"),
                "timeframe": s.get("timeframe"),
                "instruments": s.get("instruments"),
                "enabled": s.get("enabled"),
                "live_ready": s.get("live_ready"),
                "params": s.get("params"),
                "status": s.get("status"),
            } for s in (strategies or [])]
            row = {
                "run_id": "snapshot::strategies",
                "symbol": "ALL",
                "dataset": "strategies_config",
                "rows": len(safe),
                "details": {"strategies": safe, "updated_at": datetime.now(timezone.utc).isoformat()},
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if self._upsert_safe("ml_backtest_results", row, "run_id", "snapshot::strategies"):
                self._synced_counts["strategies"] = len(safe)
        except Exception as e:
            logger.debug(f"[Pusher] push_strategies_snapshot failed: {e}")

    def sync_all_local_to_cloud(self, db=None) -> dict:
        """One-shot backfill of closed trades, accounts, strategies, backtests, and prop evals to Supabase."""
        counts = {"trades": 0, "backtests": 0, "prop_evals": 0, "accounts": 0, "strategies": 0}
        if not self._get_client():
            return {"ok": False, "error": "Supabase client unavailable", "counts": counts}
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent

        # 1. Accounts & closed trades from DatabaseManager
        if db is None:
            try:
                from core.database_manager import db as _db
                db = _db
            except Exception:
                db = None
        if db:
            try:
                accts = db.get_accounts() or []
                self.push_accounts_snapshot(accts)
                counts["accounts"] = len(accts)
            except Exception as e:
                logger.debug(f"[Pusher] push_accounts_snapshot error: {e}")
            try:
                recent = db.get_recent_trades(limit=50, is_paper=None) or []
                for tr in recent:
                    tid = str(tr.get("trade_id") or "")
                    if tid and tid not in self._synced_closed:
                        self.push_trade(tr)
                        self._synced_closed.add(tid)
                        counts["trades"] += 1
            except Exception as e:
                logger.debug(f"[Pusher] push_trade sync error: {e}")

        # 2. Strategies registry
        try:
            from core.strategy_registry import list_strategies
            strats = list_strategies() or []
            self.push_strategies_snapshot(strats)
            counts["strategies"] = len(strats)
        except Exception as e:
            logger.debug(f"[Pusher] push_strategies_snapshot error: {e}")

        # 3. Completed backtests (latest 20)
        try:
            from backtesting.pipeline import store as _bt_store
            for j in (_bt_store.list_jobs(20) or []):
                snap = _bt_store.read_snapshot(j["id"])
                if snap and snap.get("status") in _bt_store.TERMINAL:
                    self.push_backtest_result(snap)
                    counts["backtests"] += 1
        except Exception as e:
            logger.debug(f"[Pusher] push_backtest_result error: {e}")

        # 4. Completed prop validations (latest 20)
        try:
            pe_dir = root / "State" / "prop_evals"
            if pe_dir.exists():
                for p in sorted(pe_dir.glob("pe_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
                    doc = json.loads(p.read_text(encoding="utf-8"))
                    if doc.get("status") == "completed":
                        self.push_prop_eval(doc)
                        counts["prop_evals"] += 1
        except Exception as e:
            logger.debug(f"[Pusher] push_prop_eval error: {e}")

        self._last_full_sync_ts = datetime.now(timezone.utc).isoformat()
        self._last_health_ts = 0.0
        return {"ok": True, "counts": counts, "synced_at": self._last_full_sync_ts}

    def get_health(self, force_probe: bool = False) -> dict:
        """Return live Supabase configuration, reachability, and background pusher status."""
        url = os.environ.get("SUPABASE_URL") or os.environ.get("NEXT_PUBLIC_SUPABASE_URL", "")
        key = (
            os.environ.get("SUPABASE_SERVICE_KEY")
            or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
            or os.environ.get("SUPABASE_KEY", "")
        )
        configured = bool(url and key and "YOUR_PROJECT" not in url)
        host = url.replace("https://", "").replace("http://", "").split("/")[0] if url else ""
        now = time.time()
        if (not force_probe) and self._last_health and (now - self._last_health_ts) < 15.0:
            return {**self._last_health, "pusher_running": self._running}

        connected = False
        err = None
        if configured:
            try:
                sb = self._get_client()
                if sb:
                    sb.table("crave_system_status").select("id").limit(1).execute()
                    connected = True
                else:
                    err = "supabase client not initialized"
            except Exception as ex:
                err = str(ex)[:140]
        res = {
            "configured": configured,
            "connected": connected,
            "pusher_running": self._running,
            "host": host,
            "last_sync": self._last_full_sync_ts,
            "synced_counts": dict(self._synced_counts),
            "error": err,
        }
        self._last_health = res
        self._last_health_ts = now
        return res

    def _push_all(self):
        """Force-push all data. Called on graceful shutdown / sleep."""
        self._push_system_status()
        self._push_node_health()
        self._push_positions()
        self._sync_mt5_closed_trades()
        self._push_portfolio_heat()
        self.push_daily_pnl()
        self.sync_all_local_to_cloud()

    def _loop(self):
        """Main background thread — interval-based push."""
        hb_last    = 0
        pos_last   = 0
        sync_last  = 0
        heat_last  = 0
        full_last  = 0

        time.sleep(5)  # brief startup delay

        while self._running:
            now = time.time()

            if now - full_last >= 600:
                try:
                    self.sync_all_local_to_cloud()
                except Exception as e:
                    logger.debug(f"[Pusher] periodic full sync error: {e}")
                full_last = now

            if now - hb_last >= self.HEARTBEAT_INTERVAL_S:
                self._push_system_status()
                self._push_node_health()
                hb_last = now

            if now - pos_last >= self.POSITION_INTERVAL_S:
                self._push_positions()
                pos_last = now

            if now - sync_last >= self.TRADE_SYNC_INTERVAL_S:
                self._sync_mt5_closed_trades()
                self.push_daily_pnl()
                sync_last = now

            if now - heat_last >= self.HEAT_INTERVAL_S:
                self._push_portfolio_heat()
                heat_last = now

            time.sleep(1)

    def start(self):
        """Start background push thread."""
        if self._running:
            return
        if not self._get_client():
            logger.warning("[Pusher] Supabase not configured — pusher disabled. "
                           "Set SUPABASE_URL + SUPABASE_SERVICE_KEY in .env")
            return
        self._start_time = time.time()
        self._running    = True
        self._thread     = threading.Thread(
            target=self._loop,
            daemon=True,
            name="supabase-pusher"
        )
        self._thread.start()
        logger.info("[Pusher] Started — pushing to Supabase every 30s")

    def stop(self):
        """Stop background thread and do one final push."""
        self._running = False
        self._push_all()
        logger.info("[Pusher] Stopped. Final state pushed.")


# ─────────────────────────────────────────────────────────────────────────────
# SINGLETON
# ─────────────────────────────────────────────────────────────────────────────

_pusher_instance: Optional[SupabasePusher] = None
_pusher_lock = threading.Lock()

def get_pusher() -> SupabasePusher:
    global _pusher_instance
    with _pusher_lock:
        if _pusher_instance is None:
            _pusher_instance = SupabasePusher()
    return _pusher_instance
