"""
CRAVE v10.0 — Database Manager
================================
Abstraction layer over SQLite (now) → PostgreSQL (later).
The rest of the codebase NEVER imports sqlite3 directly.
Everything goes through this module.

To migrate to PostgreSQL later:
  python Setup/migrate_to_postgres.py
  Change DB_BACKEND = "postgresql" in .env
  Zero other code changes needed.

TABLES:
  trades        — every closed trade with full metadata
  signals       — every signal generated (traded and skipped)
  positions     — currently open positions (mirror of positions.json)
  daily_bias    — bias decisions per day per instrument
  streak_state  — circuit breaker state history
  ohlcv         — cached OHLCV candles (saves API calls)
  ml_features   — feature snapshots at each signal (for future ML training)
  paper_trades  — paper trading specific log
"""

import os
import sqlite3
import json
import uuid
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

logger = logging.getLogger("crave.database")


# ─────────────────────────────────────────────────────────────────────────────
# SCHEMA
# ─────────────────────────────────────────────────────────────────────────────

SCHEMA_SQL = """
-- ── Closed trades ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS trades (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id        TEXT    UNIQUE,         -- UUID assigned at open
    symbol          TEXT    NOT NULL,
    direction       TEXT    NOT NULL,       -- buy / sell
    entry_price     REAL    NOT NULL,
    exit_price      REAL,
    stop_loss       REAL    NOT NULL,
    tp1_price       REAL,
    tp2_price       REAL,
    lot_size        REAL    NOT NULL,
    r_multiple      REAL,                   -- final R result
    outcome         TEXT,                   -- tp2_via_tp1 / sl / tp1_then_be etc
    grade           TEXT,                   -- A+ / A / B+ / B
    confidence      INTEGER,
    exchange        TEXT,
    is_paper        INTEGER DEFAULT 1,      -- 1=paper, 0=live
    open_time       TEXT    NOT NULL,
    close_time      TEXT,
    hold_duration_h REAL,                   -- hours held
    pnl_pct         REAL,                   -- % of equity
    node            TEXT,                   -- which node executed
    notes           TEXT,                   -- JSON blob for extra data
    created_at      TEXT    DEFAULT (datetime('now'))
);

-- ── All signals (traded + skipped) ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS signals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id       TEXT    UNIQUE,
    symbol          TEXT    NOT NULL,
    direction       TEXT    NOT NULL,
    confidence      INTEGER,
    grade           TEXT,
    was_traded      INTEGER DEFAULT 0,      -- 1=trade fired, 0=skipped
    skip_reason     TEXT,                   -- why it was skipped
    entry_price     REAL,
    atr             REAL,
    session         TEXT,                   -- london / ny / asian
    macro_trend     TEXT,
    fvg_hit         INTEGER DEFAULT 0,
    ob_hit          INTEGER DEFAULT 0,
    sweep_detected  INTEGER DEFAULT 0,
    rsi_divergence  TEXT,
    volume_signal   TEXT,
    structure_event TEXT,
    signal_time     TEXT    NOT NULL,
    created_at      TEXT    DEFAULT (datetime('now'))
);

-- ── Open positions (mirror of positions.json) ───────────────────────────────
CREATE TABLE IF NOT EXISTS positions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id        TEXT    UNIQUE,
    symbol          TEXT    NOT NULL,
    direction       TEXT    NOT NULL,
    entry_price     REAL    NOT NULL,
    current_sl      REAL    NOT NULL,
    tp1_price       REAL,
    current_tp      REAL,                   -- dynamic TP (can be extended)
    original_tp2    REAL,                   -- original TP2 for reference
    lot_size        REAL    NOT NULL,
    remaining_pct   REAL    DEFAULT 100,    -- % of position still open
    tp1_hit         INTEGER DEFAULT 0,
    grade           TEXT,
    exchange        TEXT,
    is_paper        INTEGER DEFAULT 1,
    open_time       TEXT    NOT NULL,
    atr_at_open     REAL,
    sl_multiplier   REAL,
    node            TEXT,
    last_updated    TEXT    DEFAULT (datetime('now'))
);

-- ── Daily bias per instrument ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS daily_bias (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date            TEXT    NOT NULL,
    symbol          TEXT    NOT NULL,
    bias            TEXT    NOT NULL,       -- BUY / SELL / NO_TRADE
    strength        INTEGER,                -- 1-3
    reason          TEXT,
    daily_inv_level REAL,                   -- price that kills the bias
    key_levels      TEXT,                   -- JSON list
    created_at      TEXT    DEFAULT (datetime('now')),
    UNIQUE(date, symbol)
);

-- ── OHLCV cache ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ohlcv (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol          TEXT    NOT NULL,
    timeframe       TEXT    NOT NULL,       -- 1h / 4h / 1d
    time            TEXT    NOT NULL,
    open            REAL    NOT NULL,
    high            REAL    NOT NULL,
    low             REAL    NOT NULL,
    close           REAL    NOT NULL,
    volume          REAL    DEFAULT 0,
    UNIQUE(symbol, timeframe, time)
);

-- ── ML feature snapshots ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ml_features (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id       TEXT,
    symbol          TEXT    NOT NULL,
    signal_time     TEXT    NOT NULL,
    features        TEXT    NOT NULL,       -- JSON blob of all features
    outcome         TEXT,                   -- filled in when trade closes
    r_multiple      REAL,                   -- filled in when trade closes
    created_at      TEXT    DEFAULT (datetime('now'))
);

-- ── Streak/circuit breaker history ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS streak_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    date            TEXT    NOT NULL,
    day_pnl_pct     REAL,
    consecutive_loss_days INTEGER,
    circuit_breaker_fired INTEGER DEFAULT 0,
    risk_level      TEXT,                   -- streak state key
    trades_today    INTEGER DEFAULT 0,
    created_at      TEXT    DEFAULT (datetime('now'))
);

-- ── Accounts (MT5) ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_type    TEXT    NOT NULL,       -- prop, broker, demo
    login           TEXT    NOT NULL,
    password        TEXT    NOT NULL,
    server          TEXT    NOT NULL,
    capital         REAL,
    status          TEXT    DEFAULT 'disconnected', -- connected, disconnected, error
    strategies_enabled TEXT,                -- JSON list of enabled strategies
    created_at      TEXT    DEFAULT (datetime('now')),
    UNIQUE(login, server)
);

-- ── Key-value config/offset/security store ──────────────────────────────────
CREATE TABLE IF NOT EXISTS kv_store (
    key             TEXT    PRIMARY KEY,
    value           TEXT    NOT NULL,
    updated_at      TEXT    DEFAULT (datetime('now'))
);

-- ── Persistent MT5 signal execution claims (restart-safe idempotency) ───────
CREATE TABLE IF NOT EXISTS mt5_order_claims (
    signal_id       TEXT    PRIMARY KEY,
    account_login   TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL,       -- claimed, filled, failed, rejected
    ticket          INTEGER DEFAULT 0,
    reason          TEXT    DEFAULT '',
    created_at      TEXT    DEFAULT (datetime('now')),
    updated_at      TEXT    DEFAULT (datetime('now'))
);

-- ── Transaction Cost Analysis (TCA) telemetry ───────────────────────────────
CREATE TABLE IF NOT EXISTS tca_records (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id        TEXT,
    signal_id       TEXT,
    symbol          TEXT    NOT NULL,
    strategy_id     TEXT,
    direction       TEXT    NOT NULL,
    side            TEXT    NOT NULL DEFAULT 'entry', -- entry | exit
    expected_price  REAL    NOT NULL,
    fill_price      REAL    NOT NULL,
    expected_spread REAL,
    slippage_px     REAL    NOT NULL,
    slippage_r      REAL,
    risk_dist       REAL,
    latency_ms      REAL,
    exchange        TEXT,
    created_at      TEXT    DEFAULT (datetime('now'))
);

-- ── Indices for common queries ───────────────────────────────────────────────
CREATE INDEX IF NOT EXISTS idx_trades_symbol    ON trades(symbol);
CREATE INDEX IF NOT EXISTS idx_trades_open_time ON trades(open_time);
CREATE INDEX IF NOT EXISTS idx_signals_symbol   ON signals(symbol);
CREATE INDEX IF NOT EXISTS idx_signals_time     ON signals(signal_time);
CREATE INDEX IF NOT EXISTS idx_ohlcv_lookup     ON ohlcv(symbol, timeframe, time);
CREATE INDEX IF NOT EXISTS idx_positions_symbol ON positions(symbol);
CREATE INDEX IF NOT EXISTS idx_tca_symbol_time  ON tca_records(symbol, created_at);

-- ── Unified High-Impact Economic & Breaking Event Calendar ──────────────────
CREATE TABLE IF NOT EXISTS econ_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_uid       TEXT    UNIQUE NOT NULL,
    kind            TEXT    NOT NULL DEFAULT 'scheduled', -- scheduled | breaking_x | breaking_wire | central_bank
    source          TEXT    NOT NULL,
    category        TEXT    NOT NULL DEFAULT 'macro',
    title           TEXT    NOT NULL,
    currency        TEXT    DEFAULT '',
    country         TEXT    DEFAULT '',
    impact_tier     TEXT    NOT NULL DEFAULT 'medium',    -- critical | high | medium | low
    event_utc       TEXT    NOT NULL,
    published_utc   TEXT    NOT NULL,
    ingested_utc    TEXT    NOT NULL,
    actual          TEXT    DEFAULT '',
    forecast        TEXT    DEFAULT '',
    previous        TEXT    DEFAULT '',
    revised_from    TEXT    DEFAULT '',
    surprise_z      REAL,
    directional_bias TEXT   DEFAULT 'neutral',
    bias_confidence REAL    DEFAULT 0.0,
    horizon         TEXT    DEFAULT 'spike_minutes',
    credibility     REAL    DEFAULT 0.7,
    assets_json     TEXT    DEFAULT '[]',
    summary         TEXT    DEFAULT '',
    url             TEXT    DEFAULT '',
    raw_json        TEXT    DEFAULT '{}',
    created_at      TEXT    DEFAULT (datetime('now')),
    updated_at      TEXT    DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_econ_events_utc     ON econ_events(event_utc);
CREATE INDEX IF NOT EXISTS idx_econ_events_impact  ON econ_events(impact_tier, event_utc);
CREATE INDEX IF NOT EXISTS idx_econ_events_kind    ON econ_events(kind, published_utc);
"""


# ─────────────────────────────────────────────────────────────────────────────
# DATABASE MANAGER
# ─────────────────────────────────────────────────────────────────────────────

class DatabaseManager:
    """
    Thread-safe SQLite database manager.
    Uses connection-per-thread to avoid SQLite threading issues.
    All methods are safe to call from multiple threads simultaneously.
    """

    def __init__(self, db_path: Optional[str] = None):
        from config.config import DB_PATH
        self.db_path  = db_path or str(DB_PATH)
        self._local   = threading.local()   # thread-local connections
        self._write_lock = threading.RLock() # global lock for queries
        self._init_db()
        logger.info(f"[DB] Initialised at {self.db_path}")

    def _get_conn(self) -> sqlite3.Connection:
        """Get or create a thread-local database connection."""
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(
                self.db_path,
                detect_types=sqlite3.PARSE_DECLTYPES,
                check_same_thread=False,
                timeout=15.0  # Wait for locks instead of instant crash
            )
            self._local.conn.row_factory = sqlite3.Row   # dict-like rows
            self._local.conn.execute("PRAGMA journal_mode=WAL")   # better concurrency
            self._local.conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn.execute("PRAGMA synchronous=NORMAL")  # balanced safety/speed
        return self._local.conn

    def _init_db(self):
        """Create all tables if they don't exist."""
        with self._write_lock:
            conn = self._get_conn()
            conn.executescript(SCHEMA_SQL)
            conn.commit()
            # Apply idempotent account/process columns on fresh and existing
            # databases. Account onboarding and supervisor code must not depend
            # on an operator remembering a separate migration command.
            try:
                from core.migrate_accounts_supervisor import migrate
                migrate(self)
            except Exception as e:
                logger.error(f"[DB] Account schema migration failed: {e}")
                raise
            # Ensure strategy_id column exists on trades table (idempotent)
            try:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(trades)").fetchall()}
                if "strategy_id" not in cols:
                    conn.execute("ALTER TABLE trades ADD COLUMN strategy_id TEXT")
                    conn.commit()
            except Exception:
                pass
            logger.info("[DB] Schema verified.")

    # ─────────────────────────────────────────────────────────────────────────
    # GENERIC HELPERS
    # ─────────────────────────────────────────────────────────────────────────

    def _mirror_cloud(self, method_name: str, *args):
        """Best-effort async mirror of DB writes into Supabase (skipped during unit tests)."""
        if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CRAVE_DISABLE_CLOUD_MIRROR"):
            return
        if not (os.environ.get("SUPABASE_URL") and (os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY"))):
            return
        def _bg():
            try:
                from dashboard.supabase_pusher import get_pusher
                p = get_pusher()
                fn = getattr(p, method_name, None)
                if fn:
                    fn(*args)
            except Exception:
                pass
        threading.Thread(target=_bg, daemon=True).start()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """Execute a write statement."""
        with self._write_lock:
            conn = self._get_conn()
            try:
                cur = conn.execute(sql, params)
                conn.commit()
                return cur
            except Exception as e:
                conn.rollback()
                logger.error(f"[DB] Execute error: {e} | SQL: {sql[:100]}")
                raise

    def query(self, sql: str, params: tuple = ()) -> List[Dict]:
        """Execute a read query, return list of dicts."""
        conn = self._get_conn()
        try:
            cur  = conn.execute(sql, params)
            rows = cur.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"[DB] Query error: {e} | SQL: {sql[:100]}")
            return []

    def query_one(self, sql: str, params: tuple = ()) -> Optional[Dict]:
        """Execute a read query, return single dict or None."""
        results = self.query(sql, params)
        return results[0] if results else None

    # ─────────────────────────────────────────────────────────────────────────
    # ACCOUNTS
    # ─────────────────────────────────────────────────────────────────────────

    def get_accounts(self) -> List[Dict]:
        return self.query("SELECT * FROM accounts ORDER BY created_at ASC")

    def get_account(self, account_id: Any) -> Optional[Dict]:
        """Look up account by SQLite row id OR broker login string."""
        ref = str(account_id or "").strip()
        if not ref:
            return None
        return self.query_one("SELECT * FROM accounts WHERE CAST(id AS TEXT)=? OR login=?", (ref, ref))

    def add_account(self, acc_type: str, login: str, password: str, server: str, capital: float, status: str = 'disconnected', strategies: str = '[]') -> bool:
        try:
            cap = float(capital or 0.0)
            self.execute("""
                INSERT INTO accounts (account_type, login, password, server, capital, status, strategies_enabled, peak_equity, day_start_equity)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (acc_type, login, password, server, cap, status, strategies, cap, cap))
            self._mirror_cloud("push_accounts_snapshot", self.get_accounts())
            return True
        except Exception as e:
            logger.error(f"[DB] add_account failed: {e}")
            return False

    def update_account_status(self, account_id: Any, status: str) -> bool:
        try:
            ref = str(account_id)
            self.execute("UPDATE accounts SET status=? WHERE CAST(id AS TEXT)=? OR login=?", (status, ref, ref))
            return True
        except Exception as e:
            logger.error(f"[DB] update_account_status failed: {e}")
            return False

    def update_account_strategies(self, account_id: Any, strategies: str) -> bool:
        try:
            ref = str(account_id)
            self.execute("UPDATE accounts SET strategies_enabled=? WHERE CAST(id AS TEXT)=? OR login=?", (strategies, ref, ref))
            self._mirror_cloud("push_accounts_snapshot", self.get_accounts())
            return True
        except Exception as e:
            logger.error(f"[DB] update_account_strategies failed: {e}")
            return False

    def delete_account(self, account_id: Any) -> bool:
        try:
            ref = str(account_id)
            self.execute("DELETE FROM accounts WHERE CAST(id AS TEXT)=? OR login=?", (ref, ref))
            return True
        except Exception as e:
            logger.error(f"[DB] delete_account failed: {e}")
            return False

    def update_account_risk_limits(self, account_id: Any,
                                   daily_dd_limit_pct: Optional[float] = None,
                                   max_dd_limit_pct: Optional[float] = None) -> Optional[Dict]:
        acc = self.get_account(account_id)
        if not acc:
            return None
        d_lim = float(daily_dd_limit_pct) if daily_dd_limit_pct is not None else float(acc.get("daily_dd_limit_pct") or 5.0)
        m_lim = float(max_dd_limit_pct) if max_dd_limit_pct is not None else float(acc.get("max_dd_limit_pct") or 10.0)
        d_lim = round(max(0.5, min(50.0, d_lim)), 2)
        m_lim = round(max(1.0, min(80.0, m_lim)), 2)
        with self._write_lock:
            self.execute(
                "UPDATE accounts SET daily_dd_limit_pct=?, max_dd_limit_pct=? WHERE id=?",
                (d_lim, m_lim, acc["id"]),
            )
        updated = self.get_account(acc["id"])
        self._mirror_cloud("push_accounts_snapshot", self.get_accounts())
        return updated

    def check_and_update_account_dd(self, account_id: Any, current_equity: float,
                                    session_day: Optional[str] = None) -> tuple[bool, str, Dict]:
        """Enforce persistent per-account Daily DD and Max DD circuit breakers.
        Once breached, sets risk_halted=1 and persists until reset_account_halt() is called.
        """
        acc = self.get_account(account_id)
        if not acc:
            return True, "OK", {}
        if int(acc.get("risk_halted") or 0) == 1:
            reason = acc.get("halt_reason") or "Account risk-halted until manual reset"
            return False, reason, {
                "risk_halted": True,
                "halt_reason": reason,
                "daily_dd_limit_pct": float(acc.get("daily_dd_limit_pct") or 5.0),
                "max_dd_limit_pct": float(acc.get("max_dd_limit_pct") or 10.0),
            }

        eq = float(current_equity or 0.0)
        if eq <= 0:
            return True, "OK", {}

        if session_day is None:
            from datetime import timedelta
            now_utc = datetime.now(timezone.utc)
            s_date = (now_utc.date() + timedelta(days=1)) if now_utc.hour >= 21 else now_utc.date()
            session_day = s_date.isoformat()

        d_lim = float(acc.get("daily_dd_limit_pct") or 5.0)
        m_lim = float(acc.get("max_dd_limit_pct") or 10.0)
        stored_day = str(acc.get("dd_session_day") or "")
        day_start = float(acc.get("day_start_equity") or 0.0)
        peak_eq = float(acc.get("peak_equity") or 0.0)
        init_cap = float(acc.get("capital") or 0.0)

        if not stored_day:
            if day_start <= 0:
                day_start = init_cap if init_cap > 0 else eq
            if peak_eq <= 0:
                peak_eq = init_cap if init_cap > 0 else eq
            if eq > peak_eq:
                peak_eq = eq
        elif stored_day != session_day:
            day_start = eq
            if peak_eq <= 0 or eq > peak_eq:
                peak_eq = eq
        else:
            if day_start <= 0:
                day_start = eq
            if peak_eq <= 0 or eq > peak_eq:
                peak_eq = eq

        daily_dd_pct = max(0.0, (day_start - eq) / day_start * 100.0) if day_start > 0 else 0.0
        max_dd_pct = max(0.0, (peak_eq - eq) / peak_eq * 100.0) if peak_eq > 0 else 0.0

        breach_reason = ""
        if d_lim > 0 and daily_dd_pct >= d_lim:
            breach_reason = f"Daily drawdown {daily_dd_pct:.2f}% >= {d_lim:.2f}% limit (account halted until manual reset)"
        elif m_lim > 0 and max_dd_pct >= m_lim:
            breach_reason = f"Max drawdown {max_dd_pct:.2f}% >= {m_lim:.2f}% limit (account halted until manual reset)"

        with self._write_lock:
            if breach_reason:
                halted_at = datetime.now(timezone.utc).isoformat()
                self.execute(
                    """
                    UPDATE accounts
                    SET peak_equity=?, day_start_equity=?, dd_session_day=?,
                        risk_halted=1, halt_reason=?, halted_at=?, status='halted'
                    WHERE id=?
                    """,
                    (round(peak_eq, 4), round(day_start, 4), session_day, breach_reason, halted_at, acc["id"]),
                )
            else:
                self.execute(
                    "UPDATE accounts SET peak_equity=?, day_start_equity=?, dd_session_day=? WHERE id=?",
                    (round(peak_eq, 4), round(day_start, 4), session_day, acc["id"]),
                )

        meta = {
            "risk_halted": bool(breach_reason),
            "halt_reason": breach_reason,
            "daily_dd_pct": round(daily_dd_pct, 2),
            "max_dd_pct": round(max_dd_pct, 2),
            "daily_dd_limit_pct": d_lim,
            "max_dd_limit_pct": m_lim,
            "peak_equity": round(peak_eq, 2),
            "day_start_equity": round(day_start, 2),
        }
        return (not bool(breach_reason)), (breach_reason or "OK"), meta

    def reset_account_halt(self, account_id: Any, current_equity: Optional[float] = None) -> Optional[Dict]:
        """Manually clear risk_halted lock and reset baselines so account can resume trading."""
        acc = self.get_account(account_id)
        if not acc:
            return None
        from datetime import timedelta
        now_utc = datetime.now(timezone.utc)
        s_date = (now_utc.date() + timedelta(days=1)) if now_utc.hour >= 21 else now_utc.date()
        eq = float(current_equity) if (current_equity and float(current_equity) > 0) else float(acc.get("capital") or 0.0)
        new_status = "connected" if acc.get("status") == "halted" else (acc.get("status") or "connected")
        with self._write_lock:
            self.execute(
                """
                UPDATE accounts
                SET risk_halted=0, halt_reason='', halted_at='',
                    peak_equity=?, day_start_equity=?, dd_session_day=?, status=?
                WHERE id=?
                """,
                (round(eq, 4), round(eq, 4), s_date.isoformat(), new_status, acc["id"]),
            )
        return self.get_account(acc["id"])

    # ─────────────────────────────────────────────────────────────────────────
    # TRADES
    # ─────────────────────────────────────────────────────────────────────────

    def save_trade(self, trade: dict) -> bool:
        """Save a closed trade to the database."""
        
        # User requested zero dummy data to be stored.
        trade_id = str(trade.get("trade_id") or "").strip() or str(uuid.uuid4())[:8]
        sl_val = trade.get("stop_loss", trade.get("original_sl", trade.get("current_sl")))
        stop_loss = float(sl_val) if sl_val is not None else 0.0
        lot_raw = trade.get("lot_size") if trade.get("lot_size") is not None else trade.get("volume", 0.0)
        lot_size = float(lot_raw) if lot_raw is not None else 0.0
        entry_price = float(trade.get("entry_price") or 0.0)
        open_time = trade.get("open_time") or trade.get("close_time") or datetime.now(timezone.utc).isoformat()
        try:
            notes_blob = dict(trade.get("notes") or {}) if isinstance(trade.get("notes"), dict) else {"raw": trade.get("notes")}
            if trade.get("strategy_id") and "strategy_id" not in notes_blob:
                notes_blob["strategy_id"] = trade.get("strategy_id")
            with self._write_lock:
                self.execute("""
                    INSERT OR REPLACE INTO trades (
                        trade_id, symbol, direction, entry_price, exit_price,
                        stop_loss, tp1_price, tp2_price, lot_size, r_multiple,
                        outcome, grade, confidence, exchange, is_paper,
                        open_time, close_time, hold_duration_h, pnl_pct, node,
                        strategy_id, notes
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    trade_id,
                    trade.get("symbol") or "",
                    trade.get("direction") or "",
                    entry_price,
                    trade.get("exit_price"),
                    stop_loss,
                    trade.get("tp1_price"),
                    trade.get("tp2_price"),
                    lot_size,
                    trade.get("r_multiple"),
                    trade.get("outcome"),
                    trade.get("grade"),
                    trade.get("confidence"),
                    trade.get("exchange"),
                    1 if trade.get("is_paper", True) else 0,
                    open_time,
                    trade.get("close_time"),
                    trade.get("hold_duration_h"),
                    trade.get("pnl_pct"),
                    trade.get("node"),
                    trade.get("strategy_id"),
                    json.dumps(notes_blob),
                ))
            self._mirror_cloud("push_trade", trade)
            return True
        except Exception as e:
            logger.error(f"[DB] save_trade failed: {e}")
            return False

    def get_recent_trades(self, limit: int = 50,
                           is_paper: Optional[bool] = None) -> List[Dict]:
        """Get recent closed trades."""
        if is_paper is None:
            return self.query(
                "SELECT * FROM trades ORDER BY close_time DESC LIMIT ?",
                (limit,)
            )
        return self.query(
            "SELECT * FROM trades WHERE is_paper=? ORDER BY close_time DESC LIMIT ?",
            (1 if is_paper else 0, limit)
        )

    def get_trade_stats(self, days: int = 30,
                         is_paper: bool = True) -> Dict:
        """Calculate win rate, expectancy, profit factor for recent period."""
        cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        trades = self.query("""
            SELECT r_multiple, outcome FROM trades
            WHERE is_paper=? AND close_time >= date('now', ?)
            AND r_multiple IS NOT NULL
        """, (1 if is_paper else 0, f"-{days} days"))

        if not trades:
            return {"trades": 0, "message": "No trades in period."}

        r_vals   = [t["r_multiple"] for t in trades]
        wins     = sum(1 for r in r_vals if r > 0)
        total    = len(r_vals)
        win_rate = wins / total * 100 if total > 0 else 0

        gross_p  = sum(r for r in r_vals if r > 0)
        gross_l  = abs(sum(r for r in r_vals if r < 0))
        pf       = gross_p / gross_l if gross_l > 0 else 999.0

        return {
            "trades":       total,
            "wins":         wins,
            "losses":       total - wins,
            "win_rate":     f"{win_rate:.1f}%",
            "expectancy_r": f"{sum(r_vals)/total:.3f}R",
            "profit_factor": f"{pf:.2f}",
            "best_trade":   f"+{max(r_vals):.1f}R",
            "worst_trade":  f"{min(r_vals):.1f}R",
        }

    # ─────────────────────────────────────────────────────────────────────────
    # SIGNALS
    # ─────────────────────────────────────────────────────────────────────────

    def save_signal(self, signal: dict) -> bool:
        """Save a signal (whether traded or skipped)."""
        try:
            self.execute("""
                INSERT OR IGNORE INTO signals (
                    signal_id, symbol, direction, confidence, grade,
                    was_traded, skip_reason, entry_price, atr, session,
                    macro_trend, fvg_hit, ob_hit, sweep_detected,
                    rsi_divergence, volume_signal, structure_event, signal_time
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                signal.get("signal_id"),
                signal.get("symbol"),
                signal.get("direction"),
                signal.get("confidence"),
                signal.get("grade"),
                1 if signal.get("was_traded") else 0,
                signal.get("skip_reason"),
                signal.get("entry_price"),
                signal.get("atr"),
                signal.get("session"),
                signal.get("macro_trend"),
                1 if signal.get("fvg_hit") else 0,
                1 if signal.get("ob_hit") else 0,
                1 if signal.get("sweep_detected") else 0,
                signal.get("rsi_divergence"),
                signal.get("volume_signal"),
                signal.get("structure_event"),
                signal.get("signal_time",
                           datetime.now(timezone.utc).isoformat()),
            ))
            return True
        except Exception as e:
            logger.error(f"[DB] save_signal failed: {e}")
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # POSITIONS
    # ─────────────────────────────────────────────────────────────────────────

    def upsert_position(self, position: dict) -> bool:
        """Insert or update an open position."""
        try:
            self.execute("""
                INSERT OR REPLACE INTO positions (
                    trade_id, symbol, direction, entry_price,
                    current_sl, tp1_price, current_tp, original_tp2,
                    lot_size, remaining_pct, tp1_hit, grade, exchange,
                    is_paper, open_time, atr_at_open, sl_multiplier,
                    node, last_updated
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                position.get("trade_id"),
                position.get("symbol"),
                position.get("direction"),
                position.get("entry_price"),
                position.get("current_sl"),
                position.get("tp1_price"),
                position.get("current_tp"),
                position.get("original_tp2"),
                position.get("lot_size"),
                position.get("remaining_pct", 100),
                1 if position.get("tp1_hit") else 0,
                position.get("grade"),
                position.get("exchange"),
                1 if position.get("is_paper", True) else 0,
                position.get("open_time"),
                position.get("atr_at_open"),
                position.get("sl_multiplier"),
                position.get("node"),
                datetime.now(timezone.utc).isoformat(),
            ))
            return True
        except Exception as e:
            logger.error(f"[DB] upsert_position failed: {e}")
            return False

    def delete_position(self, trade_id: str) -> bool:
        """Remove a position when it closes."""
        try:
            self.execute("DELETE FROM positions WHERE trade_id=?", (trade_id,))
            return True
        except Exception as e:
            logger.error(f"[DB] delete_position failed: {e}")
            return False

    def get_open_positions(self) -> List[Dict]:
        """Get all currently open positions."""
        return self.query(
            "SELECT * FROM positions ORDER BY open_time ASC"
        )

    # ─────────────────────────────────────────────────────────────────────────
    # OHLCV CACHE
    # ─────────────────────────────────────────────────────────────────────────

    def cache_ohlcv(self, symbol: str, timeframe: str,
                    df) -> int:
        """
        Cache OHLCV data to avoid repeated API calls.
        Upserts on (symbol, timeframe, time) so forming/updated candles refresh cleanly.
        Returns number of rows upserted.
        """
        import pandas as pd
        with self._write_lock:
            conn = self._get_conn()
            try:
                rows = []
                for _, row in df.iterrows():
                    raw_t = row["time"]
                    ts = pd.Timestamp(raw_t)
                    if ts.tzinfo is None:
                        ts = ts.tz_localize("UTC")
                    else:
                        ts = ts.tz_convert("UTC")
                    t = ts.isoformat()
                    rows.append((
                        symbol, timeframe, t,
                        float(row["open"]), float(row["high"]),
                        float(row["low"]),  float(row["close"]),
                        float(row.get("volume", 0)),
                    ))

                if not rows:
                    return 0

                conn.executemany(
                    """INSERT INTO ohlcv
                       (symbol, timeframe, time, open, high, low, close, volume)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(symbol, timeframe, time) DO UPDATE SET
                           open=excluded.open,
                           high=excluded.high,
                           low=excluded.low,
                           close=excluded.close,
                           volume=excluded.volume""",
                    rows,
                )
                conn.commit()
                inserted = len(rows)
                logger.debug(
                    f"[DB] cache_ohlcv: {inserted} rows for {symbol} {timeframe} "
                    f"(executemany upsert)"
                )
                return inserted
            except Exception as e:
                conn.rollback()
                logger.error(f"[DB] cache_ohlcv failed: {e}")
                return 0

    def get_cached_ohlcv(self, symbol: str, timeframe: str,
                          limit: int = 500):
        """
        Retrieve cached OHLCV as a pandas DataFrame.
        Returns None if not enough data cached.
        """
        try:
            import pandas as pd
            eff_limit = max(1, int(limit))
            rows = self.query("""
                SELECT time, open, high, low, close, volume
                FROM ohlcv
                WHERE symbol=? AND timeframe=?
                ORDER BY julianday(time) DESC, time DESC
                LIMIT ?
            """, (symbol, timeframe, eff_limit))

            min_rows = min(eff_limit, 1) if eff_limit < 20 else 20
            if len(rows) < min_rows:
                return None

            df = pd.DataFrame(rows)
            df["time"] = pd.to_datetime(df["time"], utc=True)
            df = df.sort_values("time").reset_index(drop=True)
            return df
        except Exception as e:
            logger.error(f"[DB] get_cached_ohlcv failed: {e}")
            return None

    # ─────────────────────────────────────────────────────────────────────────
    # ML FEATURES
    # ─────────────────────────────────────────────────────────────────────────

    def save_ml_features(self, signal_id: str, symbol: str,
                          signal_time: str, features: dict) -> bool:
        """
        Save feature snapshot at signal time.
        Outcome filled in later when trade closes.
        This builds the training dataset for future ML models.
        """
        try:
            self.execute("""
                INSERT OR IGNORE INTO ml_features
                (signal_id, symbol, signal_time, features)
                VALUES (?,?,?,?)
            """, (signal_id, symbol, signal_time, json.dumps(features)))
            return True
        except Exception as e:
            logger.error(f"[DB] save_ml_features failed: {e}")
            return False

    def update_ml_outcome(self, signal_id: str,
                           outcome: str, r_multiple: float) -> bool:
        """Fill in outcome after trade closes — completes the training row."""
        try:
            self.execute("""
                UPDATE ml_features
                SET outcome=?, r_multiple=?
                WHERE signal_id=?
            """, (outcome, r_multiple, signal_id))
            return True
        except Exception as e:
            logger.error(f"[DB] update_ml_outcome failed: {e}")
            return False

    def get_ml_training_data(self, min_rows: int = 100) -> Optional[list]:
        """
        Get all completed ML feature rows (has outcome + r_multiple).
        Returns None if fewer than min_rows available.
        """
        rows = self.query("""
            SELECT features, outcome, r_multiple
            FROM ml_features
            WHERE outcome IS NOT NULL AND r_multiple IS NOT NULL
            ORDER BY created_at ASC
        """)
        if len(rows) < min_rows:
            logger.info(f"[DB] ML data: {len(rows)}/{min_rows} rows ready.")
            return None
        return rows

    # ─────────────────────────────────────────────────────────────────────────
    # STREAK / DAILY STATS
    # ─────────────────────────────────────────────────────────────────────────

    def save_day_stats(self, date: str, pnl_pct: float,
                        consecutive_losses: int,
                        circuit_breaker_fired: bool,
                        risk_level: str,
                        trades_today: int) -> bool:
        try:
            self.execute("""
                INSERT OR REPLACE INTO streak_history
                (date, day_pnl_pct, consecutive_loss_days,
                 circuit_breaker_fired, risk_level, trades_today)
                VALUES (?,?,?,?,?,?)
            """, (date, pnl_pct, consecutive_losses,
                  1 if circuit_breaker_fired else 0,
                  risk_level, trades_today))
            return True
        except Exception as e:
            logger.error(f"[DB] save_day_stats failed: {e}")
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # DAILY BIAS
    # ─────────────────────────────────────────────────────────────────────────

    def save_daily_bias(self, date: str, symbol: str, bias: str,
                         strength: int, reason: str,
                         invalidation_level: float,
                         key_levels: list) -> bool:
        try:
            self.execute("""
                INSERT OR REPLACE INTO daily_bias
                (date, symbol, bias, strength, reason,
                 daily_inv_level, key_levels)
                VALUES (?,?,?,?,?,?,?)
            """, (date, symbol, bias, strength, reason,
                  invalidation_level, json.dumps(key_levels)))
            self._mirror_cloud("push_daily_bias", symbol, bias, strength, reason, date)
            return True
        except Exception as e:
            logger.error(f"[DB] save_daily_bias failed: {e}")
            return False

    def get_today_bias(self, symbol: str) -> Optional[Dict]:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        row   = self.query_one("""
            SELECT * FROM daily_bias WHERE date=? AND symbol=?
        """, (today, symbol))
        if row and row.get("key_levels"):
            try:
                row["key_levels"] = json.loads(row["key_levels"])
            except Exception:
                pass
        return row

    # ─────────────────────────────────────────────────────────────────────────
    # MAINTENANCE
    # ─────────────────────────────────────────────────────────────────────────

    def prune_old_ohlcv(self, keep_days: int = 90):
        """
        Delete OHLCV cache older than keep_days.
        Keeps database lean — phone storage is limited.
        """
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=int(keep_days))).isoformat()
        deleted = self.execute("""
            DELETE FROM ohlcv
            WHERE julianday(time) < julianday(?)
        """, (cutoff_iso,)).rowcount
        logger.info("[DB] Pruned {deleted} old OHLCV rows.".format(deleted=deleted))
        return deleted

    # ─────────────────────────────────────────────────────────────────────────
    # KV STORE & MT5 SAFETY CLAIMS
    # ─────────────────────────────────────────────────────────────────────────

    def kv_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.query_one("SELECT value FROM kv_store WHERE key=?", (str(key),))
        if not row:
            return default
        return row.get("value", default)

    def kv_set(self, key: str, value: str) -> None:
        with self._write_lock:
            self.execute(
                """
                INSERT INTO kv_store (key, value, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=datetime('now')
                """,
                (str(key), str(value)),
            )

    def claim_signal(self, signal_id: str, account_login: str = "") -> bool:
        """Atomically claim a signal_id so restarts never double-place an MT5 order."""
        sid = str(signal_id or "").strip()
        if not sid:
            return True
        with self._write_lock:
            conn = self._get_conn()
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO mt5_order_claims
                    (signal_id, account_login, status, ticket, reason)
                    VALUES (?, ?, 'claimed', 0, '')
                    """,
                    (sid, str(account_login or "")),
                )
                conn.commit()
                return cur.rowcount == 1
            except Exception as e:
                conn.rollback()
                logger.error(f"[DB] claim_signal failed for {sid}: {e}")
                return False

    def finish_signal(self, signal_id: str, status: str,
                      ticket: int = 0, reason: str = "") -> None:
        sid = str(signal_id or "").strip()
        if not sid:
            return
        with self._write_lock:
            self.execute(
                """
                INSERT INTO mt5_order_claims (signal_id, account_login, status, ticket, reason, updated_at)
                VALUES (?, '', ?, ?, ?, datetime('now'))
                ON CONFLICT(signal_id) DO UPDATE SET
                    status=excluded.status,
                    ticket=CASE WHEN excluded.ticket > 0 THEN excluded.ticket ELSE mt5_order_claims.ticket END,
                    reason=excluded.reason,
                    updated_at=datetime('now')
                """,
                (sid, str(status), int(ticket or 0), str(reason or "")[:300]),
            )

    def is_live_unlocked(self, account_login: str) -> bool:
        return self.kv_get(f"live_unlocked:{account_login}") == "1"

    def unlock_live(self, account_login: str) -> None:
        self.kv_set(f"live_unlocked:{account_login}", "1")

    # ─────────────────────────────────────────────────────────────────────────
    # TRANSACTION COST ANALYSIS (TCA)
    # ─────────────────────────────────────────────────────────────────────────

    def record_tca(
        self,
        *,
        symbol: str,
        direction: str,
        expected_price: float,
        fill_price: float,
        side: str = "entry",
        trade_id: Optional[str] = None,
        signal_id: Optional[str] = None,
        strategy_id: Optional[str] = None,
        expected_spread: Optional[float] = None,
        risk_dist: Optional[float] = None,
        latency_ms: Optional[float] = None,
        exchange: Optional[str] = None,
    ) -> bool:
        """Persist realized fill slippage vs expected price for live TCA calibration."""
        try:
            exp_px = float(expected_price)
            f_px = float(fill_price)
            if exp_px <= 0 or f_px <= 0:
                return False
            is_buy = str(direction or "").lower() in ("buy", "long")
            if side == "entry":
                # Positive slippage_px means worse fill than expected
                slip_px = (f_px - exp_px) if is_buy else (exp_px - f_px)
            else:
                # For exit: selling at lower price than expected is adverse for buys
                slip_px = (exp_px - f_px) if is_buy else (f_px - exp_px)
            rd = float(risk_dist) if (risk_dist is not None and float(risk_dist) > 0) else None
            slip_r = round(slip_px / rd, 6) if rd else None
            with self._write_lock:
                self.execute(
                    """
                    INSERT INTO tca_records
                    (trade_id, signal_id, symbol, strategy_id, direction, side,
                     expected_price, fill_price, expected_spread, slippage_px,
                     slippage_r, risk_dist, latency_ms, exchange)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        trade_id, signal_id, symbol, strategy_id, direction, side,
                        round(exp_px, 6), round(f_px, 6),
                        round(float(expected_spread), 6) if expected_spread is not None else None,
                        round(slip_px, 6), slip_r,
                        round(rd, 6) if rd else None,
                        round(float(latency_ms), 2) if latency_ms is not None else None,
                        exchange,
                    ),
                )
            return True
        except Exception as e:
            logger.debug(f"[DB] record_tca failed (non-fatal): {e}")
            return False

    def get_tca_summary(
        self,
        symbol: Optional[str] = None,
        strategy_id: Optional[str] = None,
        days: int = 30,
    ) -> Dict[str, Any]:
        """Return aggregate live slippage & latency telemetry over the last N days."""
        clauses = ["created_at >= datetime('now', ?)"]
        params: list = [f"-{max(1, int(days))} days"]
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol)
        if strategy_id:
            clauses.append("strategy_id = ?")
            params.append(strategy_id)
        where_sql = " AND ".join(clauses)
        rows = self.query(
            f"SELECT symbol, strategy_id, side, slippage_px, slippage_r, expected_spread, latency_ms, created_at "
            f"FROM tca_records WHERE {where_sql} ORDER BY id DESC LIMIT 500",
            tuple(params),
        )
        if not rows:
            return {"count": 0, "days": days, "avg_slippage_r": 0.0, "avg_slippage_px": 0.0,
                    "avg_latency_ms": 0.0, "by_symbol": {}, "recent": []}
        slip_r_vals = [float(r["slippage_r"]) for r in rows if r.get("slippage_r") is not None]
        slip_px_vals = [float(r["slippage_px"]) for r in rows if r.get("slippage_px") is not None]
        lat_vals = [float(r["latency_ms"]) for r in rows if r.get("latency_ms") is not None]
        by_sym: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            s = r["symbol"]
            b = by_sym.setdefault(s, {"count": 0, "_sr": [], "_spx": [], "_lat": []})
            b["count"] += 1
            if r.get("slippage_r") is not None:
                b["_sr"].append(float(r["slippage_r"]))
            if r.get("slippage_px") is not None:
                b["_spx"].append(float(r["slippage_px"]))
            if r.get("latency_ms") is not None:
                b["_lat"].append(float(r["latency_ms"]))
        by_symbol_out = {}
        for s, b in by_sym.items():
            by_symbol_out[s] = {
                "count": b["count"],
                "avg_slippage_r": round(sum(b["_sr"]) / len(b["_sr"]), 5) if b["_sr"] else None,
                "avg_slippage_px": round(sum(b["_spx"]) / len(b["_spx"]), 6) if b["_spx"] else 0.0,
                "avg_latency_ms": round(sum(b["_lat"]) / len(b["_lat"]), 1) if b["_lat"] else None,
            }
        return {
            "count": len(rows),
            "days": int(days),
            "avg_slippage_r": round(sum(slip_r_vals) / len(slip_r_vals), 5) if slip_r_vals else 0.0,
            "avg_slippage_px": round(sum(slip_px_vals) / len(slip_px_vals), 6) if slip_px_vals else 0.0,
            "avg_latency_ms": round(sum(lat_vals) / len(lat_vals), 1) if lat_vals else 0.0,
            "by_symbol": by_symbol_out,
            "recent": rows[:20],
        }

    def get_calibrated_slippage_frac(
        self,
        symbol: str,
        default_frac: float = 0.25,
        days: int = 30,
        min_samples: int = 10,
    ) -> Dict[str, Any]:
        """Calibrate backtest slippage_frac from median live TCA slippage / expected_spread."""
        rows = self.query(
            "SELECT slippage_px, expected_spread FROM tca_records "
            "WHERE symbol = ? AND side = 'entry' AND expected_spread IS NOT NULL "
            "AND expected_spread > 0 AND slippage_px IS NOT NULL "
            "AND created_at >= datetime('now', ?) ORDER BY id DESC LIMIT 200",
            (symbol, f"-{max(1, int(days))} days"),
        )
        ratios = sorted(
            max(0.0, float(r["slippage_px"]) / float(r["expected_spread"]))
            for r in rows
            if float(r["expected_spread"]) > 0
        )
        if len(ratios) < int(min_samples):
            return {"calibrated": False, "samples": len(ratios), "slippage_frac": float(default_frac)}
        mid = len(ratios) // 2
        med = ratios[mid] if len(ratios) % 2 == 1 else 0.5 * (ratios[mid - 1] + ratios[mid])
        clamped = round(min(2.0, max(0.05, float(med))), 4)
        return {"calibrated": True, "samples": len(ratios), "slippage_frac": clamped}

    # ── Unified Economic & Breaking Event Store ──────────────────────────────

    def upsert_econ_events(self, events: List[Dict[str, Any]]) -> int:
        """
        Persist scheduled macro releases, central bank updates, and breaking X/news events
        idempotently by event_uid while preserving revision history and point-in-time timestamps.
        """
        if not events:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        count = 0
        with self._write_lock:
            conn = self._get_conn()
            for ev in events:
                uid = str(ev.get("event_uid") or ev.get("id") or "").strip()
                title = str(ev.get("title") or ev.get("name") or ev.get("event") or "").strip()
                event_utc = str(ev.get("event_utc") or ev.get("datetime") or ev.get("time_utc") or now_iso).strip()
                if not uid or not title:
                    continue
                pub_utc = str(ev.get("published_utc") or event_utc).strip()
                ing_utc = str(ev.get("ingested_utc") or now_iso).strip()
                actual = str(ev.get("actual") or "").strip()
                forecast = str(ev.get("forecast") or "").strip()
                previous = str(ev.get("previous") or "").strip()
                revised_from = str(ev.get("revised_from") or "").strip()

                existing = conn.execute(
                    "SELECT actual, previous, revised_from FROM econ_events WHERE event_uid = ?",
                    (uid,),
                ).fetchone()
                if existing:
                    prev_actual = str(existing["actual"] or "").strip()
                    if actual and prev_actual and actual != prev_actual and not revised_from:
                        revised_from = prev_actual
                    elif not revised_from:
                        revised_from = str(existing["revised_from"] or "").strip()

                assets = ev.get("assets")
                if assets is None:
                    assets = ev.get("affects") or []
                assets_json = json.dumps(list(assets)) if isinstance(assets, (list, tuple, set)) else str(assets or "[]")
                raw_json = json.dumps(ev.get("raw") or ev, default=str)[:4000]

                conn.execute(
                    """
                    INSERT INTO econ_events (
                        event_uid, kind, source, category, title, currency, country,
                        impact_tier, event_utc, published_utc, ingested_utc,
                        actual, forecast, previous, revised_from, surprise_z,
                        directional_bias, bias_confidence, horizon, credibility,
                        assets_json, summary, url, raw_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                    ON CONFLICT(event_uid) DO UPDATE SET
                        kind = COALESCE(NULLIF(excluded.kind, ''), econ_events.kind),
                        source = COALESCE(NULLIF(excluded.source, ''), econ_events.source),
                        category = COALESCE(NULLIF(excluded.category, ''), econ_events.category),
                        impact_tier = COALESCE(NULLIF(excluded.impact_tier, ''), econ_events.impact_tier),
                        actual = CASE WHEN excluded.actual != '' THEN excluded.actual ELSE econ_events.actual END,
                        forecast = CASE WHEN excluded.forecast != '' THEN excluded.forecast ELSE econ_events.forecast END,
                        previous = CASE WHEN excluded.previous != '' THEN excluded.previous ELSE econ_events.previous END,
                        revised_from = CASE WHEN excluded.revised_from != '' THEN excluded.revised_from ELSE econ_events.revised_from END,
                        surprise_z = COALESCE(excluded.surprise_z, econ_events.surprise_z),
                        directional_bias = COALESCE(NULLIF(excluded.directional_bias, 'neutral'), econ_events.directional_bias),
                        bias_confidence = MAX(econ_events.bias_confidence, excluded.bias_confidence),
                        horizon = COALESCE(NULLIF(excluded.horizon, ''), econ_events.horizon),
                        credibility = MAX(econ_events.credibility, excluded.credibility),
                        assets_json = CASE WHEN excluded.assets_json != '[]' THEN excluded.assets_json ELSE econ_events.assets_json END,
                        summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE econ_events.summary END,
                        url = CASE WHEN excluded.url != '' THEN excluded.url ELSE econ_events.url END,
                        updated_at = datetime('now')
                    """,
                    (
                        uid,
                        str(ev.get("kind") or "scheduled"),
                        str(ev.get("source") or "unknown"),
                        str(ev.get("category") or "macro"),
                        title[:300],
                        str(ev.get("currency") or "").upper(),
                        str(ev.get("country") or "").upper(),
                        str(ev.get("impact_tier") or ev.get("impact") or "medium").lower(),
                        event_utc,
                        pub_utc,
                        ing_utc,
                        actual,
                        forecast,
                        previous,
                        revised_from,
                        ev.get("surprise_z"),
                        str(ev.get("directional_bias") or ev.get("sentiment") or "neutral").lower(),
                        float(ev.get("bias_confidence") or 0.0),
                        str(ev.get("horizon") or "spike_minutes"),
                        float(ev.get("credibility") or 0.7),
                        assets_json,
                        str(ev.get("summary") or "")[:600],
                        str(ev.get("url") or "")[:500],
                        raw_json,
                    ),
                )
                count += 1
            conn.commit()
        return count

    def get_econ_events(
        self,
        start_utc: Optional[str] = None,
        end_utc: Optional[str] = None,
        impact_tiers: Optional[List[str]] = None,
        kinds: Optional[List[str]] = None,
        symbol: Optional[str] = None,
        as_of_utc: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Query stored events with optional time window, impact tier, kind, symbol, and point-in-time filter."""
        clauses: List[str] = []
        params: List[Any] = []
        if start_utc:
            clauses.append("event_utc >= ?")
            params.append(str(start_utc))
        if end_utc:
            clauses.append("event_utc <= ?")
            params.append(str(end_utc))
        if as_of_utc:
            clauses.append("published_utc <= ?")
            params.append(str(as_of_utc))
        if impact_tiers:
            placeholders = ",".join("?" for _ in impact_tiers)
            clauses.append(f"impact_tier IN ({placeholders})")
            params.extend([str(t).lower() for t in impact_tiers])
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend([str(k) for k in kinds])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT event_uid, kind, source, category, title, currency, country, impact_tier, "
            f"event_utc, published_utc, ingested_utc, actual, forecast, previous, revised_from, "
            f"surprise_z, directional_bias, bias_confidence, horizon, credibility, assets_json, "
            f"summary, url "
            f"FROM econ_events {where_sql} ORDER BY event_utc ASC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        rows = self.query(sql, tuple(params))
        out: List[Dict[str, Any]] = []
        sym_up = str(symbol or "").upper()
        for r in rows:
            try:
                assets = json.loads(r.get("assets_json") or "[]")
            except Exception:
                assets = []
            if sym_up and assets:
                if not any(sym_up in str(a).upper() or str(a).upper() in sym_up for a in assets):
                    continue
            item = dict(r)
            item["assets"] = assets
            item["affects"] = assets
            out.append(item)
        return out

    def get_event_surprise_history(self, title: str, limit: int = 24) -> List[Tuple[str, str]]:
        """Return historical (actual, forecast) pairs for numerical surprise normalization."""
        prefix = str(title or "").strip()[:32]
        if not prefix:
            return []
        rows = self.query(
            "SELECT actual, forecast FROM econ_events "
            "WHERE title LIKE ? AND actual != '' AND forecast != '' "
            "ORDER BY event_utc DESC LIMIT ?",
            (f"{prefix}%", max(1, int(limit))),
        )
        return [(str(r["actual"]), str(r["forecast"])) for r in rows]

    def vacuum(self):
        """Reclaim disk space after deletions. Run weekly."""
        conn = self._get_conn()
        conn.execute("VACUUM")
        logger.info("[DB] VACUUM complete.")

    def get_db_size_mb(self) -> float:
        """Return database file size in MB."""
        path = Path(self.db_path)
        if path.exists():
            return round(path.stat().st_size / 1024 / 1024, 2)
        return 0.0


# ─────────────────────────────────────────────────────────────────────────────
# SINGLETON
# ─────────────────────────────────────────────────────────────────────────────
# Import this anywhere:  from core.database_manager import db

_db_instance: Optional[DatabaseManager] = None
_db_lock = threading.Lock()

def get_db() -> DatabaseManager:
    global _db_instance
    with _db_lock:
        if _db_instance is None:
            _db_instance = DatabaseManager()
        return _db_instance

db = get_db()
