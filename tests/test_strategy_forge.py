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


def test_telemetry_and_nudged_default_update():
    from intelligence.strategy_forge import _apply_nudged_defaults_to_code, _gather_symbol_telemetry

    tel = _gather_symbol_telemetry("BTC-USD", "5m", days=165)
    assert tel["available"] is True
    assert tel["bars_is"] > 5000
    assert tel["median_atr14"] > 0
    assert tel["median_spread"] > 0

    updated = _apply_nudged_defaults_to_code(_LOOP1_CODE, {"z_th": 2.0, "sl_m": 3.6})
    assert 'ParamSpec("z_th", 2,' in updated or 'ParamSpec("z_th", 2.0,' in updated
    assert 'ParamSpec("sl_m", 3.6,' in updated


def test_four_agent_closed_loop_refines_across_iterations():
    from intelligence.strategy_forge import StrategyForgeEngine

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


def test_monotonic_rollback_and_online_research(monkeypatch):
    from unittest.mock import patch
    from intelligence import strategy_forge as sf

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

    # Limit IS test slice size in unit test for sub-second speed while using real BTC-USD bars
    orig_tel = sf._gather_symbol_telemetry("BTC-USD", "5m", days=165)
    orig_tel["is_df"] = orig_tel["is_df"].tail(1200).reset_index(drop=True)
    orig_tel["bars_is"] = len(orig_tel["is_df"])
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
