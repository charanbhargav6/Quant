import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def test_database_initialization_applies_account_migration(tmp_path):
    from core.database_manager import DatabaseManager

    db = DatabaseManager(str(tmp_path / "fresh.db"))
    columns = {row["name"] for row in db.query("PRAGMA table_info(accounts)")}
    assert {"broker", "profile", "process_status", "pid", "port", "last_error"}.issubset(columns)


def test_broker_router_exposes_legacy_factory_alias():
    from brokers.broker_router import get_broker_router, get_router

    assert get_broker_router() is get_router()


def test_order_book_is_not_requested_for_non_binance_exchange():
    from core.data_agent import DataAgent

    agent = DataAgent.__new__(DataAgent)
    agent.binance = MagicMock()
    result = agent.get_order_book_imbalance("EURUSD=X", exchange="mt5")
    assert result["available"] is False
    agent.binance.fetch_order_book.assert_not_called()


def test_account_add_rejects_unsafe_profile_and_unconfirmed_live(monkeypatch):
    import core.account_endpoints as ae
    from flask import Flask

    app = Flask(__name__)
    db = MagicMock()
    ae.register_account_routes(app, lambda: db, MagicMock())
    client = app.test_client()

    unsafe = client.post("/api/accounts/add", json={
        "profile": "../escape", "broker": "mt5", "login": 123,
        "password": "pw", "server": "Demo", "trading_mode": "demo",
    })
    assert unsafe.get_json()["status"] == "error"

    paper_rej = client.post("/api/accounts/add", json={
        "profile": "demo1", "broker": "mt5", "login": 123,
        "password": "pw", "server": "Demo", "trading_mode": "paper",
    })
    assert paper_rej.get_json()["status"] == "error"
    assert "removed" in paper_rej.get_json()["reason"].lower()

    unconfirmed = client.post("/api/accounts/add", json={
        "profile": "real1", "type": "real", "broker": "mt5", "login": 123,
        "password": "pw", "server": "Live", "trading_mode": "live",
    })
    assert unconfirmed.get_json()["status"] == "error"
    assert "confirm_live" in unconfirmed.get_json()["reason"]


def test_account_add_persists_only_after_verified_result(monkeypatch, tmp_path):
    import core.account_endpoints as ae
    from flask import Flask

    app = Flask(__name__)
    db = MagicMock()
    db.query_one.return_value = None
    db.add_account.return_value = True
    db.query_one.side_effect = [None, {"id": 7}]
    db.execute.return_value = None

    monkeypatch.setattr(ae, "verify_and_connect", lambda *a, **k: {
        "ok": True, "balance": 3000.0, "equity": 2999.5,
        "currency": "USD", "server": "Demo-Server", "reason": None,
        "requires_oauth": False, "login_url": None,
    })
    monkeypatch.setattr(ae, "_write_profile_env", lambda *a, **k: None)
    monkeypatch.setattr(ae, "encrypt_secret", lambda value: "encrypted")

    ae.register_account_routes(app, lambda: db, MagicMock())
    result = app.test_client().post("/api/accounts/add", json={
        "type": "demo", "broker": "mt5", "profile": "safe_demo",
        "login": 123, "password": "pw", "server": "Demo-Server",
    })
    payload = result.get_json()
    assert payload["status"] == "success"
    assert payload["account"]["balance"] == 3000.0
    db.add_account.assert_called_once()
    assert db.add_account.call_args.args[4] == 3000.0


def test_account_add_does_not_persist_failed_verification(monkeypatch):
    import core.account_endpoints as ae
    from flask import Flask

    app = Flask(__name__)
    db = MagicMock()
    monkeypatch.setattr(ae, "verify_and_connect", lambda *a, **k: {
        "ok": False, "balance": None, "equity": None,
        "currency": None, "server": None, "reason": "bad credentials",
        "requires_oauth": False, "login_url": None,
    })
    ae.register_account_routes(app, lambda: db, MagicMock())
    result = app.test_client().post("/api/accounts/add", json={
        "type": "demo", "broker": "mt5", "profile": "bad_demo",
        "login": 123, "password": "pw", "server": "Demo-Server",
    })
    assert result.get_json()["status"] == "error"
    db.add_account.assert_not_called()


def test_runtime_verifier_handles_fresh_database(tmp_path, monkeypatch):
    # This verifies the verifier's selection logic without touching a real broker.
    from tools import verify_runtime

    class FakeDB:
        def query(self, sql, params=()):
            if "PRAGMA table_info" in sql:
                return [{"name": n} for n in ["id", "account_type", "login", "password", "server", "status", "strategies_enabled"]]
            return []

    monkeypatch.setattr(verify_runtime, "ROOT", tmp_path)
    monkeypatch.setattr(verify_runtime, "importlib", verify_runtime.importlib)
    monkeypatch.setattr("core.database_manager.get_db", lambda: FakeDB())
    snapshot = verify_runtime.db_snapshot()
    assert snapshot["accounts"] == []


def test_xm_onboarding_does_not_persist_failed_verification(monkeypatch):
    import core.account_endpoints as ae
    from flask import Flask

    app = Flask(__name__)
    db = MagicMock()
    ae.register_account_routes(app, lambda: db, MagicMock())
    monkeypatch.setattr(ae, "verify_and_connect", lambda *args, **kwargs: {
        "ok": False, "balance": None, "equity": None, "currency": None,
        "server": None, "requires_oauth": False, "login_url": None,
        "reason": "identity mismatch",
    })

    resp = app.test_client().post("/api/accounts/add", json={
        "type": "demo", "broker": "mt5", "profile": "xm_fail",
        "login": "123456789", "password": "secret", "server": "XMGlobal-MT5 4",
    })
    body = resp.get_json()
    assert body["status"] == "error" and "identity mismatch" in body["reason"]
    db.add_account.assert_not_called()


def test_xm_onboarding_persists_verified_balance_as_capital(monkeypatch):
    import core.account_endpoints as ae
    from flask import Flask

    app = Flask(__name__)
    db = MagicMock()
    db.query_one.side_effect = [None, {"id": 42}]
    db.add_account.return_value = True
    ae.register_account_routes(app, lambda: db, MagicMock())

    monkeypatch.setattr(ae, "_write_profile_env", lambda *args, **kwargs: None)
    monkeypatch.setattr(ae, "verify_and_connect", lambda *args, **kwargs: {
        "ok": True, "balance": 3127.45, "equity": 3127.45, "currency": "USD",
        "server": "XMGlobal-MT5 4", "requires_oauth": False, "login_url": None, "reason": None,
    })
    monkeypatch.setattr(ae, "encrypt_secret", lambda value: "encrypted-secret")

    resp = app.test_client().post("/api/accounts/add", json={
        "type": "demo", "broker": "mt5", "profile": "xm_verified",
        "login": "123456789", "password": "secret", "server": "XMGlobal-MT5 4",
    })
    body = resp.get_json()
    assert body["status"] == "success"
    assert body["account"]["balance"] == 3127.45
    db.add_account.assert_called_once()
    assert db.add_account.call_args.args[4] == 3127.45
    assert db.add_account.call_args.args[2] == "encrypted-secret"
    assert all("DELETE FROM accounts" not in str(call) for call in db.execute.call_args_list)
    db.execute.assert_called_once()
    assert "broker=?" in db.execute.call_args.args[0]
    assert db.execute.call_args.args[1] == ("mt5", "xm_verified", 42)


def test_news_sentinel_empty_asset_result_has_stable_schema(monkeypatch):
    from intelligence.news_sentinel import NewsSentinel

    sentinel = NewsSentinel.__new__(NewsSentinel)
    monkeypatch.setattr(sentinel, "get_recent_news", lambda max_age_mins: [])
    result = sentinel.get_asset_sentiment("UNMATCHED", max_age_mins=120)
    assert result == {
        "sentiment": "neutral",
        "score": 0.0,
        "headlines": [],
        "impact": "low",
        "count": 0,
    }


def test_account_activate_launches_profile_specific_terminal(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    import quant_server as qs
    import brokers.mt5_agent as ma
    import core.secrets_vault as sv
    from core.database_manager import DatabaseManager
    from core.secrets_vault import encrypt_secret

    monkeypatch.setenv("ACCOUNT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(sv, "_fernet", None)
    monkeypatch.setattr(sv, "_fernet_key", None)

    db = DatabaseManager(db_path=str(tmp_path / "activate.db"))
    try:
        enc = encrypt_secret("pw123")
        db.add_account("prop_firm", "889900", enc, "FTMO-Demo", 100000.0, "connected", '["all"]')
        db.execute("UPDATE accounts SET broker='mt5', profile='ftmo_prof' WHERE login='889900'")

        fake_term = tmp_path / "MetaTrader 5" / "terminal64.exe"
        fake_term.parent.mkdir(parents=True)
        fake_term.write_text("", encoding="utf-8")
        monkeypatch.setattr(
            ma,
            "resolve_profile_terminal_path",
            lambda profile=None, server=None: str(fake_term) if profile == "ftmo_prof" else None,
        )

        calls = []
        fake_mt5 = MagicMock()
        fake_mt5.connect.side_effect = lambda **kw: calls.append(kw) or True
        fake_mt5.is_connected.return_value = True
        fake_mt5.get_account_info.return_value = {"login": 889900, "server": "FTMO-Demo", "balance": 100000.0}
        monkeypatch.setattr(qs, "_db", db)
        monkeypatch.setattr(qs, "get_db_agent", lambda: db)
        monkeypatch.setattr(qs, "get_broker_agent", lambda: fake_mt5)

        client = qs.app.test_client()
        r = client.post("/api/accounts/889900/activate", json={}, headers={"Origin": "http://127.0.0.1:8765"})
        assert r.status_code == 200
        body = r.get_json()
        assert body["ok"] is True
        assert body["terminal_path"] == str(fake_term)
        assert calls and calls[0]["terminal_path"] == str(fake_term)
        assert calls[0]["server"] == "FTMO-Demo"
    finally:
        conn = getattr(getattr(db, "_local", None), "conn", None)
        if conn is not None:
            conn.close()
            db._local.conn = None
