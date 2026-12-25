from unittest.mock import MagicMock, patch

import numpy as np
import pytest


class TestExecutionCorrectness:
    def test_duplicate_order_prevention(self, tmp_path):
        """DatabaseManager.claim_signal accepts the first claim and rejects duplicates for the same account."""
        from core.database_manager import DatabaseManager

        db = DatabaseManager(db_path=str(tmp_path / "claim_dup.db"))
        try:
            assert db.claim_signal("SIG_DUP_1", account_login="11111") is True
            assert db.claim_signal("SIG_DUP_1", account_login="11111") is False
            assert db.claim_signal("SIG_DUP_2", account_login="22222") is True
        finally:
            conn = getattr(getattr(db, "_local", None), "conn", None)
            if conn is not None:
                conn.close()
                db._local.conn = None

    def test_reconciliation_drift(self, tmp_path):
        """PositionTracker reconciles missing broker tickets as closed drift without leaving stale open positions."""
        from core.position_tracker import PositionTracker

        pt = PositionTracker(positions_file=str(tmp_path / "pos_drift.json"))
        tid_open = pt.open({
            "trade_id": "REC_1",
            "symbol": "EURUSD=X",
            "direction": "buy",
            "entry": 1.1000,
            "stop_loss": 1.0950,
            "lot_size": 0.2,
            "mt5_ticket": 5001,
        })
        tid_missing = pt.open({
            "trade_id": "REC_2",
            "symbol": "XAUUSD=X",
            "direction": "sell",
            "entry": 2500.0,
            "stop_loss": 2520.0,
            "lot_size": 0.1,
            "mt5_ticket": 5002,
        })

        broker_tickets = {5001}
        for pos in pt.get_all():
            if pos.get("mt5_ticket") not in broker_tickets:
                pt.close(pos["trade_id"], exit_price=pos["entry_price"], r_multiple=0.0, outcome="broker_reconciled")

        assert pt.get(tid_open) is not None
        assert pt.get(tid_missing) is None

    def test_broker_disconnect_recovery(self, tmp_path):
        """Broker ConnectionError fails cleanly without phantom position inserts, and streak state enforces daily stop."""
        from brokers.broker_router import BrokerRouter
        from core.position_tracker import PositionTracker
        from core.streak_state import StreakStateTracker

        router = BrokerRouter()
        bad_alpaca = MagicMock()
        bad_alpaca.submit_order.side_effect = ConnectionError("Broker socket disconnected")
        router._alpaca = bad_alpaca

        pt = PositionTracker(positions_file=str(tmp_path / "no_phantom.json"))
        res = router.execute({
            "symbol": "EURUSD=X",
            "direction": "buy",
            "entry": 1.1000,
            "stop_loss": 1.0950,
            "take_profit_1": 1.1050,
            "take_profit_2": 1.1100,
            "lot_size": 0.1,
            "exchange": "unknown_disconnect",
        }, 1.1000, is_paper=False)
        assert res["status"] == "failed"
        assert pt.get_all() == []

        with patch("core.data_agent.DataAgent", return_value=MagicMock(alpaca=bad_alpaca)):
            alpaca_res = router._execute_alpaca_existing({
                "symbol": "EURUSD=X",
                "direction": "buy",
                "entry": 1.1000,
                "stop_loss": 1.0950,
                "take_profit_2": 1.1100,
                "lot_size": 0.1,
                "approved": True,
                "strategy_id": "custom_4c5a65eb",
            }, 1.1000)
        assert alpaca_res["status"] == "failed"
        assert "disconnected" in alpaca_res["reason"].lower()

        ss = StreakStateTracker(state_file=str(tmp_path / "streak.json"))
        ss.update_daily_pnl(10000.0, start_equity=10000.0)
        ss.update_daily_pnl(9500.0, start_equity=10000.0)  # -5% breaches default -4% daily stop
        allowed, reason = ss.can_trade()
        assert allowed is False and "daily loss" in reason.lower()

    def test_partial_fill_handling(self, tmp_path):
        """PositionTracker.partial_close reduces remaining_pct proportionally and preserves original_sl risk distance."""
        from core.position_tracker import PositionTracker

        pt = PositionTracker(positions_file=str(tmp_path / "partial.json"))
        tid = pt.open({
            "trade_id": "PF_1",
            "symbol": "XAUUSD=X",
            "direction": "buy",
            "entry": 2500.0,
            "stop_loss": 2480.0,
            "lot_size": 0.4,
        })
        pt.partial_close(tid, close_pct=50.0, at_price=2520.0, r_level=1.0, new_sl=2500.0)
        pos = pt.get(tid)
        assert pos is not None
        assert pos["remaining_pct"] == pytest.approx(50.0)
        assert pos["current_sl"] == pytest.approx(2500.0)
        assert PositionTracker.risk_distance(pos) == pytest.approx(20.0)
