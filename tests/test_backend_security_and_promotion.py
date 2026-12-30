"""Real integration tests for backend security, CORS/SSE isolation, promotion gates, and route fixes."""
from __future__ import annotations

import hashlib
import json
import pathlib
import queue
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_stream_cors_restricted_and_backpressure_cleanup(monkeypatch):
    import quant_server as qs

    client = qs.app.test_client()

    # Untrusted origin and null origin must be rejected (403)
    assert client.get("/api/stream", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/api/stream", headers={"Origin": "null"}).status_code == 403

    # Full client queue must be removed and woken with None sentinel so generator exits
    full_q = queue.Queue(maxsize=2)
    full_q.put_nowait("old1")
    full_q.put_nowait("old2")
    with qs._sse_lock:
        qs._sse_clients.append(full_q)
    try:
        qs._sse_broadcast("heartbeat", {"ok": True})
        with qs._sse_lock:
            assert full_q not in qs._sse_clients
        drained = []
        while not full_q.empty():
            drained.append(full_q.get_nowait())
        assert None in drained
    finally:
        with qs._sse_lock:
            if full_q in qs._sse_clients:
                qs._sse_clients.remove(full_q)

    # Trusted localhost origin reflects specific Origin (never wildcard *)
    with qs._sse_lock:
        qs._sse_clients.clear()
    # Trigger immediate end by enqueuing None right after subscription via a helper thread
    def _close_clients():
        time.sleep(0.05)
        with qs._sse_lock:
            for cq in list(qs._sse_clients):
                cq.put_nowait(None)

    t = threading.Thread(target=_close_clients, daemon=True)
    t.start()
    r_ok = client.get("/api/stream", headers={"Origin": "http://127.0.0.1:8765"})
    t.join(timeout=2)
    assert r_ok.status_code == 200
    assert r_ok.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:8765"
    assert r_ok.headers.get("Access-Control-Allow-Origin") != "*"


def test_mutation_guards_enforce_crave_api_token_and_referer(monkeypatch):
    import quant_server as qs
    from core import backtest_endpoints as be
    from flask import Flask

    # Set token: tokenless localhost requests (even without Origin/Referer) MUST get 403
    monkeypatch.setenv("CRAVE_API_TOKEN", "top-secret-token")
    client = qs.app.test_client()

    for path in ("/api/strategies/create", "/api/backtests/run", "/api/execution/close"):
        r_no_tok = client.post(path, json={})
        assert r_no_tok.status_code == 403, f"{path} allowed tokenless localhost POST"
        r_loc_orig = client.post(path, json={}, headers={"Origin": "http://127.0.0.1:8765"})
        assert r_loc_orig.status_code == 403, f"{path} allowed localhost Origin without token"
        r_bad_tok = client.post(path, json={}, headers={"X-CRAVE-Token": "wrong"})
        assert r_bad_tok.status_code == 403

    # Valid token passes guard (reaching route-level 400 validation)
    r_ok = client.post("/api/strategies/create", json={}, headers={"X-CRAVE-Token": "top-secret-token"})
    assert r_ok.status_code == 400

    # Standalone backtest blueprint _guard() also enforces token + Referer
    bt_app = Flask(__name__)
    be.register_backtest_routes(bt_app)
    bt_client = bt_app.test_client()
    assert bt_client.post("/api/backtests/run", json={}).status_code == 403
    assert bt_client.post("/api/backtests/run", json={}, headers={"X-CRAVE-Token": "top-secret-token"}).status_code == 400

    monkeypatch.delenv("CRAVE_API_TOKEN", raising=False)
    assert bt_client.post("/api/backtests/run", json={}, headers={"Referer": "https://evil.example/x"}).status_code == 403
    assert bt_client.post("/api/backtests/run", json={}, environ_base={"REMOTE_ADDR": "203.0.113.9"}).status_code == 403


def test_forge_and_council_sse_concurrent_consumers_do_not_steal_events(monkeypatch):
    import quant_server as qs
    from intelligence.council_v2 import council_server as cs

    # 1) Strategy Forge concurrent SSE listeners
    with qs._forge_lock:
        qs._forge_runs["frg_test_multi"] = {
            "run_id": "frg_test_multi",
            "status": "completed",
            "events": [
                {"run_id": "frg_test_multi", "stage": "architect_start"},
                {"run_id": "frg_test_multi", "stage": "completed", "result": {"ok": True}},
            ],
            "_subs": [],
        }
    try:
        c = qs.app.test_client()
        b1 = c.get("/api/strategies/forge_stream/frg_test_multi").get_data(as_text=True)
        b2 = c.get("/api/strategies/forge_stream/frg_test_multi").get_data(as_text=True)
        assert '"stage": "architect_start"' in b1 and '"stage": "completed"' in b1
        assert '"stage": "architect_start"' in b2 and '"stage": "completed"' in b2
    finally:
        with qs._forge_lock:
            qs._forge_runs.pop("frg_test_multi", None)

    # 2) Council stream proxy concurrent SSE listeners
    with cs._assess_lock:
        cs._assess_runs["ccl_test_multi"] = {
            "run_id": "ccl_test_multi",
            "status": "completed",
            "events": [{"run_id": "ccl_test_multi", "stage": "brief_ready"}],
            "result": {"recommendation": "hold"},
            "_queue": queue.Queue(),
        }
    try:
        c = qs.app.test_client()
        c1 = c.get("/api/council/stream/ccl_test_multi").get_data(as_text=True)
        c2 = c.get("/api/council/stream/ccl_test_multi").get_data(as_text=True)
        assert '"stage": "brief_ready"' in c1 and '"stage": "completed"' in c1
        assert '"stage": "brief_ready"' in c2 and '"stage": "completed"' in c2
    finally:
        with cs._assess_lock:
            cs._assess_runs.pop("ccl_test_multi", None)


def test_promotion_gates_enforce_completed_holdout_and_code_params_match(tmp_path, monkeypatch):
    import quant_server as qs
    from backtesting.pipeline import settings as S, store, strategies as strat_mod
    from core import backtest_endpoints as be, strategy_registry as sr

    monkeypatch.delenv("CRAVE_API_TOKEN", raising=False)
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_promo.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(S, "ROOT", tmp_path)
    monkeypatch.setattr(sr, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(sr, "LEGACY_CANDIDATES_FILE", tmp_path / "candidates.json")

    strat_src = """
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class PromoGateStrat(Strategy):
    key = "promo_gate_strat"
    TIMEFRAME = "15m"
    INSTRUMENTS = ("EURUSD=X",)
    PARAMS = (ParamSpec("period", 10, 5, 30, 1, "int"),)
    def generate(self, df: pd.DataFrame) -> Signals:
        return Signals.empty(len(df))
"""
    cid = "custom_secpromo1"
    custom_py = ROOT / "backtesting" / "strategies_custom" / f"{cid}.py"
    custom_py.write_text(strat_src, encoding="utf-8")
    try:
        sr.add_strategy({
            "id": cid,
            "name": "Promo Gate Strat",
            "adapter": f"custom:{cid}",
            "py_file": str(custom_py),
            "timeframe": "15m",
            "instruments": ["EURUSD=X"],
            "params": {"period": 10},
            "enabled": True,
            "live_ready": False,
        })
        inst, _ = strat_mod.resolve(f"custom:{cid}", "EURUSD=X")
        code_hash = hashlib.sha256(type(inst).__qualname__.encode("utf-8")).hexdigest()[:16]
        params_snap = dict(inst.params)

        # 1) Create a valid completed ROBUST job with holdout PASS, then bury it behind >205 newer failed jobs
        good_jid = store.create_job(f"custom:{cid}", "EURUSD=X", 180, {"timeframe": "15m"}, name="Promo")
        store.update_job(
            good_jid,
            status="completed",
            verdict="ROBUST",
            summary={"live_parity": True, "holdout_status": "PASS", "validation_level": "full"},
            provenance={"live_parity": True, "timeframe": "15m", "code_hash": code_hash, "resolved_strategy_params": params_snap},
        )
        # Job with ROBUST verdict but missing holdout PASS must be blocked
        bad_ho_jid = store.create_job(f"custom:{cid}", "EURUSD=X", 180, {"timeframe": "15m"}, name="PromoNoHO")
        store.update_job(
            bad_ho_jid,
            status="completed",
            verdict="ROBUST",
            summary={"live_parity": True, "holdout_status": "INCONCLUSIVE"},
            provenance={"live_parity": True, "timeframe": "15m", "code_hash": code_hash, "resolved_strategy_params": params_snap},
        )
        # Job with non-completed status must be blocked
        bad_st_jid = store.create_job(f"custom:{cid}", "EURUSD=X", 180, {"timeframe": "15m"}, name="PromoRun")
        store.update_job(
            bad_st_jid,
            status="running",
            verdict="ROBUST",
            summary={"live_parity": True, "holdout_status": "PASS"},
            provenance={"live_parity": True, "timeframe": "15m", "code_hash": code_hash, "resolved_strategy_params": params_snap},
        )

        client = qs.app.test_client()
        assert client.post(f"/api/backtests/{bad_ho_jid}/promote_symbol").status_code == 422
        assert client.post(f"/api/backtests/{bad_st_jid}/promote_symbol").status_code == 422

        # Mutate strategy params -> stale code/params check must block good_jid (422)
        sr.update_strategy(cid, params={"period": 20})
        assert client.post(f"/api/backtests/{good_jid}/promote_symbol").status_code == 422
        assert client.post(f"/api/strategies/{cid}/promote_live").status_code == 422

        # Restore params, bury good_jid under 210 failed jobs to verify list_jobs(200) truncation is gone
        sr.update_strategy(cid, params={"period": 10})
        with store._lock, store.conn() as c:
            for idx in range(210):
                c.execute(
                    "INSERT INTO jobs(id,created_at,strategy_ref,strategy_name,symbol,days,status,verdict,phase_status,summary,params,lineage_id,council_status,provenance) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"bt_20990101_000000_{idx:04x}", "2099-01-01T00:00:00Z", f"custom:{cid}", "Noise", "EURUSD=X", 30,
                     "failed", "FAILED", "{}", "{}", "{}", cid, "not_needed", "{}"),
                )

        # Now api_strategy_promote_live must still find good_jid beyond 200 rows and succeed!
        r_prom = client.post(f"/api/strategies/{cid}/promote_live")
        assert r_prom.status_code == 200
        assert r_prom.get_json()["job_id"] == good_jid
        assert sr.is_live_ready(cid) is True

        # Reset and verify bt_promote_symbol succeeds cleanly and detects code_hash change
        sr.update_strategy(cid, live_ready=False)
        r_sym = client.post(f"/api/backtests/{good_jid}/promote_symbol")
        assert r_sym.status_code == 200
        assert sr.is_live_ready(cid) is True

        # Edit code on disk -> code_hash mismatch blocks promotion
        sr.update_strategy(cid, live_ready=False)
        custom_py.write_text(strat_src.replace("10, 5, 30", "12, 5, 30"), encoding="utf-8")
        assert client.post(f"/api/backtests/{good_jid}/promote_symbol").status_code == 422
    finally:
        custom_py.unlink(missing_ok=True)


def test_broken_routes_options_markets_legacy_close_preset_upload_and_unlock_live(tmp_path, monkeypatch):
    import quant_server as qs
    from core import account_endpoints as aep, strategy_registry as sr
    from core.database_manager import DatabaseManager

    monkeypatch.delenv("CRAVE_API_TOKEN", raising=False)
    monkeypatch.setattr(sr, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(sr, "LEGACY_CANDIDATES_FILE", tmp_path / "candidates.json")

    db = DatabaseManager(db_path=str(tmp_path / "routes.db"))
    try:
        # 1) /api/options queries real schema (close_time IS NULL) without OperationalError
        db.save_trade({
            "trade_id": "OPT1", "symbol": "NIFTY25JAN24000CE", "direction": "buy",
            "entry_price": 120.0, "stop_loss": 80.0, "lot_size": 50.0,
            "open_time": "2026-12-29T09:30:00Z", "close_time": None,
        })
        monkeypatch.setattr(qs, "_db", db)
        monkeypatch.setattr(qs, "get_db_agent", lambda: db)
        monkeypatch.setitem(qs._opts_cache, "ts", 0)
        monkeypatch.setitem(qs._opts_cache, "data", None)
        monkeypatch.setattr(qs, "_fetch_nse_chain", lambda sym, spot: {"available": False, "symbol": sym})

        client = qs.app.test_client()
        r_opt = client.get("/api/options")
        assert r_opt.status_code == 200
        open_pos = r_opt.get_json()["open_positions"]
        assert len(open_pos) == 1 and open_pos[0]["symbol"] == "NIFTY25JAN24000CE"

        # 2) /api/markets/legacy uses dynamic pip_size (0.01 for USDJPY/XAUUSD, 0.0001 for EURUSD)
        fake_mt5lib = SimpleNamespace(
            TIMEFRAME_D1=1440,
            symbol_info_tick=lambda ms: SimpleNamespace(
                bid=150.00 if "JPY" in ms else 1.1000,
                ask=150.03 if "JPY" in ms else 1.1002,
            ),
            copy_rates_from_pos=lambda *a: None,
        )
        monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5lib)
        monkeypatch.setattr(qs, "check_conn", lambda: {"mt5": True, "ts": time.time()})
        monkeypatch.setattr(qs, "get_broker_agent", lambda: MagicMock())
        r_mkt = client.get("/api/markets/legacy")
        assert r_mkt.status_code == 200
        by_sym = {row["symbol"]: row for row in r_mkt.get_json()["matrix"]}
        assert by_sym["USDJPY=X"]["spread"] == pytest.approx(3.0)
        assert by_sym["EURUSD=X"]["spread"] == pytest.approx(2.0)

        # 3) /api/execution/close validates ticket (400) and fails non-200 (502) when broker returns False
        assert client.post("/api/execution/close", json={"ticket": "abc"}).status_code == 400
        assert client.post("/api/execution/close", json={"ticket": -5}).status_code == 400
        assert client.post("/api/execution/close", json={"ticket": True}).status_code == 400
        fake_broker = MagicMock()
        fake_broker.close_position.return_value = False
        monkeypatch.setattr(qs, "get_broker_agent", lambda: fake_broker)
        assert client.post("/api/execution/close", json={"ticket": 12345}).status_code == 502

        # 4) /api/strategies/<sid>/presets/<sym> returns 400 on invalid risk_per_trade
        sr.add_strategy({
            "id": "s_preset_err", "name": "PresetErr", "instruments": ["EURUSD=X"],
            "params_by_symbol": {"EURUSD=X": {"timeframe": "15m", "params": {}, "enabled": True, "live_ready": False}},
        })
        assert client.patch("/api/strategies/s_preset_err/presets/EURUSD=X", json={"risk_per_trade": "not_a_num"}).status_code == 400
        monkeypatch.setattr("core.backtest_endpoints.submit_backtest", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad bt")))
        r_ps_fail = client.post("/api/strategies/s_preset_err/presets", json={
            "symbol": "GBPUSD=X", "timeframe": "15m", "params": {}, "run_backtest": True,
        })
        assert r_ps_fail.status_code == 422 and r_ps_fail.get_json()["ok"] is False

        # 5) /api/strategies/upload_code runs temporal lint and rejects future shift(-1)
        bad_shift_code = """
import pandas as pd
from backtesting.pipeline.strategies import Strategy, Signals

class FutureShiftStrat(Strategy):
    def generate(self, df: pd.DataFrame) -> Signals:
        out = Signals.empty(len(df))
        fut = df["close"].shift(-1)
        out.direction[:] = (fut > df["close"]).astype(int)
        return out
"""
        r_up = client.post("/api/strategies/upload_code", json={"name": "BadShift", "code": bad_shift_code})
        assert r_up.status_code == 422
        assert "lint" in r_up.get_json()["error"].lower()

        # 6) /api/accounts/add with confirm_live=True unlocks live trading in db
        monkeypatch.setattr(aep, "verify_and_connect", lambda *a, **k: {
            "ok": True, "balance": 5000.0, "equity": 5000.0, "currency": "USD",
            "server": "LiveSrv", "reason": None, "requires_oauth": False, "login_url": None,
        })
        monkeypatch.setattr(aep, "_write_profile_env", lambda *a, **k: None)
        monkeypatch.setattr(aep, "encrypt_secret", lambda v: "enc")
        r_add = client.post("/api/accounts/add", json={
            "type": "real", "broker": "mt5", "profile": "live_acc_1",
            "login": "998877", "password": "pw", "server": "LiveSrv",
            "trading_mode": "live", "confirm_live": True,
        })
        assert r_add.status_code == 200
        d_add = r_add.get_json()
        assert d_add["status"] == "success"
        assert d_add["account"]["live_unlocked"] is True
        assert db.is_live_unlocked("998877") is True
    finally:
        conn = getattr(getattr(db, "_local", None), "conn", None)
        if conn is not None:
            conn.close()
            db._local.conn = None


def test_bt_stream_tails_events_jsonl_with_since_and_terminal_override(tmp_path, monkeypatch):
    from flask import Flask
    from backtesting.pipeline import settings as S, store
    from core import backtest_endpoints as be

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_stream.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(be, "get_manager", lambda *a, **k: None)

    jid = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 30)
    jdir = store.job_dir(jid)
    ev_lines = [
        json.dumps({"seq": 1, "ts": "2026-01-01T00:00:01Z", "type": "phase_start", "data": {"phase": "data"}}),
        json.dumps({"seq": 2, "ts": "2026-01-01T00:00:02Z", "type": "phase_done", "data": {"phase": "data", "status": "pass"}}),
    ]
    (jdir / "events.jsonl").write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
    (jdir / "snapshot.json").write_text(json.dumps({"job_id": jid, "status": "running"}), encoding="utf-8")
    # DB marks job cancelled while snapshot.json still says running
    store.update_job(jid, status="cancelled", verdict="CANCELLED", error="stopped")

    app = Flask(__name__)
    be.register_backtest_routes(app)
    resp = app.test_client().get(f"/api/backtests/{jid}/stream?since=1")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "event: phase_start" not in body
    assert "event: phase_done" in body
    assert "event: snapshot" in body
    assert '"status": "cancelled"' in body
    assert "event: end" in body


def test_job_manager_tick_500_cancel_and_clone_backtest_error(tmp_path, monkeypatch):
    import quant_server as qs
    from backtesting.pipeline import settings as S, store
    from core import backtest_endpoints as be, strategy_registry as sr

    monkeypatch.delenv("CRAVE_API_TOKEN", raising=False)
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "jm_500.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(sr, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(sr, "LEGACY_CANDIDATES_FILE", tmp_path / "candidates.json")

    # 1) Queued job older than 50 newest jobs is still discovered and spawned by JobManager.tick()
    old_qid = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 30)
    with store._lock, store.conn() as c:
        c.execute("UPDATE jobs SET created_at='2020-01-01T00:00:00Z' WHERE id=?", (old_qid,))
        for idx in range(60):
            c.execute(
                "INSERT INTO jobs(id,created_at,strategy_ref,strategy_name,symbol,days,status,verdict,phase_status,summary,params,lineage_id,council_status,provenance) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"bt_20990101_000000_{idx:04x}", "2099-01-01T00:00:00Z", "custom:ema_cross_smoke", "Done", "EURUSD=X", 30,
                 "completed", "ROBUST", "{}", "{}", "{}", "lin", "not_needed", "{}"),
            )

    spawned = []
    mgr = be.JobManager(be.logging.getLogger("test_jm"))
    monkeypatch.setattr(mgr, "_spawn", lambda jid: spawned.append(jid))
    mgr.tick()
    assert spawned == [old_qid]
    assert store.get_job(old_qid)["status"] == "running"

    # 2) _clone_and_backtest_from_suggestions fails explicitly when submit_backtest raises
    sr.add_strategy({
        "id": "parent_s1", "name": "ParentS1", "adapter": "adapter:ema_cross",
        "instruments": ["EURUSD=X"], "timeframe": "15m",
    })
    monkeypatch.setattr("core.backtest_endpoints.submit_backtest", lambda *a, **k: (_ for _ in ()).throw(ValueError("queue down")))
    res, code = qs._clone_and_backtest_from_suggestions(
        sr.get_strategy("parent_s1"),
        [{"param": "min_rr", "value": 2.0, "rationale": "test"}],
        force=True,
    )
    assert code == 422 and res["ok"] is False and "backtest queue failed" in res["error"].lower()


def test_dashboard_injects_local_ui_token_for_delete_and_mutations(tmp_path, monkeypatch):
    import quant_server as qs
    from core import backtest_endpoints as be, strategy_registry as sr

    monkeypatch.setenv("CRAVE_API_TOKEN", "real-admin-secret-xyz")
    monkeypatch.setattr(sr, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(sr, "LEGACY_CANDIDATES_FILE", tmp_path / "candidates.json")
    sr.add_strategy({"id": "del_me_1", "name": "DelMe", "adapter": "adapter:ema_cross", "instruments": ["EURUSD=X"], "timeframe": "15m"})

    client = qs.app.test_client()
    # Localhost /dashboard gets ephemeral UI token (never the .env CRAVE_API_TOKEN!)
    dash = client.get("/dashboard", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert dash.status_code == 200
    body = dash.get_data(as_text=True)
    ui_tok = be.get_local_ui_token()
    assert ui_tok in body
    assert "real-admin-secret-xyz" not in body

    # Remote IP must NOT receive local UI token
    rem_dash = client.get("/dashboard", environ_base={"REMOTE_ADDR": "203.0.113.5"})
    assert rem_dash.status_code == 200
    assert ui_tok not in rem_dash.get_data(as_text=True)

    # Localhost DELETE strategy succeeds with local UI token, even when CRAVE_API_TOKEN is set
    r_del = client.delete(
        "/api/strategies/del_me_1",
        headers={"Origin": "http://127.0.0.1:8765", "X-CRAVE-Token": ui_tok},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert r_del.status_code == 200 and r_del.get_json()["ok"] is True

    # Untrusted Origin with UI token STILL returns 403, and remote IP with UI token STILL returns 403
    assert client.post("/api/backtests/run", json={}, headers={"Origin": "https://evil.example", "X-CRAVE-Token": ui_tok}, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 403
    assert client.post("/api/backtests/run", json={}, headers={"X-CRAVE-Token": ui_tok}, environ_base={"REMOTE_ADDR": "203.0.113.5"}).status_code == 403

    # Admin-only endpoints NEVER accept the ephemeral local UI token
    assert client.post("/api/admin/emergency_stop", json={}, headers={"X-CRAVE-Token": ui_tok}, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 403

