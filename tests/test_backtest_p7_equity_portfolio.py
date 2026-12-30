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
    additive_return_pct = sum(t["r"] for t in res_add["trades"]) * 0.05 * 100.0
    assert res_cmp["compounded_return_pct"] > additive_return_pct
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
                # Causal check: compare bench close at same index <= current time (only emit from bar 35 onward so warm-up len(d)>35 is itself causal)
                out.direction[35:] = np.where(bench["close"].to_numpy()[:len(d)][35:] > bench["close"].to_numpy()[:len(d)][34:-1], 1, 0).astype(np.int8)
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


def test_runner_portfolio_basket_and_friction_profiles(tmp_path, monkeypatch):
    from backtesting.pipeline import runner, settings as S, store

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_pf.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(S, "MIN_TRADES", 5)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    # 1) Asset-class friction profiles
    fx_ecn = S.get_friction_profile("EURUSD=X", "ecn")
    cr_ecn = S.get_friction_profile("BTC-USD", "ecn")
    assert fx_ecn["commission_per_lot"] == 7.0 and fx_ecn["swap_long_r_day"] < 0
    assert cr_ecn["commission_per_lot"] == 0.0 and cr_ecn["slippage_frac"] > fx_ecn["slippage_frac"]

    # 2) Portfolio basket job via runner.run_job
    n = 4500
    rng = np.random.default_rng(123)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    p1 = tmp_path / "eur.csv"; p2 = tmp_path / "xau.csv"
    for path, px0 in ((p1, 1.10), (p2, 2500.0)):
        c = px0 * np.exp(np.cumsum(0.0002 * np.sin(np.linspace(0, 8 * np.pi, n)) + rng.normal(0.0, 0.0007, n)))
        o = np.r_[px0, c[:-1]]
        pd.DataFrame({
            "time": times, "open": o,
            "high": np.maximum(o, c) + px0 * 0.0004,
            "low": np.minimum(o, c) - px0 * 0.0004,
            "close": c, "volume": np.full(n, 200.0), "spread": np.full(n, px0 * 0.0001),
        }).to_csv(path, index=False)

    opts = {
        "symbols": ["EURUSD=X", "XAUUSD=X"],
        "data_paths": {"EURUSD=X": str(p1), "XAUUSD=X": str(p2)},
        "timeframe": "15m",
        "contract_size": 1000.0,
        "friction_profile": "ecn",
        "max_total_open": 3,
        "max_portfolio_heat_r": 3.0,
        "max_corr": 0.9,
        "cache_only": True,
    }
    jid = store.create_job("custom:ema_cross_smoke", "EURUSD=X,XAUUSD=X", 45, opts, name="PortfolioSmoke", lineage_id="pf_smoke")
    runner.run_job(jid)
    job = store.get_job(jid)
    assert job["status"] in ("completed", "negative", "inconclusive")
    assert job["summary"]["backtest_only"] is True
    assert job["summary"]["live_parity"] is False
    assert job["summary"]["deployable"] is False
    assert set(job["summary"]["symbols"]) == {"EURUSD=X", "XAUUSD=X"}
    assert (tmp_path / "runs" / jid / "trades.json").exists()
    assert (tmp_path / "runs" / jid / "provenance.json").exists()


def test_tf_precache_firm_report_export_and_legacy_strategies_removed(tmp_path, monkeypatch):
    import json
    from datetime import date, timedelta
    from flask import Flask
    from backtesting.pipeline import data_store as ds, runner, settings as S, store, strategies as strat_mod
    from core import backtest_endpoints as be, strategy_registry as sr

    # 1) Legacy trend_pa and orderflow strategies removed from active registry & backtestable list
    active_ids = {s.get("id") for s in sr.list_strategies()}
    assert "trend_pa_forex" not in active_ids
    assert "orderflow_btc" not in active_ids
    bt_refs = {s.get("ref") for s in strat_mod.list_backtestable()}
    assert "trend_pa_forex" not in bt_refs
    assert "orderflow_btc" not in bt_refs

    # 2) TF pre-cache writes once and invalidates on new M1 write
    cdir = tmp_path / "cache"
    d0 = date(2025, 1, 2)
    for k in range(3):
        day = d0 + timedelta(days=k)
        times = pd.date_range(f"{day.isoformat()}T00:00:00Z", periods=120, freq="1min", tz="UTC")
        m1 = pd.DataFrame({
            "time": times, "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1005,
            "tick_count": 50.0, "spread_mean": 0.0001, "spread_max": 0.0002,
            "real_volume": 0.0, "source": "test",
        })
        ds.write_day("EURUSD=X", day, m1, cache_dir=cdir)

    b1, _, _ = ds.load_bars("EURUSD=X", start=d0, end=d0 + timedelta(days=2), cache_dir=cdir, bar_minutes=15)
    tf_files = list((ds.sym_dir("EURUSD=X", cdir) / "TF").glob("15m_*"))
    assert len(tf_files) >= 2  # data file + .sig
    b2, _, _ = ds.load_bars("EURUSD=X", start=d0, end=d0 + timedelta(days=2), cache_dir=cdir, bar_minutes=15)
    assert len(b1) == len(b2) and len(b1) > 0
    # Writing new M1 day invalidates TF cache
    ds.write_day("EURUSD=X", d0, m1, cache_dir=cdir)
    assert list((ds.sym_dir("EURUSD=X", cdir) / "TF").glob("15m_*")) == []

    # 3) Firm-level backtest report export (JSON, HTML, CSV) via Flask endpoint
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_rep.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(S, "MIN_TRADES", 5)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)
    monkeypatch.setattr(be, "get_manager", lambda *a, **k: None)

    n = 4500
    rng = np.random.default_rng(77)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    c = 1.10 * np.exp(np.cumsum(0.00022 * np.sin(np.linspace(0, 8 * np.pi, n)) + rng.normal(0.0, 0.0007, n)))
    o = np.r_[1.10, c[:-1]]
    csv_p = tmp_path / "rep.csv"
    pd.DataFrame({
        "time": times, "open": o, "high": np.maximum(o, c) + 0.0004,
        "low": np.minimum(o, c) - 0.0004, "close": c,
        "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001),
    }).to_csv(csv_p, index=False)

    jid = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 45, {
        "data_path": str(csv_p), "timeframe": "15m", "contract_size": 100_000.0, "cache_only": True,
    }, name="FirmReportTest", lineage_id="lin_rep")
    runner.run_job(jid)

    app = Flask(__name__)
    be.register_backtest_routes(app)
    client = app.test_client()

    r_json = client.get(f"/api/backtests/{jid}/export?format=json")
    assert r_json.status_code == 200
    rep = json.loads(r_json.data)
    assert rep["metadata"]["job_id"] == jid
    assert len(rep["equity_curve"]) == rep["trade_breakdown"]["overall"]["trades"]
    assert "longs" in rep["trade_breakdown"] and "shorts" in rep["trade_breakdown"]
    assert "wins" in rep["trade_breakdown"]["longs"] and "losses" in rep["trade_breakdown"]["shorts"]
    assert rep["capital_and_leverage_suitability"]["recommended_capital_usd"] > 0
    assert rep["capital_and_leverage_suitability"]["recommended_leverage"] >= 10
    assert "is_oos" in rep and "monte_carlo" in rep and "wfo" in rep

    r_html = client.get(f"/api/backtests/{jid}/export?format=html")
    assert r_html.status_code == 200
    assert "attachment" in (r_html.headers.get("Content-Disposition") or "")
    assert b"CRAVE Quantitative Strategy Tear Sheet" in r_html.data
    assert b"Capital &amp; Leverage Suitability" in r_html.data

    r_inline = client.get(f"/api/backtests/{jid}/export?format=html&inline=1")
    assert r_inline.status_code == 200
    assert "attachment" not in (r_inline.headers.get("Content-Disposition") or "")

    r_csv = client.get(f"/api/backtests/{jid}/export?format=csv")
    assert r_csv.status_code == 200
    assert b"trade_no,symbol,direction" in r_csv.data

    # 4) Delete specific backtest job via DELETE /api/backtests/<job_id>
    r_del = client.delete(f"/api/backtests/{jid}")
    assert r_del.status_code == 200
    assert store.get_job(jid) is None
    assert not (tmp_path / "runs" / jid).exists()
    assert client.delete(f"/api/backtests/{jid}").status_code == 404


def test_portfolio_partial_verdict_and_daily_sharpe_diversification(tmp_path, monkeypatch):
    from backtesting.pipeline import runner, settings as S, store
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_pf_ab.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    class _TrendMA(Strategy):
        key = "pf_trend_ma"
        label = "PF Trend MA"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        PARAMS = (ParamSpec("fast", 6, 4, 12, 2, "int"), ParamSpec("slow", 22, 14, 38, 6, "int"))

        def generate(self, df):
            n = len(df)
            c = df["close"]
            f = c.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
            s = c.ewm(span=int(self.params["slow"]), adjust=False).mean().to_numpy()
            up = (f > s) & (np.r_[False, f[:-1] <= s[:-1]])
            dn = (f < s) & (np.r_[False, f[:-1] >= s[:-1]])
            sig = Signals.empty(n)
            sig.direction[:] = np.where(up, 1, np.where(dn, -1, 0))
            sig.conf[:] = 100.0
            return sig

    monkeypatch.setattr(
        runner, "resolve",
        lambda ref, sym=None: (_TrendMA(), {"name": "PF Trend MA", "symbol": sym or "EURUSD=X", "timeframe": "1h", "lineage_id": "lin_pf_ab"}),
    )

    n = 11000
    times = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    p1 = tmp_path / "eur_1h.csv"
    p2 = tmp_path / "xau_1h.csv"
    for path, px0, seed in ((p1, 1.10, 5), (p2, 2500.0, 19)):
        rng = np.random.default_rng(seed)
        drift = np.repeat(rng.choice([-1, 1], n // 75 + 1) * 0.00055, 75)[:n]
        c = px0 * np.exp(np.cumsum(drift + rng.normal(0.0, 0.0010, n)))
        o = np.r_[px0, c[:-1]]
        wick = np.abs(rng.normal(0.0, 0.0004, n)) * c
        pd.DataFrame({
            "time": times, "open": o, "high": np.maximum(o, c) + wick, "low": np.minimum(o, c) - wick,
            "close": c, "volume": np.full(n, 200.0), "spread": np.full(n, px0 * 0.00005),
        }).to_csv(path, index=False)

    opts = {
        "symbols": ["EURUSD=X", "XAUUSD=X"],
        "data_paths": {"EURUSD=X": str(p1), "XAUUSD=X": str(p2)},
        "timeframe": "1h",
        "contract_size": 1000.0,
        "friction_profile": "zero",
        "max_total_open": 4,
        "max_portfolio_heat_r": 4.0,
        "max_corr": 0.9,
        "cache_only": True,
    }
    jid = store.create_job("custom:pf_trend_ma", "EURUSD=X,XAUUSD=X", 450, opts, name="PortfolioAB", lineage_id="lin_pf_ab")
    runner.run_job(jid)
    job = store.get_job(jid)
    snap = store.read_snapshot(jid)

    assert job["status"] == "completed"
    assert job["verdict"] == "PORTFOLIO_PARTIAL"
    assert job["summary"]["validation_level"] == "portfolio_partial"
    assert job["summary"]["legs_validated"] is False

    div = snap["phases"]["backtest"]["detail"]["diversification"]
    assert div["sharpe_basis"] == "daily_252"
    assert round(div["combined_sharpe"] - div["best_single_sharpe"], 2) == pytest.approx(div["sharpe_uplift"], abs=0.02)
    # Daily Sharpe differs from trade-frequency Sharpe stored in summary["sharpe"]
    assert div["combined_sharpe"] != round(float(job["summary"]["sharpe"]), 2)

    # Once both legs have completed full ROBUST jobs, _legs_individually_validated becomes True
    for sym in ("EURUSD=X", "XAUUSD=X"):
        lj = store.create_job("custom:pf_trend_ma", sym, 450, {}, name=f"Leg {sym}", lineage_id=f"leg_{sym}")
        store.update_job(lj, status="completed", verdict="ROBUST", summary={"validation_level": "full"})
    assert runner._legs_individually_validated({"a": {"strategy_ref": "custom:pf_trend_ma", "symbol": "EURUSD=X"}, "b": {"strategy_ref": "custom:pf_trend_ma", "symbol": "XAUUSD=X"}}) is True
