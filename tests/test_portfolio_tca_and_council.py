"""Tests for engine upgrades: DSR per-trade unit fix, PortfolioBacktest/PortfolioRisk same-symbol
multi-strategy correlation, Council truncated-JSON recovery, timeframe defaulting, TCA slippage
calibration, spread-spike gating, and CUSUM/MC-anchored strategy health."""
import json
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _bars(n: int = 160, base: float = 2600.0, seed: int = 12) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    rets = rng.normal(0.0002, 0.003, n)
    c = base * np.exp(np.cumsum(rets))
    o = np.r_[base, c[:-1]]
    h = np.maximum(o, c) + base * 0.0015
    l = np.minimum(o, c) - base * 0.0015
    return pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 300.0), "spread": np.full(n, base * 0.0002),
    })


def test_dsr_uses_per_trade_sharpe_from_returns_json():
    from backtesting.pipeline import phases as P
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

    class _TrendMock(Strategy):
        key = "trend_mock_dsr"
        GATE_POLICY = "agnostic"
        PARAMS = (ParamSpec("step", 4, 2, 8, 2, "int"),)
        def generate(self, d):
            out = Signals.empty(len(d))
            step = int(self.params["step"])
            out.tp_dist = np.full(len(d), 80.0)
            out.max_hold_bars = np.full(len(d), 3.0)
            for j in range(10, len(d) - 10, step):
                out.direction[j] = 1
                out.risk_dist[j] = 40.0
            return out

    df = _bars(220, seed=42)
    ctx = BacktestContext(df, "XAUUSD=X", _TrendMock(), contract_size=100.0, bar_minutes=60)
    res = ctx.run()
    # Pretend DB trial registry holds annualized sharpe=6.5 alongside valid per-trade returns_json
    fake_trials = [
        {
            "code_hash": "c1", "params_hash": f"p{i}", "window_key": "full", "split": "full",
            "sharpe": 6.5,  # annualized (would blow up var_sr if mixed!)
            "returns_json": json.dumps([0.5, -1.0, 1.8, 0.6, -1.0, 1.5, 0.4, -1.0]),
        }
        for i in range(5)
    ]
    mt = P.run_multiple_testing_audit(ctx, res["trades"], lineage_trials=fake_trials, n_candidates=4)
    # Per-trade var_sr must stay modest (< 1.5), never inflated by annualized Sharpe 6.5
    assert mt["dsr"]["var_sr"] < 1.5


def test_portfolio_backtest_allows_orthogonal_same_symbol_strategies():
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.portfolio import PortfolioBacktest
    from backtesting.pipeline.strategies import Signals, Strategy

    df = _bars(200, base=2600.0, seed=7)

    class _StratEven(Strategy):
        key = "even_s"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), np.nan)
            for j in range(20, 160, 20):
                out.direction[j] = 1
                out.risk_dist[j] = 5.0
                out.tp_dist[j] = 10.0
                out.max_hold_bars = np.full(len(d), 8.0)
            return out

    class _StratOdd(Strategy):
        key = "odd_s"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), np.nan)
            for j in range(22, 162, 20):
                out.direction[j] = -1
                out.risk_dist[j] = 5.0
                out.tp_dist[j] = 10.0
                out.max_hold_bars = np.full(len(d), 8.0)
            return out

    ctxs = {
        "XAU_Even": BacktestContext(df, "XAUUSD=X", _StratEven(), contract_size=100.0, bar_minutes=60),
        "XAU_Odd": BacktestContext(df, "XAUUSD=X", _StratOdd(), contract_size=100.0, bar_minutes=60),
    }
    pf = PortfolioBacktest(ctxs, max_total_open=3, max_portfolio_heat_r=3.0, max_corr=0.85)
    out = pf.run(apply_costs=False)
    syms = {t["sym"] for t in out["trades"]}
    assert "XAU_Even" in syms and "XAU_Odd" in syms
    assert len(out["trades"]) >= 10


def test_portfolio_risk_engine_same_symbol_distinct_strategy_scaling(tmp_path, monkeypatch):
    from risk.portfolio_risk_engine import PortfolioRiskEngine
    from core import position_tracker as pt_mod

    tracker = pt_mod.PositionTracker(positions_file=str(tmp_path / "pos_multi.json"))
    tracker._positions = {
        "P1": {
            "trade_id": "P1", "symbol": "XAUUSD=X", "direction": "buy",
            "risk_pct": 0.75, "remaining_pct": 100.0, "strategy_id": "vol_squeeze_v2",
        }
    }
    monkeypatch.setattr(pt_mod, "positions", tracker)

    pr = PortfolioRiskEngine()
    # Different strategy on same symbol & direction: allowed within 2.0% correlated cap and scaled 0.7x
    mult_same, _ = pr.get_size_adjustment("XAUUSD=X", "buy", strategy_id="macro_trend_pullback")
    ok_same, _ = pr.can_add_position("XAUUSD=X", 0.75, "buy", strategy_id="macro_trend_pullback")
    assert mult_same == 0.7
    assert ok_same is True

    # Opposing direction orthogonal strategy: full 1.0x size
    mult_opp, _ = pr.get_size_adjustment("XAUUSD=X", "sell", strategy_id="gold_eur_divergence")
    ok_opp, _ = pr.can_add_position("XAUUSD=X", 0.75, "sell", strategy_id="gold_eur_divergence")
    assert mult_opp == 1.0
    assert ok_opp is True

    # Same strategy_id on same symbol still hits 1.0 empirical self-correlation block
    ok_dup, _ = pr.can_add_position("XAUUSD=X", 0.75, "buy", strategy_id="vol_squeeze_v2")
    assert ok_dup is False


def test_council_safe_json_recovers_think_and_truncated_json():
    from intelligence.council_v2.agents import _safe_json

    raw = '<think>Analyzing metrics...</think>\n```json\n{"recommendation": "proceed", "confidence": 78, "summary": "Strong OOS PF'
    parsed = _safe_json(raw)
    assert parsed["recommendation"] == "proceed"
    assert parsed["confidence"] == 78
    assert "Strong OOS PF" in parsed["summary"]


def test_submit_backtest_defaults_timeframe_to_strategy(tmp_path, monkeypatch):
    from backtesting.pipeline import settings as S, store
    from core import backtest_endpoints as be
    import core.strategy_registry as reg

    custom_dir = ROOT / "backtesting" / "strategies_custom"
    py_f = custom_dir / "custom_tf_test1.py"
    try:
        py_f.write_text(
            "from backtesting.pipeline.strategies import Strategy, Signals\n"
            "class TfStrat(Strategy):\n"
            "    key = 'tf_test'\n    TIMEFRAME = '1h'\n    GATE_POLICY = 'agnostic'\n"
            "    def generate(self, df): return Signals.empty(len(df))\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_tf.db")
        monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
        monkeypatch.setattr(reg, "STRATEGIES_FILE", tmp_path / "strategies.json")
        monkeypatch.setattr(reg, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
        monkeypatch.setattr(be, "get_manager", lambda *a, **k: None)
        reg.add_strategy({
            "id": "custom_tf_test1", "name": "TF Strat", "adapter": "custom:custom_tf_test1",
            "instruments": ["XAUUSD=X"], "timeframe": "1h", "py_file": str(py_f),
        })
        jid = be.submit_backtest("custom:custom_tf_test1", "XAUUSD=X", 180)
        job = store.get_job(jid)
        assert job["params"]["timeframe"] == "1h"
    finally:
        py_f.unlink(missing_ok=True)


def test_tca_calibration_spread_spike_gate_and_cusum_health(tmp_path, monkeypatch):
    from core.database_manager import DatabaseManager
    from core import strategy_health, strategy_registry
    from core.trading_loop import TradingLoop
    from backtesting.pipeline.strategies import Signals, Strategy

    # 1) TCA calibration from 12 live entry fills
    db = DatabaseManager(db_path=str(tmp_path / "tca_cal.db"))
    for i in range(12):
        db.record_tca(
            symbol="XAUUSD=X", direction="buy", expected_price=2650.0, fill_price=2650.25,
            side="entry", trade_id=f"T{i}", expected_spread=0.50, risk_dist=5.0,
        )
    cal = db.get_calibrated_slippage_frac("XAUUSD=X", default_frac=0.25)
    assert cal["calibrated"] is True and abs(cal["slippage_frac"] - 0.5) < 1e-4

    # 2) CUSUM early drift warning in strategy_health
    monkeypatch.setattr(strategy_registry, "STRATEGIES_FILE", tmp_path / "strats_h.json")
    monkeypatch.setattr(strategy_registry, "LEGACY_CANDIDATES_FILE", tmp_path / "cands_h.json")
    strategy_registry.save_strategies([{"id": "drift_s", "name": "Drift", "enabled": True, "live_ready": True}])
    for i in range(18):
        r_v = -0.30 if i >= 3 else 0.40
        db.save_trade({
            "trade_id": f"D{i}", "symbol": "XAUUSD=X", "direction": "buy",
            "entry_price": 2650, "exit_price": 2648, "stop_loss": 2645,
            "lot_size": 0.1, "r_multiple": r_v, "outcome": "loss" if r_v < 0 else "win",
            "grade": "A", "confidence": 75, "exchange": "mt5", "is_paper": False,
            "open_time": f"2026-12-02T{i:02d}:00:00+00:00",
            "close_time": f"2026-12-02T{i:02d}:30:00+00:00",
            "strategy_id": "drift_s",
        })
    rep = strategy_health.evaluate_strategy_health("drift_s", db=db, min_trades=15, min_expectancy_r=-0.50, max_dd_r_limit=10.0, auto_demote=False)
    assert rep["early_warning"] is True and rep["cusum_neg_r"] >= 3.0

    # 3) TradingLoop relative spread-spike gate skips 5x median spread spike
    df = _bars(100, base=2650.0, seed=9)
    df["time"] = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=100, freq="1h")
    df["spread"] = 0.40  # median 0.40

    class _BuyLast(Strategy):
        key = "buy_last_sp"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), np.nan)
            out.direction[-1] = 1
            out.risk_dist[-1] = 5.0
            out.tp_dist[-1] = 10.0
            return out

    loop = TradingLoop()
    sdef = {"id": "buy_last_sp", "name": "Buy", "instruments": ["XAUUSD=X"], "timeframe": "1h", "enabled": True, "live_ready": True}
    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid: True)
    monkeypatch.setattr("core.position_tracker.positions.has_open_position", lambda s, strategy_id=None: False)
    monkeypatch.setattr("core.position_tracker.positions.count", lambda strategy_id=None: 0)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_BuyLast(), {}))
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda sym, tf, lim: df)
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    monkeypatch.setattr(loop, "_get_current_equity", lambda: 10000.0)
    monkeypatch.setattr(loop, "_get_live_quote_and_spread", lambda s, e, d: (float(df["close"].iloc[-1]), 2.0))  # 5x median!
    skips = []
    monkeypatch.setattr(loop, "_log_signal", lambda sym, st, rsn, *a, **k: skips.append((st, rsn)))
    cand = loop._prepare_trade_candidate("XAUUSD=X", sdef)
    assert cand is None
    assert any("spread spike" in rsn.lower() for _, rsn in skips)
