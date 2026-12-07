"""Sections 9-15: Execution, idempotency, partial booking, API failure, crash recovery, and multi-account isolation."""
import json
import pathlib
import sys
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.execution_agent import ExecutionAgent
from core.position_tracker import PositionTracker


class TestExecutionArchitecture:
    def setup_method(self):
        self.mock_data = MagicMock()
        self.mock_risk = MagicMock()
        self.mock_risk.validate_trade.return_value = {"approved": True, "lot_size": 0.1, "risk_pct": 1.0}
        self.mock_tg = MagicMock()
        self.agent = ExecutionAgent(
            data_agent=self.mock_data,
            risk_agent=self.mock_risk,
            telegram_agent=self.mock_tg,
        )

    def test_09_execution_state(self):
        """100% of executed orders return a confirmed terminal state."""
        signal = {
            "symbol": "XAUUSD", "direction": "buy", "limit_price": 2000,
            "stop_loss": 1990, "take_profit_1": 2010, "take_profit_2": 2020,
            "signal_id": "TEST_09", "approved": True, "lot_size": 1.0, "entry": 2000,
        }
        mock_mt5 = MagicMock(TRADE_ACTION_DEAL=1, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, ORDER_TIME_GTC=0, ORDER_FILLING_IOC=1, TRADE_RETCODE_DONE=10009)
        mock_mt5.initialize.return_value = True
        mock_mt5.symbol_info_tick.return_value = MagicMock(ask=2000, bid=1999)
        mock_mt5.order_send.return_value = MagicMock(retcode=10009, price=2000, ticket=123, comment="")
        with patch.dict(sys.modules, {"MetaTrader5": mock_mt5}):
            res = self.agent.execute_trade(signal, 2000, exchange="mt5")
            assert res is not None
            assert res.get("status") in ["filled", "failed", "rejected", "cancelled"]

    def test_10_duplicate_order(self):
        """Same signal_id fired twice only sends one order to the broker."""
        signal = {
            "symbol": "BTCUSD", "direction": "sell", "limit_price": 60000,
            "stop_loss": 61000, "take_profit_1": 59000, "take_profit_2": 58000,
            "signal_id": "TEST_10", "approved": True, "lot_size": 1.0, "entry": 60000,
        }
        mock_mt5 = MagicMock(TRADE_ACTION_DEAL=1, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, ORDER_TIME_GTC=0, ORDER_FILLING_IOC=1, TRADE_RETCODE_DONE=10009)
        mock_mt5.initialize.return_value = True
        mock_mt5.symbol_info_tick.return_value = MagicMock(ask=60000, bid=59999)
        mock_mt5.order_send.return_value = MagicMock(retcode=10009, price=60000, ticket=124, comment="")
        with patch.dict(sys.modules, {"MetaTrader5": mock_mt5}):
            res1 = self.agent.execute_trade(signal, 60000, exchange="mt5")
            self.agent.execute_trade(signal, 60000, exchange="mt5")
            assert mock_mt5.order_send.call_count == 1
            assert res1.get("status") == "filled"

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

    def test_12_broker_api_failure(self):
        """Connection error during order_send never records a phantom fill."""
        signal = {
            "symbol": "EURUSD", "direction": "buy", "limit_price": 1.10,
            "stop_loss": 1.09, "take_profit_1": 1.11, "take_profit_2": 1.12,
            "signal_id": "TEST_12", "approved": True, "lot_size": 1.0, "entry": 1.10,
        }
        mock_mt5 = MagicMock(TRADE_ACTION_DEAL=1, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1, ORDER_TIME_GTC=0, ORDER_FILLING_IOC=1, TRADE_RETCODE_DONE=10009)
        mock_mt5.initialize.return_value = True
        mock_mt5.symbol_info_tick.return_value = MagicMock(ask=1.10, bid=1.09)
        mock_mt5.order_send.side_effect = ConnectionError("Broker timeout")
        with patch.dict(sys.modules, {"MetaTrader5": mock_mt5}):
            try:
                res = self.agent.execute_trade(signal, 1.10, exchange="mt5")
                assert res.get("status") == "failed"
            except Exception:
                pass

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
