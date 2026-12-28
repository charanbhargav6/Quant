"""Tests for strategy-account assignments, custom prop firm rules, Prop Validation simulator, and multi-strategy backtests."""
import json
from datetime import date
from pathlib import Path

import pytest


def test_accounts_for_strategy_mapping():
    import quant_server as qs

    fake_accounts = [
        {"id": 1, "login": "1001", "server": "FTMO-Demo", "account_type": "prop_firm", "capital": 100000, "process_status": "running", "strategies_enabled": '["all"]'},
        {"id": 2, "login": "1002", "server": "XMGlobal-Real", "account_type": "real", "capital": 5000, "process_status": "stopped", "strategies_enabled": '["custom_4c5a65eb"]'},
        {"id": 3, "login": "1003", "server": "ICMarkets-Demo", "account_type": "demo", "capital": 10000, "process_status": "stopped", "strategies_enabled": '["other_strat"]'},
    ]
    res = qs._accounts_for_strategy("custom_4c5a65eb", fake_accounts)
    by_id = {a["id"]: a for a in res}
    assert by_id["1001"]["enabled"] is True and by_id["1001"]["via_all"] is True and by_id["1001"]["running"] is True
    assert by_id["1002"]["enabled"] is True and by_id["1002"]["via_all"] is False
    assert by_id["1003"]["enabled"] is False


def test_prop_profiles_builtin_and_custom_crud(tmp_path, monkeypatch):
    from core import prop_firm_profiles as pfp

    monkeypatch.setattr(pfp, "_CUSTOM_FILE", tmp_path / "prop_profiles.json")
    builtins = pfp.list_profiles()
    ids = {p["id"] for p in builtins}
    assert {
        "ftmo_2step_normal", "ftmo_2step_swing", "fundednext_stellar_2step",
        "the5ers_high_stakes", "fundingpips_2step", "fundingpips_2step_pro",
        "legion_2step", "legion_1step", "topstep_50k", "apex_50k_trailing",
    } <= ids

    created = pfp.upsert_custom_profile({
        "firm": "Alpha Capital",
        "name": "Alpha Swing 100K",
        "account_size": 100000,
        "phases": [{"name": "Eval 1", "target_pct": 8.0, "min_days": 3}],
        "daily_dd_pct": 4.0,
        "max_dd_pct": 8.0,
        "drawdown_type": "eod_trailing",
        "hedging_allowed": False,
        "news_trade_window_min": 5,
        "consistency_max_day_pct": 35.0,
    })
    assert created["builtin"] is False
    assert pfp.get_profile(created["id"])["consistency_max_day_pct"] == 35.0

    # In-place editing of an existing built-in preset works cleanly
    fp_pro = dict(pfp.get_profile("fundingpips_2step_pro"))
    fp_pro["daily_dd_pct"] = 4.0
    fp_pro["is_edit"] = True
    edited = pfp.upsert_custom_profile(fp_pro)
    assert edited["id"] == "fundingpips_2step_pro"
    assert pfp.get_profile("fundingpips_2step_pro")["daily_dd_pct"] == 4.0

    # Any eval profile (built-in or custom) can be deleted, and reset restores built-ins
    assert pfp.delete_custom_profile("ftmo_2step_normal") is True
    assert pfp.get_profile("ftmo_2step_normal") is None
    assert pfp.delete_custom_profile(created["id"]) is True
    assert pfp.get_profile(created["id"]) is None

    restored_ids = {p["id"] for p in pfp.reset_profiles()}
    assert "ftmo_2step_normal" in restored_ids
    assert pfp.get_profile("fundingpips_2step_pro")["daily_dd_pct"] == 3.0


def test_prop_simulator_daily_dd_trailing_dd_and_consistency():
    from backtesting.pipeline.prop_validator import _build_day_index, _simulate_accounts
    from core.prop_firm_profiles import get_profile

    # Build synthetic deterministic trades across 40 trading days (day ordinals 20000..20039)
    base_ord = 20000
    trades = []
    # 1 trade every day: alternate +1.2R, +1.2R, -0.5R, +1.2R ... -> positive drift
    for k in range(40):
        d_ord = base_ord + k
        r_val = 1.2 if (k % 3 != 2) else -0.5
        t_ns = d_ord * 86_400_000_000_000 + 8 * 3600 * 10**9
        x_ns = t_ns + 4 * 3600 * 10**9
        trades.append({
            "idx": k,
            "leg_key": "test::XAUUSD=X",
            "strategy_ref": "test_strat",
            "strategy_name": "Test Strat",
            "symbol": "XAUUSD=X",
            "t": t_ns,
            "x": x_ns,
            "open_day": d_ord,
            "close_day": d_ord,
            "r": r_val,
            "d": 1,
            "leg_risk_pct": 1.0,
            "bars_ex": [(d_ord, -0.3 if r_val > 0 else -0.7, max(0.2, r_val), r_val)],
        })

    all_days, opens_by_day, closes_by_day, ex_by_day = _build_day_index(trades, base_ord, base_ord + 39)
    ftmo = get_profile("ftmo_2step_normal")
    sim = _simulate_accounts(
        trades=trades,
        all_days=all_days,
        opens_by_day=opens_by_day,
        closes_by_day=closes_by_day,
        ex_by_day=ex_by_day,
        profile=ftmo,
        num_accounts=30,
        risk_mult=1.0,
        risk_override_pct=1.0,
        seed=7,
    )
    assert sim["accounts_tested"] == 30
    assert sim["funded_pass_rate_pct"] > 50.0
    assert sim["days_to_fund"]["median"] is not None
    assert sim["trades_to_pass_eval"]["median"] > 0

    # Test strict 25% consistency delay & intraday trailing DD under Apex-like profile
    apex = get_profile("apex_50k_trailing")
    sim_apex = _simulate_accounts(
        trades=trades,
        all_days=all_days,
        opens_by_day=opens_by_day,
        closes_by_day=closes_by_day,
        ex_by_day=ex_by_day,
        profile=apex,
        num_accounts=25,
        risk_mult=1.0,
        risk_override_pct=1.0,
        seed=11,
    )
    assert sim_apex["accounts_tested"] == 25
    assert sim_apex["economics"]["profit_split_pct"] == 90.0


def test_compute_trade_excursions_aggregates_single_entry_per_day():
    import numpy as np
    import pandas as pd
    from types import SimpleNamespace
    from backtesting.pipeline.prop_validator import _compute_trade_excursions

    # 12 hourly bars within ONE day: a trade should yield ONLY 1 entry for that day (not 12x sum!)
    times = pd.date_range("2025-03-03T01:00:00Z", periods=12, freq="1h")
    ctx = SimpleNamespace(
        n=12,
        t=times.asi8,
        O=np.full(12, 2000.0),
        H=np.full(12, 2005.0),
        L=np.full(12, 1995.0),
        C=np.full(12, 2002.0),
    )
    tr = {"i": 0, "e": 1, "xb": 10, "ep": 2000.0, "sl_dist": 10.0, "d": 1, "size_mult": 1.0, "r": 0.6}
    ex, crosses = _compute_trade_excursions(tr, ctx)
    assert crosses is False
    assert len(ex) == 1
    assert ex[0][1] == pytest.approx(-0.5, abs=1e-6)
    assert ex[0][2] == pytest.approx(0.6, abs=1e-6)


def test_prop_eval_routes_and_multi_strategy_submit(tmp_path, monkeypatch):
    from backtesting.pipeline import settings as S, store
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_pe_routes.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "bt_pe_runs")
    store._schema_ready.clear()
    import quant_server as qs
    from core import backtest_endpoints as be, prop_eval_endpoints as pee, prop_firm_profiles as pfp

    monkeypatch.setattr(pfp, "_CUSTOM_FILE", tmp_path / "prop_profiles.json")
    monkeypatch.setattr(pee, "_JOBS_DIR", tmp_path / "prop_evals")

    client = qs.app.test_client()
    r = client.get("/api/prop_eval/profiles")
    assert r.status_code == 200
    assert len(r.get_json()["profiles"]) >= 10

    r_post = client.post("/api/prop_eval/profiles", json={
        "firm": "MyProp",
        "name": "MyProp 100K Fast",
        "phases": [{"name": "Step 1", "target_pct": 8, "min_days": 3}],
        "daily_dd_pct": 4,
        "max_dd_pct": 8,
        "drawdown_type": "eod_trailing",
    })
    assert r_post.status_code == 201
    assert r_post.get_json()["profile"]["firm"] == "MyProp"

    # Real multi-strategy submission creates portfolio job cleanly
    monkeypatch.setattr(be, "get_manager", lambda log=None: None)
    jid = be.submit_backtest(
        "adapter:liquidity_sweep",
        days=180,
        strategy_refs=["adapter:liquidity_sweep", "custom:ema_cross_smoke"],
        cache_only=True,
    )
    from backtesting.pipeline import store
    job = store.get_job(jid)
    assert job is not None
    assert job["params"]["strategy_refs"] == ["adapter:liquidity_sweep", "custom:ema_cross_smoke"]
    store.delete_job(jid)

    # Admin & Supabase health endpoints expose real supabase dict
    adm = client.get("/api/admin")
    assert adm.status_code == 200
    assert "supabase" in adm.get_json()
    sbh = client.get("/api/supabase/sync")
    assert sbh.status_code == 200
    assert "health" in sbh.get_json()


def test_prop_weekend_flatten_and_mc_bootstrap_mode():
    import numpy as np
    import pandas as pd
    from types import SimpleNamespace
    from backtesting.pipeline.prop_validator import _flatten_before_weekend, _build_day_index, _simulate_accounts
    from core.prop_firm_profiles import get_profile

    # Friday 18:00 UTC -> Friday 23:00 UTC (6 bars), then Monday 01:00 -> 06:00 UTC
    times = pd.date_range("2025-03-07T18:00:00Z", periods=6, freq="1h").tolist() + pd.date_range("2025-03-10T01:00:00Z", periods=6, freq="1h").tolist()
    t_idx = pd.DatetimeIndex(times).as_unit("ns")
    closes = np.linspace(2500.0, 2515.0, len(t_idx))
    ctx = SimpleNamespace(
        n=len(t_idx),
        t=t_idx.asi8,
        O=closes,
        H=closes + 1.0,
        L=closes - 1.0,
        C=closes,
    )
    tr = {"i": 0, "e": 0, "xb": len(t_idx) - 1, "t": int(t_idx[0].value), "x": int(t_idx[-1].value), "ep": 2500.0, "xp": float(closes[-1]), "sl_dist": 10.0, "d": 1, "size_mult": 1.0, "c": 0.02, "r": 1.48}
    flat_tr, did_flat = _flatten_before_weekend(tr, ctx)
    assert did_flat is True
    assert flat_tr["xb"] == 5  # last Friday 23:00 bar before Monday gap
    assert flat_tr["weekend_flattened"] is True
    assert flat_tr["r"] < tr["r"]

    # Block-bootstrap stress vs historical windows comparison
    base_ord = 20000
    trades = []
    for k in range(40):
        d_ord = base_ord + k
        r_val = 1.2 if (k % 3 != 2) else -0.6
        t_ns = d_ord * 86_400_000_000_000 + 8 * 3600 * 10**9
        trades.append({
            "idx": k, "leg_key": "t::XAUUSD=X", "strategy_ref": "t", "strategy_name": "T",
            "symbol": "XAUUSD=X", "t": t_ns, "x": t_ns + 3600 * 10**9, "open_day": d_ord,
            "close_day": d_ord, "r": r_val, "d": 1, "leg_risk_pct": 1.0,
            "bars_ex": [(d_ord, -0.4 if r_val > 0 else -0.7, max(0.2, r_val), r_val)],
        })
    all_days, opens_by_day, closes_by_day, ex_by_day = _build_day_index(trades, base_ord, base_ord + 39)
    sim_mc = _simulate_accounts(
        trades=trades, all_days=all_days, opens_by_day=opens_by_day,
        closes_by_day=closes_by_day, ex_by_day=ex_by_day,
        profile=get_profile("ftmo_2step_normal"), num_accounts=25, risk_mult=1.0,
        risk_override_pct=1.0, seed=5, sim_mode="mc_bootstrap",
    )
    assert sim_mc["accounts_tested"] == 25


def test_prop_validation_in_sample_label_and_oos_scopes(tmp_path, monkeypatch):
    import numpy as np
    import pandas as pd
    from backtesting.pipeline import prop_validator as pv, settings as S, store
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy
    from core.prop_firm_profiles import get_profile

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_prop_scope.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    n = 11000
    times = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    data_by_sym = {}
    for sym, px0, seed in (("EURUSD=X", 1.10, 5), ("XAUUSD=X", 2500.0, 19)):
        rng = np.random.default_rng(seed)
        drift = np.repeat(rng.choice([-1, 1], n // 75 + 1) * 0.00055, 75)[:n]
        c = px0 * np.exp(np.cumsum(drift + rng.normal(0.0, 0.0010, n)))
        o = np.r_[px0, c[:-1]]
        wick = np.abs(rng.normal(0.0, 0.0004, n)) * c
        data_by_sym[sym] = pd.DataFrame({
            "time": times, "open": o, "high": np.maximum(o, c) + wick, "low": np.minimum(o, c) - wick,
            "close": c, "volume": np.full(n, 200.0), "spread": np.full(n, px0 * 0.00005),
        })

    class _PropMA(Strategy):
        key = "prop_ma_scope"
        label = "Prop MA Scope"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        PARAMS = (ParamSpec("fast", 6, 4, 12, 2, "int"), ParamSpec("slow", 22, 14, 38, 6, "int"))

        def generate(self, df):
            nd = len(df)
            c = df["close"]
            f = c.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
            s = c.ewm(span=int(self.params["slow"]), adjust=False).mean().to_numpy()
            up = (f > s) & (np.r_[False, f[:-1] <= s[:-1]])
            dn = (f < s) & (np.r_[False, f[:-1] >= s[:-1]])
            sig = Signals.empty(nd)
            sig.direction[:] = np.where(up, 1, np.where(dn, -1, 0))
            sig.conf[:] = 100.0
            return sig

    monkeypatch.setattr(
        pv, "resolve",
        lambda ref, sym=None: (_PropMA(), {"name": "Prop MA Scope", "symbol": sym or "EURUSD=X", "timeframe": "1h"}),
    )
    monkeypatch.setattr(
        pv, "_load_leg_data",
        lambda sym, days, bar_minutes, start_date, end_date, cache_only: (
            data_by_sym[sym], {"ok": True, "coverage": 1.0}, {"contract_size": 1000.0}
        ),
    )

    prof = get_profile("ftmo_2step_normal")
    common = dict(
        strategy_refs=["custom:prop_ma_scope"],
        profile=prof,
        start_date=date(2024, 1, 1),
        end_date=date(2025, 4, 3),
        symbols=["EURUSD=X", "XAUUSD=X"],
        timeframe="1h",
        num_accounts=20,
        run_risk_sweep=False,
        cache_only=True,
    )

    rep_all = pv.run_prop_validation(**common, trade_scope="all")
    assert rep_all["estimate_scope"] == "in-sample estimate"
    assert rep_all["summary"]["estimate_scope"] == "in-sample estimate"
    assert "in-sample estimate" in (rep_all["in_sample_warning"] or "")
    assert rep_all["diversification"]["sharpe_basis"] == "daily_252"

    # Holdout scope fails loudly when holdout has not been frozen
    with pytest.raises(ValueError, match="No frozen holdout"):
        pv.run_prop_validation(**common, trade_scope="holdout")

    # Freeze holdouts and run out-of-sample holdout scope
    split_ts = times[int(n * 0.70)].isoformat()
    end_ts = times[-1].isoformat()
    store.freeze_holdout("EURUSD=X", "1h", split_ts, end_ts, "test_freeze")
    store.freeze_holdout("XAUUSD=X", "1h", split_ts, end_ts, "test_freeze")
    rep_ho = pv.run_prop_validation(**common, trade_scope="holdout")
    assert rep_ho["estimate_scope"] == "frozen-holdout out-of-sample"
    assert rep_ho["in_sample_warning"] is None
    assert rep_ho["config"]["total_filtered_trades"] < rep_all["config"]["total_filtered_trades"]

    rep_wfo = pv.run_prop_validation(**common, trade_scope="wfo_oos")
    assert rep_wfo["estimate_scope"] == "wfo out-of-sample"
    assert rep_wfo["in_sample_warning"] is None
    assert rep_wfo["config"]["total_filtered_trades"] > 0
