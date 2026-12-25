"""Verification suite for Phases 1-5 Quant Engine upgrades."""
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _make_ohlcv(n: int = 360, start: str = "2026-01-05T00:00:00Z", freq: str = "15min",
                base: float = 100.0, seed: int = 42, drift: float = 0.0002) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    vol = np.where((np.arange(n) // 60) % 2 == 0, 0.0008, 0.0022)
    rets = drift * np.sin(np.linspace(0, 6 * np.pi, n)) + rng.normal(0.0, vol)
    close = base * np.exp(np.cumsum(rets))
    op = np.r_[base, close[:-1]]
    hi = np.maximum(op, close) + np.abs(rng.normal(0.0, vol * close * 0.6))
    lo = np.minimum(op, close) - np.abs(rng.normal(0.0, vol * close * 0.6))
    return pd.DataFrame({
        "time": times,
        "open": np.round(op, 6),
        "high": np.round(hi, 6),
        "low": np.round(lo, 6),
        "close": np.round(close, 6),
        "volume": rng.integers(100, 1000, size=n).astype(float),
        "spread": np.full(n, base * 0.00015, dtype=float),
    })


def test_phase1_default_ecn_friction_and_tca_roundtrip(tmp_path):
    from backtesting.pipeline import settings as S
    from core.database_manager import DatabaseManager

    assert S.DEFAULT_FRICTION_PROFILE == "ecn"
    db_file = tmp_path / "tca_test.db"
    db = DatabaseManager(db_path=str(db_file))
    ok = db.record_tca(
        symbol="EURUSD=X", direction="buy", expected_price=1.1000, fill_price=1.1003,
        side="entry", trade_id="T1", signal_id="S1", strategy_id="vol_breakout_squeeze",
        expected_spread=0.00012, risk_dist=0.0015, latency_ms=42.5, exchange="mt5",
    )
    assert ok is True
    summary = db.get_tca_summary(symbol="EURUSD=X", days=7)
    assert summary["count"] == 1
    assert abs(summary["avg_slippage_px"] - 0.0003) < 1e-6
    assert abs(summary["avg_slippage_r"] - 0.2) < 1e-5
    assert summary["avg_latency_ms"] == 42.5
    assert "EURUSD=X" in summary["by_symbol"]


def test_phase2_and_3_quant_strategies_causality_and_live_parity(tmp_path, monkeypatch):
    from backtesting.pipeline.code_validator import validate_strategy_code
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.strategies import causality_check, list_backtestable, resolve
    from core import strategy_registry

    custom_dir = ROOT / "backtesting" / "strategies_custom"
    bt_list = {x["id"]: x for x in list_backtestable()}
    reg_list = {x["id"]: x for x in strategy_registry.list_strategies()}
    for key in ("custom_4c5a65eb", "custom_98f3d539"):
        py_f = custom_dir / f"{key}.py"
        if not py_f.exists():
            continue
        vr = validate_strategy_code(py_f.read_text(encoding="utf-8"))
        assert vr.ok, f"AST check failed for {key}: {vr.errors}"
        assert key in reg_list, f"{key} missing from State/strategies.json"
        assert reg_list[key]["adapter"] == f"custom:{key}"
        assert key in bt_list
        assert bt_list[key]["backtestable"] is True

    df15 = _make_ohlcv(500, freq="15min", base=1.10, seed=101)
    df1h = _make_ohlcv(400, freq="1h", base=2600.0, seed=202)
    df1h_bt = _make_ohlcv(420, freq="1h", base=2600.0, seed=203)
    df1h_aux = _make_ohlcv(420, freq="1h", base=1.10, seed=303)

    # 1) VolBreakoutSqueezeV2Strategy (custom_4c5a65eb, local-only)
    if (custom_dir / "custom_4c5a65eb.py").exists():
        s_vb, _ = resolve("custom:custom_4c5a65eb", "XAUUSD=X")
        cz_vb = causality_check(s_vb, df1h, n_samples=8, bar_minutes=60)
        assert cz_vb["ok"] is True
        res_vb = BacktestContext(df1h_bt, "XAUUSD=X", s_vb, contract_size=100.0, bar_minutes=60).run()
        assert res_vb["live_parity"] is True

    # 2) Built-in LiquiditySweepStrategy (adapter:liquidity_sweep)
    s_ls, _ = resolve("adapter:liquidity_sweep", "EURUSD=X")
    cz_ls = causality_check(s_ls, df15, n_samples=8, bar_minutes=15)
    assert cz_ls["ok"] is True
    res_ls = BacktestContext(df15, "EURUSD=X", s_ls, contract_size=100_000.0, bar_minutes=15).run()
    assert res_ls["live_parity"] is True

    # 3) GoldEurDivergenceStrategy (custom_98f3d539, local-only) with live AUX_SYMBOLS=("EURUSD=X",)
    if (custom_dir / "custom_98f3d539.py").exists():
        s_cp, _ = resolve("custom:custom_98f3d539", "XAUUSD=X")
        aux = {"EURUSD=X": df1h_aux}
        cz_cp = causality_check(s_cp, df1h_bt, n_samples=8, bar_minutes=60, aux_data=aux)
        assert cz_cp["ok"] is True
        res_cp = BacktestContext(_make_ohlcv(425, freq="1h", base=2600.0, seed=204), "XAUUSD=X", s_cp, contract_size=100.0, bar_minutes=60, aux_data=aux).run()
        assert res_cp["live_parity"] is True
        assert res_cp["unsupported_live_features"] == []

    # 4) Unified delete removes BOTH registry/dashboard entry AND custom .py file
    fake_custom_dir = tmp_path / "strategies_custom"
    fake_custom_dir.mkdir()
    temp_py = fake_custom_dir / "temp_strat.py"
    temp_py.write_text("# temp", encoding="utf-8")
    monkeypatch.setattr(strategy_registry, "CUSTOM_STRAT_DIR", fake_custom_dir)
    monkeypatch.setattr(strategy_registry, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(strategy_registry, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
    strategy_registry.save_strategies([{
        "id": "temp_strat", "name": "Temp", "adapter": "custom:temp_strat",
        "py_file": str(temp_py), "instruments": ["EURUSD=X"],
    }])
    del_res = strategy_registry.delete_strategy("temp_strat")
    assert del_res["ok"] is True
    assert not temp_py.exists()
    assert strategy_registry.get_strategy("temp_strat") == {}


def test_phase4_empirical_correlation_ranked_batch_and_health_demotion(tmp_path, monkeypatch):
    from risk.portfolio_risk_engine import PortfolioRiskEngine
    from core import position_tracker as pt_mod, strategy_health, strategy_registry
    from core.database_manager import DatabaseManager
    from core.trading_loop import TradingLoop

    # Empirical correlation via mocked MarketDataRouter
    df_eur = _make_ohlcv(120, freq="1h", base=1.10, seed=77)
    df_gbp = df_eur.copy()
    df_gbp["close"] = df_eur["close"] * 1.15
    df_xau = _make_ohlcv(120, freq="1h", base=2600.0, seed=999, drift=-0.0005)

    class _FakeRouter:
        def get_ohlcv(self, sym, tf="1h", limit=120):
            if sym == "EURUSD=X":
                return df_eur
            if sym == "GBPUSD=X":
                return df_gbp
            return df_xau

    import data.market_data_router as mdr
    monkeypatch.setattr(mdr, "get_data_router", lambda: _FakeRouter())

    tracker = pt_mod.PositionTracker(positions_file=str(tmp_path / "pos.json"))
    tracker._positions = {
        "P1": {"trade_id": "P1", "symbol": "EURUSD=X", "direction": "buy", "risk_pct": 1.0, "remaining_pct": 100.0}
    }
    monkeypatch.setattr(pt_mod, "positions", tracker)

    pr = PortfolioRiskEngine()
    ok_gbp, reason_gbp = pr.can_add_position("GBPUSD=X", 1.0, "buy")
    assert ok_gbp is False
    assert "correlation" in reason_gbp.lower()

    ok_xau, _ = pr.can_add_position("XAUUSD=X", 1.0, "buy")
    assert ok_xau is True

    # Strategy health auto-demotion
    reg_file = tmp_path / "strategies.json"
    cand_file = tmp_path / "cands.json"
    monkeypatch.setattr(strategy_registry, "STRATEGIES_FILE", reg_file)
    monkeypatch.setattr(strategy_registry, "LEGACY_CANDIDATES_FILE", cand_file)
    strategy_registry.save_strategies([
        {"id": "bad_strat", "name": "Bad", "enabled": True, "live_ready": True, "instruments": ["EURUSD=X"]}
    ])

    db = DatabaseManager(db_path=str(tmp_path / "health.db"))
    for i in range(18):
        db.save_trade({
            "trade_id": f"H{i}", "symbol": "EURUSD=X", "direction": "buy",
            "entry_price": 1.1, "exit_price": 1.09, "stop_loss": 1.09,
            "lot_size": 0.1, "r_multiple": -0.8, "outcome": "stop_loss",
            "grade": "B+", "confidence": 60, "exchange": "mt5", "is_paper": False,
            "open_time": f"2026-12-01T{i:02d}:00:00+00:00",
            "close_time": f"2026-12-01T{i:02d}:30:00+00:00",
            "strategy_id": "bad_strat",
        })

    rep = strategy_health.evaluate_strategy_health("bad_strat", db=db, min_trades=15, auto_demote=True)
    assert rep["healthy"] is False
    assert rep["demoted"] is True
    assert strategy_registry.get_strategy("bad_strat")["enabled"] is False

    # TradingLoop wakeup alignment sanity
    tl = TradingLoop()
    delay = tl._next_wakeup_delay()
    assert 5.0 <= delay <= float(tl.SCAN_INTERVAL_SECS)


def test_phase5_binance_close_routing_and_meta_labeler(monkeypatch):
    from brokers.broker_router import BrokerRouter
    from ml.meta_labeler import MetaLabeler

    # 1) Binance close_position routes cleanly via BinanceAgent
    called = []
    class _FakeBinance:
        def close_position(self, ticket=None, crave_symbol=None, volume=None):
            called.append((ticket, crave_symbol))
            return True

    import brokers.binance_agent as ba
    import core.database_manager as dm
    class _EmptyDB:
        def get_accounts(self): return []
    monkeypatch.setattr(dm, "DatabaseManager", lambda: _EmptyDB())
    monkeypatch.setattr(ba, "BinanceAgent", lambda: _FakeBinance())
    assert BrokerRouter().close_position("BTCUSDT", "binance", ticket=12345) is True
    assert called == [(12345, "BTCUSDT")]

    # 2) MetaLabeler purged CV training & bet size inference
    df = _make_ohlcv(260, freq="1h", base=100.0, seed=55)
    rng = np.random.default_rng(55)
    trades = [
        {"i": int(idx), "d": 1 if idx % 2 == 0 else -1, "r": float(rng.choice([-1.0, 1.5]))}
        for idx in range(60, 240, 4)
    ]
    ml = MetaLabeler(model_path=ROOT / "State" / "_nonexistent_meta_test.pkl")
    fit_res = ml.fit_from_trades(df, trades, n_splits=4, purge_bars=3, embargo_bars=3, save=False)
    assert fit_res["ok"] is True
    assert fit_res["samples"] == len(trades)
    prob, size_mult = ml.predict_bet_size(df, signal_dir=1)
    assert 0.0 <= prob <= 1.0
    assert 0.25 <= size_mult <= 1.50
