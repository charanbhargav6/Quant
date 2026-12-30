"""Tests for the 4-agent closed-loop Strategy Forge, parameter nudger, and SSE endpoints."""

import json
import time


_LOOP1_CODE = '''
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, wilder_atr


class ForgeLoopDemo(Strategy):
    key = "forge_loop_demo"
    TIMEFRAME = "5m"
    MARKET = "crypto"
    INSTRUMENTS = ("BTC-USD",)
    GATE_POLICY = "agnostic"
    PARTIAL_STAGES = []
    EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False, "enforce_kill_zones": False, "min_rr": 1.4, "max_open": 1}
    PARAMS = (
        ParamSpec("z_th", 1.2, 0.8, 3.0, 0.4, "float"),
        ParamSpec("sl_m", 3.2, 2.0, 4.5, 0.4, "float"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.tp_dist = np.full(n, np.nan)
        out.max_hold_bars = np.zeros(n, dtype=int)
        z_th = float(self.params.get("z_th", 1.2))
        sl_m = float(self.params.get("sl_m", 3.2))
        cl = df["close"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        atr = wilder_atr(hi, lo, cl, 14)
        sma = pd.Series(cl).rolling(20, min_periods=20).mean().to_numpy()
        std = pd.Series(cl).rolling(20, min_periods=20).std().to_numpy()
        # Deliberately spams on every bar inside z band when z_th=1.2
        for i in range(30, n):
            if not np.isfinite(std[i]) or std[i] <= 0 or cl[i] <= 0:
                continue
            z = (cl[i] - sma[i]) / std[i]
            if z < -z_th:
                out.direction[i] = 1
                out.conf[i] = 80.0
                out.grade[i] = 3
                rd = max(sl_m * atr[i], 0.0045 * cl[i])
                out.risk_dist[i] = rd
                out.tp_dist[i] = 1.6 * rd
                out.max_hold_bars[i] = 24
            elif z > z_th:
                out.direction[i] = -1
                out.conf[i] = 80.0
                out.grade[i] = 3
                rd = max(sl_m * atr[i], 0.0045 * cl[i])
                out.risk_dist[i] = rd
                out.tp_dist[i] = 1.6 * rd
                out.max_hold_bars[i] = 24
        return out
'''


_LOOP2_CODE = _LOOP1_CODE.replace('ParamSpec("z_th", 1.2', 'ParamSpec("z_th", 2.4')


def _make_btc_bars(n: int = 8000, seed: int = 2026) -> "pd.DataFrame":
    import numpy as np
    import pandas as pd

    rng = np.random.default_rng(seed)
    times = pd.date_range("2025-01-01", periods=n, freq="5min", tz="UTC")
    drift = 0.00025 * np.sin(np.linspace(0, 12 * np.pi, n))
    rets = drift + rng.normal(0.0, 0.0018, n)
    c = 80000.0 * np.exp(np.cumsum(rets))
    o = np.r_[80000.0, c[:-1]]
    h = np.maximum(o, c) + np.abs(rng.normal(0.0, 0.0008, n)) * c
    l = np.minimum(o, c) - np.abs(rng.normal(0.0, 0.0008, n)) * c
    return pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 250.0), "spread": np.full(n, 40.0),
    })


def test_telemetry_and_nudged_default_update(tmp_path, monkeypatch):
    from backtesting.pipeline import data_store as ds, settings as S, store
    from intelligence.strategy_forge import _apply_nudged_defaults_to_code, _gather_symbol_telemetry

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "forge_tel.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    bars = _make_btc_bars(8000)
    monkeypatch.setattr(ds, "load_bars", lambda *a, **k: (bars, {"ok": True}, {"contract_size": 1.0}))

    tel = _gather_symbol_telemetry("BTC-USD", "5m", days=165)
    assert tel["available"] is True
    assert tel["bars_is"] > 5000
    assert tel["median_atr14"] > 0
    assert tel["median_spread"] > 0

    updated = _apply_nudged_defaults_to_code(_LOOP1_CODE, {"z_th": 2.0, "sl_m": 3.6})
    assert 'ParamSpec("z_th", 2,' in updated or 'ParamSpec("z_th", 2.0,' in updated
    assert 'ParamSpec("sl_m", 3.6,' in updated


def test_four_agent_closed_loop_refines_across_iterations(tmp_path, monkeypatch):
    from backtesting.pipeline import data_store as ds, settings as S, store
    from intelligence.strategy_forge import StrategyForgeEngine

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "forge_loop.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    bars = _make_btc_bars(1600)
    monkeypatch.setattr(ds, "load_bars", lambda *a, **k: (bars, {"ok": True}, {"contract_size": 1.0}))

    call_log = []

    def fake_llm(sys_p: str, user_p: str) -> str:
        if "RequirementArchitect" in sys_p:
            call_log.append("architect")
            return json.dumps({
                "strategy_name": "BTC Forge Demo",
                "archetype": "mean_reversion",
                "timeframe": "5m",
                "market": "crypto",
                "instruments": ["BTC-USD"],
                "missing_detected": ["No stop-loss or cooldown specified"],
                "added_safeguards": ["ATR risk_dist floor", "max_hold_bars=24"],
                "clarification_notes": ["Assumed symmetric long/short mean reversion"],
                "plan": {
                    "entry_long": "z < -z_th",
                    "entry_short": "z > z_th",
                    "regime_filter": "ADX cap",
                    "exit_and_risk": "1.6R TP + ATR stop",
                    "cooldown_and_frequency": "20-bar z threshold filtering",
                },
            })
        if "ModelResearcher" in sys_p:
            call_log.append("research")
            return json.dumps({
                "selected_model": "Z-score mean reversion",
                "reusable_crave_components": ["wilder_atr"],
                "regime_coherence_rule": "Keep threshold selective",
                "cost_and_spacing_rule": "risk_dist >= 0.45%",
                "recommended_params": [{"name": "z_th", "default": 2.4, "lo": 1.5, "hi": 3.2, "step": 0.3, "kind": "float", "rationale": "Cut trade noise"}],
                "research_notes": ["IS spread=40"],
            })
        if "SystemAuditor" in sys_p:
            call_log.append("audit")
            return json.dumps({
                "algorithm_findings": ["Tight z_th=1.2 overtrades"] if "z_th\", 1.2" in user_p else [],
                "strengths": ["Causal rolling stats", "Live parity ok"],
                "next_loop_fix": "Raise z_th >= 2.2 to cut noise trades" if "z_th\", 1.2" in user_p else "",
            })
        # StrategyBuilder calls
        if "CRITICAL FEEDBACK FROM PREVIOUS" in user_p:
            call_log.append("build_loop2")
            return _LOOP2_CODE
        call_log.append("build_loop1")
        return _LOOP1_CODE

    events = []
    res = StrategyForgeEngine().forge(
        "Mean revert BTC on 5m z-score extremes",
        name="BTC Forge Demo",
        timeframe="5m",
        market="crypto",
        instruments=["BTC-USD"],
        max_loops=2,
        on_event=lambda st, d: events.append(st),
        llm_fn=fake_llm,
    )

    assert res["ok"] is True
    assert res["loops_executed"] == 2
    assert "build_loop1" in call_log and "build_loop2" in call_log
    assert call_log.index("architect") < call_log.index("research") < call_log.index("build_loop1")
    for required_stage in ("forge_start", "architect_done", "research_done", "loop_start", "test_done", "audit_done", "forge_done"):
        assert required_stage in events
    assert res["best_is_eval"]["ran"] is True
    assert len(res["best_is_eval"]["nudge_trials"]) >= 2


def test_quant_server_forge_async_and_stream_endpoints(monkeypatch):
    import quant_server
    from intelligence import strategy_forge

    fake_res = {
        "ok": True,
        "name": "Stream Demo",
        "class_name": "StreamDemo",
        "code": _LOOP2_CODE,
        "live_parity": True,
        "architect": {"archetype": "mean_reversion"},
        "research": {"selected_model": "z-score"},
        "telemetry": {"available": False},
        "best_iteration": 1,
        "best_is_eval": {"ran": False},
        "best_audit": {"verdict": "READY", "score": 85, "checks": []},
        "iterations": [],
        "loops_executed": 1,
        "elapsed_s": 0.1,
    }

    monkeypatch.setattr(
        strategy_forge,
        "get_strategy_forge",
        lambda: type(
            "FakeForge",
            (),
            {
                "forge": lambda self, src, on_event=None, **kw: (
                    on_event and on_event("architect_done", {"plan": {"archetype": "mean_reversion"}, "timeframe": "5m"}),
                    on_event and on_event("forge_done", {"result": fake_res}),
                    fake_res,
                )[-1]
            },
        )(),
    )

    client = quant_server.app.test_client()
    r = client.post("/api/strategies/forge_async", json={"source": "Buy dips on BTC 5m", "timeframe": "5m", "max_loops": 2})
    assert r.status_code == 202
    run_id = r.get_json()["run_id"]

    for _ in range(30):
        st = client.get(f"/api/strategies/forge_status/{run_id}").get_json()
        if st["status"] in ("completed", "failed"):
            break
        time.sleep(0.05)

    assert st["status"] == "completed"
    assert st["result"]["best_audit"]["verdict"] == "READY"

    stream_resp = client.get(f"/api/strategies/forge_stream/{run_id}")
    assert stream_resp.status_code == 200
    assert '"stage": "completed"' in stream_resp.get_data(as_text=True)


def test_monotonic_rollback_and_online_research(tmp_path, monkeypatch):
    from unittest.mock import patch
    from backtesting.pipeline import data_store as ds, settings as S, store
    from intelligence import strategy_forge as sf

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "forge_mono.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    assert sf._normalize_forge_instruments(["EURUSD", "gold"], "auto") == ["EURUSD=X", "XAUUSD=X"]
    assert sf._normalize_forge_instruments(["BTCUSDT"], "crypto") == ["BTC-USD"]

    class _FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def json(self):
            return self._payload

    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    arx_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        '<entry><title>Liquidity Sweep Momentum</title><id>https://arxiv.org/abs/2501.00001</id><summary>Equal highs test.</summary></entry>'
        '</feed>'
    )
    with patch("intelligence.strategy_forge.requests.post", return_value=_FakeResp(200, {"results": [{"title": "Quantpedia EQH", "url": "https://quantpedia.com/eqh", "content": "Sweep filter"}]})), \
         patch("intelligence.strategy_forge.requests.get", return_value=_FakeResp(200, text=arx_xml)):
        res_on = sf._fetch_online_quant_research("equal highs liquidity sweep", "liquidity_sweep", "EURUSD=X")
    assert res_on["ran"] is True and len(res_on["sources"]) == 2

    bars = _make_btc_bars(1600)
    monkeypatch.setattr(ds, "load_bars", lambda *a, **k: (bars, {"ok": True}, {"contract_size": 1.0}))
    orig_tel = sf._gather_symbol_telemetry("BTC-USD", "5m", days=165)
    assert orig_tel["available"] is True and "is_df" in orig_tel
    monkeypatch.setattr(sf, "_gather_symbol_telemetry", lambda *a, **k: orig_tel)

    # Verify loop keeps best candidate and triggers CLEAN REWRITE MODE after 2 regressions
    prompts_seen = []

    def fake_llm_regress(sys_p: str, user_p: str) -> str:
        if "RequirementArchitect" in sys_p:
            return json.dumps({"strategy_name": "RegressTest", "archetype": "breakout", "timeframe": "5m", "market": "crypto", "instruments": ["BTC-USD"], "plan": {"entry_long": "x"}})
        if "ModelResearcher" in sys_p:
            return json.dumps({"selected_model": "breakout", "recommended_params": []})
        if "SystemAuditor" in sys_p:
            return json.dumps({"algorithm_findings": ["High risk"], "next_loop_fix": "Fix syntax"})
        prompts_seen.append(user_p)
        if len(prompts_seen) == 1:
            return _LOOP1_CODE  # valid AST & causal
        if len(prompts_seen) <= 4:
            return "def invalid python((("  # deliberate regression in loop 2 (all 3 repair tries)
        return _LOOP2_CODE

    # Run with max_loops=3; loop 1 passes ok=True, loop 2 regresses (bad syntax) -> best_iteration stays 1 or reverts!
    res = sf.StrategyForgeEngine().forge("Breakout test", timeframe="5m", instruments=["BTC-USD"], max_loops=3, llm_fn=fake_llm_regress)
    assert res["ok"] is True
    assert res["best_iteration"] == 1 or any(it.get("reverted_to_best") for it in res["iterations"])


def test_forge_swap_sign_holdout_alignment_sandbox_and_trial_logging(tmp_path, monkeypatch):
    """Regression suite covering Forge swap sign, frozen holdout alignment, sandbox exec, DSR trials, and UI XSS."""
    import pathlib
    import pandas as pd
    from backtesting.pipeline import data_store as ds, settings as S, store
    from intelligence import strategy_forge as sf

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "forge_reg.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    # 1) Frozen holdout discipline: IS telemetry never overlaps holdout_start and fails closed if window is past holdout_start
    bars = _make_btc_bars(1500)
    monkeypatch.setattr(ds, "load_bars", lambda *a, **k: (bars, {"ok": True}, {"contract_size": 1.0}))
    t_freeze = pd.to_datetime(bars["time"], utc=True).iloc[900].isoformat()
    t_end = pd.to_datetime(bars["time"], utc=True).iloc[-1].isoformat()
    store.freeze_holdout("BTC-USD", "5m", t_freeze, t_end, "test_job")

    tel_ok = sf._gather_symbol_telemetry("BTC-USD", "5m", days=165)
    assert tel_ok["available"] is True
    assert len(tel_ok["is_df"]) == 900
    assert pd.to_datetime(tel_ok["is_df"]["time"], utc=True).max() < pd.Timestamp(t_freeze)

    late_bars = bars.iloc[920:].reset_index(drop=True)
    monkeypatch.setattr(ds, "load_bars", lambda *a, **k: (late_bars, {"ok": True}, {"contract_size": 1.0}))
    tel_late = sf._gather_symbol_telemetry("BTC-USD", "5m", days=30)
    assert tel_late["available"] is False and "is_df" not in tel_late

    # 2) Swap sign regression: long hold across multiple days under ECN BTC swap (-0.03 R/day -> +0.03 R/day cost)
    long_hold_code = '''
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class LongHoldSwapForge(Strategy):
    key = "long_hold_swap_forge"
    TIMEFRAME = "1h"
    MARKET = "crypto"
    INSTRUMENTS = ("BTC-USD",)
    GATE_POLICY = "agnostic"
    PARAMS = (ParamSpec("hold", 72, 48, 96, 24, "int"),)
    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        out.tp_dist = np.full(n, np.nan)
        out.max_hold_bars = np.full(n, float(self.params["hold"]))
        for idx in (10, 120, 240):
            if idx < n - 80:
                out.direction[idx] = 1
                out.conf[idx] = 90.0
                out.grade[idx] = 3
                out.risk_dist[idx] = float(df["close"].iloc[idx]) * 0.15
                out.tp_dist[idx] = float(df["close"].iloc[idx]) * 0.40
        return out
'''
    h1_bars = _make_btc_bars(400)
    h1_bars["time"] = pd.date_range("2025-01-01", periods=400, freq="1h", tz="UTC")
    tel_h1 = {
        "available": True, "symbol": "BTC-USD", "timeframe": "1h", "bar_minutes": 60,
        "is_days": 16.0, "is_range": "2025-01-01 -> 2025-01-17", "is_df": h1_bars,
    }

    zero_prof = S.get_friction_profile("BTC-USD", "zero")
    ecn_prof = S.get_friction_profile("BTC-USD", "ecn")
    orig_get_prof = S.get_friction_profile

    monkeypatch.setattr(S, "get_friction_profile", lambda sym, prof="ecn": {**zero_prof, "commission_per_lot": 0.0, "slippage_frac": 0.0})
    ev_zero = sf._evaluate_and_nudge_on_is(long_hold_code, "LongHoldSwapForge", "BTC-USD", tel_h1, lineage_id="lin_swap_0", iteration=1)

    monkeypatch.setattr(S, "get_friction_profile", lambda sym, prof="ecn": {**ecn_prof, "commission_per_lot": 0.0, "slippage_frac": 0.0})
    ev_ecn = sf._evaluate_and_nudge_on_is(long_hold_code, "LongHoldSwapForge", "BTC-USD", tel_h1, lineage_id="lin_swap_ecn", iteration=1)
    monkeypatch.setattr(S, "get_friction_profile", orig_get_prof)

    assert ev_ecn["baseline_metrics"]["avg_cost_r"] > ev_zero["baseline_metrics"]["avg_cost_r"]
    assert ev_ecn["baseline_metrics"]["expectancy_r"] < ev_zero["baseline_metrics"]["expectancy_r"]

    # 3) DSR trial logging under Forge lineage_id & /api/strategies/upload_code lineage preservation
    assert ev_ecn["forge_trials_logged"] >= 3
    assert store.count_trials("lin_swap_ecn") >= 3

    import quant_server as qs
    import core.strategy_registry as reg
    monkeypatch.setattr(reg, "STRATEGIES_FILE", tmp_path / "strats.json")
    monkeypatch.setattr(reg, "LEGACY_CANDIDATES_FILE", tmp_path / "cands.json")
    monkeypatch.setattr(qs, "_trigger_new_strategy_council_and_telegram", lambda *a, **k: None)
    client = qs.app.test_client()
    r_up = client.post("/api/strategies/upload_code", json={
        "name": "SwapForgeSaved", "code": long_hold_code, "run_backtest": False, "lineage_id": "lin_swap_ecn",
    })
    assert r_up.status_code == 201
    saved = r_up.get_json()
    saved_py = pathlib.Path(saved["py_file"])
    try:
        assert reg.get_strategy(saved["id"])["lineage_id"] == "lin_swap_ecn"
    finally:
        saved_py.unlink(missing_ok=True)

    # 4) Subprocess sandbox isolation check: AST gate rejects import os, AND real runtime subprocess strips CRAVE_API_TOKEN
    monkeypatch.setenv("CRAVE_API_TOKEN", "forge-sandbox-secret")
    leak_probe = _LOOP1_CODE.replace(
        "def generate(self, df: pd.DataFrame) -> Signals:",
        "def generate(self, df: pd.DataFrame) -> Signals:\n        import os\n        assert os.environ.get('CRAVE_API_TOKEN') is None",
    )
    from backtesting.pipeline.code_validator import validate_strategy_code, run_strategy_in_sandbox
    assert not validate_strategy_code(leak_probe).ok
    env_runtime_probe = _LOOP1_CODE.replace(
        "def generate(self, df: pd.DataFrame) -> Signals:",
        "def generate(self, df: pd.DataFrame) -> Signals:\n        import os\n"
        "        if os.environ.get('CRAVE_API_TOKEN') is not None:\n"
        "            raise RuntimeError('CRAVE_API_TOKEN leaked into sandbox')\n"
        "        try:\n            open('should_not_write.txt', 'w').write('x')\n            raise RuntimeError('write allowed')\n"
        "        except PermissionError:\n            pass",
    )
    sbx_out = run_strategy_in_sandbox(env_runtime_probe, bars.iloc[:80].reset_index(drop=True), timeout_s=20.0)
    assert len(sbx_out["direction"]) == 80

    # 5) sensHeatmap XSS escaping verification
    bt_js = (pathlib.Path(__file__).resolve().parents[1] / "dashboard" / "js" / "pages" / "backtest-page.js").read_text(encoding="utf-8")
    assert "esc(hm.labels1[i])" in bt_js and "esc(v)" in bt_js
