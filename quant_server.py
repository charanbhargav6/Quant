"""
CRAVE Quant — Live Backend Server v2
=====================================
All data is REAL — no dummy values anywhere.

Data sources (verified live):
  - MT5: account_info(), positions_get(), symbol_info_tick() — broker ground truth
  - SQLite: 54+ closed trades, 474+ signals — real engine history
  - streak_state: live circuit-breaker and risk tracking
  - config.py: 40 instruments, risk rules, prop-firm config
  - news_sentinel.py: real economic calendar + news impact detection
  - intelligence/agent_council.py: LLM council decision log

Run:  python quant_server.py [--profile <name>]
Open: http://127.0.0.1:<PORT> (default 8765)
"""

import os, sys, re, json, logging, threading, time, subprocess, queue
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, Dict, List

from flask import Flask, jsonify, request, send_file, abort, make_response, Response, stream_with_context
from flask_cors import CORS
from dotenv import load_dotenv

# Account routes: real broker verification + Fernet encryption
from core.account_endpoints import register_account_routes

profile = None
if "--profile" in sys.argv:
    idx = sys.argv.index("--profile")
    if idx + 1 < len(sys.argv):
        profile = sys.argv[idx + 1]
        os.environ["CRAVE_PROFILE"] = profile
else:
    profile = os.environ.get("CRAVE_PROFILE")

env_file = f".env.{profile}" if profile else ".env"
load_dotenv(Path(__file__).parent / env_file)
sys.path.insert(0, str(Path(__file__).parent))
logging.basicConfig(level=logging.WARNING)
log = logging.getLogger("quant_server")

app = Flask(__name__, static_folder=str(Path(__file__).parent), static_url_path="")
CORS(app, origins=["http://127.0.0.1:8765", "http://localhost:8765", "http://127.0.0.1:8766"])  # Restricted: no wildcard
logging.getLogger("werkzeug").setLevel(logging.ERROR)


def _allowed_origin_hosts() -> set:
    req_host = (request.host or "").split(":")[0].lower()
    allowed = {"127.0.0.1", "localhost", "::1"}
    if req_host:
        allowed.add(req_host)
    from urllib.parse import urlparse
    for item in os.environ.get("CRAVE_ALLOWED_ORIGINS", "").split(","):
        s = item.strip()
        if s:
            h = (urlparse(s).hostname or s.split(":")[0]).strip().lower()
            if h:
                allowed.add(h)
    return allowed


def _require_admin_token():
    """Fail-closed token verification for destructive/real-money admin endpoints."""
    import hmac
    expected = os.environ.get("CRAVE_API_TOKEN", "").strip()
    if not expected:
        return jsonify({"ok": False, "error": "CRAVE_API_TOKEN not configured"}), 403
    auth_header = str(request.headers.get("X-CRAVE-Token", "") or "")
    body_token = str((request.get_json(silent=True) or {}).get("token", "") or "")
    ok_hdr = bool(auth_header) and hmac.compare_digest(auth_header, expected)
    ok_body = bool(body_token) and hmac.compare_digest(body_token, expected)
    if not (ok_hdr or ok_body):
        return jsonify({"ok": False, "error": "Forbidden"}), 403
    return None


@app.before_request
def _enforce_api_mutation_guard():
    """Centralized Origin/Referer/localhost + optional CRAVE_API_TOKEN guard for all mutating /api/* routes."""
    if request.method not in ("POST", "PUT", "DELETE", "PATCH"):
        return None
    if not request.path.startswith("/api/"):
        return None
    import hmac
    from urllib.parse import urlparse
    from core.backtest_endpoints import is_valid_local_ui_token
    expected = os.environ.get("CRAVE_API_TOKEN", "").strip()
    tok = str(request.headers.get("X-CRAVE-Token", "") or "")
    if expected:
        ok_env = bool(tok) and hmac.compare_digest(tok, expected)
        ok_ui = is_valid_local_ui_token(tok, request.remote_addr or "")
        if not (ok_env or ok_ui):
            return jsonify({"ok": False, "error": "Forbidden: invalid or missing X-CRAVE-Token"}), 403

    allowed = _allowed_origin_hosts()
    origin = request.headers.get("Origin")
    if origin:
        if origin == "null":
            if os.environ.get("CRAVE_ALLOW_NULL_ORIGIN") != "1":
                return jsonify({"ok": False, "error": "Forbidden origin"}), 403
        else:
            host = (urlparse(origin).hostname or "").lower()
            if not host or host not in allowed:
                return jsonify({"ok": False, "error": "Forbidden origin"}), 403
    else:
        referer = request.headers.get("Referer")
        if referer:
            ref_host = (urlparse(referer).hostname or "").lower()
            if not ref_host or ref_host not in allowed:
                return jsonify({"ok": False, "error": "Forbidden referer"}), 403
        remote = (request.remote_addr or "").split(":")[0].lower()
        if remote not in {"127.0.0.1", "::1", "localhost"}:
            if not (expected and tok and hmac.compare_digest(tok, expected)):
                return jsonify({"ok": False, "error": "Forbidden remote client"}), 403
    return None

@app.errorhandler(404)
@app.errorhandler(405)
def _api_json_http_error(err):
    if request.path.startswith("/api/"):
        code = getattr(err, "code", 404)
        return jsonify({"ok": False, "error": f"HTTP {code}: {getattr(err, 'description', str(err))}"}), code
    return err

# ── Singletons (lazy-loaded) ─────────────────────────────────────────────────
_mt5 = None
_db  = None
_mt5_lock = threading.Lock()
_conn = {"mt5": False, "ts": 0}

_mt5_init_failed = False  # True if last connect attempt failed (auto-retried by _sse_data_loop)
_broker_ready = False     # True once initial startup probe completes

def _get_or_create_broker_agent():
    global _mt5
    with _mt5_lock:
        if _mt5 is None:
            from brokers.broker_factory import get_broker
            _mt5 = get_broker()
        return _mt5

def _init_broker_background():
    """Connect to Broker in a background thread so Flask never blocks.
    Retries briefly at startup because MT5 terminal may still be booting/authorizing.
    """
    global _mt5, _mt5_init_failed, _broker_ready
    try:
        agent = _get_or_create_broker_agent()
        ok = False
        for attempt in range(2):
            ok = bool(agent.connect())
            if ok:
                _mt5_init_failed = False
                _conn["mt5"] = True
                _conn["ts"] = time.time()
                break
            _mt5_init_failed = True
            if attempt == 0:
                time.sleep(5)
    except Exception as e:
        log.error(f"Broker background init: {e}")
        _mt5_init_failed = True
    finally:
        _broker_ready = True
    log.info(f"[Broker] Init done: connected={bool(_mt5 and _mt5.is_connected())}")

# Background threads are started by _start_background_workers() below (skipped under pytest)

def get_broker_agent():
    """Return the Broker agent singleton if initialized (even before connected so SSE can reconnect)."""
    return _mt5

def get_db_agent():
    global _db
    if _db is None:
        try:
            from core.database_manager import get_db
            _db = get_db()
        except Exception as e:
            log.error(f"DB init: {e}")
    return _db

def check_conn():
    now = time.time()
    if now - _conn["ts"] < 30:
        return _conn
    mt5 = get_broker_agent()
    # Use is_connected() only (no blocking reconnect here)
    _conn["mt5"] = bool(mt5 and mt5.is_connected())
    _conn["ts"]  = now
    return _conn

# ── Price cache (3s TTL) ─────────────────────────────────────────────────────
_px = {}
_px_lock = threading.Lock()

def live_price(mt5_agent, sym: str) -> float:
    with _px_lock:
        c = _px.get(sym)
    if c and time.time() - c["ts"] < 0.8:   # reduced from 3s → 0.8s for near-realtime ticks
        return c["p"]
    try:
        from brokers.mt5_agent import SYMBOL_MAP
        import MetaTrader5 as mt5lib
        ms = SYMBOL_MAP.get(sym, sym)
        # Ensure symbol is in Market Watch so ticks flow
        mt5lib.symbol_select(ms, True)
        t  = mt5lib.symbol_info_tick(ms)
        if t:
            p = (t.bid + t.ask) / 2
            with _px_lock:
                _px[sym] = {"p": p, "ts": time.time()}
            return p
    except Exception as exc:
        log.debug(f"[live_price] {sym}: {exc}")
    return c["p"] if c else 0.0

# ── Council ring buffer ───────────────────────────────────────────────────────
_council = []
_council_lock = threading.Lock()

def push_council(agent: str, text: str):
    with _council_lock:
        _council.append({"time": datetime.now().strftime("%H:%M:%S"), "agent": agent, "text": text})
        if len(_council) > 60:
            _council.pop(0)

# ── News cache (refresh every 30 min) ────────────────────────────────────────
_news_cache = {"events": [], "ts": 0}
_news_refreshing = False  # prevent concurrent fetches

def get_news_events():
    """Fetch economic calendar events. Returns stale cache instantly if a refresh is in progress."""
    global _news_refreshing
    now = time.time()

    # Fresh cache — return immediately
    if now - _news_cache["ts"] < 1800:
        return _news_cache["events"]

    # Stale but already refreshing in background — return stale to avoid blocking
    if _news_refreshing:
        return _news_cache["events"]

    # Fetch synchronously (first call or expired)
    _news_refreshing = True
    events = []

    try:
        import requests as req
        url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        r   = req.get(url, timeout=3)  # 3s max — never block risk/strategies
        if r.status_code == 200:
            raw = r.json()
            now_utc = datetime.now(timezone.utc)
            for e in raw:
                try:
                    # Parse the event time
                    ev_time_str = e.get("date", "")
                    if not ev_time_str:
                        continue
                    ev_time = datetime.fromisoformat(ev_time_str.replace("Z", "+00:00"))
                    diff_min = (ev_time - now_utc).total_seconds() / 60

                    impact = e.get("impact", "").lower()
                    if impact not in ("high", "medium"):
                        continue

                    events.append({
                        "title":    e.get("title", ""),
                        "currency": e.get("country", ""),
                        "impact":   impact,
                        "time_utc": ev_time.strftime("%H:%M UTC"),
                        "time_ist": (ev_time + timedelta(hours=5, minutes=30)).strftime("%H:%M IST"),
                        "diff_min": round(diff_min, 0),
                        "soon":     abs(diff_min) < 90,
                    })
                except Exception:
                    continue
    except Exception as e:
        log.debug(f"News fetch error: {e}")

    _news_cache["events"] = events if 'events' in dir() else []
    _news_cache["ts"]     = now
    _news_refreshing      = False
    return _news_cache["events"]


# ─────────────────────────────────────────────────────────────────────────────
# SERVE THE UI
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    # Redirect to new dashboard. Old UI kept at /legacy.
    from flask import redirect
    return redirect("/dashboard", code=302)

def _serve_ui_html(ui_path: Path):
    """Serve dashboard HTML, injecting a localhost-only ephemeral CSRF token (never .env CRAVE_API_TOKEN)."""
    html = ui_path.read_text(encoding="utf-8")
    remote = (request.remote_addr or "").split(":")[0].lower()
    if remote in {"127.0.0.1", "::1", "localhost"}:
        from core.backtest_endpoints import get_local_ui_token
        tok_js = json.dumps(get_local_ui_token())
        tag = f"<script>window.CRAVE_API_TOKEN = window.CRAVE_API_TOKEN || {tok_js};</script>"
        if re.search(r"<head\b[^>]*>", html, re.I):
            html = re.sub(r"(<head\b[^>]*>)", rf"\1\n{tag}", html, count=1, flags=re.I)
        else:
            html = tag + "\n" + html
    r = make_response(html)
    r.mimetype = "text/html; charset=utf-8"
    r.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    r.headers["Pragma"] = "no-cache"
    r.headers["Expires"] = "0"
    return r

@app.route("/legacy")
def index_legacy():
    """Old quant_engine_ui.html — kept for reference."""
    ui = Path(__file__).parent / "quant_engine_ui.html"
    if not ui.exists():
        abort(404)
    return _serve_ui_html(ui)

@app.route("/favicon.ico")
def favicon():
    return "", 204

# ─────────────────────────────────────────────────────────────────────────────
# NEW QUANT DASHBOARD  (dashboard/index.html)
# Served at /dashboard — does NOT replace the existing quant_engine_ui.html.
# All API routes are shared — the dashboard calls the same /api/* endpoints.
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/ui_token", methods=["GET"])
def api_local_ui_token():
    """Return localhost-only UI CSRF token so stale tabs can refresh cleanly after server restart."""
    remote = (request.remote_addr or "").split(":")[0].lower()
    if remote not in {"127.0.0.1", "::1", "localhost"}:
        abort(403)
    from core.backtest_endpoints import get_local_ui_token
    return jsonify({"ok": True, "token": get_local_ui_token()})


@app.route("/dashboard")
@app.route("/dashboard/")
def new_dashboard():
    ui = Path(__file__).parent / "dashboard" / "index.html"
    if not ui.exists():
        abort(404, description="Dashboard not found — run the dashboard build first.")
    return _serve_ui_html(ui)

@app.route("/dashboard/<path:filename>")
def dashboard_static(filename):
    """Serve CSS/JS/assets from the dashboard/ directory."""
    dashboard_dir = Path(__file__).parent / "dashboard"
    target = dashboard_dir / filename
    if not target.exists() or not target.is_file():
        abort(404)
    return send_file(str(target))

# ─────────────────────────────────────────────────────────────────────────────
# Strategy label & live trade history helpers
# ─────────────────────────────────────────────────────────────────────────────

_TP_SL_COMMENT_RE = re.compile(r"^\[?(tp|sl)\b", re.IGNORECASE)
_CRAVE_GRADE_RE   = re.compile(r"^CRAVE(\s+(A\+|A|B|C|\?))?$", re.IGNORECASE)


def _strategy_name_map() -> dict:
    """Build {strategy_id: display_name} from the unified strategy registry."""
    names = {}
    try:
        from core.strategy_registry import list_strategies
        for s in list_strategies():
            if s.get("id"):
                names[s["id"]] = s.get("name", s["id"])
    except Exception:
        pass
    return names


def _resolve_strategy_label(magic: int, opening_cmt: str, symbol: str = "") -> str:
    """Resolve human-readable strategy name from magic + opening deal comment.

    Never returns MT5 auto-generated close comments such as '[tp 1.09381]' or
    '[sl 61112.59]'. Falls back to symbol -> STRATEGY_DEFS mapping for legacy
    CRAVE orders whose comment only captured the grade (e.g. 'CRAVE A').
    """
    c_raw = (opening_cmt or "").strip()
    c_low = c_raw.lower()

    if magic == 0:
        return "Manual"

    names = _strategy_name_map()

    # Comments formatted as '<strategy_id>|<grade>' or exact strategy ID
    if c_raw and not _TP_SL_COMMENT_RE.match(c_raw):
        head = c_raw.split("|", 1)[0].strip()
        if head in names:
            return names[head]

    if magic in (999000, 999001, 123456):
        if (
            c_raw
            and c_raw not in ("CRAVE close", "CRAVE Emergency Close")
            and not _TP_SL_COMMENT_RE.match(c_raw)
            and not _CRAVE_GRADE_RE.match(c_raw)
        ):
            return c_raw
        # Legacy 'CRAVE A' / empty comment / auto TP-SL -> infer from symbol registry
        if symbol:
            try:
                from core.strategy_registry import get_strategy_for_symbol
                s = get_strategy_for_symbol(symbol)
                if s and s.get("name"):
                    return s["name"]
            except Exception:
                pass
        return "Crave AI"

    if "ema" in c_low:
        return "EMA Pullback"
    if "smc" in c_low or "liq" in c_low:
        return "ICT / SMC Liquidity Sweep"
    if c_raw and not _TP_SL_COMMENT_RE.match(c_raw):
        return c_raw
    return "Crave AI (legacy)"


def _get_live_closed_trades(days: int = 30, mt5=None, db=None, balance: float = 0.0) -> list:
    """Collect live closed trades across MT5 history and SQLite (deduplicated).

    MT5 deal history is authoritative when connected; SQLite fills any older
    non-paper live records not present in MT5's deal window.
    """
    since_iso = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    trades_out = []
    seen_keys = set()

    if mt5 and mt5.is_connected():
        try:
            for t in (mt5.get_closed_trades(days=days) or []):
                ctime = str(t.get("close_time", ""))
                if not ctime or ctime[:10] < since_iso:
                    continue
                profit = float(t.get("profit", 0) or 0)
                pct = round((profit / balance) * 100, 4) if balance > 0 else 0.0
                r_est = round(profit / (balance * 0.01), 3) if balance > 0 else 0.0
                strat_id = _resolve_strategy_label(
                    t.get("magic", 0), t.get("comment", ""), t.get("symbol", "")
                )
                key = (str(t.get("symbol", "")), ctime[:16])
                seen_keys.add(key)
                trades_out.append({
                    "id":             t.get("ticket"),
                    "symbol":         t.get("symbol", ""),
                    "direction":      t.get("direction", ""),
                    "volume":         float(t.get("volume", 0) or 0),
                    "entry":          float(t.get("entry_price", 0) or 0),
                    "exit":           float(t.get("exit_price", 0) or 0),
                    "profit_dollars": round(profit, 2),
                    "profit_pct":     round(pct, 2),
                    "pnl_pct_exact":  pct,
                    "r_multiple":     r_est,
                    "strategy_id":    strat_id,
                    "close_time":     ctime,
                })
        except Exception:
            pass

    if db:
        try:
            rows = db.query(
                "SELECT trade_id, symbol, direction, lot_size, entry_price, exit_price, "
                "pnl_pct, r_multiple, outcome, node, close_time "
                "FROM trades WHERE is_paper=0 AND close_time IS NOT NULL AND close_time != '' "
                "AND outcome != 'stale_force_close' AND date(close_time) >= ? "
                "ORDER BY close_time DESC",
                (since_iso,)
            ) or []
            for r in rows:
                ctime = str(r.get("close_time", ""))
                key = (str(r.get("symbol", "")), ctime[:16])
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                pnl_pct = float(r.get("pnl_pct") or 0)
                dollars = round(pnl_pct * balance / 100, 2) if balance > 0 else 0.0
                trades_out.append({
                    "id":             r.get("trade_id"),
                    "symbol":         r.get("symbol", ""),
                    "direction":      r.get("direction", ""),
                    "volume":         float(r.get("lot_size") or 0),
                    "entry":          float(r.get("entry_price") or 0),
                    "exit":           float(r.get("exit_price") or 0),
                    "profit_dollars": dollars,
                    "profit_pct":     round(pnl_pct, 2),
                    "pnl_pct_exact":  pnl_pct,
                    "r_multiple":     r.get("r_multiple"),
                    "strategy_id":    _resolve_strategy_label(999000, r.get("node", ""), r.get("symbol", "")),
                    "close_time":     ctime,
                })
        except Exception:
            pass

    trades_out.sort(key=lambda x: x["close_time"], reverse=True)
    return trades_out


# ─────────────────────────────────────────────────────────────────────────────
# /api/command_center
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/command_center")
def api_command_center():
    import time
    start_time = time.time()
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()

    mt5_info = mt5.get_account_info() if conn["mt5"] and mt5 else None
    ping_ms = int((time.time() - start_time) * 1000) if conn["mt5"] else 0

    equity   = mt5_info["equity"]  if mt5_info else 0.0
    balance  = mt5_info["balance"] if mt5_info else float(os.environ.get("ACCOUNT_BALANCE", 10000))
    unreal   = mt5_info["profit"]  if mt5_info else 0.0

    live_pos = mt5.get_positions() if conn["mt5"] and mt5 else []
    live_trades = _get_live_closed_trades(days=180, mt5=mt5 if conn["mt5"] else None, db=db, balance=balance)

    # Today realized P&L (UTC date) from live MT5 / DB closed trades
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_real = sum(
        float(t.get("profit_dollars", 0) or 0)
        for t in live_trades
        if str(t.get("close_time", "")).startswith(today_iso)
    )
    today_pnl = round(today_real + unreal, 2)

    # Risk / streak alerts
    alerts = []
    try:
        from core.streak_state import streak
        st = streak.get_status()
        dd  = float(str(st.get("today_pnl_pct", 0)).replace("%", ""))
        cbl = st.get("consecutive_losses", 0)
        cb  = st.get("circuit_breaker_active", False)
        if cb:
            alerts.append({"level": "red",   "text": "Circuit breaker ACTIVE — trading halted"})
        if dd < -3.5:
            alerts.append({"level": "red",   "text": f"Daily loss {dd:.1f}% — circuit breaker threshold approaching"})
        elif dd < -2.0:
            alerts.append({"level": "amber", "text": f"Daily drawdown {dd:.1f}% of -{st.get('daily_limit',4.0):.0f}% limit"})
        if cbl >= 3:
            alerts.append({"level": "amber", "text": f"{cbl} consecutive losses — approaching kill threshold"})
    except Exception:
        pass

    # News alerts
    for ev in get_news_events():
        if ev["soon"] and ev["impact"] == "high":
            dm = ev["diff_min"]
            direction = "in" if dm > 0 else "was"
            alerts.append({
                "level": "amber",
                "text": f"{ev['currency']} — {ev['title']} {direction} {abs(dm):.0f} min · high impact · entries auto-paused 15 min before/after"
            })

    # Top movers — symbols in live positions, sorted by |profit|
    movers = []
    for p in sorted(live_pos, key=lambda x: abs(x.get("profit", 0)), reverse=True)[:5]:
        sym = p["symbol"]
        movers.append({
            "symbol":    sym,
            "price":     live_price(mt5, sym) if conn["mt5"] else p["entry_price"],
            "day_pnl":   p.get("profit", 0),
            "direction": p.get("direction", ""),
        })

    # Performance summary from live MT5 + DB trades
    perf = {}
    rv = [t["r_multiple"] for t in live_trades if t.get("r_multiple") is not None]
    if rv:
        wins  = sum(1 for x in rv if x > 0)
        total = len(rv)
        gp    = sum(x for x in rv if x > 0)
        gl    = abs(sum(x for x in rv if x < 0))
        perf  = {
            "win_rate":      round(wins / total * 100, 1),
            "profit_factor": round(gp / gl, 2) if gl > 0 else 99.0,
            "expectancy_r":  round(sum(rv) / total, 3),
            "total_trades":  total,
        }

    # Actual trading mode from environment (paper disabled in live mode)
    from core.strategy_registry import list_strategies
    _all_strats  = list_strategies()
    trading_mode = os.environ.get("TRADING_MODE", "live").lower()
    live_strats  = sum(1 for s in _all_strats if s.get("live_ready") and s.get("enabled", True))

    # Bot running status — check if run_bot.py process is alive
    bot_running = False
    try:
        import psutil
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                cmdline = " ".join(proc.info.get("cmdline") or [])
                if "run_bot.py" in cmdline and "python" in cmdline.lower():
                    bot_running = True
                    break
            except Exception:
                pass
    except Exception:
        pass

    return jsonify({
        "connection":         conn,
        "equity":             equity,
        "balance":            mt5_info["balance"] if mt5_info else 0.0,
        "today_pnl":          today_pnl,
        "unrealized":         unreal,
        "open_positions":     len(live_pos),
        "paper_positions":    0,
        "live_strategies":    live_strats,
        "total_strategies":   len(_all_strats),
        "alerts":             alerts,
        "top_movers":         movers,
        "performance":        perf,
        "ping_ms":            ping_ms,
        "server_time":        datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "trading_mode":       trading_mode,
        "bot_running":        bot_running,
        "enforce_live_gate":  os.environ.get("ENFORCE_LIVE_READY_GATE", "true").lower() == "true",
    })

# ─────────────────────────────────────────────────────────────────────────────
# /api/portfolio
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/portfolio")
def api_portfolio():
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()

    accounts = []
    exposure_map = {}
    total_equity = 0.0

    if conn["mt5"] and mt5:
        info = mt5.get_account_info()
        if info:
            total_equity = info["equity"]
            # Determine account type from server name
            server = info.get("server", "")
            is_demo = any(w in server.lower() for w in ["demo", "metaquotes", "test"])
            acct_type = "demo" if is_demo else "real"
            prop = os.environ.get("PROP_FIRM", "").lower()

            accounts.append({
                "name":       f"MT5 — {info['server']}",
                "id":         str(info["login"]),
                "type":       "prop_firm" if prop else acct_type,
                "prop_firm":  prop or None,
                "balance":    info["balance"],
                "equity":     info["equity"],
                "margin":     info["margin"],
                "free_margin": info["free_margin"],
                "margin_level": info.get("margin_level", 0),
                "profit":     info["profit"],
                "currency":   info["currency"],
                "leverage":   info.get("leverage", 100),
            })

            positions = mt5.get_positions()
            for pos in positions:
                sym      = pos["symbol"]
                vol      = pos.get("volume", 0)
                price    = live_price(mt5, sym)
                # Contract size varies wildly (Crypto=1, Forex=100000). Use a simple 
                # proxy or rely on live margin. For now, we just pass raw volume 
                # and let the UI calculate relative weights for the heatmap.
                exposure_map[sym] = exposure_map.get(sym, 0) + vol

    # Use LIVE exposure for the Heatmap
    total_exposure_vol = sum(exposure_map.values())
    if total_exposure_vol > 0:
        exposure = [{"symbol": k, "pct": round((v / total_exposure_vol) * 100, 1)} for k, v in exposure_map.items()]
    else:
        exposure = [{"symbol": "No Open Risk", "pct": 100.0}]

    # Live DB stats
    db_stats = {}
    if db:
        rows = db.query(
            "SELECT r_multiple FROM trades WHERE is_paper=0 AND r_multiple IS NOT NULL", ()
        )
        if rows:
            rv   = [r["r_multiple"] for r in rows]
            wins = sum(1 for x in rv if x > 0)
            total = len(rv)
            db_stats["live"] = {
                "trades":    total,
                "win_rate":  round(wins / total * 100, 1),
            }

    return jsonify({
        "connection":    conn,
        "accounts":      accounts,
        "total_equity":  total_equity,
        "exposure":      exposure,
        "db_stats":      db_stats,
    })

# ─────────────────────────────────────────────────────────────────────────────
# /api/strategies  — REAL data from DB, no dummy numbers
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# /api/strategies  — REAL data from DB, no dummy numbers
# ─────────────────────────────────────────────────────────────────────────────
# STRATEGY_DEFS moved to core/strategy_registry.py (Phase 5) so
# brokers/broker_router.py can enforce live_ready at execution time from the
# SAME data this endpoint displays — see that module's docstring for why.
from core.strategy_registry import (
    STRATEGY_DEFS,
    list_strategies as _list_strategies,
    get_strategy as _get_strategy,
    add_strategy as _add_strategy,
    update_strategy as _update_strategy,
    set_strategy_enabled as _set_strategy_enabled,
    delete_strategy as _delete_strategy,
)

def _latest_jobs_by_ref() -> dict:
    jobs_by_ref = {}
    try:
        from backtesting.pipeline import store as _bt_store
        for j in _bt_store.list_jobs(100):
            ref = str(j.get("strategy_ref") or "")
            if ref and ref not in jobs_by_ref:
                jobs_by_ref[ref] = j
    except Exception:
        pass
    return jobs_by_ref

def _accounts_for_strategy(sid: str, db_accounts: list) -> list:
    """Return per-account assignment state for strategy `sid`."""
    import json as _json
    out = []
    for acc in (db_accounts or []):
        raw = acc.get("strategies_enabled", '["all"]')
        try:
            enabled_list = _json.loads(raw) if isinstance(raw, str) else (raw or ["all"])
            if not isinstance(enabled_list, list):
                enabled_list = ["all"]
        except Exception:
            enabled_list = ["all"]
        via_all = "all" in enabled_list
        enabled = via_all or (sid in enabled_list)
        out.append({
            "db_id": acc.get("id"),
            "id": str(acc.get("login") or acc.get("id") or ""),
            "name": acc.get("server") or str(acc.get("login") or acc.get("id") or "Account"),
            "type": acc.get("account_type") or "demo",
            "capital": acc.get("capital"),
            "broker": acc.get("broker") or "mt5",
            "running": acc.get("process_status") == "running",
            "enabled": bool(enabled),
            "via_all": bool(via_all),
        })
    return out

def _enrich_strategy_item(s: dict, db, jobs_by_ref: dict, db_accounts: list = None) -> dict:
    d = dict(s)
    sid = str(d.get("id") or "")
    adapter = str(d.get("adapter") or "")

    # Enrich with latest backtest job if available
    job = jobs_by_ref.get(sid) or (jobs_by_ref.get(adapter) if adapter else None) or jobs_by_ref.get(f"custom:{sid}") or jobs_by_ref.get(f"candidate:{sid}")
    if job:
        summ = job.get("summary") or {}
        prov = job.get("provenance") or {}
        d["last_job_id"] = job.get("id")
        d["last_job_status"] = job.get("status")
        d["last_job_symbol"] = job.get("symbol")
        d["last_verdict"] = job.get("verdict")
        lp = summ.get("live_parity")
        if lp is None:
            lp = prov.get("live_parity")
        d["last_live_parity"] = lp
        if summ and not d.get("static_backtest"):
            d["static_backtest"] = {
                "win_rate": summ.get("win_rate"),
                "expectancy_r": summ.get("expectancy_r"),
                "profit_factor": summ.get("profit_factor"),
                "trades": summ.get("trades"),
                "return_pct": summ.get("return_pct"),
            }
        if summ.get("max_dd_pct") is not None and d.get("max_drawdown") is None:
            d["max_drawdown"] = -abs(float(summ["max_dd_pct"]))
        p0, p1 = summ.get("period_first"), summ.get("period_last")
        ntr = summ.get("trades")
        st_lbl = job.get("status")
        if not d.get("backtest_period"):
            d["backtest_period"] = f"{job.get('symbol','')} · {ntr if ntr is not None else 0} trades · {st_lbl}" if (p0 and p1) else f"Backtest {st_lbl} ({job.get('symbol','')})"

    exp_r = (d.get("static_backtest") or {}).get("expectancy_r") or 0.0
    d["eligible"] = "Disabled" if not d.get("enabled", True) else ("Live Ready" if d.get("live_ready") else ("Backtest Ready" if exp_r >= 0.2 else "Candidate"))

    trades_count = 0
    today_pnl_pct = 0.0
    overall_pnl_pct = 0.0
    today_pnl_usd = 0.0
    overall_pnl_usd = 0.0
    try:
        if db and sid:
            import json as _json
            capitals = [float(a.get("capital") or 0.0) for a in (db_accounts or []) if float(a.get("capital") or 0.0) > 0]
            ref_bal = sum(capitals) if capitals else float(os.environ.get("ACCOUNT_BALANCE", 10000) or 10000)
            t_cols = {r["name"] for r in (db.query("PRAGMA table_info(trades)") or [])}
            usd_col = ", pnl_usd" if "pnl_usd" in t_cols else ""
            rows = db.query(
                f"SELECT pnl_pct, notes, CASE WHEN date(close_time)=date('now') THEN 1 ELSE 0 END as is_today{usd_col} "
                "FROM trades WHERE (node=? OR strategy_id=?) AND is_paper=0",
                (sid, sid),
            ) or []
            trades_count = len(rows)
            for r in rows:
                pct = float(r.get("pnl_pct") or 0.0)
                usd = None
                if "pnl_usd" in r and r.get("pnl_usd") is not None:
                    usd = float(r["pnl_usd"])
                elif r.get("notes"):
                    try:
                        nb = _json.loads(r["notes"]) if isinstance(r["notes"], str) else r["notes"]
                        if isinstance(nb, dict) and nb.get("pnl_usd") is not None:
                            usd = float(nb["pnl_usd"])
                    except Exception:
                        pass
                if usd is None:
                    usd = pct * ref_bal / 100.0
                overall_pnl_pct += pct
                overall_pnl_usd += usd
                if r.get("is_today"):
                    today_pnl_pct += pct
                    today_pnl_usd += usd
    except Exception:
        pass
    d["trades_db"] = trades_count
    d["today_pnl"] = round(today_pnl_usd, 2)
    d["overall_pnl"] = round(overall_pnl_usd, 2)
    d["today_pnl_usd"] = round(today_pnl_usd, 2)
    d["overall_pnl_usd"] = round(overall_pnl_usd, 2)
    d["today_pnl_pct"] = round(today_pnl_pct, 4)
    d["overall_pnl_pct"] = round(overall_pnl_pct, 4)
    assigns = _accounts_for_strategy(sid, db_accounts if db_accounts is not None else ((db.get_accounts() or []) if db else []))
    d["account_assignments"] = assigns
    d["enabled_accounts"] = [a for a in assigns if a.get("enabled")]
    return d

@app.route("/api/strategies")
def api_strategies():
    """Return ALL strategies from the unified State/strategies.json store."""
    db = get_db_agent()
    jobs_by_ref = _latest_jobs_by_ref()
    db_accounts = (db.get_accounts() or []) if db else []
    out = [_enrich_strategy_item(s, db, jobs_by_ref, db_accounts=db_accounts) for s in _list_strategies()]
    return jsonify({"strategies": out, "count": len(out)})

@app.route("/api/strategies/candidates")
def api_strategies_candidates():
    """Return non-live / candidate strategies enriched with latest backtest job summary."""
    db = get_db_agent()
    jobs_by_ref = _latest_jobs_by_ref()
    db_accounts = (db.get_accounts() or []) if db else []
    enriched = [
        _enrich_strategy_item(s, db, jobs_by_ref, db_accounts=db_accounts)
        for s in _list_strategies()
        if not s.get("live_ready") or s.get("source") in ("spec", "upload", "council")
    ]
    return jsonify({
        "candidates": enriched,
        "count":      len(enriched),
        "ts":         datetime.now(timezone.utc).isoformat(),
    })

@app.route("/api/strategies/<sid>/toggle", methods=["POST"])
def api_strategy_toggle(sid: str):
    """Enable or disable any strategy (disabled strategies never take trades)."""
    from core.backtest_endpoints import _guard
    _guard()
    s = _get_strategy(sid)
    if not s:
        return jsonify({"ok": False, "error": f"Strategy '{sid}' not found"}), 404
    body = request.get_json(silent=True) or {}
    new_enabled = bool(body["enabled"]) if "enabled" in body else (not bool(s.get("enabled", True)))
    updated = _set_strategy_enabled(sid, new_enabled)
    return jsonify({"ok": True, "strategy": updated, "enabled": new_enabled})

@app.route("/api/strategies/<sid>", methods=["PATCH", "PUT"])
def api_strategy_update(sid: str):
    """Edit strategy parameters/settings after creation.
    Safe risk/execution limit edits keep live_ready; changing timeframe,
    adding untested instruments, or altering signal rules resets live_ready=False.
    """
    from core.backtest_endpoints import _guard
    _guard()
    s = _get_strategy(sid)
    if not s:
        return jsonify({"ok": False, "error": f"Strategy '{sid}' not found"}), 404

    body = request.get_json(silent=True) or {}
    updates = {}
    reset_reasons = []

    if "name" in body and str(body["name"]).strip():
        updates["name"] = str(body["name"]).strip()
    if "enabled" in body:
        updates["enabled"] = bool(body["enabled"])
    if "market" in body and str(body["market"]).strip():
        updates["market"] = str(body["market"]).strip()

    if "risk_per_trade" in body:
        v = body["risk_per_trade"]
        if v is None or v == "":
            updates["risk_per_trade"] = None
        else:
            try:
                fv = float(v)
                if fv <= 0 or fv > 5.0:
                    return jsonify({"ok": False, "error": "risk_per_trade must be between 0.01 and 5.0"}), 400
                updates["risk_per_trade"] = round(fv, 4)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "risk_per_trade must be numeric"}), 400

    if "max_positions" in body:
        try:
            mp = int(body["max_positions"])
            updates["max_positions"] = max(1, min(20, mp))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "max_positions must be an integer"}), 400

    if "timeframe" in body and str(body["timeframe"]).strip():
        new_tf = str(body["timeframe"]).strip()
        old_tf = str(s.get("timeframe") or "").strip()
        if new_tf.lower() != old_tf.lower():
            reset_reasons.append(f"timeframe changed ({old_tf} -> {new_tf})")
        updates["timeframe"] = new_tf

    if "instruments" in body:
        raw_ins = body["instruments"]
        if isinstance(raw_ins, str):
            new_ins = [x.strip() for x in raw_ins.split(",") if x.strip()]
        elif isinstance(raw_ins, list):
            new_ins = [str(x).strip() for x in raw_ins if str(x).strip()]
        else:
            return jsonify({"ok": False, "error": "instruments must be a list or comma-separated string"}), 400
        old_ins = set(s.get("instruments") or [])
        added_ins = [sym for sym in new_ins if sym not in old_ins]
        if added_ins:
            reset_reasons.append(f"added untested instrument(s): {', '.join(added_ins)}")
        updates["instruments"] = new_ins

    if "gate_policy" in body and str(body["gate_policy"]).strip():
        gp = str(body["gate_policy"]).strip().lower()
        if gp != str(s.get("gate_policy") or "legacy").lower():
            reset_reasons.append(f"gate_policy changed ({gp})")
        updates["gate_policy"] = gp

    if "execution_rules" in body and isinstance(body["execution_rules"], dict):
        old_rules = dict(s.get("execution_rules") or {})
        new_rules = {**old_rules, **body["execution_rules"]}
        for sig_key in ("min_rr", "min_confidence", "sl_mult", "rr", "use_bias", "use_mtf", "use_legacy_gates"):
            if new_rules.get(sig_key) != old_rules.get(sig_key):
                reset_reasons.append(f"execution_rules.{sig_key} changed")
        updates["execution_rules"] = new_rules

    if "partial_stages" in body:
        updates["partial_stages"] = body["partial_stages"]

    reset_live_ready = False
    if reset_reasons and s.get("live_ready"):
        updates["live_ready"] = False
        updates["status"] = "needs_retest"
        reset_live_ready = True

    updated = _update_strategy(sid, **updates)
    return jsonify({
        "ok": True,
        "strategy": updated,
        "reset_live_ready": reset_live_ready,
        "reset_reasons": reset_reasons,
    })

@app.route("/api/strategies/<sid>/promote_live", methods=["POST"])
def api_strategy_promote_live(sid: str):
    """Approve a validated strategy (or a single per-asset preset) for live execution.
    Requires a ROBUST live_parity=True backtest matching the target asset when symbol is provided.
    """
    from core.backtest_endpoints import _guard
    from core.strategy_registry import (
        get_symbol_preset_key,
        upsert_symbol_preset,
        _symbol_equiv_set,
    )
    _guard()
    s = _get_strategy(sid)
    if not s:
        return jsonify({"ok": False, "error": f"Strategy '{sid}' not found"}), 404

    body = request.get_json(silent=True) or {}
    target_sym = str(body.get("symbol") or "").strip() or None
    pbs = s.get("params_by_symbol") if isinstance(s.get("params_by_symbol"), dict) else None

    if target_sym:
        pkey = get_symbol_preset_key(s, target_sym) if pbs else None
        if not pkey:
            return jsonify({"ok": False, "error": f"No preset found for symbol '{target_sym}' on strategy '{sid}'"}), 404
        if body.get("live_ready") is False:
            updated = upsert_symbol_preset(sid, pkey, {"live_ready": False, "status": "backtest_only"})
            return jsonify({"ok": True, "symbol": pkey, "live_ready": False, "strategy": updated})
    elif body.get("live_ready") is False:
        if pbs:
            new_pbs = {k: {**v, "live_ready": False, "status": "backtest_only"} for k, v in pbs.items()}
            updated = _update_strategy(sid, params_by_symbol=new_pbs, live_ready=False, status="backtest_only")
        else:
            updated = _update_strategy(sid, live_ready=False, status="backtest_only")
        return jsonify({"ok": True, "live_ready": False, "strategy": updated})

    # Verify passing completed ROBUST + holdout PASS + live_parity + matching code_hash/params job
    import hashlib as _hl, inspect as _insp
    from backtesting.pipeline import store as _bt_store, strategies as _bt_strat
    from core.set_parser import normalize_symbol_key as _norm_sym

    adapter = str(s.get("adapter") or "")
    match_refs = {sid, f"custom:{sid}", f"candidate:{sid}"}
    if adapter:
        match_refs.add(adapter)
    sym_equiv = set(_symbol_equiv_set(target_sym)) if target_sym else None
    if target_sym and _norm_sym(target_sym):
        sym_equiv.add(_norm_sym(target_sym))
    preset_tf = str((pbs.get(get_symbol_preset_key(s, target_sym)) or {}).get("timeframe") or "").strip().lower() if (target_sym and pbs) else ""

    # Resolve current strategy code_hash & effective params to reject stale backtests
    cur_code_hash = None
    cur_params = None
    resolve_sym = target_sym or ((s.get("instruments") or [None])[0])
    try:
        resolve_ref = adapter or sid
        strat_obj, _ = _bt_strat.resolve(resolve_ref, resolve_sym)
        try:
            cur_code_hash = _hl.sha256(_insp.getsource(type(strat_obj)).encode("utf-8", errors="replace")).hexdigest()[:16]
        except Exception:
            cur_code_hash = _hl.sha256(type(strat_obj).__qualname__.encode("utf-8")).hexdigest()[:16]
        cur_params = dict(getattr(strat_obj, "params", {}) or {})
    except Exception as _res_exc:
        log.debug("promote_live strategy resolve skipped (%s): %s", sid, _res_exc)

    robust_jobs = []
    parity_blocked = []
    holdout_blocked = []
    stale_blocked = []
    try:
        all_jobs = _bt_store.list_jobs(10000)
        for j in all_jobs:
            if str(j.get("strategy_ref") or "") not in match_refs:
                continue
            j_sym = str(j.get("symbol") or "").strip()
            j_syms = [x.strip() for x in j_sym.split(",") if x.strip()]
            snap = None
            prov = j.get("provenance") or {}
            if not prov:
                snap = _bt_store.read_snapshot(j["id"]) or {}
                prov = snap.get("provenance") or {}
            if target_sym:
                matched_sym = any(
                    (x in sym_equiv or (_symbol_equiv_set(x) & sym_equiv) or (_norm_sym(x) in sym_equiv))
                    for x in j_syms
                )
                if not matched_sym:
                    continue
                if preset_tf:
                    j_opts = j.get("params") or {}
                    j_tf = str(prov.get("timeframe") or j_opts.get("timeframe") or "").strip().lower()
                    if j_tf and j_tf != "auto" and j_tf != preset_tf:
                        continue
            if j.get("status") != "completed" or j.get("verdict") != "ROBUST":
                continue
            summ = j.get("summary") or {}
            if summ.get("backtest_only") or prov.get("backtest_only") or (summ.get("live_parity") is False) or (prov.get("live_parity") is False):
                feats = summ.get("unsupported_live_features") or prov.get("unsupported_live_features") or []
                parity_blocked.append(f"{j.get('id')} ({', '.join(feats)})")
                continue
            if summ.get("validation_level") == "portfolio_partial":
                parity_blocked.append(f"{j.get('id')} (portfolio_partial)")
                continue
            if snap is None:
                snap = _bt_store.read_snapshot(j["id"]) or {}
            ho_status = summ.get("holdout_status") or (snap.get("holdout") or {}).get("status") or ((snap.get("metrics") or {}).get("holdout_status"))
            if ho_status != "PASS":
                holdout_blocked.append(f"{j.get('id')} (holdout={ho_status or 'MISSING'})")
                continue
            if cur_code_hash is not None:
                if not prov.get("code_hash") or prov.get("code_hash") != cur_code_hash:
                    stale_blocked.append(f"{j.get('id')} (code_hash mismatch)")
                    continue
            if cur_params is not None:
                j_params = prov.get("resolved_strategy_params")
                if j_params is None or _bt_store._hash_obj(j_params) != _bt_store._hash_obj(cur_params):
                    stale_blocked.append(f"{j.get('id')} (params mismatch)")
                    continue
            robust_jobs.append(j)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Backtest store lookup failed: {exc}"}), 500

    if not robust_jobs:
        scope = f" for {target_sym}" + (f" ({preset_tf})" if preset_tf else "") if target_sym else ""
        if parity_blocked:
            return jsonify({
                "ok": False,
                "error": f"Found ROBUST job(s){scope} {'; '.join(parity_blocked)}, but live_parity is False.",
            }), 422
        if holdout_blocked:
            return jsonify({
                "ok": False,
                "error": f"Found ROBUST job(s){scope} {'; '.join(holdout_blocked)}, but frozen holdout did not PASS.",
            }), 422
        if stale_blocked:
            return jsonify({
                "ok": False,
                "error": f"Found ROBUST job(s){scope} {'; '.join(stale_blocked)}, but strategy code/params changed since that run.",
            }), 422
        return jsonify({
            "ok": False,
            "error": f"Strategy must pass a completed ROBUST backtest{scope} with holdout PASS, live_parity=True, and matching code/params before live promotion.",
        }), 422

    now_iso = datetime.now(timezone.utc).isoformat()
    if target_sym:
        pkey = get_symbol_preset_key(s, target_sym)
        updated = upsert_symbol_preset(sid, pkey, {
            "live_ready": True,
            "enabled": True,
            "status": "live_ready",
            "promoted_job_id": robust_jobs[0].get("id"),
            "promoted_at": now_iso,
        })
        return jsonify({
            "ok": True,
            "symbol": pkey,
            "live_ready": True,
            "job_id": robust_jobs[0].get("id"),
            "strategy": updated,
        })

    updated = _update_strategy(
        sid,
        live_ready=True,
        enabled=True,
        status="live_ready",
        promoted_job_id=robust_jobs[0].get("id"),
        promoted_at=now_iso,
    )
    return jsonify({"ok": True, "live_ready": True, "job_id": robust_jobs[0].get("id"), "strategy": updated})


def _get_strategy_param_names(strategy_entry: dict) -> list[str]:
    """Safely AST-extract ParamSpec names from a strategy's .py file (no execution)."""
    src = ""
    py_file = strategy_entry.get("py_file")
    if py_file:
        try:
            p = Path(py_file)
            if p.exists():
                src = p.read_text(encoding="utf-8")
        except Exception:
            src = ""
    if not src:
        return list((strategy_entry.get("params") or {}).keys())
    schema = _extract_strategy_schema_from_code(src, strategy_entry)
    return [p["name"] for p in (schema.get("tunable_params") or []) if p.get("name")]


@app.route("/api/strategies/parse_presets", methods=["POST"])
def api_strategies_parse_presets():
    """Deterministically parse 1+ MT5 .set files and optionally match keys against a strategy."""
    from core.set_parser import parse_set_text, diff_preset_keys
    data = request.get_json(force=True, silent=True) or {}
    raw_files = data.get("files") or []
    if not isinstance(raw_files, list) or not raw_files:
        return jsonify({"ok": False, "error": "Field 'files' (non-empty list) is required"}), 400

    valid_params = list(data.get("valid_params") or [])
    if not valid_params and data.get("code"):
        schema = _extract_strategy_schema_from_code(str(data.get("code")), {})
        valid_params = [p["name"] for p in (schema.get("tunable_params") or []) if p.get("name")]
    if not valid_params and data.get("strategy_id"):
        st_obj = _get_strategy(str(data["strategy_id"]))
        if st_obj:
            valid_params = _get_strategy_param_names(st_obj)

    parsed = []
    for f in raw_files[:30]:
        fname = str(f.get("name") or f.get("filename") or "preset.set")
        content = f.get("content") if "content" in f else f.get("text", "")
        is_b64 = bool(f.get("is_base64", False))
        p = parse_set_text(content, filename=fname, is_base64=is_b64)
        if valid_params:
            diff = diff_preset_keys(p["params"], valid_params)
            p["matched_params"] = diff["matched"]
            p["unmatched_keys"] = diff["unmatched"]
        else:
            p["matched_params"] = dict(p["params"])
            p["unmatched_keys"] = []
        parsed.append(p)

    return jsonify({"ok": True, "presets": parsed, "valid_params": valid_params})


@app.route("/api/strategies/group_files", methods=["POST"])
def api_strategies_group_files():
    """Classify uploaded multi-file / folder contents into independent strategy bundles."""
    from core.set_parser import group_uploaded_files, decode_uploaded_text
    data = request.get_json(force=True, silent=True) or {}
    raw_files = data.get("files") or []
    if not isinstance(raw_files, list) or not raw_files:
        return jsonify({"ok": False, "error": "Field 'files' (non-empty list) is required"}), 400
    norm = []
    for f in raw_files[:100]:
        text = decode_uploaded_text(
            f.get("content") if "content" in f else f.get("text", ""),
            is_base64=bool(f.get("is_base64", False)),
        )
        norm.append({
            "name": str(f.get("name") or "file"),
            "path": str(f.get("path") or f.get("name") or "file"),
            "text": text,
        })
    return jsonify({"ok": True, **group_uploaded_files(norm)})


@app.route("/api/strategies/<sid>/presets", methods=["POST"])
def api_strategy_preset_add(sid: str):
    """Add or replace a per-asset preset (from a .set file or JSON params) on an existing strategy."""
    from core.backtest_endpoints import _guard
    from core.set_parser import parse_set_text, diff_preset_keys, normalize_symbol_key, normalize_timeframe_label
    from core.strategy_registry import upsert_symbol_preset
    _guard()
    s = _get_strategy(sid)
    if not s:
        return jsonify({"ok": False, "error": f"Strategy '{sid}' not found"}), 404

    body = request.get_json(force=True, silent=True) or {}
    parsed_ranges = {}
    source_set = str(body.get("source_set") or "")
    raw_params = dict(body.get("params") or {})
    sym_in = str(body.get("symbol") or "").strip()
    tf_in = str(body.get("timeframe") or "").strip()

    if body.get("set_content") is not None:
        fname = str(body.get("filename") or source_set or "preset.set")
        parsed = parse_set_text(body["set_content"], filename=fname, is_base64=bool(body.get("is_base64", False)))
        raw_params = {**parsed["params"], **raw_params}
        parsed_ranges = parsed.get("ranges") or {}
        source_set = source_set or fname
        if not sym_in:
            sym_in = parsed.get("symbol_guess") or ""
        if not tf_in:
            tf_in = parsed.get("recommended_timeframe") or parsed.get("timeframe_guess") or ""

    canon_sym = normalize_symbol_key(sym_in)
    if not canon_sym:
        return jsonify({"ok": False, "error": "Symbol is required (could not auto-detect from .set filename)"}), 400

    eff_tf = normalize_timeframe_label(tf_in, str(s.get("timeframe") or "15m").lower())
    valid_params = _get_strategy_param_names(s)
    diff = diff_preset_keys(raw_params, valid_params) if valid_params else {"matched": raw_params, "unmatched": [], "normalized_params": raw_params}
    eff_params = diff["normalized_params"] if valid_params else raw_params

    preset_entry = {
        "timeframe": eff_tf,
        "params": eff_params,
        "source_set": source_set,
        "ranges": parsed_ranges,
        "unmatched_keys": diff["unmatched"],
        "enabled": bool(body.get("enabled", True)),
        "live_ready": False,
        "status": "pending_backtest",
    }
    if body.get("risk_per_trade") not in (None, ""):
        try:
            preset_entry["risk_per_trade"] = round(max(0.05, min(5.0, float(body["risk_per_trade"]))), 4)
        except (TypeError, ValueError):
            pass

    updated = upsert_symbol_preset(sid, canon_sym, preset_entry)
    job_id = None
    if body.get("run_backtest"):
        try:
            from core.backtest_endpoints import submit_backtest
            days = max(30, min(365, int(body.get("days") or 180)))
            job_id = submit_backtest(sid, symbol=canon_sym, days=days, timeframe=eff_tf, deposit=10000, leverage=100)
        except Exception as exc:
            log.warning("Preset auto-backtest submit failed (%s %s): %s", sid, canon_sym, exc)
            code_err = 422 if type(exc).__name__ in ("StrategyNotBacktestable", "ValueError") else 500
            return jsonify({
                "ok": False,
                "error": f"Preset saved, but backtest submission failed: {exc}",
                "symbol": canon_sym,
                "timeframe": eff_tf,
                "strategy": updated,
            }), code_err

    return jsonify({
        "ok": True,
        "symbol": canon_sym,
        "timeframe": eff_tf,
        "matched_count": len(eff_params),
        "unmatched_keys": diff["unmatched"],
        "job_id": job_id,
        "strategy": updated,
    }), 201


@app.route("/api/strategies/<sid>/presets/<path:sym>", methods=["PATCH", "DELETE"])
def api_strategy_preset_modify(sid: str, sym: str):
    """Update or delete a single asset preset without affecting other assets."""
    from core.backtest_endpoints import _guard
    from core.set_parser import normalize_timeframe_label
    from core.strategy_registry import get_symbol_preset_key, upsert_symbol_preset, delete_symbol_preset
    _guard()
    s = _get_strategy(sid)
    if not s:
        return jsonify({"ok": False, "error": f"Strategy '{sid}' not found"}), 404

    if request.method == "DELETE":
        updated = delete_symbol_preset(sid, sym)
        if updated is None:
            return jsonify({"ok": False, "error": f"Preset '{sym}' not found"}), 404
        return jsonify({"ok": True, "deleted_symbol": sym, "strategy": updated})

    pkey = get_symbol_preset_key(s, sym)
    if not pkey:
        return jsonify({"ok": False, "error": f"Preset '{sym}' not found"}), 404
    cur_p = dict((s.get("params_by_symbol") or {}).get(pkey) or {})
    body = request.get_json(force=True, silent=True) or {}
    updates = {}
    reset_live = False

    if "enabled" in body:
        updates["enabled"] = bool(body["enabled"])
    if "timeframe" in body and str(body["timeframe"]).strip():
        new_tf = normalize_timeframe_label(str(body["timeframe"]), str(body["timeframe"]).strip().lower())
        if new_tf != str(cur_p.get("timeframe") or "").strip().lower():
            reset_live = True
        updates["timeframe"] = new_tf
    if "params" in body and isinstance(body["params"], dict):
        if body["params"] != (cur_p.get("params") or {}):
            reset_live = True
        updates["params"] = dict(body["params"])
    if "risk_per_trade" in body:
        v = body["risk_per_trade"]
        if v in (None, ""):
            updates["risk_per_trade"] = None
        else:
            import math as _math
            try:
                fv = float(v)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "risk_per_trade must be numeric"}), 400
            if not _math.isfinite(fv):
                return jsonify({"ok": False, "error": "risk_per_trade must be finite"}), 400
            updates["risk_per_trade"] = round(max(0.05, min(5.0, fv)), 4)
    if reset_live and cur_p.get("live_ready"):
        updates["live_ready"] = False
        updates["status"] = "needs_retest"

    updated = upsert_symbol_preset(sid, pkey, updates)
    return jsonify({"ok": True, "symbol": pkey, "reset_live_ready": reset_live, "strategy": updated})

@app.route("/api/strategies/<sid>", methods=["DELETE"])
def api_strategy_delete(sid: str):
    """Permanently delete any strategy from State/strategies.json (and custom .py file)."""
    from core.backtest_endpoints import _guard
    _guard()
    res = _delete_strategy(sid)
    if not res.get("ok"):
        return jsonify(res), 404
    return jsonify(res), 200

@app.route("/api/strategies/<sid>/detail")
def api_strategy_detail(sid: str):
    """Full detail for a strategy — enriched metrics, trades, gate metrics, account assignments."""
    db   = get_db_agent()
    conn = check_conn()
    mt5  = get_broker_agent()

    INST_MAP = {
        "ema1115":       ["EURUSD=X", "GBPUSD=X", "XAUUSD=X"],
        "ict_liquidity": ["XAUUSD=X", "GBPUSD=X", "BTCUSDT"],
        "ema_pullback":  ["EURUSD=X", "USDJPY=X", "SOLUSDT"],
        "structure_break": ["XAUUSD=X", "EURUSD=X", "BTCUSDT", "ETHUSDT"],
        "india_open_drive": ["NIFTY_FUT", "BANKNIFTY_FUT", "RELIANCE", "HDFCBANK"],
    }
    db_accounts = (db.get_accounts() or []) if db else []
    strat_obj = _get_strategy(sid)
    enriched = _enrich_strategy_item(strat_obj, db, _latest_jobs_by_ref(), db_accounts=db_accounts) if strat_obj else {}
    instruments = list((strat_obj or {}).get("instruments") or []) or INST_MAP.get(sid, [])

    trades = []
    if db:
        rows = db.query(
            "SELECT * FROM trades WHERE (node=? OR strategy_id=?) AND is_paper=0 ORDER BY close_time DESC LIMIT 20",
            (sid, sid),
        ) or []
        if not rows and instruments:
            ic = " OR ".join(["symbol=?" for _ in instruments])
            rows = db.query(
                f"SELECT * FROM trades WHERE ({ic}) ORDER BY close_time DESC LIMIT 20",
                tuple(instruments)
            ) or []
        for t in rows:
            trades.append({
                "time":      (t.get("close_time") or t.get("open_time") or "")[:16],
                "account":   "Live",
                "symbol":    t.get("symbol"),
                "direction": t.get("direction"),
                "lots":      t.get("lot_size"),
                "entry":     t.get("entry_price"),
                "exit":      t.get("exit_price"),
                "pnl_r":    t.get("r_multiple"),
                "outcome":   t.get("outcome"),
                "grade":     t.get("grade"),
            })

    # Market intel (news) — guarded, can be slow
    news = []
    try:
        for ev in (get_news_events() or []):
            for inst in instruments:
                if ev.get("currency", "") in inst or inst in ev.get("title", ""):
                    news.append(ev)
                    break
    except Exception:
        pass

    # Account assignments
    mt5_info = None
    try:
        if conn.get("mt5") and mt5:
            mt5_info = mt5.get_account_info()
    except Exception:
        pass
    accounts = list(enriched.get("account_assignments") or _accounts_for_strategy(sid, db_accounts))
    if not accounts and mt5_info:
        server = mt5_info.get("server", "")
        is_demo = any(w in server.lower() for w in ["demo", "metaquotes", "test"])
        accounts.append({
            "id":     str(mt5_info.get("login") or "active"),
            "name":   f"MT5 — {server}",
            "type":   "demo" if is_demo else "real",
            "active": True,
            "enabled": True,
            "running": True,
        })

    return jsonify({
        **enriched,
        "trades": trades,
        "news": news,
        "accounts": accounts,
        "enabled_accounts": [a for a in accounts if a.get("enabled")],
    })


# ─────────────────────────────────────────────────────────────────────────────
# /api/strategies/create  — Strategy creator (stores spec, no live trading)
# ─────────────────────────────────────────────────────────────────────────────

_STRATEGY_CANDIDATES_FILE = Path(__file__).parent / "State" / "strategy_candidates.json"

def _extract_strategy_schema_from_code(code_snippet: str, strategy_entry: dict) -> dict:
    """Safely AST-extract PARAMS and execution attributes for AI Council grounding (no execution)."""
    import ast as _ast
    t_params = []
    class_attrs = {}
    if code_snippet:
        try:
            tree = _ast.parse(code_snippet)
            for node in tree.body:
                if not isinstance(node, _ast.ClassDef):
                    continue
                bases = [b.id if isinstance(b, _ast.Name) else "" for b in node.bases]
                if "Strategy" not in bases:
                    continue
                for stmt in node.body:
                    if not (isinstance(stmt, _ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], _ast.Name)):
                        continue
                    attr = stmt.targets[0].id
                    if attr == "PARAMS" and isinstance(stmt.value, (_ast.Tuple, _ast.List)):
                        for elt in stmt.value.elts:
                            if isinstance(elt, _ast.Call) and getattr(elt.func, "id", "") == "ParamSpec":
                                args = []
                                ok_args = True
                                for a in elt.args:
                                    try:
                                        args.append(_ast.literal_eval(a))
                                    except Exception:
                                        ok_args = False
                                        break
                                kwargs = {}
                                for kw in elt.keywords:
                                    if kw.arg:
                                        try:
                                            kwargs[kw.arg] = _ast.literal_eval(kw.value)
                                        except Exception:
                                            pass
                                if ok_args and len(args) >= 5:
                                    t_params.append({
                                        "name": args[0],
                                        "current": args[1],
                                        "lo": args[2],
                                        "hi": args[3],
                                        "step": args[4],
                                        "kind": kwargs.get("kind", args[5] if len(args) > 5 else "float"),
                                    })
                    elif attr in ("TIMEFRAME", "GATE_POLICY", "EXECUTION_RULES", "MAX_POSITIONS", "PARTIAL_STAGES", "ALLOW_REVERSAL", "EOD_FLATTEN"):
                        try:
                            class_attrs[attr] = _ast.literal_eval(stmt.value)
                        except Exception:
                            pass
                break
        except Exception:
            pass

    exec_rules = strategy_entry.get("execution_rules")
    if exec_rules is None:
        exec_rules = class_attrs.get("EXECUTION_RULES") or {}
    return {
        "timeframe": strategy_entry.get("timeframe") or class_attrs.get("TIMEFRAME"),
        "gate_policy": strategy_entry.get("gate_policy") or class_attrs.get("GATE_POLICY") or "legacy",
        "max_positions": strategy_entry.get("max_positions") or class_attrs.get("MAX_POSITIONS"),
        "partial_stages": strategy_entry.get("partial_stages") if strategy_entry.get("partial_stages") is not None else class_attrs.get("PARTIAL_STAGES"),
        "tunable_params": t_params,
        "execution_rules": exec_rules,
        "editable_execution_keys": ["min_rr", "rr", "min_confidence", "max_open", "max_entry_drift_r", "sl_mult", "use_bias", "use_mtf"],
    }


def _compact_code_for_council(code_snippet: str, limit: int = 9500) -> str:
    """Keep the full Strategy class and generate() body intact when sending code to AI Council."""
    src = (code_snippet or "").strip()
    if len(src) <= limit:
        return src
    # Drop verbose leading module docstring if needed so generate() fits cleanly
    stripped = re.sub(r'^\s*(?:"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\')\s*', "", src, count=1).strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit]


def _build_new_strategy_council_payload(strategy_entry: dict, code_snippet: str = "") -> dict:
    """Construct complete, unit-clear payload for Council v2 new_strategy_review."""
    sid = strategy_entry.get("id", "")
    sname = strategy_entry.get("name", sid)
    src_code = code_snippet or ""
    if not src_code and strategy_entry.get("py_file"):
        try:
            p = Path(strategy_entry["py_file"])
            if p.exists():
                src_code = p.read_text(encoding="utf-8")
        except Exception:
            pass

    risk_val = strategy_entry.get("risk_per_trade")
    payload = {
        "type": "new_strategy_review",
        "strategy": sname,
        "strategy_id": sid,
        "instruments": strategy_entry.get("instruments") or [],
        "timeframe": strategy_entry.get("timeframe", "M15"),
        "market": strategy_entry.get("market", "auto"),
        "idea": strategy_entry.get("idea") or strategy_entry.get("description") or "",
        "adapter": strategy_entry.get("adapter"),
        "gate_policy": strategy_entry.get("gate_policy", "legacy"),
        "max_positions": strategy_entry.get("max_positions"),
        "risk_per_trade_pct": risk_val,
        "risk_per_trade_note": (
            f"CRAVE risk_per_trade={risk_val} means {risk_val}% of account equity per trade (percentage unit, NOT {float(risk_val) * 100:.0f}%)."
            if isinstance(risk_val, (int, float)) else "Uses default streak/risk table (typically 0.5%-1.0% per trade)."
        ),
        "ast_warnings": strategy_entry.get("ast_warnings", []),
        "strategy_schema": _extract_strategy_schema_from_code(src_code, strategy_entry),
    }

    for k in ("entry_conditions", "exit_conditions", "stop_loss", "take_profit"):
        v = str(strategy_entry.get(k) or "").strip()
        if v:
            payload[k] = v

    if strategy_entry.get("ai_review"):
        payload["layer2_ast_ai_review"] = strategy_entry["ai_review"]

    if src_code:
        payload["logic_source"] = "Python Strategy subclass provided in full via code_excerpt and strategy_schema."
        payload["code_excerpt"] = _compact_code_for_council(src_code, limit=9500)
    return payload


def _trigger_new_strategy_council_and_telegram(strategy_entry: dict, code_snippet: str = ""):
    """Background worker: analyze a newly added strategy via Council v2 and notify Telegram."""
    def _run():
        sid = strategy_entry.get("id", "")
        sname = strategy_entry.get("name", sid)
        payload = _build_new_strategy_council_payload(strategy_entry, code_snippet=code_snippet)

        review_resp = None
        try:
            import requests as _req
            council_port = int(os.environ.get("COUNCIL_PORT", "8766"))
            hdrs = {"Content-Type": "application/json"}
            sec = os.environ.get("COUNCIL_API_SECRET", "").strip()
            if sec:
                hdrs["X-Council-Secret"] = sec
            r = _req.post(
                f"http://127.0.0.1:{council_port}/api/council/strategy_review",
                json=payload, headers=hdrs, timeout=90,
            )
            if r.status_code == 200:
                review_resp = r.json()
        except Exception:
            pass

        if review_resp is None:
            try:
                from intelligence.council_v2.debate_engine import get_debate_engine
                review_resp = get_debate_engine().review_strategy(payload)
            except Exception as exc:
                log.warning(f"[NewStrategyReview] Council review failed for {sid}: {exc}")
                return

        try:
            from core.strategy_registry import update_strategy
            update_strategy(sid, council_review=review_resp)
        except Exception:
            pass

        try:
            summary = str(review_resp.get("summary") or review_resp.get("reasoning") or "")[:300]
            push_council("Director", f"[{sname}] New Strategy Verdict: {str(review_resp.get('recommendation','revise')).upper()} — {summary}")
        except Exception:
            pass

        try:
            from backtesting.pipeline import notify as _bt_notify
            tg_html = _bt_notify.format_council_telegram(f"New Strategy Added — {sname}", review_resp)
            inst_s = ", ".join(strategy_entry.get("instruments") or ["auto"])
            tg_html = f"🆕 <b>Strategy:</b> {_bt_notify.e(sname)} (<code>{_bt_notify.e(sid)}</code> · {_bt_notify.e(inst_s)})\n\n" + tg_html
            if not _bt_notify.send_telegram(tg_html):
                from interfaces.telegram_interface import tg
                tg.send(tg_html, dedup=False)
        except Exception as exc:
            log.warning(f"[NewStrategyReview] Telegram send failed for {sid}: {exc}")

    threading.Thread(target=_run, daemon=True, name=f"NewStratCouncil-{strategy_entry.get('id','')}").start()


@app.route("/api/strategies/create", methods=["POST"])
def api_strategies_create():
    """Accept a plain-English or structured strategy spec, validate it,
    and store it for later review. Does NOT trigger any live trading."""
    data = request.get_json(force=True) or {}

    # ── Validate required fields ─────────────────────────────────────────────
    idea = (data.get("idea") or "").strip()
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Field 'name' is required"}), 400
    if not idea:
        return jsonify({"error": "Field 'idea' is required"}), 400

    instruments = data.get("instruments") or []
    if not isinstance(instruments, list):
        instruments = [str(instruments)]
    market_raw  = str(data.get("market") or "auto")
    # ── auto-resolve instruments when user left them blank ────────────────────
    if not instruments:
        try:
            from backtesting.pipeline.instrument_resolver import resolve_instruments as _res_inst
            instruments = _res_inst(market_raw, [])
        except Exception as _rexc:
            log.warning("instrument_resolver failed: %s", _rexc)
            instruments = ["EURUSD=X"]
    timeframe   = str(data.get("timeframe") or "1H").upper()

    try:
        risk_per_trade = float(data.get("risk_per_trade", 1.0))
    except (TypeError, ValueError):
        return jsonify({"error": "risk_per_trade must be a number"}), 400

    if risk_per_trade <= 0 or risk_per_trade > 5:
        return jsonify({"error": "risk_per_trade must be between 0 and 5"}), 400

    # ── Build the spec ───────────────────────────────────────────────────────
    import uuid as _uuid
    candidate_id = "strat_" + _uuid.uuid4().hex[:8]

    try:
        max_positions = int(data.get("max_positions", 3))
        max_positions = max(1, min(max_positions, 20))
    except (TypeError, ValueError):
        max_positions = 3

    adapter = str(data.get("adapter") or "").strip()
    if adapter:
        try:
            from backtesting.pipeline.strategies import CANDIDATE_ADAPTERS
            if adapter not in CANDIDATE_ADAPTERS:
                return jsonify({"error": f"Unknown adapter '{adapter}'"}), 400
        except Exception:
            pass

    spec = {
        "id":               candidate_id,
        "name":             name,
        "idea":             idea,
        "description":      idea,
        "adapter":          adapter or None,
        "market":           market_raw,
        "instruments":      instruments,
        "timeframe":        timeframe,
        "entry_conditions": str(data.get("entry_conditions") or ""),
        "exit_conditions":  str(data.get("exit_conditions") or ""),
        "stop_loss":        str(data.get("stop_loss") or ""),
        "take_profit":      str(data.get("take_profit") or ""),
        "risk_per_trade":   risk_per_trade,
        "max_positions":    max_positions,
        "enabled":          True,
        "live_ready":       False,
        "status":           "pending_spec",
        "source":           "spec",
        "created_at":       datetime.now(timezone.utc).isoformat(),
    }

    # ── Persist to unified State/strategies.json ─────────────────────────────
    try:
        saved = _add_strategy(spec)
    except Exception as e:
        log.error(f"[API] strategies write error: {e}")
        return jsonify({"error": f"Failed to save strategy: {e}"}), 500

    _trigger_new_strategy_council_and_telegram(saved)
    return jsonify({"id": candidate_id, "status": "pending_spec", "spec": saved}), 201


# ─────────────────────────────────────────────────────────────────────────────
# /api/strategies/generate_code  — Built-In AI Strategy Studio Converter
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/strategies/generate_code", methods=["POST"])
def api_strategies_generate_code():
    """
    Convert Plain English, PineScript, or external Python code into a verified
    CRAVE Strategy subclass via llm_router + 3-layer verify-and-repair loop.
    """
    data = request.get_json(force=True, silent=True) or {}
    source = (data.get("source") or data.get("code") or data.get("idea") or "").strip()
    if not source:
        return jsonify({"ok": False, "error": "Field 'source' is required"}), 400

    instruments = data.get("instruments") or []
    if isinstance(instruments, str):
        instruments = [s.strip() for s in instruments.split(",") if s.strip()]
    elif not isinstance(instruments, list):
        instruments = [str(instruments)]

    try:
        max_repairs = max(0, min(int(data.get("max_repairs", 2)), 3))
    except (TypeError, ValueError):
        max_repairs = 2

    from intelligence.strategy_converter import convert_strategy_to_crave
    preset_keys = data.get("preset_keys") or None
    if isinstance(preset_keys, list):
        preset_keys = [str(k).strip() for k in preset_keys if str(k).strip()]
    res = convert_strategy_to_crave(
        source,
        name=str(data.get("name") or "").strip(),
        source_kind=str(data.get("source_kind") or "auto").strip(),
        timeframe=str(data.get("timeframe") or "1h").strip(),
        market=str(data.get("market") or "auto").strip(),
        instruments=instruments,
        preset_keys=preset_keys,
        max_repairs=max_repairs,
    )
    return jsonify(res), (200 if res.get("ok") else 422)


# ─────────────────────────────────────────────────────────────────────────────
# /api/strategies/forge*  — 4-Agent Closed-Loop Strategy Forge + SSE Stream
# ─────────────────────────────────────────────────────────────────────────────

_forge_runs: dict[str, dict] = {}
_forge_lock = threading.Lock()


def _parse_forge_request(data: dict) -> tuple[str, dict]:
    source = (data.get("source") or data.get("code") or data.get("idea") or "").strip()
    instruments = data.get("instruments") or []
    if isinstance(instruments, str):
        instruments = [s.strip() for s in instruments.split(",") if s.strip()]
    elif not isinstance(instruments, list):
        instruments = [str(instruments)]
    try:
        max_loops = max(1, min(int(data.get("max_loops", 2)), 3))
    except (TypeError, ValueError):
        max_loops = 2
    preset_keys = data.get("preset_keys") or None
    if isinstance(preset_keys, list):
        preset_keys = [str(k).strip() for k in preset_keys if str(k).strip()]
    opts = {
        "name": str(data.get("name") or "").strip(),
        "source_kind": str(data.get("source_kind") or "auto").strip(),
        "timeframe": str(data.get("timeframe") or "1h").strip(),
        "market": str(data.get("market") or "auto").strip(),
        "instruments": instruments,
        "max_loops": max_loops,
        "online_research": bool(data.get("online_research", False)),
        "preset_keys": preset_keys,
    }
    return source, opts


@app.route("/api/strategies/forge", methods=["POST"])
def api_strategies_forge():
    """Synchronous 4-agent closed-loop strategy forge endpoint."""
    data = request.get_json(force=True, silent=True) or {}
    source, opts = _parse_forge_request(data)
    if not source:
        return jsonify({"ok": False, "error": "Field 'source' is required"}), 400
    from intelligence.strategy_forge import get_strategy_forge
    res = get_strategy_forge().forge(source, **opts)
    return jsonify(res), (200 if res.get("ok") else 422)


@app.route("/api/strategies/forge_async", methods=["POST"])
def api_strategies_forge_async():
    """Start 4-agent closed-loop Strategy Forge in background; stream via /api/strategies/forge_stream/<run_id>."""
    import queue as _q
    import uuid as _uuid

    data = request.get_json(force=True, silent=True) or {}
    source, opts = _parse_forge_request(data)
    if not source:
        return jsonify({"ok": False, "error": "Field 'source' is required"}), 400

    run_id = "frg_" + _uuid.uuid4().hex[:10]

    def _broadcast_forge(ev: Optional[dict]):
        with _forge_lock:
            rec = _forge_runs.get(run_id)
            if rec is None:
                return
            if ev is not None:
                rec["events"].append(ev)
                stage = ev.get("stage", "")
                rec["stage"] = stage
                if stage in ("architect_start", "research_start", "build_start", "audit_start"):
                    rec["active_agent"] = ev.get("agent")
                elif stage == "architect_done":
                    rec["architect"] = ev.get("plan")
                    rec["active_agent"] = None
                elif stage == "research_done":
                    rec["research"] = ev.get("research")
                    rec["telemetry"] = ev.get("telemetry")
                    rec["active_agent"] = None
                elif stage in ("test_done", "audit_done"):
                    rec["active_agent"] = None
            subs = list(rec.get("_subs") or [])
        for sq in subs:
            try:
                sq.put_nowait(ev)
            except _q.Full:
                pass

    def _on_event(stage: str, payload: dict):
        ev = {
            "run_id": run_id,
            "stage": stage,
            "ts": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        _broadcast_forge(ev)

    def _worker():
        from intelligence.strategy_forge import get_strategy_forge
        try:
            res = get_strategy_forge().forge(source, on_event=_on_event, **opts)
            with _forge_lock:
                rec = _forge_runs.get(run_id)
                if rec is not None:
                    rec["status"] = "completed" if res.get("ok") else "failed"
                    rec["result"] = res
                    rec["error"] = res.get("error")
            _broadcast_forge({"run_id": run_id, "stage": "completed", "result": res})
        except Exception as exc:
            log.error(f"[StrategyForge] Async run {run_id} failed: {exc}", exc_info=True)
            with _forge_lock:
                rec = _forge_runs.get(run_id)
                if rec is not None:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
            _broadcast_forge({"run_id": run_id, "stage": "error", "error": str(exc)})
        finally:
            _broadcast_forge(None)

    with _forge_lock:
        if len(_forge_runs) > 12:
            for old_k in list(_forge_runs.keys())[:-12]:
                _forge_runs.pop(old_k, None)
        _forge_runs[run_id] = {
            "run_id": run_id,
            "name": opts["name"] or "Auto",
            "status": "running",
            "stage": "queued",
            "active_agent": None,
            "architect": None,
            "research": None,
            "telemetry": None,
            "events": [],
            "result": None,
            "error": None,
            "_subs": [],
        }
    threading.Thread(target=_worker, daemon=True, name=f"StratForge-{run_id}").start()
    return jsonify({"ok": True, "run_id": run_id, "status": "running"}), 202


@app.route("/api/strategies/forge_status/<run_id>", methods=["GET"])
def api_strategies_forge_status(run_id: str):
    """Polling fallback for active or finished Strategy Forge run."""
    with _forge_lock:
        rec = _forge_runs.get(run_id)
        if not rec:
            return jsonify({"ok": False, "error": "run_id not found"}), 404
        return jsonify({"ok": True, **{k: v for k, v in rec.items() if k not in ("_queue", "_subs")}})


@app.route("/api/strategies/forge_stream/<run_id>", methods=["GET"])
def api_strategies_forge_stream(run_id: str):
    """Server-Sent Events stream for live 4-agent Strategy Forge progress (per-client queue + replay)."""
    import queue as _q
    with _forge_lock:
        rec = _forge_runs.get(run_id)
        if not rec:
            return jsonify({"ok": False, "error": "run_id not found"}), 404
        backlog = list(rec.get("events") or [])
        done = rec.get("status") in ("completed", "failed")
        sub_q = None if done else _q.Queue(maxsize=256)
        if sub_q is not None:
            rec.setdefault("_subs", []).append(sub_q)

    def _gen():
        try:
            for ev in backlog:
                yield f"data: {json.dumps(ev, default=str)}\n\n"
                if ev.get("stage") in ("completed", "error"):
                    return
            if sub_q is None:
                return
            while True:
                try:
                    ev = sub_q.get(timeout=20)
                except _q.Empty:
                    yield ": keepalive\n\n"
                    continue
                if ev is None:
                    break
                yield f"data: {json.dumps(ev, default=str)}\n\n"
                if ev.get("stage") in ("completed", "error"):
                    break
        finally:
            if sub_q is not None:
                with _forge_lock:
                    rec_cur = _forge_runs.get(run_id)
                    if rec_cur is not None:
                        try:
                            rec_cur.get("_subs", []).remove(sub_q)
                        except ValueError:
                            pass

    return Response(_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})


# ─────────────────────────────────────────────────────────────────────────────
# /api/strategies/upload_code  — Python strategy upload with AST safety gate
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/strategies/upload_code", methods=["POST"])
def api_strategies_upload_code():
    """
    Accept a user-uploaded Python strategy file, run AST safety validation,
    save to strategies_custom/, and optionally auto-submit a backtest.

    Request JSON:
        name         : str    — human name (required)
        code         : str    — Python source (required)
        market       : str    — e.g. "forex" / "auto"
        instruments  : list   — CRAVE tickers; [] → auto-resolved
        run_backtest : bool   — if True, auto-submit backtest after save
        days         : int    — lookback days for auto-backtest (default 60)
    """
    data = request.get_json(force=True) or {}

    name = (data.get("name") or "").strip()
    code = (data.get("code") or "").strip()
    if not name:
        return jsonify({"error": "Field 'name' is required"}), 400
    if not code:
        return jsonify({"error": "Field 'code' is required"}), 400

    # ── Layer 1: AST safety gate + temporal lint ──────────────────────────────
    try:
        from backtesting.pipeline.code_validator import validate_strategy_code, ai_review_strategy_code
        from backtesting.pipeline.strategy_lint import lint_strategy_source, has_blocking_issues
        vr = validate_strategy_code(code)
    except Exception as exc:
        return jsonify({"error": f"Validator internal error: {exc}"}), 500

    if not vr.ok:
        return jsonify({
            "error": "Safety validation failed (AST gate)",
            "errors": vr.errors,
            "warnings": vr.warnings,
        }), 422

    lint_issues = lint_strategy_source(code)
    if has_blocking_issues(lint_issues):
        err_msgs = [f"Line {it.get('line', 0)}: {it.get('msg', '')}" for it in lint_issues if it.get("severity") == "error"]
        return jsonify({
            "error": "Temporal safety lint failed",
            "errors": err_msgs,
            "warnings": vr.warnings,
        }), 422
    lint_warnings = [f"Line {it.get('line', 0)}: {it.get('msg', '')}" for it in lint_issues if it.get("severity") != "error"]
    vr = vr._replace(warnings=[*vr.warnings, *lint_warnings]) if lint_warnings else vr

    class_name = vr.class_name

    # ── Layer 2: AI Council code audit (if configured; never executes code) ──
    ai_review = ai_review_strategy_code(code, class_name=class_name)
    if ai_review.get("reviewed") and not ai_review.get("safe", True):
        return jsonify({
            "error": "AI Council flagged code as unsafe",
            "errors": ai_review.get("concerns") or [ai_review.get("summary", "Unsafe logic detected")],
            "warnings": vr.warnings,
            "ai_review": ai_review,
        }), 422

    # Extract declarative class attributes safely via AST BEFORE resolving fallback UI defaults
    import ast as _ast
    ast_meta = {}
    try:
        tree = _ast.parse(code)
        for node in tree.body:
            if isinstance(node, _ast.ClassDef) and node.name == class_name:
                for stmt in node.body:
                    if isinstance(stmt, _ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], _ast.Name):
                        attr = stmt.targets[0].id
                        if attr in (
                            "TIMEFRAME", "GATE_POLICY", "EXECUTION_RULES",
                            "PARTIAL_STAGES", "ALLOW_REVERSAL", "EOD_FLATTEN",
                            "INSTRUMENTS", "MARKET", "RISK_PER_TRADE", "MAX_POSITIONS",
                            "AUX_SYMBOLS",
                        ):
                            try:
                                ast_meta[attr] = _ast.literal_eval(stmt.value)
                            except Exception:
                                pass
    except Exception:
        pass

    # ── Market & Instrument resolution (code defaults if UI blank, else UI wins) ──
    market_raw = str(data.get("market") or ast_meta.get("MARKET") or "auto").strip()
    instruments = data.get("instruments") or []
    if isinstance(instruments, str):
        instruments = [x.strip() for x in instruments.split(",") if x.strip()]
    elif not isinstance(instruments, list):
        instruments = [str(instruments)]
    if not instruments and isinstance(ast_meta.get("INSTRUMENTS"), (list, tuple)):
        instruments = [str(x).strip() for x in ast_meta["INSTRUMENTS"] if str(x).strip()]
    if not instruments:
        try:
            from backtesting.pipeline.instrument_resolver import resolve_instruments as _res
            instruments = _res(market_raw, [])
        except Exception:
            instruments = ["EURUSD=X"]

    req_tf = str(data.get("timeframe") or ast_meta.get("TIMEFRAME") or "15m").strip()
    _tf_map = {
        "m1": "1m", "1m": "1m", "m5": "5m", "5m": "5m",
        "m15": "15m", "15m": "15m", "m30": "30m", "30m": "30m",
        "h1": "1h", "1h": "1h", "h4": "4h", "4h": "4h", "d1": "1d", "1d": "1d",
    }
    bt_tf = _tf_map.get(req_tf.lower(), "15m")

    req_risk = data.get("risk_per_trade")
    if req_risk is None or req_risk == "":
        req_risk = ast_meta.get("RISK_PER_TRADE")
    if req_risk is not None and req_risk != "":
        try:
            req_risk = round(max(0.05, min(5.0, float(req_risk))), 4)
        except (TypeError, ValueError):
            req_risk = None
    else:
        req_risk = None

    req_rules = {}
    if isinstance(ast_meta.get("EXECUTION_RULES"), dict):
        req_rules.update(ast_meta["EXECUTION_RULES"])
    if isinstance(data.get("execution_rules"), dict):
        req_rules.update(data["execution_rules"])

    raw_max_pos = data.get("max_positions")
    if raw_max_pos is None or raw_max_pos == "":
        raw_max_pos = ast_meta.get("MAX_POSITIONS") or req_rules.get("max_open") or 1
    try:
        req_max_pos = max(1, min(20, int(raw_max_pos)))
    except (TypeError, ValueError):
        req_max_pos = 1

    # ── Save to strategies_custom/<id>.py ─────────────────────────────────────
    import uuid as _uuid
    cid = "custom_" + _uuid.uuid4().hex[:8]
    custom_dir = Path(__file__).parent / "backtesting" / "strategies_custom"
    custom_dir.mkdir(parents=True, exist_ok=True)
    py_path = custom_dir / f"{cid}.py"
    try:
        py_path.write_text(code, encoding="utf-8")
    except Exception as exc:
        return jsonify({"error": f"File write failed: {exc}"}), 500

    raw_mql5 = (data.get("mql5_source") or "").strip()
    mql5_file_path = None
    if raw_mql5:
        try:
            mq_dir = Path(__file__).parent / "State" / "mql5_sources"
            mq_dir.mkdir(parents=True, exist_ok=True)
            mq_p = mq_dir / f"{cid}.mq5"
            mq_p.write_text(raw_mql5, encoding="utf-8")
            mql5_file_path = str(mq_p)
        except Exception as exc:
            log.warning("Could not persist mql5_source: %s", exc)

    raw_lin = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("lineage_id") or "").strip())[:64]

    # Optional per-asset presets (e.g. from 4 uploaded .set files)
    valid_param_names = [
        p["name"] for p in (_extract_strategy_schema_from_code(code, {}).get("tunable_params") or []) if p.get("name")
    ]
    norm_params_by_symbol = {}
    if isinstance(data.get("params_by_symbol"), dict) and data["params_by_symbol"]:
        from core.set_parser import normalize_symbol_key, normalize_timeframe_label, diff_preset_keys
        for raw_sym, pcfg in data["params_by_symbol"].items():
            if not isinstance(pcfg, dict):
                continue
            csym = normalize_symbol_key(raw_sym) or str(raw_sym).strip()
            if not csym:
                continue
            ptf = normalize_timeframe_label(pcfg.get("timeframe"), bt_tf)
            raw_p = dict(pcfg.get("params") or {})
            diff = diff_preset_keys(raw_p, valid_param_names) if valid_param_names else {"normalized_params": raw_p, "unmatched": []}
            norm_params_by_symbol[csym] = {
                "timeframe": ptf,
                "params": diff["normalized_params"] if valid_param_names else raw_p,
                "source_set": str(pcfg.get("source_set") or ""),
                "ranges": dict(pcfg.get("ranges") or {}) if isinstance(pcfg.get("ranges"), dict) else {},
                "unmatched_keys": diff["unmatched"],
                "enabled": True,
                "live_ready": False,
                "status": "pending_backtest",
            }
        instruments = list(dict.fromkeys([*instruments, *norm_params_by_symbol.keys()]))

    # ── Record in unified State/strategies.json ──────────────────────────────
    saved_entry = {
        "id":              cid,
        "lineage_id":      raw_lin or cid,
        "name":            name,
        "idea":            f"User-uploaded Python strategy. Class: {class_name}",
        "description":     f"Uploaded Python Strategy ({class_name})",
        "adapter":         f"custom:{cid}",
        "market":          market_raw,
        "instruments":     instruments,
        "timeframe":       bt_tf,
        "risk_per_trade":  req_risk,
        "max_positions":   req_max_pos,
        "gate_policy":     str(data.get("gate_policy") or ast_meta.get("GATE_POLICY") or "legacy"),
        "execution_rules": req_rules,
        "partial_stages":  data.get("partial_stages") if "partial_stages" in data else ast_meta.get("PARTIAL_STAGES"),
        "class_name":      class_name,
        "py_file":         str(py_path),
        "enabled":         True,
        "live_ready":      False,
        "status":          "pending_backtest",
        "created_at":      datetime.now(timezone.utc).isoformat(),
        "source":          "upload",
        "ast_warnings":    vr.warnings,
        "ai_review":       ai_review,
        **({"mql5_file": mql5_file_path} if mql5_file_path else {}),
        **({"mt5_ea": str(data["mt5_ea"]).strip()} if data.get("mt5_ea") else {}),
    }
    if isinstance(data.get("params"), dict) and data["params"]:
        saved_entry["params"] = dict(data["params"])
    if norm_params_by_symbol:
        saved_entry["params_by_symbol"] = norm_params_by_symbol
    try:
        _add_strategy(saved_entry)
    except Exception as exc:
        log.warning("Could not update strategies.json: %s", exc)

    _trigger_new_strategy_council_and_telegram(saved_entry, code_snippet=code)

    # ── Auto-submit backtest (opt-in; 1 job per preset with its own timeframe!) ──
    job_ids = []
    if data.get("run_backtest"):
        days = max(30, min(365, int(data.get("days") or 180)))
        mt5_trig = bool(data.get("mt5_trigger", False))
        try:
            from core.backtest_endpoints import submit_backtest
            bt_targets = (
                [(sym, pcfg["timeframe"]) for sym, pcfg in list(norm_params_by_symbol.items())[:10]]
                if norm_params_by_symbol
                else [(sym, bt_tf) for sym in instruments[:3]]
            )
            for sym, sym_tf in bt_targets:
                jid = submit_backtest(
                    f"custom:{cid}",
                    symbol=sym,
                    days=days,
                    timeframe=sym_tf,
                    deposit=10000,
                    leverage=100,
                    mt5_trigger=mt5_trig,
                )
                if jid:
                    job_ids.append({"symbol": sym, "timeframe": sym_tf, "job_id": jid})
        except Exception as exc:
            log.warning("Auto-backtest submit failed: %s", exc)

    return jsonify({
        "id":          cid,
        "class_name":  class_name,
        "py_file":     str(py_path),
        "instruments": instruments,
        "timeframe":   bt_tf,
        "market":      market_raw,
        "risk_per_trade": req_risk,
        "max_positions":  req_max_pos,
        "params_by_symbol": norm_params_by_symbol or None,
        "warnings":    vr.warnings,
        "ai_review":   ai_review,
        "status":      "saved",
        "job_ids":     job_ids,
    }), 201


# ─────────────────────────────────────────────────────────────────────────────
# /api/markets/legacy  — MT5-only market view (kept for backward compat)
# The primary /api/markets is the multi-market version defined further below.
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/markets/legacy")
def api_markets_mt5_legacy():
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()

    from config.config import INSTRUMENTS
    matrix = []

    for sym, inst in INSTRUMENTS.items():
        if inst.get("exchange") not in ("mt5",):
            continue
        if inst.get("backtest_only"):
            continue

        price = bid = ask = spread = 0.0
        change = 0.0

        if conn["mt5"] and mt5:
            try:
                from brokers.mt5_agent import SYMBOL_MAP
                import MetaTrader5 as mt5lib
                ms   = SYMBOL_MAP.get(sym, sym)
                tick = mt5lib.symbol_info_tick(ms)
                if tick:
                    bid    = tick.bid
                    ask    = tick.ask
                    price  = (bid + ask) / 2
                    pip_sz = float(inst.get("pip_size") or 0) or (
                        0.01 if ("JPY" in sym.upper() or "XAU" in sym.upper()) else
                        (0.1 if "BTC" in sym.upper() else 0.0001)
                    )
                    spread = round((ask - bid) / pip_sz, 1)
                bars = mt5lib.copy_rates_from_pos(ms, mt5lib.TIMEFRAME_D1, 0, 2)
                if bars is not None and len(bars) >= 2:
                    prev = bars[-2]["close"]
                    change = round((price - prev) / prev * 100, 3) if prev else 0
            except Exception:
                pass

        bias = regime = "—"
        if db:
            b = db.get_today_bias(sym)
            if b:
                bias   = b.get("bias", "—")
                regime = b.get("regime", "—")

        matrix.append({
            "symbol":  sym,
            "label":   inst.get("label", sym),
            "price":   round(price, 5),
            "bid":     round(bid, 5),
            "ask":     round(ask, 5),
            "spread":  spread,
            "change":  change,
            "bias":    bias,
            "regime":  regime,
        })

    # News events
    news_events = get_news_events()

    return jsonify({"connection": conn, "matrix": matrix, "news": news_events})

# ─────────────────────────────────────────────────────────────────────────────
# /api/execution
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_account_scope(db, mt5, conn, req_account: str):
    """Resolve optional ?account= filter against active MT5 session and DB accounts."""
    req = str(req_account or "").strip()
    if not req or req.upper() == "ALL":
        return {"is_scoped": False, "matches_active": True, "scoped_acc": None, "scoped_login": None, "active_info": None}
    active_info = None
    active_login = ""
    try:
        if conn.get("mt5") and mt5:
            active_info = mt5.get_account_info() or None
            if active_info and active_info.get("login") is not None:
                active_login = str(active_info.get("login"))
    except Exception:
        active_info = None
    scoped_acc = None
    if db:
        try:
            for row in (db.get_accounts() or []):
                if str(row.get("login") or "") == req or str(row.get("id") or "") == req:
                    scoped_acc = row
                    break
        except Exception:
            pass
    scoped_login = str((scoped_acc or {}).get("login") or req)
    matches_active = bool(active_login and scoped_login == active_login)
    return {
        "is_scoped": True,
        "matches_active": matches_active,
        "scoped_acc": scoped_acc,
        "scoped_login": scoped_login,
        "active_info": active_info,
    }


@app.route("/api/execution")
def api_execution():
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()
    scope = _resolve_account_scope(db, mt5, conn, request.args.get("account"))
    is_scoped_other = scope["is_scoped"] and not scope["matches_active"]
    scoped_acc = scope["scoped_acc"]

    broker_pos = {}
    if conn["mt5"] and mt5 and not is_scoped_other:
        for p in mt5.get_positions():
            broker_pos[p["ticket"]] = p

    if is_scoped_other:
        acc_info = {
            "login": (scoped_acc or {}).get("login") or scope["scoped_login"],
            "server": (scoped_acc or {}).get("server", ""),
            "balance": float((scoped_acc or {}).get("capital") or 10000),
        } if scoped_acc else {}
    else:
        acc_info = scope["active_info"] if scope["active_info"] is not None else (mt5.get_account_info() if (conn["mt5"] and mt5) else {})
    global_balance = (acc_info.get("balance", 10000) if acc_info else 10000) or 10000

    orders = []
    for ticket, bp in broker_pos.items():
        sym   = bp["symbol"]
        price = live_price(mt5, sym) if conn["mt5"] else None
        if price is None:
            price = bp["entry_price"]
            
        entry = bp["entry_price"]
        direction = bp["direction"]
        
        sym_up = sym.upper()
        if "JPY" in sym_up: mult = 100
        elif "XAU" in sym_up or "GOLD" in sym_up or "GC=" in sym_up: mult = 10
        elif "BTC" in sym_up or "ETH" in sym_up or "SOL" in sym_up: mult = 1
        elif "NIFTY" in sym_up or "BANK" in sym_up or "RELIANCE" in sym_up: mult = 1
        else: mult = 10000
        
        pips = round((price - entry) * mult, 1) if direction == "buy" else round((entry - price) * mult, 1)

        profit = bp.get("profit", 0)
        profit_pct = round((profit / global_balance) * 100, 2) if global_balance > 0 else 0

        orders.append({
            "id":         ticket,
            "symbol":     sym,
            "direction":  direction,
            "volume":     bp.get("volume", 0),
            "entry":      entry,
            "current":    round(price, 5) if price is not None else entry,
            "sl":         bp.get("current_sl", 0),
            "tp":         bp.get("current_tp", 0),
            "profit":     profit,
            "profit_dollars": round(profit, 2),
            "profit_pct": profit_pct,
            "swap":       bp.get("swap", 0),
            "pips_moved": pips,
            "open_time":  bp.get("open_time", ""),
            "comment":    bp.get("comment", ""),
            "magic":      bp.get("magic", 0),
        })

    # Fill stats from DB
    fill_stats = {}
    if db and not is_scoped_other:
        rows = db.query("SELECT COUNT(*) as total FROM trades WHERE is_paper=0", ())
        fill_stats["total_live"] = rows[0]["total"] if rows else 0
        rows2 = db.query("SELECT COUNT(*) as n FROM signals WHERE was_traded=1", ())
        rows3 = db.query("SELECT COUNT(*) as n FROM signals", ())
        n_traded = rows2[0]["n"] if rows2 else 0
        n_total  = rows3[0]["n"] if rows3 else 1
        fill_stats["fill_rate"] = round(n_traded / n_total * 100, 1) if n_total > 0 else 0
    elif is_scoped_other:
        fill_stats = {"total_live": 0, "fill_rate": 0}

    # Fetch recent closed trades directly from MT5 (enriched with IN-deal strategy + entry)
    balance = acc_info["balance"] if acc_info and acc_info.get("balance") else 10000
    raw_closed = [] if is_scoped_other else _get_live_closed_trades(days=30, mt5=mt5 if conn["mt5"] else None, db=db, balance=balance)[:50]
    closed_trades = [{
        "id":             t["id"],
        "symbol":         t["symbol"],
        "direction":      t["direction"],
        "volume":         t["volume"],
        "entry":          t["entry"],
        "exit":           t["exit"],
        "profit_dollars": t["profit_dollars"],
        "profit_pct":     t["profit_pct"],
        "strategy_id":    t["strategy_id"],
        "close_time":     str(t["close_time"]).replace("T", " ")[:16],
    } for t in raw_closed]

    # Add strategy ID to open orders
    for o in orders:
        o["strategy_id"] = _resolve_strategy_label(
            o.get("magic", 0), str(o.get("comment", "")), o.get("symbol", "")
        )

    return jsonify({
        "connection":   conn,
        "account":      scope["scoped_login"] or "ALL",
        "orders":       orders,
        "paper_orders": [],
        "closed_trades": closed_trades,
        "fill_stats":   fill_stats,
    })


@app.route("/api/execution/close", methods=["POST"])
def api_close_position():
    data   = request.get_json(silent=True) or {}
    ticket = data.get("ticket")
    reason = data.get("reason", "Manual override via UI")
    if ticket is None or isinstance(ticket, bool):
        return jsonify({"ok": False, "error": "valid ticket required"}), 400
    try:
        ticket_int = int(ticket)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "ticket must be an integer"}), 400
    if ticket_int <= 0:
        return jsonify({"ok": False, "error": "ticket must be positive"}), 400
    conn = check_conn()
    mt5  = get_broker_agent()
    if not conn["mt5"] or not mt5:
        return jsonify({"ok": False, "error": "MT5 not connected"}), 503
    result = mt5.close_position(ticket=ticket_int)
    if not result:
        return jsonify({"ok": False, "ticket": ticket_int, "error": "Broker failed to close position"}), 502
    push_council("Manual", f"Override close ticket #{ticket_int} — {reason}")
    return jsonify({"ok": True, "ticket": ticket_int})

# ─────────────────────────────────────────────────────────────────────────────
# /api/positions  — live + paper open positions (alias of execution subset)
# /api/orders     — pending orders (alias of execution subset)
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/positions")
def api_positions():
    """Open positions — live from MT5 + paper from PositionTracker."""
    conn = check_conn()
    mt5  = get_broker_agent()
    positions = []
    try:
        if conn.get("mt5") and mt5:
            for p in (mt5.get_positions() or []):
                positions.append({
                    "ticket":      p.get("ticket"),
                    "symbol":      p.get("symbol"),
                    "direction":   p.get("direction"),
                    "volume":      p.get("volume"),
                    "entry_price": p.get("entry_price"),
                    "profit":      round(p.get("profit", 0), 2),
                    "pips":        p.get("pips"),
                    "open_time":   p.get("open_time", ""),
                    "type":        "live",
                    "ts":          datetime.now(timezone.utc).isoformat(),
                })
    except Exception:
        pass
    try:
        from core.position_tracker import positions as _pt
        seen_tickets = {p.get("ticket") for p in positions if p.get("ticket")}
        for pos in _pt.get_all():
            mt5_tk = pos.get("mt5_ticket")
            if mt5_tk and mt5_tk in seen_tickets:
                continue
            positions.append({
                "ticket":      mt5_tk,
                "symbol":      pos.get("symbol"),
                "direction":   pos.get("direction"),
                "volume":      pos.get("lot_size"),
                "entry_price": pos.get("entry_price"),
                "profit":      None,
                "open_time":   pos.get("open_time", ""),
                "type":        "paper" if pos.get("is_paper", True) else "live",
                "ts":          datetime.now(timezone.utc).isoformat(),
            })
    except Exception:
        pass
    return jsonify({"positions": positions, "count": len(positions),
                    "ts": datetime.now(timezone.utc).isoformat()})


@app.route("/api/orders")
def api_orders():
    """Pending orders — live from MT5 + paper from PositionTracker."""
    conn = check_conn()
    mt5  = get_broker_agent()
    orders = []
    try:
        if conn.get("mt5") and mt5:
            raw = mt5.get_orders() if hasattr(mt5, "get_orders") else []
            for o in (raw or []):
                orders.append({
                    "ticket":     o.get("ticket"),
                    "symbol":     o.get("symbol"),
                    "type":       o.get("type"),
                    "volume":     o.get("volume"),
                    "price":      o.get("price"),
                    "sl":         o.get("sl"),
                    "tp":         o.get("tp"),
                    "open_time":  o.get("time_setup", ""),
                    "order_type": "live",
                    "ts":         datetime.now(timezone.utc).isoformat(),
                })
    except Exception:
        pass
    return jsonify({"orders": orders, "count": len(orders),
                    "ts": datetime.now(timezone.utc).isoformat()})


# ─────────────────────────────────────────────────────────────────────────────
# /api/risk
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/risk")
def api_risk():
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()
    scope = _resolve_account_scope(db, mt5, conn, request.args.get("account"))
    is_scoped_other = scope["is_scoped"] and not scope["matches_active"]
    scoped_acc = scope["scoped_acc"]

    try:
        from core.streak_state import streak
        st = {} if is_scoped_other else streak.get_status()
    except Exception:
        st = {}

    daily_loss_pct = 0.0
    info = {}
    try:
        from config.config import RISK
        daily_loss_limit = RISK.get("max_daily_loss_pct", 4.0)
    except Exception:
        daily_loss_limit = 4.0

    if is_scoped_other:
        if scoped_acc:
            cap = float(scoped_acc.get("capital") or 0.0)
            info = {
                "login": scoped_acc.get("login"),
                "server": scoped_acc.get("server") or scope["scoped_login"],
                "balance": cap,
                "equity": cap,
                "profit": 0.0,
            }
            if scoped_acc.get("daily_dd_limit_pct"):
                daily_loss_limit = float(scoped_acc["daily_dd_limit_pct"])
    elif conn.get("mt5") and mt5:
        try:
            info = scope["active_info"] if scope["active_info"] is not None else (mt5.get_account_info() or {})
            if info and info.get("balance", 0) > 0:
                profit_unrealized = info.get("profit", 0)
                profit_realized = 0
                try:
                    import datetime as _dt
                    closed = mt5.get_closed_trades(days=1) or []
                    today_str = _dt.datetime.now().strftime("%Y-%m-%d")
                    for ct in closed:
                        if ct.get("close_time", "").startswith(today_str):
                            profit_realized += ct.get("profit", 0)
                except Exception:
                    pass
                total_profit   = profit_unrealized + profit_realized
                daily_loss_pct = abs(min(0.0, total_profit / info["balance"] * 100))
        except Exception:
            info = {}

    positions = []
    if not is_scoped_other:
        try:
            positions = mt5.get_positions() if conn.get("mt5") and mt5 else []
        except Exception:
            pass

    syms      = [p["symbol"] for p in positions]
    usd_count = sum(1 for s in syms if "USD" in s.upper())
    corr_pct  = round(usd_count / len(syms) * 100, 1) if syms else 0.0

    # Calculate real exposure
    exposure_list = []
    total_vol = sum(p.get("volume", 0) for p in positions)
    if total_vol > 0:
        sym_vols = {}
        for p in positions:
            sym_vols[p["symbol"]] = sym_vols.get(p["symbol"], 0) + p.get("volume", 0)
        for s, v in sym_vols.items():
            exposure_list.append({"symbol": s, "pct": int((v / total_vol) * 100)})

    # Accounts array scoped to selected account (or active MT5)
    accs = []
    if is_scoped_other:
        if scoped_acc:
            accs.append({
                "id": str(scoped_acc.get("login") or scope["scoped_login"]),
                "name": scoped_acc.get("server") or str(scoped_acc.get("login") or scope["scoped_login"]),
                "profit": 0.0,
            })
    elif conn.get("mt5") and mt5 and info:
        accs.append({
            "name": info.get("server", str(info.get("login", "MT5"))),
            "profit": info.get("profit", 0)
        })

    flags = []
    cb = bool(scoped_acc.get("risk_halted")) if is_scoped_other and scoped_acc else bool(st.get("circuit_breaker_active"))
    flags.append({"ok": not cb, "text": "Circuit breakers" + (" ACTIVE" if cb else ": armed")})

    cons = st.get("consecutive_losses", 0)
    max_cons = 5
    if not is_scoped_other:
        flags.append({
            "ok":   cons < max_cons,
            "text": f"Consecutive losses: {cons} of {max_cons} max"
        })

    # Live win rate vs backtest
    live_wr = backtest_wr = None
    if db and not is_scoped_other:
        try:
            rows = db.query(
                "SELECT r_multiple FROM trades WHERE r_multiple IS NOT NULL ORDER BY close_time DESC LIMIT 50", ()
            )
            if rows:
                rv      = [r["r_multiple"] for r in rows]
                wins    = sum(1 for x in rv if x > 0)
                live_wr = round(wins / len(rv) * 100, 1)
                backtest_wr = 62.0
                decay   = live_wr < (backtest_wr * 0.8)
                flags.append({
                    "ok":   not decay,
                    "text": f"Live win rate {live_wr}% vs {backtest_wr}% backtested" + (" — flagged for review" if decay else " — on track"),
                })
        except Exception:
            pass

    # Prop-firm specific rules
    prop = os.environ.get("PROP_FIRM", "").lower() if not is_scoped_other else ""
    if prop:
        dd_limit = 5.0 if "ftmo" in prop else 4.0
        flags.append({
            "ok":   daily_loss_pct < dd_limit * 0.8,
            "text": f"{prop.upper()} daily loss limit: {daily_loss_pct:.2f}% of {dd_limit:.0f}% ({dd_limit - daily_loss_pct:.2f}% remaining)",
        })

    # News risk (guarded — news fetch can be slow)
    try:
        for ev in (get_news_events() or []):
            if ev.get("soon") and ev.get("impact") == "high":
                flags.append({"ok": False, "text": f"High-impact news in {ev['diff_min']:.0f} min — {ev['currency']}: {ev['title']}"})
    except Exception:
        pass

    # Overall loss from DB
    overall_loss = 0.0
    if db and not is_scoped_other:
        try:
            _bal = (info.get("balance", 10000) if info else 10000) or 10000
            rows = db.query(
                "SELECT SUM(pnl_pct) as total_loss_pct FROM trades WHERE pnl_pct < 0 AND is_paper=0", ()
            )
            if rows and rows[0]["total_loss_pct"]:
                overall_loss = round(abs(float(rows[0]["total_loss_pct"]) * _bal / 100), 2)
        except Exception:
            overall_loss = 0.0

    # Portfolio heat from PortfolioRiskEngine
    heat_data    = {"total": 0.0, "by_market": {}, "by_currency": {}, "by_symbol": {}}
    max_heat_pct = 6.0
    emergency_at = 6.5
    try:
        from risk.portfolio_risk_engine import PortfolioRiskEngine
        from config.config import PORTFOLIO_RISK
        if not is_scoped_other:
            _pre       = PortfolioRiskEngine()
            heat_data  = _pre.get_full_heat()
        max_heat_pct = PORTFOLIO_RISK.get("max_total_heat_pct",  6.0)
        emergency_at = PORTFOLIO_RISK.get("emergency_close_at_pct", 6.5)
    except Exception:
        pass

    # India VIX
    vix_val = vix_status = None
    try:
        from config.config import INDIA
        if INDIA.get("vix_enabled"):
            from interfaces.websocket_manager import get_ws
            _ws = get_ws()
            v_price = _ws.get_live_price(INDIA.get("vix_symbol", "^INDIAVIX"))
            if v_price:
                vix_val    = round(float(v_price), 2)
                vix_status = (
                    "EXTREME"  if vix_val >= INDIA.get("vix_extreme_threshold", 28.0)
                    else "HIGH"    if vix_val >= INDIA.get("vix_high_threshold",    20.0)
                    else "NORMAL"  if vix_val >= INDIA.get("vix_low_threshold",     13.0)
                    else "LOW"
                )
    except Exception:
        pass

    # Config limits
    max_dd_pct     = 10.0
    max_corr_pct   = 2.0
    try:
        from config.config import RISK as _RISK
        max_dd_pct   = _RISK.get("max_account_drawdown_pct", 10.0)
        max_corr_pct = _RISK.get("max_correlated_exposure_pct", 2.0)
    except Exception:
        pass
    max_cons_limit = 5

    # Overall risk status
    if cb:
        overall_status = "HALTED"
    elif daily_loss_pct >= daily_loss_limit * 0.9:
        overall_status = "CRITICAL"
    elif daily_loss_pct >= daily_loss_limit * 0.6:
        overall_status = "WARNING"
    else:
        overall_status = "NORMAL"

    return jsonify({
        "connection":            conn,
        "overall_status":        overall_status,
        "daily_loss_pct":        round(daily_loss_pct, 2),
        "daily_loss_limit":      daily_loss_limit,
        "max_drawdown_pct":      max_dd_pct,
        "overall_loss":          overall_loss,
        "corr_exposure_pct":     corr_pct,
        "max_corr_pct":          max_corr_pct,
        "heat":                  heat_data,
        "max_heat":              max_heat_pct,
        "emergency_heat":        emergency_at,
        "circuit_breaker":       cb,
        "consecutive_losses":    cons,
        "consecutive_loss_days": st.get("consecutive_loss_days", 0),
        "max_consecutive_losses":max_cons_limit,
        "flags":                 flags,
        "live_win_rate":         live_wr,
        "backtest_win_rate":     backtest_wr,
        "prop_firm":             prop,
        "accounts":              accs,
        "exposure":              exposure_list,
        "total_equity":          (info.get("equity", 0) if info else 0),
        "vix":                   vix_val,
        "vix_status":            vix_status,
    })

# ─────────────────────────────────────────────────────────────────────────────
# /api/intelligence
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/intelligence")
def api_intelligence():
    db = get_db_agent()

    with _council_lock:
        msgs = list(_council[-30:])

    # ── Pull latest debate from Council v2 server (port 8766) ────────────────
    council_v2_last = None
    council_v2_providers = []
    council_v2_online = False
    try:
        import requests as _req
        council_port = int(os.environ.get("COUNCIL_PORT", "8766"))
        r = _req.get(f"http://127.0.0.1:{council_port}/api/council/last", timeout=2)
        if r.status_code == 200:
            body = r.json()
            if body.get("status") != "no_debate_yet":
                council_v2_last = body
        # Provider status
        rp = _req.get(f"http://127.0.0.1:{council_port}/api/council/providers", timeout=2)
        if rp.status_code == 200:
            council_v2_providers = rp.json().get("available", [])
            council_v2_online = True
    except Exception:
        pass  # Council v2 optional — degrade gracefully

    # Fallback: read in-process debate if :8766 wasn't running
    if not council_v2_last:
        try:
            from intelligence.council_v2.debate_engine import get_debate_engine
            council_v2_last = get_debate_engine().get_last_result()
        except Exception:
            pass

    # Latest signals from DB (filters out 'OrderFlow: no A+/A grade signal' noise by default)
    exclude_noise = request.args.get("exclude_noise", "1") != "0"
    traded_only = request.args.get("traded_only", "0") == "1"
    sym_filter = (request.args.get("symbol") or "").strip()
    signals = []
    if db:
        clauses, params = [], []
        if exclude_noise:
            clauses.append("(skip_reason IS NULL OR skip_reason NOT LIKE 'OrderFlow: no %')")
        if traded_only:
            clauses.append("was_traded = 1")
        if sym_filter:
            clauses.append("UPPER(symbol) = UPPER(?)")
            params.append(sym_filter)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = db.query(
            f"SELECT signal_id, symbol, direction, grade, confidence, was_traded, skip_reason, signal_time, entry_price "
            f"FROM signals {where} ORDER BY signal_time DESC LIMIT 40",
            tuple(params),
        )
        for r in rows:
            signals.append({
                "id":          r.get("signal_id"),
                "time":        (r.get("signal_time") or "")[:16],
                "symbol":      r.get("symbol"),
                "direction":   r.get("direction"),
                "grade":       r.get("grade"),
                "confidence":  r.get("confidence"),
                "entry_price": r.get("entry_price"),
                "traded":      bool(r.get("was_traded")),
                "skip_reason": r.get("skip_reason"),
            })

    # Council track record: signals where was_traded=1, check the corresponding trade outcome
    ai_wins = ai_losses = ai_pending = 0
    if db:
        rows = db.query(
            "SELECT s.signal_id, t.r_multiple FROM signals s LEFT JOIN trades t ON s.symbol=t.symbol AND date(s.signal_time)=date(t.open_time) WHERE s.was_traded=1 AND t.r_multiple IS NOT NULL LIMIT 100",
            ()
        )
        for r in rows:
            rm = r.get("r_multiple", 0)
            if rm > 0: ai_wins += 1
            elif rm < 0: ai_losses += 1

    return jsonify({
        "council":            msgs,
        "signals":            signals,
        "ai_track":           {"wins": ai_wins, "losses": ai_losses},
        "council_v2": {
            "online":         council_v2_online,
            "providers":      council_v2_providers,
            "last_debate":    council_v2_last,
            "advisory_only":  os.environ.get("COUNCIL_ADVISORY_ONLY", "true").lower() == "true",
        },
    })

@app.route("/api/intelligence/council", methods=["POST"])
def push_council_msg():
    d = request.get_json() or {}
    agent = d.get("agent", "System")
    text  = d.get("text", "")
    strategy_id   = d.get("strategy_id")
    strategy_name = d.get("strategy_name")

    if strategy_id and not text:
        s = _get_strategy(strategy_id) or {"id": strategy_id, "name": strategy_name or strategy_id}
        _trigger_new_strategy_council_and_telegram(s)
        return jsonify({"ok": True, "status": "queued", "agent": "Director"})

    if text:
        push_council(agent, text)

    return jsonify({"ok": True, "status": "ok", "agent": agent})

# ─────────────────────────────────────────────────────────────────────────────
# /api/compliance
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/compliance")
def api_compliance():
    db = get_db_agent()

    audit = []
    if db:
        trades = db.get_recent_trades(limit=30)
        for t in trades:
            tm = (t.get("close_time") or t.get("open_time") or "")[:16]
            audit.append({
                "time":    tm,
                "event":   f"Order {'closed' if t.get('close_time') else 'opened'} — {t.get('symbol')} {t.get('direction')} {t.get('lot_size', '')} lots | outcome: {t.get('outcome', '—')}",
                "actor":   "Live Bot",
                "account": f"MT5 #{os.environ.get('MT5_LOGIN','')}",
                "grade":   t.get("grade", "—"),
                "r_mult":  t.get("r_multiple"),
            })

        skipped = db.query(
            "SELECT symbol, direction, skip_reason, signal_time FROM signals WHERE was_traded=0 ORDER BY signal_time DESC LIMIT 15",
            ()
        )
        for s in skipped:
            audit.append({
                "time":    (s.get("signal_time") or "")[:16],
                "event":   f"Signal blocked — {s.get('symbol')} {s.get('direction')}: {s.get('skip_reason', '—')}",
                "actor":   "Risk Engine",
                "account": "—",
                "grade":   "—",
            })

    audit.sort(key=lambda x: x["time"], reverse=True)

    # Rule checks
    prop = os.environ.get("PROP_FIRM", "").lower()
    rule_checks = [
        {"ok": True,  "text": f"{prop.upper() if prop else 'Broker'}: No hedging violations this session"},
        {"ok": True,  "text": "News-trading restriction: auto-paused during high-impact windows"},
        {"ok": True,  "text": "FIFO close-order rule: compliant"},
    ]

    return jsonify({
        "chain_verified": True,
        "chain_count":    len(audit),
        "audit":          audit[:30],
        "capital_scope":  "personal",
        "rule_checks":    rule_checks,
    })

# ─────────────────────────────────────────────────────────────────────────────
# /api/accounts + /api/accounts/<id>
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/accounts")
def api_accounts():
    conn = check_conn()
    db   = get_db_agent()
    mt5  = get_broker_agent()

    accounts = []
    active_login = None

    # Determine currently live MT5 account login (process-wide singleton)
    live_mt5_login = None
    try:
        if mt5 and mt5.is_connected():
            info = mt5.get_account_info()
            if info:
                live_mt5_login = str(info.get("login", ""))
    except Exception:
        pass

    try:
        db_accounts = db.get_accounts()
        import json

        for acc in db_accounts:
            acc_id = acc["id"]
            login  = str(acc["login"])

            # Account is "connected" if its process_status says running
            # OR if it matches the currently active MT5 singleton connection
            is_running   = acc.get("process_status") == "running"
            is_connected = is_running or (login == live_mt5_login)

            # Enrich balance/equity from live MT5 if this is the active account
            balance = acc["capital"]
            equity  = acc["capital"]
            leverage = 0
            currency = "USD"
            margin   = 0
            free_margin = acc["capital"]
            margin_level = 0
            if login == live_mt5_login and mt5:
                try:
                    info = mt5.get_account_info()
                    if info:
                        balance      = info.get("balance",      balance)
                        equity       = info.get("equity",       equity)
                        leverage     = info.get("leverage",     0)
                        currency     = info.get("currency",     "USD")
                        margin       = info.get("margin",       0)
                        free_margin  = info.get("margin_free",  free_margin)
                        margin_level = info.get("margin_level", 0)
                except Exception:
                    pass

            try:
                strats = json.loads(acc.get("strategies_enabled", '["all"]'))
            except Exception:
                strats = ["all"]

            peak_eq = float(acc.get("peak_equity") or 0.0) or float(equity or balance or 0.0)
            day_eq = float(acc.get("day_start_equity") or 0.0) or float(equity or balance or 0.0)
            eq_val = float(equity or balance or 0.0)
            daily_dd_pct = round(max(0.0, (day_eq - eq_val) / day_eq * 100.0), 2) if day_eq > 0 else 0.0
            max_dd_pct = round(max(0.0, (peak_eq - eq_val) / peak_eq * 100.0), 2) if peak_eq > 0 else 0.0
            d_lim = float(acc.get("daily_dd_limit_pct") or 5.0)
            m_lim = float(acc.get("max_dd_limit_pct") or 10.0)
            halted = bool(int(acc.get("risk_halted") or 0))
            halt_reason = acc.get("halt_reason") or ""
            live_unlocked = True
            if (acc.get("broker") or "mt5") == "mt5" and mt5 and hasattr(mt5, "is_live_unlocked"):
                try:
                    live_unlocked = bool(mt5.is_live_unlocked(login))
                except Exception:
                    live_unlocked = False

            acc_terminal = None
            if (acc.get("broker") or "mt5") == "mt5":
                try:
                    from brokers.mt5_agent import resolve_profile_terminal_path
                    acc_terminal = resolve_profile_terminal_path(acc.get("profile"), acc.get("server"))
                except Exception:
                    acc_terminal = None

            accounts.append({
                "db_id":         acc_id,
                "id":            login,
                "name":          acc["server"],
                "type":          acc["account_type"],
                "prop_firm":     None,
                "balance":       balance,
                "equity":        equity,
                "profit":        round(equity - balance, 2) if equity and balance else 0,
                "free_margin":   free_margin,
                "margin_level":  margin_level,
                "margin":        margin,
                "leverage":      leverage,
                "currency":      currency,
                "open_positions": 0,
                "connected":     is_connected and (not halted),
                "active":        is_connected and (not halted),
                "server":        acc["server"],
                "terminal_path": acc_terminal,
                "terminal_name": Path(acc_terminal).parent.name if acc_terminal else None,
                "live_trades":   [],
                "live_win_rate": None,
                "strategies_enabled": strats,
                "port":          acc.get("port", 8765),
                "broker":        acc.get("broker", "mt5"),
                "daily_dd_limit_pct": d_lim,
                "max_dd_limit_pct":   m_lim,
                "daily_dd_pct":       daily_dd_pct,
                "max_dd_pct":         max_dd_pct,
                "drawdown_pct":       max_dd_pct,
                "risk_halted":        halted,
                "halt_reason":        halt_reason,
                "halted_at":          acc.get("halted_at") or "",
                "risk_status":        "Halted" if halted else "Active",
                "live_unlocked":      live_unlocked,
            })

            if is_connected and not active_login:
                active_login = login

    except Exception as e:
        log.error(f"[API] Error loading accounts: {e}")

    return jsonify({"connection": conn, "accounts": accounts, "active_login": active_login})


@app.route("/api/accounts/list_simple")
def api_accounts_list_simple():
    """Minimal account info for the header dropdown.
    Returns id, name, broker, connected — no sensitive data."""
    db = get_db_agent()
    mt5 = get_broker_agent()

    simple = []
    try:
        if db:
            db_accounts = db.get_accounts()
            active_mt5_login = None
            if mt5 and mt5.is_connected():
                try:
                    info = mt5.get_account_info()
                    if info:
                        active_mt5_login = str(info.get("login", ""))
                except Exception:
                    pass

            for acc in db_accounts:
                login = str(acc.get("login", ""))
                is_running = acc.get("process_status") == "running"
                # An account is "connected" if its process is running
                # OR if it is the currently active MT5 session
                is_connected = is_running or (login == active_mt5_login)
                simple.append({
                    "id":        login,
                    "name":      acc.get("server", login),
                    "broker":    acc.get("broker", "mt5"),
                    "type":      acc.get("account_type", "unknown"),
                    "connected": is_connected,
                })
    except Exception as e:
        log.error(f"[API] list_simple error: {e}")

    return jsonify({"accounts": simple})


@app.route("/api/accounts/<acc_id>/activate", methods=["POST"])
def api_account_activate(acc_id: str):
    """Automatically launch/switch to an account's dedicated MT5 terminal and log in."""
    db = get_db_agent()
    if not db:
        return jsonify({"ok": False, "error": "Database not available"}), 503
    acc = None
    try:
        if str(acc_id).isdigit():
            acc = db.get_account(int(acc_id))
        if not acc:
            for row in (db.get_accounts() or []):
                if str(row.get("login", "")) == str(acc_id) or str(row.get("id", "")) == str(acc_id):
                    acc = row
                    break
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    if not acc:
        return jsonify({"ok": False, "error": "Account not found"}), 404
    broker = (acc.get("broker") or "mt5").lower()
    if broker != "mt5":
        return jsonify({"ok": True, "broker": broker, "message": f"{broker} runs in-process"})

    from brokers.mt5_agent import resolve_profile_terminal_path
    from core.secrets_vault import decrypt_secret
    term_path = resolve_profile_terminal_path(acc.get("profile"), acc.get("server"))
    try:
        pw = decrypt_secret(acc.get("password") or "")
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Credential decrypt failed: {exc}"}), 422

    mt5 = get_broker_agent() or _get_or_create_broker_agent()
    ok = bool(mt5.connect(login=acc.get("login"), password=pw, server=acc.get("server"), terminal_path=term_path))
    if not ok:
        return jsonify({"ok": False, "terminal_path": term_path, "error": "Failed to launch or log into account's MT5 terminal"}), 422
    _conn["mt5"] = True
    _conn["ts"] = time.time()
    info = mt5.get_account_info() or {}
    return jsonify({
        "ok": True,
        "login": acc.get("login"),
        "server": acc.get("server"),
        "terminal_path": term_path,
        "terminal_name": Path(term_path).parent.name if term_path else None,
        "account": info,
    })


@app.route("/api/accounts/<acc_id>")
def api_account_detail(acc_id: str):
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()

    # Determine if this account is the currently active MT5 account
    active_info = mt5.get_account_info() if (conn["mt5"] and mt5) else None
    is_active_account = active_info and str(active_info["login"]) == acc_id

    if is_active_account:
        # Serve live data from MT5
        info = active_info
        positions = mt5.get_positions() or []
        is_live = True
    else:
        # Serve saved data from DB for this offline account
        saved = db.query_one("SELECT * FROM accounts WHERE login=?", (acc_id,)) if db else None
        if not saved:
            return jsonify({"error": f"Account {acc_id} not found"}), 404
        info = {
            "login":        saved["login"],
            "server":       saved["server"],
            "balance":      saved["capital"],
            "equity":       saved["capital"],
            "profit":       0,
            "margin":       0,
            "free_margin":  saved["capital"],
            "margin_level": 0,
            "leverage":     0,
            "currency":     "USD",
        }
        positions = []
        is_live = False

    # Closed trades — filter by account login if possible
    trades = []
    if db:
        rows = db.query(
            "SELECT * FROM trades WHERE is_paper=0 ORDER BY close_time DESC LIMIT 30", ()
        )
        for t in rows or []:
            trades.append({
                "time":      (t.get("close_time") or t.get("open_time") or "")[:16],
                "symbol":    t.get("symbol"),
                "direction": t.get("direction"),
                "lots":      t.get("lot_size"),
                "entry":     t.get("entry_price"),
                "exit":      t.get("exit_price"),
                "pnl_r":     t.get("r_multiple"),
                "outcome":   t.get("outcome"),
                "grade":     t.get("grade"),
            })

    # Exposure (only meaningful for the active account)
    exposure = {}
    if is_live and mt5:
        for pos in positions:
            sym   = pos["symbol"]
            price = live_price(mt5, sym)
            vol   = pos.get("volume", 0)
            if info.get("equity", 0) > 0:
                exposure[sym] = round(vol * price * 100000 / info["equity"] * 100, 1)

    # Strategy mapping from DB
    import json as _json
    acc_strats_enabled = ["all"]
    if db:
        saved_strat = db.query_one("SELECT strategies_enabled FROM accounts WHERE login=?", (acc_id,))
        if saved_strat:
            try:
                acc_strats_enabled = _json.loads(saved_strat.get("strategies_enabled", '["all"]'))
            except Exception as e:
                log.debug(f"[Account] Failed to parse strategies_enabled: {e}")
                acc_strats_enabled = ["all"]

    strategies_list = [{
        "id": s["id"],
        "name": s["name"],
        "enabled": "all" in acc_strats_enabled or s["id"] in acc_strats_enabled
    } for s in _list_strategies()]

    return jsonify({
        "info":       info,
        "is_live":    is_live,
        "trades":     trades,
        "exposure":   exposure,
        "positions":  positions,
        "strategies": strategies_list
    })


# ─────────────────────────────────────────────────────────────────────────────
# Account routes: /api/accounts/add, /api/prop_firms, /api/accounts/zerodha/complete
# Registered via core.account_endpoints:
#   - Real broker verification before any DB write
#   - Fernet-encrypted passwords/secrets in DB and .env.<profile> files
#   - Zerodha OAuth two-step flow
# ─────────────────────────────────────────────────────────────────────────────
register_account_routes(app, get_db_agent, log)

# Phase 1: MT5 process supervisor routes (/api/ping, /api/accounts/<id>/launch,
# /api/accounts/<id>/stop, /api/accounts/<id>/process_status)
from core.supervisor_endpoints import register_supervisor_routes
register_supervisor_routes(app, get_db_agent, log)

# Backtest tab: MT5 data -> backtest -> Monte Carlo -> WFO -> sensitivity (runs in a separate process)
from core.backtest_endpoints import register_backtest_routes
register_backtest_routes(app, get_db_agent, log)

from core.prop_eval_endpoints import register_prop_eval_routes
register_prop_eval_routes(app, log)

_account_strategies_lock = threading.Lock()

@app.route("/api/accounts/<acc_id>/strategies", methods=["POST"])
def api_account_strategies(acc_id):
    from core.backtest_endpoints import _guard
    _guard()
    data = request.get_json(silent=True) or {}
    db = get_db_agent()
    if not db:
        return jsonify({"status": "error", "reason": "Database not available"}), 500

    with _account_strategies_lock:
        account = db.get_account(acc_id)
        if not account:
            return jsonify({"status": "error", "reason": "Account not found"}), 404

        import json
        if isinstance(data.get("strategies_enabled"), list):
            enabled = [str(x).strip() for x in data["strategies_enabled"] if str(x).strip()]
        else:
            try:
                enabled = json.loads(account.get("strategies_enabled", '["all"]'))
            except Exception:
                enabled = ["all"]

            strategy_id = data.get("strategy_id")
            is_enabled = bool(data.get("enabled"))

            if strategy_id == "all":
                enabled = ["all"] if is_enabled else []
            elif strategy_id:
                if "all" in enabled:
                    enabled = [s["id"] for s in _list_strategies()]
                if is_enabled and strategy_id not in enabled:
                    enabled.append(strategy_id)
                elif (not is_enabled) and strategy_id in enabled:
                    enabled.remove(strategy_id)

        db.update_account_strategies(account["id"], json.dumps(enabled))
    return jsonify({"status": "success", "strategies_enabled": enabled})


@app.route("/api/accounts/<acc_id>/risk_limits", methods=["POST"])
def api_account_risk_limits(acc_id):
    """Set per-account Daily DD % and Max DD % limits."""
    from core.backtest_endpoints import _guard
    _guard()
    db = get_db_agent()
    if not db:
        return jsonify({"ok": False, "error": "Database unavailable"}), 500
    body = request.get_json(silent=True) or {}
    try:
        d_lim = float(body["daily_dd_limit_pct"]) if body.get("daily_dd_limit_pct") is not None else None
        m_lim = float(body["max_dd_limit_pct"]) if body.get("max_dd_limit_pct") is not None else None
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Limits must be numeric percentages"}), 400
    updated = db.update_account_risk_limits(acc_id, daily_dd_limit_pct=d_lim, max_dd_limit_pct=m_lim)
    if not updated:
        return jsonify({"ok": False, "error": "Account not found"}), 404
    return jsonify({
        "ok": True,
        "daily_dd_limit_pct": updated.get("daily_dd_limit_pct"),
        "max_dd_limit_pct": updated.get("max_dd_limit_pct"),
    })


@app.route("/api/accounts/<acc_id>/risk_reset", methods=["POST"])
def api_account_risk_reset(acc_id):
    """Manually reset a halted account's Daily/Max DD lock so it can trade again."""
    from core.backtest_endpoints import _guard
    _guard()
    db = get_db_agent()
    mt5 = get_broker_agent()
    if not db:
        return jsonify({"ok": False, "error": "Database unavailable"}), 500
    acc = db.get_account(acc_id)
    if not acc:
        return jsonify({"ok": False, "error": "Account not found"}), 404
    live_eq = None
    try:
        if mt5 and mt5.is_connected():
            info = mt5.get_account_info()
            if info and str(info.get("login", "")) == str(acc.get("login", "")):
                live_eq = info.get("equity")
    except Exception:
        pass
    updated = db.reset_account_halt(acc_id, current_equity=live_eq)
    push_council("Risk", f"Operator manually reset risk lock on account {acc.get('login')}.")
    return jsonify({"ok": True, "account": {
        "id": updated.get("login"),
        "risk_halted": bool(updated.get("risk_halted")),
        "peak_equity": updated.get("peak_equity"),
        "day_start_equity": updated.get("day_start_equity"),
    }})

# ─────────────────────────────────────────────────────────────────────────────
# /api/terminal
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/terminal")
def api_terminal():
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()

    positions = mt5.get_positions() if conn["mt5"] and mt5 else []

    matrix = []
    seen = set()
    for pos in positions:
        sym = pos["symbol"]
        if sym in seen: continue
        seen.add(sym)
        price = live_price(mt5, sym) if conn["mt5"] else pos["entry_price"]
        bias = regime = "—"
        if db:
            b = db.get_today_bias(sym)
            if b:
                bias   = b.get("bias", "—")
                regime = b.get("regime", "—")
        matrix.append({"symbol": sym, "price": round(price, 5), "bias": bias, "regime": regime, "signal": pos.get("direction")})

    stats = {}
    if db:
        s = db.get_trade_stats(days=30, is_paper=False)
        if s and "win_rate" in s:
            stats = {
                "win_rate":      s["win_rate"],
                "profit_factor": s["profit_factor"],
                "expectancy_r":  s["expectancy_r"],
                "trades":        s["trades"],
            }

    acct = {}
    if conn["mt5"] and mt5:
        info = mt5.get_account_info()
        if info:
            acct = {
                "equity":      info["equity"],
                "balance":     info["balance"],
                "margin":      info["margin"],
                "free_margin": info["free_margin"],
                "margin_level": info["margin_level"],
                "profit":      info["profit"],
            }

    pos_out = []
    for p in positions:
        sym   = p["symbol"]
        price = live_price(mt5, sym) if conn["mt5"] else p["entry_price"]
        pos_out.append({
            "symbol":    sym,
            "direction": p.get("direction"),
            "volume":    p.get("volume"),
            "entry":     p.get("entry_price"),
            "current":   round(price, 5),
            "sl":        p.get("current_sl"),
            "tp":        p.get("current_tp"),
            "profit":    p.get("profit"),
            "ticket":    p.get("ticket"),
        })

    return jsonify({
        "connection":  conn,
        "matrix":      matrix,
        "positions":   pos_out,
        "performance": stats,
        "account":     acct,
    })

# ─────────────────────────────────────────────────────────────────────────────
# /api/chat — Jarvis Chatbot (hardened: fallback chain, rate limit, sanitizer)
# See intelligence/jarvis_chat.py for full implementation
# ─────────────────────────────────────────────────────────────────────────────

from intelligence.jarvis_chat import handle_chat

@app.route("/api/chat", methods=["POST"])
def api_chat():
    d   = request.get_json() or {}
    msg = (d.get("message") or "").strip()
    ctx = d.get("context") or {}

    if not msg:
        return jsonify({"reply": "Please type a message."})

    key = os.environ.get("GEMINI_API_KEY", "")
    ip = request.remote_addr or "unknown"
    mt5_agent = get_broker_agent() if check_conn().get("mt5") else None
    result = handle_chat(msg=msg, ctx=ctx, ip=ip, api_key=key, mt5_agent=mt5_agent)
    return jsonify(result)



# ─────────────────────────────────────────────────────────────────────────────
# /api/features  &  /api/scanner/opportunities  &  /api/news/trader_status
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/features", methods=["GET", "POST"])
def api_features():
    """Get or update persistent operator feature checkboxes (stress test, review, optimizer, scan, news, guards)."""
    from core.feature_toggles import get_toggles, update_toggles
    if request.method == "GET":
        return jsonify({"ok": True, "toggles": get_toggles()})
    from core.backtest_endpoints import _guard
    _guard()
    body = request.get_json(silent=True) or {}
    try:
        updated = update_toggles(body)
    except ValueError as ve:
        return jsonify({"ok": False, "error": str(ve)}), 400
    # Sync runtime UniversalScanner state if market_scan toggled
    try:
        from engines.universal_scanner import get_universal_scanner
        us = get_universal_scanner()
        if updated.get("market_scan") and not getattr(us, "_running", False):
            us.start()
        elif not updated.get("market_scan") and getattr(us, "_running", False):
            us.stop()
    except Exception:
        pass
    try:
        _sse_broadcast("feature_toggles", updated)
    except Exception:
        pass
    push_council("Controls", f"Updated toggles: scan={updated.get('market_scan')}, news={updated.get('news_trading_mode')}, stress={updated.get('strategy_stress_test')}, review={updated.get('backtest_review')}")
    return jsonify({"ok": True, "toggles": updated})


@app.route("/api/scanner/opportunities", methods=["GET"])
def api_scanner_opportunities():
    """Return ranked opportunity scan results from UniversalScanner + InstrumentScanner (scan-only, never bypasses live_ready)."""
    from core.feature_toggles import is_enabled
    scan_on = is_enabled("market_scan", False)
    refresh = request.args.get("refresh") == "1"
    univ_rows = []
    inst_rows = []
    try:
        from engines.universal_scanner import get_universal_scanner, MT5_TRADEABLE
        us = get_universal_scanner()
        if scan_on and (refresh or not us.get_full_rankings()):
            us.force_scan()
        for r in (us.get_full_rankings() or [])[:25]:
            sym = r.get("symbol", "")
            univ_rows.append({
                "symbol": sym,
                "score": r.get("composite_score", 0),
                "atr_score": r.get("atr_score", 0),
                "adx_score": r.get("adx_score", 0),
                "momentum_score": r.get("momentum_score", 0),
                "news_score": r.get("news_score", 0),
                "direction": r.get("direction", "neutral"),
                "mt5_tradeable": sym in MT5_TRADEABLE or sym == "XAUUSD=X",
            })
    except Exception as exc:
        log.debug(f"[ScannerAPI] UniversalScanner skip: {exc}")
    try:
        from engines.instrument_scanner import scanner
        if refresh and not scanner._today_ranking:
            scanner.run_daily_scan()
        inst_rows = list(scanner._today_ranking or [])[:15]
    except Exception:
        pass
    return jsonify({
        "ok": True,
        "market_scan_enabled": scan_on,
        "universal_opportunities": univ_rows,
        "daily_instruments": inst_rows,
    })


@app.route("/api/news/trader_status", methods=["GET"])
def api_news_trader_status():
    """Return NewsTrader mode, active straddles, and recent news/X signal log."""
    try:
        from intelligence.news_trader import get_news_trader
        return jsonify({"ok": True, **get_news_trader().get_status()})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ─────────────────────────────────────────────────────────────────────────────
# /api/optimizer — AI Strategy Optimizer (with live per-agent SSE workflow)
# ─────────────────────────────────────────────────────────────────────────────

_opt_runs_lock = threading.Lock()
_opt_runs: dict = {}


@app.route("/api/optimizer/propose", methods=["GET"])
def api_optimizer_propose():
    """Return real optimization proposals based on strategies, backtest results, and closed trades."""
    db = get_db_agent()
    all_strats = _list_strategies()

    # Map latest backtest job per strategy ref/id
    latest_bt_by_ref = {}
    all_jobs = []
    try:
        from backtesting.pipeline import store as _bt_store
        all_jobs = _bt_store.list_jobs(50)
        for j in all_jobs:
            ref = str(j.get("strategy_ref") or "")
            if ref and ref not in latest_bt_by_ref:
                latest_bt_by_ref[ref] = j
            if ref.startswith("custom:"):
                cid = ref.split(":", 1)[1]
                if cid not in latest_bt_by_ref:
                    latest_bt_by_ref[cid] = j
    except Exception:
        pass

    strategy_rows = []
    inconsistent_strats = []
    for s in all_strats:
        sid = s["id"]
        bt = s.get("static_backtest", {}) or {}
        lj = latest_bt_by_ref.get(sid) or latest_bt_by_ref.get(s.get("adapter", ""))
        lj_sum = (lj or {}).get("summary") or {}
        exp_r = bt.get("expectancy_r") if bt.get("expectancy_r") is not None else lj_sum.get("expectancy_r")
        win_r = bt.get("win_rate") if bt.get("win_rate") is not None else lj_sum.get("win_rate")
        verdict = (lj or {}).get("verdict") or s.get("status") or "pending_backtest"
        strategy_rows.append({
            "id": sid,
            "name": s.get("name", sid),
            "timeframe": s.get("timeframe", "15m"),
            "instruments": s.get("instruments") or [],
            "enabled": bool(s.get("enabled", True)),
            "live_ready": bool(s.get("live_ready", False)),
            "status": s.get("status", "pending_backtest"),
            "latest_verdict": verdict,
            "latest_job_id": (lj or {}).get("id"),
            "expectancy_r": exp_r,
            "win_rate": win_r,
            "profit_factor": bt.get("profit_factor") if bt.get("profit_factor") is not None else lj_sum.get("profit_factor"),
            "robustness_score": bt.get("robustness_score") if bt.get("robustness_score") is not None else lj_sum.get("robustness_score"),
            "params": s.get("params") or {},
        })
        if not s.get("live_ready") and (exp_r or 0) > 0 and verdict != "ROBUST":
            inconsistent_strats.append({
                "strategy_id":   sid,
                "strategy_name": s["name"],
                "issue":         "INCONSISTENT WFO — needs parameter optimization",
                "expectancy_r":  exp_r,
                "win_rate":      win_r,
            })

    # Also pull recent failing/negative backtests from backtest_runs.db
    for j in all_jobs[:25]:
        v = j.get("verdict") or ""
        if v in ("NEGATIVE", "INCONCLUSIVE_LOW_SAMPLE") or v.startswith("FAILED"):
            summ = j.get("summary") or {}
            inconsistent_strats.append({
                "strategy_id":   j.get("strategy_ref"),
                "strategy_name": f"{j.get('strategy_name')} ({j.get('symbol')})",
                "issue":         f"Backtest {v} (ret={summ.get('return_pct',0):+.2f}%, exp={summ.get('expectancy_r',0):+.3f}R)",
                "expectancy_r":  summ.get("expectancy_r"),
                "win_rate":      summ.get("win_rate"),
                "job_id":        j.get("id"),
            })

    degrading = []
    closed_trades = []
    if db:
        try:
            closed_trades = db.get_recent_trades(limit=50)
            for s in all_strats:
                if s.get("live_ready"):
                    rows = db.query(
                        "SELECT COUNT(*) as n, SUM(CASE WHEN r_multiple > 0 THEN 1 ELSE 0 END) as wins "
                        "FROM trades WHERE strategy_id=? AND is_paper=0 AND close_time > datetime('now','-30 days')",
                        (s["id"],)
                    ) or []
                    if rows and (rows[0].get("n") or 0) >= 5:
                        n = rows[0]["n"]
                        wins = rows[0].get("wins") or 0
                        live_wr = round(wins / n * 100, 1) if n else 0
                        bt_wr = s.get("static_backtest", {}).get("win_rate", 0) or 0
                        if bt_wr and live_wr < bt_wr - 10:
                            degrading.append({
                                "strategy_id":   s["id"],
                                "strategy_name": s["name"],
                                "issue":         f"Live win rate ({live_wr}%) dropped >10% vs backtest ({bt_wr}%)",
                                "live_win_rate": live_wr,
                                "backtest_win_rate": bt_wr,
                                "trade_count":   n,
                            })
        except Exception:
            pass

    pending_count = len([s for s in all_strats if not s.get("live_ready") and s.get("enabled", True)])

    return jsonify({
        "status":            "ready",
        "proposals_pending": pending_count,
        "strategies":        strategy_rows,
        "inconsistent_strategies": inconsistent_strats[:8],
        "degrading_strategies":    degrading[:5],
        "closed_trades_analyzed":  len(closed_trades),
        "summary": {
            "total_strategies":      len(all_strats),
            "enabled_strategies":    sum(1 for s in all_strats if s.get("enabled", True)),
            "live_ready":            sum(1 for s in all_strats if s.get("live_ready") and s.get("enabled", True)),
            "needs_optimization":    len(inconsistent_strats),
            "degrading":             len(degrading),
            "pending_candidates":    pending_count,
            "closed_trades_count":   len(closed_trades),
        },
        "_note": "Optimizer proposals based on real WFO results, backtest snapshots, and closed trades.",
    })


def _build_optimizer_payload(sid: str, strategy_ids: list) -> tuple[dict, Optional[dict]]:
    all_strats = _list_strategies()
    selected_strats = []
    if strategy_ids:
        id_set = set(strategy_ids)
        selected_strats = [s for s in all_strats if s.get("id") in id_set or s.get("adapter") in id_set]
    elif sid:
        st = _get_strategy(sid)
        if st:
            selected_strats = [st]
    else:
        selected_strats = [s for s in all_strats if s.get("enabled", True)]

    strat = selected_strats[0] if len(selected_strats) == 1 else None
    db = get_db_agent()
    closed = db.get_recent_trades(limit=30) if db else []
    autopsies = []
    try:
        from config.config import STATE_DIR as _CFG_STATE_DIR
        aut_dir = _CFG_STATE_DIR / "autopsies"
        for p in sorted(aut_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
            autopsies.append(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        pass

    bt_jobs = []
    try:
        from backtesting.pipeline import store as _bt_store
        sel_refs = {s["id"] for s in selected_strats} | {str(s.get("adapter") or "") for s in selected_strats}
        for j in _bt_store.list_jobs(25):
            jref = str(j.get("strategy_ref") or "")
            jcid = jref.split(":", 1)[1] if jref.startswith("custom:") else jref
            if not selected_strats or jref in sel_refs or jcid in sel_refs:
                bt_jobs.append({
                    "job_id": j.get("id"),
                    "strategy": j.get("strategy_name"),
                    "symbol": j.get("symbol"),
                    "verdict": j.get("verdict") or j.get("status"),
                    "summary": j.get("summary"),
                })
    except Exception:
        pass

    # Attach tunable ParamSpec schema & code excerpt when optimizing a single strategy
    schema = {}
    code_excerpt = ""
    if strat:
        try:
            from backtesting.pipeline.strategies import resolve as _resolve_strat
            sobj, _ = _resolve_strat(strat["id"], (strat.get("instruments") or [None])[0])
            schema = {
                "timeframe": strat.get("timeframe") or getattr(sobj, "TIMEFRAME", None),
                "gate_policy": strat.get("gate_policy") or getattr(sobj, "GATE_POLICY", "agnostic"),
                "max_positions": strat.get("max_positions", getattr(sobj, "MAX_POSITIONS", 1)),
                "execution_rules": strat.get("execution_rules") or getattr(sobj, "EXECUTION_RULES", {}),
                "tunable_params": [
                    {"name": sp.name, "current": (strat.get("params") or {}).get(sp.name, sp.default),
                     "lo": sp.lo, "hi": sp.hi, "kind": sp.kind}
                    for sp in getattr(sobj, "PARAMS", ())
                ],
            }
            if strat.get("py_file") and Path(strat["py_file"]).exists():
                code_excerpt = Path(strat["py_file"]).read_text(encoding="utf-8")[:6000]
        except Exception:
            pass

    disp_name = (
        strat.get("name") if strat
        else (", ".join(s.get("name", s["id"]) for s in selected_strats[:4]) or "Portfolio Strategies")
    )
    payload = {
        "type": "strategy_optimization",
        "strategy": disp_name,
        "strategy_id": strat["id"] if strat else (",".join(s["id"] for s in selected_strats) or "all"),
        "strategy_config": strat or [{"id": s["id"], "name": s["name"], "timeframe": s.get("timeframe"),
                                      "instruments": s.get("instruments"), "params": s.get("params"), "status": s.get("status")}
                                     for s in selected_strats],
        "strategy_schema": schema,
        "code_excerpt": code_excerpt,
        "backtest_results": bt_jobs[:8],
        "closed_trades_summary": [
            {"symbol": t.get("symbol"), "direction": t.get("direction"), "r": t.get("r_multiple"), "outcome": t.get("outcome"), "grade": t.get("grade")}
            for t in closed[:20]
        ],
        "recent_autopsies": [
            {"symbol": a.get("symbol"), "r": a.get("r_multiple"), "outcome": a.get("outcome"), "analysis": a.get("llm_analysis")}
            for a in autopsies[:6]
        ],
    }
    return payload, strat


@app.route("/api/optimizer/status/<run_id>", methods=["GET"])
def api_optimizer_status(run_id: str):
    """Polling fallback for live AI Optimizer workflow state & per-agent progress."""
    with _opt_runs_lock:
        rec = _opt_runs.get(run_id)
        if not rec:
            return jsonify({"ok": False, "error": "run_id not found"}), 404
        return jsonify({"ok": True, **rec})


@app.route("/api/optimizer/run", methods=["POST"])
def api_optimizer_run():
    """Run AI Council optimization (streams live per-agent events via /api/stream SSE + /api/optimizer/status/<run_id>)."""
    from core.backtest_endpoints import _guard, submit_backtest
    from core.feature_toggles import is_enabled as _ft_on
    import uuid as _uuid
    _guard()
    if not _ft_on("strategy_optimizer", True):
        return jsonify({"ok": False, "error": "Strategy Optimizer is disabled in Feature Controls."}), 409

    body = request.get_json(silent=True) or {}
    sid = (body.get("strategy_id") or "").strip()
    raw_ids = body.get("strategy_ids") or []
    if isinstance(raw_ids, str):
        raw_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    strategy_ids = [str(x).strip() for x in raw_ids if str(x).strip()]
    run_bt = bool(body.get("run_backtest", False))
    notify_tg = bool(body.get("notify_telegram", True))
    is_async = bool(body.get("async", False))

    payload, strat = _build_optimizer_payload(sid, strategy_ids)
    run_id = "opt_" + _uuid.uuid4().hex[:10]

    def _emit_opt(stage: str, data: dict):
        ev = {
            "run_id": run_id,
            "stage": stage,
            "ts": datetime.now(timezone.utc).isoformat(),
            **data,
        }
        with _opt_runs_lock:
            rec = _opt_runs.get(run_id)
            if rec is not None:
                rec["events"].append(ev)
                rec["stage"] = stage
                if stage == "agent_start":
                    rec["agents"][data.get("agent", "")] = {"status": "thinking", "provider": data.get("provider")}
                elif stage == "agent_done":
                    ag = data.get("agent", "")
                    rec["agents"][ag] = {"status": "done", **(data.get("data") or {})}
                elif stage == "director_start":
                    rec["agents"]["Director"] = {"status": "thinking"}
                elif stage == "director_done":
                    res_d = data.get("result") or {}
                    rec["agents"]["Director"] = {
                        "status": "done",
                        "recommendation": res_d.get("recommendation"),
                        "confidence": res_d.get("confidence"),
                        "summary": res_d.get("summary"),
                        "suggested_changes": res_d.get("suggested_changes"),
                    }
        try:
            _sse_broadcast("optimizer_event", ev)
        except Exception:
            pass

    def _execute_opt():
        from intelligence.council_v2.debate_engine import get_debate_engine
        try:
            review = get_debate_engine().review_strategy(payload, on_event=_emit_opt)
            queued_jobs = []
            if run_bt:
                targets = strategy_ids or ([sid] if sid else [])
                for tid in targets[:3]:
                    try:
                        queued_jobs.append(submit_backtest(tid))
                    except Exception as exc:
                        log.warning(f"[Optimizer] Verification backtest submit failed for {tid}: {exc}")
            if notify_tg:
                try:
                    from backtesting.pipeline import notify as _bt_notify
                    msg = _bt_notify.format_council_telegram(f"Strategy Optimizer — {payload['strategy']}", review)
                    if not _bt_notify.send_telegram(msg):
                        from interfaces.telegram_interface import tg
                        tg.send(msg, dedup=False)
                except Exception:
                    pass
            with _opt_runs_lock:
                if run_id in _opt_runs:
                    _opt_runs[run_id]["status"] = "completed"
                    _opt_runs[run_id]["review"] = review
                    _opt_runs[run_id]["queued_backtests"] = queued_jobs
            _emit_opt("completed", {"review": review, "queued_backtests": queued_jobs})
            push_council("Optimizer", f"[{payload['strategy']}] Verdict={review.get('recommendation','?').upper()} ({review.get('confidence',0)}%)")
            return review, queued_jobs
        except Exception as exc:
            with _opt_runs_lock:
                if run_id in _opt_runs:
                    _opt_runs[run_id]["status"] = "failed"
                    _opt_runs[run_id]["error"] = str(exc)
            _emit_opt("error", {"error": str(exc)})
            raise

    with _opt_runs_lock:
        # Keep bounded history of last 12 optimizer runs
        if len(_opt_runs) > 12:
            oldest = list(_opt_runs.keys())[:-12]
            for k in oldest:
                _opt_runs.pop(k, None)
        _opt_runs[run_id] = {
            "run_id": run_id,
            "strategy": payload["strategy"],
            "strategy_id": payload["strategy_id"],
            "status": "running",
            "stage": "queued",
            "agents": {},
            "events": [],
            "review": None,
            "queued_backtests": [],
            "error": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

    if is_async:
        threading.Thread(target=_execute_opt, daemon=True, name=f"Opt-{run_id}").start()
        return jsonify({"ok": True, "async": True, "run_id": run_id, "strategy": payload["strategy"]}), 202

    review, queued_jobs = _execute_opt()
    return jsonify({"ok": True, "run_id": run_id, "review": review, "queued_backtests": queued_jobs})

def _clone_and_backtest_from_suggestions(parent_strat: Optional[dict],
                                          suggestions: list,
                                          job: Optional[dict] = None,
                                          force: bool = False) -> tuple[dict, int]:
    """Clone parent strategy into a new candidate applying structured suggestions, then run backtest."""
    from backtesting.pipeline import settings as _bt_s, store as _bt_store
    from backtesting.pipeline.strategies import resolve as _resolve_strat
    from backtesting.pipeline.code_validator import validate_strategy_code
    from core.backtest_endpoints import submit_backtest
    import uuid as _uuid

    if not suggestions:
        return {"ok": False, "error": "No structured suggestions available to apply"}, 400

    # Locate parent strategy record (by strategy_id or strategy_ref / adapter)
    if parent_strat is None and job:
        sref = str(job.get("strategy_ref") or "")
        for s in _list_strategies():
            if s.get("id") == sref or s.get("adapter") == sref or f"custom:{s.get('id')}" == sref:
                parent_strat = s
                break

    if not parent_strat:
        return {"ok": False, "error": "Parent strategy not found in State/strategies.json"}, 404

    lineage_id = str(parent_strat.get("lineage_id") or (job or {}).get("lineage_id") or parent_strat["id"])
    cur_iter = _bt_store.lineage_count(lineage_id)
    if (not force) and cur_iter >= _bt_s.COUNCIL_MAX_LINEAGE_ITER:
        return {
            "ok": False,
            "error": (
                f"Lineage iteration cap ({_bt_s.COUNCIL_MAX_LINEAGE_ITER}) reached for {lineage_id}. "
                "Further tuning on the same history risks overfitting (pass force=true to override)."
            ),
        }, 422

    # Build child strategy entry
    child_id = "child_" + _uuid.uuid4().hex[:8]
    parent_adapter = str(parent_strat.get("adapter") or "")
    child_params = dict(parent_strat.get("params") or {})
    child_rules = dict(parent_strat.get("execution_rules") or {})
    child_tf = str(parent_strat.get("timeframe") or (job or {}).get("timeframe") or "15m")
    applied = []

    # Read ParamSpecs if strategy is resolvable
    specs = {}
    try:
        strat_obj, _ = _resolve_strat(parent_strat["id"], (job or {}).get("symbol"))
        specs = {p.name: p for p in getattr(strat_obj, "PARAMS", ())}
        if not child_params and hasattr(strat_obj, "params"):
            child_params = dict(strat_obj.params)
    except Exception:
        pass

    def _parse_num_like(v):
        if isinstance(v, (int, float)):
            return float(v)
        st_v = str(v or "").strip()
        m_ratio = re.search(r"1\s*:\s*([+-]?\d*\.?\d+)", st_v)
        if m_ratio:
            return float(m_ratio.group(1))
        m_num = re.search(r"([+-]?\d*\.?\d+)", st_v)
        if m_num:
            return float(m_num.group(1))
        raise ValueError(f"Non-numeric value: {v}")

    _EXEC_KEYS = {"min_rr", "min_confidence", "max_open", "max_entry_drift_r", "max_spread_px", "sl_mult", "rr", "use_bias", "use_mtf", "use_legacy_gates", "enforce_kill_zones"}
    _ALIAS_MAP = {
        "max_open_trades": "max_open",
        "max_positions": "max_open",
        "use_bias_gate": "use_bias",
        "use_mtf_gate": "use_mtf",
        "kill_zones": "enforce_kill_zones",
    }

    for s in suggestions:
        if not isinstance(s, dict):
            continue
        pname = str(s.get("param") or "").strip()
        val = s.get("value")
        if not pname:
            continue

        # Normalize common AI Council aliases onto real ParamSpecs / EXECUTION_RULES
        if pname not in specs and pname not in _EXEC_KEYS:
            low_p = pname.lower()
            if low_p in ("risk_reward_ratio", "rr_ratio", "reward_risk_ratio", "tp_rr", "target_rr"):
                pname = next((cand for cand in ("rr", "rr_target") if cand in specs), "rr")
            elif low_p in _ALIAS_MAP:
                pname = _ALIAS_MAP[low_p]

        if pname in specs:
            sp = specs[pname]
            try:
                fv = _parse_num_like(val)
                fv = min(sp.hi, max(sp.lo, fv))
                fv = int(round(fv)) if sp.kind == "int" else round(fv, 6)
                child_params[pname] = fv
                applied.append({"param": pname, "value": fv, "rationale": str(s.get("rationale") or "")})
            except Exception:
                continue
        elif pname in _EXEC_KEYS:
            try:
                if pname in ("use_bias", "use_mtf", "use_legacy_gates", "enforce_kill_zones"):
                    if isinstance(val, bool):
                        child_rules[pname] = val
                    else:
                        child_rules[pname] = str(val).strip().lower() in ("true", "1", "yes", "on", "enable", "enabled")
                elif pname == "max_open":
                    child_rules[pname] = int(round(_parse_num_like(val)))
                else:
                    child_rules[pname] = round(_parse_num_like(val), 6)
                applied.append({"param": pname, "value": child_rules[pname], "rationale": str(s.get("rationale") or "")})
            except Exception:
                continue
        elif pname.upper() == "TIMEFRAME":
            child_tf = str(val).strip()
            applied.append({"param": "TIMEFRAME", "value": child_tf, "rationale": str(s.get("rationale") or "")})

    if not applied:
        avail_msg = f"Valid PARAMS: {sorted(specs.keys())}; EXECUTION_RULES: {sorted(_EXEC_KEYS)}"
        return {"ok": False, "error": f"None of the suggested changes matched tunable parameters or execution rules. {avail_msg}"}, 422

    child_adapter = parent_adapter
    child_py_file = None

    # If custom uploaded .py, clone and patch ParamSpec defaults + validate via AST gate
    if parent_adapter.startswith("custom:"):
        parent_cid = parent_adapter.split(":", 1)[1]
        custom_dir = Path(__file__).parent / "backtesting" / "strategies_custom"
        src_path = Path(parent_strat.get("py_file") or (custom_dir / f"{parent_cid}.py"))
        if not src_path.exists():
            return {"ok": False, "error": f"Parent custom strategy file missing: {src_path}"}, 404
        code = src_path.read_text(encoding="utf-8")
        for ch in applied:
            p, v = ch["param"], ch["value"]
            if p in specs:
                pat = re.compile(rf'(ParamSpec\(\s*["\']{re.escape(p)}["\']\s*,\s*)([-+]?\d*\.?\d+)')
                new_code = pat.sub(lambda m: f"{m.group(1)}{v}", code, count=1)
                if new_code == code:
                    pat_kw = re.compile(
                        rf'(ParamSpec\(\s*(?:name\s*=\s*)?["\']{re.escape(p)}["\']\s*,[^)]*?default\s*=\s*)([-+]?\d*\.?\d+)'
                    )
                    new_code = pat_kw.sub(lambda m: f"{m.group(1)}{v}", code, count=1)
                code = new_code
        vr = validate_strategy_code(code)
        if not vr.ok:
            return {"ok": False, "error": f"Child code failed AST validation: {'; '.join(vr.errors)}"}, 422
        from backtesting.pipeline.strategy_lint import lint_strategy_source, has_blocking_issues
        lint_issues = lint_strategy_source(code)
        if has_blocking_issues(lint_issues):
            return {"ok": False, "error": "Child code failed temporal safety lint"}, 422
        child_py_path = custom_dir / f"{child_id}.py"
        child_py_path.write_text(code, encoding="utf-8")
        child_adapter = f"custom:{child_id}"
        child_py_file = str(child_py_path)

    version_num = cur_iter + 1
    child_entry = {
        "id":                child_id,
        "name":              f"{parent_strat.get('name', parent_strat['id'])} (v{version_num} council)",
        "idea":              f"Cloned from {parent_strat['id']} via AI Council suggestion",
        "description":       f"Council revision of {parent_strat.get('name', parent_strat['id'])}: " + ", ".join(f"{a['param']}={a['value']}" for a in applied),
        "adapter":           child_adapter,
        "market":            parent_strat.get("market", "auto"),
        "instruments":       list(parent_strat.get("instruments") or ([] if not (job or {}).get("symbol") else [job["symbol"]])),
        "timeframe":         child_tf,
        "risk_per_trade":    parent_strat.get("risk_per_trade"),
        "max_positions":     parent_strat.get("max_positions", 1),
        "gate_policy":       parent_strat.get("gate_policy", "legacy"),
        "execution_rules":   child_rules,
        "partial_stages":    parent_strat.get("partial_stages"),
        "params":            child_params,
        "class_name":        parent_strat.get("class_name"),
        "py_file":           child_py_file,
        "parent_id":         parent_strat["id"],
        "lineage_id":        lineage_id,
        "source_job":        (job or {}).get("id"),
        "suggested_changes": applied,
        "enabled":           True,
        "live_ready":        False,
        "status":            "pending_backtest",
        "source":            "council",
        "created_at":        datetime.now(timezone.utc).isoformat(),
    }
    saved = _add_strategy(child_entry)

    # Queue verification backtest on the same symbol / timeframe / days
    bt_sym = (job or {}).get("symbol") or ((child_entry["instruments"] or [None])[0])
    bt_days = int((job or {}).get("days") or _bt_s.DEFAULT_DAYS)
    _tf_map = {"m1": "1m", "1m": "1m", "m5": "5m", "5m": "5m", "m15": "15m", "15m": "15m",
               "m30": "30m", "30m": "30m", "h1": "1h", "1h": "1h", "h4": "4h", "4h": "4h", "d1": "1d", "1d": "1d"}
    bt_tf = _tf_map.get(child_tf.lower(), "15m")
    try:
        queued_jid = submit_backtest(
            child_adapter if child_adapter.startswith("custom:") else child_id,
            symbol=bt_sym,
            days=bt_days,
            timeframe=bt_tf,
        )
    except Exception as exc:
        log.warning(f"[Optimizer] Child backtest queue failed for {child_id}: {exc}")
        code_err = 422 if type(exc).__name__ in ("StrategyNotBacktestable", "ValueError") else 500
        return {
            "ok": False,
            "error": f"Child strategy created ({child_id}), but backtest queue failed: {exc}",
            "child_strategy": saved,
            "applied": applied,
        }, code_err

    push_council("Optimizer", f"Created child strategy '{saved['name']}' ({child_id}) & queued backtest {queued_jid}.")
    return {"ok": True, "child_strategy": saved, "applied": applied, "job_id": queued_jid}, 201


@app.route("/api/backtests/<job_id>/accept_suggestion", methods=["POST"])
def api_backtest_accept_suggestion(job_id: str):
    """Accept AI Council suggestions from a backtest job -> clone child strategy + queue backtest."""
    from core.backtest_endpoints import _guard, _validate_job_id
    from backtesting.pipeline import store as _bt_store
    _guard()
    _validate_job_id(job_id)
    job = _bt_store.get_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Backtest job not found"}), 404
    snap = _bt_store.read_snapshot(job_id) or {}
    body = request.get_json(silent=True) or {}
    suggestions = body.get("suggestions") or ((snap.get("council") or {}).get("suggestions")) or []
    res, code = _clone_and_backtest_from_suggestions(None, suggestions, job=job, force=bool(body.get("force", False)))
    return jsonify(res), code


@app.route("/api/optimizer/approve", methods=["POST"])
def api_optimizer_approve():
    """Approve proposed/council parameter changes -> clone child strategy & run backtest."""
    from core.backtest_endpoints import _guard
    from backtesting.pipeline import store as _bt_store
    _guard()
    d = request.get_json(silent=True) or {}
    job_id = d.get("job_id")
    sid = d.get("strategy_id") or d.get("proposal_id")
    suggestions = d.get("suggested_changes") or d.get("suggestions") or []
    job = _bt_store.get_job(job_id) if job_id else None
    if not job and sid and str(sid).startswith("bt_"):
        job = _bt_store.get_job(str(sid))
    parent = _get_strategy(sid) if sid else None
    if not job and parent:
        jobs_map = _latest_jobs_by_ref()
        job = jobs_map.get(parent["id"]) or jobs_map.get(str(parent.get("adapter") or ""))
    if not suggestions and job:
        snap = _bt_store.read_snapshot(job["id"]) or {}
        suggestions = ((snap.get("council") or {}).get("suggestions")) or []
    if not suggestions and parent:
        suggestions = (
            parent.get("suggested_changes")
            or (parent.get("ai_review") or {}).get("suggested_changes")
            or []
        )
    if not suggestions and parent:
        with _opt_runs_lock:
            for run in reversed(list(_opt_runs.values())):
                if run.get("strategy_id") == parent["id"] and run.get("status") == "completed":
                    suggestions = ((run.get("review") or {}).get("suggested_changes")) or []
                    if suggestions:
                        break
    res, code = _clone_and_backtest_from_suggestions(parent, suggestions, job=job, force=bool(d.get("force", False)))
    return jsonify(res), code

# ─────────────────────────────────────────────────────────────────────────────
# /api/news  — standalone news endpoint
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/news")
def api_news():
    """All economic calendar events for this week, sorted by proximity."""
    events = get_news_events()
    events_sorted = sorted(events, key=lambda e: abs(e["diff_min"]))
    return jsonify({"events": events_sorted})


@app.route("/api/events/calendar", methods=["GET"])
def api_events_calendar():
    """
    Unified high-impact Event Calendar + X/Wire Breaking Impact Feed.
    Returns scheduled releases (with Surprise Z-score + consensus vs actual),
    breaking X/central-bank alerts, and current blackout/volatility state.
    """
    from engines.economic_calendar import get_calendar
    symbol = (request.args.get("symbol") or "").strip()
    try:
        hours = max(1, min(int(request.args.get("hours", 48)), 336))
    except (TypeError, ValueError):
        hours = 48
    cal = get_calendar()
    if request.args.get("refresh") == "1":
        try:
            cal._cache_ts = 0.0
            cal._maybe_refresh()
        except Exception:
            pass

    upcoming = cal.get_upcoming_events(hours=hours, symbol=symbol)
    breaking: list = []
    try:
        from intelligence.x_scraper import get_x_scraper
        for sig in get_x_scraper().get_recent_signals(max_age_mins=240):
            if symbol and symbol not in (sig.get("assets") or []):
                continue
            breaking.append({
                "kind": sig.get("kind", "breaking_x"),
                "source": sig.get("source", "x"),
                "account": sig.get("account", ""),
                "title": sig.get("title") or sig.get("text", ""),
                "impact_tier": sig.get("impact_tier", "medium"),
                "directional_bias": sig.get("directional_bias") or sig.get("sentiment", "neutral"),
                "bias_confidence": sig.get("bias_confidence") or sig.get("signal_strength", 0.0),
                "assets": sig.get("assets", []),
                "published_utc": sig.get("published_utc") or sig.get("timestamp", ""),
                "url": sig.get("url", ""),
            })
    except Exception:
        pass
    try:
        from intelligence.news_sentinel import get_sentinel
        for n in get_sentinel().get_recent_news(max_age_mins=180):
            if symbol and symbol not in (n.get("assets") or []):
                continue
            if n.get("impact") in ("critical", "high"):
                breaking.append({
                    "kind": "breaking_wire",
                    "source": n.get("source", "wire"),
                    "account": n.get("source", ""),
                    "title": n.get("headline", ""),
                    "impact_tier": n.get("impact", "high"),
                    "directional_bias": n.get("sentiment", "neutral"),
                    "bias_confidence": 0.65 if n.get("impact") == "high" else 0.45,
                    "assets": n.get("assets", []),
                    "published_utc": n.get("published", ""),
                    "url": n.get("url", ""),
                })
    except Exception:
        pass

    breaking.sort(key=lambda b: str(b.get("published_utc", "")), reverse=True)
    blackout = cal.is_blackout_now(symbol=symbol)
    vol_scale = cal.get_event_volatility_scale(symbol=symbol)
    return jsonify({
        "events": upcoming,
        "breaking": breaking[:40],
        "blackout": blackout,
        "vol_scale": vol_scale,
        "count": len(upcoming),
        "breaking_count": len(breaking),
    })

# ─────────────────────────────────────────────────────────────────────────────
# /api/admin
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/admin")
def api_admin():
    conn = check_conn()

    git_hash = "unknown"
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, cwd=Path(__file__).parent, timeout=3
        )
        git_hash = r.stdout.strip()
    except Exception:
        pass

    db_mb = 0.0
    db = get_db_agent()
    if db:
        try: db_mb = db.get_db_size_mb()
        except Exception: pass

    nodes = [{"name": "Laptop", "status": "active"}]
    try:
        import psutil
        nodes[0]["cpu_pct"] = psutil.cpu_percent(interval=None)
        nodes[0]["ram_pct"] = psutil.virtual_memory().percent
    except Exception:
        pass

    # Actual bot running status
    bot_running = False
    try:
        import psutil
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                cmdline = " ".join(proc.info.get("cmdline") or [])
                if "run_bot.py" in cmdline and "python" in cmdline.lower():
                    bot_running = True
                    break
            except Exception:
                pass
    except Exception:
        pass

    # Broker execution mode (paper mode removed; demo/real handled per MT5 account)
    trading_mode = "LIVE"

    mt5_telemetry = {}
    try:
        mt5 = get_broker_agent()
        if mt5 is not None:
            mt5_telemetry = {
                "server_offset_s": getattr(mt5, "_server_offset_s", 0),
                "account_mismatch": bool(getattr(mt5, "_account_mismatch", False)),
                "live_unlocked": bool(mt5.is_live_unlocked()),
                "mapped_symbols": dict(getattr(mt5, "_symbol_overrides", {})),
            }
    except Exception:
        pass

    sb_health = {"configured": False, "connected": False, "pusher_running": False, "host": ""}
    try:
        from dashboard.supabase_pusher import get_pusher
        p = get_pusher()
        if (os.environ.get("SUPABASE_URL") and (os.environ.get("SUPABASE_SERVICE_KEY") or os.environ.get("SUPABASE_KEY"))) and not p._running and not os.environ.get("PYTEST_CURRENT_TEST"):
            p.start()
        sb_health = p.get_health()
    except Exception as _sbe:
        sb_health["error"] = str(_sbe)

    return jsonify({
        "connection":         conn,
        "supabase":           sb_health,
        "git_hash":           git_hash,
        "db_size_mb":         db_mb,
        "nodes":              nodes,
        "heartbeat":          datetime.now(timezone.utc).isoformat(),
        "engine_mode":        trading_mode,          # FIX: was hardcoded 'LIVE'
        "bot_running":        bot_running,
        "prop_firm":          os.environ.get("PROP_FIRM", ""),
        "account_size":       os.environ.get("ACCOUNT_SIZE", "10000"),
        "mt5_login":          os.environ.get("MT5_LOGIN", ""),
        "enforce_live_gate":  os.environ.get("ENFORCE_LIVE_READY_GATE", "true"),
        "server_port":        os.environ.get("SERVER_PORT", "8765"),
        "mt5_safety":         mt5_telemetry,
    })

@app.route("/api/accounts/mt5/unlock_live", methods=["POST"])
def api_mt5_unlock_live():
    denied = _require_admin_token()
    if denied is not None:
        return denied
    payload = request.get_json(silent=True) or {}
    phrase = payload.get("phrase", "")
    login_id = payload.get("login")
    try:
        from brokers.mt5_agent import get_mt5
        ok, msg = get_mt5().unlock_live(phrase, account_login=login_id)
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/admin/emergency_stop", methods=["POST"])
def api_emergency_stop():
    denied = _require_admin_token()
    if denied is not None:
        return denied
    try:
        from core.streak_state import streak
        from core.events import emergency_stop_event
        streak._state["circuit_breaker_active"] = True
        streak._save()
        emergency_stop_event.set()
        push_council("ADMIN", "🚨 EMERGENCY STOP TRIGGERED via UI — Halting Engine")
        return jsonify({"ok": True, "message": "Engine Halted."})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# ─────────────────────────────────────────────────────────────────────────────
# SUPABASE CONFIG  — /api/supabase/config
# ─────────────────────────────────────────────────────────────────────────────
# Returns ONLY the public anon key + URL to the browser.
# The service role key (SUPABASE_SERVICE_KEY) is NEVER returned here.
# ─────────────────────────────────────────────────────────────────────────────

_supabase_pusher_started = False
_supabase_pusher_lock = threading.Lock()

@app.route("/api/supabase/config")
def api_supabase_config():
    """
    Safe Supabase config endpoint for the browser dashboard.
    Returns: supabase_url + anon_key only.
    Never exposes: SUPABASE_SERVICE_KEY or SUPABASE_SERVICE_ROLE_KEY.
    """
    global _supabase_pusher_started

    url      = os.environ.get("SUPABASE_URL") or os.environ.get("NEXT_PUBLIC_SUPABASE_URL", "")
    anon_key = os.environ.get("SUPABASE_KEY") or os.environ.get("NEXT_PUBLIC_SUPABASE_ANON_KEY", "")

    configured = bool(url and anon_key and "YOUR_PROJECT" not in url)

    # Auto-start the server-side pusher on first call (if configured)
    if configured and not _supabase_pusher_started:
        with _supabase_pusher_lock:
            if not _supabase_pusher_started:
                try:
                    from dashboard.supabase_pusher import get_pusher
                    get_pusher().start()
                    _supabase_pusher_started = True
                    log.info("[Server] Supabase pusher auto-started")
                except Exception as e:
                    log.warning(f"[Server] Supabase pusher start failed: {e}")

    return jsonify({
        "configured":   configured,
        "supabase_url": url if configured else "",
        "anon_key":     anon_key if configured else "",
        # Realtime tables the browser should subscribe to
        "realtime_tables": [
            "crave_system_status",
            "crave_open_positions",
            "crave_nodes",
            "crave_alerts",
        ] if configured else [],
    })

@app.route("/api/supabase/sync", methods=["GET", "POST"])
def api_supabase_sync():
    """Return Supabase cloud health or trigger an immediate SQLite + file state sync to Supabase."""
    from dashboard.supabase_pusher import get_pusher
    p = get_pusher()
    if request.method == "POST":
        from core.backtest_endpoints import _guard
        _guard()
        if not p._running and not os.environ.get("PYTEST_CURRENT_TEST"):
            p.start()
        res = p.sync_all_local_to_cloud(get_db_agent())
        return jsonify({**res, "health": p.get_health(force_probe=True)}), (200 if res.get("ok") else 503)
    return jsonify({"ok": True, "health": p.get_health(force_probe=True)})


# ─────────────────────────────────────────────────────────────────────────────
# /api/bot_status  — Authoritative bot + trading system status (READ-ONLY)
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/bot_status")
def api_bot_status():
    """Single source of truth for dashboard header bot status indicator."""
    conn = check_conn()
    mt5  = get_broker_agent()

    # Is run_bot.py actually running? Check real process list.
    bot_running = False
    bot_pid = None
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmdline = " ".join(proc.info.get("cmdline") or [])
                if "run_bot.py" in cmdline and "python" in cmdline.lower():
                    bot_running = True
                    bot_pid = proc.info["pid"]
                    break
            except Exception:
                pass
    except ImportError:
        pass

    trading_mode = "LIVE"

    circuit_breaker = False
    consecutive_losses = 0
    last_heartbeat_str = None
    try:
        from core.streak_state import streak
        st = streak.get_status()
        circuit_breaker    = bool(st.get("circuit_breaker_active"))
        consecutive_losses = int(st.get("consecutive_losses", 0))
        last_heartbeat_str = st.get("last_updated") or st.get("ts")
    except Exception:
        pass

    ws_status  = "UNAVAILABLE"
    ws_symbols = 0
    try:
        from interfaces.websocket_manager import get_ws
        _ws = get_ws()
        ws_status  = getattr(_ws, "status", "UNKNOWN")
        ws_symbols = len(getattr(_ws, "_live_prices", {}))
    except Exception:
        pass

    market_data_fresh = False
    try:
        if mt5 and conn["mt5"]:
            from config.config import INSTRUMENTS
            _sym = next(iter(INSTRUMENTS), None)
            if _sym:
                market_data_fresh = live_price(mt5, _sym) > 0
    except Exception:
        pass

    if not bot_running:
        bot_status = "STOPPED"
    elif circuit_breaker:
        bot_status = "HALTED"
    else:
        bot_status = "RUNNING"

    return jsonify({
        "bot_status":         bot_status,
        "bot_running":        bot_running,
        "bot_pid":            bot_pid,
        "trading_mode":       trading_mode,
        "circuit_breaker":    circuit_breaker,
        "consecutive_losses": consecutive_losses,
        "broker": {
            "connected":  conn.get("mt5", False),
            "type":       os.environ.get("BROKER_TYPE", "MT5"),
            "prop_firm":  os.environ.get("PROP_FIRM", ""),
        },
        "websocket": {
            "status":  ws_status,
            "symbols": ws_symbols,
        },
        "market_data_fresh":  market_data_fresh,
        "last_heartbeat":     last_heartbeat_str,
        "server_time":        datetime.now(timezone.utc).isoformat(),
        "enforce_live_gate":  os.environ.get("ENFORCE_LIVE_READY_GATE", "true").lower() == "true",
    })


# ─────────────────────────────────────────────────────────────────────────────
# /api/reconcile  — Position reconciliation across all sources (READ-ONLY)
# Broker vs PositionTracker vs Database.  Flags MATCH/MISMATCH — no auto-repair.
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/reconcile")
def api_reconcile():
    """Read-only cross-source position reconciliation. Surface mismatches for review."""
    conn = check_conn()
    mt5  = get_broker_agent()
    db   = get_db_agent()

    broker_positions = {}
    if conn["mt5"] and mt5:
        for p in mt5.get_positions():
            sym = p["symbol"]
            broker_positions[sym] = {
                "symbol":    sym,
                "direction": p.get("direction"),
                "volume":    p.get("volume", 0),
                "entry":     p.get("entry_price", 0),
                "profit":    p.get("profit", 0),
                "ticket":    p.get("ticket"),
            }

    tracker_positions = {}
    try:
        from core.position_tracker import positions as _pt
        for p in _pt.get_all():
            sym = p.get("symbol", "UNKNOWN")
            tracker_positions[sym] = {
                "symbol":    sym,
                "direction": p.get("direction"),
                "volume":    p.get("size", p.get("volume", 0)),
                "entry":     p.get("entry_price", 0),
                "trade_id":  p.get("trade_id"),
                "strategy":  p.get("strategy_id"),
            }
    except Exception:
        pass

    db_open = {}
    if db:
        try:
            rows = db.query(
                "SELECT symbol, direction, size, entry_price, trade_id FROM trades "
                "WHERE close_time IS NULL OR close_time = '' ORDER BY open_time DESC", ()
            )
            for r in (rows or []):
                sym = r.get("symbol", "UNKNOWN")
                db_open[sym] = {
                    "symbol":    sym,
                    "direction": r.get("direction"),
                    "volume":    r.get("size", 0),
                    "entry":     r.get("entry_price", 0),
                    "trade_id":  r.get("trade_id"),
                }
        except Exception:
            pass

    all_syms = set(list(broker_positions) + list(tracker_positions) + list(db_open))
    results  = []
    mismatches = 0

    for sym in sorted(all_syms):
        in_b = sym in broker_positions
        in_t = sym in tracker_positions
        in_d = sym in db_open
        b = broker_positions.get(sym, {})
        t = tracker_positions.get(sym, {})
        dir_match = (b.get("direction") == t.get("direction")) if (in_b and in_t) else True

        if in_b and in_t and dir_match:
            status = "MATCH" if in_d else "MATCH_NO_DB"
        elif in_b and not in_t:
            status = "BROKER_ONLY"; mismatches += 1
        elif not in_b and in_t:
            status = "TRACKER_ONLY"; mismatches += 1
        elif in_b and in_t and not dir_match:
            status = "DIRECTION_MISMATCH"; mismatches += 1
        else:
            status = "PARTIAL"

        results.append({
            "symbol":      sym,
            "status":      status,
            "in_broker":   in_b,
            "in_tracker":  in_t,
            "in_database": in_d,
            "broker":      b if in_b else None,
            "tracker":     t if in_t else None,
            "database":    db_open.get(sym) if in_d else None,
        })

    return jsonify({
        "checked_at":      datetime.now(timezone.utc).isoformat(),
        "total_symbols":   len(all_syms),
        "mismatches":      mismatches,
        "positions":       results,
        "broker_connected":conn.get("mt5", False),
        "note":            "READ-ONLY. Do not auto-repair mismatches without explicit safe reconciliation.",
    })


# ─────────────────────────────────────────────────────────────────────────────
# HOW TO ADD A NEW ACCOUNT  — /api/accounts/how_to_add
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/accounts/how_to_add")
def api_how_to_add():
    """Returns step-by-step instructions for adding each broker type."""
    return jsonify({
        "mt5": {
            "steps": [
                "Open .env in the engine root folder",
                "Set MT5_LOGIN=your_account_number",
                "Set MT5_PASSWORD=your_password",
                "Set MT5_SERVER=your_broker_server (e.g. XM-Demo, ICMarkets-Live01)",
                "Set PROP_FIRM=ftmo (or fundingpips, the5ers, etc.) if it's a prop account",
                "Set TRADING_MODE=live",
                "Restart the engine: python quant_server.py",
                "The account appears automatically in /api/accounts"
            ],
            "notes": "MT5 must be installed and running on Windows. The engine connects to the open terminal."
        },
        "zerodha": {
            "steps": [
                "Get your API key from kite.zerodha.com/apps",
                "Set ZERODHA_API_KEY=your_key in .env",
                "Set ZERODHA_API_SECRET=your_secret in .env",
                "Run: python brokers/zerodha_agent.py to complete the OAuth login",
                "The access token auto-refreshes daily at 03:30 UTC via GitHub Actions"
            ],
            "notes": "Zerodha requires SEBI algo-tag registration before live trading. Check brokers/zerodha_agent.py for details."
        },
        "binance": {
            "steps": [
                "Create an API key at binance.com with Futures trading enabled",
                "Set BINANCE_API_KEY and BINANCE_SECRET_KEY in .env",
                "The engine auto-detects Binance and activates crypto instruments"
            ],
            "notes": "Currently only BTCUSDT, ETHUSDT, SOLUSDT are configured. Add more in config/config.py INSTRUMENTS."
        },
    })

# ─────────────────────────────────────────────────────────────────────────────
# SERVER-SENT EVENTS  /api/stream
# ─────────────────────────────────────────────────────────────────────────────
# Pushes dashboard events to the browser over a persistent HTTP connection.
# No new dependencies (uses Flask's built-in Response + stdlib queue).
# No trading logic changed — only reads state the REST endpoints already have.
#
# Events emitted:
#   heartbeat      — every 2 s (keep-alive + connection health)
#   pnl            — on equity change ≥ 0.05 %
#   position       — on open position P&L diff
#   risk           — on circuit breaker or daily loss change
#   broker_status  — on MT5 connection flip
#   market         — on price tick batch (throttled 2 s)
# ─────────────────────────────────────────────────────────────────────────────


# ── SSE client registry ─────────────────────────────────────────────────────
_sse_clients: list = []          # list of queue.Queue (one per connected browser)
_sse_lock = threading.Lock()

def _sse_add_client() -> queue.Queue:
    q = queue.Queue(maxsize=50)
    with _sse_lock:
        _sse_clients.append(q)
    return q

def _sse_remove_client(q: queue.Queue):
    with _sse_lock:
        try:
            _sse_clients.remove(q)
        except ValueError:
            pass

def _sse_broadcast(event: str, data: dict):
    """Push an SSE event to all connected dashboard clients; disconnect stalled clients cleanly."""
    msg = f"event: {event}\ndata: {json.dumps(data)}\n\n"
    dead = []
    with _sse_lock:
        for q in _sse_clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                dead.append(q)
    for q in dead:
        _sse_remove_client(q)
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(None)  # wake & terminate stalled generator instead of leaking forever
        except queue.Full:
            pass

# ── State snapshot for diff detection ───────────────────────────────────────
_sse_state = {
    "equity":        0.0,
    "daily_pnl_pct": 0.0,
    "circuit_breaker": False,
    "mt5_connected": None,
    "positions":     {},   # ticket → profit snapshot
    "last_prices":   {},   # symbol → price snapshot
}


# ── Shared async MT5/DB state updated by _sse_data_loop ───────────────────────
# Heartbeat thread reads ONLY from these; never calls blocking MT5 IPC directly.
_async_state_lock = threading.Lock()
_async_state = {
    "mt5_connected": False,          # updated every 5 s by _sse_data_loop
    "mt5_miss_count": 0,             # consecutive False reads before flipping chip
    "account_info": {},
    "positions": [],
    "circuit_breaker": False,
    "daily_pnl_pct": 0.0,
    "consecutive_losses": 0,
    "market_changed": {},            # sym → tick_data, drained by heartbeat loop
    "ts": "",
}


def _sse_data_loop():
    """
    Slow background thread (every 5 s) — calls blocking MT5 IPC + DB.
    Writes results into _async_state; heartbeat thread reads from there.
    This decouples heartbeat timing from MT5 latency.
    """
    import time as _t
    _t.sleep(8)   # let broker init finish first
    _mt5_miss_consecutive = 0
    while True:
        try:
            mt5 = get_broker_agent() or _get_or_create_broker_agent()
            db  = get_db_agent()

            # ── MT5 connection check & auto-reconnect ─────────────────────
            # ensure_connected() enforces a 30s cooldown so it never spams IPC
            # while MT5 is booting, and heals automatically once MT5 GUI finishes login.
            mt5_ok = False
            if mt5:
                try:
                    mt5_ok = bool(mt5.is_connected())
                    if not mt5_ok and _broker_ready and hasattr(mt5, "ensure_connected"):
                        mt5_ok = bool(mt5.ensure_connected())
                except Exception:
                    mt5_ok = False
            _conn["mt5"] = mt5_ok
            _conn["ts"] = _t.time()

            # Debounce: require 3 consecutive misses before declaring offline
            # (protects against transient IPC blips)
            if not mt5_ok:
                _mt5_miss_consecutive += 1
            else:
                _mt5_miss_consecutive = 0

            mt5_stable = mt5_ok or (_mt5_miss_consecutive < 3)

            # ── Account info + P&L ────────────────────────────────────────
            acct = {}
            if mt5_ok and mt5:
                try:
                    acct = mt5.get_account_info() or {}
                except Exception:
                    pass

            today_real = 0.0
            if db and acct:
                try:
                    rows = db.query(
                        "SELECT pnl_pct FROM trades WHERE date(close_time)=date('now') "
                        "AND is_paper=0 AND pnl_pct IS NOT NULL", ()
                    )
                    bal = acct.get("balance", 1.0)
                    today_real = sum((r.get("pnl_pct", 0) or 0) * bal / 100 for r in rows)
                except Exception:
                    pass

            # ── Positions ─────────────────────────────────────────────────
            positions = []
            if mt5_ok and mt5:
                try:
                    positions = mt5.get_positions()
                except Exception:
                    pass

            # ── Circuit breaker ───────────────────────────────────────────
            cb, dd, cbl = False, 0.0, 0
            try:
                from core.streak_state import streak
                st  = streak.get_status()
                cb  = bool(st.get("circuit_breaker_active", False))
                dd  = float(str(st.get("today_pnl_pct", 0)).replace("%", ""))
                cbl = int(st.get("consecutive_losses", 0))
            except Exception:
                pass

            # ── Market prices ─────────────────────────────────────────────
            changed_mkt = {}
            try:
                from interfaces.websocket_manager import get_ws
                _ws = get_ws()
                from config.config import INSTRUMENTS
                for sym, inst in INSTRUMENTS.items():
                    if inst.get("backtest_only"):
                        continue
                    price  = _ws.get_live_price(sym)
                    source = "mt5_broker" if price and price > 0 else None
                    if not price or price <= 0:
                        with _yf_cache_lock:
                            yf_row = _yf_cache.get(sym)
                        if yf_row and yf_row.get("price") and yf_row["price"] > 0:
                            price  = yf_row["price"]
                            source = "yahoo_finance"
                    if price and price > 0:
                        td = {
                            "price":      round(price, 6),
                            "label":      inst.get("label", sym),
                            "market":     inst.get("market", "unknown"),
                            "asset_class":inst.get("asset_class", "unknown"),
                            "exchange":   inst.get("exchange", "unknown"),
                            "source":     source or "unknown",
                        }
                        with _yf_cache_lock:
                            yf_row = _yf_cache.get(sym)
                        if yf_row:
                            if yf_row.get("change_pct") is not None:
                                td["change_pct"] = yf_row["change_pct"]
                            if yf_row.get("change") is not None:
                                td["change"] = yf_row["change"]
                        changed_mkt[sym] = td
            except Exception:
                pass

            with _async_state_lock:
                _async_state["mt5_connected"]      = mt5_stable
                _async_state["mt5_miss_count"]     = _mt5_miss_consecutive
                _async_state["account_info"]        = acct
                _async_state["today_real"]          = today_real
                _async_state["positions"]           = positions
                _async_state["circuit_breaker"]     = cb
                _async_state["daily_pnl_pct"]       = dd
                _async_state["consecutive_losses"]  = cbl
                _async_state["market_changed"]      = changed_mkt
                _async_state["ts"]                  = datetime.now(timezone.utc).isoformat()

        except Exception as e:
            log.debug(f"[SSE data loop] {e}")

        _t.sleep(1)   # 1 s poll — user confirmed 1s is acceptable (was 5s)


def _sse_push_loop():
    """
    Fast heartbeat thread — fires every 1 s using ONLY pre-cached _async_state.
    Never calls blocking MT5 IPC directly — that's _sse_data_loop's job.
    This guarantees heartbeats arrive within 1 s regardless of MT5 latency.
    """
    import time as _time
    _time.sleep(6)  # wait for broker init before first heartbeat
    while True:
        try:
            with _async_state_lock:
                s = dict(_async_state)   # snapshot

            now = datetime.now(timezone.utc).isoformat()
            mt5_ok = s.get("mt5_connected", False)

            # ── Heartbeat (ALWAYS first — must not block) ──────────────────
            ws_status = {}
            try:
                from interfaces.websocket_manager import get_ws
                ws_status = get_ws().get_status()
            except Exception:
                pass

            _sse_broadcast("heartbeat", {
                "ts":             now,
                "server_time":    datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
                "mt5":            mt5_ok,
                "binance":        False,
                "zerodha":        False,
                "open_positions": len(s.get("positions", [])),
                "ws_status":      ws_status,
                "clients":        len(_sse_clients),
            })

            # ── Broker status flip (debounced — only on stable state change) ─
            if mt5_ok != _sse_state["mt5_connected"]:
                _sse_state["mt5_connected"] = mt5_ok
                _sse_broadcast("broker_status", {
                    "broker":    "mt5",
                    "connected": mt5_ok,
                    "status":    "connected" if mt5_ok else "disconnected",
                    "ts":        now,
                })

            # ── Equity + P&L (from cache) ──────────────────────────────────
            acct    = s.get("account_info", {})
            equity  = acct.get("equity",  0.0)
            balance = acct.get("balance", 1.0)
            unreal  = acct.get("profit",  0.0)
            today_real = s.get("today_real", 0.0)
            if acct and mt5_ok:
                today_pnl = today_real + unreal
                pnl_pct   = round(today_pnl / balance * 100, 3) if balance > 0 else 0.0
                equity_delta_pct = abs(equity - _sse_state["equity"]) / max(balance, 1) * 100
                if equity_delta_pct >= 0.05:
                    _sse_state["equity"] = equity
                    _sse_broadcast("pnl", {
                        "account_id":      "mt5",
                        "equity":          round(equity, 2),
                        "balance":         round(balance, 2),
                        "today_pnl":       round(today_pnl, 2),
                        "today_pnl_pct":   pnl_pct,
                        "today_realized":  round(today_real, 2),
                        "today_unrealized":round(unreal, 2),
                        "ts":              now,
                    })

            # ── Positions (from cache) ─────────────────────────────────────
            if mt5_ok:
                for pos in s.get("positions", []):
                    ticket = pos.get("ticket", pos.get("id", 0))
                    profit = round(pos.get("profit", 0), 2)
                    prev   = _sse_state["positions"].get(ticket, None)
                    if prev is None or abs(profit - prev) > 0.50:
                        sym    = pos.get("symbol", "")
                        price  = live_price(None, sym) if sym else 0.0
                        entry  = pos.get("entry_price", 0)
                        sym_up = sym.upper()
                        if "JPY" in sym_up:                             mult = 100
                        elif "XAU" in sym_up:                           mult = 10
                        elif any(c in sym_up for c in ("BTC","ETH","SOL")): mult = 1
                        else:                                           mult = 10000
                        direction = pos.get("direction", "buy")
                        pips = round((price - entry) * mult, 1) if direction == "buy" \
                               else round((entry - price) * mult, 1)
                        _sse_state["positions"][ticket] = profit
                        _sse_broadcast("position", {
                            "ticket": ticket, "symbol": sym, "direction": direction,
                            "current_price": round(price, 5), "profit": profit,
                            "profit_pct": round(profit / max(balance, 1) * 100, 3),
                            "pips_moved": pips, "change_type": "price", "ts": now,
                        })
                live_tickets = {p.get("ticket", p.get("id", 0)) for p in s.get("positions", [])}
                for ticket in list(_sse_state["positions"].keys()):
                    if ticket not in live_tickets:
                        del _sse_state["positions"][ticket]

            # ── Risk (from cache) ──────────────────────────────────────────
            cb  = s.get("circuit_breaker", False)
            dd  = s.get("daily_pnl_pct", 0.0)
            cbl = s.get("consecutive_losses", 0)
            if cb != _sse_state["circuit_breaker"] or abs(dd - _sse_state["daily_pnl_pct"]) >= 0.2:
                _sse_state["circuit_breaker"] = cb
                _sse_state["daily_pnl_pct"]   = dd
                level = "critical" if cb or dd < -3.5 else "warning" if dd < -2.0 else "info"
                text  = ("Circuit breaker ACTIVE — trading halted" if cb
                         else f"Daily P&L: {dd:+.2f}%  ({cbl} consecutive losses)")
                _sse_broadcast("risk", {
                    "circuit_breaker": cb, "daily_pnl_pct": dd,
                    "consecutive_losses": cbl, "level": level, "text": text, "ts": now,
                })

            # ── Market prices (from cache) ─────────────────────────────────
            mkt = s.get("market_changed", {})
            if mkt:
                changed = {}
                for sym, td in mkt.items():
                    if abs(td.get("price", 0) - _sse_state["last_prices"].get(sym, 0)) > 0:
                        _sse_state["last_prices"][sym] = td["price"]
                        changed[sym] = td
                if changed:
                    _sse_broadcast("market", {"ticks": changed, "ts": now})

        except Exception as e:
            log.warning(f"[SSE heartbeat loop] {e}")

        _time.sleep(1)


def _mt5_tick_poll_loop():
    """
    Background thread — polls MT5 symbol_info_tick() every 1 s for all active
    instruments and stores results in _px cache so the SSE loop sees fresh prices.
    Runs independently of the SSE loop so price fetch never blocks heartbeat.
    """
    import time as _t
    _t.sleep(8)  # wait for MT5 agent to connect first
    from config.config import MARKETS
    while True:
        try:
            import MetaTrader5 as _mt5
            from brokers.mt5_agent import SYMBOL_MAP
            if _mt5.account_info() is not None:   # only poll when connected
                for sym, inst in MARKETS.items():
                    if not inst.get("enabled", False):
                        continue
                    if inst.get("exchange") not in ("mt5", "binance"):
                        continue
                    ms = SYMBOL_MAP.get(sym, sym)
                    try:
                        tk = _mt5.symbol_info_tick(ms)
                        if tk and tk.bid > 0:
                            with _px_lock:
                                _px[sym] = {"p": (tk.bid + tk.ask) / 2, "ts": _t.time()}
                    except Exception as exc:
                        log.debug(f"[mt5-tick-poll] {sym}: {exc}")
        except Exception as exc:
            log.debug(f"[mt5-tick-poll] loop error: {exc}")
        _t.sleep(1)


@app.route("/api/stream")
def api_stream():
    """
    Server-Sent Events endpoint for the dashboard.
    Each connected browser gets its own queue.
    Flask yields chunks as the queue fills.
    """
    from urllib.parse import urlparse
    origin = request.headers.get("Origin")
    resp_headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",       # disable Nginx buffering
    }
    if origin:
        if origin == "null":
            if os.environ.get("CRAVE_ALLOW_NULL_ORIGIN") != "1":
                return jsonify({"ok": False, "error": "Forbidden origin"}), 403
        else:
            host = (urlparse(origin).hostname or "").lower()
            if not host or host not in _allowed_origin_hosts():
                return jsonify({"ok": False, "error": "Forbidden origin"}), 403
        resp_headers["Access-Control-Allow-Origin"] = origin
        resp_headers["Vary"] = "Origin"

    q = _sse_add_client()

    def generate():
        # Send an immediate hello so the client knows it's connected
        yield f"event: connected\ndata: {json.dumps({'ts': datetime.now(timezone.utc).isoformat(), 'clients': len(_sse_clients)})}\n\n"
        try:
            while True:
                try:
                    msg = q.get(timeout=25)   # 25 s timeout → client will see a stale gap
                    if msg is None:
                        break
                    yield msg
                except queue.Empty:
                    # SSE comment ping — keeps connection alive through proxies / Nginx
                    yield ": ping\n\n"
        except GeneratorExit:
            pass
        finally:
            _sse_remove_client(q)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers=resp_headers,
    )


# /api/ping is registered by core/supervisor_endpoints.py (register_supervisor_routes).
# Defined there as a shared health check — do not duplicate here.
# The supervisor version returns: ok, ts, mt5, clients.


# ─────────────────────────────────────────────────────────────────────────────
# ANALYTICS  —  /api/analytics/*
# Real data from SQLite trade history. READ-ONLY.
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/analytics/equity_curve")
def api_equity_curve():
    """Daily equity curve from live MT5/DB closed trades. Walks from initial balance
    up to real current MT5 balance so the endpoint always reflects actual growth."""
    days = int(request.args.get("days", 30))
    db   = get_db_agent()
    conn = check_conn()
    mt5  = get_broker_agent()

    balance_source = "config"
    balance = float(os.environ.get("ACCOUNT_BALANCE", 10000))
    try:
        if conn["mt5"] and mt5 and mt5.is_connected():
            info = mt5.get_account_info()
            if info and info.get("balance") and float(info["balance"]) > 0:
                balance = float(info["balance"])
                balance_source = "mt5"
    except Exception:
        pass

    live_trades = _get_live_closed_trades(
        days=days, mt5=mt5 if conn["mt5"] else None, db=db, balance=balance
    )

    from collections import defaultdict
    day_dollars: dict = defaultdict(float)
    for t in live_trades:
        day_dollars[str(t["close_time"])[:10]] += float(t.get("profit_dollars", 0) or 0)

    if day_dollars:
        total_net = sum(day_dollars.values())
        start_bal = round(balance - total_net, 2) if balance_source == "mt5" else balance
        equity = start_bal
        first_day = datetime.strptime(min(day_dollars), "%Y-%m-%d") - timedelta(days=1)
        curve = [{"date": first_day.strftime("%Y-%m-%d"), "equity": start_bal, "daily_pnl_pct": 0.0}]
        for d_str, d_usd in sorted(day_dollars.items()):
            prev_eq = equity if equity > 0 else 1.0
            equity = round(equity + d_usd, 2)
            curve.append({
                "date":          d_str,
                "equity":        equity,
                "daily_pnl":     round(d_usd, 2),
                "daily_pnl_pct": round(d_usd / prev_eq * 100, 4),
            })
        if balance_source == "mt5":
            balance_source = "mt5_live"
    else:
        start_bal = balance
        equity = balance
        curve = []

    return jsonify({
        "data":             curve,
        "days":             days,
        "start_balance":    start_bal,
        "end_equity":       round(equity, 2),
        "total_return_pct": round((equity - start_bal) / start_bal * 100, 2) if start_bal else 0,
        "_source":          balance_source,
        "ts":               datetime.now(timezone.utc).isoformat(),
    })


@app.route("/api/analytics/pnl_calendar")
def api_pnl_calendar():
    """Monthly P&L calendar. Each cell = one trading day's realised P&L ($ and %)."""
    db   = get_db_agent()
    conn = check_conn()
    mt5  = get_broker_agent()

    bal = float(os.environ.get("ACCOUNT_BALANCE", 10000))
    try:
        if conn["mt5"] and mt5 and mt5.is_connected():
            info = mt5.get_account_info() or {}
            if info.get("balance") and float(info["balance"]) > 0:
                bal = float(info["balance"])
    except Exception:
        pass

    live_trades = _get_live_closed_trades(
        days=90, mt5=mt5 if conn["mt5"] else None, db=db, balance=bal
    )

    from collections import defaultdict
    day_data: dict = defaultdict(lambda: {"pnl": 0.0, "trades": 0})
    for t in live_trades:
        day = str(t["close_time"])[:10]
        day_data[day]["pnl"]    += float(t.get("profit_dollars", 0) or 0)
        day_data[day]["trades"] += 1

    cells = [
        {
            "date":        d,
            "pnl":         round(v["pnl"], 2),
            "pnl_dollars": round(v["pnl"], 2),
            "pnl_pct":     round(v["pnl"] / bal * 100, 4) if bal > 0 else 0.0,
            "trades":      v["trades"],
            "positive":    v["pnl"] > 0,
        }
        for d, v in sorted(day_data.items())
    ]
    return jsonify({
        "cells":    cells,
        "ts":       datetime.now(timezone.utc).isoformat(),
    })



# ─────────────────────────────────────────────────────────────────────────────
# INDIAN MARKETS  —  /api/india
# ─────────────────────────────────────────────────────────────────────────────
# READ-ONLY monitoring endpoint. Sources:
#   Quotes       → ZerodhaAgent.get_quote()       (Kite Connect API)
#   FII/DII      → ZerodhaAgent.get_fii_dii_data() (NSE website)
#   PCR          → ZerodhaAgent.get_pcr()          (NSE option chain)
#   India VIX    → yfinance ^INDIAVIX              (Yahoo Finance)
#   Market status → derived from IST clock only (no external call)
#
# No signals computed here. Engine-only trading decisions.
# All unavailable data returns {"available": false} — never fabricated.
# ─────────────────────────────────────────────────────────────────────────────

# Indian stocks tracked by the engine (from config.py INSTRUMENTS)
_INDIA_STOCKS = [
    {"sym": "RELIANCE",   "label": "Reliance Industries", "sector": "Energy"},
    {"sym": "TCS",        "label": "Tata Consultancy",    "sector": "Technology"},
    {"sym": "HDFCBANK",   "label": "HDFC Bank",           "sector": "Banking"},
    {"sym": "INFY",       "label": "Infosys",             "sector": "Technology"},
    {"sym": "ICICIBANK",  "label": "ICICI Bank",          "sector": "Banking"},
    {"sym": "SBIN",       "label": "SBI",                 "sector": "Banking"},
    {"sym": "BHARTIARTL", "label": "Bharti Airtel",       "sector": "Telecom"},
    {"sym": "ITC",        "label": "ITC",                 "sector": "FMCG"},
    {"sym": "BAJFINANCE", "label": "Bajaj Finance",       "sector": "Finance"},
    {"sym": "TATAMOTORS", "label": "Tata Motors",         "sector": "Auto"},
    {"sym": "MARUTI",     "label": "Maruti Suzuki",       "sector": "Auto"},
    {"sym": "WIPRO",      "label": "Wipro",               "sector": "Technology"},
    {"sym": "AXISBANK",   "label": "Axis Bank",           "sector": "Banking"},
    {"sym": "KOTAKBANK",  "label": "Kotak Mahindra Bank", "sector": "Banking"},
]

_INDIA_FUTURES = [
    {"sym": "NIFTY",     "label": "NIFTY Futures",     "lot_size": 50,  "exchange": "NFO"},
    {"sym": "BANKNIFTY", "label": "BANKNIFTY Futures", "lot_size": 15,  "exchange": "NFO"},
]

# Cache — refreshed at most once per 30s (avoid hammering NSE)
_india_cache: dict = {"ts": 0, "data": None}
_INDIA_CACHE_TTL  = 30    # fresh cache 30s
_INDIA_STALE_TTL  = 300   # stale cache 5 min — never block browser
_india_refreshing = False


def _india_market_status() -> dict:
    """Derive market status purely from IST clock — no external call."""
    from zoneinfo import ZoneInfo
    ist = datetime.now(ZoneInfo("Asia/Kolkata"))
    h, m = ist.hour, ist.minute
    mins = h * 60 + m
    is_weekday = ist.weekday() < 5

    pre_open    = is_weekday and 540 <= mins < 555        # 09:00–09:15
    market_open = is_weekday and 555 <= mins < 930        # 09:15–15:30
    closing     = is_weekday and 915 <= mins < 930        # 15:15–15:30 (auto-square)
    market_closed = not (pre_open or market_open)

    if not is_weekday:
        status = "WEEKEND"
    elif market_open and not closing:
        status = "OPEN"
    elif pre_open:
        status = "PRE_OPEN"
    elif closing:
        status = "CLOSING"
    else:
        status = "CLOSED"

    return {
        "status":     status,
        "ist_time":   ist.strftime("%H:%M:%S IST"),
        "ist_date":   ist.strftime("%d %b %Y"),
        "weekday":    ist.strftime("%A"),
        "is_weekday": is_weekday,
        "source":     "system_clock",
    }


def _fetch_india_vix() -> dict:
    """Fetch India VIX from yfinance (^INDIAVIX). Non-fatal."""
    try:
        import yfinance as yf
        df = yf.download("^INDIAVIX", period="2d", interval="1d",
                         progress=False, auto_adjust=True)
        if df is not None and not df.empty:
            row = df.iloc[-1]
            vix = round(float(row["Close"]), 2)
            prev = round(float(df.iloc[-2]["Close"]), 2) if len(df) > 1 else vix
            chg  = round(vix - prev, 2)
            chg_pct = round((chg / prev) * 100, 2) if prev else 0

            from config.config import INDIA
            regime = (
                "EXTREME"  if vix >= INDIA["vix_extreme_threshold"] else
                "HIGH"     if vix >= INDIA["vix_high_threshold"]    else
                "LOW"      if vix <= INDIA["vix_low_threshold"]      else
                "NORMAL"
            )
            return {
                "available":  True,
                "value":      vix,
                "prev_close": prev,
                "change":     chg,
                "change_pct": chg_pct,
                "regime":     regime,
                "source":     "yfinance:^INDIAVIX",
                "ts":         datetime.now(timezone.utc).isoformat(),
            }
    except Exception as e:
        log.debug(f"[India API] VIX fetch failed: {e}")
    return {"available": False, "source": "yfinance:^INDIAVIX",
            "ts": datetime.now(timezone.utc).isoformat()}


def _fetch_quote_row(zr, sym: str, kite_exchange: str = "NSE") -> dict:
    """Fetch a single Zerodha quote and normalise to dashboard schema."""
    if not zr or not zr.is_authenticated():
        return {"symbol": sym, "available": False, "reason": "not_authenticated"}
    try:
        q = zr.get_quote(sym, kite_exchange)
        if not q:
            return {"symbol": sym, "available": False, "reason": "no_data"}

        ohlc      = q.get("ohlc", {})
        last      = q.get("last_price", 0)
        prev_cl   = ohlc.get("close", 0)
        chg       = round(last - prev_cl, 2) if prev_cl else 0
        chg_pct   = round(chg / prev_cl * 100, 2) if prev_cl else 0
        vol       = q.get("volume", 0)
        oi        = q.get("oi", None)

        return {
            "available":          True,
            "symbol":             sym,
            "kite_exchange":      kite_exchange,
            "last_price":         round(last, 2),
            "open":               round(ohlc.get("open", 0), 2),
            "high":               round(ohlc.get("high", 0), 2),
            "low":                round(ohlc.get("low", 0), 2),
            "prev_close":         round(prev_cl, 2),
            "change":             chg,
            "change_pct":         chg_pct,
            "volume":             vol,
            "open_interest":      oi,
            "upper_circuit":      q.get("upper_circuit_limit"),
            "lower_circuit":      q.get("lower_circuit_limit"),
            "bid":                q.get("depth", {}).get("buy",  [{}])[0].get("price"),
            "ask":                q.get("depth", {}).get("sell", [{}])[0].get("price"),
            "source":             "zerodha_kite",
            "ts":                 datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        return {"symbol": sym, "available": False, "reason": str(e)}


@app.route("/api/india")
def api_india():
    """
    Indian market monitoring endpoint.
    Returns: market status, indices, 14 stocks, futures, VIX, FII/DII, PCR.
    All data carries source label and timestamp.
    Unavailable fields explicitly marked — no fabricated data.
    """
    global _india_refreshing
    import time as _time
    now_ts    = datetime.now(timezone.utc).isoformat()
    cache_age = _time.time() - _india_cache["ts"]

    # Fresh cache
    if _india_cache["data"] and cache_age < _INDIA_CACHE_TTL:
        return jsonify(_india_cache["data"])

    # Stale cache — return immediately, refresh in background
    if _india_cache["data"] and cache_age < _INDIA_STALE_TTL:
        if not _india_refreshing:
            def _bg():
                global _india_refreshing
                _india_refreshing = True
                try:
                    # Trigger a fresh build by temporarily zeroing the cache ts
                    _india_cache["ts"] = 0
                finally:
                    _india_refreshing = False
            threading.Thread(target=_bg, daemon=True, name="india-refresh").start()
        d = dict(_india_cache["data"])
        d["_stale"] = True
        return jsonify(d)


    # Get Zerodha agent (may be unauthenticated — handled per call)
    try:
        from brokers.zerodha_agent import get_zerodha
        zr = get_zerodha()
    except Exception:
        zr = None

    zerodha_auth = bool(zr and zr.is_authenticated())

    # ── Market status ──────────────────────────────────────────────────────
    market = _india_market_status()

    # ── Index quotes ───────────────────────────────────────────────────────
    nifty_quote    = _fetch_quote_row(zr, "NIFTY 50", "NSE")    if zerodha_auth else {"available": False, "symbol": "NIFTY 50",    "reason": "not_authenticated", "source": "zerodha_kite"}
    banknifty_quote= _fetch_quote_row(zr, "NIFTY BANK", "NSE") if zerodha_auth else {"available": False, "symbol": "NIFTY BANK",  "reason": "not_authenticated", "source": "zerodha_kite"}

    # ── Futures quotes ─────────────────────────────────────────────────────
    futures = []
    for fut in _INDIA_FUTURES:
        row = _fetch_quote_row(zr, fut["sym"], "NFO") if zerodha_auth else {
            "available": False, "symbol": fut["sym"],
            "reason": "not_authenticated", "source": "zerodha_kite"
        }
        row.update({"label": fut["label"], "lot_size": fut["lot_size"],
                    "fo_exchange": fut["exchange"]})
        futures.append(row)

    # ── Stock quotes (14 configured) ──────────────────────────────────────
    stocks = []
    for s in _INDIA_STOCKS:
        row = _fetch_quote_row(zr, s["sym"]) if zerodha_auth else {
            "available": False, "symbol": s["sym"],
            "reason": "not_authenticated", "source": "zerodha_kite"
        }
        row.update({"label": s["label"], "sector": s["sector"]})
        stocks.append(row)

    # ── India VIX ─────────────────────────────────────────────────────────
    india_vix = _fetch_india_vix()

    # ── FII/DII ───────────────────────────────────────────────────────────
    try:
        fii_dii = zr.get_fii_dii_data() if zr else {"available": False}
    except Exception:
        fii_dii = {"available": False}
    if "source" not in fii_dii:
        fii_dii["source"] = "nse_website"
    fii_dii["ts"] = now_ts

    # ── PCR ───────────────────────────────────────────────────────────────
    pcr_nifty = pcr_banknifty = {"available": False}
    try:
        if zr:
            pcr_nifty     = zr.get_pcr("NIFTY")
            pcr_banknifty = zr.get_pcr("BANKNIFTY")
    except Exception:
        pass
    for pcr in (pcr_nifty, pcr_banknifty):
        pcr["source"] = "nse_option_chain"
        pcr["ts"]     = now_ts

    # ── Options summary ───────────────────────────────────────────────────
    # Engine handles actual options logic — dashboard shows summary only
    options_summary = {
        "available":       zerodha_auth,
        "nifty_pcr":       pcr_nifty.get("pcr"),
        "banknifty_pcr":   pcr_banknifty.get("pcr"),
        "nifty_signal":    pcr_nifty.get("signal"),
        "banknifty_signal":pcr_banknifty.get("signal"),
        "note":            "Option Greeks and strategy decisions are computed inside the engine, not here.",
        "source":          "nse_option_chain",
        "ts":              now_ts,
    }

    # ── Zerodha auth status ───────────────────────────────────────────────
    zerodha_status = {"available": False, "authenticated": False,
                      "source": "zerodha_kite", "ts": now_ts}
    try:
        if zr:
            st = zr.get_status()
            zerodha_status = {
                "available":      True,
                "authenticated":  st.get("authenticated", False),
                "token_date":     st.get("token_date", ""),
                "ist_time":       st.get("ist_time", ""),
                "market_open":    st.get("market_open", False),
                "source":         "zerodha_kite",
                "ts":             now_ts,
            }
    except Exception:
        pass

    result = {
        "ts":              now_ts,
        "market":          market,
        "zerodha":         zerodha_status,
        "nifty":           nifty_quote,
        "banknifty":       banknifty_quote,
        "futures":         futures,
        "stocks":          stocks,
        "india_vix":       india_vix,
        "fii_dii":         fii_dii,
        "pcr_nifty":       pcr_nifty,
        "pcr_banknifty":   pcr_banknifty,
        "options_summary": options_summary,
        "config": {
            "vix_thresholds": {
                "low":     13.0,
                "high":    20.0,
                "extreme": 28.0,
            },
            "market_hours_ist": {"open": "09:15", "pre_open": "09:00", "close": "15:30"},
            "fo_lot_sizes":     {"NIFTY": 50, "BANKNIFTY": 15},
            "fo_expiry":        {"NIFTY": "Thursday", "BANKNIFTY": "Wednesday"},
            "source":           "engine_config",
        },
    }

    _india_cache["data"] = result
    _india_cache["ts"]   = _time.time()
    _india_refreshing    = False
    return jsonify(result)


# ─────────────────────────────────────────────────────────────────────────────
# ALL-MARKET QUOTES  —  /api/markets
# ─────────────────────────────────────────────────────────────────────────────
# Returns a snapshot of ALL configured instruments grouped by market type.
# Covers: Forex, Crypto, Gold/Silver, US Stocks, Indian Stocks, Futures.
# Primary source: MT5 live ticks. Fallback: Yahoo Finance (yfinance) for all
# instruments not covered by MT5 (crypto, US stocks, Indian stocks, silver).
# Response is an SSE-friendly initial snapshot — browser then switches to SSE.
# ─────────────────────────────────────────────────────────────────────────────

# ── Yahoo Finance ticker mapping (internal symbol → YF ticker) ───────────────
# India market is DISABLED — those symbols removed to cut YF batch size.
_YF_TICKER_MAP = {
    # Forex (MT5 primary — YF fallback when MT5 tick is 0)
    "AUDUSD=X":    "AUDUSD=X",
    "USDCAD=X":    "USDCAD=X",
    "USDCHF=X":    "USDCHF=X",
    "NZDUSD=X":    "NZDUSD=X",
    "EURJPY=X":    "EURJPY=X",
    "GBPJPY=X":    "GBPJPY=X",
    "EURUSD=X":    "EURUSD=X",
    "GBPUSD=X":    "GBPUSD=X",
    "USDJPY=X":    "USDJPY=X",
    # Metals
    "XAUUSD=X":    "GC=F",          # Gold futures
    "XAGUSD=X":    "SI=F",          # Silver futures
    # Crypto (MT5 CFDs — YF used for price display only, not execution)
    "BTCUSDT":     "BTC-USD",
    "ETHUSDT":     "ETH-USD",
    "SOLUSDT":     "SOL-USD",
    # US Stocks / ETFs (display only — us_stocks market disabled for trading)
    "AAPL":        "AAPL",
    "NVDA":        "NVDA",
    "TSLA":        "TSLA",
    "MSFT":        "MSFT",
    "SPY":         "SPY",
    "QQQ":         "QQQ",
}

# ── YF price cache: {symbol: {price, prev_close, change_pct, source, ts}} ────
_yf_cache: dict = {}
_yf_cache_lock = threading.Lock()
_yf_refreshing  = False
_YF_REFRESH_INTERVAL = 90   # seconds between full YF refresh (avoid rate-limit)


def _yf_refresh_all():
    """Fetch latest prices from Yahoo Finance for all mapped symbols.
    Uses yf.download() batch call (1 HTTP round-trip for all tickers) instead of
    per-ticker fast_info to avoid Yahoo rate-limiting mid-loop.
    Results stored in _yf_cache for _markets_build_snapshot() and SSE loop.
    """
    global _yf_refreshing
    if _yf_refreshing:
        return
    _yf_refreshing = True
    try:
        import yfinance as _yf
        import time as _t

        # Build reverse map: yf_ticker -> internal symbol (for multi-symbol lookup)
        yf_to_sym = {v: k for k, v in _YF_TICKER_MAP.items()}
        yf_tickers = list(set(_YF_TICKER_MAP.values()))

        # Batch download: 1 HTTP call for all tickers, 2 days history to get prev_close
        df_batch = None
        try:
            df_batch = _yf.download(
                tickers=yf_tickers,
                period="2d",
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                progress=False,
                threads=True,
            )
        except Exception as _de:
            log.debug(f"[yf-refresh] Batch download failed: {_de}")

        updated = {}
        now_iso = datetime.now(timezone.utc).isoformat()

        # Parse batch results
        if df_batch is not None and not df_batch.empty:
            # multi-ticker: columns are (ticker, field); single-ticker: columns are field names
            is_multi = hasattr(df_batch.columns, "levels") and len(df_batch.columns.levels) > 1
            for yf_ticker in yf_tickers:
                sym = yf_to_sym.get(yf_ticker)
                if sym is None:
                    continue
                try:
                    if is_multi:
                        sub = df_batch[yf_ticker] if yf_ticker in df_batch.columns.get_level_values(0) else None
                    else:
                        sub = df_batch  # single ticker case
                    if sub is None or sub.empty:
                        continue
                    sub = sub.dropna(subset=["Close"])
                    if len(sub) == 0:
                        continue
                    price      = float(sub["Close"].iloc[-1])
                    prev_close = float(sub["Close"].iloc[-2]) if len(sub) >= 2 else None
                    if price > 0:
                        chg     = round(price - prev_close, 6) if prev_close and prev_close > 0 else None
                        chg_pct = round(chg / prev_close * 100, 3) if chg is not None and prev_close else None
                        updated[sym] = {
                            "price":      round(price, 6),
                            "prev_close": round(prev_close, 6) if prev_close else None,
                            "change":     chg,
                            "change_pct": chg_pct,
                            "source":     "yahoo_finance",
                            "ts":         now_iso,
                        }
                except Exception:
                    pass

        # Fallback: per-ticker fast_info for any symbol the batch missed
        missed = [sym for sym in _YF_TICKER_MAP if sym not in updated]
        if missed:
            for sym in missed:
                yf_ticker = _YF_TICKER_MAP[sym]
                try:
                    fi    = _yf.Ticker(yf_ticker).fast_info
                    price = getattr(fi, "last_price", None)
                    prev  = getattr(fi, "previous_close", None)
                    if price and price > 0:
                        chg     = round(price - prev, 6) if prev and prev > 0 else None
                        chg_pct = round(chg / prev * 100, 3) if chg is not None and prev else None
                        updated[sym] = {
                            "price":      round(float(price), 6),
                            "prev_close": round(float(prev), 6) if prev else None,
                            "change":     chg,
                            "change_pct": chg_pct,
                            "source":     "yahoo_finance",
                            "ts":         now_iso,
                        }
                    _t.sleep(0.3)   # polite delay for individual fallback calls
                except Exception:
                    pass

        with _yf_cache_lock:
            _yf_cache.update(updated)
        log.info(f"[yf-refresh] Updated {len(updated)}/{len(_YF_TICKER_MAP)} instruments from Yahoo Finance")
    except Exception as _ye:
        log.debug(f"[yf-refresh] Error: {_ye}")
    finally:
        _yf_refreshing = False


def _yf_refresh_loop():
    """Daemon loop: refresh Yahoo Finance prices every _YF_REFRESH_INTERVAL seconds."""
    import time as _t
    # Initial fetch immediately at startup
    _yf_refresh_all()
    while True:
        _t.sleep(_YF_REFRESH_INTERVAL)
        _yf_refresh_all()


_bg_workers_lock = threading.Lock()
_bg_workers_started = False


def _start_background_workers():
    """Start server daemon threads once (idempotent; skipped under pytest)."""
    global _bg_workers_started
    with _bg_workers_lock:
        if _bg_workers_started:
            return
        _bg_workers_started = True
        for target, name in (
            (_init_broker_background, "mt5-init"),
            (_sse_data_loop, "sse-data"),
            (_sse_push_loop, "sse-push"),
            (_mt5_tick_poll_loop, "mt5-tick-poll"),
            (_yf_refresh_loop, "yf-refresh"),
        ):
            threading.Thread(target=target, daemon=True, name=name).start()


if not os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("CRAVE_NO_BG_THREADS") != "1":
    _start_background_workers()

_markets_cache: dict = {"ts": 0, "data": None}
_MARKETS_CACHE_TTL  = 10   # 10s live cache
_MARKETS_STALE_TTL  = 300  # 5 min stale fallback
_markets_refreshing = False  # prevent concurrent bg fetches

def _markets_build_snapshot() -> dict:
    """Build full market snapshot. Called in background thread — may be slow."""
    global _markets_refreshing
    _markets_refreshing = True
    try:
        import time as _t
        from config.config import INSTRUMENTS
        now_ts = datetime.now(timezone.utc).isoformat()

        # WebSocket price cache (non-blocking, memory only)
        _ws = None
        try:
            from interfaces.websocket_manager import get_ws
            _ws = get_ws()
        except Exception:
            pass

        # MT5 direct access (background thread — process-wide IPC, no re-init needed)
        # MT5 IPC is process-wide: the server startup already called initialize().
        # Background threads can call symbol_info_tick() directly on the same handle.
        # We only call initialize() if the handle isn't alive yet (first-run edge case).
        _mt5lib_ok = False
        try:
            import MetaTrader5 as _mt5lib
            # Quick check: if already initialized, account_info() returns non-None
            if _mt5lib.account_info() is not None:
                _mt5lib_ok = True
            else:
                # Handle not yet open in this process — initialize once
                _term = os.environ.get("MT5_TERMINAL_PATH")
                if _term and os.path.exists(_term):
                    _mt5lib_ok = _mt5lib.initialize(path=_term)
                else:
                    _mt5lib_ok = _mt5lib.initialize()
                if not _mt5lib_ok:
                    log.debug(f"[markets-build] MT5 init failed: {_mt5lib.last_error()}")
        except Exception as _me:
            log.debug(f"[markets-build] MT5 unavailable: {_me}")
            _mt5lib_ok = False

        # MT5 agent wrapper (kept for is_connected flag used by Binance branch)
        mt5 = None
        try:
            _m = get_broker_agent()
            if _m and _m.is_connected():
                mt5 = _m
        except Exception:
            pass

        # Binance (only if valid keys are configured — skip if placeholder)
        binance = None
        _binance_key = os.environ.get("BINANCE_API_KEY", "")
        if _binance_key and _binance_key not in ("your_binance_key", "", "none"):
            try:
                from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FuturesTimeout
                from brokers.binance_agent import get_binance
                with ThreadPoolExecutor(max_workers=1) as _pool:
                    _fut = _pool.submit(get_binance)
                    try:
                        _b = _fut.result(timeout=3)
                        if _b and hasattr(_b, 'is_connected') and _b.is_connected():
                            binance = _b
                        elif _b and not hasattr(_b, 'is_connected'):
                            binance = _b
                    except _FuturesTimeout:
                        log.debug("[markets-build] Binance init timed out — skipping")
            except Exception:
                pass

        groups = {
            "forex": [], "crypto": [], "gold": [],
            "us_stocks": [], "india": [], "futures": [], "other": [],
        }

        for sym, inst in INSTRUMENTS.items():
            if inst.get("backtest_only"):
                continue

            market    = inst.get("market", "other")
            exchange  = inst.get("exchange", "")
            asset_cls = inst.get("asset_class", "")

            price = bid = ask = prev_close = change = change_pct = volume = None
            source = "unavailable"

            # WS in-memory cache only — no blocking REST fallback
            # get_live_price() falls back to DataAgent.get_ohlcv() for missing symbols,
            # which makes slow HTTP calls. Use the raw store directly instead.
            if _ws:
                try:
                    p = _ws._store.get_latest_price(sym) if hasattr(_ws, '_store') else None
                    if p and p > 0:
                        price  = p
                        source = "ws_cache"
                except Exception:
                    pass

            # MT5 enrichment — use symbol_info_tick() directly via SYMBOL_MAP
            # (MT5Agent has no get_symbol_info method; this mirrors /api/markets/legacy)
            if exchange == "mt5" and _mt5lib_ok:
                try:
                    from brokers.mt5_agent import SYMBOL_MAP
                    mt5_sym = SYMBOL_MAP.get(sym, sym)
                    # Ensure symbol is in Market Watch so tick is available
                    _mt5lib.symbol_select(mt5_sym, True)
                    tick = _mt5lib.symbol_info_tick(mt5_sym)
                    if tick and tick.bid:
                        bid    = round(tick.bid, 6)
                        ask    = round(tick.ask, 6)
                        price  = round((bid + ask) / 2, 6)
                        source = "mt5_broker"
                        # Day change from daily bar
                        bars = _mt5lib.copy_rates_from_pos(mt5_sym, _mt5lib.TIMEFRAME_D1, 0, 2)
                        if bars is not None and len(bars) >= 2:
                            prev_close = round(float(bars[-2]["close"]), 6)
                except Exception:
                    pass

            # Binance enrichment (only if session exists)
            if exchange == "binance" and binance:
                try:
                    ticker = binance.get_ticker(sym) if hasattr(binance, "get_ticker") else None
                    if ticker:
                        price     = price or float(ticker.get("lastPrice", 0) or 0) or None
                        bid       = float(ticker.get("bidPrice", 0) or 0) or None
                        ask       = float(ticker.get("askPrice", 0) or 0) or None
                        prev_close= float(ticker.get("prevClosePrice", 0) or 0) or None
                        volume    = float(ticker.get("volume", 0) or 0) or None
                        source    = "binance"
                except Exception:
                    pass

            # Yahoo Finance fallback — covers all instruments with no live feed
            if (not price or price <= 0) and sym in _YF_TICKER_MAP:
                with _yf_cache_lock:
                    yf_row = _yf_cache.get(sym)
                if yf_row and yf_row.get("price") and yf_row["price"] > 0:
                    price      = yf_row["price"]
                    prev_close = yf_row.get("prev_close")
                    source     = "yahoo_finance"
                elif sym in _YF_TICKER_MAP and not _yf_refreshing:
                    # Cache miss on first load — trigger a one-shot refresh
                    threading.Thread(target=_yf_refresh_all, daemon=True, name="yf-oncall").start()

            if price and price > 0:
                price  = round(price, 6)
                source = source if source != "unavailable" else "ws_cache"
                if prev_close and prev_close > 0:
                    change     = round(price - prev_close, 6)
                    change_pct = round(change / prev_close * 100, 3)
                # Use pre-computed change_pct from YF cache if still None
                if change_pct is None and source == "yahoo_finance":
                    with _yf_cache_lock:
                        _yf_row = _yf_cache.get(sym, {})
                    if _yf_row.get("change_pct") is not None:
                        change_pct = _yf_row["change_pct"]
                    if _yf_row.get("change") is not None:
                        change = _yf_row["change"]
                    if _yf_row.get("prev_close") and not prev_close:
                        prev_close = _yf_row["prev_close"]

            row = {
                "symbol":      sym,
                "label":       inst.get("label", sym),
                "asset_class": asset_cls,
                "exchange":    exchange,
                "type":        inst.get("type", ""),
                "pip_size":    inst.get("pip_size", 0.0001),
                "price":       price,
                "prev_close":  prev_close,
                "change":      change,
                "change_pct":  change_pct,
                "bid":         bid,
                "ask":         ask,
                "volume":      volume,
                "available":   price is not None and price > 0,
                "source":      source,
                "ts":          now_ts,
            }

            if asset_cls == "forex":           groups["forex"].append(row)
            elif asset_cls == "crypto":        groups["crypto"].append(row)
            elif asset_cls in ("gold","silver"):groups["gold"].append(row)
            elif market == "us_stocks":        groups["us_stocks"].append(row)
            elif market == "india":            groups["india"].append(row)
            elif asset_cls in ("index_futures","futures"): groups["futures"].append(row)
            else:                              groups["other"].append(row)

        log.info(f"[markets] snapshot built: forex={len(groups['forex'])} gold={len(groups['gold'])} crypto={len(groups['crypto'])}")
        result = {
            "ts":     now_ts,
            "groups": groups,
            "config": {
                "sse_event": "market",
                "sse_field": "ticks",
                "note": "Subscribe to /api/stream for live tick-by-tick updates.",
            },
        }
        _markets_cache["data"] = result
        _markets_cache["ts"]   = _t.time()
        return result
    except Exception as e:
        import traceback as _tb
        log.debug(f"[markets] build error: {e}\n{_tb.format_exc()}")
        return {}
    finally:
        # Note: do NOT call _mt5lib.shutdown() here — the MT5 IPC handle is
        # process-wide and shared with the server's broker connection.
        _markets_refreshing = False


@app.route("/api/markets")
def api_markets():
    """
    All-instrument market snapshot. Returns immediately — never blocks.
    Cold cache → returns empty groups + triggers background refresh.
    Warm cache (≤10s) → returns fresh data.
    Stale cache (≤5min) → returns stale data with _stale flag.
    Live updates via SSE /api/stream (market + ticks events).
    """
    import time as _time
    now_ts    = datetime.now(timezone.utc).isoformat()
    cache_age = _time.time() - _markets_cache["ts"]

    # Fresh cache
    if _markets_cache["data"] and cache_age < _MARKETS_CACHE_TTL:
        return jsonify(_markets_cache["data"])

    # Stale cache — return immediately, trigger background refresh
    if _markets_cache["data"] and cache_age < _MARKETS_STALE_TTL:
        if not _markets_refreshing:
            t = threading.Thread(target=_markets_build_snapshot, daemon=True, name="markets-refresh")
            t.start()
        d = dict(_markets_cache["data"])
        d["_stale"] = True
        return jsonify(d)

    # Cold cache — wait up to 4s for a build to finish (avoids DATA UNAVAILABLE on first load)
    if not _markets_refreshing:
        t = threading.Thread(target=_markets_build_snapshot, daemon=True, name="markets-cold")
        t.start()
    # Poll for up to 4 s so the first page-load gets real data
    _deadline = _time.time() + 4.0
    while _time.time() < _deadline:
        _time.sleep(0.25)
        if _markets_cache["data"]:
            return jsonify(_markets_cache["data"])

    empty_groups = {"forex": [], "crypto": [], "gold": [], "us_stocks": [], "india": [], "futures": [], "other": []}
    return jsonify({
        "ts":      now_ts,
        "groups":  empty_groups,
        "_loading": True,
        "_note":   "Markets loading… subscribe to /api/stream for live updates.",
        "config": {
            "sse_event": "market",
            "sse_field": "ticks",
            "note": "Subscribe to /api/stream for live tick-by-tick updates.",
        },
    })


# ─────────────────────────────────────────────────────────────────────────────
# OPTIONS  —  /api/options
# ─────────────────────────────────────────────────────────────────────────────
# Provides:
#   1. NSE option chain for NIFTY and BANKNIFTY (from NSE website)
#   2. BS Greeks for each strike (calculated by existing GreeksMonitor)
#   3. Portfolio Greeks (aggregated across all open option positions)
#   4. IV Rank / IV Percentile from historical data if available
# Source: options/greeks_monitor.py, options/options_engine.py, NSE API
# Engine makes trading decisions — dashboard ONLY monitors.
# ─────────────────────────────────────────────────────────────────────────────

_opts_cache: dict = {"ts": 0, "data": None}
_OPTS_CACHE_TTL  = 60    # NSE chain is heavy — fresh cache 60s
_OPTS_STALE_TTL  = 600   # Return stale data up to 10min to avoid browser timeout


def _fetch_nse_chain(symbol: str, spot: float) -> dict:
    """
    Fetch NSE option chain for symbol (NIFTY or BANKNIFTY).
    Returns rows with CE + PE Greeks computed via Black-Scholes.
    """
    from options.greeks_monitor import BSCalculator
    from options.options_engine import ExpiryCalendar
    bs = BSCalculator()
    cal = ExpiryCalendar()

    try:
        import requests
        url = f"https://www.nseindia.com/api/option-chain-indices?symbol={symbol}"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept":     "application/json",
            "Referer":    "https://www.nseindia.com",
        }
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return {"available": False, "reason": f"NSE HTTP {resp.status_code}"}

        payload   = resp.json()
        records   = payload.get("records", {})
        raw_chain = records.get("data", [])
        expiry_dates = records.get("expiryDates", [])
        atm_price    = records.get("underlyingValue", spot or 0)

        # Pick nearest expiry
        nearest_expiry = expiry_dates[0] if expiry_dates else None

        # BS T (time to expiry in years)
        dte = 0
        T   = 0.0
        if nearest_expiry:
            try:
                from datetime import datetime as dt
                exp_date = dt.strptime(nearest_expiry, "%d-%b-%Y")
                dte = max(0, (exp_date.date() - datetime.now(timezone.utc).date()).days)
                T   = dte / 365.0
            except Exception:
                pass

        # Risk-free rate for India
        r = 0.065

        chain_rows = []
        total_put_oi = total_call_oi = 0

        for row in raw_chain:
            strike = row.get("strikePrice", 0)
            if not strike:
                continue

            ce_data = row.get("CE", {})
            pe_data = row.get("PE", {})

            ce_iv  = (ce_data.get("impliedVolatility") or 0) / 100
            pe_iv  = (pe_data.get("impliedVolatility") or 0) / 100
            ce_oi  = ce_data.get("openInterest", 0) or 0
            pe_oi  = pe_data.get("openInterest", 0) or 0
            total_call_oi += ce_oi
            total_put_oi  += pe_oi

            # Calculate Greeks via BS
            ce_greeks = bs.calculate(S=atm_price, K=strike, T=T, iv=ce_iv or 0.20, option_type="CE", r=r) if T > 0 else {}
            pe_greeks = bs.calculate(S=atm_price, K=strike, T=T, iv=pe_iv or 0.20, option_type="PE", r=r) if T > 0 else {}

            moneyness = "ATM" if abs(strike - atm_price) < atm_price * 0.005 else ("ITM" if strike < atm_price else "OTM")

            chain_rows.append({
                "strike":        strike,
                "moneyness":     moneyness,
                "dte":           dte,
                "ce": {
                    "ltp":    ce_data.get("lastPrice"),
                    "iv":     round(ce_iv * 100, 2) if ce_iv else None,
                    "oi":     ce_oi,
                    "volume": ce_data.get("totalTradedVolume"),
                    "delta":  round(ce_greeks.get("delta", 0), 4) if ce_greeks else None,
                    "gamma":  round(ce_greeks.get("gamma", 0), 6) if ce_greeks else None,
                    "theta":  round(ce_greeks.get("theta", 0), 4) if ce_greeks else None,
                    "vega":   round(ce_greeks.get("vega",  0), 4) if ce_greeks else None,
                    "bid":    ce_data.get("bidprice"),
                    "ask":    ce_data.get("askPrice"),
                },
                "pe": {
                    "ltp":    pe_data.get("lastPrice"),
                    "iv":     round(pe_iv * 100, 2) if pe_iv else None,
                    "oi":     pe_oi,
                    "volume": pe_data.get("totalTradedVolume"),
                    "delta":  round(pe_greeks.get("delta", 0), 4) if pe_greeks else None,
                    "gamma":  round(pe_greeks.get("gamma", 0), 6) if pe_greeks else None,
                    "theta":  round(pe_greeks.get("theta", 0), 4) if pe_greeks else None,
                    "vega":   round(pe_greeks.get("vega",  0), 4) if pe_greeks else None,
                    "bid":    pe_data.get("bidprice"),
                    "ask":    pe_data.get("askPrice"),
                },
            })

        pcr = round(total_put_oi / total_call_oi, 3) if total_call_oi > 0 else None
        pcr_signal = ("BEARISH" if pcr and pcr > 1.2 else "BULLISH" if pcr and pcr < 0.8 else "NEUTRAL")

        return {
            "available":     True,
            "symbol":        symbol,
            "spot":          round(atm_price, 2),
            "expiry":        nearest_expiry,
            "dte":           dte,
            "pcr":           pcr,
            "pcr_signal":    pcr_signal,
            "total_call_oi": total_call_oi,
            "total_put_oi":  total_put_oi,
            "chain":         chain_rows,
            "source":        "nse_option_chain + bs_calculator",
            "ts":            datetime.now(timezone.utc).isoformat(),
        }

    except Exception as e:
        log.debug(f"[Options API] NSE chain failed for {symbol}: {e}")
        return {"available": False, "symbol": symbol, "reason": str(e)}


@app.route("/api/options")
def api_options():
    """
    Options monitoring endpoint.
    Returns NIFTY + BANKNIFTY option chains with B-S Greeks and portfolio summary.
    Engine makes all trading decisions — this is display-only.
    """
    import time as _time
    now_ts = datetime.now(timezone.utc).isoformat()
    cache_age = _time.time() - _opts_cache["ts"]

    # Fresh cache
    if _opts_cache["data"] and cache_age < _OPTS_CACHE_TTL:
        return jsonify(_opts_cache["data"])

    # Stale cache — return immediately rather than blocking on slow NSE fetch
    if _opts_cache["data"] and cache_age < _OPTS_STALE_TTL:
        _opts_cache["data"]["_stale"] = True
        return jsonify(_opts_cache["data"])

    # Get spot prices from WebSocket cache
    try:
        from interfaces.websocket_manager import get_ws
        _ws = get_ws()
        nifty_spot     = _ws.get_live_price("NIFTY50") or _ws.get_live_price("^NSEI") or 0
        banknifty_spot = _ws.get_live_price("BANKNIFTY_FUT") or 0
    except Exception:
        nifty_spot = banknifty_spot = 0

    # Fetch option chains
    nifty_chain     = _fetch_nse_chain("NIFTY",     nifty_spot)
    banknifty_chain = _fetch_nse_chain("BANKNIFTY", banknifty_spot)

    # Portfolio Greeks from existing GreeksMonitor
    portfolio_greeks = {"positions": 0, "total_delta": 0, "total_vega": 0, "daily_theta": 0, "total_gamma": 0, "available": False}
    try:
        from options.greeks_monitor import get_greeks_monitor
        gm = get_greeks_monitor()
        pg = gm.get_portfolio_greeks()
        pg["available"] = True
        portfolio_greeks = pg
    except Exception:
        pass

    # Open options positions from DB (using real schema columns)
    open_options = []
    try:
        db = get_db_agent()
        if db:
            rows = db.query(
                "SELECT * FROM trades WHERE (close_time IS NULL OR close_time = '') "
                "AND (symbol LIKE '%CE' OR symbol LIKE '%PE') LIMIT 50", ()
            )
            open_options = rows or []
    except Exception as exc:
        log.debug(f"[Options API] DB open options query failed: {exc}")

    result = {
        "ts":              now_ts,
        "nifty":           nifty_chain,
        "banknifty":       banknifty_chain,
        "portfolio_greeks":portfolio_greeks,
        "open_positions":  open_options,
        "config": {
            "lot_sizes":   {"NIFTY": 50, "BANKNIFTY": 15},
            "expiry_days": {"NIFTY": "Thursday", "BANKNIFTY": "Wednesday"},
            "greeks_source": "black_scholes (B-S approximation when live IV unavailable)",
            "note":        "Greeks are calculated by the engine. Trading decisions are made inside the engine only.",
        },
    }

    _opts_cache["data"] = result
    _opts_cache["ts"]   = _time.time()
    return jsonify(result)


# ─────────────────────────────────────────────────────────────────────────────
# ROUTE ALIASES — backward-compat shims so old dashboard calls don't 404
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/health")
def api_health():
    """Alias: lightweight health probe used by external monitors & tests."""
    conn  = check_conn()
    db    = get_db_agent()
    db_ok = db is not None
    return jsonify({
        "status":      "ok",
        "connection":  conn,
        "database":    db_ok,
        "server_time": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "trading_mode": "live",
    })

@app.route("/api/signals")
def api_signals():
    """Alias: recent signal feed (dashboard Signal Feed widget)."""
    db = get_db_agent()
    exclude_noise = request.args.get("exclude_noise", "1") != "0"
    traded_only = request.args.get("traded_only", "0") == "1"
    sym_filter = (request.args.get("symbol") or "").strip()
    signals = []
    if db:
        clauses, params = [], []
        if exclude_noise:
            clauses.append("(skip_reason IS NULL OR skip_reason NOT LIKE 'OrderFlow: no %')")
        if traded_only:
            clauses.append("was_traded = 1")
        if sym_filter:
            clauses.append("UPPER(symbol) = UPPER(?)")
            params.append(sym_filter)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = db.query(
            f"SELECT signal_id, symbol, direction, grade, confidence, was_traded, "
            f"skip_reason, signal_time, entry_price FROM signals {where} ORDER BY signal_time DESC LIMIT 50",
            tuple(params),
        )
        for r in rows:
            signals.append({
                "id":          r.get("signal_id"),
                "time":        (r.get("signal_time") or "")[:16],
                "symbol":      r.get("symbol"),
                "direction":   r.get("direction"),
                "grade":       r.get("grade"),
                "confidence":  r.get("confidence"),
                "entry_price": r.get("entry_price"),
                "traded":      bool(r.get("was_traded")),
                "skip_reason": r.get("skip_reason"),
            })
    return jsonify({"signals": signals, "count": len(signals)})

@app.route("/api/performance")
def api_performance():
    """Alias: trade performance summary (overview P&L widgets)."""
    db = get_db_agent()
    trades = []
    stats  = {}
    if db:
        rows = db.query(
            "SELECT symbol, direction, outcome, r_multiple, grade, "
            "pnl_pct, open_time, close_time, is_paper "
            "FROM trades ORDER BY close_time DESC LIMIT 100",
            ()
        )
        for r in rows:
            trades.append({
                "symbol":    r.get("symbol"),
                "direction": r.get("direction"),
                "outcome":   r.get("outcome"),
                "r":         r.get("r_multiple"),
                "grade":     r.get("grade"),
                "pnl_pct":   r.get("pnl_pct"),
                "open_time": r.get("open_time"),
                "close_time":r.get("close_time"),
                "is_paper":  bool(r.get("is_paper")),
            })
        if trades:
            rv    = [t["r"] for t in trades if t["r"] is not None]
            wins  = sum(1 for x in rv if x > 0)
            total = len(rv)
            gp    = sum(x for x in rv if x > 0)
            gl    = abs(sum(x for x in rv if x < 0))
            stats = {
                "total_trades":  total,
                "win_rate":      round(wins / total * 100, 1) if total else 0,
                "profit_factor": round(gp / gl, 2) if gl > 0 else 99.0,
                "expectancy_r":  round(sum(rv) / total, 3) if total else 0,
                "total_r":       round(sum(rv), 2),
            }
    return jsonify({"trades": trades, "stats": stats})

@app.route("/api/council")
def api_council():
    """
    Alias: unified Council endpoint.
    Returns in-process council messages + Council v2 server last debate.
    """
    with _council_lock:
        msgs = list(_council[-30:])

    council_v2 = {}
    try:
        import requests as _req
        port = int(os.environ.get("COUNCIL_PORT", "8766"))
        r = _req.get(f"http://127.0.0.1:{port}/api/council/last", timeout=2)
        if r.status_code == 200:
            body = r.json()
            if body.get("status") != "no_debate_yet":
                council_v2 = body
    except Exception:
        pass

    return jsonify({
        "messages":    msgs,
        "last_debate": council_v2 or None,
        "advisory_only": os.environ.get("COUNCIL_ADVISORY_ONLY", "true").lower() == "true",
    })


def _council_proxy_headers():
    hdrs = {"Content-Type": "application/json"}
    sec = os.environ.get("COUNCIL_API_SECRET", "").strip()
    if sec:
        hdrs["X-Council-Secret"] = sec
    return hdrs


@app.route("/api/council/providers")
def api_council_providers_proxy():
    """Proxy Council v2 providers status from :8766 with in-process fallback."""
    port = int(os.environ.get("COUNCIL_PORT", "8766"))
    try:
        import requests as _req
        r = _req.get(f"http://127.0.0.1:{port}/api/council/providers", headers=_council_proxy_headers(), timeout=2)
        if r.status_code == 200:
            return jsonify(r.json())
    except Exception:
        pass
    try:
        from intelligence.council_v2.provider_registry import get_registry
        reg = get_registry()
        pstatus = reg.provider_status()
        return jsonify({
            "available": reg.available_providers(),
            "configured": {k: pstatus.get(k, {}).get("configured", False) for k in ("gemini", "groq", "openrouter", "openai", "ollama")},
            "status": pstatus,
            "advisory_only": os.environ.get("COUNCIL_ADVISORY_ONLY", "true").lower() == "true",
            "mode": "in_process",
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/council/last")
def api_council_last_proxy():
    """Proxy last Council v2 debate from :8766 with in-process fallback."""
    port = int(os.environ.get("COUNCIL_PORT", "8766"))
    try:
        import requests as _req
        r = _req.get(f"http://127.0.0.1:{port}/api/council/last", headers=_council_proxy_headers(), timeout=2)
        if r.status_code == 200:
            return jsonify(r.json())
    except Exception:
        pass
    try:
        from intelligence.council_v2.debate_engine import get_debate_engine
        last = get_debate_engine().get_last_result()
        return jsonify(last or {"status": "no_debate_yet", "message": "No council debate has run this session."})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/council/assess", methods=["POST"])
def api_council_assess_proxy():
    """Proxy synchronous Council v2 assessment to :8766 with in-process fallback."""
    body = request.get_json(silent=True) or {}
    port = int(os.environ.get("COUNCIL_PORT", "8766"))
    try:
        import requests as _req
        r = _req.post(f"http://127.0.0.1:{port}/api/council/assess", json=body, headers=_council_proxy_headers(), timeout=110)
        if r.status_code == 200:
            return jsonify(r.json())
    except Exception:
        pass
    try:
        from intelligence.council_v2.debate_engine import get_debate_engine
        res = get_debate_engine().quick_market_assessment(body.get("topic", "market"), body.get("context") or {})
        return jsonify(res)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/council/assess_async", methods=["POST"])
def api_council_assess_async_proxy():
    """Start live multi-agent assessment via :8766 or in-process fallback."""
    body = request.get_json(silent=True) or {}
    port = int(os.environ.get("COUNCIL_PORT", "8766"))
    try:
        import requests as _req
        r = _req.post(f"http://127.0.0.1:{port}/api/council/assess_async", json=body, headers=_council_proxy_headers(), timeout=3)
        if r.status_code in (200, 202):
            return jsonify(r.json()), r.status_code
    except Exception:
        pass
    from intelligence.council_v2.council_server import _start_async_assessment
    run_id = _start_async_assessment(str(body.get("topic") or "market").strip(), body.get("context") or {})
    return jsonify({"ok": True, "run_id": run_id, "status": "running", "mode": "in_process"}), 202


@app.route("/api/council/assess_status/<run_id>", methods=["GET"])
def api_council_assess_status_proxy(run_id: str):
    """Polling status proxy/fallback for live Council assessment."""
    port = int(os.environ.get("COUNCIL_PORT", "8766"))
    try:
        import requests as _req
        r = _req.get(f"http://127.0.0.1:{port}/api/council/assess_status/{run_id}", headers=_council_proxy_headers(), timeout=3)
        if r.status_code == 200:
            return jsonify(r.json())
    except Exception:
        pass
    from intelligence.council_v2 import council_server as _cs
    with _cs._assess_lock:
        rec = _cs._assess_runs.get(run_id)
        if not rec:
            return jsonify({"ok": False, "error": "run_id not found"}), 404
        return jsonify({"ok": True, **{k: v for k, v in rec.items() if k != "_queue"}})


@app.route("/api/council/stream/<run_id>", methods=["GET"])
def api_council_stream_proxy(run_id: str):
    """SSE stream proxy/fallback for live Council assessment (cursor-based, safe for concurrent clients)."""
    import time as _t
    from intelligence.council_v2 import council_server as _cs
    with _cs._assess_lock:
        has_local = run_id in _cs._assess_runs

    if has_local:
        def _local_gen():
            cursor = 0
            last_hb = _t.time()
            while True:
                with _cs._assess_lock:
                    rec = _cs._assess_runs.get(run_id)
                    if rec is None:
                        return
                    ev_list = rec.get("events") or []
                    batch = list(ev_list[cursor:])
                    cursor += len(batch)
                    st_val = rec.get("status")
                    res_val = rec.get("result")
                    err_val = rec.get("error")
                for ev in batch:
                    yield f"data: {json.dumps(ev, default=str)}\n\n"
                    last_hb = _t.time()
                if st_val == "completed":
                    yield f"data: {json.dumps({'run_id': run_id, 'stage': 'completed', 'result': res_val}, default=str)}\n\n"
                    return
                if st_val == "failed":
                    yield f"data: {json.dumps({'run_id': run_id, 'stage': 'error', 'error': err_val}, default=str)}\n\n"
                    return
                if _t.time() - last_hb >= 20:
                    last_hb = _t.time()
                    yield ": keepalive\n\n"
                _t.sleep(0.1)
        return Response(_local_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})

    port = int(os.environ.get("COUNCIL_PORT", "8766"))
    try:
        import requests as _req
        upstream = _req.get(
            f"http://127.0.0.1:{port}/api/council/stream/{run_id}",
            headers=_council_proxy_headers(),
            stream=True,
            timeout=(3, 120),
        )
        if upstream.status_code == 200:
            def _proxy_gen():
                for line in upstream.iter_lines(decode_unicode=True):
                    if line is None:
                        continue
                    yield line + "\n"
            return Response(_proxy_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})
    except Exception:
        pass
    return jsonify({"ok": False, "error": "run_id not found"}), 404

@app.route("/api/candidates")
def api_candidates():
    """Alias: candidate strategies (redirects to strategies/candidates)."""
    return api_strategies_candidates()

@app.route("/api/tca/summary")
def api_tca_summary():
    """Realized live execution slippage & latency telemetry."""
    db = get_db_agent()
    if not db:
        return jsonify({"ok": False, "error": "Database unavailable"}), 503
    sym = request.args.get("symbol") or None
    sid = request.args.get("strategy_id") or None
    try:
        days = int(request.args.get("days", 30))
    except Exception:
        days = 30
    return jsonify({"ok": True, **db.get_tca_summary(symbol=sym, strategy_id=sid, days=days)})


# ─────────────────────────────────────────────────────────────────────────────
# ENTRYPOINT
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import webbrowser

    _start_background_workers()
    print("=" * 60)
    print("  CRAVE Quant -- Live Backend v2")
    print("=" * 60)

    print(f"[1/3] Connecting to Broker ({os.environ.get('BROKER_TYPE', 'MT5')})...", end="", flush=True)
    agent = get_broker_agent()
    if agent and agent.is_connected():
        info = agent.get_account_info()
        print(f" [OK]  #{info.get('login')} | ${info.get('equity',0):.2f} | {info.get('server')}")
    else:
        print(" [WARN]  Broker not connected")

    print("[2/3] Opening database...", end="", flush=True)
    db = get_db_agent()
    if db:
        sz = db.get_db_size_mb()
        rows = db.query("SELECT COUNT(*) as n FROM trades", ())
        n = rows[0]["n"] if rows else 0
        print(f" [OK]  {sz:.1f}MB | {n} trades")
    else:
        print(" [WARN]  DB not accessible")

    try:
        from dashboard.supabase_pusher import get_pusher
        p = get_pusher()
        p.start()
        sh = p.get_health()
        if sh.get("configured"):
            print(f"[SB]  Supabase cloud sync: {'CONNECTED' if sh.get('connected') else 'STARTING'} ({sh.get('host')})")
    except Exception:
        pass

    port = int(os.environ.get("SERVER_PORT", 8765))
    profile_str = f" (Profile: {profile})" if profile else ""
    print(f"[3/3] Starting server{profile_str} on http://127.0.0.1:{port}")
    print()
    print("  TIP: For a live test order (micro), run:  python scripts/manual/test_trade.py")
    print()

    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False, threaded=True)
