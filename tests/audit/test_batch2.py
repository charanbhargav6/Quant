"""Batch 2 audit probe scaffolding (P0 financial & live safety, Step 2.1-2.10).

Regression verification suite for Batch 2 fixes (Step 2.1-2.10).
Each test previously failed on the unfixed baseline and now passes without
making live network, broker, or LLM calls.
"""
from __future__ import annotations

import ast
import math
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 2.1 Breakeven-freeze across DynamicTPEngine, PortfolioRiskEngine, Alpaca ──


def test_2_1_dynamic_tp_engine_breakeven_freeze(monkeypatch):
    from engines.dynamic_tp_engine import DynamicTPEngine

    eng = DynamicTPEngine()
    bars = pd.DataFrame({
        "open": np.full(50, 120.0),
        "high": np.full(50, 121.0),
        "low": np.full(50, 119.0),
        "close": np.full(50, 120.0),
    })
    monkeypatch.setattr(eng, "_get_ohlcv", lambda sym, tf, limit=50: bars)

    partial_calls = []
    monkeypatch.setattr(
        eng,
        "_check_partial_booking",
        lambda pos, current_r, live_price, entry, sl_distance, trade_id: partial_calls.append(
            (current_r, sl_distance)
        ),
    )
    monkeypatch.setattr(eng, "_check_exit_overrides", lambda *a, **kw: (False, None))
    monkeypatch.setattr(eng, "_check_tp_extension", lambda *a, **kw: None)
    monkeypatch.setattr(eng, "_update_breakeven_ladder", lambda *a, **kw: None)

    pos = {
        "trade_id": "BE_DYN_1",
        "symbol": "EURUSD=X",
        "direction": "buy",
        "entry_price": 100.0,
        "original_sl": 90.0,
        "stop_loss": 90.0,
        "current_sl": 100.0,  # already moved to breakeven
        "current_tp": 130.0,
        "atr": 5.0,
        "tp1_hit": True,
    }
    eng._process_position(pos)
    assert partial_calls, "DynamicTPEngine froze when current_sl == entry_price"
    assert partial_calls[0][1] == pytest.approx(10.0)
    assert partial_calls[0][0] == pytest.approx(2.0)


def test_2_1_portfolio_risk_engine_breakeven_freeze(monkeypatch):
    from core import data_agent as da_mod
    from core import position_tracker as pt_mod
    from risk.portfolio_risk_engine import PortfolioRiskEngine

    pre = PortfolioRiskEngine()
    be_pos = {
        "trade_id": "BE_PRE_1",
        "symbol": "EURUSD=X",
        "direction": "buy",
        "entry_price": 100.0,
        "original_sl": 90.0,
        "stop_loss": 90.0,
        "current_sl": 100.0,
        "risk_pct": 1.0,
    }
    monkeypatch.setattr(pt_mod.positions, "get_all", lambda: [be_pos])
    monkeypatch.setattr(pt_mod.positions, "update_sl", lambda *a, **kw: None)
    monkeypatch.setattr(
        da_mod.DataAgent,
        "get_ohlcv",
        lambda self, sym, timeframe="1m", limit=2: pd.DataFrame({"close": [98.0]}),
    )

    worst = pre._find_worst_position()
    assert worst is not None
    assert worst["trade_id"] == "BE_PRE_1"
    assert worst["unrealised_r"] == pytest.approx(-0.2)

    updated = []
    monkeypatch.setattr(pt_mod.positions, "update_sl", lambda tid, sl, reason="": updated.append((tid, sl)))
    monkeypatch.setattr(pre, "get_total_heat", lambda: 5.5)
    pre.tighten_stops_if_overheated()
    assert updated and updated[0][1] == pytest.approx(101.0)


def test_2_1_alpaca_stocks_agent_breakeven_overnight_hold():
    from brokers.alpaca_stocks_agent import AlpacaStocksAgent

    ag = AlpacaStocksAgent()
    should_close, reason = ag.should_close_before_overnight(
        entry_price=100.0, current_price=110.0, stop_loss=100.0, direction="buy"
    )
    assert should_close is False, f"Falsely force-closing winning BE stock: {reason}"


# ── 2.2 PortfolioRiskEngine._emergency_close_position vs WFO gate ───────────


def test_2_2_emergency_close_position_not_blocked_by_wfo_gate(monkeypatch):
    import brokers.broker_router as br_mod
    import brokers.mt5_agent as mt5_mod
    import core.database_manager as db_mod
    from interfaces import telegram_interface as tg_mod
    from risk.portfolio_risk_engine import PortfolioRiskEngine

    router = br_mod.BrokerRouter()
    monkeypatch.setattr(br_mod, "get_router", lambda: router)
    monkeypatch.setattr(tg_mod.tg, "send", lambda *a, **kw: None)
    monkeypatch.setattr(db_mod.DatabaseManager, "get_accounts", lambda self: [])

    closed = []
    fake_mt5 = SimpleNamespace(
        connect=lambda *a, **kw: True,
        close_position=lambda **kw: closed.append(kw) or True,
        get_account_info=lambda: {"equity": 10_000.0},
    )
    monkeypatch.setattr(mt5_mod, "get_mt5", lambda: fake_mt5)
    monkeypatch.setattr(router, "_get_mt5", lambda: fake_mt5)
    if hasattr(br_mod.BrokerRouter, "close_position"):
        orig_close = br_mod.BrokerRouter.close_position
        monkeypatch.setattr(
            br_mod.BrokerRouter,
            "close_position",
            lambda self, *a, **kw: closed.append((a, kw)) or True,
        )
        _ = orig_close

    orig_execute = router.execute
    exec_results = []

    def _spy_execute(*args, **kwargs):
        res = orig_execute(*args, **kwargs)
        exec_results.append(res)
        return res

    monkeypatch.setattr(router, "execute", _spy_execute)

    pre = PortfolioRiskEngine()
    pre._emergency_close_position(
        {
            "trade_id": "EMG1",
            "symbol": "EURUSD=X",
            "direction": "buy",
            "current_price": 1.10,
            "is_paper": False,
            "unrealised_r": -1.5,
        },
        total_heat=8.0,
    )
    assert closed or (exec_results and exec_results[0].get("status") == "filled"), (
        f"Emergency close was blocked/failed: {exec_results}"
    )


# ── 2.3 RiskAgent.size_position overrides TradingLoop risk % ────────────────


def test_2_3_risk_agent_size_position_respects_caller_risk_pct():
    from core.risk_agent import RiskAgent

    ra = RiskAgent()
    ra._compound = SimpleNamespace(get_risk_pct=lambda eq: 0.02)
    ra.max_risk_per_trade = 0.005  # TradingLoop wants 0.5% ($500 on $100k)
    size = ra.size_position(100_000.0, entry_price=100.0, stop_loss_price=99.0)
    assert size == pytest.approx(500.0)


# ── 2.4 _get_current_equity hardcoded 10000.0 fallback breaks PropFirmGuard ──


def test_2_4_get_current_equity_uses_account_size_not_10000(monkeypatch):
    import brokers.mt5_agent as mt5_mod
    import config.config as cfg_mod
    import core.data_agent as da_mod
    import core.trading_loop as tl_mod
    from core.prop_firm_guard import PropFirmGuard

    monkeypatch.setattr(mt5_mod, "get_mt5", lambda: SimpleNamespace(is_connected=lambda: False))
    monkeypatch.setattr(da_mod, "get_data_agent", lambda: SimpleNamespace(alpaca=None))
    monkeypatch.setattr(cfg_mod, "ACCOUNT_SIZE", 100_000.0, raising=False)
    monkeypatch.setattr(tl_mod, "ACCOUNT_SIZE", 100_000.0, raising=False)

    loop = tl_mod.TradingLoop.__new__(tl_mod.TradingLoop)
    eq = loop._get_current_equity()
    guard = PropFirmGuard(firm="ftmo", account_size=100_000.0)
    guard.update_equity(eq)
    chk = guard.check_trade(risk_pct=1.0, symbol="EURUSD=X")

    assert eq == pytest.approx(100_000.0)
    assert chk["allowed"] is True, chk["reason"]


# ── 2.5 _log_signal / feature_engineering Liquidity_Sweep=False + SMA vs EWM ─


def test_2_5_feature_engineering_bool_liquidity_sweep_and_ewm():
    from ml.feature_engineering import extract_features

    close = np.array([100.0 + (i ** 2) * 0.01 for i in range(220)], dtype=float)
    df_1h = pd.DataFrame({
        "open": close - 0.1,
        "high": close + 0.5,
        "low": close - 0.5,
        "close": close,
        "volume": np.full(220, 100.0),
    })
    ctx = {
        "Current_Price": float(close[-1]),
        "Liquidity_Sweep": False,
        "RSI_Divergence": {"divergence": "none"},
        "Volume_Delta": {"signal": "Balanced"},
        "Market_Structure": {"event": "BOS"},
    }
    feats = extract_features("EURUSD=X", df_1h, ctx, session_name="london")
    expected_ema50 = float(df_1h["close"].ewm(span=50, adjust=False).mean().iloc[-1])
    expected_ema200 = float(df_1h["close"].ewm(span=200, adjust=False).mean().iloc[-1])

    assert feats["sweep_detected"] == 0
    assert feats["ema50"] == pytest.approx(expected_ema50, rel=1e-6)
    assert feats["ema200"] == pytest.approx(expected_ema200, rel=1e-6)


def test_2_5_trading_loop_log_signal_handles_bool_liquidity_sweep(monkeypatch):
    import core.database_manager as db_mod
    from core.trading_loop import TradingLoop

    saved_signals = []
    saved_ml = []
    monkeypatch.setattr(db_mod.db, "save_signal", lambda payload: saved_signals.append(payload))
    monkeypatch.setattr(db_mod.db, "save_ml_features", lambda **kw: saved_ml.append(kw))

    loop = TradingLoop.__new__(TradingLoop)
    loop._log_signal(
        "EURUSD=X",
        "skip",
        "test",
        70,
        "B",
        {
            "Current_Price": 1.1,
            "Macro_Trend": "Bullish",
            "Liquidity_Sweep": False,
            "signal_time": "2025-05-01T12:00:00+00:00",
        },
        df_1h=None,
    )
    assert len(saved_signals) == 1
    assert len(saved_ml) == 1


# ── 2.6 NewsTrader risk squaring & _get_mode()=="off" straddle gate ─────────


def test_2_6_news_trader_does_not_square_risk_pct(tmp_path, monkeypatch):
    import brokers.mt5_agent as mt5_mod
    import core.feature_toggles as ft_mod
    import core.prop_firm_guard as pfg_mod
    import risk.portfolio_risk_engine as pre_mod
    from intelligence.news_trader import NewsTrader

    monkeypatch.setattr(ft_mod, "TOGGLES_FILE", tmp_path / "ft.json")
    ft_mod.update_toggles({"news_trading_mode": "live"})

    seen_risks = []
    fake_agent = SimpleNamespace(
        ensure_connected=lambda: True,
        _resolve_symbol=lambda s: "XAUUSD",
        _mt5=SimpleNamespace(symbol_info_tick=lambda s: SimpleNamespace(ask=2650.1, bid=2650.0)),
        get_account_info=lambda: {"equity": 10_000.0},
        calculate_lot_size=lambda **kw: (seen_risks.append(kw["risk_pct"]) or 0.0),
        place_order=lambda **kw: {"status": "failed"},
    )
    monkeypatch.setattr(mt5_mod, "get_mt5", lambda: fake_agent)
    monkeypatch.setattr(
        pre_mod,
        "get_portfolio_risk",
        lambda: SimpleNamespace(can_add_position=lambda *a, **kw: (True, "ok")),
    )
    monkeypatch.setattr(
        pfg_mod.PropFirmGuard,
        "check_trade",
        lambda self, risk_pct, symbol="": {"allowed": True, "scaled_risk_pct": float(risk_pct)},
    )

    nt = NewsTrader()
    monkeypatch.setattr(nt, "_get_current_price", lambda sym: 2650.0)
    nt._execute_news_trade("XAUUSD=X", "buy", risk_pct=1.5, rr=2.0, reason="CPI", trade_type="directional_news")

    assert seen_risks == [pytest.approx(1.5)]


def test_2_6_news_trader_straddle_checks_portfolio_risk_before_mode_off(tmp_path, monkeypatch):
    import core.feature_toggles as ft_mod
    import risk.portfolio_risk_engine as pre_mod
    from intelligence.news_trader import NewsTrader

    monkeypatch.setattr(ft_mod, "TOGGLES_FILE", tmp_path / "ft_straddle.json")
    ft_mod.update_toggles({"news_trading_mode": "off"})

    pr_mock = MagicMock()
    pr_mock.can_add_position.return_value = (False, "Heat cap reached")
    monkeypatch.setattr(pre_mod, "get_portfolio_risk", lambda: pr_mock)

    nt = NewsTrader()
    nt._place_straddle_orders({
        "symbol": "EURUSD=X",
        "price": 1.0800,
        "buy_entry": 1.0815,
        "sell_entry": 1.0785,
        "buy_sl": 1.0785,
        "buy_tp": 1.0875,
        "sell_sl": 1.0815,
        "sell_tp": 1.0725,
        "lot_size": 0.1,
        "event": "US CPI",
    })
    pr_mock.can_add_position.assert_called_once()


# ── 2.7 Swap sign inversion ─────────────────────────────────────────────────


def test_2_7_swap_sign_conservative_profile_reduces_net_r(tmp_path, monkeypatch):
    import json
    from backtesting.pipeline import runner, store, strategies as strat_mod
    from backtesting.pipeline.strategies import Signals, Strategy

    # 35 weekdays (~840 hourly bars) -> satisfies data coverage; fires a long held 72h across rollovers
    times = pd.bdate_range("2025-03-03", periods=35, freq="1h", tz="UTC")
    # Build 35 weekdays * 24 hourly bars = 840 weekday bars
    times = pd.date_range("2025-03-03", periods=45 * 24, freq="1h", tz="UTC")
    times = times[times.weekday < 5]
    n = len(times)
    df = pd.DataFrame({
        "time": times,
        "open": np.full(n, 1.1000),
        "high": np.full(n, 1.1020),
        "low": np.full(n, 1.0980),
        "close": np.full(n, 1.1010),
        "volume": np.full(n, 100.0),
        "spread": np.full(n, 0.0001),
    })
    csv_path = tmp_path / "eurusd_1h.csv"
    df.to_csv(csv_path, index=False)

    class _LongHoldStrat(Strategy):
        key = "long_hold_swap_probe"
        name = "LongHoldSwapProbe"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            out = Signals.empty(len(d))
            out.exit_signal = np.zeros(len(d), np.int8)
            if len(d) > 250:
                out.direction[250] = 1
                out.conf[250] = 100.0
                out.grade[250] = 3
                out.risk_dist[250] = 0.05
            if len(d) > 350:
                out.exit_signal[350] = 1
            return out

    monkeypatch.setattr(store.S, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(store.S, "RUNS_DIR", tmp_path / "jobs")
    store._schema_ready.clear()
    _fake_resolve = lambda ref, *a, **kw: (_LongHoldStrat(), {"key": "long_hold_swap_probe", "name": "LongHoldSwapProbe", "source_path": __file__})
    monkeypatch.setattr(strat_mod, "resolve", _fake_resolve)
    monkeypatch.setattr(runner, "resolve", _fake_resolve)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **kw: None)

    def _run_with_profile(profile_name: str):
        jid = store.create_job("long_hold_swap_probe", "EURUSD=X", 45, {
            "symbol": "EURUSD=X",
            "strategy": "long_hold_swap_probe",
            "timeframe": "1h",
            "data_path": str(csv_path),
            "contract_size": 100_000.0,
            "friction_profile": profile_name,
            "commission_per_lot": 0.0,
            "slippage_frac": 0.0,
            "holdout_isolate": False,
            "phases": ["backtest"],
        })
        runner.run_job(jid)
        trades = json.loads((store.job_dir(jid) / "trades.json").read_text(encoding="utf-8"))
        assert trades, store.get_job(jid)
        return sum(float(t["r"]) for t in trades), sum(float(t["c"]) for t in trades)

    r_zero, c_zero = _run_with_profile("zero")
    r_cons, c_cons = _run_with_profile("conservative")

    assert c_cons > c_zero, f"Conservative negative swap should add positive cost_r, got c_cons={c_cons} vs c_zero={c_zero}"
    assert r_cons < r_zero, f"Conservative swap should reduce net R, got r_cons={r_cons} vs r_zero={r_zero}"


# ── 2.8 PropValidator mc_bootstrap d_ord, >48h weekend bug, sequential DD sum ─


def _make_prop_trade(idx: int, day_str: str, open_hour: int, close_hour: int, lo_r: float, hi_r: float, cl_r: float):
    t0 = pd.Timestamp(f"{day_str} {open_hour:02d}:00:00", tz="UTC")
    t1 = pd.Timestamp(f"{day_str} {close_hour:02d}:00:00", tz="UTC")
    d_ord = int(t0.value // 86_400_000_000_000)
    return {
        "idx": idx,
        "t": int(t0.value),
        "x": int(t1.value),
        "open_day": d_ord,
        "close_day": d_ord,
        "r": cl_r,
        "risk_pct": 1.0,
        "symbol": "EURUSD=X",
        "strategy_ref": "probe",
        "strategy_name": "Probe",
        "bars_ex": [(d_ord, lo_r, hi_r, cl_r)],
    }


def test_2_8_prop_validator_mc_bootstrap_uses_step_count_not_d_ord():
    from backtesting.pipeline.prop_validator import _build_day_index, _simulate_accounts

    # 15 consecutive weekdays each +1R; min_days=20 must still be reachable over a 60-step bootstrap horizon
    days = pd.bdate_range("2025-03-03", periods=15, tz="UTC")
    trades = [
        _make_prop_trade(i, d.strftime("%Y-%m-%d"), 10, 12, -0.1, 1.0, 1.0)
        for i, d in enumerate(days)
    ]
    all_days, opens_by_day, closes_by_day, ex_by_day = _build_day_index(
        trades, trades[0]["open_day"], trades[-1]["close_day"]
    )
    profile = {
        "account_size": 100_000.0,
        "max_dd_pct": 10.0,
        "dd_type": "static",
        "daily_dd_pct": 5.0,
        "daily_basis": "max",
        "phases": [{"name": "Phase 1", "target_pct": 10.0, "min_days": 20, "max_days": 60}],
    }
    sim = _simulate_accounts(
        trades=trades,
        all_days=all_days,
        opens_by_day=opens_by_day,
        closes_by_day=closes_by_day,
        ex_by_day=ex_by_day,
        profile=profile,
        num_accounts=10,
        risk_mult=1.0,
        risk_override_pct=1.0,
        seed=42,
        max_horizon_days=60,
        sim_mode="mc_bootstrap",
        miss_prob=0.0,
        cost_stress_r=0.0,
    )
    assert sim["funded_pass_rate_pct"] > 0.0, sim


def test_2_8_prop_validator_weekday_49h_trade_not_flattened():
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.prop_validator import _flatten_before_weekend
    from backtesting.pipeline.strategies import Signals, Strategy

    class _Dummy(Strategy):
        key = "dummy"
        def generate(self, d):
            return Signals.empty(len(d))

    # Mon 2025-03-03 00:00 -> Wed 2025-03-05 03:00 (51h, strictly Mon-Wed, no weekend)
    times = pd.date_range("2025-03-03 00:00:00", periods=55, freq="1h", tz="UTC")
    bars = pd.DataFrame({
        "time": times,
        "open": np.full(55, 1.10),
        "high": np.full(55, 1.11),
        "low": np.full(55, 1.09),
        "close": np.full(55, 1.12),
        "volume": np.full(55, 100.0),
        "spread": np.zeros(55),
    })
    ctx = BacktestContext(bars, "EURUSD=X", _Dummy(), contract_size=100_000.0, bar_minutes=60)
    tr = {
        "i": 0,
        "e": 0,
        "xb": 50,
        "t": int(ctx.t[0]),
        "x": int(ctx.t[50]),
        "ep": 1.10,
        "sl_dist": 0.01,
        "d": 1,
        "size_mult": 1.0,
        "c": 0.0,
        "r": 2.0,
    }
    out_tr, flattened = _flatten_before_weekend(tr, ctx)
    assert flattened is False
    assert out_tr["xb"] == 50


def test_2_8_prop_validator_sequential_same_day_trades_not_summed_dd():
    from backtesting.pipeline.prop_validator import _build_day_index, _simulate_accounts

    days = pd.bdate_range("2025-03-03", periods=16, tz="UTC")
    # Day 0 has two strictly sequential trades: T0 [08..10] dips -3R closes +4R; T1 [12..14] dips -3R closes +4R.
    # Peak floating loss at any moment on Day 0 is only -3R (3% < 5% daily DD), not -6R.
    trades = [
        _make_prop_trade(0, days[0].strftime("%Y-%m-%d"), 8, 10, -3.0, 4.0, 4.0),
        _make_prop_trade(1, days[0].strftime("%Y-%m-%d"), 12, 14, -3.0, 4.0, 4.0),
    ]
    for i, d in enumerate(days[1:], start=2):
        trades.append(_make_prop_trade(i, d.strftime("%Y-%m-%d"), 10, 12, 0.0, 0.5, 0.5))

    all_days, opens_by_day, closes_by_day, ex_by_day = _build_day_index(
        trades, trades[0]["open_day"], trades[-1]["close_day"]
    )
    profile = {
        "account_size": 100_000.0,
        "max_dd_pct": 10.0,
        "dd_type": "static",
        "daily_dd_pct": 5.0,
        "daily_basis": "max",
        "phases": [{"name": "Phase 1", "target_pct": 10.0, "min_days": 1, "max_days": 30}],
    }
    sim = _simulate_accounts(
        trades=trades,
        all_days=all_days,
        opens_by_day=opens_by_day,
        closes_by_day=closes_by_day,
        ex_by_day=ex_by_day,
        profile=profile,
        num_accounts=5,
        risk_mult=1.0,
        risk_override_pct=1.0,
        seed=7,
        max_horizon_days=30,
        sim_mode="historical_windows",
        miss_prob=0.0,
        cost_stress_r=0.0,
    )
    assert sim["failure_reasons"]["daily_dd"] == 0, sim["failure_reasons"]


# ── 2.9 Runtime crashers (telegram, node_orchestrator, run_bot, trade_recap, profit_allocator, binance_agent)


def test_2_9_telegram_positions_cmd_imports_get_mt5(monkeypatch):
    import brokers.mt5_agent as mt5_mod
    from core import position_tracker as pt_mod
    from interfaces.telegram_interface import TelegramInterface

    monkeypatch.setattr(
        mt5_mod,
        "get_mt5",
        lambda: SimpleNamespace(ensure_connected=lambda: True, get_positions=lambda: []),
    )
    monkeypatch.setattr(pt_mod.positions, "get_summary_message", lambda: "No open tracker positions")

    ti = TelegramInterface.__new__(TelegramInterface)
    sent = []
    monkeypatch.setattr(ti, "send", lambda msg, **kw: sent.append(msg))
    ti._cmd_positions("")

    assert sent and "Positions error" not in sent[0], sent


def test_2_9_node_orchestrator_request_aws_standby_starts_instance(monkeypatch):
    import infra.aws_manager as aws_mod
    from infra.node_orchestrator import NodeOrchestrator

    fake_aws = SimpleNamespace(start_instance=MagicMock())
    monkeypatch.setattr(aws_mod, "get_aws", lambda: fake_aws)

    no = NodeOrchestrator.__new__(NodeOrchestrator)
    no.request_aws_standby()
    fake_aws.start_instance.assert_called_once()


def test_2_9_run_bot_correlations_cmd_handles_list_get_all(monkeypatch):
    import core.position_tracker as pt_mod
    import engines.correlation_engine as ce_mod

    src = (ROOT / "run_bot.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    corr_node = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_corr_cmd"
    )
    mod = ast.Module(body=[corr_node], type_ignores=[])
    ast.fix_missing_locations(mod)

    monkeypatch.setattr(
        pt_mod.positions,
        "get_all",
        lambda: [{"symbol": "EURUSD=X"}, {"symbol": "GBPUSD=X"}],
    )
    monkeypatch.setattr(
        ce_mod,
        "get_correlation_engine",
        lambda: SimpleNamespace(
            get_correlation_matrix=lambda syms: pd.DataFrame(
                [[1.0, 0.5], [0.5, 1.0]], index=sorted(syms), columns=sorted(syms)
            )
        ),
    )

    sent = []
    ns = {"tg": SimpleNamespace(send=lambda msg: sent.append(msg))}
    exec(compile(mod, str(ROOT / "run_bot.py"), "exec"), ns)
    ns["_corr_cmd"]("")

    assert sent and "Correlation error" not in sent[0], sent


def test_2_9_trade_recap_llm_script_uses_supported_router(monkeypatch):
    import content.trade_recap as tr_mod
    from engines import jarvis_manager as jm_mod
    from intelligence import llm_router as lr_mod

    monkeypatch.setattr(jm_mod.jarvis_manager, "_client", None, raising=False)
    monkeypatch.setattr(
        lr_mod,
        "get_llm_router",
        lambda: SimpleNamespace(chat_simple=lambda *a, **kw: ("SCRIPT_OK", "mock", "mock-model")),
    )

    cf = tr_mod.ContentFactory()
    script = cf._generate_llm_script({
        "symbol": "EURUSD=X",
        "direction": "buy",
        "grade": "A+",
        "entry_price": 1.10,
        "stop_loss": 1.09,
        "take_profit": 1.12,
        "r_multiple": 2.0,
        "session": "london",
        "confidence": 85,
        "macro_trend": "Bullish",
        "fvg_hit": True,
        "ob_hit": False,
        "sweep_detected": True,
    })
    assert isinstance(script, str) and len(script) > 0


def test_2_9_profit_allocator_sip_executes_without_missing_alpaca_client(tmp_path, monkeypatch):
    from alpaca.trading.requests import MarketOrderRequest
    from brokers.alpaca_stocks_agent import AlpacaStocksAgent
    import brokers.broker_router as br_mod
    from wealth import profit_allocator as pa_mod

    monkeypatch.setattr(pa_mod, "STATE_DIR", tmp_path)
    monkeypatch.setattr(pa_mod, "ALLOCATION_FILE", tmp_path / "alloc_state.json")
    monkeypatch.setattr(pa_mod, "HISTORY_FILE", tmp_path / "alloc_hist.json")

    orders = []

    class _FakeClient:
        def submit_order(self, order_data):
            assert isinstance(order_data, MarketOrderRequest)
            orders.append(order_data)
            return SimpleNamespace(id="sip-1")

    ag = AlpacaStocksAgent()
    ag._authenticated = True
    ag._alpaca = _FakeClient()

    router = br_mod.BrokerRouter()
    router._alpaca_stocks = ag
    monkeypatch.setattr(br_mod, "get_router", lambda: router)

    pa = pa_mod.ProfitAllocator()
    allocation = {"buckets": {"investment": {"amount_usd": 300.0, "status": "pending"}}}
    pa._execute_investment(allocation)

    assert allocation["buckets"]["investment"]["status"] == "executed" and len(orders) == 3


def test_2_9_binance_agent_lot_size_symbol_mapping_and_reduce_only(monkeypatch):
    from brokers.binance_agent import BinanceAgent, get_binance

    assert callable(get_binance)
    ag = BinanceAgent(api_key="test_k", api_secret="test_s")
    ag._authenticated = True
    monkeypatch.setattr(ag, "ensure_connected", lambda: True)
    created_orders = []
    cancelled = []
    ag._exchange = SimpleNamespace(
        fetch_positions=lambda *a: [{
            "id": "101",
            "symbol": "BTC/USDT:USDT",
            "side": "long",
            "contracts": 0.25,
            "entryPrice": 50_000.0,
            "markPrice": 50_500.0,
            "unrealizedPnl": 125.0,
        }],
        fetch_open_orders=lambda sym: [{"id": "s1", "type": "STOP_MARKET"}],
        cancel_order=lambda oid, sym: cancelled.append((oid, sym)),
        fetch_my_trades=lambda **kw: [{
            "id": "t1", "order": "101", "symbol": "BTC/USDT:USDT", "side": "sell",
            "amount": 0.25, "price": 51_000.0, "timestamp": 1_700_000_000_000,
            "fee": {"cost": 1.5}, "info": {"realizedPnl": "250.0"},
        }],
        create_order=lambda *a, **kw: created_orders.append((a, kw)) or {"id": "o1", "average": 50_000.0},
    )

    pos = ag.get_positions()
    assert pos and pos[0]["symbol"] == "BTCUSD"

    lot = ag.calculate_lot_size("BTCUSDT", equity=100_000.0, risk_pct=1.0, stop_loss_pips=100.0)
    assert lot == pytest.approx(10.0)

    ag.place_order("BTCUSDT", "buy", 0.1, sl=49_000.0, tp=52_000.0)
    for _args, kw in created_orders:
        params = kw.get("params", {})
        assert not (params.get("reduceOnly") is True and params.get("closePosition") is True)

    ok_mod, mod_sl, _ = ag.modify_sl(101, new_sl=49_500.0, crave_symbol="BTCUSDT")
    assert ok_mod is True and mod_sl == pytest.approx(49_500.0) and cancelled == [("s1", "BTC/USDT:USDT")]

    closed = ag.get_closed_trades(days=7)
    assert len(closed) == 1 and closed[0]["profit"] == pytest.approx(250.0)


# ── 2.10 P1 fixes: jarvis_manager, greeks_monitor, streak_state, secrets_vault ─


def test_2_10_jarvis_manager_uses_mt5_ticket_and_partial_close_sig(monkeypatch):
    import threading
    from core import position_tracker as pt_mod
    from engines.jarvis_manager import JarvisManager

    monkeypatch.setitem(sys.modules, "quant_server", SimpleNamespace(push_council=lambda *a, **kw: None))

    real_pt = pt_mod.PositionTracker.__new__(pt_mod.PositionTracker)
    real_pt._lock = threading.RLock()
    real_pt._positions = {
        "JM1": {
            "trade_id": "JM1",
            "symbol": "EURUSD=X",
            "direction": "buy",
            "entry_price": 1.10,
            "current_price": 1.12,
            "remaining_pct": 100.0,
            "lot_size": 0.2,
            "mt5_ticket": 555,
        }
    }
    monkeypatch.setattr(pt_mod, "positions", real_pt)

    broker_calls = []
    fake_broker = SimpleNamespace(
        close_position=lambda **kw: broker_calls.append(kw) or {"status": "closed"}
    )
    jm = JarvisManager()
    jm._execute_llm_decision(
        '[COMMAND]{"action": "PARTIAL_CLOSE", "percentage": 0.5, "reason": "lock"}[/COMMAND]',
        {
            "trade_id": "JM1",
            "symbol": "EURUSD=X",
            "direction": "buy",
            "entry_price": 1.10,
            "current_price": 1.12,
            "mt5_ticket": 555,
            "lot_size": 0.2,
        },
        fake_broker,
    )
    assert broker_calls and broker_calls[0]["ticket"] == 555
    assert broker_calls[0]["volume"] == pytest.approx(0.1)


def test_2_10_greeks_monitor_put_expiry_delta_and_theta():
    from options.greeks_monitor import bs

    exp_put = bs.calculate(S=90.0, K=100.0, T=0.0, iv=0.2, option_type="PE")
    assert exp_put["delta"] == pytest.approx(-1.0)

    r = 0.065
    K = 100.0
    T = 30.0 / 365.0
    call_g = bs.calculate(S=100.0, K=K, T=T, iv=0.25, r=r, option_type="CE")
    put_g = bs.calculate(S=100.0, K=K, T=T, iv=0.25, r=r, option_type="PE")
    # Put-call theta parity: theta_put = theta_call + (r * K * exp(-r*T)) / 365
    expected_put_theta = call_g["theta"] + (r * K * math.exp(-r * T)) / 365.0
    assert put_g["theta"] == pytest.approx(expected_put_theta, abs=1e-3)


def test_2_10_streak_state_rollover_resets_daily_stop_fired(tmp_path, monkeypatch):
    from core.streak_state import StreakStateTracker

    ss = StreakStateTracker(state_file=tmp_path / "streak.json")
    alerts = []
    monkeypatch.setattr(ss, "_notify", lambda msg: alerts.append(msg))
    monkeypatch.setattr(ss, "_session_date", lambda: "2025-05-01")

    ss._state["session_date"] = "2025-05-01"
    ss.update_daily_pnl(10_000.0, start_equity=10_000.0)
    ss.update_daily_pnl(9_500.0)  # -5% triggers day 1 hard stop
    assert len(alerts) == 1

    # Advance session day
    monkeypatch.setattr(ss, "_session_date", lambda: "2025-05-02")
    ss.update_daily_pnl(10_000.0, start_equity=10_000.0)
    ss.update_daily_pnl(9_400.0)  # -6% on new day must trigger day 2 hard stop
    assert len(alerts) == 2


def test_2_10_secrets_vault_refreshes_fernet_on_key_rotation(monkeypatch):
    from cryptography.fernet import Fernet
    from core import secrets_vault as sv

    monkeypatch.setattr(sv, "_fernet", None)
    k1 = Fernet.generate_key().decode()
    k2 = Fernet.generate_key().decode()

    monkeypatch.setenv("ACCOUNT_ENCRYPTION_KEY", k1)
    ct1 = sv.encrypt_secret("secret_one")
    assert sv.decrypt_secret(ct1) == "secret_one"

    monkeypatch.setenv("ACCOUNT_ENCRYPTION_KEY", k2)
    ct2 = Fernet(k2.encode()).encrypt(b"secret_two").decode()
    assert sv.decrypt_secret(ct2) == "secret_two"


def test_2_10_process_supervisor_restart_timer_daemon_and_cancelled_on_stop(monkeypatch):
    import threading
    from core import process_supervisor as ps_mod

    created_timers = []
    real_timer = threading.Timer

    def _spy_timer(interval, function, args=None, kwargs=None):
        t = real_timer(interval, function, args=args, kwargs=kwargs)
        created_timers.append(t)
        return t

    monkeypatch.setattr(ps_mod.threading, "Timer", _spy_timer)

    fake_db = SimpleNamespace(
        execute=lambda *a, **kw: None,
        get_account=lambda aid: {"id": aid, "restart_count": 0, "process_status": "crashed"},
    )
    sup = ps_mod.ProcessSupervisor(fake_db)
    dead_popen = SimpleNamespace(poll=lambda: 1, terminate=lambda: None, wait=lambda **kw: None, kill=lambda: None)
    sup._processes[1] = ps_mod.AccountProcess(1, "prof1", 9101, dead_popen)

    try:
        sup._check_one(1)
        assert created_timers, "Expected restart Timer to be scheduled"
        timer = created_timers[-1]
        assert timer.daemon is True
        sup.stop(1, reason="test_cancel")
        assert timer.finished.is_set() or not timer.is_alive()
    finally:
        for t in created_timers:
            t.cancel()


def test_2_10_alpaca_stocks_agent_trading_client_and_max_shares_cap():
    from alpaca.trading.requests import MarketOrderRequest
    from brokers.alpaca_stocks_agent import AlpacaStocksAgent

    ag = AlpacaStocksAgent()
    assert ag.calculate_share_size(equity=500.0, risk_pct=1.0, entry_price=150.0, stop_price=145.0) == 0

    submitted = []

    class _StrictTradingClient:
        def submit_order(self, order_data):
            assert isinstance(order_data, MarketOrderRequest)
            submitted.append(order_data)
            return SimpleNamespace(id="alp-123")

    ag._authenticated = True
    ag._alpaca = _StrictTradingClient()
    res = ag.place_order("AAPL", "buy", 2, stop_loss=145.0, take_profit=160.0)
    assert res and res["status"] == "submitted" and len(submitted) == 1

