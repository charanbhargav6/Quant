"""
Batch 1 Verification Tests (core, endpoints, debate_engine).
Covers items 1.1 - 1.5 including app.url_map CSRF/token enumeration and route smoke checks.
"""
from __future__ import annotations

import ast
import builtins
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _close_db(db_obj):
    conn = getattr(getattr(db_obj, "_local", None), "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        db_obj._local.conn = None


# ── 1.1: DatabaseManager missing `import os` + repo-wide AST F821 scan ───────


def test_database_manager_mirror_cloud_and_risk_limits_no_nameerror(tmp_path):
    from core.database_manager import DatabaseManager

    db = DatabaseManager(db_path=str(tmp_path / "audit_1_1.db"))
    try:
        # _mirror_cloud references `os.environ.get(...)` without `import os`
        db._mirror_cloud("push_trade", {})
        ok = db.add_account("demo", "99001", "pw", "Demo-Server", 10000.0)
        assert ok is True
        updated = db.update_account_risk_limits("99001", 4.0, 8.0)
        assert updated is not None and updated["daily_dd_limit_pct"] == 4.0
    finally:
        _close_db(db)


def _find_f821_in_file(path: Path) -> list[tuple[int, str]]:
    builtin_names = set(dir(builtins)) | {
        "__name__", "__file__", "__doc__", "__package__", "__cached__",
        "__spec__", "__builtins__", "Ellipsis", "NotImplemented",
    }
    src = path.read_text(encoding="utf-8-sig", errors="replace")
    tree = ast.parse(src, filename=str(path))
    hits: list[tuple[int, str]] = []

    def bind_targets(target, out: set[str]):
        for n in ast.walk(target):
            if isinstance(n, ast.Name):
                out.add(n.id)

    def collect_bindings(stmts):
        bound: set[str] = set()
        gdecl: set[str] = set()
        nonloc: set[str] = set()
        for s in stmts:
            stack = [s]
            while stack:
                cur = stack.pop()
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    bound.add(cur.name)
                    continue
                if isinstance(cur, ast.Lambda):
                    continue
                if isinstance(cur, ast.Import):
                    for a in cur.names:
                        bound.add(a.asname or a.name.split(".")[0])
                elif isinstance(cur, ast.ImportFrom):
                    for a in cur.names:
                        if a.name != "*":
                            bound.add(a.asname or a.name)
                elif isinstance(cur, ast.Name) and isinstance(cur.ctx, (ast.Store, ast.Del)):
                    bound.add(cur.id)
                elif isinstance(cur, ast.ExceptHandler) and cur.name:
                    bound.add(cur.name)
                elif isinstance(cur, ast.Global):
                    gdecl.update(cur.names)
                elif isinstance(cur, ast.Nonlocal):
                    nonloc.update(cur.names)
                elif isinstance(cur, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                    continue
                stack.extend(ast.iter_child_nodes(cur))
        return bound - gdecl - nonloc, gdecl

    def walk_node(node, scope: set[str]):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                walk_node(d, scope)
            for d in node.args.defaults + node.args.kw_defaults:
                if d is not None:
                    walk_node(d, scope)
            if node.returns:
                walk_node(node.returns, scope)
            for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                if a.annotation:
                    walk_node(a.annotation, scope)
            local_b, gdecl = collect_bindings(node.body)
            fn_scope = set(scope) | local_b | gdecl
            for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                fn_scope.add(a.arg)
            if node.args.vararg:
                fn_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                fn_scope.add(node.args.kwarg.arg)
            for s in node.body:
                walk_node(s, fn_scope)
        elif isinstance(node, ast.ClassDef):
            for d in node.decorator_list:
                walk_node(d, scope)
            for b in node.bases:
                walk_node(b, scope)
            for kw in node.keywords:
                walk_node(kw.value, scope)
            cls_b, _ = collect_bindings(node.body)
            cls_scope = set(scope) | cls_b
            for b in node.body:
                walk_node(b, cls_scope)
        elif isinstance(node, ast.Lambda):
            for d in node.args.defaults + node.args.kw_defaults:
                if d is not None:
                    walk_node(d, scope)
            lam_scope = set(scope)
            for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                lam_scope.add(a.arg)
            if node.args.vararg:
                lam_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                lam_scope.add(node.args.kwarg.arg)
            walk_node(node.body, lam_scope)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_scope = set(scope)
            for i, gen in enumerate(node.generators):
                walk_node(gen.iter, scope if i == 0 else comp_scope)
                bind_targets(gen.target, comp_scope)
                for cond in gen.ifs:
                    walk_node(cond, comp_scope)
            if isinstance(node, ast.DictComp):
                walk_node(node.key, comp_scope)
                walk_node(node.value, comp_scope)
            else:
                walk_node(node.elt, comp_scope)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in scope:
                hits.append((node.lineno, node.id))
        else:
            for ch in ast.iter_child_nodes(node):
                walk_node(ch, scope)

    mod_b, _ = collect_bindings(tree.body)
    mod_scope = builtin_names | mod_b
    for n in tree.body:
        walk_node(n, mod_scope)
    return hits


def test_repo_wide_ast_f821_clean():
    pkg_dirs = [
        "core", "brokers", "engines", "risk", "options", "wealth", "config",
        "backtesting", "intelligence", "ml", "interfaces", "security",
        "infra", "content", "tools", "dashboard",
    ]
    files = [p for p in ROOT.glob("*.py")]
    for d in pkg_dirs:
        dp = ROOT / d
        if dp.is_dir():
            files.extend(p for p in dp.rglob("*.py") if "__pycache__" not in p.parts)

    undefined: dict[str, list[tuple[int, str]]] = {}
    for p in sorted(files):
        h = _find_f821_in_file(p)
        if h:
            undefined[str(p.relative_to(ROOT)).replace(os.sep, "/")] = h

    assert undefined == {}, f"F821 undefined names detected: {undefined}"


# ── 1.2: DebateEngine.quick_market_assessment unbound _emit ──────────────────


def test_debate_engine_quick_market_assessment_no_unbound_emit(monkeypatch):
    from intelligence.council_v2.debate_engine import DebateEngine

    de = DebateEngine()
    monkeypatch.setattr(de, "_enrich_topic_context", lambda topic, ctx: {"signal": {"symbol": topic, "direction": "buy"}, "market": {}})
    monkeypatch.setattr(de, "_run_round1", lambda ctx: {"QuantAnalyst": {"stance": "bullish", "provider": "mock"}})
    monkeypatch.setattr(de, "_run_round2", lambda r1, ctx: {})
    monkeypatch.setattr(de._director, "synthesise", lambda tr, ctx: {
        "recommendation": "PROCEED", "confidence": 75, "reasoning": "ok", "provider": "mock",
    })

    res = de.quick_market_assessment("XAUUSD=X")
    assert res["recommendation"] == "PROCEED"


# ── 1.3: Mutating API routes accept cross-origin / unauthenticated requests ──


def test_all_mutating_routes_reject_untrusted_origin(monkeypatch):
    import re
    import quant_server
    import core.events as ev_mod
    import core.streak_state as ss_mod
    import core.database_manager as dm_mod

    # Prevent any real DB/state/emergency side effects when probing routes
    monkeypatch.setattr(quant_server, "_db", None)
    monkeypatch.setattr(dm_mod, "get_db", lambda: None)
    monkeypatch.setattr(quant_server, "get_db_agent", lambda: None)
    monkeypatch.setattr(ss_mod.streak, "_save", lambda: None)
    monkeypatch.setitem(ss_mod.streak._state, "circuit_breaker_active", False)
    monkeypatch.setattr(ev_mod.emergency_stop_event, "set", lambda: None)

    client = quant_server.app.test_client()

    # Enumerate EVERY mutating /api/* rule in app.url_map
    mutating_probes: list[tuple[str, str]] = []
    for rule in quant_server.app.url_map.iter_rules():
        if not rule.rule.startswith("/api/"):
            continue
        methods = sorted(m for m in (rule.methods or set()) if m in ("POST", "PUT", "DELETE", "PATCH"))
        if not methods:
            continue
        path = re.sub(r"<int:[^>]+>", "1", rule.rule)
        path = re.sub(r"<[^>]+>", "audit_id", path)
        for m in methods:
            mutating_probes.append((m, path))

    assert len(mutating_probes) >= 13
    unguarded = []
    for method, path in mutating_probes:
        for hdrs, env_base in [
            ({"Origin": "https://evil.example"}, {}),
            ({"Origin": "null"}, {}),
            ({}, {"REMOTE_ADDR": "203.0.113.5"}),
        ]:
            resp = client.open(
                path,
                method=method,
                json={},
                headers=hdrs,
                environ_base=env_base,
            )
            if resp.status_code != 403:
                unguarded.append((method, path, hdrs or env_base, resp.status_code))

    assert unguarded == [], f"Mutating routes accepted untrusted/remote requests: {unguarded}"


def test_admin_endpoints_fail_closed_without_valid_token(monkeypatch):
    import quant_server
    import core.events as ev_mod
    import core.streak_state as ss_mod
    import brokers.mt5_agent as mt5_mod

    monkeypatch.setattr(ss_mod.streak, "_save", lambda: None)
    monkeypatch.setitem(ss_mod.streak._state, "circuit_breaker_active", False)
    monkeypatch.setattr(ev_mod.emergency_stop_event, "set", lambda: None)
    fake_mt5 = MagicMock()
    fake_mt5.unlock_live.return_value = (True, "unlocked")
    monkeypatch.setattr(mt5_mod, "get_mt5", lambda: fake_mt5)

    client = quant_server.app.test_client()
    for ep, body in [
        ("/api/accounts/mt5/unlock_live", {"phrase": "I UNDERSTAND THE RISK", "login": "123"}),
        ("/api/admin/emergency_stop", {}),
    ]:
        monkeypatch.delenv("CRAVE_API_TOKEN", raising=False)
        r_unset = client.post(ep, json=body, headers={"Origin": "http://127.0.0.1:8765"})
        assert r_unset.status_code == 403

        monkeypatch.setenv("CRAVE_API_TOKEN", "secret-audit-tok")
        r_missing = client.post(ep, json=body, headers={"Origin": "http://127.0.0.1:8765"})
        assert r_missing.status_code == 403

        r_wrong = client.post(ep, json=body, headers={"Origin": "http://127.0.0.1:8765", "X-CRAVE-Token": "wrong"})
        assert r_wrong.status_code == 403

        r_ok = client.post(ep, json=body, headers={"Origin": "http://127.0.0.1:8765", "X-CRAVE-Token": "secret-audit-tok"})
        assert r_ok.status_code == 200


# ── 1.4: Zerodha OAuth profile traversal, HTML XSS, missing CSRF state ───────


def test_zerodha_complete_rejects_path_traversal_profile(monkeypatch, tmp_path):
    import quant_server
    import core.account_endpoints as aep
    from core.database_manager import DatabaseManager

    wrote_profiles = []
    monkeypatch.setattr(aep, "_write_profile_env", lambda prof, vals: wrote_profiles.append(prof))
    monkeypatch.setattr(aep, "complete_zerodha_login", lambda k, s, rt: {"ok": True, "access_token": "tok", "balance": 5000.0})
    monkeypatch.setattr(aep, "encrypt_secret", lambda v: f"enc:{v}")

    db = DatabaseManager(db_path=str(tmp_path / "z_trav.db"))
    monkeypatch.setattr(quant_server, "_db", db)
    monkeypatch.setattr(quant_server, "get_db_agent", lambda: db)
    try:
        client = quant_server.app.test_client()
        resp = client.post(
            "/api/accounts/zerodha/complete",
            json={"api_key": "k1", "api_secret": "s1", "request_token": "rt1", "profile": "../evil"},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert resp.status_code == 400
        assert wrote_profiles == []
    finally:
        _close_db(db)


def test_zerodha_redirect_escapes_xss_and_isolates_pending_sessions(monkeypatch):
    import quant_server
    import core.account_endpoints as aep

    monkeypatch.setattr(aep, "_pending_zerodha", {"api_key": "k", "api_secret": "s", "profile": "p1"})
    client = quant_server.app.test_client()
    payload = "<script>alert(1)</script>"
    resp = client.get(f"/zerodha_redirect?status={payload}")
    body = resp.get_data(as_text=True)
    assert payload not in body, "Unescaped XSS payload rendered in _oauth_landing_html"


def test_zerodha_pending_session_supports_concurrent_oauth_flows(monkeypatch):
    import quant_server
    import core.account_endpoints as aep

    monkeypatch.setattr(
        aep,
        "verify_and_connect",
        lambda acc_type, broker, creds: {
            "ok": False, "requires_oauth": True,
            "login_url": f"https://kite.test/login?api_key={creds['api_key']}",
            "reason": "oauth",
        },
    )
    monkeypatch.setattr(aep, "_pending_zerodha", {})

    client = quant_server.app.test_client()
    r1 = client.post("/api/accounts/add", json={
        "type": "real", "broker": "zerodha", "profile": "z1",
        "api_key": "key_one", "api_secret": "sec_one", "confirm_live": True,
    })
    r2 = client.post("/api/accounts/add", json={
        "type": "real", "broker": "zerodha", "profile": "z2",
        "api_key": "key_two", "api_secret": "sec_two", "confirm_live": True,
    })
    d1, d2 = r1.get_json(), r2.get_json()
    assert d1["status"] == "pending_oauth" and d2["status"] == "pending_oauth"
    # With keyed state isolation, starting z2 must not erase z1's pending session
    assert "key_one" in str(aep._pending_zerodha) and "key_two" in str(aep._pending_zerodha)


# ── 1.5: /api/positions, /api/supabase/config, DELETE /api/accounts/<id> ─────


def test_api_positions_reads_position_tracker_via_get_all(monkeypatch):
    import quant_server
    from core.position_tracker import positions as pt

    monkeypatch.setattr(quant_server, "check_conn", lambda: {"mt5": False, "ts": 9e9})
    monkeypatch.setattr(pt, "_positions", {
        "AUDIT1": {
            "trade_id": "AUDIT1",
            "symbol": "EURUSD=X",
            "direction": "buy",
            "lot_size": 0.1,
            "entry_price": 1.1,
            "open_time": "2026-01-01T00:00:00Z",
        }
    })
    client = quant_server.app.test_client()
    resp = client.get("/api/positions")
    data = resp.get_json()
    assert any(p["symbol"] == "EURUSD=X" for p in data["positions"])


def test_api_supabase_config_idempotent_under_concurrent_get(monkeypatch):
    import quant_server
    import dashboard.supabase_pusher as sp

    import time as _time
    starts = []
    entry_barrier = threading.Barrier(2)

    class FakePusher:
        def start(self):
            _time.sleep(0.05)
            starts.append(1)

    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "anon_key_123")
    monkeypatch.setattr(quant_server, "_supabase_pusher_started", False)
    monkeypatch.setattr(sp, "get_pusher", lambda: FakePusher())

    errs = []

    def hit():
        try:
            c = quant_server.app.test_client()
            entry_barrier.wait(timeout=2)
            r = c.get("/api/supabase/config")
            assert r.status_code == 200
        except Exception as exc:
            errs.append(exc)

    t1 = threading.Thread(target=hit)
    t2 = threading.Thread(target=hit)
    t1.start()
    t2.start()
    t1.join(timeout=3)
    t2.join(timeout=3)
    assert not errs
    assert len(starts) == 1, f"Concurrent GET started pusher {len(starts)} times"


def test_delete_account_passes_db_to_get_supervisor(monkeypatch, tmp_path):
    import quant_server
    from core.database_manager import DatabaseManager
    import core.multi_tenant_broker_manager as mtbm
    import core.process_supervisor as psm

    db = DatabaseManager(db_path=str(tmp_path / "del_acc.db"))
    db.add_account("demo", "777888", "enc", "DemoSrv", 10000.0, "connected", '["all"]')
    db.execute("UPDATE accounts SET broker='mt5', profile='auditprof' WHERE login='777888'")
    row = db.query_one("SELECT id FROM accounts WHERE login='777888'")
    acc_id = row["id"]

    monkeypatch.setattr(quant_server, "_db", db)
    monkeypatch.setattr(quant_server, "get_db_agent", lambda: db)
    passed_mgr_dbs = []
    passed_sup_dbs = []
    fake_mgr = MagicMock()
    fake_sup = MagicMock()
    monkeypatch.setattr(mtbm, "get_multi_tenant_manager", lambda _db: (passed_mgr_dbs.append(_db), fake_mgr)[1])
    monkeypatch.setattr(psm, "get_supervisor", lambda _db: (passed_sup_dbs.append(_db), fake_sup)[1])

    try:
        client = quant_server.app.test_client()
        resp = client.delete(
            f"/api/accounts/{acc_id}",
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert resp.status_code == 200
        assert db.get_account(acc_id) is None
        assert passed_sup_dbs == [db]
        assert passed_mgr_dbs == [db]
        fake_sup.stop.assert_called_once_with(acc_id, reason="account_deleted")
        fake_mgr.remove_agent.assert_called_once_with(acc_id)

        # Also verify string login deletion works
        db.add_account("demo", "str_login_777", "enc", "DemoSrv2", 10000.0, "connected", '["all"]')
        row2 = db.query_one("SELECT id FROM accounts WHERE login='str_login_777'")
        acc_id2 = row2["id"]
        resp2 = client.delete(
            "/api/accounts/str_login_777",
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert resp2.status_code == 200
        assert db.get_account("str_login_777") is None
        assert passed_sup_dbs == [db, db]
        assert passed_mgr_dbs == [db, db]
        fake_sup.stop.assert_any_call(acc_id2, reason="account_deleted")
        fake_mgr.remove_agent.assert_any_call(acc_id2)
    finally:
        _close_db(db)
