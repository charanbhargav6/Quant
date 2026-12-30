"""
CRAVE v11.2 — MetaTrader 5 Broker Agent
==========================================
Connects to MT5 terminal for live/demo trade execution.

CAPABILITIES:
  - Market orders with SL/TP
  - Position modification (trailing SL, breakeven moves)
  - Position close (full or partial)
  - Account info (equity, balance, margin)
  - Symbol mapping (CRAVE format → MT5 format)

REQUIREMENTS:
  - Windows only (MetaTrader5 Python package is Windows-exclusive)
  - MT5 terminal installed and logged in, OR auto-login via credentials
  - pip install MetaTrader5

USAGE:
  from brokers.mt5_agent import get_mt5
  agent = get_mt5()
  agent.connect()
  agent.place_order("XAUUSD", "buy", 0.01, sl=3280.0, tp=3320.0)
"""

import os
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, List

logger = logging.getLogger("crave.mt5")

CONFIRM_PHRASE = "I UNDERSTAND THE RISK"
MAX_COMMENT = 26

RETCODE_TEXT = {
    10004: "Requote — price moved too quickly",
    10006: "Request rejected by broker",
    10007: "Request canceled by trader",
    10008: "Order placed",
    10009: "Request completed",
    10010: "Only part of the request completed",
    10011: "Request processing error",
    10012: "Request canceled by timeout",
    10013: "Invalid request parameters",
    10014: "Invalid volume",
    10015: "Invalid price",
    10016: "Invalid stops (check broker stops_level / freeze_level)",
    10017: "Trade is disabled",
    10018: "Market is closed",
    10019: "Insufficient money / margin",
    10020: "Prices changed",
    10021: "No quotes to process request",
    10024: "Too frequent requests",
    10027: "AutoTrading disabled by client terminal",
    10028: "Request locked for processing",
    10030: "Unsupported order filling mode",
    10031: "No connection with trade server",
}

# ── Symbol Mapping ────────────────────────────────────────────────────────────
# CRAVE uses yfinance-style tickers. MT5 uses broker-specific symbols.
# This mapping covers MetaQuotes-Demo server symbols.

SYMBOL_MAP = {
    # Forex
    "EURUSD=X":  "EURUSD",
    "GBPUSD=X":  "GBPUSD",
    "USDJPY=X":  "USDJPY",
    "AUDUSD=X":  "AUDUSD",
    "USDCAD=X":  "USDCAD",
    "USDCHF=X":  "USDCHF",
    "NZDUSD=X":  "NZDUSD",
    "EURJPY=X":  "EURJPY",
    "GBPJPY=X":  "GBPJPY",
    # Gold / Silver
    "XAUUSD=X":  "GOLD",       # XM broker uses GOLD, not XAUUSD
    "GC=F":      "GOLD",          # XM broker uses GOLD (same as XAUUSD=X mapping)
    "XAGUSD=X":  "XAGUSD",
    "SI=F":      "XAGUSD",
    # Crypto (MT5 CFDs — BTCUSD, ETHUSD, SOLUSD on XM/MetaQuotes demo)
    "BTCUSDT":   "BTCUSD",
    "ETHUSDT":   "ETHUSD",
    "SOLUSDT":   "SOLUSD",
    "BTC-USD":   "BTCUSD",
    "ETH-USD":   "ETHUSD",
    "SOL-USD":   "SOLUSD",
}

# Reverse map for dashboard display — canonical CRAVE live symbols take priority
# over yfinance aliases (e.g. GOLD -> XAUUSD=X rather than GC=F, BTCUSD -> BTCUSDT).
_CANON_REVERSE_PRIORITY = {
    "GOLD":   "XAUUSD=X",
    "XAUUSD": "XAUUSD=X",
    "XAGUSD": "XAGUSD=X",
    "SILVER": "XAGUSD=X",
    "BTCUSD": "BTCUSDT",
    "ETHUSD": "ETHUSDT",
    "SOLUSD": "SOLUSDT",
}
REVERSE_SYMBOL_MAP = {v: k for k, v in SYMBOL_MAP.items()}
REVERSE_SYMBOL_MAP.update(_CANON_REVERSE_PRIORITY)


def resolve_profile_terminal_path(profile: str = None, server: str = None) -> Optional[str]:
    """Resolve an account's dedicated MT5 terminal64.exe from .env.<profile> or broker server."""
    if profile:
        env_file = Path(__file__).resolve().parent.parent / f".env.{profile}"
        if env_file.exists():
            try:
                for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    ls = line.strip()
                    if ls.startswith("MT5_TERMINAL_PATH="):
                        val = ls.split("=", 1)[1].strip().strip('"').strip("'")
                        if val and os.path.exists(val):
                            return val
            except Exception:
                pass
    try:
        from backtesting.mt5_tester import _dedup_paths, find_mt5_terminal
        paths = _dedup_paths()
        srv = str(server or "").lower()
        if "xmglobal" in srv or srv.startswith("xm"):
            xm = next((p for p in paths if "xm" in Path(p).parent.name.lower()), None)
            if xm:
                return xm
        elif "vantage" in srv:
            vt = next((p for p in paths if "vantage" in Path(p).parent.name.lower()), None)
            if vt:
                return vt
        official = next((p for p in paths if Path(p).parent.name.lower() == "metatrader 5"), None)
        if official:
            return official
        return find_mt5_terminal() or None
    except Exception:
        return os.environ.get("MT5_TERMINAL_PATH") or None


class MT5Agent:
    """MetaTrader 5 broker agent for live/demo execution."""

    def __init__(self):
        self._lock = threading.RLock()
        self._connected = False
        self._mt5 = None
        self._login = int(os.environ.get("MT5_LOGIN", "0") or 0)
        self._password = self._decrypt_env_password(os.environ.get("MT5_PASSWORD", ""))
        self._server = os.environ.get("MT5_SERVER", "MetaQuotes-Demo")
        self._last_connect_attempt = 0.0  # cooldown to prevent blocking
        self._account_mismatch = False
        self._expected_login = 0
        self._symbol_overrides: Dict[str, str] = {}
        self._server_offset_s: int = 0

    @staticmethod
    def _decrypt_env_password(raw: str) -> str:
        """
        MT5_PASSWORD in .env.<profile> is written encrypted (Fernet) by
        core/account_endpoints.py as of the account-verification fix.
        Fall back to treating it as plaintext if decryption fails, so
        pre-existing .env files with an old-style plaintext password
        don't break — re-saving the account through the UI will migrate
        it to encrypted form on the next verify-and-connect.
        """
        if not raw:
            return ""
        try:
            from core.secrets_vault import decrypt_secret
            return decrypt_secret(raw)
        except Exception:
            logger.warning(
                "[MT5] MT5_PASSWORD did not decrypt as a Fernet token — "
                "using as plaintext. Re-add this account via the UI to "
                "migrate it to encrypted storage."
            )
            return raw

    # ─────────────────────────────────────────────────────────────────────────
    # CONNECTION
    # ─────────────────────────────────────────────────────────────────────────

    def connect(self, login: int = None, password: str = None, server: str = None, terminal_path: str = None) -> bool:
        """Initialize MT5 terminal and login."""
        try:
            import MetaTrader5 as mt5
            self._mt5 = mt5

            # IPC TIMEOUT FIX: mt5.initialize()/login() are process-wide calls
            # against a single running terminal.exe — not per-account sessions.
            # The multi-account loop in broker_router._execute_mt5() calls
            # connect() for each account in sequence. Without a clean shutdown()
            # first, the terminal IPC handle is still in whatever state the
            # previous account's failed login left it in, causing the next
            # login to hit (-10005, 'IPC timeout') on the settling pipe.
            # mt5.shutdown() is safe to call even if nothing is initialized.
            try:
                mt5.shutdown()
            except Exception:
                pass
            self._connected = False

            terminal_path = (str(terminal_path or "").strip() or None) or os.environ.get("MT5_TERMINAL_PATH")
            # If no explicit path/env var, prefer Official MetaTrader 5 first, then any discovered terminal.
            if not terminal_path:
                try:
                    from backtesting.mt5_tester import find_mt5_terminal
                    terminal_path = find_mt5_terminal() or None
                except Exception:
                    terminal_path = None
            if not terminal_path:
                for p in [
                    r"C:\Program Files\MetaTrader 5\terminal64.exe",
                    r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe",
                    r"C:\Program Files\XM Global MT5\terminal64.exe",
                ]:
                    if os.path.exists(p):
                        terminal_path = p
                        logger.info(f"[MT5] Auto-detected terminal: {p}")
                        break

            # AUTO-LAUNCH: Check if THIS specific terminal_path executable is running
            # (not just any terminal64.exe, so XM + Official MT5 / prop terminals launch independently).
            import subprocess, time as _time
            import psutil

            def _is_target_terminal_running(target_exe: Optional[str]) -> bool:
                norm_target = os.path.normcase(os.path.abspath(target_exe)) if target_exe else None
                for p in psutil.process_iter(["name", "exe"]):
                    try:
                        pname = (p.info.get("name") or "").lower()
                        if "terminal64" not in pname:
                            continue
                        if not norm_target:
                            return True
                        pexe = p.info.get("exe") or ""
                        if pexe and os.path.normcase(os.path.abspath(pexe)) == norm_target:
                            return True
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue
                return False

            _terminal_running = _is_target_terminal_running(terminal_path)
            if not _terminal_running and terminal_path and os.path.exists(terminal_path):
                logger.info(f"[MT5] Target terminal not running — launching: {terminal_path}")
                subprocess.Popen(
                    [terminal_path],
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                )
                # Wait for this terminal to start and open its IPC pipe (up to 20 s)
                for _i in range(20):
                    _time.sleep(1)
                    if _is_target_terminal_running(terminal_path):
                        logger.info(f"[MT5] Terminal started (waited {_i+1}s)")
                        break
                else:
                    logger.warning("[MT5] Terminal may not have started in 20s — trying anyway")
                _time.sleep(5)  # extra settle time for IPC pipe to open

            if terminal_path and os.path.exists(terminal_path):
                init_ok = mt5.initialize(path=terminal_path)
            else:
                init_ok = mt5.initialize()

            if not init_ok:
                logger.error(f"[MT5] initialize() failed: {mt5.last_error()}")
                return False

            # Use provided or fallback to env vars
            use_login    = login    if login    else self._login
            use_password = password if password else self._password
            use_server   = server   if server   else self._server

            # GUI-SESSION CHECK: broker-provided terminals (XM, IC Markets, etc.)
            # maintain their own logged-in GUI session. If the terminal already has
            # the expected account active, skip login() — calling it with wrong
            # credentials on a broker terminal causes Authorization failed (-6).
            # Only call login() if the terminal has no session OR has a different account.
            current_info = mt5.account_info()
            gui_account  = current_info.login if current_info else None

            need_login = (
                use_login and use_password and          # we have credentials
                gui_account != int(use_login)           # terminal has wrong/no account
            )
            self._account_mismatch = False
            self._expected_login = int(use_login) if use_login else 0

            if need_login:
                logger.info(f"[MT5] GUI account ({gui_account}) differs from config ({use_login}) — attempting login...")
                authorized = mt5.login(
                    login=int(use_login),
                    password=str(use_password),
                    server=str(use_server),
                )
                if not authorized:
                    err = mt5.last_error()
                    logger.error(
                        f"[MT5] login() failed for expected account {use_login}: {err}. "
                        f"Refusing silent fallback to GUI session {gui_account}."
                    )
                    self._account_mismatch = True
                    try:
                        mt5.shutdown()
                    except Exception:
                        pass
                    return False
            elif gui_account:
                logger.info(f"[MT5] Using active GUI session: account {gui_account} on {use_server}")

            info = mt5.account_info()
            if info is None:
                logger.error(f"[MT5] account_info() returned None: {mt5.last_error()}")
                mt5.shutdown()
                return False

            if self._expected_login and int(info.login) != self._expected_login:
                logger.critical(
                    f"[MT5] Account mismatch: expected {self._expected_login}, "
                    f"terminal has {info.login} — blocking orders!"
                )
                self._account_mismatch = True
                mt5.shutdown()
                return False

            self._connected = True
            self.auto_map_symbols()
            self.refresh_server_offset(server=getattr(info, "server", use_server))
            logger.info(
                f"[MT5] Connected ✅ | Account: {info.login} | "
                f"Balance: ${info.balance:.2f} | Equity: ${info.equity:.2f} | "
                f"Server: {info.server} | Offset: {self._server_offset_s:+d}s"
            )
            return True

        except ImportError:
            logger.error(
                "[MT5] MetaTrader5 package not installed. "
                "Run: pip install MetaTrader5 (Windows only)"
            )
            return False
        except Exception as e:
            logger.error(f"[MT5] Connection error: {e}")
            return False

    def disconnect(self):
        """Shutdown MT5 connection."""
        if self._mt5 and self._connected:
            self._mt5.shutdown()
            self._connected = False
            logger.info("[MT5] Disconnected")

    def is_connected(self) -> bool:
        """Check if MT5 is connected and responsive."""
        if not self._connected or not self._mt5:
            return False
        try:
            info = self._mt5.account_info()
            return info is not None
        except Exception:
            self._connected = False
            return False

    def ensure_connected(self) -> bool:
        """Reconnect if disconnected — with a 30s cooldown to prevent blocking Flask."""
        if self.is_connected():
            return True
        now = time.time()
        if now - self._last_connect_attempt < 30.0:
            # Still in cooldown from last failed attempt — return False immediately
            return False
        self._last_connect_attempt = now
        logger.info("[MT5] Reconnecting...")
        return self.connect()

    # ─────────────────────────────────────────────────────────────────────────
    # SYMBOL MANAGEMENT, CLOCK SYNC & SAFETY GATES
    # ─────────────────────────────────────────────────────────────────────────

    def _map_symbol(self, crave_symbol: str) -> str:
        """Convert CRAVE symbol to broker's MT5 symbol (auto-mapped first)."""
        if crave_symbol in self._symbol_overrides:
            return self._symbol_overrides[crave_symbol]
        mapped = SYMBOL_MAP.get(crave_symbol, crave_symbol)
        if mapped in self._symbol_overrides:
            return self._symbol_overrides[mapped]
        return mapped

    def auto_map_symbols(self) -> Dict[str, str]:
        """Inspect available broker symbols and auto-map canonical instruments."""
        if not self._mt5:
            return {}
        try:
            all_syms = self._mt5.symbols_get()
        except Exception:
            all_syms = None
        if not all_syms:
            return {}

        broker_names = [s.name for s in all_syms if getattr(s, "name", None)]
        upper_lookup = {name.upper(): name for name in broker_names}

        canon_candidates = {
            "EURUSD=X": ["EURUSD"],
            "GBPUSD=X": ["GBPUSD"],
            "USDJPY=X": ["USDJPY"],
            "AUDUSD=X": ["AUDUSD"],
            "USDCAD=X": ["USDCAD"],
            "USDCHF=X": ["USDCHF"],
            "NZDUSD=X": ["NZDUSD"],
            "EURJPY=X": ["EURJPY"],
            "GBPJPY=X": ["GBPJPY"],
            "XAUUSD=X": ["XAUUSD", "GOLD"],
            "GC=F":     ["XAUUSD", "GOLD"],
            "XAGUSD=X": ["XAGUSD", "SILVER"],
            "SI=F":     ["XAGUSD", "SILVER"],
            "BTCUSDT":  ["BTCUSD"],
            "BTC-USD":  ["BTCUSD"],
            "ETHUSDT":  ["ETHUSD"],
            "ETH-USD":  ["ETHUSD"],
            "SOLUSDT":  ["SOLUSD"],
            "SOL-USD":  ["SOLUSD"],
        }

        mapped: Dict[str, str] = {}
        for crave_sym, bases in canon_candidates.items():
            matched = None
            for base in bases:
                if base in upper_lookup:
                    matched = upper_lookup[base]
                    break
            if not matched:
                for base in bases:
                    for name in broker_names:
                        nu = name.upper()
                        if nu.startswith(base) and len(nu) <= len(base) + 6:
                            matched = name
                            break
                    if matched:
                        break
            if matched:
                self._symbol_overrides[crave_sym] = matched
                for b in bases:
                    self._symbol_overrides.setdefault(b, matched)
                mapped[crave_sym] = matched
        if mapped:
            logger.debug(f"[MT5] Auto-mapped symbols: {mapped}")
        return mapped

    @staticmethod
    def _is_weekend_forex_closed(utc_ts: Optional[float] = None) -> bool:
        dt = datetime.fromtimestamp(utc_ts if utc_ts is not None else time.time(), tz=timezone.utc)
        wd, hr = dt.weekday(), dt.hour
        return wd == 5 or (wd == 6 and hr < 22) or (wd == 4 and hr >= 22)

    def refresh_server_offset(self, server: str = "") -> int:
        """Estimate broker-server minus UTC offset (rounded to 15m) from live ticks."""
        srv = str(server or self._server or "default")
        try:
            from core.database_manager import db
            cached = db.kv_get(f"mt5_offset:{srv}")
            if cached is not None:
                self._server_offset_s = int(cached)
        except Exception:
            pass

        if not self._mt5:
            return self._server_offset_s

        now_utc = time.time()
        weekend_closed = self._is_weekend_forex_closed(now_utc)
        crypto_probes = [
            self._map_symbol("BTCUSDT"),
            self._map_symbol("ETHUSDT"),
            "BTCUSD", "ETHUSD",
        ]
        fx_probes = [
            self._map_symbol("EURUSD=X"),
            self._map_symbol("XAUUSD=X"),
            "EURUSD", "XAUUSD", "GOLD",
        ]
        # During weekend forex closure, probe only 24/7 crypto symbols so stale Friday
        # forex/gold ticks cannot corrupt the persisted server offset.
        probe_list = list(dict.fromkeys(crypto_probes if weekend_closed else (fx_probes + crypto_probes)))
        for sym in probe_list:
            try:
                tick = self._mt5.symbol_info_tick(sym)
                t_sec = int(getattr(tick, "time", 0) or 0) if tick else 0
                if t_sec <= 0:
                    continue
                # Live server clock must lie within plausible UTC offset bounds [-12h, +14h]
                # (+ small clock/tick jitter) rather than accepting multi-day stale ticks.
                diff = t_sec - now_utc
                if abs(diff) > 54000:
                    continue
                offset = int(round(diff / 900.0) * 900)
                if -43200 <= offset <= 50400:
                    # Extra guard: if inferred UTC timestamp still lands on Friday close
                    # while now_utc is well into the weekend, reject stale tick.
                    if weekend_closed and self._is_weekend_forex_closed(t_sec - offset) and sym not in crypto_probes:
                        continue
                    self._server_offset_s = offset
                    try:
                        from core.database_manager import db
                        db.kv_set(f"mt5_offset:{srv}", str(offset))
                    except Exception:
                        pass
                    return offset
            except Exception:
                continue
        return self._server_offset_s

    def _dst_delta_s(self, approx_utc_ts: int) -> int:
        """Return DST delta (historical - now) in seconds for EET(+2/+3) or EST(-5/-4) servers."""
        base_off = int(self._server_offset_s or 0)
        tz_name = None
        if 3600 <= base_off <= 14400:
            tz_name = "Europe/Athens"
        elif -21600 <= base_off <= -10800:
            tz_name = "America/New_York"
        if not tz_name:
            return 0
        try:
            from zoneinfo import ZoneInfo
            zi = ZoneInfo(tz_name)
            now_dst = datetime.now(timezone.utc).astimezone(zi).dst()
            bar_dst = datetime.fromtimestamp(int(approx_utc_ts), tz=timezone.utc).astimezone(zi).dst()
            n_s = int(now_dst.total_seconds()) if now_dst else 0
            b_s = int(bar_dst.total_seconds()) if bar_dst else 0
            return b_s - n_s
        except Exception:
            return 0

    def to_utc_ts(self, server_ts: int) -> int:
        base_off = int(self._server_offset_s or 0)
        approx_utc = int(server_ts) - base_off
        return approx_utc - self._dst_delta_s(approx_utc)

    def unlock_live(self, phrase: str, account_login: Optional[str] = None) -> tuple[bool, str]:
        """Explicitly unlock live trading for a real MT5 account via safety phrase."""
        if str(phrase or "").strip() != CONFIRM_PHRASE:
            return False, f"Confirmation phrase must equal exact '{CONFIRM_PHRASE}'"
        login_id = str(account_login or self._expected_login or self._login or "")
        if not login_id and self._mt5:
            info = self._mt5.account_info()
            login_id = str(getattr(info, "login", "") or "")
        if not login_id:
            return False, "No account login available to unlock"
        from core.database_manager import db
        db.unlock_live(login_id)
        logger.warning(f"[MT5] LIVE TRADING UNLOCKED for account {login_id}")
        return True, f"Live trading unlocked for account {login_id}"

    def is_live_unlocked(self, account_login: Optional[str] = None) -> bool:
        login_id = str(account_login or self._expected_login or self._login or "")
        if not login_id and self._mt5:
            info = self._mt5.account_info()
            login_id = str(getattr(info, "login", "") or "")
        if not login_id:
            return False
        from core.database_manager import db
        return db.is_live_unlocked(login_id)

    def copy_rates_closed(self, crave_symbol: str, timeframe: str = "15m", limit: int = 250):
        """Fetch only closed OHLCV bars (start=1 excludes active forming bar) in UTC."""
        import pandas as pd
        with self._lock:
            if not self.ensure_connected():
                return None
            mt5 = self._mt5
            mt5_sym = self._map_symbol(crave_symbol)
            if not self._ensure_symbol(mt5_sym):
                return None
            tf_map = {
                "1m": mt5.TIMEFRAME_M1,
                "5m": mt5.TIMEFRAME_M5,
                "15m": mt5.TIMEFRAME_M15,
                "30m": getattr(mt5, "TIMEFRAME_M30", mt5.TIMEFRAME_M15),
                "1h": mt5.TIMEFRAME_H1,
                "4h": mt5.TIMEFRAME_H4,
                "1d": mt5.TIMEFRAME_D1,
                "1w": getattr(mt5, "TIMEFRAME_W1", mt5.TIMEFRAME_D1),
                "1wk": getattr(mt5, "TIMEFRAME_W1", mt5.TIMEFRAME_D1),
                "w1": getattr(mt5, "TIMEFRAME_W1", mt5.TIMEFRAME_D1),
            }
            tf = tf_map.get(str(timeframe).lower(), mt5.TIMEFRAME_H1)
            rates = mt5.copy_rates_from_pos(mt5_sym, tf, 1, int(limit))
            if rates is None or len(rates) == 0:
                return None
            df = pd.DataFrame(rates)
            utc_secs = [self.to_utc_ts(int(ts)) for ts in df["time"].astype("int64")]
            df["time"] = pd.to_datetime(utc_secs, unit="s", utc=True)
            vol_col = "tick_volume" if "tick_volume" in df.columns else ("real_volume" if "real_volume" in df.columns else "volume")
            if vol_col != "volume":
                df["volume"] = df[vol_col]
            return df[["time", "open", "high", "low", "close", "volume"]].reset_index(drop=True)

    def _ensure_symbol(self, mt5_symbol: str) -> bool:
        """Make sure the symbol is visible in Market Watch."""
        if not self.ensure_connected():
            return False
        info = self._mt5.symbol_info(mt5_symbol)
        if info is None:
            logger.error(f"[MT5] Symbol {mt5_symbol} not found on server")
            return False
        if not info.visible:
            if not self._mt5.symbol_select(mt5_symbol, True):
                logger.error(f"[MT5] Failed to select {mt5_symbol}")
                return False
        return True

    def get_symbol_info(self, crave_symbol: str) -> Optional[dict]:
        """Get symbol info (pip size, lot constraints, etc.)."""
        mt5_sym = self._map_symbol(crave_symbol)
        if not self._ensure_symbol(mt5_sym):
            return None
        info = self._mt5.symbol_info(mt5_sym)
        if info is None:
            return None
        return {
            "symbol": mt5_sym,
            "point": info.point,
            "digits": info.digits,
            "lot_min": info.volume_min,
            "lot_max": info.volume_max,
            "lot_step": info.volume_step,
            "spread": info.spread,
            "tick_value": info.trade_tick_value,
            "tick_size": info.trade_tick_size,
        }

    # ─────────────────────────────────────────────────────────────────────────
    # ORDER EXECUTION
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _sanitize_comment(text: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9_|.\- ]", "", str(text or "CRAVE"))
        return (cleaned or "CRAVE")[:MAX_COMMENT]

    @staticmethod
    def _filling_modes(sym_info, mt5) -> List[int]:
        flags = int(getattr(sym_info, "filling_mode", 0) or 0)
        modes: List[int] = []
        if flags & 2:
            modes.append(mt5.ORDER_FILLING_IOC)
        if flags & 1:
            modes.append(mt5.ORDER_FILLING_FOK)
        if flags & 4:
            modes.append(mt5.ORDER_FILLING_RETURN)
        for m in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
            if m not in modes:
                modes.append(m)
        return modes

    @staticmethod
    def _validate_stops(sym_info, side: str, price: float,
                        sl: Optional[float], tp: Optional[float]) -> Optional[str]:
        point = float(getattr(sym_info, "point", 0.0) or 0.0)
        stops_lvl = float(getattr(sym_info, "trade_stops_level", 0) or 0)
        freeze_lvl = float(getattr(sym_info, "trade_freeze_level", 0) or 0)
        min_dist = max(stops_lvl, freeze_lvl) * point

        is_buy = side in ("buy", "long")
        if sl and sl > 0:
            if is_buy and sl >= price:
                return f"Invalid BUY SL {sl} >= price {price}"
            if (not is_buy) and sl <= price:
                return f"Invalid SELL SL {sl} <= price {price}"
            if min_dist > 0 and abs(price - sl) < min_dist:
                return f"SL distance {abs(price - sl):.5f} below broker min {min_dist:.5f}"
        if tp and tp > 0:
            if is_buy and tp <= price:
                return f"Invalid BUY TP {tp} <= price {price}"
            if (not is_buy) and tp >= price:
                return f"Invalid SELL TP {tp} >= price {price}"
            if min_dist > 0 and abs(tp - price) < min_dist:
                return f"TP distance {abs(tp - price):.5f} below broker min {min_dist:.5f}"
        return None

    def place_order(self, crave_symbol: str, direction: str,
                    lot_size: float, sl: float, tp: float = 0.0,
                    comment: str = "CRAVE", signal_id: Optional[str] = None,
                    order_type_name: str = "market",
                    limit_price: Optional[float] = None) -> Dict:
        """
        Place a market or pending order with pre-flight safety, live lock, and DB idempotency.
        """
        with self._lock:
            if self._account_mismatch:
                return {"status": "failed", "reason": "Account mismatch detected — trading blocked"}
            if not self.ensure_connected():
                return {"status": "failed", "reason": "MT5 not connected"}

            mt5 = self._mt5
            term_info = mt5.terminal_info() if hasattr(mt5, "terminal_info") else None
            if term_info is not None and not getattr(term_info, "trade_allowed", True):
                return {"status": "failed", "reason": "AutoTrading disabled in MT5 terminal"}

            acc_info = mt5.account_info()
            if acc_info is None:
                return {"status": "failed", "reason": "Cannot read MT5 account_info"}
            if self._expected_login and int(acc_info.login) != self._expected_login:
                self._account_mismatch = True
                return {"status": "failed", "reason": f"Wrong MT5 account active ({acc_info.login} != {self._expected_login})"}
            if not getattr(acc_info, "trade_allowed", True):
                return {"status": "failed", "reason": "Trading disabled on MT5 account"}

            # Real / Live account gate (trade_mode == 0 is DEMO in MT5)
            trade_mode = int(getattr(acc_info, "trade_mode", 0) or 0)
            if trade_mode != 0 and not self.is_live_unlocked(str(acc_info.login)):
                return {
                    "status": "failed",
                    "reason": f"Real account {acc_info.login} is locked — call unlock_live('{CONFIRM_PHRASE}') first",
                }

            mt5_sym = self._map_symbol(crave_symbol)
            if not self._ensure_symbol(mt5_sym):
                return {"status": "failed", "reason": f"Symbol {mt5_sym} not available"}

            sym_info = mt5.symbol_info(mt5_sym)
            if sym_info is None:
                return {"status": "failed", "reason": f"Cannot get info for {mt5_sym}"}

            # Normalize lot size (floors < lot_min to 0.0 -> refuse risk bloat)
            lot_size = self._normalize_lot(lot_size, sym_info)
            if lot_size <= 0:
                return {"status": "failed", "reason": "Lot size below broker minimum (risk protection rejected)"}

            tick = mt5.symbol_info_tick(mt5_sym)
            if tick is None:
                return {"status": "failed", "reason": "Cannot get tick data"}

            side = str(direction or "").lower()
            if side not in ("buy", "long", "sell", "short"):
                return {"status": "failed", "reason": f"Invalid direction: {direction}"}
            is_buy = side in ("buy", "long")

            digits = int(getattr(sym_info, "digits", 5) or 5)
            otype_norm = str(order_type_name or "market").lower()
            action = mt5.TRADE_ACTION_DEAL
            if otype_norm in ("limit", "stop"):
                if limit_price is None or float(limit_price) <= 0:
                    return {"status": "failed", "reason": f"Pending {otype_norm} order requires a positive limit_price"}
                action = getattr(mt5, "TRADE_ACTION_PENDING", mt5.TRADE_ACTION_DEAL)
                if otype_norm == "limit":
                    order_type = getattr(mt5, "ORDER_TYPE_BUY_LIMIT" if is_buy else "ORDER_TYPE_SELL_LIMIT",
                                         mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL)
                else:
                    order_type = getattr(mt5, "ORDER_TYPE_BUY_STOP" if is_buy else "ORDER_TYPE_SELL_STOP",
                                         mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL)
                price = float(limit_price)
            else:
                order_type = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
                price = float(tick.ask if is_buy else tick.bid)

            sl_val = round(float(sl), digits) if sl and sl > 0 else 0.0
            tp_val = round(float(tp), digits) if tp and tp > 0 else 0.0
            price = round(float(price), digits)

            stop_err = self._validate_stops(sym_info, side, price, sl_val, tp_val)
            if stop_err:
                return {"status": "failed", "reason": stop_err}

            # Persistent DB idempotency claim when signal_id is provided
            if signal_id:
                from core.database_manager import db
                if not db.claim_signal(signal_id, str(acc_info.login)):
                    logger.warning(f"[MT5] Duplicate signal_id {signal_id} blocked by DB idempotency lock")
                    return {"status": "rejected", "reason": f"Duplicate signal_id {signal_id}"}

            modes = self._filling_modes(sym_info, mt5)
            req_comment = self._sanitize_comment(comment)
            request = {
                "action":       action,
                "symbol":       mt5_sym,
                "volume":       lot_size,
                "type":         order_type,
                "price":        price,
                "sl":           sl_val,
                "tp":           tp_val,
                "deviation":    20,
                "magic":        999000,   # CRAVE magic — must match quant_server.py classifier
                "comment":      req_comment,
                "type_time":    mt5.ORDER_TIME_GTC,
                "type_filling": modes[0],
            }

            # Pre-flight validation via order_check across valid filling modes
            if hasattr(mt5, "order_check"):
                checked_ok = False
                check_err = "order_check failed"
                for m in modes:
                    request["type_filling"] = m
                    chk = mt5.order_check(request)
                    if chk is None:
                        check_err = f"order_check returned None: {mt5.last_error()}"
                        continue
                    rc = int(getattr(chk, "retcode", -1))
                    if rc in (0, 10008, 10009):
                        checked_ok = True
                        break
                    check_err = f"order_check retcode={rc} ({RETCODE_TEXT.get(rc, getattr(chk, 'comment', ''))})"
                    if rc != 10030:
                        break
                if not checked_ok:
                    if signal_id:
                        from core.database_manager import db
                        db.finish_signal(signal_id, "rejected", 0, check_err)
                    return {"status": "failed", "reason": check_err}

            logger.info(
                f"[MT5] Sending order: {side.upper()} {lot_size} {mt5_sym} "
                f"@ {price} SL={sl_val} TP={tp_val}"
            )

            result = None
            last_reason = "Unknown"
            last_retcode = -1
            for attempt in range(3):
                for m in modes:
                    request["type_filling"] = m
                    result = mt5.order_send(request)
                    if result is None:
                        last_reason = f"order_send returned None: {mt5.last_error()}"
                        last_retcode = -1
                        break
                    last_retcode = int(getattr(result, "retcode", -1))
                    if last_retcode in (mt5.TRADE_RETCODE_DONE, getattr(mt5, "TRADE_RETCODE_PLACED", 10008), 10008, 10009):
                        break
                    last_reason = RETCODE_TEXT.get(last_retcode, getattr(result, "comment", "Unknown"))
                    if last_retcode != 10030:
                        break
                if result is not None and last_retcode in (mt5.TRADE_RETCODE_DONE, getattr(mt5, "TRADE_RETCODE_PLACED", 10008), 10008, 10009):
                    break
                if last_retcode in (10004, 10020) and action == mt5.TRADE_ACTION_DEAL and attempt < 2:
                    tick2 = mt5.symbol_info_tick(mt5_sym)
                    if tick2:
                        request["price"] = round(float(tick2.ask if is_buy else tick2.bid), digits)
                        continue
                break

            if result is None or last_retcode not in (mt5.TRADE_RETCODE_DONE, getattr(mt5, "TRADE_RETCODE_PLACED", 10008), 10008, 10009):
                logger.error(f"[MT5] Order failed: retcode={last_retcode} {last_reason}")
                if signal_id:
                    from core.database_manager import db
                    db.finish_signal(signal_id, "failed", 0, last_reason)
                return {"status": "failed", "reason": last_reason, "retcode": last_retcode}

            ticket = int(getattr(result, "order", 0) or 0)
            is_pending_action = (action == getattr(mt5, "TRADE_ACTION_PENDING", 5))
            fill_px = float(getattr(result, "price", 0.0) or price)
            fill_vol = float(getattr(result, "volume", 0.0) or lot_size)
            out_status = "pending" if is_pending_action else "filled"
            if signal_id:
                from core.database_manager import db
                db.finish_signal(signal_id, out_status, ticket, "OK")

            logger.info(
                f"[MT5] Order {out_status.upper()} ✅ | Ticket: {ticket} | "
                f"Price: {fill_px} | Volume: {fill_vol}"
            )
            return {
                "status":       out_status,
                "ticket":       ticket,
                "order_ticket": ticket,
                "order_type":   otype_norm,
                "fill_price":   fill_px,
                "price":        fill_px,
                "volume":       fill_vol,
                "symbol":       mt5_sym,
                "direction":    direction,
                "sl":           sl_val,
                "tp":           tp_val,
            }

    def _normalize_lot(self, lot_size: float, sym_info) -> float:
        """Floor lot size to broker's lot_step; return 0.0 if below volume_min (never round UP)."""
        lot_min  = float(getattr(sym_info, "volume_min", 0.01) or 0.01)
        lot_max  = float(getattr(sym_info, "volume_max", 100.0) or 100.0)
        lot_step = float(getattr(sym_info, "volume_step", 0.01) or 0.01)

        if lot_size is None or lot_size <= 0 or lot_size < lot_min:
            return 0.0
        lot = min(float(lot_size), lot_max)
        if lot_step > 0:
            import math
            steps = math.floor((lot + 1e-12) / lot_step)
            lot = round(steps * lot_step, 8)
        if lot < lot_min:
            return 0.0
        return lot

    # ─────────────────────────────────────────────────────────────────────────
    # POSITION MANAGEMENT
    # ─────────────────────────────────────────────────────────────────────────

    def modify_sl(self, ticket: int, new_sl: float, new_tp: float = None) -> tuple[bool, float, float]:
        """Modify the SL (and optionally TP) of an open position. Returns (success, actual_sl, actual_tp)."""
        if not self.ensure_connected():
            return False, 0.0, 0.0

        mt5 = self._mt5
        position = mt5.positions_get(ticket=ticket)
        if not position:
            logger.warning(f"[MT5] Position {ticket} not found for SL modification")
            return False, 0.0, 0.0

        pos = position[0]
        sym_info = mt5.symbol_info(pos.symbol)
        digits = sym_info.digits if sym_info else 5

        request = {
            "action":   mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol":   pos.symbol,
            "sl":       round(new_sl, digits),
            "tp":       round(new_tp, digits) if new_tp else pos.tp,
        }

        result = mt5.order_send(request)
        if result and result.retcode == mt5.TRADE_RETCODE_DONE:
            # Immediate Verification: query the broker again
            time.sleep(0.1) # Brief pause for broker sync
            verified_pos = mt5.positions_get(ticket=ticket)
            if verified_pos:
                actual_sl = verified_pos[0].sl
                actual_tp = verified_pos[0].tp
                logger.info(f"[MT5] SL modified ✅ | Ticket: {ticket} | Verified SL: {actual_sl}")
                return True, actual_sl, actual_tp
            return True, new_sl, new_tp
        else:
            reason = result.comment if result else "Unknown"
            logger.warning(f"[MT5] SL modify failed: {reason}")
            return False, 0.0, 0.0

    def close_position(self, ticket: int = None, crave_symbol: str = None,
                       volume: float = None) -> bool:
        """
        Close a position by ticket or symbol.
        If volume is specified, partial close.
        """
        if not self.ensure_connected():
            return False

        mt5 = self._mt5

        # Find the position
        if ticket:
            positions = mt5.positions_get(ticket=ticket)
        elif crave_symbol:
            mt5_sym = self._map_symbol(crave_symbol)
            positions = mt5.positions_get(symbol=mt5_sym)
        else:
            return False

        if not positions:
            logger.warning(f"[MT5] No position found to close (ticket={ticket}, symbol={crave_symbol})")
            return False

        pos = positions[0]
        sym_info = mt5.symbol_info(pos.symbol)
        digits = int(getattr(sym_info, "digits", 5) or 5) if sym_info else 5
        if volume is not None and sym_info is not None:
            close_volume = self._normalize_lot(float(volume), sym_info)
            if close_volume <= 0:
                close_volume = float(pos.volume)
            close_volume = min(close_volume, float(pos.volume))
        else:
            close_volume = float(volume) if volume else float(pos.volume)

        # Close direction is opposite of position direction
        tick = mt5.symbol_info_tick(pos.symbol)
        if tick is None:
            logger.error(f"[MT5] Close failed for ticket {pos.ticket}: no tick available")
            return False
        if pos.type == mt5.ORDER_TYPE_BUY:
            close_type = mt5.ORDER_TYPE_SELL
            price = float(getattr(tick, "bid", 0.0) or 0.0)
        else:
            close_type = mt5.ORDER_TYPE_BUY
            price = float(getattr(tick, "ask", 0.0) or 0.0)
        if price <= 0:
            logger.error(f"[MT5] Close failed for ticket {pos.ticket}: invalid quote price {price}")
            return False
        price = round(price, digits)

        modes = self._filling_modes(sym_info, mt5) if sym_info else [mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK]
        request = {
            "action":    mt5.TRADE_ACTION_DEAL,
            "symbol":    pos.symbol,
            "volume":    close_volume,
            "type":      close_type,
            "position":  pos.ticket,
            "price":     price,
            "deviation": 20,
            "magic":     999000,   # CRAVE magic — must match quant_server.py classifier
            "comment":   "CRAVE close",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": modes[0],
        }

        ok_codes = (
            mt5.TRADE_RETCODE_DONE,
            getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
            10008,
            10009,
        )
        result = None
        for m in modes:
            request["type_filling"] = m
            result = mt5.order_send(request)
            rc = int(getattr(result, "retcode", -1)) if result else -1
            if result and rc in ok_codes:
                logger.info(
                    f"[MT5] Position closed ✅ | Ticket: {pos.ticket} | "
                    f"Volume: {close_volume} | Price: {getattr(result, 'price', price)}"
                )
                return True
            if rc != 10030:
                break
        reason = getattr(result, "comment", "Unknown") if result else f"order_send returned None: {mt5.last_error()}"
        logger.error(f"[MT5] Close failed: {reason}")
        return False

    def get_pending_orders(self, ticket: Optional[int] = None) -> Optional[List[dict]]:
        """Return active pending orders (or None on disconnect/IPC error)."""
        if not self.ensure_connected():
            return None
        mt5 = self._mt5
        if not hasattr(mt5, "orders_get"):
            return None
        orders = mt5.orders_get(ticket=int(ticket)) if ticket else mt5.orders_get()
        if orders is None:
            return None
        out = []
        for o in orders:
            crave_sym = REVERSE_SYMBOL_MAP.get(o.symbol, o.symbol)
            out.append({
                "ticket": int(o.ticket),
                "symbol": crave_sym,
                "mt5_symbol": o.symbol,
                "type": int(getattr(o, "type", 0) or 0),
                "volume": float(getattr(o, "volume_current", getattr(o, "volume_initial", 0.0)) or 0.0),
                "price": float(getattr(o, "price_open", 0.0) or 0.0),
                "sl": float(getattr(o, "sl", 0.0) or 0.0),
                "tp": float(getattr(o, "tp", 0.0) or 0.0),
                "magic": int(getattr(o, "magic", 0) or 0),
                "comment": str(getattr(o, "comment", "") or ""),
            })
        return out

    def cancel_order(self, ticket: int) -> bool:
        """Cancel a resting pending order by ticket."""
        if not self.ensure_connected():
            return False
        mt5 = self._mt5
        remove_action = getattr(mt5, "TRADE_ACTION_REMOVE", 8)
        request = {
            "action": remove_action,
            "order": int(ticket),
            "comment": "CRAVE expire",
        }
        res = mt5.order_send(request)
        rc = int(getattr(res, "retcode", -1)) if res else -1
        ok_codes = (
            mt5.TRADE_RETCODE_DONE,
            getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
            10008,
            10009,
        )
        if res and rc in ok_codes:
            logger.info(f"[MT5] Pending order cancelled ✅ | Ticket: {ticket}")
            return True
        logger.warning(f"[MT5] Cancel pending order {ticket} failed: retcode={rc}")
        return False

    def get_positions(self) -> List[dict]:
        """Get all open positions."""
        if not self.ensure_connected():
            return []

        mt5 = self._mt5
        positions = mt5.positions_get()
        if positions is None:
            return []

        result = []
        for pos in positions:
            crave_sym = REVERSE_SYMBOL_MAP.get(pos.symbol, pos.symbol)
            result.append({
                "ticket":      pos.ticket,
                "symbol":      crave_sym,
                "mt5_symbol":  pos.symbol,
                "direction":   "buy" if pos.type == mt5.ORDER_TYPE_BUY else "sell",
                "volume":      pos.volume,
                "entry_price": pos.price_open,
                "current_sl":  pos.sl,
                "current_tp":  pos.tp,
                "profit":      pos.profit,
                "swap":        pos.swap,
                "open_time":   datetime.fromtimestamp(self.to_utc_ts(pos.time), tz=timezone.utc).isoformat(),
                "magic":       pos.magic,
                "comment":     pos.comment,
            })
        return result

    def get_closed_trades(self, days: int = 30) -> List[dict]:
        """Get history of closed trades directly from MT5 deals.

        Enriches each OUT (closing) deal with the matching IN (opening) deal
        so that entry_price and the original strategy comment are correct.
        MT5 auto-sets the closing deal's comment to 'tp <price>' / 'sl <price>'
        which is not the strategy name — the opening deal's comment holds the
        real strategy/reason label.
        """
        if not self.ensure_connected():
            return []

        mt5 = self._mt5
        from datetime import timedelta
        to     = datetime.now(timezone.utc) + timedelta(days=1)
        fro    = datetime.now(timezone.utc) - timedelta(days=days)
        # Look back further for IN deals so positions held longer than `days`
        # still recover their opening comment, entry price, and magic number.
        fro_in = fro - timedelta(days=30)

        out_deals = mt5.history_deals_get(fro, to)
        in_deals  = mt5.history_deals_get(fro_in, to)
        if out_deals is None:
            return []

        # Build a map of position_id → IN deal (entry==0) for fast lookup
        in_map: dict = {}
        for d in (in_deals or out_deals):
            if d.entry == 0:  # IN deal (trade opened)
                in_map[d.position_id] = d

        result = []
        for d in out_deals:
            # We only want OUT deals (entry == 1) — these represent closed positions
            if d.entry != 1:
                continue

            crave_sym = REVERSE_SYMBOL_MAP.get(d.symbol, d.symbol)
            # OUT deal type tells us the *closing* side; the original direction is opposite
            trade_dir = "sell" if d.type == mt5.DEAL_TYPE_BUY else "buy"

            # Prefer the opening deal's comment & magic (strategy label set by CRAVE)
            # over the closing deal's comment (auto-set by MT5 to "[tp ...]" / "[sl ...]")
            in_deal = in_map.get(d.position_id)
            opening_comment = in_deal.comment if in_deal else ""
            entry_price     = in_deal.price   if in_deal else 0.0
            opening_magic   = in_deal.magic   if in_deal else d.magic

            fee_val = float(getattr(d, "fee", 0.0) or 0.0)
            net_profit = round(float(d.profit) + float(d.commission) + float(d.swap) + fee_val, 4)
            result.append({
                "ticket":           d.ticket,
                "position_id":      d.position_id,
                "symbol":           crave_sym,
                "mt5_symbol":       d.symbol,
                "direction":        trade_dir,
                "volume":           d.volume,
                "entry_price":      entry_price,
                "exit_price":       d.price,
                "profit":           d.profit,
                "commission":       d.commission,
                "fee":              fee_val,
                "swap":             d.swap,
                "net_profit":       net_profit,
                "open_time":        datetime.fromtimestamp(self.to_utc_ts(in_deal.time), tz=timezone.utc).isoformat() if in_deal else "",
                "close_time":       datetime.fromtimestamp(self.to_utc_ts(d.time), tz=timezone.utc).isoformat(),
                "magic":            opening_magic or d.magic,
                # opening_comment = strategy label set at order placement
                # close_comment   = MT5 auto text ("[tp 1.09381]", "[sl 61112.59]", "CRAVE close", etc.)
                "comment":          opening_comment,
                "close_comment":    d.comment,
            })

        # Sort by latest first
        result.sort(key=lambda x: x["close_time"], reverse=True)
        return result

    def get_account_info(self) -> Optional[dict]:
        """Get account balance, equity, margin info."""
        if not self.ensure_connected():
            return None

        info = self._mt5.account_info()
        if info is None:
            return None

        return {
            "login":       info.login,
            "server":      info.server,
            "balance":     info.balance,
            "equity":      info.equity,
            "margin":      info.margin,
            "free_margin": info.margin_free,
            "margin_level": info.margin_level,
            "leverage":    info.leverage,
            "currency":    info.currency,
            "profit":      info.profit,
        }

    def calculate_lot_size(self, crave_symbol: str, equity: float,
                           risk_pct: float, entry: float, sl: float,
                           max_minlot_risk_mult: float = 1.5) -> float:
        """
        Calculate position size in lots based on risk percentage.
        Returns 0.0 (reject) if symbol info is missing, SL distance <= 0,
        or even broker volume_min exceeds max_minlot_risk_mult * risk_amount.
        """
        if not self.ensure_connected():
            return 0.0

        mt5_sym = self._map_symbol(crave_symbol)
        sym_info = self._mt5.symbol_info(mt5_sym)
        if sym_info is None:
            return 0.0

        risk_amount = float(equity) * (float(risk_pct) / 100.0)
        sl_distance = abs(float(entry) - float(sl))

        if risk_amount <= 0 or sl_distance <= 0:
            return 0.0

        tick_value = float(getattr(sym_info, "trade_tick_value", 0.0) or 0.0)
        tick_size = float(getattr(sym_info, "trade_tick_size", 0.0) or 0.0)

        if tick_value <= 0 or tick_size <= 0:
            return 0.0

        sl_ticks = sl_distance / tick_size
        risk_per_lot = sl_ticks * tick_value
        if risk_per_lot <= 0:
            return 0.0

        raw_lot = risk_amount / risk_per_lot
        lot_size = self._normalize_lot(raw_lot, sym_info)
        if lot_size <= 0:
            logger.info(
                f"[MT5] {mt5_sym}: raw lot {raw_lot:.4f} < volume_min {getattr(sym_info, 'volume_min', 0.01)} "
                f"(actual risk would exceed {risk_pct:.2f}% budget) — rejecting trade"
            )
            return 0.0
        actual_risk = lot_size * risk_per_lot
        if actual_risk > risk_amount * max_minlot_risk_mult:
            logger.warning(
                f"[MT5] {mt5_sym}: normalized lot {lot_size} risks ${actual_risk:.2f} "
                f"> {max_minlot_risk_mult}x budget ${risk_amount:.2f} — rejecting"
            )
            return 0.0
        return lot_size


# ── Singleton ─────────────────────────────────────────────────────────────────
_instance: Optional[MT5Agent] = None

def get_mt5() -> MT5Agent:
    global _instance
    if _instance is None:
        _instance = MT5Agent()
    return _instance
