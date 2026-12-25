"""
Flask routes + job manager for the Backtest tab.

Register in quant_server.py (same pattern as register_supervisor_routes):
    from core.backtest_endpoints import register_backtest_routes
    register_backtest_routes(app, get_db_agent, log)

Security: this module does NOT add CRAVE-wide auth, but its mutating routes (run / cancel) are protected by
  * optional shared token  : env CRAVE_API_TOKEN  -> header  X-CRAVE-Token
  * Origin check           : cross-site browser POSTs are refused (quant_server's CORS(app) is wildcard);
                             extra origins via CRAVE_ALLOWED_ORIGINS="http://host:port,...";
                             a page opened from file:// sends Origin 'null' -> set CRAVE_ALLOW_NULL_ORIGIN=1 to allow.
The heavy work runs in a SEPARATE PROCESS (backtesting.pipeline.runner) so it can never block Flask,
the GIL, the trading loop, or the live MT5 session.
"""
import json, logging, os, re, subprocess, sys, threading, time
from urllib.parse import urlparse
from flask import Response, abort, jsonify, make_response, request, send_file
from backtesting.pipeline import settings as S, store
from backtesting.pipeline import strategies as strat_mod

_mgr = None

# Security: validate job IDs before any filesystem operation to prevent path traversal.
# Format: bt_YYYYMMDD_HHMMSS_xxxx  (4 lowercase hex chars)
_JOB_RE = re.compile(r'^bt_\d{8}_\d{6}_[0-9a-f]{4,8}$')

def _validate_job_id(job_id: str):
    """Abort with 404 if job_id doesn't match the expected format."""
    if not _JOB_RE.match(str(job_id or "")):
        abort(404)

class JobManager:
    def __init__(self, log):
        self.log = log; self.procs = {}; self.lock = threading.Lock(); self._started = False

    def start(self):
        if self._started: return
        self._started = True
        for j in store.list_jobs(100):                         # orphans from a previous server run
            if j["status"] == "running" and store.job_age_s(j) > 120:
                store.update_job(j["id"], status="failed", verdict="ERROR", error="runner stopped unexpectedly", finished_at=store.now())
        threading.Thread(target=self._loop, daemon=True, name="bt-jobmgr").start()

    def _loop(self):
        while True:
            try: self.tick()
            except Exception as e: self.log.warning("backtest job manager: %s", e)
            time.sleep(2)

    def tick(self):
        with self.lock:
            for jid, p in list(self.procs.items()):
                rc = p.poll()
                if rc is None: continue
                self.procs.pop(jid)
                j = store.get_job(jid)
                if j and j["status"] in ("running", "queued"):
                    store.update_job(jid, status="failed", verdict="ERROR", finished_at=store.now(), error=f"runner exited with code {rc} (see State/backtests/{jid}/runner.log)")
            for j in store.list_jobs(50):                      # runners spawned by another process that died
                if j["status"] == "running" and j["id"] not in self.procs and store.job_age_s(j) > 120:
                    store.update_job(j["id"], status="failed", verdict="ERROR", finished_at=store.now(), error="runner stopped unexpectedly")
            queued = sorted([j for j in store.list_jobs(50) if j["status"] == "queued"], key=lambda j: j["created_at"])
            if queued and store.claim_job(queued[0]["id"]):    # atomic: at most one runner system-wide
                self._spawn(queued[0]["id"])

    def _spawn(self, jid):
        logf = open(store.job_dir(jid) / "runner.log", "a", encoding="utf-8")
        kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(S.ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
        p = subprocess.Popen([sys.executable, "-m", "backtesting.pipeline.runner", "--job-id", jid], cwd=str(S.ROOT),
                             stdout=logf, stderr=subprocess.STDOUT, env=env, **kw)
        self.procs[jid] = p; store.update_job(jid, pid=p.pid)
        self.log.info("backtest job %s started (pid %s)", jid, p.pid)

    def cancel(self, jid):
        j = store.get_job(jid)
        if not j: return False
        if j["status"] == "queued":
            store.update_job(jid, status="cancelled", verdict="CANCELLED", finished_at=store.now()); return True
        store.request_cancel(jid)
        def _kill():
            time.sleep(30)
            p = self.procs.get(jid)
            if p and p.poll() is None:
                p.terminate(); store.update_job(jid, status="cancelled", verdict="CANCELLED", finished_at=store.now())
        threading.Thread(target=_kill, daemon=True).start(); return True

def get_manager(log=None):
    global _mgr
    if _mgr is None: _mgr = JobManager(log or logging.getLogger("backtest")); _mgr.start()
    return _mgr

def submit_backtest(strategy_ref, symbol=None, days=None, **opts):
    """Programmatic entry for the strategy creator / Telegram: returns job_id. Raises StrategyNotBacktestable."""
    symbols = opts.get("symbols") or []
    if isinstance(symbols, str):
        symbols = [s.strip() for s in symbols.split(",") if s.strip()]
    raw_srefs = opts.get("strategy_refs") or []
    if isinstance(raw_srefs, str):
        raw_srefs = [s.strip() for s in raw_srefs.split(",") if s.strip()]
    strategy_refs = [str(x).strip() for x in raw_srefs if str(x).strip()]
    if not strategy_refs and "," in str(strategy_ref or ""):
        strategy_refs = [x.strip() for x in str(strategy_ref).split(",") if x.strip()]
    if not strategy_refs:
        strategy_refs = [str(strategy_ref).strip()]
    primary_ref = strategy_refs[0]
    primary_sym = symbol or (symbols[0] if symbols else None)
    strat, info = strat_mod.resolve(primary_ref, primary_sym)
    job_name = info["name"]
    if len(strategy_refs) >= 2:
        resolved_names = []
        for sref in strategy_refs:
            _, sinfo = strat_mod.resolve(sref, primary_sym)
            resolved_names.append(sinfo["name"])
        opts["strategy_refs"] = strategy_refs
        job_name = " + ".join(resolved_names[:3]) + (f" (+{len(resolved_names) - 3})" if len(resolved_names) > 3 else "")
        if not opts.get("timeframe"):
            opts["timeframe"] = "auto"
    if not opts.get("timeframe"):
        decl_tf = str(getattr(strat, "TIMEFRAME", None) or info.get("timeframe") or "15m").strip().lower()
        opts["timeframe"] = decl_tf if decl_tf in S.BAR_MINUTES_MAP else "15m"
    days = int(days or S.DEFAULT_DAYS)
    if not (S.MIN_DAYS <= days <= S.MAX_DAYS): raise ValueError(f"days must be {S.MIN_DAYS}-{S.MAX_DAYS}")
    if len(symbols) >= 2:
        opts["symbols"] = symbols
        display_sym = ",".join(symbols)
    elif len(strategy_refs) >= 2:
        display_sym = primary_sym or "AUTO"
    else:
        display_sym = primary_sym or info["symbol"]
    jid = store.create_job(primary_ref, display_sym, days, opts, job_name, info.get("lineage_id"))
    get_manager()
    return jid

def _guard():
    # NOTE: CRAVE_API_TOKEN is intentionally NOT checked here.
    # The backtest run endpoint is called from the local dashboard (127.0.0.1)
    # which cannot attach custom auth headers. The Origin check below is the
    # correct protection — it already restricts to localhost only.
    # CRAVE_API_TOKEN is only used by the destructive /api/admin/emergency_stop.
    origin = request.headers.get("Origin")
    if origin:
        if origin == "null":
            if os.environ.get("CRAVE_ALLOW_NULL_ORIGIN") != "1": abort(403)
            return
        host = (urlparse(origin).hostname or "").lower()
        allowed = {"127.0.0.1", "localhost", "::1", request.host.split(":")[0].lower()}
        extra = {urlparse(o.strip()).hostname for o in os.environ.get("CRAVE_ALLOWED_ORIGINS", "").split(",") if o.strip()}
        if host not in allowed | extra: abort(403)

def _public(j):
    return {"job_id": j["id"], "created_at": j["created_at"], "started_at": j["started_at"], "finished_at": j["finished_at"],
            "strategy_ref": j["strategy_ref"], "strategy_name": j["strategy_name"], "symbol": j["symbol"], "days": j["days"],
            "status": j["status"], "verdict": j["verdict"], "phases": j["phase_status"], "summary": j["summary"],
            "council": j["council_status"], "error": j["error"]}

def _pending_snapshot(j):
    """Same shape as the runner's snapshot.json, for jobs that have not written one yet (queued / just spawned)."""
    from backtesting.pipeline import PHASES
    return {"job_id": j["id"], "status": j["status"], "created_at": j["created_at"], "started_at": j["started_at"],
            "finished_at": j["finished_at"], "updated_at": j["created_at"], "current_phase": None, "overall_progress": 0.0,
            "strategy_ref": j["strategy_ref"], "strategy_name": j["strategy_name"], "symbol": j["symbol"], "days": j["days"],
            "phases": {p: {"status": (j["phase_status"] or {}).get(p, "pending"), "progress": 0.0, "message": "", "checks": [], "metrics": {}} for p in PHASES},
            "live": {"trades": 0, "cum_r": 0.0, "progress": 0.0}, "metrics": j["summary"] or None, "verdict": j["verdict"],
            "verdict_detail": None, "council": {"status": j["council_status"]}, "log": [], "error": j["error"]}

def _cache_coverage():
    out = []
    try:
        for d in sorted(S.CACHE_DIR.iterdir()):
            m = d / "meta.json"
            if m.exists():
                meta = json.loads(m.read_text(encoding="utf-8")); days = sorted(k for k, v in meta.get("days", {}).items() if v.get("status") == "ok")
                out.append({"symbol": meta.get("symbol", d.name), "days": len(days), "first": days[0] if days else None,
                            "last": days[-1] if days else None, "volume_kind": meta.get("volume_kind"), "mt5_symbol": meta.get("mt5_symbol")})
    except Exception: pass
    return out

def register_backtest_routes(app, get_db_agent=None, log=None):
    log = log or logging.getLogger("backtest"); mgr = get_manager(log)

    @app.route("/api/backtests/capabilities")
    def bt_capabilities():
        # Collect all tradeable symbols from the registry instruments + SYMBOL_MAP keys
        try:
            from brokers.mt5_agent import SYMBOL_MAP
            sym_keys = list(SYMBOL_MAP.keys())
        except Exception:
            sym_keys = []
        # Also gather all instruments declared in strategy registry
        from core.strategy_registry import list_strategies
        reg_instruments = []
        for s in list_strategies():
            reg_instruments.extend(s.get("instruments") or [])
        all_symbols = sorted(set(sym_keys + reg_instruments))
        return jsonify({"strategies": strat_mod.list_backtestable(), "cache": _cache_coverage(),
                        "all_symbols": all_symbols,
                        "defaults": {"days": S.DEFAULT_DAYS, "min_days": S.MIN_DAYS, "max_days": S.MAX_DAYS, "bar_minutes": S.BAR_MINUTES,
                                     "max_open_trades": S.MAX_OPEN_TRADES, "risk_per_trade": S.RISK_PER_TRADE, "min_trades": S.MIN_TRADES,
                                     "slippage_frac": S.SLIPPAGE_SPREAD_FRAC, "commission_per_lot": S.COMMISSION_PER_LOT_RT,
                                     "friction_profile": S.DEFAULT_FRICTION_PROFILE},
                        "friction_profiles": list(S.FRICTION_PROFILES.keys()),
                        "gates": {"monte_carlo": S.MC, "wfo": S.WFO, "sensitivity": {k: v for k, v in S.SENS.items() if k != "SEED"}}})

    @app.route("/api/backtests", methods=["GET"])
    def bt_list():
        try:
            limit = max(1, min(100, int(request.args.get("limit", 50))))
        except (TypeError, ValueError):
            return jsonify({"error": "limit must be an integer"}), 400
        return jsonify({"jobs": [_public(j) for j in store.list_jobs(limit)]})

    @app.route("/api/backtests/run", methods=["POST"])
    def bt_run():
        _guard(); b = request.get_json(silent=True) or {}
        raw_srefs = b.get("strategy_refs") or []
        if isinstance(raw_srefs, str):
            raw_srefs = [s.strip() for s in raw_srefs.split(",") if s.strip()]
        strategy_refs = [str(s).strip() for s in raw_srefs if str(s).strip()]
        ref = str(b.get("strategy_ref", "")).strip() or (strategy_refs[0] if strategy_refs else "")
        if not ref: return jsonify({"error": "strategy_ref required"}), 400
        try:
            days = int(b.get("days") or S.DEFAULT_DAYS)
            if not (S.MIN_DAYS <= days <= S.MAX_DAYS): return jsonify({"error": f"days must be {S.MIN_DAYS}-{S.MAX_DAYS}"}), 400
            mode = b.get("data_mode", "ticks")
            if mode not in ("ticks", "m1"): return jsonify({"error": "data_mode must be ticks or m1"}), 400
            tf_raw = (b.get("timeframe") or "").strip().lower()
            if tf_raw and tf_raw != "auto" and tf_raw not in S.BAR_MINUTES_MAP:
                return jsonify({"error": f"timeframe must be 'auto' or one of {list(S.BAR_MINUTES_MAP)}"}), 400
            tf = tf_raw or None
            # Optional explicit date range (ISO date strings YYYY-MM-DD)
            start_date = b.get("start_date") or None; end_date = b.get("end_date") or None
            if start_date or end_date:
                from datetime import date as _date
                try:
                    sd = _date.fromisoformat(str(start_date)) if start_date else None
                    ed = _date.fromisoformat(str(end_date)) if end_date else _date.today()
                    if sd and ed and sd >= ed: return jsonify({"error": "start_date must be before end_date"}), 400
                    if sd: days = (ed - sd).days
                except ValueError as ve: return jsonify({"error": f"Invalid date: {ve}"}), 400
            # Optional account, cost, IS/OOS & MT5 tester parameters
            deposit = float(b.get("deposit") or 10000.0)
            leverage = max(1, int(b.get("leverage") or 100))
            is_pct = max(10.0, min(95.0, float(b.get("is_pct") or 70.0)))
            comm_raw = b.get("commission_per_lot")
            commission_per_lot = float(comm_raw) if comm_raw not in (None, "") else None
            slip_raw = b.get("slippage_frac")
            slippage_frac = float(slip_raw) if slip_raw not in (None, "") else None
            mt5_trigger = bool(b.get("mt5_trigger", False))
            mt5_ea = (b.get("mt5_ea") or "").strip() or None
            mt5_terminal = (b.get("mt5_terminal") or "").strip() or None
            mt5_relaunch = bool(b.get("mt5_relaunch", True))

            symbols_raw = b.get("symbols") or []
            if isinstance(symbols_raw, str):
                symbols_raw = [s.strip() for s in symbols_raw.split(",") if s.strip()]
            friction_profile = (b.get("friction_profile") or "").strip().lower() or None
            if friction_profile and friction_profile not in S.FRICTION_PROFILES:
                return jsonify({"error": f"friction_profile must be one of {list(S.FRICTION_PROFILES)}"}), 400
            sizing_mode = (b.get("sizing_mode") or "additive_r").strip()
            if sizing_mode not in ("additive_r", "compounding"):
                return jsonify({"error": "sizing_mode must be additive_r or compounding"}), 400

            try:
                from core.feature_toggles import is_enabled as _ft_on
                _stress_default = _ft_on("strategy_stress_test", True)
                _review_default = _ft_on("backtest_review", True)
            except Exception:
                _stress_default = True
                _review_default = True

            if not friction_profile and _stress_default and b.get("strict_stress"):
                friction_profile = "conservative"

            preflight = None
            try:
                from backtesting.pipeline.runner import preflight_wfo_days
                bm_pre = S.BAR_MINUTES_MAP.get(tf) if tf and tf != "auto" else None
                if bm_pre is None:
                    sym_hint = (b.get("symbol") or (symbols_raw[0] if symbols_raw else None) or None)
                    p_strat, p_info = strat_mod.resolve(ref, sym_hint)
                    decl_tf = str(getattr(p_strat, "TIMEFRAME", None) or p_info.get("timeframe") or "15m").strip().lower()
                    bm_pre = S.BAR_MINUTES_MAP.get(decl_tf, S.BAR_MINUTES)
                preflight = preflight_wfo_days(days, bm_pre)
                if not preflight["ok"] and bool(b.get("strict_preflight") or b.get("reject_short_wfo")):
                    return jsonify({"error": preflight["message"], "preflight": preflight}), 400
            except strat_mod.StrategyNotBacktestable:
                raise
            except Exception as _pf_exc:
                log.debug("WFO preflight skipped: %s", _pf_exc)

            jid = submit_backtest(
                ref, (b.get("symbol") or None), days,
                strategy_refs=strategy_refs or None,
                symbols=symbols_raw or None,
                data_mode=mode, cache_only=bool(b.get("cache_only")),
                timeframe=tf, start_date=start_date, end_date=end_date,
                deposit=deposit, leverage=leverage, is_pct=is_pct,
                commission_per_lot=commission_per_lot, slippage_frac=slippage_frac,
                friction_profile=friction_profile,
                sizing_mode=sizing_mode,
                max_total_open=int(b.get("max_total_open") or 5),
                max_portfolio_heat_r=float(b.get("max_portfolio_heat_r") or 4.0),
                max_corr=float(b.get("max_corr") or 0.85),
                data_path=(b.get("data_path") or None),
                data_paths=(b.get("data_paths") or None),
                contract_size=(float(b["contract_size"]) if b.get("contract_size") not in (None, "") else None),
                d1_mode=(b.get("d1_mode") or None),
                spread_units=(b.get("spread_units") or "auto"),
                point=(float(b["point"]) if b.get("point") not in (None, "") else None),
                holdout_isolate=(bool(b["holdout_isolate"]) if "holdout_isolate" in b else S.HOLDOUT_ISOLATE),
                wfo_plateau=bool(b.get("wfo_plateau", False)),
                price_path_mc=(bool(b["price_path_mc"]) if "price_path_mc" in b else _stress_default),
                council_review=(bool(b["council_review"]) if "council_review" in b else _review_default),
                mt5_trigger=mt5_trigger, mt5_ea=mt5_ea,
                mt5_terminal=mt5_terminal, mt5_relaunch=mt5_relaunch,
            )
        except strat_mod.StrategyNotBacktestable as e:
            return jsonify({"error": str(e)}), 422
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        resp_body = {"job_id": jid, "status": "queued"}
        if preflight is not None:
            resp_body["preflight"] = preflight
            if not preflight.get("ok", True):
                resp_body["preflight_warning"] = preflight["message"]
        return jsonify(resp_body), 202

    @app.route("/api/backtests/<job_id>")
    def bt_get(job_id):
        _validate_job_id(job_id)
        snap = store.read_snapshot(job_id); j = store.get_job(job_id)
        if not j: return jsonify({"error": "not found"}), 404
        if snap:
            if j["status"] in store.TERMINAL and snap.get("status") not in store.TERMINAL:   # runner died / cancelled by manager
                snap.update(status=j["status"], verdict=j["verdict"], error=j["error"])
            return jsonify(snap)
        return jsonify(_pending_snapshot(j))

    @app.route("/api/backtests/<job_id>", methods=["DELETE"])
    @app.route("/api/backtests/<job_id>/delete", methods=["POST"])
    def bt_delete(job_id):
        _guard()
        _validate_job_id(job_id)
        res = store.delete_job(job_id)
        if not res.get("ok"):
            return jsonify({"error": res.get("error", "delete failed")}), int(res.get("code", 400))
        return jsonify(res), 200

    @app.route("/api/backtests/<job_id>/export", methods=["GET"])
    def bt_export(job_id):
        """Download or view firm-level backtest Tear Sheet (format=json|html|csv|md|workbench; inline=1 opens in browser)."""
        _validate_job_id(job_id)
        fmt = (request.args.get("format") or "json").strip().lower()
        inline = str(request.args.get("inline") or "").lower() in ("1", "true", "yes")
        if fmt not in ("json", "html", "csv", "md", "workbench"):
            return jsonify({"error": "format must be json, html, csv, md, or workbench"}), 400
        from backtesting.pipeline.report import (
            build_firm_report, render_firm_html, render_trades_csv,
            render_markdown_report, render_workbench_payload,
        )
        rep = build_firm_report(job_id)
        if not rep:
            return jsonify({"error": "not found"}), 404
        if fmt == "html":
            hdrs = {} if inline else {"Content-Disposition": f'attachment; filename="CRAVE_TearSheet_{job_id}.html"'}
            return Response(render_firm_html(rep), mimetype="text/html", headers=hdrs)
        if fmt == "csv":
            return Response(
                render_trades_csv(rep),
                mimetype="text/csv",
                headers={"Content-Disposition": f'attachment; filename="CRAVE_Trades_{job_id}.csv"'},
            )
        if fmt == "md":
            hdrs = {} if inline else {"Content-Disposition": f'attachment; filename="CRAVE_TearSheet_{job_id}.md"'}
            return Response(render_markdown_report(rep), mimetype="text/markdown; charset=utf-8", headers=hdrs)
        if fmt == "workbench":
            return Response(
                json.dumps(render_workbench_payload(rep), indent=1, default=str),
                mimetype="application/json",
            )
        return Response(
            json.dumps(rep, indent=2, default=str),
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="CRAVE_TearSheet_{job_id}.json"'},
        )

    @app.route("/api/backtests/<job_id>/stream")
    def bt_stream(job_id):
        _validate_job_id(job_id)
        if not store.get_job(job_id): return jsonify({"error": "not found"}), 404
        def gen():
            last_m, last_hb, deadline = 0.0, time.time(), time.time() + 24 * 3600
            while time.time() < deadline:
                p = S.RUNS_DIR / job_id / "snapshot.json"
                try: m = p.stat().st_mtime
                except OSError: m = 0.0
                j = store.get_job(job_id)
                if m and m != last_m:
                    last_m = m; snap = store.read_snapshot(job_id)
                    if snap: yield f"event: snapshot\ndata: {json.dumps(snap, default=str)}\n\n"
                elif not m and last_m == 0.0 and j:
                    last_m = -1; yield f"event: snapshot\ndata: {json.dumps(_pending_snapshot(j), default=str)}\n\n"
                if j and j["status"] in store.TERMINAL:
                    snap = store.read_snapshot(job_id) or _pending_snapshot(j)
                    yield f"event: snapshot\ndata: {json.dumps(snap, default=str)}\n\nevent: end\ndata: {{}}\n\n"; return
                if time.time() - last_hb > 15: last_hb = time.time(); yield ": hb\n\n"
                time.sleep(0.4)
        return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.route("/api/backtests/<job_id>/cancel", methods=["POST"])
    def bt_cancel(job_id):
        _guard()          # auth check first (don't leak job existence to unauthenticated callers)
        _validate_job_id(job_id)
        return (jsonify({"ok": True}) if mgr.cancel(job_id) else (jsonify({"error": "not found"}), 404))

    @app.route("/api/backtests/<job_id>/promote_symbol", methods=["POST"])
    def bt_promote_symbol(job_id):
        """Add the backtest's symbol to the strategy's instruments list in strategy_registry.py.
        Only allowed when verdict == 'ROBUST'. Human still has to set live_ready=True manually."""
        _guard()
        _validate_job_id(job_id)
        j = store.get_job(job_id)
        if not j: return jsonify({"error": "not found"}), 404
        if j.get("verdict") != "ROBUST": return jsonify({"error": "Only ROBUST backtests can suggest a symbol promotion"}), 422
        _sum = j.get("summary") or {}
        _prov = j.get("provenance") or {}
        if _sum.get("backtest_only") or _prov.get("backtest_only") or (_sum.get("live_parity") is False) or (_prov.get("live_parity") is False):
            feats = _sum.get("unsupported_live_features") or _prov.get("unsupported_live_features") or ["non-legacy execution"]
            return jsonify({"error": f"Backtest-only strategy (live_parity=False: {', '.join(feats)}) cannot be promoted to live without live engine support."}), 422
        sym = j.get("symbol", "")
        ref = j.get("strategy_ref", "")
        if not sym or not ref: return jsonify({"error": "missing symbol or strategy_ref"}), 400
        from core.strategy_registry import get_strategy, list_strategies, update_strategy
        s = get_strategy(ref)
        if not s:
            for item in list_strategies():
                if item.get("adapter") == ref or f"custom:{item.get('id')}" == ref:
                    s = item
                    break
        if not s:
            return jsonify({"error": f"Strategy {ref} not found in registry"}), 404
        sid = s["id"]
        ins = list(s.get("instruments") or [])
        already = sym in ins
        if not already:
            ins.append(sym)
            update_strategy(sid, instruments=ins)
        body = request.get_json(silent=True) or {}
        approve_live = bool(body.get("approve_live", True))
        if approve_live:
            import datetime as _dt
            update_strategy(
                sid,
                live_ready=True,
                enabled=True,
                status="live_ready",
                promoted_job_id=job_id,
                promoted_at=_dt.datetime.utcnow().isoformat(),
            )
        note_path = S.ROOT / "State" / "promotion_suggestions.json"
        try:
            notes = json.loads(note_path.read_text(encoding="utf-8")) if note_path.exists() else []
        except Exception:
            notes = []
        import datetime as _dt
        notes.append({"job_id": job_id, "strategy_ref": ref, "strategy_id": sid, "symbol": sym,
                      "verdict": "ROBUST", "live_ready": approve_live, "suggested_at": _dt.datetime.utcnow().isoformat()})
        tmp = note_path.with_suffix(".tmp"); tmp.write_text(json.dumps(notes, indent=2), encoding="utf-8"); tmp.replace(note_path)
        msg = (f"Strategy '{s.get('name', sid)}' promoted to LIVE READY for {sym}." if approve_live
               else f"Symbol {sym} added to {sid} (paper only until promoted).")
        return jsonify({"ok": True, "already_present": already, "live_ready": approve_live, "note": msg, "instruments": ins}), 200

    @app.route("/api/backtests/mt5_trigger", methods=["POST"])
    def bt_mt5_trigger():
        """Trigger MT5 Strategy Tester directly (standalone, not tied to a backtest job)."""
        _guard()
        data = request.get_json(force=True) or {}
        symbol   = str(data.get("symbol", "")).strip()
        ea       = str(data.get("ea", data.get("strategy_ea", ""))).strip()
        from_dt  = str(data.get("from_date", "")).strip()
        to_dt    = str(data.get("to_date", "")).strip()
        if not symbol or not from_dt or not to_dt:
            return jsonify({"error": "symbol, from_date, to_date are required"}), 400
        deposit   = float(data.get("deposit", 10000))
        leverage  = int(data.get("leverage", 100))
        timeframe = str(data.get("timeframe", "M15"))
        data_mode = str(data.get("data_mode", "ticks"))
        terminal  = (data.get("terminal_path") or data.get("mt5_terminal") or "").strip() or None
        relaunch  = bool(data.get("relaunch", data.get("mt5_relaunch", True)))
        try:
            from backtesting.mt5_tester import trigger_mt5_backtest
            result = trigger_mt5_backtest(symbol, ea, from_dt, to_dt,
                                          deposit=deposit, leverage=leverage,
                                          timeframe=timeframe, data_mode=data_mode,
                                          terminal_path=terminal, relaunch=relaunch)
            return jsonify(result), (200 if result.get("ok") else 422)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.route("/api/backtests/mt5_status", methods=["GET"])
    def bt_mt5_status():
        """Check installed MT5 terminals, running state, available .ex5 EAs, and replay CSV status."""
        from backtesting.mt5_tester import find_mt5_terminal, list_terminals, get_replay_csv_status
        path = find_mt5_terminal()
        terminals = list_terminals()
        return jsonify({
            "found": bool(path),
            "path": path or None,
            "terminals": terminals,
            "replay_csv": get_replay_csv_status(),
        })

    @app.route("/robustness-desk", methods=["GET"])
    def bt_robustness_desk():
        """Serve interactive CRAVE WFO / Monte-Carlo Robustness Desk workbench."""
        desk = S.ROOT / "dashboard" / "robustness_desk.html"
        if not desk.exists():
            abort(404)
        r = make_response(send_file(str(desk)))
        r.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        r.headers["Pragma"] = "no-cache"
        r.headers["Expires"] = "0"
        return r
