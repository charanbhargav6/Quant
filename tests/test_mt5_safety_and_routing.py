"""Tests for MT5 safety gates, closed-bar routing, clock sync, min-lot floor, and DB idempotency."""
import pathlib
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brokers.mt5_agent import CONFIRM_PHRASE, MT5Agent
from core.database_manager import DatabaseManager
from data.market_data_router import MarketDataRouter


class _FakeMT5:
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008
    DEAL_TYPE_BUY = 0
    DEAL_TYPE_SELL = 1
    TIMEFRAME_M1 = 1
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_M30 = 30
    TIMEFRAME_H1 = 60
    TIMEFRAME_H4 = 240
    TIMEFRAME_D1 = 1440

    def __init__(self, trade_mode=0, login_id=12345, stops_level=0, check_rc=0, send_rc=10009, offset_s=7200):
        self.trade_mode = trade_mode
        self.login_id = login_id
        self.stops_level = stops_level
        self.check_rc = check_rc
        self.send_rc = send_rc
        self.offset_s = offset_s
        self.trade_allowed = True
        self.sent = []
        self.checked = []
        self.rate_calls = []
        self._requoted_once = False

    def initialize(self, **kw):
        return True

    def shutdown(self):
        return True

    def login(self, login, password="", server=""):
        return int(login) == int(self.login_id)

    def last_error(self):
        return (1, "ok")

    def terminal_info(self):
        return SimpleNamespace(trade_allowed=self.trade_allowed, connected=True)

    def account_info(self):
        return SimpleNamespace(
            login=self.login_id, server="TestBroker-Srv", balance=10000.0,
            equity=10000.0, margin=0.0, margin_free=10000.0, margin_level=0.0,
            leverage=100, currency="USD", profit=0.0, trade_mode=self.trade_mode,
            trade_allowed=self.trade_allowed,
        )

    def symbols_get(self):
        return [
            SimpleNamespace(name="EURUSDm"),
            SimpleNamespace(name="XAUUSDm"),
            SimpleNamespace(name="BTCUSD"),
        ]

    def symbol_select(self, sym, enable=True):
        return True

    def symbol_info(self, sym):
        return SimpleNamespace(
            name=sym, visible=True, point=0.01, digits=2, spread=20,
            volume_min=0.01, volume_max=50.0, volume_step=0.01,
            trade_stops_level=self.stops_level, trade_freeze_level=0,
            filling_mode=2, trade_tick_value=1.0, trade_tick_size=0.01,
        )

    def symbol_info_tick(self, sym):
        return SimpleNamespace(bid=2650.00, ask=2650.20, time=int(time.time()) + self.offset_s)

    def copy_rates_from_pos(self, sym, tf, start_pos, count):
        self.rate_calls.append((sym, tf, start_pos, count))
        t0 = int(time.time()) + self.offset_s - count * 300
        return [
            {"time": t0 + i * 300, "open": 2650.0, "high": 2651.0, "low": 2649.0, "close": 2650.5, "tick_volume": 100}
            for i in range(count)
        ]

    def order_check(self, req):
        self.checked.append(dict(req))
        return SimpleNamespace(retcode=self.check_rc, comment="checked")

    def order_send(self, req):
        self.sent.append(dict(req))
        if self.send_rc == 10004 and not self._requoted_once:
            self._requoted_once = True
            return SimpleNamespace(retcode=10004, price=0.0, order=0, volume=0.0, comment="Requote")
        if self.send_rc != 10009 and not (self.send_rc == 10004 and self._requoted_once):
            return SimpleNamespace(retcode=self.send_rc, price=0.0, order=0, volume=0.0, comment="Rejected")
        return SimpleNamespace(retcode=10009, price=req["price"], order=7771, volume=req["volume"], comment="Done")

    def history_deals_get(self, fro, to):
        t = int(time.time()) + self.offset_s
        return [
            SimpleNamespace(ticket=10, position_id=500, entry=0, symbol="XAUUSDm", type=0, volume=0.1,
                            price=2650.0, profit=0.0, commission=-0.7, swap=0.0, fee=0.0, time=t - 600, magic=999000, comment="sig"),
            SimpleNamespace(ticket=11, position_id=500, entry=1, symbol="XAUUSDm", type=1, volume=0.1,
                            price=2660.0, profit=100.0, commission=-0.7, swap=-1.3, fee=-0.5, time=t, magic=999000, comment="[tp]"),
        ]


def _setup_agent(tmp_path, fake_mt5, monkeypatch, login_id=12345):
    tmp_db = DatabaseManager(db_path=str(tmp_path / "test.db"))
    monkeypatch.setattr("core.database_manager.db", tmp_db)
    ag = MT5Agent()
    ag._mt5 = fake_mt5
    ag._connected = True
    ag._expected_login = login_id
    ag.auto_map_symbols()
    ag.refresh_server_offset("TestBroker-Srv")
    return ag, tmp_db


def test_mt5_live_unlock_stops_order_check_and_idempotency(tmp_path, monkeypatch):
    fake = _FakeMT5(trade_mode=2, login_id=55555, stops_level=50)  # min stop dist = 50 * 0.01 = 0.50
    ag, tmp_db = _setup_agent(tmp_path, fake, monkeypatch, login_id=55555)

    # 1) Real account must refuse until unlock_live phrase matches
    res_locked = ag.place_order("XAUUSD=X", "buy", 0.1, sl=2640.0, tp=2660.0, signal_id="S1")
    assert res_locked["status"] == "failed" and "locked" in res_locked["reason"].lower()

    ok, _ = ag.unlock_live("wrong phrase", "55555")
    assert not ok
    ok, _ = ag.unlock_live(CONFIRM_PHRASE, "55555")
    assert ok and ag.is_live_unlocked("55555")

    # 2) Stops within stops_level rejected BEFORE order_check / order_send
    res_stop = ag.place_order("XAUUSD=X", "buy", 0.1, sl=2650.00, tp=2660.0, signal_id="S_BAD_SL")
    assert res_stop["status"] == "failed" and len(fake.sent) == 0

    # 3) Valid order succeeds, maps XAUUSD=X -> XAUUSDm, claims DB signal_id, blocks duplicate
    res_ok = ag.place_order("XAUUSD=X", "buy", 0.1, sl=2640.0, tp=2660.0, comment="CUSTOM_LONG_NAME_OVER_26_CHARS", signal_id="S_DUP")
    assert res_ok["status"] == "filled" and res_ok["symbol"] == "XAUUSDm"
    assert len(fake.checked) == 1 and len(fake.checked[0]["comment"]) <= 26

    # Restart simulation: brand-new MT5Agent pointing at same DB refuses duplicate signal_id
    ag2 = MT5Agent()
    ag2._mt5 = fake
    ag2._connected = True
    ag2._expected_login = 55555
    ag2._symbol_overrides = ag._symbol_overrides
    res_dup = ag2.place_order("XAUUSD=X", "buy", 0.1, sl=2640.0, tp=2660.0, signal_id="S_DUP")
    assert res_dup["status"] == "rejected" and len(fake.sent) == 1


def test_mt5_order_check_block_requote_retry_and_minlot_floor(tmp_path, monkeypatch):
    fake = _FakeMT5(check_rc=10016)
    ag, _ = _setup_agent(tmp_path, fake, monkeypatch)
    r = ag.place_order("EURUSD=X", "buy", 0.1, sl=2640.0, tp=2660.0)
    assert r["status"] == "failed" and len(fake.sent) == 0

    # Requote retry recovers cleanly
    fake2 = _FakeMT5(send_rc=10004)
    ag2, _ = _setup_agent(tmp_path, fake2, monkeypatch)
    r2 = ag2.place_order("EURUSD=X", "buy", 0.1, sl=2640.0, tp=2660.0)
    assert r2["status"] == "filled" and len(fake2.sent) == 2

    # Tiny lot below lot_min floors to 0.0 instead of rounding UP and over-risking
    lot = ag2.calculate_lot_size("XAUUSD=X", equity=100.0, risk_pct=0.5, entry=2650.0, sl=2640.0)
    assert lot == 0.0


def test_mt5_closed_bars_offset_net_pnl_and_router(tmp_path, monkeypatch):
    fake = _FakeMT5(offset_s=7200)
    ag, _ = _setup_agent(tmp_path, fake, monkeypatch)

    # Closed rates must query start_pos=1 and convert server timestamps (+7200s) back to UTC
    df = ag.copy_rates_closed("XAUUSD=X", "5m", limit=30)
    assert fake.rate_calls[-1][0] == "XAUUSDm"
    assert fake.rate_calls[-1][2] == 1
    assert abs((df["time"].iloc[-1].timestamp()) - time.time()) < 600

    # Closed trades include net_profit = profit + commission + swap + fee
    closed = ag.get_closed_trades(days=7)
    assert len(closed) == 1 and abs(closed[0]["net_profit"] - 97.5) < 1e-6

    # MarketDataRouter must route exchange="mt5" via _fetch_mt5 without falling back to yfinance
    router = MarketDataRouter()
    monkeypatch.setattr(router, "_try_websocket", lambda *a, **k: None)
    with patch.object(router, "_fetch_mt5", return_value=df) as mock_mt5_fetch, \
         patch.object(router, "_fetch_fallback") as mock_fb:
        res_df = router.get_ohlcv("EURUSD=X", "5m", limit=30, force_fresh=True)
        assert mock_mt5_fetch.call_count == 1
        assert mock_fb.call_count == 0
        assert res_df is not None and len(res_df) == 30
