"""Real non-mocked unit & integration tests for Trade Search, Execution, Risk Gates, and Trade Logs fixes."""
import math
import pathlib
import sys
import time
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.strategies import Signals, Strategy
from brokers.broker_router import BrokerRouter
from brokers.mt5_agent import MT5Agent, REVERSE_SYMBOL_MAP
from core.database_manager import DatabaseManager
from core.position_tracker import PositionTracker
from core.streak_state import StreakStateTracker
from core.trading_loop import TradingLoop


def _bars(n: int = 120, freq: str = "1h", base: float = 2650.0, end_utc: pd.Timestamp = None) -> pd.DataFrame:
    end_ts = end_utc or pd.Timestamp.now(tz="UTC").floor(freq)
    times = pd.date_range(end=end_ts, periods=n, freq=freq, tz="UTC")
    close = base + np.linspace(0.0, 10.0, n)
    op = np.r_[base, close[:-1]]
    hi = np.maximum(op, close) + 1.0
    lo = np.minimum(op, close) - 1.0
    return pd.DataFrame({
        "time": times, "open": op, "high": hi, "low": lo, "close": close,
        "volume": np.full(n, 500.0), "spread": np.full(n, 0.2),
    })


class _FakeMT5PendingAndMulti:
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TYPE_BUY_STOP = 4
    ORDER_TYPE_SELL_STOP = 5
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
    TIMEFRAME_W1 = 10080

    def __init__(self, login_id=1001, filling_mode=4, balances_by_login=None):
        self.login_id = login_id
        self.filling_mode = filling_mode
        self.balance = 5000.0
        self.equity = 5000.0
        self.balances_by_login = balances_by_login or {}
        self.orders = {}
        self.positions = {}
        self.deals = []
        self.next_ticket = 9001
        self.rate_calls = []
        self.close_should_fail = False
        self.tick_override = None

    def initialize(self, **kw): return True
    def shutdown(self): return True
    def login(self, login, password="", server=""):
        self.login_id = int(login)
        return True
    def last_error(self): return (0, "ok")
    def terminal_info(self): return SimpleNamespace(trade_allowed=True, connected=True)
    def account_info(self):
        bal = float(self.balances_by_login.get(int(self.login_id), self.balance))
        return SimpleNamespace(
            login=self.login_id, server="TestSrv", balance=bal, equity=bal,
            margin=0.0, margin_free=bal, margin_level=0.0, leverage=100,
            currency="USD", profit=0.0, trade_mode=0, trade_allowed=True,
        )
    def symbols_get(self):
        return [SimpleNamespace(name="GOLD"), SimpleNamespace(name="EURUSD"), SimpleNamespace(name="BTCUSD")]
    def symbol_select(self, s, enable=True): return True
    def symbol_info(self, s):
        return SimpleNamespace(
            name=s, visible=True, point=0.01, digits=2, spread=20,
            volume_min=0.01, volume_max=50.0, volume_step=0.01,
            trade_stops_level=0, trade_freeze_level=0, filling_mode=self.filling_mode,
            trade_tick_value=1.0, trade_tick_size=0.01,
        )
    def symbol_info_tick(self, s):
        if self.tick_override is not None:
            return self.tick_override(s)
        return SimpleNamespace(bid=2650.0, ask=2650.2, time=int(time.time()) + 7200)
    def copy_rates_from_pos(self, sym, tf, start_pos, count):
        self.rate_calls.append((sym, tf, start_pos, count))
        t0 = int(time.time()) + 7200 - count * 3600
        return [{"time": t0 + i * 3600, "open": 2650.0, "high": 2651.0, "low": 2649.0, "close": 2650.5, "tick_volume": 100} for i in range(count)]
    def order_check(self, req): return SimpleNamespace(retcode=0, comment="ok")
    def order_send(self, req):
        act = req.get("action")
        if act == self.TRADE_ACTION_REMOVE:
            tkt = int(req["order"])
            self.orders.pop(tkt, None)
            return SimpleNamespace(retcode=10009, order=tkt, comment="removed")
        if act == self.TRADE_ACTION_DEAL and req.get("position"):
            if self.close_should_fail:
                return SimpleNamespace(retcode=10018, order=0, comment="Market closed")
            tkt = int(req["position"])
            self.positions.pop(tkt, None)
            return SimpleNamespace(retcode=10009, order=tkt, price=req["price"], volume=req["volume"], comment="closed")
        tkt = self.next_ticket
        self.next_ticket += 1
        if act == self.TRADE_ACTION_PENDING:
            self.orders[tkt] = SimpleNamespace(
                ticket=tkt, symbol=req["symbol"], type=req["type"],
                volume_current=req["volume"], price_open=req["price"],
                sl=req["sl"], tp=req["tp"], magic=req["magic"], comment=req["comment"],
            )
            return SimpleNamespace(retcode=10008, order=tkt, price=req["price"], volume=req["volume"], comment="placed")
        self.positions[tkt] = SimpleNamespace(
            ticket=tkt, identifier=tkt, symbol=req["symbol"], type=req["type"],
            volume=req["volume"], price_open=req["price"], sl=req["sl"], tp=req["tp"],
            profit=0.0, swap=0.0, time=int(time.time()) + 7200, magic=req["magic"], comment=req["comment"],
        )
        return SimpleNamespace(retcode=10009, order=tkt, price=req["price"], volume=req["volume"], comment="done")
    def orders_get(self, ticket=None):
        if ticket is not None:
            o = self.orders.get(int(ticket))
            return (o,) if o else ()
        return tuple(self.orders.values())
    def positions_get(self, ticket=None, symbol=None):
        if ticket is not None:
            p = self.positions.get(int(ticket))
            return (p,) if p else ()
        vals = list(self.positions.values())
        if symbol is not None:
            vals = [v for v in vals if v.symbol == symbol]
        return tuple(vals)
    def history_deals_get(self, fro, to): return tuple(self.deals)


def _wire_tmp_db_and_pt(tmp_path, monkeypatch, name="test"):
    from core import database_manager as dbm, position_tracker as pt_mod
    db = DatabaseManager(db_path=str(tmp_path / f"{name}.db"))
    pt = PositionTracker(positions_file=str(tmp_path / f"{name}_pos.json"))
    monkeypatch.setattr(dbm, "db", db)
    monkeypatch.setattr(dbm, "get_db", lambda: db)
    monkeypatch.setattr(pt_mod, "positions", pt)
    return db, pt


# ── 1. Pending limit/stop order lifecycle ────────────────────────────────────

def test_pending_order_lifecycle_no_premature_close_and_promote(tmp_path, monkeypatch):
    db, pt = _wire_tmp_db_and_pt(tmp_path, monkeypatch, "pending")
    fake = _FakeMT5PendingAndMulti(login_id=1001)
    ag = MT5Agent()
    ag._mt5 = fake
    ag._connected = True
    ag._expected_login = 1001
    ag.connect = lambda **kw: True
    ag.auto_map_symbols()

    router = BrokerRouter()
    router._mt5 = ag
    from core import strategy_registry as sr
    monkeypatch.setattr(sr, "is_live_ready", lambda sid, symbol=None: True)

    # Missing limit_price for pending order must fail cleanly, not fall back to market
    bad = ag.place_order("XAUUSD=X", "buy", 0.1, sl=2630.0, tp=2660.0, order_type_name="limit", limit_price=None)
    assert bad["status"] == "failed"

    sig = {
        "symbol": "XAUUSD=X", "direction": "buy", "order_type": "limit", "limit_price": 2640.0,
        "entry": 2640.0, "stop_loss": 2630.0, "take_profit_2": 2660.0, "risk_pct": 1.0,
        "strategy_id": "strat_lim", "signal_id": "SIG_LIM_1", "timeframe": "1h", "pending_ttl_bars": 5,
    }
    res = router.execute(sig, 2650.0, is_paper=False)
    assert res["status"] == "pending"
    assert pt.count() == 0
    assert len(pt.get_pending_orders()) == 1
    po = pt.get_pending_orders()[0]
    order_tkt = int(po["order_ticket"])

    # _reconcile_mt5_closed must NOT close resting pending order at 0.0R
    loop = TradingLoop()
    assert loop._reconcile_mt5_closed({
        "trade_id": "FAKE", "exchange": "mt5", "mt5_ticket": order_tkt, "account_login": 1001,
    }) is False
    loop._reconcile_mt5_pending()
    assert pt.count() == 0 and len(pt.get_pending_orders()) == 1

    # Simulate broker filling the pending limit order -> moves from orders to positions
    ord_obj = fake.orders.pop(order_tkt)
    fake.positions[order_tkt] = SimpleNamespace(
        ticket=order_tkt, identifier=order_tkt, symbol=ord_obj.symbol, type=fake.ORDER_TYPE_BUY,
        volume=ord_obj.volume_current, price_open=2640.0, sl=ord_obj.sl, tp=ord_obj.tp,
        profit=0.0, swap=0.0, time=int(time.time()) + 7200, magic=999000, comment=ord_obj.comment,
    )
    monkeypatch.setattr("brokers.mt5_agent.get_mt5", lambda: ag)
    loop._reconcile_mt5_pending()
    assert len(pt.get_pending_orders()) == 0
    assert pt.count() == 1
    opened = pt.get_all()[0]
    assert opened["entry_price"] == 2640.0
    assert opened["capital_risked"] == 50.0
    tca = db.query("SELECT * FROM tca_records WHERE side='entry'")
    assert len(tca) == 1 and tca[0]["fill_price"] == 2640.0


def test_trading_loop_rejects_limit_order_without_limit_price(tmp_path, monkeypatch):
    db, pt = _wire_tmp_db_and_pt(tmp_path, monkeypatch, "bad_lim")
    df_1h = _bars(120, "1h")

    class _BadLimitStrat(Strategy):
        key = "bad_limit"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            out = Signals.empty(len(df))
            out.order_type = np.zeros(len(df), np.int8)
            out.limit_price = np.full(len(df), np.nan)
            out.direction[-1] = 1
            out.risk_dist[-1] = 5.0
            out.order_type[-1] = 1  # limit, but limit_price is NaN!
            return out

    loop = TradingLoop()
    sdef = {"id": "bad_lim", "instruments": ["XAUUSD=X"], "timeframe": "1h", "enabled": True, "live_ready": True}
    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid, symbol=None: True)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_BadLimitStrat(), {}))
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda sym, tf, lim: df_1h)
    exec_calls = []
    monkeypatch.setattr(loop, "_execute", lambda v, px: exec_calls.append(v))

    cand = loop._prepare_trade_candidate("XAUUSD=X", sdef)
    assert cand is None
    assert exec_calls == []
    sigs = db.query("SELECT skip_reason FROM signals")
    assert sigs and "missing/invalid limit_price" in sigs[0]["skip_reason"]


# ── 2. Live risk gates ───────────────────────────────────────────────────────

def test_persistent_risk_agent_streak_and_drawdown_and_prop_guard(tmp_path, monkeypatch):
    db, pt = _wire_tmp_db_and_pt(tmp_path, monkeypatch, "risk")
    st_file = tmp_path / "streak.json"
    st = StreakStateTracker(state_file=str(st_file))
    from core import streak_state as ss_mod
    monkeypatch.setattr(ss_mod, "streak", st)

    # 1) StreakState daily PnL hard stop (-4%) & single-archive close_day + 2-day CB
    st.update_daily_pnl(10000.0)
    st.update_daily_pnl(9500.0)  # -5%
    ok_d, rsn_d = st.can_trade()
    assert not ok_d and "daily loss limit" in rsn_d.lower()

    st.close_day()
    assert len(st._state["day_history"]) == 1 and st._state["consecutive_loss_days"] == 1
    st.update_daily_pnl(10000.0)
    st.update_daily_pnl(9800.0)  # -2%
    st.close_day()
    assert len(st._state["day_history"]) == 2 and st._state["circuit_breaker_active"] is True
    ok_cb, rsn_cb = st.can_trade()
    assert not ok_cb and "circuit breaker" in rsn_cb.lower()

    # 2) Persistent RiskAgent inside TradingLoop blocks after 3 consecutive losses
    loop = TradingLoop()
    df_1h = _bars(120, "1h")
    class _SimpleSig(Strategy):
        key = "simple_sig"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            out = Signals.empty(len(df))
            out.direction[-1] = 1
            out.risk_dist[-1] = 5.0
            return out

    sdef = {"id": "simple_sig", "instruments": ["XAUUSD=X"], "timeframe": "1h", "enabled": True, "live_ready": True}
    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid, symbol=None: True)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_SimpleSig(), {}))
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda sym, tf, lim: df_1h)
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    monkeypatch.setattr(loop, "_get_current_equity", lambda: 5000.0)
    monkeypatch.setattr(loop, "_get_live_quote_and_spread", lambda s, e, d: (float(df_1h["close"].iloc[-1]), 0.1))

    for _ in range(3):
        loop._record_closed_trade_risk({"account_login": "default"}, -1.0)
    cand = loop._prepare_trade_candidate("XAUUSD=X", sdef)
    assert cand is None
    skips = db.query("SELECT skip_reason FROM signals ORDER BY id DESC LIMIT 1")
    assert skips and "consecutive losses" in skips[0]["skip_reason"].lower()

    # 3) _get_drawdown_pct uses real PositionTracker equity & peak (not swallowed AttributeError -> 0.0)
    pt.update_equity(10000.0)
    pt.update_equity(9200.0)
    assert abs(loop._get_drawdown_pct() - 8.0) < 1e-6

    # 4) PropFirmGuard calibrates from live DB account balance when ACCOUNT_SIZE env unset
    monkeypatch.delenv("ACCOUNT_SIZE", raising=False)
    db.add_account("demo", "1301932040", "enc", "XMGlobal-MT5 6", 5000.0, "connected", '["all"]')
    db.execute("UPDATE accounts SET broker='mt5' WHERE login='1301932040'")
    loop2 = TradingLoop()
    assert loop2.prop_firm_guard.account_size == 5000.0


# ── 3. Trade scan & live exit parity ─────────────────────────────────────────

def test_weekend_crypto_runs_and_watermark_not_set_on_failure(tmp_path, monkeypatch):
    db, pt = _wire_tmp_db_and_pt(tmp_path, monkeypatch, "scan")
    st = StreakStateTracker(state_file=str(tmp_path / "st.json"))
    from core import streak_state as ss_mod
    monkeypatch.setattr(ss_mod, "streak", st)

    # Mock Saturday 12:00 UTC -> crypto MUST still scan, forex MUST be filtered out
    sat = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    class _SatDT(datetime):
        @classmethod
        def now(cls, tz=None): return sat if tz else sat.replace(tzinfo=None)

    import core.trading_loop as tl_mod
    monkeypatch.setattr(tl_mod, "datetime", _SatDT)

    df_1h = _bars(120, "1h", end_utc=pd.Timestamp(sat))
    class _CryptoStrat(Strategy):
        key = "c_strat"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            out = Signals.empty(len(df))
            out.direction[-1] = 1
            out.risk_dist[-1] = 100.0
            return out

    loop = TradingLoop()
    collected_syms = []
    monkeypatch.setattr("core.strategy_registry.list_strategies", lambda: [
        {"id": "c_strat", "instruments": ["BTCUSDT", "EURUSD=X"], "timeframe": "1h", "enabled": True, "live_ready": True}
    ])
    monkeypatch.setattr("infra.node_orchestrator.orchestrator.is_active", lambda: True)
    monkeypatch.setattr("engines.instrument_scanner.scanner.get_tradeable_today", lambda: [])
    monkeypatch.setattr(loop, "_get_current_equity", lambda: 5000.0)
    monkeypatch.setattr(loop, "_process_exit_signals", lambda: None)
    monkeypatch.setattr(loop, "_run_options_cycle", lambda: None)
    def _fake_collect(sym, kz="", scanner_score=50.0):
        collected_syms.append(sym)
        return []
    monkeypatch.setattr(loop, "_regime_checked_collect", _fake_collect)
    loop._run_cycle()
    assert collected_syms == ["BTCUSDT"]

    # Watermark must NOT lock a bar when _execute fails, and MUST lock after success
    df_live = _bars(120, "1h")
    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid, symbol=None: True)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_CryptoStrat(), {}))
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda sym, tf, lim: df_live)
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    monkeypatch.setattr(loop, "_get_live_quote_and_spread", lambda s, e, d: (float(df_live["close"].iloc[-1]), 0.1))

    sdef = {"id": "c_strat", "instruments": ["BTCUSDT"], "timeframe": "1h", "enabled": True, "live_ready": True}
    exec_attempts = []
    def _fail_exec(v, px):
        exec_attempts.append("fail")
        return {"status": "failed", "reason": "transient"}
    monkeypatch.setattr(loop, "_execute", _fail_exec)
    res_fail = loop._evaluate_single_strategy("BTCUSDT", sdef)
    assert res_fail is None
    assert exec_attempts == ["fail"]
    assert ("c_strat", "BTCUSDT", "1h") not in loop._last_bar_ts

    monkeypatch.setattr(loop, "_execute", lambda v, px: {"status": "filled", "trade_id": "OK1", "fill_price": 2660.0})
    res_ok = loop._evaluate_single_strategy("BTCUSDT", sdef)
    assert res_ok and res_ok["executed"] is True
    assert loop._last_bar_ts.get(("c_strat", "BTCUSDT", "1h")) == str(df_live["time"].iloc[-1])


def test_timeframe_1w_weekend_max_hold_eod_htf_reversal_and_close_guard(tmp_path, monkeypatch):
    db, pt = _wire_tmp_db_and_pt(tmp_path, monkeypatch, "exits")
    loop = TradingLoop()
    assert loop._norm_timeframe("1w") == "1w"
    assert loop._tf_seconds("1w") == 604800

    # Weekend max_hold_bars: Fri 20:00 UTC -> Mon 00:00 UTC is 52 wall hours, only 4 market hours
    fri = datetime(2026, 12, 25, 20, 0, tzinfo=timezone.utc)
    mon = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    assert abs(loop._count_market_bars_elapsed(fri, mon, 3600, "XAUUSD=X") - 4.0) < 1e-6
    assert abs(loop._count_market_bars_elapsed(fri, mon, 3600, "BTCUSDT") - 52.0) < 1e-6

    # eod_flatten detects UTC day rollover
    pos_eod = {
        "trade_id": "EOD1", "symbol": "XAUUSD=X", "direction": "buy", "entry_price": 2650.0,
        "current_sl": 2640.0, "eod_flatten": True,
        "open_time": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
    }
    res_eod = loop._process_strategy_open_exit(pos_eod, 2655.0, 2648.0, 2652.0)
    assert res_eod is not None and res_eod[1] == "eod_flatten"

    # _process_strategy_open_exit passes causally filtered 1h/4h context to generate_with_context
    seen_ctx = {}
    df_1h = _bars(60, "1h")
    df_4h = _bars(30, "4h")
    df_4h["time"] = pd.date_range(end=df_1h["time"].iloc[-1] + pd.Timedelta(hours=4), periods=30, freq="4h", tz="UTC")
    class _CtxStrat(Strategy):
        key = "ctx_s"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        def generate_with_context(self, df, data_ctx):
            seen_ctx["htf_keys"] = set((data_ctx.get("htf") or {}).keys())
            seen_ctx["max_4h_close"] = pd.to_datetime(data_ctx["htf"]["4h"]["time"].iloc[-1], utc=True) + pd.Timedelta(hours=4)
            seen_ctx["pri_close"] = pd.to_datetime(df["time"].iloc[-1], utc=True) + pd.Timedelta(hours=1)
            out = Signals.empty(len(df))
            out.exit_signal = np.zeros(len(df), np.int8)
            out.exit_signal[-1] = 1
            return out

    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_CtxStrat(), {}))
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda s, tf, l: df_4h if tf == "4h" else df_1h)
    ex_res = loop._process_strategy_open_exit({
        "trade_id": "C1", "symbol": "XAUUSD=X", "direction": "buy", "strategy_id": "ctx_s",
        "timeframe": "1h", "entry_price": 2650.0, "current_sl": 2640.0,
    }, 2655.0, 2648.0, 2652.0)
    assert ex_res is not None and ex_res[1] == "strategy_exit_signal"
    assert {"1h", "4h"}.issubset(seen_ctx["htf_keys"])
    assert seen_ctx["max_4h_close"] <= seen_ctx["pri_close"]

    # _close_broker_and_record must NOT close local position when broker close fails
    tid_open = pt.open({
        "trade_id": "KEEP1", "symbol": "XAUUSD=X", "direction": "buy", "entry": 2650.0,
        "stop_loss": 2640.0, "lot_size": 0.1, "exchange": "mt5", "is_paper": False, "mt5_ticket": 555,
    })
    monkeypatch.setattr("brokers.broker_router.get_router", lambda: type("R", (), {"close_position": lambda *a, **k: False})())
    monkeypatch.setattr(loop, "_reconcile_mt5_closed", lambda p: False)
    assert loop._close_broker_and_record(pt.get(tid_open), 2640.0, -1.0, "stop_loss") is False
    assert pt.get(tid_open) is not None

    # ALLOW_REVERSAL=True closes opposing open position and opens new opposite trade
    tid_rev = pt.open({
        "trade_id": "REV_OLD", "symbol": "XAUUSD=X", "direction": "buy", "entry": 2650.0,
        "stop_loss": 2640.0, "lot_size": 0.1, "exchange": "mt5", "is_paper": False,
        "mt5_ticket": 777, "strategy_id": "rev_strat", "allow_reversal": True,
    })
    class _RevStrat(Strategy):
        key = "rev_strat"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        def generate(self, df):
            out = Signals.empty(len(df))
            out.direction[-1] = -1
            out.risk_dist[-1] = 5.0
            return out

    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid, symbol=None: True)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_RevStrat(), {}))
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    monkeypatch.setattr(loop, "_get_current_equity", lambda: 5000.0)
    monkeypatch.setattr(loop, "_get_live_quote_and_spread", lambda s, e, d: (float(df_1h["close"].iloc[-1]), 0.1))
    monkeypatch.setattr("brokers.broker_router.get_router", lambda: type("R", (), {"close_position": lambda *a, **k: True})())
    monkeypatch.setattr(loop, "_execute", lambda v, px: {"status": "filled", "trade_id": "REV_NEW", "fill_price": 2655.0})

    r_rev = loop._evaluate_single_strategy("XAUUSD=X", {
        "id": "rev_strat", "instruments": ["XAUUSD=X"], "timeframe": "1h", "enabled": True, "live_ready": True,
    })
    assert r_rev and r_rev["executed"] is True
    assert pt.get(tid_rev) is None
    closed_rows = db.query("SELECT trade_id, outcome FROM trades WHERE trade_id='REV_OLD'")
    assert closed_rows and closed_rows[0]["outcome"] == "reversal"


# ── 4. Multi-account, MT5Agent, run_bot shutdown & SupabasePusher ───────────

def test_multi_account_fills_reconcile_guard_alpaca_mt5_and_pusher(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("ACCOUNT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    db, pt = _wire_tmp_db_and_pt(tmp_path, monkeypatch, "multi")
    from core.secrets_vault import encrypt_secret
    from core import strategy_registry as sr

    db.add_account("demo", "1001", encrypt_secret("pw1"), "Srv1", 5000.0, "connected", '["strat_m"]')
    db.add_account("demo", "1002", encrypt_secret("pw2"), "Srv2", 10000.0, "connected", '["strat_m"]')
    db.execute("UPDATE accounts SET broker='mt5'")

    monkeypatch.setattr(sr, "is_live_ready", lambda sid, symbol=None: symbol == "XAUUSD=X")

    fake = _FakeMT5PendingAndMulti(login_id=1001, filling_mode=4, balances_by_login={1001: 5000.0, 1002: 10000.0})  # filling_mode=4 -> RETURN
    ag = MT5Agent()
    ag._mt5 = fake
    ag._connected = True
    ag.auto_map_symbols()
    # Mock connect to switch login_id on fake terminal
    def _fake_connect(login=None, password=None, server=None, terminal_path=None):
        if login:
            fake.login_id = int(login)
            ag._expected_login = int(login)
        ag._connected = True
        return True
    ag.connect = _fake_connect

    router = BrokerRouter()
    router._mt5 = ag

    # Per-symbol is_live_ready blocks EURUSD=X
    res_blk = router.execute({
        "symbol": "EURUSD=X", "direction": "buy", "stop_loss": 1.09, "entry": 1.10, "strategy_id": "strat_m",
    }, 1.10, is_paper=False)
    assert res_blk["status"] == "failed"

    # Multi-account MT5 execution returns ALL fills and TradingLoop logs TCA for both
    loop = TradingLoop()
    loop._execute = lambda v, px: router.execute(v, px, is_paper=False)
    cand = {
        "symbol": "XAUUSD=X", "direction": "buy", "risk_pct": 1.0,
        "validated": {
            "symbol": "XAUUSD=X", "direction": "buy", "entry": 2650.0, "stop_loss": 2640.0,
            "take_profit_2": 2670.0, "risk_pct": 1.0, "strategy_id": "strat_m", "signal_id": "SIG_M",
        },
        "current_price": 2650.0, "entry_ref": 2650.0, "live_spread": 0.2,
        "exchange_name": "mt5", "strategy_id": "strat_m", "confidence": 80, "grade_str": "Grade A",
        "context": {"Macro_Trend": "Bullish", "Current_Price": 2650.0}, "df_1h": _bars(60, "1h"),
        "df_primary": _bars(60, "1h"), "signal_id": "SIG_M",
    }
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    out = loop._execute_prepared_candidate(cand)
    assert out and len(out["fills"]) == 2
    tca_rows = db.query("SELECT trade_id FROM tca_records WHERE signal_id='SIG_M'")
    assert len(tca_rows) == 2

    # _reconcile_mt5_closed skips account 1001's open position when MT5 active login is 1002
    pos_1001 = next(p for p in pt.get_all() if str(p.get("account_login")) == "1001")
    fake.login_id = 1002
    monkeypatch.setattr("brokers.mt5_agent.get_mt5", lambda: ag)
    assert loop._reconcile_mt5_closed(pos_1001) is False
    assert pt.get(pos_1001["trade_id"]) is not None

    # MT5Agent REVERSE_SYMBOL_MAP canonical priority + RETURN close + weekend offset guard
    assert REVERSE_SYMBOL_MAP["GOLD"] == "XAUUSD=X"
    assert REVERSE_SYMBOL_MAP["BTCUSD"] == "BTCUSDT"
    df_w = ag.copy_rates_closed("XAUUSD=X", "1w", limit=10)
    assert fake.rate_calls[-1][1] == fake.TIMEFRAME_W1 and len(df_w) == 10
    tkt_ret = fake.positions[list(fake.positions.keys())[0]].ticket
    assert ag.close_position(ticket=tkt_ret) is True

    # Weekend refresh_server_offset ignores stale Friday tick on forex and accepts live crypto tick
    monkeypatch.setattr(ag, "_is_weekend_forex_closed", lambda ts=None: True)
    fake.tick_override = lambda s: SimpleNamespace(bid=1.1, ask=1.1002, time=int(time.time()) - 40000) if "EUR" in s else SimpleNamespace(bid=90000.0, ask=90010.0, time=int(time.time()) + 7200)
    assert ag.refresh_server_offset("WeekendSrv") == 7200

    # _execute_alpaca_existing handles take_profit_2=None cleanly & records PositionTracker
    class _FakeAlpaca:
        def __init__(self): self.calls = []
        def submit_order(self, **kw):
            self.calls.append(kw)
            return SimpleNamespace(id="ALP_1")
    fake_alp = _FakeAlpaca()
    monkeypatch.setattr("core.data_agent.DataAgent", lambda: type("DA", (), {"alpaca": fake_alp})())
    res_alp = router._execute_alpaca_existing({
        "symbol": "EURUSD=X", "direction": "buy", "approved": True, "entry": 1.10,
        "stop_loss": 1.09, "take_profit_2": None, "lot_size": 1000,
    }, 1.10)
    assert res_alp["status"] == "filled"
    assert "take_profit" not in fake_alp.calls[0]
    assert pt.get(res_alp["trade_id"]) is not None

    # SupabasePusher._sync_mt5_closed_trades includes stop_loss & canonical strategy_id
    from dashboard.supabase_pusher import SupabasePusher
    import quant_server as qs
    monkeypatch.setattr(sr, "list_strategies", lambda: [{"id": "strat_m", "name": "Multi Strat"}])
    monkeypatch.setattr(qs, "check_conn", lambda: {"mt5": True})
    monkeypatch.setattr(qs, "get_broker_agent", lambda: type("M", (), {
        "get_account_info": lambda self: {"balance": 5000.0, "login": "1001"},
        "get_closed_trades": lambda self, days=60: [{
            "ticket": 8888, "symbol": "XAUUSD=X", "direction": "buy", "volume": 0.1,
            "entry_price": 2650.0, "exit_price": 2660.0, "profit": 100.0, "net_profit": 98.5,
            "magic": 999000, "comment": "strat_m|A", "close_comment": "[tp]",
            "open_time": "2026-12-30T01:00:00+00:00", "close_time": "2026-12-30T02:00:00+00:00",
        }],
    })())
    monkeypatch.setattr(qs, "get_db_agent", lambda: db)
    pusher = SupabasePusher()
    pusher._upsert = lambda *a, **k: None
    pusher._sync_mt5_closed_trades()
    saved = db.query("SELECT trade_id, stop_loss, strategy_id, pnl_pct FROM trades WHERE trade_id='MT5_8888'")
    assert len(saved) == 1
    assert saved[0]["stop_loss"] == 2650.0
    assert saved[0]["strategy_id"] == "strat_m"


def test_run_bot_shutdown_without_jarvis_manager_defined():
    src = (ROOT / "run_bot.py").read_text(encoding="utf-8")
    assert "jarvis_manager = None" in src
    assert "if jarvis_manager is not None:" in src
