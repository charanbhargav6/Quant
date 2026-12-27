"""
CRAVE Council v2 — Standalone Advisory Server
===============================================
Runs as a separate process (port 8766) alongside quant_server.py (:8765).
Provides a REST API for the dashboard to query council debates and
market assessments.

START:  python intelligence/council_v2/council_server.py
        (started automatically by crave_master.py)

Endpoints:
  GET  /health                      liveness probe
  GET  /api/council/status          provider availability + last debate summary
  POST /api/council/debate          trigger a full 3-round debate
  POST /api/council/assess          quick market assessment (no signal needed)
  GET  /api/council/last            last debate result (cached)
  GET  /api/council/providers       which providers are configured and working

Authentication: shared secret via COUNCIL_API_SECRET env var.
Quant server calls this via council_client.py.
"""

import os
import sys
import io
import logging
import json
import time
import threading
import queue
import uuid
from pathlib import Path
from datetime import datetime, timezone
from functools import wraps
from typing import Optional

# ── stdout encoding helper (only applied when launched directly as __main__) ──
def _configure_stdio_utf8():
    if hasattr(sys.stdout, 'buffer'):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    if hasattr(sys.stderr, 'buffer'):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')

# ── Path setup ────────────────────────────────────────────────────────────────
ENGINE_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ENGINE_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ENGINE_ROOT / ".env")
except ImportError:
    pass

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [Council] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("crave.council_v2.server")

# ── Flask ─────────────────────────────────────────────────────────────────────
from flask import Flask, Response, jsonify, request, abort
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": ["http://127.0.0.1:8765",
                                              "http://localhost:8765",
                                              "http://127.0.0.1:*"]}})

COUNCIL_PORT   = int(os.environ.get("COUNCIL_PORT", "8766"))
COUNCIL_SECRET = os.environ.get("COUNCIL_API_SECRET", "").strip()

# ── Lazy engine import (don't load LLM clients at import time) ────────────────
_engine = None

def get_engine():
    global _engine
    if _engine is None:
        from intelligence.council_v2.debate_engine import get_debate_engine
        _engine = get_debate_engine()
    return _engine

# ── Auth helper ───────────────────────────────────────────────────────────────
def require_local_or_secret(f):
    """Allow requests from localhost, OR require X-Council-Secret header."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        remote = request.remote_addr
        secret_header = request.headers.get("X-Council-Secret", "")
        is_local = remote in ("127.0.0.1", "::1", "localhost")
        if not is_local and COUNCIL_SECRET and secret_header != COUNCIL_SECRET:
            abort(403, "Forbidden: missing or invalid Council secret")
        return f(*args, **kwargs)
    return wrapper

# ── Rate limiting (simple in-memory, per-endpoint) ───────────────────────────
_last_debate_time: float = 0
DEBATE_COOLDOWN_S = 30   # prevent hammering LLM APIs

# ─────────────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "council_v2",
                    "timestamp": datetime.now(timezone.utc).isoformat()})


@app.route("/api/council/providers")
@require_local_or_secret
def api_providers():
    """Return which providers are configured."""
    try:
        from intelligence.council_v2.provider_registry import get_registry
        reg = get_registry()
        available = reg.available_providers()
        pstatus = reg.provider_status()
        return jsonify({
            "available": available,
            "configured": {
                "gemini":      pstatus.get("gemini", {}).get("configured", False),
                "groq":        pstatus.get("groq", {}).get("configured", False),
                "openrouter":  pstatus.get("openrouter", {}).get("configured", False),
                "openai":      pstatus.get("openai", {}).get("configured", False),
                "ollama":      pstatus.get("ollama", {}).get("configured", False),
            },
            "status": pstatus,
            "models": {
                "gemini":      os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
                "groq":        os.environ.get("COUNCIL_GROQ_MODEL", "llama-3.3-70b-versatile"),
                "openrouter":  os.environ.get("OPENROUTER_MODEL", os.environ.get("COUNCIL_GEMINI_MODEL", "")),
                "openai":      os.environ.get("COUNCIL_OPENAI_MODEL", ""),
            },
            "advisory_only": os.environ.get("COUNCIL_ADVISORY_ONLY", "true").lower() == "true",
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/council/status")
@require_local_or_secret
def api_status():
    """Combined status: providers + last debate summary."""
    last = get_engine().get_last_result()
    return jsonify({
        "last_debate": {
            "symbol":         last["symbol"]         if last else None,
            "direction":      last["direction"]       if last else None,
            "recommendation": last["recommendation"] if last else None,
            "confidence":     last["confidence"]     if last else None,
            "timestamp":      last["timestamp"]       if last else None,
        } if last else None,
        "ready": True,
        "advisory_only": os.environ.get("COUNCIL_ADVISORY_ONLY", "true").lower() == "true",
        "cooldown_remaining_s": max(0, DEBATE_COOLDOWN_S - (time.time() - _last_debate_time)),
    })


@app.route("/api/council/last")
@require_local_or_secret
def api_last():
    """Return full last debate result."""
    last = get_engine().get_last_result()
    if not last:
        return jsonify({"status": "no_debate_yet",
                        "message": "No council debate has run this session."}), 200
    return jsonify(last)


@app.route("/api/council/debate", methods=["POST"])
@require_local_or_secret
def api_debate():
    """
    Trigger a full 3-round adversarial debate.
    Body: { "signal": {...}, "session": "...", "daily_bias": "...", ... }
    """
    global _last_debate_time

    # Rate limit
    since_last = time.time() - _last_debate_time
    if since_last < DEBATE_COOLDOWN_S:
        remaining = round(DEBATE_COOLDOWN_S - since_last)
        return jsonify({
            "error": f"Debate cooldown active. Try again in {remaining}s.",
            "cooldown_remaining_s": remaining,
        }), 429

    body = request.get_json(silent=True) or {}
    if not body.get("signal"):
        return jsonify({"error": "Request body must contain 'signal' dict"}), 400

    _last_debate_time = time.time()

    try:
        result = get_engine().run(body)
        return jsonify(result)
    except Exception as e:
        log.error(f"[CouncilServer] Debate failed: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# ── Async live-streamed assessment store ─────────────────────────────────────
_assess_runs: dict[str, dict] = {}
_assess_lock = threading.Lock()


def _start_async_assessment(topic: str, context: dict) -> str:
    run_id = "ccl_" + uuid.uuid4().hex[:10]
    ev_q: "queue.Queue" = queue.Queue()

    def _on_event(stage: str, data: dict):
        ev = {
            "run_id": run_id,
            "stage": stage,
            "ts": datetime.now(timezone.utc).isoformat(),
            **data,
        }
        with _assess_lock:
            rec = _assess_runs.get(run_id)
            if rec is not None:
                rec["events"].append(ev)
                rec["stage"] = stage
                if stage == "brief_ready":
                    rec["snapshot"] = data.get("snapshot") or {}
                elif stage == "agent_start":
                    ag = data.get("agent", "")
                    rec["active_agent"] = ag
                    rec["agents"][ag] = {"status": "thinking", "round": data.get("round", 1), "provider": data.get("provider")}
                elif stage == "agent_done":
                    ag = data.get("agent", "")
                    if rec.get("active_agent") == ag:
                        rec["active_agent"] = None
                    rec["agents"][ag] = {"status": "done", "round": data.get("round", 1), **(data.get("data") or {})}
                elif stage == "vote_ready":
                    rec["votes"] = data
                elif stage == "director_start":
                    rec["active_agent"] = "Director"
                    rec["agents"]["Director"] = {"status": "thinking"}
                elif stage == "director_done":
                    rec["active_agent"] = None
                    res = data.get("result") or {}
                    rec["agents"]["Director"] = {"status": "done", "recommendation": res.get("recommendation"), "confidence": res.get("confidence")}
        ev_q.put(ev)

    def _worker():
        try:
            res = get_engine().quick_market_assessment(topic, context or {}, on_event=_on_event)
            with _assess_lock:
                rec = _assess_runs.get(run_id)
                if rec is not None:
                    rec["status"] = "completed"
                    rec["result"] = res
            ev_q.put({"run_id": run_id, "stage": "completed", "result": res})
        except Exception as exc:
            log.error(f"[CouncilServer] Async assessment {run_id} failed: {exc}", exc_info=True)
            with _assess_lock:
                rec = _assess_runs.get(run_id)
                if rec is not None:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
            ev_q.put({"run_id": run_id, "stage": "error", "error": str(exc)})
        finally:
            ev_q.put(None)

    with _assess_lock:
        if len(_assess_runs) > 16:
            for old_k in list(_assess_runs.keys())[:-16]:
                _assess_runs.pop(old_k, None)
        _assess_runs[run_id] = {
            "run_id": run_id,
            "topic": topic,
            "status": "running",
            "stage": "queued",
            "active_agent": None,
            "agents": {},
            "snapshot": None,
            "votes": None,
            "events": [],
            "result": None,
            "error": None,
            "_queue": ev_q,
        }
    threading.Thread(target=_worker, daemon=True, name=f"CouncilAssess-{run_id}").start()
    return run_id


@app.route("/api/council/assess", methods=["POST"])
@require_local_or_secret
def api_assess():
    """
    Multi-agent market / strategy assessment (no signal required).
    Body: { "topic": "EURUSD", "context": {...} }
    """
    body    = request.get_json(silent=True) or {}
    topic   = body.get("topic", "market")
    context = body.get("context", {})

    try:
        result = get_engine().quick_market_assessment(topic, context)
        return jsonify(result)
    except Exception as e:
        log.error(f"[CouncilServer] Assessment failed: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route("/api/council/assess_async", methods=["POST"])
@require_local_or_secret
def api_assess_async():
    """Start live multi-agent assessment in background; stream via /api/council/stream/<run_id>."""
    body = request.get_json(silent=True) or {}
    topic = str(body.get("topic") or "market").strip()
    context = body.get("context") or {}
    run_id = _start_async_assessment(topic, context)
    return jsonify({"ok": True, "run_id": run_id, "status": "running"}), 202


@app.route("/api/council/assess_status/<run_id>", methods=["GET"])
@require_local_or_secret
def api_assess_status(run_id: str):
    """Polling snapshot for an active or completed council assessment."""
    with _assess_lock:
        rec = _assess_runs.get(run_id)
        if not rec:
            return jsonify({"ok": False, "error": "run_id not found"}), 404
        payload = {k: v for k, v in rec.items() if k != "_queue"}
        return jsonify({"ok": True, **payload})


@app.route("/api/council/stream/<run_id>", methods=["GET"])
@require_local_or_secret
def api_assess_stream(run_id: str):
    """Server-Sent Events stream for live council progress."""
    with _assess_lock:
        rec = _assess_runs.get(run_id)
        if not rec:
            return jsonify({"ok": False, "error": "run_id not found"}), 404
        ev_q = rec["_queue"]

    def _gen():
        while True:
            try:
                ev = ev_q.get(timeout=20)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if ev is None:
                break
            yield f"data: {json.dumps(ev, default=str)}\n\n"
            if ev.get("stage") in ("completed", "error"):
                break

    return Response(_gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.route("/api/council/strategy_review", methods=["POST"])
@require_local_or_secret
def api_strategy_review():
    """
    Dedicated endpoint for automated backtest-failure reviews,
    new-strategy reviews, and closed-trade optimization reviews.
    """
    body = request.get_json(silent=True) or {}
    if not body:
        return jsonify({"error": "Empty request body"}), 400
    try:
        result = get_engine().review_strategy(body)
        return jsonify(result)
    except Exception as e:
        log.error(f"[CouncilServer] Strategy review failed: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    _configure_stdio_utf8()
    log.info(f"CRAVE Council v2 Server starting on port {COUNCIL_PORT}")
    log.info(f"Advisory-only mode: {os.environ.get('COUNCIL_ADVISORY_ONLY','true')}")

    from intelligence.council_v2.provider_registry import get_registry
    reg = get_registry()
    available = reg.available_providers()
    log.info(f"Active providers: {available or ['none — check .env keys']}")

    if not available:
        log.warning("No providers configured! Set COUNCIL_GROQ_API_KEY in .env")

    app.run(
        host="127.0.0.1",
        port=COUNCIL_PORT,
        debug=False,
        use_reloader=False,
        threaded=True,
    )

