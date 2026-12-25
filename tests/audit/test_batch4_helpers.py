"""Batch 4 differential & structural tests for unified backtesting helpers (4.5-backtest)."""
from __future__ import annotations

import ast
import inspect
import pathlib
import re
import numpy as np
import pandas as pd

from backtesting.pipeline import (
    code_validator as CV,
    engine as EN,
    instrument_resolver as IR,
    portfolio as PF,
    prop_validator as PV,
    report as RP,
    strategies as ST,
    strategy_lint as SL,
)
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, wilder_atr

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _legacy_quote_rate_portfolio(sym: str, px: float, explicit_rate, peer_prices: dict) -> float:
    fx_fallback = {
        "USD": 1.0, "USDT": 1.0, "USDC": 1.0,
        "EUR": 1.08, "GBP": 1.27, "AUD": 0.65, "NZD": 0.60,
        "CAD": 0.72, "CHF": 1.12, "JPY": 1.0 / 150.0,
        "SGD": 0.74, "HKD": 0.128, "SEK": 0.095, "NOK": 0.092,
    }
    if explicit_rate is not None and float(explicit_rate) > 0:
        return float(explicit_rate)
    su = re.sub(r"[^A-Z0-9]", "", str(sym or "").upper().split("=")[0])
    if len(su) >= 6 and su.startswith("USD") and not su.startswith("USDT") and px > 0:
        return 1.0 / float(px)
    if len(su) == 6 and su[:3].isalpha() and su[3:6].isalpha():
        b_ccy, q_ccy = su[:3], su[3:6]
        if q_ccy != "USD":
            if f"USD{q_ccy}" in peer_prices and peer_prices[f"USD{q_ccy}"] > 0:
                return 1.0 / float(peer_prices[f"USD{q_ccy}"])
            if f"{q_ccy}USD" in peer_prices and peer_prices[f"{q_ccy}USD"] > 0:
                return float(peer_prices[f"{q_ccy}USD"])
            if b_ccy in fx_fallback and px > 0:
                return fx_fallback[b_ccy] / float(px)
            if q_ccy in fx_fallback:
                return fx_fallback[q_ccy]
    return 1.0


def test_quote_to_account_rate_differential_and_shared_imports():
    rng = np.random.default_rng(11)
    peer = {"USDJPY": 152.5, "EURUSD": 1.09}
    cases = [
        ("EURUSD=X", 1.09, None),
        ("USDJPY=X", 152.5, None),
        ("EURJPY=X", 166.2, None),
        ("GBPJPY=X", 193.0, None),
        ("USDCAD=X", 1.38, None),
        ("EURCHF=X", 0.94, None),
        ("BTC-USDT", 65000.0, None),
        ("XAUUSD=X", 2600.0, None),
        ("EURJPY=X", 166.2, 0.0065),
    ]
    for sym, px, exp_r in cases:
        for mult in (1.0, float(rng.uniform(0.85, 1.15))):
            px_i = px * mult
            got = EN.quote_to_account_rate(sym, px_i, exp_r, peer_prices=peer)
            ref = _legacy_quote_rate_portfolio(sym, px_i, exp_r, peer)
            assert np.isclose(got, ref, rtol=1e-9, atol=1e-12), (sym, px_i, got, ref)

    assert "quote_to_account_rate" in inspect.getsource(PF)
    assert "quote_to_account_rate" in inspect.getsource(RP)
    assert "_FX_USD_FALLBACK" not in inspect.getsource(PF)


def test_daily_sharpe_from_trades_differential():
    rng = np.random.default_rng(23)
    day_ns = 86_400_000_000_000
    all_days = list(range(20_000, 20_060))
    for _ in range(15):
        trades = [
            {
                "x": int(rng.choice(all_days)) * day_ns + int(rng.integers(0, day_ns)),
                "r": float(rng.normal(0.05, 1.0)),
                "leg_key": f"leg_{int(rng.integers(0, 3))}",
            }
            for _ in range(int(rng.integers(0, 45)))
        ]
        # Legacy runner mode (unit-R, equal weight)
        day_r = {d: 0.0 for d in all_days}
        for tr in trades:
            d_ord = int(int(tr["x"]) // day_ns)
            if d_ord in day_r:
                day_r[d_ord] += float(tr["r"])
        arr = np.asarray([day_r[d] for d in all_days], dtype=float)
        sd = float(np.std(arr, ddof=1))
        ref_runner = float((np.mean(arr) / sd) * np.sqrt(252.0)) if sd > 1e-12 else 0.0
        got_runner = EN.daily_sharpe_from_trades(trades, all_days, default_risk=1.0)
        assert np.isclose(got_runner, ref_runner, atol=1e-12)

        # Legacy prop_validator mode (per-leg risk weight)
        r_map = {"leg_0": 0.005, "leg_1": 0.01, "leg_2": 0.02}
        day_w = {d: 0.0 for d in all_days}
        for tr in trades:
            d_ord = int(int(tr["x"]) // day_ns)
            if d_ord in day_w:
                day_w[d_ord] += float(tr["r"]) * r_map.get(tr["leg_key"], 0.01)
        arr_w = np.asarray([day_w[d] for d in all_days], dtype=float)
        sd_w = float(np.std(arr_w, ddof=1))
        ref_prop = float((np.mean(arr_w) / sd_w) * np.sqrt(252.0)) if sd_w > 1e-12 else 0.0
        got_prop = EN.daily_sharpe_from_trades(trades, all_days, risk_by_leg=r_map, default_risk=0.01)
        assert np.isclose(got_prop, ref_prop, atol=1e-12)

    assert EN.daily_sharpe_from_trades([], [1, 2, 3]) == 0.0
    assert "_daily_sharpe_from_trades" not in inspect.getsource(PV)


def test_compute_mtm_bar_returns_differential():
    rng = np.random.default_rng(31)
    n = 350
    t = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    c = 1.10 * np.exp(np.cumsum(rng.normal(0.0001, 0.0015, n)))
    o = np.r_[1.10, c[:-1]]
    df = pd.DataFrame({
        "time": t,
        "open": o,
        "high": np.maximum(o, c) + 0.001,
        "low": np.minimum(o, c) - 0.001,
        "close": c,
        "volume": np.full(n, 150.0),
        "spread": np.full(n, 0.0001),
    })

    class _AlternatingStrat(Strategy):
        key = "alt_mtm"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[15::12] = 1
            sig.direction[21::12] = -1
            sig.risk_dist[:] = 0.003
            sig.tp_dist = np.full(len(d), 0.005)
            sig.max_hold_bars = np.full(len(d), 7.0)
            sig.conf[:] = 90.0
            return sig

    ctx = EN.BacktestContext(df, "EURUSD=X", _AlternatingStrat(), contract_size=100_000.0, bar_minutes=60)
    res = ctx.run()
    got_vec, got_holds = EN.compute_mtm_bar_returns(res["trades"], ctx)

    # Legacy phases.py / portfolio.py inline computation
    realized = np.zeros(ctx.n, dtype=float)
    flt = np.zeros(ctx.n, dtype=float)
    ref_holds = []
    for tr in res["trades"]:
        eb = min(ctx.n - 1, max(0, int(tr.get("e", int(tr["i"]) + 1))))
        xb = min(ctx.n - 1, max(eb, int(tr.get("xb", tr["i"]))))
        ref_holds.append(xb - eb)
        realized[xb] += float(tr["r"])
        rd = float(tr.get("sl_dist") or 0.0)
        ep = float(tr.get("ep") or ctx.O[eb])
        if rd > 0 and xb > eb:
            sm = float(tr.get("size_mult", 1.0))
            flt[eb:xb] += (int(tr["d"]) * (ctx.C[eb:xb] - ep) / rd) * sm
    eq_vec = np.cumsum(realized) + flt
    ref_vec = np.empty(ctx.n, dtype=float)
    ref_vec[0] = eq_vec[0]
    ref_vec[1:] = np.diff(eq_vec)

    assert got_holds == ref_holds
    assert np.allclose(got_vec, ref_vec, atol=1e-12)


def test_default_symbol_and_dead_code_cleanup():
    assert not hasattr(ST, "REGISTRY_MAP")
    assert list(inspect.signature(ST.build).parameters) == ["key", "params"]
    st_ad, info_ad = ST.resolve("adapter:liquidity_sweep", "XAUUSD=X")
    assert st_ad.key == "liquidity_sweep" and info_ad["symbol"] == "XAUUSD=X"

    for market, ins in [
        ("forex", []),
        ("gold", []),
        ("crypto", []),
        ("auto", []),
        ("forex", ["GBPUSD=X", "EURUSD=X"]),
        ("gold", ["UNKNOWN_SYM", "XAUUSD=X"]),
    ]:
        sdef = {"market": market, "instruments": ins}
        sym = ST.default_symbol(sdef)
        assert isinstance(sym, str) and len(sym) > 0
        if not ins:
            assert sym == IR.default_symbol(market, ins)
        else:
            assert sym in ins

    # bal_ref dead parameter removed from _usd_risk inside prop_validator.py
    pv_src = (ROOT / "backtesting" / "pipeline" / "prop_validator.py").read_text(encoding="utf-8")
    assert "def _usd_risk(tr: dict)" in pv_src and "bal_ref" not in pv_src


def test_blocked_ast_lists_unified_between_code_validator_and_strategy_lint():
    assert SL._BLOCKED_IMPORTS is CV.BLOCKED_IMPORTS
    assert SL._BLOCKED_CALLS is CV.BLOCKED_CALLS
    assert "wilder_atr" in CV.ALLOWED_FROM_STRATEGIES

    # Consistency across both AST gates for dangerous imports & calls
    bad_code = (
        "import http.client\n"
        "from backtesting.pipeline.strategies import Strategy, Signals\n"
        "class S(Strategy):\n"
        "    def generate(self, df):\n"
        "        eval('1+1')\n"
        "        return Signals.empty(len(df))\n"
    )
    vr = CV.validate_strategy_code(bad_code)
    issues = SL.lint_strategy_source(bad_code)
    assert vr.ok is False
    assert SL.has_blocking_issues(issues) is True


def test_wilder_atr_differential_and_zero_local_duplicates():
    rng = np.random.default_rng(77)
    for n in (50, 250):
        cl = 100.0 + np.cumsum(rng.normal(0.0, 0.8, n))
        hi = cl + np.abs(rng.normal(0.5, 0.3, n))
        lo = cl - np.abs(rng.normal(0.5, 0.3, n))
        for period in (7, 14, 21):
            prev_c = np.r_[cl[0], cl[:-1]]
            tr = np.maximum.reduce([hi - lo, np.abs(hi - prev_c), np.abs(lo - prev_c)])
            ref = pd.Series(tr).ewm(alpha=1.0 / period, adjust=False).mean().to_numpy(dtype=float)
            got = wilder_atr(hi, lo, cl, period)
            assert np.allclose(got, ref, atol=1e-13, rtol=1e-13)

    for rel in (
        "backtesting/pipeline/strategies_sweep.py",
        "backtesting/strategies_custom/custom_4c5a65eb.py",
        "backtesting/strategies_custom/custom_98f3d539.py",
    ):
        p = ROOT / rel
        if "strategies_custom" in rel and not p.is_file():
            continue
        src = p.read_text(encoding="utf-8")
        tree = ast.parse(src)
        defs = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and "wilder_atr" in n.name]
        assert defs == [], f"Local wilder_atr duplicate still in {rel}: {defs}"
        if "strategies_custom" in rel:
            vr = CV.validate_strategy_code(src)
            assert vr.ok, f"{rel} failed validate_strategy_code: {vr.errors}"
