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
import hashlib, hmac, inspect, json, logging, math, os, re, secrets, subprocess, sys, threading, time
from urllib.parse import urlparse
from flask import Response, abort, jsonify, make_response, request, send_file
from backtesting.pipeline import settings as S, store
from backtesting.pipeline import strategies as strat_mod

_mgr = None
_PROMO_LOCK = threading.Lock()


def _load_or_create_local_ui_token() -> str:
    """Persist localhost UI CSRF token across server restarts so open browser tabs stay valid."""
    try:
        tok_file = S.ROOT / "State" / ".ui_csrf_token"
        if tok_file.exists():
            existing = tok_file.read_text(encoding="utf-8").strip()
            if len(existing) >= 24:
                return existing
        tok = secrets.token_urlsafe(32)
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        tok_file.write_text(tok, encoding="utf-8")
        return tok
    except Exception:
        return secrets.token_urlsafe(32)


_LOCAL_UI_CSRF_TOKEN = _load_or_create_local_ui_token()


def get_local_ui_token() -> str:
    """Return the per-process ephemeral UI CSRF token (never the admin .env CRAVE_API_TOKEN)."""
    return _LOCAL_UI_CSRF_TOKEN


def is_valid_local_ui_token(tok: str, remote_addr: str = "") -> bool:
    """Accept the ephemeral UI token strictly for localhost browser requests."""
    remote = (remote_addr or "").split(":")[0].lower()
    if remote not in {"127.0.0.1", "::1", "localhost"}:
        return False
    return bool(tok) and hmac.compare_digest(str(tok), _LOCAL_UI_CSRF_TOKEN)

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
            for j in store.list_jobs(500):                      # runners spawned by another process that died
                if j["status"] == "running" and j["id"] not in self.procs and store.job_age_s(j) > 120:
                    store.update_job(jid=j["id"], status="failed", verdict="ERROR", finished_at=store.now(), error="runner stopped unexpectedly")
            queued = sorted([j for j in store.list_jobs(500) if j["status"] == "queued"], key=lambda j: j["created_at"])
            if queued and store.claim_job(queued[0]["id"]):    # atomic: at most one runner system-wide
                self._spawn(queued[0]["id"])

    def _spawn(self, jid):
        kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(S.ROOT) + os.pathsep + os.environ.get("PYTHONPATH", "")}
        with open(store.job_dir(jid) / "runner.log", "a", encoding="utf-8") as logf:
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
            with self.lock:
                p = self.procs.get(jid)
                if p and p.poll() is None:
                    p.terminate()
                    j_cur = store.get_job(jid)
                    if j_cur and j_cur.get("status") not in store.TERMINAL:
                        store.update_job(jid, status="cancelled", verdict="CANCELLED", finished_at=store.now())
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
        # Prefer per-symbol preset timeframe (info["timeframe"]) before strategy class default
        decl_tf = str(info.get("timeframe") or getattr(strat, "TIMEFRAME", None) or "15m").strip().lower()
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

def _allowed_hosts() -> set[str]:
    allowed = {"127.0.0.1", "localhost", "::1"}
    req_host = (request.host or "").split(":")[0].lower()
    if req_host:
        allowed.add(req_host)
    for o in os.environ.get("CRAVE_ALLOWED_ORIGINS", "").split(","):
        s = o.strip()
        if not s:
            continue
        parsed_host = (urlparse(s).hostname or s.split(":")[0]).strip().lower()
        if parsed_host:
            allowed.add(parsed_host)
    return allowed


def _guard():
    expected = os.environ.get("CRAVE_API_TOKEN", "").strip()
    tok = str(request.headers.get("X-CRAVE-Token", "") or "")
    if expected:
        ok_env = bool(tok) and hmac.compare_digest(tok, expected)
        ok_ui = is_valid_local_ui_token(tok, request.remote_addr or "")
        if not (ok_env or ok_ui):
            abort(403)

    allowed = _allowed_hosts()
    origin = request.headers.get("Origin")
    if origin:
        if origin == "null":
            if os.environ.get("CRAVE_ALLOW_NULL_ORIGIN") != "1":
                abort(403)
            return
        host = (urlparse(origin).hostname or "").lower()
        if not host or host not in allowed:
            abort(403)
        return

    referer = request.headers.get("Referer")
    if referer:
        ref_host = (urlparse(referer).hostname or "").lower()
        if not ref_host or ref_host not in allowed:
            abort(403)
        return

    remote = (request.remote_addr or "").split(":")[0].lower()
    if remote not in {"127.0.0.1", "::1", "localhost"}:
        if not (expected and tok and hmac.compare_digest(tok, expected)):
            abort(403)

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
        # Also gather all instruments and per-symbol preset metadata from strategy registry
        from core.strategy_registry import list_strategies
        reg_list = list_strategies()
        reg_instruments = []
        reg_by_id = {}
        for s in reg_list:
            reg_instruments.extend(s.get("instruments") or [])
            sid = str(s.get("id") or "")
            if sid:
                reg_by_id[sid] = s
                reg_by_id[f"custom:{sid}"] = s
                if s.get("adapter"):
                    reg_by_id[str(s["adapter"])] = s
        all_symbols = sorted(set(sym_keys + reg_instruments))
        bt_strats = strat_mod.list_backtestable()
        for item in bt_strats:
            sdef = reg_by_id.get(str(item.get("ref") or "")) or reg_by_id.get(str(item.get("id") or ""))
            if not sdef:
                continue
            pbs = sdef.get("params_by_symbol") if isinstance(sdef.get("params_by_symbol"), dict) else {}
            sym_tfs = {}
            sym_risk = {}
            for sk, pcfg in pbs.items():
                if not isinstance(pcfg, dict):
                    continue
                if pcfg.get("timeframe"):
                    sym_tfs[sk] = str(pcfg["timeframe"]).strip().lower()
                pp = pcfg.get("params") if isinstance(pcfg.get("params"), dict) else {}
                if pp.get("RiskPercent") is not None:
                    try:
                        sym_risk[sk] = float(pp["RiskPercent"])
                    except (TypeError, ValueError):
                        pass
            item["symbol_timeframes"] = sym_tfs
            item["symbol_risk_pct"] = sym_risk
            item["has_mql5"] = bool(sdef.get("mql5_file") or sdef.get("mql5_source"))
        return jsonify({"strategies": bt_strats, "cache": _cache_coverage(),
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
            if not math.isfinite(deposit) or deposit <= 0:
                return jsonify({"error": "deposit must be a positive finite number"}), 400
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
            engine_mode = (b.get("engine_mode") or "crave").strip().lower()
            if engine_mode not in ("crave", "mt5_native"):
                return jsonify({"error": "engine_mode must be crave or mt5_native"}), 400
            risk_raw = b.get("risk_per_trade")
            risk_per_trade = None
            if risk_raw not in (None, ""):
                risk_per_trade = float(risk_raw)
                if not math.isfinite(risk_per_trade) or risk_per_trade <= 0:
                    return jsonify({"error": "risk_per_trade must be positive"}), 400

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
                    decl_tf = str(p_info.get("timeframe") or getattr(p_strat, "TIMEFRAME", None) or "15m").strip().lower()
                    bm_pre = S.BAR_MINUTES_MAP.get(decl_tf, S.BAR_MINUTES)
                preflight = preflight_wfo_days(days, bm_pre)
                if not preflight["ok"] and bool(b.get("strict_preflight") or b.get("reject_short_wfo")):
                    return jsonify({"error": preflight["message"], "preflight": preflight}), 400
            except strat_mod.StrategyNotBacktestable:
                raise
            except Exception as _pf_exc:
                log.warning("WFO preflight failed: %s", _pf_exc)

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
                engine_mode=engine_mode,
                risk_per_trade=risk_per_trade,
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
            hdrs = {"Cache-Control": "no-store"} if inline else {
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="CRAVE_TearSheet_{job_id}.html"',
            }
            return Response(render_firm_html(rep), mimetype="text/html; charset=utf-8", headers=hdrs)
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
        try:
            since_seq = int(request.args.get("since") or request.headers.get("Last-Event-ID") or 0)
        except (TypeError, ValueError):
            since_seq = 0
        def gen():
            last_sig, last_hb, deadline = None, time.time(), time.time() + 24 * 3600
            ev_offset = 0
            last_seq = since_seq
            sent_pending = False
            ev_path = S.RUNS_DIR / job_id / "events.jsonl"
            snap_path = S.RUNS_DIR / job_id / "snapshot.json"
            while time.time() < deadline:
                if ev_path.exists():
                    try:
                        with open(ev_path, "r", encoding="utf-8", errors="ignore") as ef:
                            ef.seek(ev_offset)
                            chunk = ef.read()
                            ev_offset = ef.tell()
                        for ln in chunk.splitlines():
                            if not ln.strip():
                                continue
                            try:
                                ev_obj = json.loads(ln)
                                seq = int(ev_obj.get("seq") or 0)
                            except Exception:
                                continue
                            if seq > last_seq:
                                last_seq = seq
                                ev_type = str(ev_obj.get("type") or "event")
                                yield f"id: {seq}\nevent: {ev_type}\ndata: {json.dumps(ev_obj, default=str)}\n\n"
                    except OSError:
                        pass
                try:
                    st_stat = snap_path.stat()
                    sig = (getattr(st_stat, "st_mtime_ns", int(st_stat.st_mtime * 1e9)), st_stat.st_size)
                except OSError:
                    sig = None
                j = store.get_job(job_id)
                if sig is not None and sig != last_sig:
                    last_sig = sig; snap = store.read_snapshot(job_id)
                    if snap:
                        if j and j["status"] in store.TERMINAL and snap.get("status") not in store.TERMINAL:
                            snap.update(status=j["status"], verdict=j["verdict"], error=j["error"])
                        yield f"event: snapshot\ndata: {json.dumps(snap, default=str)}\n\n"
                elif sig is None and not sent_pending and j:
                    sent_pending = True; yield f"event: snapshot\ndata: {json.dumps(_pending_snapshot(j), default=str)}\n\n"
                if j and j["status"] in store.TERMINAL:
                    snap = store.read_snapshot(job_id) or _pending_snapshot(j)
                    if snap.get("status") not in store.TERMINAL:
                        snap.update(status=j["status"], verdict=j["verdict"], error=j["error"])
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
        """Add the backtest's symbol to the strategy's instruments list and optionally mark live_ready.
        Requires completed status, verdict == 'ROBUST', live_parity == True, holdout_status == 'PASS',
        and matching current code_hash + resolved params.
        """
        _guard()
        _validate_job_id(job_id)
        j = store.get_job(job_id)
        if not j: return jsonify({"error": "not found"}), 404
        if j.get("status") != "completed" or j.get("verdict") != "ROBUST":
            return jsonify({"error": "Only completed ROBUST backtests can suggest a symbol promotion"}), 422
        _sum = j.get("summary") or {}
        snap = store.read_snapshot(job_id) or {}
        _prov = j.get("provenance") or snap.get("provenance") or {}
        if not _prov:
            _prov_path = store.job_dir(job_id) / "provenance.json"
            if _prov_path.exists():
                try:
                    _prov = json.loads(_prov_path.read_text(encoding="utf-8"))
                except Exception:
                    _prov = {}
        if _sum.get("backtest_only") or _prov.get("backtest_only") or (_sum.get("live_parity") is False) or (_prov.get("live_parity") is False):
            feats = _sum.get("unsupported_live_features") or _prov.get("unsupported_live_features") or ["non-legacy execution"]
            return jsonify({"error": f"Backtest-only strategy (live_parity=False: {', '.join(feats)}) cannot be promoted to live without live engine support."}), 422
        if _sum.get("validation_level") == "portfolio_partial":
            return jsonify({"error": "Portfolio partial backtests cannot be promoted directly; run full single-asset validation."}), 422
        ho_status = _sum.get("holdout_status") or (snap.get("holdout") or {}).get("status") or ((snap.get("metrics") or {}).get("holdout_status"))
        if ho_status != "PASS":
            return jsonify({"error": f"Frozen holdout must PASS before live promotion (holdout_status={ho_status or 'MISSING'})."}), 422
        sym = j.get("symbol", "")
        ref = j.get("strategy_ref", "")
        if not sym or not ref: return jsonify({"error": "missing symbol or strategy_ref"}), 400
        from core.strategy_registry import get_strategy, get_symbol_preset, get_symbol_preset_key, list_strategies, update_strategy, upsert_symbol_preset
        s = get_strategy(ref)
        if not s:
            for item in list_strategies():
                if item.get("adapter") == ref or f"custom:{item.get('id')}" == ref or f"custom:{item.get('id')}" == f"custom:{ref}":
                    s = item
                    break
        if not s:
            return jsonify({"error": f"Strategy {ref} not found in registry"}), 404

        # Verify strategy code_hash + resolved params match the backtest provenance
        try:
            resolve_ref = s.get("adapter") or ref
            strat_obj, _ = strat_mod.resolve(resolve_ref, sym)
            try:
                src = inspect.getsource(type(strat_obj))
                cur_code_hash = hashlib.sha256(src.encode("utf-8", errors="replace")).hexdigest()[:16]
            except Exception:
                cur_code_hash = hashlib.sha256(type(strat_obj).__qualname__.encode("utf-8")).hexdigest()[:16]
            cur_params = dict(getattr(strat_obj, "params", {}) or {})
        except Exception as exc:
            return jsonify({"error": f"Strategy resolution failed for promotion check: {exc}"}), 422

        prov_ch = _prov.get("code_hash")
        if not prov_ch or prov_ch != cur_code_hash:
            return jsonify({"error": "Strategy code changed since backtest job (code_hash mismatch); re-run backtest before promoting."}), 422
        prov_params = _prov.get("resolved_strategy_params")
        if prov_params is None or store._hash_obj(prov_params) != store._hash_obj(cur_params):
            return jsonify({"error": "Strategy parameters changed since backtest job; re-run backtest before promoting."}), 422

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
            now_iso = _dt.datetime.utcnow().isoformat()
            pbs = s.get("params_by_symbol") if isinstance(s.get("params_by_symbol"), dict) else None
            if pbs:
                pkey = get_symbol_preset_key(s, sym) or sym
                preset = get_symbol_preset(s, sym) or {}
                preset_tf = str(preset.get("timeframe") or "").strip().lower()
                prov_tf = str(_prov.get("timeframe") or "").strip().lower()
                if preset_tf and prov_tf and preset_tf != prov_tf:
                    return jsonify({"error": f"Job timeframe '{prov_tf}' does not match preset timeframe '{preset_tf}' for {sym}."}), 422
                upsert_symbol_preset(sid, pkey, {
                    "live_ready": True, "enabled": True, "status": "live_ready",
                    "promoted_job_id": job_id, "promoted_at": now_iso,
                })
            else:
                update_strategy(
                    sid,
                    live_ready=True,
                    enabled=True,
                    status="live_ready",
                    promoted_job_id=job_id,
                    promoted_at=now_iso,
                )
        from config.config import STATE_DIR as _CFG_STATE_DIR
        note_path = _CFG_STATE_DIR / "promotion_suggestions.json"
        import datetime as _dt
        with _PROMO_LOCK:
            try:
                notes = json.loads(note_path.read_text(encoding="utf-8")) if note_path.exists() else []
            except Exception:
                notes = []
            notes.append({"job_id": job_id, "strategy_ref": ref, "strategy_id": sid, "symbol": sym,
                          "verdict": "ROBUST", "holdout_status": ho_status, "live_ready": approve_live,
                          "suggested_at": _dt.datetime.utcnow().isoformat()})
            note_path.parent.mkdir(parents=True, exist_ok=True)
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
