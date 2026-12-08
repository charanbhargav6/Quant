"""Tests for per-account persistent daily/max DD halts, strategy assignment, ticket closes, upload/edit/council APIs."""
import importlib
import json
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brokers.broker_router import BrokerRouter
from core.database_manager import DatabaseManager
from core.position_tracker import PositionTracker


def test_account_daily_and_max_dd_persists_until_manual_reset(tmp_path):
    db_file = tmp_path / "acc_dd.db"
    db1 = DatabaseManager(db_path=str(db_file))
    assert db1.add_account("demo", "900100", "enc", "Test-Srv", 10000.0, "connected", '["all"]')
    acc = db1.get_account("900100")
    assert acc is not None
    db1.update_account_risk_limits(acc["id"], daily_dd_limit_pct=5.0, max_dd_limit_pct=10.0)

    # 1) 4% intraday loss -> still allowed
    ok1, _, m1 = db1.check_and_update_account_dd("900100", 9600.0, session_day="2026-12-07")
    assert ok1 is True and m1["daily_dd_pct"] == 4.0

    # 2) 5.2% intraday loss -> halts account & persists across DB restart
    ok2, reason2, _ = db1.check_and_update_account_dd("900100", 9480.0, session_day="2026-12-07")
    assert ok2 is False and "daily drawdown" in reason2.lower()

    db_restarted = DatabaseManager(db_path=str(db_file))
    ok3, reason3, _ = db_restarted.check_and_update_account_dd("900100", 9900.0, session_day="2026-12-08")
    assert ok3 is False and "daily drawdown" in reason3.lower()

    # 3) Manual reset clears halt and sets new equity baseline
    db_restarted.reset_account_halt("900100", current_equity=12000.0)
    ok4, _, _ = db_restarted.check_and_update_account_dd("900100", 12000.0, session_day="2026-12-08")
    assert ok4 is True

    # 4) Gradual multi-day drop >= 10% from peak ($12,000 -> $10,750 = 10.42%) hits max DD limit
    ok5, _, _ = db_restarted.check_and_update_account_dd("900100", 11600.0, session_day="2026-12-08")
    assert ok5 is True
    ok6, reason6, _ = db_restarted.check_and_update_account_dd("900100", 10750.0, session_day="2026-12-09")
    assert ok6 is False and "max drawdown" in reason6.lower()


def test_account_strategy_assignment_and_ticket_specific_close(tmp_path):
    db = DatabaseManager(db_path=str(tmp_path / "strats.db"))
    db.add_account("demo", "777888", "enc", "Test-Srv", 5000.0, "connected", '["strat_1"]')
    acc = db.get_account("777888")  # lookup by login string
    assert acc and acc["login"] == "777888"
    db.update_account_strategies("777888", json.dumps(["strat_1", "strat_2"]))
    reloaded = db.get_account(acc["id"])  # lookup by SQLite row id
    assert json.loads(reloaded["strategies_enabled"]) == ["strat_1", "strat_2"]

    # PositionTracker per-(symbol, strategy_id) isolation
    pt = PositionTracker(positions_file=str(tmp_path / "pos.json"))
    pt.open({"trade_id": "T1", "symbol": "XAUUSD=X", "strategy_id": "strat_1", "direction": "buy", "entry": 2650, "stop_loss": 2640, "lot_size": 0.1, "mt5_ticket": 101})
    assert pt.has_open_position("XAUUSD=X", strategy_id="strat_1") is True
    assert pt.has_open_position("XAUUSD=X", strategy_id="strat_2") is False
    assert pt.count(strategy_id="strat_1") == 1 and pt.count(strategy_id="strat_2") == 0

    # BrokerRouter passes exact mt5_ticket so Strategy A never closes Strategy B's ticket on same symbol
    router = BrokerRouter()
    fake_mt5_ag = MagicMock()
    fake_mt5_ag.close_position.return_value = True
    router._mt5 = fake_mt5_ag
    assert router.close_position("XAUUSD=X", "mt5", ticket=9091) is True
    fake_mt5_ag.close_position.assert_called_once_with(ticket=9091, crave_symbol="XAUUSD=X")


def test_quant_server_upload_ast_edit_reset_council_clone_and_account_apis(tmp_path, monkeypatch):
    # Ensure quant_server imports cleanly even inside minimal venv lacking flask_cors/dotenv
    stubs = {}
    if "flask_cors" not in sys.modules:
        stubs["flask_cors"] = SimpleNamespace(CORS=lambda *a, **k: None)
    if "dotenv" not in sys.modules:
        stubs["dotenv"] = SimpleNamespace(load_dotenv=lambda *a, **k: None)

    with patch.dict(sys.modules, stubs):
        import quant_server as qs

        # Isolate State/strategies.json and DB in tmp_path
        import core.strategy_registry as reg
        monkeypatch.setattr(reg, "STRATEGIES_FILE", tmp_path / "strategies.json")
        monkeypatch.setattr(reg, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
        monkeypatch.setattr(reg, "CUSTOM_STRAT_DIR", tmp_path / "strategies_custom")
        tmp_db = DatabaseManager(db_path=str(tmp_path / "qs.db"))
        tmp_db.add_account("demo", "444555", "enc", "Test-Srv", 10000.0, "connected", '["all"]')
        monkeypatch.setattr(qs, "get_db_agent", lambda: tmp_db)
        monkeypatch.setattr(qs, "_trigger_new_strategy_council_and_telegram", lambda *a, **k: None)

        # Redirect strategies_custom write inside upload_code helper via Path(__file__) -> monkeypatch custom_dir by testing _clone / upload
        client = qs.app.test_client()

        code = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import Strategy, Signals, ParamSpec

class DemoUploadStrat(Strategy):
    key = "demo_upload"
    TIMEFRAME = "5m"
    MARKET = "forex"
    INSTRUMENTS = ["EURUSD=X", "GBPUSD=X"]
    RISK_PER_TRADE = 0.75
    MAX_POSITIONS = 2
    GATE_POLICY = "agnostic"
    EXECUTION_RULES = {"min_rr": 1.2, "max_open": 2}
    PARAMS = (ParamSpec("period", 14, 5, 40, 1, "int"),)
    def generate(self, df):
        return Signals.empty(len(df))
"""
        r_up = client.post("/api/strategies/upload_code", json={"name": "Demo Upload", "code": code, "run_backtest": False})
        assert r_up.status_code == 201
        d_up = r_up.get_json()
        sid = d_up["id"]
        created_py_files = [d_up.get("py_file")]
        try:
            assert d_up["timeframe"] == "5m"
            assert d_up["market"] == "forex"
            assert d_up["instruments"] == ["EURUSD=X", "GBPUSD=X"]
            assert d_up["risk_per_trade"] == 0.75
            assert d_up["max_positions"] == 2

            # Force live_ready=True directly to verify safe vs signal-changing edit resets
            reg.update_strategy(sid, live_ready=True)
            r_safe = client.patch(f"/api/strategies/{sid}", json={"risk_per_trade": 1.25, "max_positions": 3})
            assert r_safe.status_code == 200 and r_safe.get_json()["reset_live_ready"] is False

            r_tf = client.patch(f"/api/strategies/{sid}", json={"timeframe": "15m"})
            assert r_tf.status_code == 200 and r_tf.get_json()["reset_live_ready"] is True

            # Test optimizer/approve child clone + auto-backtest dispatch
            submitted = []
            monkeypatch.setattr("core.backtest_endpoints.submit_backtest", lambda ref, **kw: submitted.append((ref, kw)) or "bt_child_1")
            r_cl = client.post("/api/optimizer/approve", json={
                "strategy_id": sid,
                "suggested_changes": [{"param": "period", "value": 21, "rationale": "reduce whipsaw"}],
            })
            assert r_cl.status_code == 201
            d_cl = r_cl.get_json()
            assert d_cl["ok"] is True and d_cl["job_id"] == "bt_child_1"
            child_id = d_cl["child_strategy"]["id"]
            created_py_files.append(d_cl["child_strategy"].get("py_file"))
            assert d_cl["child_strategy"]["parent_id"] == sid
            assert d_cl["child_strategy"]["live_ready"] is False
            assert submitted and submitted[0][1]["timeframe"] == "15m"

            # Clean up child
            reg.delete_strategy(child_id)

            # Test account risk limits & reset & strategy assignment APIs
            r_lim = client.post("/api/accounts/444555/risk_limits", json={"daily_dd_limit_pct": 4.0, "max_dd_limit_pct": 8.0})
            assert r_lim.status_code == 200 and r_lim.get_json()["daily_dd_limit_pct"] == 4.0

            ok_dd, _, _ = tmp_db.check_and_update_account_dd("444555", 9550.0)
            assert ok_dd is False  # -4.5% >= 4.0%

            r_rst = client.post("/api/accounts/444555/risk_reset", json={})
            assert r_rst.status_code == 200 and r_rst.get_json()["account"]["risk_halted"] is False

            r_st = client.post("/api/accounts/444555/strategies", json={"strategies_enabled": [sid, "other_s"]})
            assert r_st.status_code == 200 and r_st.get_json()["strategies_enabled"] == [sid, "other_s"]
        finally:
            reg.delete_strategy(sid)
            for pf in created_py_files:
                if pf:
                    pathlib.Path(pf).unlink(missing_ok=True)


def test_quant_server_heals_mt5_after_delayed_terminal_boot(monkeypatch):
    """If MT5 terminal isn't logged in yet at quant_server startup, later reconnect succeeds cleanly."""
    stubs = {}
    if "flask_cors" not in sys.modules:
        stubs["flask_cors"] = SimpleNamespace(CORS=lambda *a, **k: None)
    if "dotenv" not in sys.modules:
        stubs["dotenv"] = SimpleNamespace(load_dotenv=lambda *a, **k: None)

    with patch.dict(sys.modules, stubs):
        import quant_server as qs
        fake_mt5 = MagicMock()
        # First call simulates startup while MT5 GUI is still booting; second call simulates GUI logged in
        fake_mt5.is_connected.side_effect = [False, True]
        fake_mt5.ensure_connected.return_value = True
        monkeypatch.setattr(qs, "_mt5", fake_mt5)
        monkeypatch.setattr(qs, "_conn", {"mt5": False, "ts": 0})
        assert qs.check_conn()["mt5"] is False  # expired ts -> checks is_connected() == False
        qs._conn["ts"] = 0
        assert qs.check_conn()["mt5"] is True   # once connected, check_conn() reports True immediately


def test_mt5_replay_export_exports_tp_and_bar_close_exit_time_and_ea_retries(tmp_path, monkeypatch):
    """export_crave_replay sets real tp_price + shifts exit_time to bar close; CraveReplayEA retries failed closes."""
    import csv
    import numpy as np
    import pandas as pd
    import backtesting.mt5_replay_export as exp

    monkeypatch.setattr(exp, "_common_files_dir", lambda: tmp_path)
    # Neutralize server DST offset to isolate exact bar-duration shift math
    monkeypatch.setattr("backtesting.pipeline.mt5_downloader.ServerClock.utc_to_server_dt", lambda self, dt: dt)

    sig = SimpleNamespace(
        risk_dist=np.array([10.0, 10.0, 10.0]),
        tp_dist=np.array([25.0, 25.0, 25.0]),
    )
    ctx = SimpleNamespace(
        n=10,
        bar_minutes=5,
        O=np.full(10, 4000.0),
        ATR=np.full(10, 10.0),
        stages=[],
        base_cfg=SimpleNamespace(risk_per_trade=0.01, sl_mult=1.5),
        signals=lambda: sig,
    )
    t0 = int(pd.Timestamp("2026-01-05T10:00:00Z").value)
    t1 = int(pd.Timestamp("2026-01-05T10:15:00Z").value)
    trades = [
        {"i": 0, "t": t0, "x": t1, "d": 1, "ep": 4000.0, "sl": 3990.0, "o": "sl"},
        {"i": 1, "t": t0, "x": t1, "d": -1, "ep": 4000.0, "sl": 4010.0, "o": "timeout"},
        {"i": 2, "t": t0, "x": t1, "d": 1, "ep": 4000.0, "sl": 3990.0, "o": "signal_exit"},
    ]
    res = exp.export_crave_replay(trades, "XAUUSD=X", meta={"contract_size": 100.0}, ctx=ctx, bar_minutes=5)
    assert res["ok"] and res["trade_count"] == 3

    rows = list(csv.DictReader((tmp_path / "crave_replay.csv").open("r", encoding="utf-8")))
    assert float(rows[0]["tp_price"]) == 4025.0
    assert float(rows[1]["tp_price"]) == 3975.0
    assert rows[0]["exit_time"] == "2026.01.05 10:20:00"   # SL/TP -> bar close (+5m) so intrabar ticks fire SL/TP
    assert rows[1]["exit_time"] == "2026.01.05 10:19:59"   # timeout -> 1s before bar close
    assert rows[2]["exit_time"] == "2026.01.05 10:15:00"   # signal_exit -> bar open

    mq5 = (ROOT / "mt5" / "CraveReplayEA.mq5").read_text(encoding="utf-8")
    assert "retry_after" in mq5
    # Failed close must NOT set closed = true and orphan the trade for months
    close_fail_block = mq5.split("Close FAILED trade")[1].split("return false;")[0]
    assert "closed = true" not in close_fail_block


def test_council_payload_includes_strategy_schema_and_alias_normalization(tmp_path, monkeypatch):
    """council_payload passes tunable PARAMS/EXECUTION_RULES; clone helper maps aliases like risk_reward_ratio."""
    from backtesting.pipeline.notify import council_payload
    from backtesting.pipeline.strategies import ParamSpec, Strategy

    class _SchemaStrat(Strategy):
        key = "schema_s"
        TIMEFRAME = "5m"
        GATE_POLICY = "agnostic"
        EXECUTION_RULES = {"max_open": 3, "rr": 3.0}
        PARAMS = (ParamSpec("rr", 3.0, 1.5, 5.0, 0.5), ParamSpec("buf_atr", 1.5, 0.5, 3.0, 0.25))
        def generate(self, df):
            raise NotImplementedError

    st = _SchemaStrat()
    payload = council_payload(
        {"strategy_name": "SchemaStrat", "strategy_ref": "schema_s", "symbol": "XAUUSD=X", "days": 90},
        {"trades": 40, "expectancy_r": -0.05}, {}, strat=st,
    )
    assert payload["strategy_schema"]["tunable_params"][0]["name"] == "rr"
    assert payload["strategy_schema"]["execution_rules"]["max_open"] == 3

    stubs = {}
    if "flask_cors" not in sys.modules:
        stubs["flask_cors"] = SimpleNamespace(CORS=lambda *a, **k: None)
    if "dotenv" not in sys.modules:
        stubs["dotenv"] = SimpleNamespace(load_dotenv=lambda *a, **k: None)

    with patch.dict(sys.modules, stubs):
        import quant_server as qs
        import core.strategy_registry as reg
        monkeypatch.setattr(reg, "STRATEGIES_FILE", tmp_path / "strategies.json")
        monkeypatch.setattr(reg, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
        monkeypatch.setattr("core.backtest_endpoints.submit_backtest", lambda *a, **kw: "bt_alias_1")
        monkeypatch.setattr(qs, "push_council", lambda *a, **k: None)

        parent = reg.add_strategy({
            "id": "parent_rr", "name": "ParentRR", "adapter": "liquidity_sweep",
            "timeframe": "5m", "instruments": ["XAUUSD=X"], "execution_rules": {"rr": 2.0},
        })
        res, code = qs._clone_and_backtest_from_suggestions(
            parent,
            [{"param": "risk_reward_ratio", "value": "1:1.5_or_wider_targets", "rationale": "better hit rate"}],
        )
        assert code == 201 and res["ok"] is True
        assert res["applied"][0]["param"] == "rr_target" and res["applied"][0]["value"] == 1.5
        reg.delete_strategy(res["child_strategy"]["id"])
        reg.delete_strategy("parent_rr")
