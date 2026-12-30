"""Real integration & unit tests for Data Incoming, Outgoing, DB Cache, Telegram, and Isolation fixes."""
from __future__ import annotations

import json
import pathlib
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_conftest_isolates_db_and_state_from_production():
    import config.config as cfg
    from backtesting.pipeline import settings as bt_settings
    from core import database_manager as dm

    prod_db_dir = (ROOT / "Database").resolve()
    prod_state_dir = (ROOT / "State").resolve()

    assert pathlib.Path(cfg.DB_PATH).resolve().parent != prod_db_dir
    assert pathlib.Path(cfg.STATE_DIR).resolve() != prod_state_dir
    assert pathlib.Path(dm.db.db_path).resolve().parent != prod_db_dir
    assert pathlib.Path(bt_settings.DB_PATH).resolve().parent != prod_db_dir
    assert pathlib.Path(bt_settings.CACHE_DIR).resolve().parent != (ROOT / "data").resolve()


def test_database_manager_cache_ohlcv_upsert_limit_prune_and_save_trade(tmp_path):
    from core.database_manager import DatabaseManager

    db = DatabaseManager(db_path=str(tmp_path / "pipe_test.db"))
    now = datetime.now(timezone.utc).replace(microsecond=0)

    # 1) cache_ohlcv upserts forming candle updates instead of freezing via INSERT OR IGNORE
    t0 = now - timedelta(hours=2)
    t1 = now - timedelta(hours=1)
    df1 = pd.DataFrame([
        {"time": t0, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10.0},
        {"time": t1, "open": 100.5, "high": 102.0, "low": 100.0, "close": 101.0, "volume": 12.0},
    ])
    db.cache_ohlcv("EURUSD=X", "1h", df1)

    df2 = pd.DataFrame([
        {"time": t1, "open": 100.5, "high": 106.0, "low": 100.0, "close": 105.0, "volume": 35.0},
    ])
    db.cache_ohlcv("EURUSD=X", "1h", df2)

    # 2) get_cached_ohlcv succeeds for limit < 20 when rows exist (not rejected for < 20 rows)
    got = db.get_cached_ohlcv("EURUSD=X", "1h", limit=2)
    assert got is not None and len(got) == 2
    assert got["close"].iloc[-1] == pytest.approx(105.0)
    assert got["volume"].iloc[-1] == pytest.approx(35.0)

    # Large limit request still returns None when cache has < 20 rows
    assert db.get_cached_ohlcv("EURUSD=X", "1h", limit=250) is None

    # 3) prune_old_ohlcv handles ISO 'T' timestamps cleanly on boundary day
    old_ts = now - timedelta(hours=26)
    df_old = pd.DataFrame([
        {"time": old_ts, "open": 98.0, "high": 99.0, "low": 97.0, "close": 98.5, "volume": 5.0},
    ])
    db.cache_ohlcv("EURUSD=X", "1h", df_old)
    deleted = db.prune_old_ohlcv(keep_days=1)
    assert deleted == 1
    remaining = db.get_cached_ohlcv("EURUSD=X", "1h", limit=10)
    assert remaining is not None and len(remaining) == 2

    # 4) save_trade generates UUID when trade_id omitted and defaults stop_loss cleanly
    ok = db.save_trade({
        "symbol": "XAUUSD=X",
        "direction": "buy",
        "entry_price": 2650.0,
        "exit_price": 2665.0,
        "volume": 0.10,
        "is_paper": False,
        "close_time": now.isoformat(),
    })
    assert ok is True
    rows = db.query("SELECT trade_id, stop_loss, lot_size FROM trades")
    assert len(rows) == 1
    assert rows[0]["trade_id"] is not None and len(rows[0]["trade_id"]) >= 8
    assert rows[0]["stop_loss"] == 0.0
    assert rows[0]["lot_size"] == pytest.approx(0.10)

    # 5) Concurrent writes succeed cleanly under _write_lock
    errors = []

    def _worker(idx: int):
        try:
            for k in range(5):
                db.save_trade({
                    "trade_id": f"CONC_{idx}_{k}",
                    "symbol": "EURUSD=X",
                    "direction": "sell",
                    "entry_price": 1.10,
                    "stop_loss": 1.11,
                    "lot_size": 0.05,
                    "close_time": now.isoformat(),
                })
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors


def test_market_data_router_cache_keyed_on_limit(monkeypatch, tmp_path):
    from core.database_manager import DatabaseManager
    from core import database_manager as dm
    from data.market_data_router import MarketDataRouter

    test_db = DatabaseManager(db_path=str(tmp_path / "router_cache.db"))
    monkeypatch.setattr(dm, "db", test_db)

    router = MarketDataRouter()
    t0 = pd.Timestamp("2025-02-03T00:00:00Z")

    def _make_bars(n: int) -> pd.DataFrame:
        times = pd.date_range(t0, periods=n, freq="1h", tz="UTC")
        return pd.DataFrame({
            "time": times,
            "open": np.full(n, 1.1000),
            "high": np.full(n, 1.1010),
            "low": np.full(n, 1.0990),
            "close": np.linspace(1.1000, 1.1050, n),
            "volume": np.full(n, 100.0),
        })

    fetch_calls = []

    def _fake_fetch_mt5(symbol, timeframe, limit):
        fetch_calls.append(limit)
        return _make_bars(limit)

    monkeypatch.setattr(router, "_try_websocket", lambda *a, **k: None)
    monkeypatch.setattr(router, "_fetch_mt5", _fake_fetch_mt5)

    # First call fetches 50 bars
    df50 = router.get_ohlcv("EURUSD=X", "1h", limit=50)
    assert df50 is not None and len(df50) == 50
    assert fetch_calls == [50]

    # Larger limit=250 must NOT treat limit=50 cache entry as fresh
    df250 = router.get_ohlcv("EURUSD=X", "1h", limit=250)
    assert df250 is not None and len(df250) == 250
    assert fetch_calls == [50, 250]

    # Smaller limit=100 CAN be served from cached 250-bar window without fetching again
    df100 = router.get_ohlcv("EURUSD=X", "1h", limit=100)
    assert df100 is not None and len(df100) == 100
    assert fetch_calls == [50, 250]


def test_data_agent_alpaca_tf_and_mt5_offset_and_ws_routing(monkeypatch):
    from core.data_agent import DataAgent
    from interfaces.websocket_manager import WebSocketManager

    # 1) Alpaca TimeFrame mapping preserves 5Min / 15Min / 4Hour
    da = DataAgent.__new__(DataAgent)
    da.alpaca = object()  # v2 TradingClient (no get_bars)
    da.binance = None

    captured_reqs = []

    class _FakeBarsResp:
        def __init__(self, sym):
            self.df = pd.DataFrame({
                "symbol": [sym],
                "timestamp": [pd.Timestamp("2025-02-03T14:00:00Z")],
                "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.5], "volume": [500.0],
            }).set_index(["symbol", "timestamp"])

    class _FakeStockData:
        def get_stock_bars(self, req):
            captured_reqs.append(req)
            return _FakeBarsResp("AAPL")

    da.alpaca_stock_data = _FakeStockData()

    for tf_str, expected_amt, expected_unit in (
        ("5m", 5, "Minute"),
        ("15m", 15, "Minute"),
        ("4h", 4, "Hour"),
    ):
        df_a = da.get_ohlcv("AAPL", exchange="alpaca", timeframe=tf_str, limit=10)
        assert df_a is not None and len(df_a) == 1
        assert df_a["time"].dt.tz is not None
        req = captured_reqs[-1]
        assert req.timeframe.amount == expected_amt
        assert expected_unit.lower() in str(req.timeframe.unit).lower()

    # 2) MT5 fallback normalizes symbol and subtracts broker server offset
    from brokers import mt5_agent as ma_mod
    fake_mt5_agent = ma_mod.MT5Agent.__new__(ma_mod.MT5Agent)
    fake_mt5_agent._symbol_overrides = {}
    fake_mt5_agent._server_offset_s = 7200  # UTC+2
    monkeypatch.setattr(fake_mt5_agent, "copy_rates_closed", lambda *a, **k: None)
    monkeypatch.setattr(ma_mod, "get_mt5", lambda: fake_mt5_agent)

    import types
    srv_epoch = int(pd.Timestamp("2025-02-03T12:00:00Z").timestamp())  # represents 10:00Z on UTC+2 server
    fake_calls = []

    def _fake_copy_rates_from_pos(sym, tf, start_pos, count):
        fake_calls.append((sym, tf, start_pos, count))
        return np.array(
            [(srv_epoch, 2650.0, 2652.0, 2648.0, 2651.0, 42)],
            dtype=[("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("tick_volume", "i8")],
        )

    fake_mt5 = types.SimpleNamespace(
        TIMEFRAME_M1=1, TIMEFRAME_M5=5, TIMEFRAME_M15=15, TIMEFRAME_M30=30,
        TIMEFRAME_H1=60, TIMEFRAME_H4=240, TIMEFRAME_D1=1440, TIMEFRAME_W1=10080,
        initialize=lambda *a, **k: True,
        copy_rates_from_pos=_fake_copy_rates_from_pos,
    )
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5)

    df_m = da.get_ohlcv("XAUUSD=X", exchange="mt5", timeframe="1h", limit=5)
    assert fake_calls and fake_calls[0][0] == "GOLD"
    assert df_m is not None and len(df_m) == 1
    assert df_m["time"].iloc[0] == pd.Timestamp("2025-02-03T10:00:00Z")

    # 3) WebSocketManager routes get_live_price fallback to the symbol's configured exchange (mt5, not alpaca)
    ws = WebSocketManager()
    assert "EURUSD=X" in ws._mt5_symbols
    ws._store.update("BTCUSDT", "tick", {"time": "2025-02-03T00:00:00Z", "open": 1, "high": 2, "low": 1, "close": 95000.0, "volume": 0})
    assert ws.get_live_price("BTCUSDT") == pytest.approx(95000.0)

    seen_exchanges = []

    class _FakeDA:
        def get_ohlcv(self, symbol, exchange="alpaca", timeframe="1m", limit=2):
            seen_exchanges.append((symbol, exchange))
            return pd.DataFrame([{"time": pd.Timestamp("2025-02-03T00:00:00Z"), "open": 1.1, "high": 1.1, "low": 1.1, "close": 1.1025, "volume": 10}])

    monkeypatch.setattr("core.data_agent.get_data_agent", lambda: _FakeDA())
    px = ws.get_live_price("EURUSD=X")
    assert px == pytest.approx(1.1025)
    assert seen_exchanges == [("EURUSD=X", "mt5")]


def test_data_store_quality_gates_d1_weekly_and_sig(monkeypatch, tmp_path):
    from backtesting.pipeline import data_store as ds, settings as S

    # 1) quality_report rejects OHLC violations, dup_times, and all-zero spreads
    start, end = date(2025, 1, 1), date(2025, 4, 30)
    days = pd.date_range(start, end, freq="B", tz="UTC")
    clean = pd.DataFrame({
        "time": days, "open": 1.10, "high": 1.11, "low": 1.09, "close": 1.105,
        "volume": 1000.0, "spread": 0.00012, "real_volume": 0.0,
    })
    assert ds.quality_report(clean, "EURUSD=X", start, end, bar_minutes=1440)["ok"] is True

    zero_sp = clean.copy()
    zero_sp["spread"] = 0.0
    q_z = ds.quality_report(zero_sp, "EURUSD=X", start, end, bar_minutes=1440)
    assert q_z["zero_spread_pct"] == 100.0
    assert q_z["ok"] is False
    assert ds.quality_report(zero_sp, "EURUSD=X", start, end, bar_minutes=1440, allow_zero_spread=True)["ok"] is True

    bad_ohlc = clean.copy()
    bad_ohlc.loc[0, "high"] = bad_ohlc.loc[0, "low"] - 0.02
    assert ds.quality_report(bad_ohlc, "EURUSD=X", start, end, bar_minutes=1440)["ok"] is False

    dups = pd.concat([clean, clean.iloc[:2]], ignore_index=True)
    assert ds.quality_report(dups, "EURUSD=X", start, end, bar_minutes=1440)["ok"] is False

    # Explicit 0-spread CSV resampled to 60m fails quality ok=False
    t15 = pd.date_range("2025-02-03T00:00:00Z", periods=30 * 96, freq="15min", tz="UTC")
    t15 = t15[t15.dayofweek < 5]
    p_zero_csv = tmp_path / "explicit_zero_spread.csv"
    pd.DataFrame({
        "time": t15, "open": 1.10, "high": 1.101, "low": 1.099, "close": 1.1005,
        "volume": 100.0, "spread": 0.0,
    }).to_csv(p_zero_csv, index=False)
    _, q_zero_60, _ = ds.load_ohlcv_file(p_zero_csv, symbol="EURUSD=X", target_minutes=60, contract_size=100_000.0)
    assert q_zero_60["zero_spread_pct"] == 100.0
    assert q_zero_60["ok"] is False

    # 2) Weekly W-SUN resampling + quality_report matches Mon-Fri weeks cleanly
    m1_w_times = pd.date_range("2025-01-06T00:00:00Z", "2025-04-25T23:59:00Z", freq="1h", tz="UTC")
    m1_w_times = m1_w_times[m1_w_times.dayofweek < 5]
    df_h1 = pd.DataFrame({
        "time": m1_w_times, "open": 1.10, "high": 1.102, "low": 1.098, "close": 1.101,
        "tick_count": 50.0, "spread_mean": 0.00012, "spread_max": 0.0002, "real_volume": 0.0,
    })
    wbars = ds.build_bars(df_h1, minutes=10080)
    qw = ds.quality_report(wbars, "EURUSD=X", date(2025, 1, 6), date(2025, 4, 25), bar_minutes=10080)
    assert qw["coverage"] == 1.0 and qw["ok"] is True

    # 3) Broker D1 alignment anchors at exact UTC server midnight even with late first bar
    late_h1 = df_h1[df_h1["time"].dt.hour >= 1].copy()
    d_brk = ds.build_bars(late_h1, minutes=1440, d1_mode="broker", winter=2, rule="none")
    # 2025-01-06 broker midnight on UTC+2 is 2025-01-05T22:00:00Z
    assert d_brk["time"].iloc[0] == pd.Timestamp("2025-01-05T22:00:00Z")
    qd_brk = ds.quality_report(d_brk, "EURUSD=X", date(2025, 1, 6), date(2025, 4, 25), bar_minutes=1440, d1_mode="broker")
    assert qd_brk["coverage"] >= 0.95 and qd_brk["ok"] is True

    # 4) _m1_window_sig includes ServerClock offset and DST rule
    cdir = tmp_path / "m1_sig_cache"
    ds.write_day("EURUSD=X", date(2025, 2, 3), df_h1.iloc[:24], cache_dir=cdir)
    monkeypatch.setattr(S, "SERVER_UTC_OFFSET_WINTER", 2)
    monkeypatch.setattr(S, "SERVER_DST_RULE", "us")
    sig1 = ds._m1_window_sig("EURUSD=X", date(2025, 2, 3), date(2025, 2, 3), cache_dir=cdir)
    monkeypatch.setattr(S, "SERVER_UTC_OFFSET_WINTER", 0)
    monkeypatch.setattr(S, "SERVER_DST_RULE", "none")
    sig2 = ds._m1_window_sig("EURUSD=X", date(2025, 2, 3), date(2025, 2, 3), cache_dir=cdir)
    assert sig1 != sig2


def test_mt5_downloader_failed_fetches_not_blacklisted_empty(tmp_path, monkeypatch):
    from backtesting.pipeline import mt5_downloader as dl, data_store as ds

    class _SymInfo:
        name = "EURUSD"
        digits = 5
        point = 0.00001
        trade_contract_size = 100_000.0
        volume_min = 0.01

    class _FailingMT5:
        TIMEFRAME_M1 = 1
        COPY_TICKS_ALL = 0

        def initialize(self, **kwargs): return True
        def shutdown(self): pass
        def last_error(self): return (-1, "simulated timeout")
        def symbol_info(self, sym): return _SymInfo() if sym == "EURUSD" else None
        def symbol_select(self, sym, flag): return True
        def symbols_get(self): return [_SymInfo()]
        def copy_ticks_range(self, *a, **k): return None
        def copy_rates_range(self, *a, **k): return None

    monkeypatch.setattr(dl.S, "DOWNLOAD_RETRIES", 1)
    end_d = date.today() - timedelta(days=5)
    # Pick a weekday
    while end_d.weekday() >= 5:
        end_d -= timedelta(days=1)

    cdir = tmp_path / "dl_cache"
    summary = dl.download("EURUSD=X", days=1, mode="ticks", mt5=_FailingMT5(), cache_dir=cdir, end=end_d)
    assert summary["failed"] >= 1
    assert summary["empty"] == 0

    meta = ds.load_meta("EURUSD=X", cache_dir=cdir)
    assert meta["days"][end_d.isoformat()]["status"] == "failed"

    # Must still be retried on subsequent m1 or ticks download (not permanently skipped as 'empty')
    retry_m1 = dl.days_needed("EURUSD=X", end_d, end_d, cache_dir=cdir, mode="m1")
    assert end_d in retry_m1


def test_telegram_html_escaping_400_fallback_and_429_retry():
    from interfaces.telegram_interface import TelegramInterface

    received = []
    state = {"mode": "strict_html"}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append((state["mode"], body))

            if state["mode"] == "rate_limit_once":
                state["mode"] = "ok"
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "parameters": {"retry_after": 0.1}}).encode("utf-8"))
                return

            if body.get("parse_mode") == "HTML":
                # Strip allowed HTML tags and reject raw unescaped <, >, &
                txt = body.get("text", "")
                for tag in ("<b>", "</b>", "<code>", "</code>", "<pre>", "</pre>"):
                    txt = txt.replace(tag, "")
                if "<" in txt or ">" in txt:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": False, "description": "Bad Request: can't parse entities"}).encode("utf-8"))
                    return

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "result": {"message_id": len(received)}}).encode("utf-8"))

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        tg = TelegramInterface.__new__(TelegramInterface)
        tg._token = "test_token"
        tg._chat_id = "12345"
        tg._base = f"http://127.0.0.1:{port}"
        tg._dedup_lock = threading.Lock()
        tg._recent_hashes = {}
        tg._dedup_window_s = 0.0
        tg._in_command_reply = threading.local()

        # Capture queue pushes synchronously through _send_now
        sent_ok = []

        class _SyncQ:
            def put_nowait(self, item):
                text, pm = item
                sent_ok.append(tg._send_now(text, pm))

        tg._send_queue = _SyncQ()

        # 1) Dynamic '<', '>', '&' in formatted alert is HTML-escaped and accepted on 1st try
        tg.send_tp_extension("XAUUSD=X", 2650.0, 2660.0, "TP < 2660 & EMA > 2640")
        assert sent_ok[-1] is True
        assert "&lt;" in received[-1][1]["text"] and "&amp;" in received[-1][1]["text"]

        # 2) Raw unescaped HTML falls back cleanly to plain text on 400 parse error
        assert tg._send_now("raw x < y > z", "HTML") is True
        assert "parse_mode" not in received[-1][1]

        # 3) HTTP 429 retries after retry_after and succeeds
        state["mode"] = "rate_limit_once"
        assert tg._send_now("<b>Rate limit test</b>", "HTML") is True
    finally:
        server.shutdown()
        server.server_close()
