"""P7 unit tests: compounding equity + margin + lot rounding, multi-asset aux context, PortfolioBacktest."""
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.portfolio import PortfolioBacktest
from backtesting.pipeline.strategies import Signals, Strategy, causality_check


def _trend_bars(n: int = 80, step: float = 0.01, seed: int = 1):
    rng = np.random.default_rng(seed)
    times = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    c = 100.0 + np.arange(n) * step + rng.normal(0, 0.002, n)
    o = np.r_[100.0, c[:-1]]
    h = np.maximum(o, c) + 0.05
    l = np.minimum(o, c) - 0.05
    return pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 200.0), "spread": np.zeros(n),
    })


def test_compounding_equity_lot_rounding_margin_cap_and_strict_contract_size():
    df = _trend_bars(80, step=0.25)

    class _WinSeq(Strategy):
        key = "win_seq"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), np.nan)
            for j in (5, 20, 35, 50):
                out.direction[j] = 1
                out.risk_dist[j] = 0.5
                out.tp_dist[j] = 1.0  # +2R gross win per trade
            return out

    # Missing contract_size with compounding MUST fail loudly
    ctx_missing = BacktestContext(df, "EURUSD=X", _WinSeq(), contract_size=None, deposit=10_000.0, bar_minutes=60)
    with pytest.raises(ValueError, match="contract_size"):
        ctx_missing.run(sizing_mode="compounding")

    # With contract_size=100, risk_per_trade=0.05, 4 wins at +2R each compound (> +40% additive!)
    ctx = BacktestContext(df, "EURUSD=X", _WinSeq(), contract_size=100.0, deposit=10_000.0, leverage=10, bar_minutes=60)
    res_add = ctx.run(apply_costs=False, risk_per_trade=0.05, sizing_mode="additive_r")
    res_cmp = ctx.run(apply_costs=False, risk_per_trade=0.05, sizing_mode="compounding", volume_step=0.01, volume_min=0.01)

    assert res_cmp["live_parity"] is False
    assert "sizing_mode:compounding" in res_cmp["unsupported_live_features"]
    assert res_cmp["compounded_return_pct"] > res_add["trades"][-1]["r"] * 4 * 0  # strictly positive
    # 4 sequential +10% gains compound to ~+46.4% vs +40.0% additive
    assert res_cmp["ending_equity"] > 14_300.0
    assert all("equity_after" in t and "pnl_usd" in t for t in res_cmp["trades"])

    # Tight leverage=1 on tiny deposit forces margin cap skip!
    ctx_tight = BacktestContext(df, "EURUSD=X", _WinSeq(), contract_size=100.0, deposit=50.0, leverage=1, bar_minutes=60)
    res_tight = ctx_tight.run(apply_costs=False, risk_per_trade=0.5, sizing_mode="compounding", volume_min=0.5)
    assert res_tight["skipped"].get("margin", 0) > 0


def test_multi_asset_context_and_causality_guard():
    df_main = _trend_bars(100, step=0.02, seed=2)
    df_aux = _trend_bars(100, step=0.03, seed=3)

    class _CausalContextStrat(Strategy):
        key = "ctx_causal"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            return Signals.empty(len(d))
        def generate_with_context(self, d, data_ctx):
            out = Signals.empty(len(d))
            bench = data_ctx["aux"]["BENCH"]
            if len(bench) >= len(d) and len(d) > 35:
                # Causal check: compare bench close at same index <= current time
                out.direction[30:] = np.where(bench["close"].to_numpy()[:len(d)][30:] > bench["close"].to_numpy()[:len(d)][29:-1], 1, 0).astype(np.int8)
            return out

    class _LeakyContextStrat(_CausalContextStrat):
        key = "ctx_leaky"
        def generate_with_context(self, d, data_ctx):
            out = Signals.empty(len(d))
            bench = data_ctx["aux"]["BENCH"]
            fut = bench["close"].shift(-1).fillna(bench["close"]).to_numpy()[:len(d)]
            for j in range(25, len(d), 5):
                out.direction[j] = 1 if fut[j] > bench["close"].to_numpy()[j] else -1
            return out

    cz_ok = causality_check(_CausalContextStrat(), df_main, n_samples=15, bar_minutes=60, aux_data={"BENCH": df_aux})
    assert cz_ok["ok"] is True

    cz_bad = causality_check(_LeakyContextStrat(), df_main, n_samples=15, bar_minutes=60, aux_data={"BENCH": df_aux})
    assert cz_bad["ok"] is False

    ctx = BacktestContext(df_main, "EURUSD=X", _CausalContextStrat(), contract_size=100_000.0, bar_minutes=60, aux_data={"BENCH": df_aux})
    res = ctx.run()
    assert res["live_parity"] is False
    assert "multi_asset_context" in res["unsupported_live_features"]


def test_portfolio_backtest_heat_and_correlation_limits():
    n = 150
    times = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    rng = np.random.default_rng(77)
    base_ret = rng.normal(0.0005, 0.005, n)
    # EURUSD and GBPUSD are ~0.99 correlated; XAUUSD is orthogonal
    c_eur = 1.10 * np.exp(np.cumsum(base_ret))
    c_gbp = 1.25 * np.exp(np.cumsum(base_ret + rng.normal(0, 0.0002, n)))
    c_xau = 2000.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.005, n)))

    def _mk(c):
        o = np.r_[c[0], c[:-1]]
        return pd.DataFrame({"time": times, "open": o, "high": np.maximum(o, c) * 1.001,
                             "low": np.minimum(o, c) * 0.999, "close": c,
                             "volume": np.full(n, 100.0), "spread": np.zeros(n)})

    class _SimultaneousEntry(Strategy):
        key = "sim_ent"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.direction[110] = 1
            out.risk_dist[110] = d["close"].iloc[110] * 0.02
            return out

    ctxs = {
        "EURUSD=X": BacktestContext(_mk(c_eur), "EURUSD=X", _SimultaneousEntry(), contract_size=1000.0, bar_minutes=60),
        "GBPUSD=X": BacktestContext(_mk(c_gbp), "GBPUSD=X", _SimultaneousEntry(), contract_size=1000.0, bar_minutes=60),
        "XAUUSD=X": BacktestContext(_mk(c_xau), "XAUUSD=X", _SimultaneousEntry(), contract_size=10.0, bar_minutes=60),
    }
    pf = PortfolioBacktest(ctxs, max_total_open=5, max_portfolio_heat_r=3.0, max_corr=0.80, corr_window_bars=60)
    out = pf.run(apply_costs=False)
    assert out["live_parity"] is False
    # GBPUSD should be rejected due to high correlation with already-open EURUSD, while XAUUSD enters!
    syms = {t["sym"] for t in out["trades"]}
    assert "EURUSD=X" in syms and "XAUUSD=X" in syms
    assert out["skipped_portfolio"]["correlation"] >= 1


def test_portfolio_compounding_heat_max_open_and_margin_caps():
    # Orthogonal assets with deterministic +2R sequential & simultaneous trades
    df_a = _trend_bars(80, step=0.25, seed=10)
    df_b = _trend_bars(80, step=0.25, seed=11)

    class _SeqWins(Strategy):
        key = "seq_wins"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), np.nan)
            out.size_mult = np.ones(len(d))
            for j in (5, 35):
                out.direction[j] = 1
                out.risk_dist[j] = 0.5
                out.tp_dist[j] = 1.0  # +2R
                out.size_mult[j] = 1.5
            return out

    ctxs = {
        "SYM_A": BacktestContext(df_a, "SYM_A", _SeqWins(), contract_size=100.0, bar_minutes=60),
        "SYM_B": BacktestContext(df_b, "SYM_B", _SeqWins(), contract_size=100.0, bar_minutes=60),
    }

    # 1) Compounding: shared equity grows cleanly across sequential trades (respecting heat limit=2.0 -> 1.5 blocks 2nd!)
    pf_cmp = PortfolioBacktest(
        ctxs, deposit=10_000.0, leverage=20, max_total_open=4,
        max_portfolio_heat_r=2.0, max_corr=0.99, sizing_mode="compounding",
    )
    out_cmp = pf_cmp.run(apply_costs=False, risk_per_trade=0.05)
    assert out_cmp["skipped_portfolio"]["portfolio_heat"] >= 1
    assert len(out_cmp["trades"]) == 2
    assert out_cmp["metrics"]["ending_equity"] > 13_000.0
    assert out_cmp["metrics"]["compounded_return_pct"] > 30.0
    # Second trade sizes larger lots on compounded equity than first trade
    assert out_cmp["trades"][1]["size"] > out_cmp["trades"][0]["size"]

    # 2) max_total_open=1 rejects concurrent symbol even when heat allows it
    pf_open1 = PortfolioBacktest(
        ctxs, deposit=10_000.0, leverage=20, max_total_open=1,
        max_portfolio_heat_r=5.0, max_corr=0.99, sizing_mode="compounding",
    )
    out_open1 = pf_open1.run(apply_costs=False, risk_per_trade=0.05)
    assert out_open1["skipped_portfolio"]["max_total_open"] >= 1

    # 3) Tiny deposit + leverage=1 + volume_min=1.0 triggers portfolio margin skip cleanly
    pf_margin = PortfolioBacktest(
        ctxs, deposit=50.0, leverage=1, max_total_open=5,
        max_portfolio_heat_r=5.0, max_corr=0.99, sizing_mode="compounding",
    )
    out_margin = pf_margin.run(apply_costs=False, risk_per_trade=0.5, volume_min=1.0, volume_step=0.5)
    assert out_margin["skipped_portfolio"]["margin"] >= 1
    assert len(out_margin["trades"]) == 0
