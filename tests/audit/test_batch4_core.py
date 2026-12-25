"""Batch 4 verification probes and differential checks for 4.3-core, 4.4, and 4.5-core."""
import ast
import importlib
import pathlib
import sys
import warnings
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_4_4_account_endpoints_canonical_and_shim_deprecation():
    from flask import Flask
    import core.account_endpoints as ae

    app = Flask(__name__)
    ae.register_account_routes(app, lambda: None, SimpleNamespace(error=lambda *a, **k: None))
    rules = {r.rule for r in app.url_map.iter_rules()}
    assert "/api/prop_firms" in rules
    assert "/api/accounts/add" in rules
    assert "/api/accounts/zerodha/complete" in rules

    sys.modules.pop("core.account_endpoints_patch", None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        aep = importlib.import_module("core.account_endpoints_patch")
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    assert aep.register_account_routes is ae.register_account_routes

    # No non-archive/non-test Python file outside the shim should reference account_endpoints_patch
    skip = {".git", "_archive", ".wt_b3", "__pycache__", ".pytest_cache", "bt_review_venv", "tests"}
    stale_refs = []
    for p in ROOT.rglob("*.py"):
        if any(part in skip for part in p.parts):
            continue
        rel = p.relative_to(ROOT).as_posix()
        if rel == "core/account_endpoints_patch.py":
            continue
        txt = p.read_text(encoding="utf-8-sig", errors="replace")
        if "account_endpoints_patch" in txt:
            stale_refs.append(rel)
    assert stale_refs == [], f"Stale account_endpoints_patch refs: {stale_refs}"

    qs_txt = (ROOT / "quant_server.py").read_text(encoding="utf-8", errors="replace")
    assert "python test_trade.py" not in qs_txt


def test_4_3_execution_agent_and_terminal_ui_archived():
    has_archive_dir = not (ROOT / ".git").is_file() or (ROOT / "_archive").is_dir()
    assert not (ROOT / "core" / "execution_agent.py").exists()
    if has_archive_dir:
        assert (ROOT / "_archive" / "core" / "execution_agent.py").exists()
    assert not (ROOT / "core" / "terminal_ui.py").exists()
    if has_archive_dir:
        assert (ROOT / "_archive" / "core" / "terminal_ui.py").exists()

    prod_roots = [
        "core", "brokers", "engines", "risk", "options", "wealth",
        "ml", "intelligence", "interfaces", "infra", "data", "scripts",
    ]
    bad = []
    for d in prod_roots:
        dp = ROOT / d
        if not dp.exists():
            continue
        for p in dp.rglob("*.py"):
            txt = p.read_text(encoding="utf-8-sig", errors="replace")
            if "core.execution_agent" in txt or "core.terminal_ui" in txt:
                bad.append(p.relative_to(ROOT).as_posix())
    for fname in ("quant_server.py", "run_bot.py", "crave_master.py"):
        txt = (ROOT / fname).read_text(encoding="utf-8", errors="replace")
        if "core.execution_agent" in txt or "core.terminal_ui" in txt:
            bad.append(fname)
    assert bad == [], f"Stale references to archived core modules: {bad}"


def test_4_3_broker_router_alpaca_forex_replaces_execution_agent(monkeypatch):
    import inspect
    from brokers.broker_router import BrokerRouter
    import core.data_agent as da_mod

    src = inspect.getsource(BrokerRouter._execute_alpaca_existing)
    assert "execution_agent" not in src

    orders = []

    class _FakeAlpaca:
        def submit_order(self, **kw):
            orders.append(kw)
            return SimpleNamespace(id="alp_101")

    monkeypatch.setattr(da_mod, "DataAgent", lambda: SimpleNamespace(alpaca=_FakeAlpaca()))
    router = BrokerRouter()

    blocked = router._execute_alpaca_existing({"approved": False, "reason": "Veto"}, 1.1000)
    assert blocked["status"] == "blocked"

    aborted = router._execute_alpaca_existing(
        {"approved": True, "symbol": "EURUSD=X", "entry": 1.1000, "direction": "buy", "lot_size": 0.1, "stop_loss": 1.0950, "take_profit_2": 1.1100},
        1.1050,
    )
    assert aborted["status"] == "aborted"

    filled = router._execute_alpaca_existing(
        {"approved": True, "symbol": "EURUSD=X", "entry": 1.1000, "direction": "buy", "lot_size": 0.1, "stop_loss": 1.0950, "take_profit_2": 1.1100, "order_type": "limit", "limit_price": 1.0998},
        1.1001,
    )
    assert filled["status"] == "filled" and filled["platform"] == "alpaca"
    assert len(orders) == 1 and orders[0]["type"] == "limit"


def test_4_5_singletons_use_get_ws_get_aws_and_no_bare_except():
    sleep_txt = (ROOT / "infra" / "laptop_sleep_watcher.py").read_text(encoding="utf-8")
    assert "from infra.aws_manager import aws" not in sleep_txt
    assert "get_aws()" in sleep_txt

    skip = {".git", "_archive", ".wt_b3", "__pycache__", ".pytest_cache", "bt_review_venv", "backtesting", "strategy_workspace"}
    bare = []
    for p in sorted(ROOT.rglob("*.py")):
        if any(part in skip for part in p.parts):
            continue
        src = p.read_text(encoding="utf-8-sig", errors="replace")
        tree = ast.parse(src, filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                bare.append(f"{p.relative_to(ROOT).as_posix()}:{node.lineno}")
    assert bare == [], f"Bare except handlers found: {bare}"


def test_4_5_prop_firm_rules_unified_with_profiles():
    import core.prop_firm_guard as pfg
    from core.prop_firm_profiles import get_profile

    assert pfg._PROFILE_ALIASES.get("fundingpips") == "fundingpips_2step_pro"
    assert pfg._PROFILE_ALIASES.get("fundingpips_standard") == "fundingpips_2step"

    fp_prof = get_profile("fundingpips_2step_pro")
    assert pfg.FIRM_RULES["fundingpips"]["profit_target"] == pytest.approx(fp_prof["phases"][0]["target_pct"] / 100.0)
    assert pfg.FIRM_RULES["fundingpips"]["max_loss_pct"] == pytest.approx(fp_prof["max_dd_pct"] / 100.0)
    assert pfg.FIRM_RULES["fundingpips"]["daily_loss_pct"] == pytest.approx(fp_prof["daily_dd_pct"] / 100.0)

    assert hasattr(pfg, "get_firm_rules")
    e8 = pfg.get_firm_rules("e8_one")
    assert e8 is not None and e8["max_loss_pct"] == pytest.approx(0.06)


def test_4_5_data_agent_check_red_folder_delegates_to_economic_calendar(monkeypatch):
    from core.data_agent import DataAgent
    import engines.economic_calendar as ec_mod

    now = datetime.now(timezone.utc)
    fake_ev = {
        "kind": "scheduled",
        "title": "ECB Press Conference",
        "name": "ECB Press Conference",
        "event_utc": (now + timedelta(minutes=25)).isoformat(),
        "datetime": (now + timedelta(minutes=25)).isoformat(),
        "currency": "EUR",
        "impact": "high",
        "impact_tier": "high",
        "assets": ["EURUSD=X"],
    }
    cal = ec_mod.EconomicCalendar.__new__(ec_mod.EconomicCalendar)
    cal._db = None
    cal._cache = [fake_ev]
    cal._cache_ts = 1e18
    cal._refresh_interval = 3600
    monkeypatch.setattr(ec_mod, "get_calendar", lambda: cal)

    da = DataAgent.__new__(DataAgent)
    pair_res = da.check_red_folder(("EUR", "USD"), window_mins=90)
    assert pair_res["is_danger"] is True
    assert pair_res["currency"] == "EUR"
    assert "ECB" in pair_res["event_name"]

    usd_res = da.check_red_folder("USD", window_mins=90)
    assert usd_res["is_danger"] is False


def test_4_5_correlation_engine_and_portfolio_risk_unified(monkeypatch):
    import engines.correlation_engine as ce_mod
    from risk.portfolio_risk_engine import PortfolioRiskEngine
    import data.market_data_router as mdr_mod

    assert hasattr(ce_mod, "compute_empirical_pair_correlation")

    rng = np.random.default_rng(7)
    n = 80
    t = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    r_a = rng.normal(0.0, 0.002, n)
    r_b = 0.85 * r_a + rng.normal(0.0, 0.0005, n)
    df_a = pd.DataFrame({"time": t, "close": 1.1 * np.exp(np.cumsum(r_a))})
    df_b = pd.DataFrame({"time": t, "close": 1.3 * np.exp(np.cumsum(r_b))})
    fake_router = SimpleNamespace(get_ohlcv=lambda sym, tf, limit=100: df_a if sym == "EURUSD=X" else df_b)
    monkeypatch.setattr(mdr_mod, "get_data_router", lambda: fake_router)

    ce = ce_mod.CorrelationEngine()
    pre = PortfolioRiskEngine()
    c_ce = ce._compute_correlation("EURUSD=X", "GBPUSD=X")
    c_pre = pre._empirical_corr("EURUSD=X", "GBPUSD=X", window_bars=50)
    assert c_ce is not None and c_pre is not None
    assert c_ce == pytest.approx(c_pre, abs=1e-12)
    assert c_ce > 0.8


def test_4_5_wilder_atr_unified_across_core_engines_ml():
    import core.risk_agent as ra_mod
    from engines.instrument_scanner import InstrumentScanner
    from ml.feature_engineering import _calc_atr
    from ml.train_lstm import calculate_atr as lstm_atr

    assert hasattr(ra_mod, "wilder_atr_series")
    assert hasattr(ra_mod, "wilder_atr")

    rng = np.random.default_rng(11)
    n = 60
    cl = 100.0 + np.cumsum(rng.normal(0.0, 1.0, n))
    df = pd.DataFrame({
        "open": cl,
        "high": cl + rng.uniform(0.2, 1.5, n),
        "low": cl - rng.uniform(0.2, 1.5, n),
        "close": cl,
    })

    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["close"].shift()).abs(),
        (df["low"] - df["close"].shift()).abs(),
    ], axis=1).max(axis=1)
    expected_series = tr.ewm(alpha=1.0 / 14, adjust=False).mean()
    expected_val = float(expected_series.iloc[-1])

    scanner = InstrumentScanner.__new__(InstrumentScanner)
    ra = RiskAgent_inst = ra_mod.RiskAgent.__new__(ra_mod.RiskAgent)
    assert ra_mod.wilder_atr_series(df, 14).to_numpy() == pytest.approx(expected_series.to_numpy(), abs=1e-12)
    assert lstm_atr(df, 14).to_numpy() == pytest.approx(expected_series.to_numpy(), abs=1e-12)
    assert RiskAgent_inst.calculate_atr(df, 14) == pytest.approx(expected_val, abs=1e-12)
    assert scanner._wilder_atr(df, 14) == pytest.approx(expected_val, abs=1e-12)
    assert _calc_atr(df, 14) == pytest.approx(expected_val, abs=1e-12)
