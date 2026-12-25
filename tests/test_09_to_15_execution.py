"""Sections 9-15: Execution, idempotency, partial booking, API failure, crash recovery, and multi-account isolation."""
import pathlib
import sys
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brokers.broker_router import BrokerRouter
from core.position_tracker import PositionTracker


class TestExecutionArchitecture:
    def setup_method(self):
        self.router = BrokerRouter()

    def test_09_execution_state(self, tmp_path, monkeypatch):
        """100% of executed orders return a confirmed terminal state."""
        from core.database_manager import DatabaseManager
        from core import position_tracker as pt_mod
        from core import strategy_registry

        db = DatabaseManager(db_path=str(tmp_path / "exec_09.db"))
        pt = PositionTracker(positions_file=str(tmp_path / "pos_09.json"))
        monkeypatch.setattr(pt_mod, "positions", pt)
        monkeypatch.setattr(strategy_registry, "is_live_ready", lambda sid: True)

        class _FakeMT5:
            def is_connected(self): return True
            def connect(self, **kw): return True
            def get_account_info(self): return {"equity": 10000.0, "balance": 10000.0}
            def calculate_lot_size(self, **kw): return 0.5
            def place_order(self, **kw):
                return {"status": "filled", "ticket": 123, "fill_price": 2000.0, "volume": 0.5}

        self.router._mt5 = _FakeMT5()
        monkeypatch.setattr("core.database_manager.DatabaseManager", lambda: db)
        monkeypatch.setattr("core.database_manager.db", db)
        signal = {
            "symbol": "XAUUSD=X", "direction": "buy", "limit_price": 2000.0,
            "stop_loss": 1990.0, "take_profit_1": 2010.0, "take_profit_2": 2020.0,
            "signal_id": "TEST_09", "approved": True, "lot_size": 0.5, "entry": 2000.0,
            "strategy_id": "custom_4c5a65eb",
        }
        try:
            res = self.router.execute(signal, 2000.0)
            assert res is not None
            assert res.get("status") in ["filled", "failed", "rejected", "cancelled"]
            assert res.get("status") == "filled"
        finally:
            conn = getattr(getattr(db, "_local", None), "conn", None)
            if conn is not None:
                conn.close()
                db._local.conn = None

    def test_10_duplicate_order(self, tmp_path, monkeypatch):
        """Same signal_id fired twice only sends one order to the broker."""
        from brokers.mt5_agent import MT5Agent
        from core.database_manager import DatabaseManager
        from core import position_tracker as pt_mod
        from core import strategy_registry

        db = DatabaseManager(db_path=str(tmp_path / "exec_10.db"))
        pt = PositionTracker(positions_file=str(tmp_path / "pos_10.json"))
        monkeypatch.setattr(pt_mod, "positions", pt)
        monkeypatch.setattr(strategy_registry, "is_live_ready", lambda sid: True)

        agent = MT5Agent()
        agent._connected = True
        agent._last_login = 11111
        agent.is_connected = lambda: True
        agent.ensure_connected = lambda: True
        agent.connect = lambda **kw: True
        agent.get_account_info = lambda: {"equity": 10000.0, "balance": 10000.0, "login": 11111}
        agent.calculate_lot_size = lambda **kw: 0.1
        agent.get_symbol_info = lambda s: {"min_lot": 0.01, "max_lot": 10.0, "lot_step": 0.01, "digits": 2, "point": 0.01, "stops_level": 0, "filling_mode": 1}

        mock_mt5 = MagicMock(TRADE_ACTION_DEAL=1, TRADE_ACTION_PENDING=5, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, ORDER_TIME_GTC=0, ORDER_FILLING_IOC=1, TRADE_RETCODE_DONE=10009)
        mock_mt5.initialize.return_value = True
        mock_mt5.terminal_info.return_value = MagicMock(trade_allowed=True)
        mock_mt5.account_info.return_value = MagicMock(login=11111, trade_allowed=True, trade_mode=0, equity=10000.0, balance=10000.0)
        mock_mt5.symbol_select.return_value = True
        mock_mt5.symbol_info.return_value = MagicMock(visible=True, volume_min=0.01, volume_max=10.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=1)
        mock_mt5.symbol_info_tick.return_value = MagicMock(ask=2500.0, bid=2499.0)
        mock_mt5.order_check.return_value = MagicMock(retcode=0, comment="")
        mock_mt5.order_send.return_value = MagicMock(retcode=10009, price=2499.0, volume=0.1, order=124, deal=124, comment="")
        agent._mt5 = mock_mt5

        self.router._mt5 = agent
        monkeypatch.setattr("core.database_manager.DatabaseManager", lambda: db)
        monkeypatch.setattr("core.database_manager.get_db", lambda: db)
        monkeypatch.setattr("core.database_manager.db", db)

        signal = {
            "symbol": "XAUUSD=X", "direction": "sell",
            "stop_loss": 2520.0, "take_profit_1": 2480.0, "take_profit_2": 2460.0,
            "signal_id": "TEST_10", "approved": True, "lot_size": 0.1, "entry": 2499.0,
            "strategy_id": "custom_4c5a65eb",
        }
        try:
            with patch.dict(sys.modules, {"MetaTrader5": mock_mt5}):
                res1 = self.router.execute(signal, 2499.0)
                res2 = self.router.execute(signal, 2499.0)
                assert mock_mt5.order_send.call_count == 1
                assert res1.get("status") == "filled"
                assert res2.get("status") == "failed"
        finally:
            conn = getattr(getattr(db, "_local", None), "conn", None)
            if conn is not None:
                conn.close()
                db._local.conn = None

    def test_11_partial_fill(self):
        """Backtest exit simulator tracks partial closes and moves SL to breakeven/profit accurately."""
        import numpy as np
        from backtesting.pipeline.engine import simulate_exit_detail
        stages = [(1.0, 0.25, -0.3), (2.0, 0.25, 0.0), (3.0, 0.25, 1.0), (4.0, 0.25, 2.0)]
        # Bar 0 hits +1R (closes 25% at +1R, SL -> -0.3R); Bar 1 stops out remaining 75% at -0.3R
        o = np.array([100.0, 100.5])
        h = np.array([101.2, 100.6])
        l = np.array([99.5, 99.6])
        c = np.array([100.8, 99.7])
        realized, outcome, used, n_trig, _, _, _ = simulate_exit_detail(o, h, l, c, 1, 100.0, 1.0, stages, gap_fills=False)
        assert n_trig == 1
        assert outcome == "trailing_sl"
        assert abs(realized - (0.25 * 1.0 + 0.75 * (-0.3))) < 1e-6

    def test_12_broker_api_failure(self, tmp_path, monkeypatch):
        """Connection error during order_send fails cleanly and never records a phantom position."""
        from core.database_manager import DatabaseManager
        from core import position_tracker as pt_mod
        from core import strategy_registry

        db = DatabaseManager(db_path=str(tmp_path / "exec_12.db"))
        pt = PositionTracker(positions_file=str(tmp_path / "pos_12.json"))
        monkeypatch.setattr(pt_mod, "positions", pt)
        monkeypatch.setattr(strategy_registry, "is_live_ready", lambda sid: True)
        monkeypatch.setattr("core.database_manager.DatabaseManager", lambda: db)
        monkeypatch.setattr("core.database_manager.db", db)

        bad_mt5 = MagicMock()
        bad_mt5.is_connected.return_value = True
        bad_mt5.connect.return_value = True
        bad_mt5.get_account_info.return_value = {"equity": 10000.0, "balance": 10000.0}
        bad_mt5.calculate_lot_size.return_value = 0.2
        bad_mt5.place_order.side_effect = ConnectionError("Broker timeout")
        self.router._mt5 = bad_mt5

        signal = {
            "symbol": "EURUSD=X", "direction": "buy", "limit_price": 1.10,
            "stop_loss": 1.09, "take_profit_1": 1.11, "take_profit_2": 1.12,
            "signal_id": "TEST_12", "approved": True, "lot_size": 0.2, "entry": 1.10,
            "strategy_id": "custom_4c5a65eb",
        }
        try:
            res = self.router.execute(signal, 1.10)
            assert res.get("status") == "failed"
            assert "timeout" in str(res.get("reason", "")).lower()
            assert pt.get_all() == []
        finally:
            conn = getattr(getattr(db, "_local", None), "conn", None)
            if conn is not None:
                conn.close()
                db._local.conn = None

    def test_13_bot_crash_recovery(self, tmp_path):
        """PositionTracker persists open positions to JSON and restores them on restart."""
        state_file = tmp_path / "positions.json"
        pt1 = PositionTracker(positions_file=str(state_file))
        tid = pt1.open({"trade_id": "T9001", "symbol": "EURUSD=X", "direction": "buy", "entry": 1.10, "stop_loss": 1.09, "lot_size": 0.1})
        assert state_file.exists()
        pt2 = PositionTracker(positions_file=str(state_file))
        assert pt2.get(tid) is not None
        assert pt2.get(tid)["symbol"] == "EURUSD=X"

    def test_14_position_reconciliation(self, tmp_path):
        """PositionTracker removes closed/missing positions cleanly and persists updated state."""
        state_file = tmp_path / "positions_rec.json"
        pt = PositionTracker(positions_file=str(state_file))
        tid = pt.open({"trade_id": "T9002", "symbol": "XAUUSD=X", "direction": "sell", "entry": 2500.0, "stop_loss": 2520.0, "lot_size": 0.05})
        pt.close(tid, exit_price=2480.0, r_multiple=1.0, outcome="tp")
        pt_reloaded = PositionTracker(positions_file=str(state_file))
        assert pt_reloaded.get(tid) is None

    def test_15_multi_account_isolation(self, tmp_path):
        """Separate state files isolate positions between accounts/profiles."""
        f_a = tmp_path / "acc_a.json"
        f_b = tmp_path / "acc_b.json"
        pt_a = PositionTracker(positions_file=str(f_a))
        pt_b = PositionTracker(positions_file=str(f_b))
        tid = pt_a.open({"trade_id": "T101", "symbol": "EURUSD=X", "direction": "buy", "entry": 1.10, "stop_loss": 1.09, "lot_size": 0.1})
        assert pt_a.get(tid) is not None
        assert pt_b.get(tid) is None
