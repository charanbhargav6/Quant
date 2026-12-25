"""
Flask API routes for Prop Firm Validation & Custom Prop Evaluation Profiles.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from flask import abort, jsonify, request

from backtesting.pipeline import settings as S
from core.prop_firm_profiles import (
    delete_custom_profile,
    get_profile,
    list_profiles,
    reset_profiles,
    sanitize_profile,
    upsert_custom_profile,
)

_ROOT = Path(__file__).resolve().parent.parent
_JOBS_DIR = _ROOT / "State" / "prop_evals"
_JOBS_LOCK = threading.RLock()
_JOB_RE = re.compile(r"^pe_\d{8}_\d{6}_[0-9a-f]{4,8}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_pe_id(job_id: str) -> None:
    if not _JOB_RE.match(str(job_id or "")):
        abort(404)


def _job_path(job_id: str) -> Path:
    _JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return _JOBS_DIR / f"{job_id}.json"


def _write_job(doc: Dict[str, Any]) -> None:
    with _JOBS_LOCK:
        p = _job_path(doc["job_id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
        tmp.replace(p)


def _read_job(job_id: str) -> Dict[str, Any] | None:
    with _JOBS_LOCK:
        p = _job_path(job_id)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None


def _list_jobs(limit: int = 40) -> List[Dict[str, Any]]:
    _JOBS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    with _JOBS_LOCK:
        files = sorted(_JOBS_DIR.glob("pe_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        for p in files[:limit]:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                out.append({
                    "job_id": d.get("job_id"),
                    "created_at": d.get("created_at"),
                    "finished_at": d.get("finished_at"),
                    "status": d.get("status"),
                    "progress": d.get("progress", 0.0),
                    "message": d.get("message", ""),
                    "profile_id": d.get("profile_id"),
                    "profile_name": d.get("profile_name"),
                    "strategy_refs": d.get("strategy_refs"),
                    "strategy_names": d.get("strategy_names"),
                    "symbols": d.get("symbols"),
                    "start_date": d.get("start_date"),
                    "end_date": d.get("end_date"),
                    "num_accounts": d.get("num_accounts"),
                    "verdict": d.get("verdict"),
                    "summary": d.get("summary"),
                    "error": d.get("error"),
                })
            except Exception:
                continue
    return out


def register_prop_eval_routes(app, log=None) -> None:
    log = log or logging.getLogger("crave.prop_eval")
    from core.backtest_endpoints import _guard

    @app.route("/api/prop_eval/profiles", methods=["GET"])
    def prop_eval_list_profiles():
        return jsonify({"ok": True, "profiles": list_profiles()})

    @app.route("/api/prop_eval/profiles", methods=["POST"])
    def prop_eval_upsert_profile():
        _guard()
        body = request.get_json(silent=True) or {}
        try:
            prof = upsert_custom_profile(body)
        except ValueError as ex:
            return jsonify({"ok": False, "error": str(ex)}), 400
        return jsonify({"ok": True, "profile": prof, "profiles": list_profiles()}), 201

    @app.route("/api/prop_eval/profiles/<profile_id>", methods=["DELETE"])
    def prop_eval_delete_profile(profile_id: str):
        _guard()
        try:
            deleted = delete_custom_profile(profile_id)
        except ValueError as ex:
            return jsonify({"ok": False, "error": str(ex)}), 400
        if not deleted:
            return jsonify({"ok": False, "error": "Profile not found"}), 404
        return jsonify({"ok": True, "profiles": list_profiles()})

    @app.route("/api/prop_eval/profiles/reset", methods=["POST"])
    def prop_eval_reset_profiles():
        _guard()
        return jsonify({"ok": True, "profiles": reset_profiles()})

    @app.route("/api/prop_eval/jobs", methods=["GET"])
    def prop_eval_jobs():
        try:
            limit = max(1, min(100, int(request.args.get("limit", 40))))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "limit must be an integer"}), 400
        return jsonify({"ok": True, "jobs": _list_jobs(limit)})

    @app.route("/api/prop_eval/jobs/<job_id>", methods=["GET"])
    def prop_eval_get_job(job_id: str):
        _validate_pe_id(job_id)
        doc = _read_job(job_id)
        if not doc:
            return jsonify({"ok": False, "error": "Job not found"}), 404
        return jsonify(doc)

    @app.route("/api/prop_eval/jobs/<job_id>", methods=["DELETE"])
    def prop_eval_delete_job(job_id: str):
        _guard()
        _validate_pe_id(job_id)
        with _JOBS_LOCK:
            p = _job_path(job_id)
            if not p.exists():
                return jsonify({"ok": False, "error": "Job not found"}), 404
            p.unlink()
        return jsonify({"ok": True})

    @app.route("/api/prop_eval/run", methods=["POST"])
    def prop_eval_run():
        _guard()
        body = request.get_json(silent=True) or {}

        raw_srefs = body.get("strategy_refs") or []
        if isinstance(raw_srefs, str):
            raw_srefs = [x.strip() for x in raw_srefs.split(",") if x.strip()]
        if not raw_srefs and body.get("strategy_ref"):
            raw_srefs = [str(body["strategy_ref"]).strip()]
        strategy_refs = [str(x).strip() for x in raw_srefs if str(x).strip()]
        if not strategy_refs:
            return jsonify({"ok": False, "error": "Select at least 1 strategy."}), 400

        raw_syms = body.get("symbols") or []
        if isinstance(raw_syms, str):
            raw_syms = [x.strip() for x in raw_syms.split(",") if x.strip()]
        if not raw_syms and body.get("symbol"):
            raw_syms = [str(body["symbol"]).strip()]
        symbols = [str(x).strip() for x in raw_syms if str(x).strip()] or None

        try:
            if isinstance(body.get("profile"), dict):
                profile = sanitize_profile(body["profile"], builtin=False)
            else:
                pid = str(body.get("profile_id") or "ftmo_2step_normal").strip()
                profile = get_profile(pid)
                if not profile:
                    return jsonify({"ok": False, "error": f"Unknown prop profile '{pid}'"}), 404
            if body.get("account_size") not in (None, ""):
                profile = {**profile, "account_size": max(500.0, float(body["account_size"]))}
        except ValueError as ex:
            return jsonify({"ok": False, "error": str(ex)}), 400

        try:
            end_d = date.fromisoformat(str(body["end_date"])) if body.get("end_date") else date.today()
            if body.get("start_date"):
                start_d = date.fromisoformat(str(body["start_date"]))
            else:
                days = max(30, min(S.MAX_DAYS, int(body.get("days") or 365)))
                start_d = date.fromordinal(end_d.toordinal() - days)
            if start_d >= end_d:
                return jsonify({"ok": False, "error": "start_date must be before end_date"}), 400
        except (TypeError, ValueError) as ex:
            return jsonify({"ok": False, "error": f"Invalid date range: {ex}"}), 400

        num_accounts = max(10, min(1000, int(body.get("num_accounts") or 100)))
        risk_override = float(body["risk_per_trade_pct"]) if body.get("risk_per_trade_pct") not in (None, "") else None
        if risk_override is not None and not (0.05 <= risk_override <= 10.0):
            return jsonify({"ok": False, "error": "risk_per_trade_pct must be between 0.05 and 10.0"}), 400
        timeframe = str(body.get("timeframe") or "auto").strip().lower()
        max_corr = float(body.get("max_corr") or 0.85)
        run_risk_sweep = bool(body.get("run_risk_sweep", True))
        sim_mode = str(body.get("sim_mode") or "mc_bootstrap").strip().lower()
        trade_scope = str(body.get("trade_scope") or "all").strip().lower()
        if trade_scope not in ("all", "holdout", "wfo_oos"):
            return jsonify({"ok": False, "error": "trade_scope must be 'all', 'wfo_oos', or 'holdout'"}), 400
        cache_only = bool(body.get("cache_only", False))
        seed = int(body.get("seed") or 42)
        run_sync = bool(body.get("sync", False))

        # Resolve display names upfront for clean job list display
        from backtesting.pipeline.strategies import resolve as _resolve_strat
        strat_names = []
        try:
            for sr in strategy_refs:
                _, inf = _resolve_strat(sr, symbols[0] if symbols else None)
                strat_names.append(inf["name"])
        except Exception as ex:
            return jsonify({"ok": False, "error": f"Strategy resolve failed: {ex}"}), 400

        ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        job_id = f"pe_{ts_tag}_{uuid.uuid4().hex[:6]}"
        doc: Dict[str, Any] = {
            "job_id": job_id,
            "created_at": _now_iso(),
            "finished_at": None,
            "status": "running" if run_sync else "queued",
            "progress": 0.0,
            "message": "Queued for random-window prop evaluation",
            "profile_id": profile["id"],
            "profile_name": profile["name"],
            "profile": profile,
            "strategy_refs": strategy_refs,
            "strategy_names": strat_names,
            "symbols": symbols or ["auto"],
            "start_date": str(start_d),
            "end_date": str(end_d),
            "num_accounts": num_accounts,
            "trade_scope": trade_scope,
            "verdict": None,
            "summary": None,
            "report": None,
            "error": None,
        }
        _write_job(doc)

        def _execute() -> None:
            from backtesting.pipeline.prop_validator import run_prop_validation
            doc["status"] = "running"
            _write_job(doc)

            def _on_prog(frac: float, msg: str) -> None:
                doc["progress"] = round(float(frac), 3)
                doc["message"] = msg
                _write_job(doc)

            try:
                rep = run_prop_validation(
                    strategy_refs=strategy_refs,
                    profile=profile,
                    start_date=start_d,
                    end_date=end_d,
                    symbols=symbols,
                    timeframe=timeframe,
                    num_accounts=num_accounts,
                    risk_per_trade_pct=risk_override,
                    max_corr=max_corr,
                    run_risk_sweep=run_risk_sweep,
                    sim_mode=sim_mode,
                    trade_scope=trade_scope,
                    cache_only=cache_only,
                    seed=seed,
                    progress_cb=_on_prog,
                )
                doc["status"] = "completed"
                doc["progress"] = 1.0
                doc["message"] = "Prop firm validation complete"
                doc["finished_at"] = _now_iso()
                doc["verdict"] = rep["verdict"]
                doc["summary"] = rep["summary"]
                doc["report"] = rep
                _write_job(doc)
                if not os.environ.get("PYTEST_CURRENT_TEST"):
                    def _push_pe():
                        try:
                            from dashboard.supabase_pusher import get_pusher
                            get_pusher().push_prop_eval(doc)
                        except Exception:
                            pass
                    threading.Thread(target=_push_pe, daemon=True).start()
            except Exception as ex:
                log.exception("prop_eval %s failed", job_id)
                doc["status"] = "failed"
                doc["finished_at"] = _now_iso()
                doc["verdict"] = "ERROR"
                doc["error"] = str(ex)
                doc["message"] = f"Failed: {ex}"
                _write_job(doc)

        if run_sync:
            _execute()
            return jsonify(doc), (200 if doc["status"] == "completed" else 400)

        threading.Thread(target=_execute, daemon=True, name=f"prop-{job_id}").start()
        return jsonify({"ok": True, "job_id": job_id, "status": "queued"}), 202
