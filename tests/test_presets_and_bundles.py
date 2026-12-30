"""Tests for Option B: MT5 .set parser, multi-strategy bundler, MQL5 converter hooks,
per-asset presets/timeframes, per-asset live promotion, and Flask API endpoints.
"""
import base64
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from core import set_parser, strategy_registry
from intelligence import strategy_converter


# ── 1. .set Parser Tests ──────────────────────────────────────────────────────

def test_parse_set_utf16_and_optimization_ranges():
    raw = (
        "; MT5 exported preset\r\n"
        "InpPeriod=14||10||2||30||Y\r\n"
        "InpAtrMult=2.25||1.5||0.25||3.5||N\r\n"
        "UseFilter=true\r\n"
        "MagicNumber=999111\r\n"
    ).encode("utf-16")
    res = set_parser.parse_set_text(raw, filename="MyEA_GOLD_M15.set")
    assert res["symbol_guess"] == "XAUUSD=X"
    assert res["timeframe_guess"] == "15m"
    assert res["params"]["InpPeriod"] == 14
    assert res["params"]["InpAtrMult"] == 2.25
    assert res["params"]["UseFilter"] is True
    assert res["ranges"]["InpPeriod"] == {"start": 10, "step": 2, "stop": 30, "optimize": True}
    assert res["ranges"]["InpAtrMult"]["optimize"] is False


def test_parse_set_base64_and_bomless_utf16le():
    raw = "period=21\r\ntimeframe=PERIOD_M5\r\nsymbol=GBPUSDm\r\n".encode("utf-16-le")
    b64 = base64.b64encode(raw).decode("ascii")
    res = set_parser.parse_set_text(b64, filename="gbp_preset.set", is_base64=True)
    assert res["symbol_guess"] == "GBPUSD=X"
    assert res["timeframe_guess"] == "5m"
    assert res["params"]["period"] == 21


def test_diff_preset_keys_matches_and_flags_unmatched():
    preset = {"InpPeriod": 20, "atr_mult": 2.5, "MagicNumber": 12345, "ShowPanel": True}
    diff = set_parser.diff_preset_keys(preset, ["period", "atr_mult", "er_min"])
    assert diff["matched"] == {"period": 20, "atr_mult": 2.5}
    assert sorted(diff["unmatched"]) == ["MagicNumber", "ShowPanel"]


def test_extract_mql5_inputs():
    mql = """
    input int InpFast = 10; // fast EMA
    sinput double InpRiskPct = 1.5;
    input bool InpUseTrend = true;
    """
    inputs = set_parser.extract_mql5_inputs(mql)
    names = [x["name"] for x in inputs]
    assert names == ["InpFast", "InpRiskPct", "InpUseTrend"]
    assert inputs[0]["default"] == 10
    assert inputs[1]["default"] == 1.5
    assert inputs[2]["default"] is True


# ── 2. Multi-Strategy & Folder Bundler Tests ──────────────────────────────────

def test_group_files_mq5_with_4_sets():
    files = [
        {"name": "MyEA.mq5", "path": "ea/MyEA.mq5", "text": "void OnTick() {}"},
        {"name": "MyEA_GOLD_M15.set", "path": "ea/MyEA_GOLD_M15.set", "text": ""},
        {"name": "MyEA_GBPUSD_M5.set", "path": "ea/MyEA_GBPUSD_M5.set", "text": ""},
        {"name": "MyEA_EURUSD_H1.set", "path": "ea/MyEA_EURUSD_H1.set", "text": ""},
        {"name": "MyEA_BTCUSD_H4.set", "path": "ea/MyEA_BTCUSD_H4.set", "text": ""},
    ]
    res = set_parser.group_uploaded_files(files)
    assert res["counts"]["bundles"] == 1
    assert res["counts"]["presets"] == 4
    b = res["bundles"][0]
    assert b["source_kind"] == "mql5"
    assert b["logic_files"] == ["ea/MyEA.mq5"]
    assert len(b["preset_files"]) == 4


def test_group_files_multi_strategy_folder():
    files = [
        {
            "name": "alpha_trend.py",
            "path": "pack/alpha_trend.py",
            "text": "from indicators_common import ema\nclass AlphaTrend(Strategy):\n    def generate(self, df): pass",
        },
        {"name": "indicators_common.py", "path": "pack/indicators_common.py", "text": "def ema(x, n): return x"},
        {"name": "beta_mr.pine", "path": "pack/beta_mr.pine", "text": "strategy('beta')"},
        {
            "name": "gamma_ea.mq5",
            "path": "pack/gamma_ea.mq5",
            "text": '#include "gamma_filters.mqh"\nvoid OnTick() {}',
        },
        {"name": "gamma_filters.mqh", "path": "pack/gamma_filters.mqh", "text": "bool ok() { return true; }"},
        {"name": "gamma_XAU_M15.set", "path": "pack/gamma_XAU_M15.set", "text": ""},
        {"name": "gamma_EUR_H1.set", "path": "pack/gamma_EUR_H1.set", "text": ""},
    ]
    res = set_parser.group_uploaded_files(files)
    assert res["counts"]["bundles"] == 3
    by_primary = {b["logic_files"][0]: b for b in res["bundles"]}
    assert "pack/indicators_common.py" in by_primary["pack/alpha_trend.py"]["logic_files"]
    assert by_primary["pack/beta_mr.pine"]["source_kind"] == "pinescript"
    assert "pack/gamma_filters.mqh" in by_primary["pack/gamma_ea.mq5"]["logic_files"]
    assert sorted(by_primary["pack/gamma_ea.mq5"]["preset_files"]) == [
        "pack/gamma_EUR_H1.set",
        "pack/gamma_XAU_M15.set",
    ]


# ── 3. MQL5 Converter Prompt Tests ────────────────────────────────────────────

def test_mql5_detection_and_preset_keys_in_prompt():
    src = "#property copyright\ninput int InpLen = 14;\nvoid OnTick() { iCustom(NULL, 0, 'X'); }"
    assert strategy_converter._detect_source_kind(src, "auto") == "mql5"
    captured = {}

    def fake_llm(sys_p, user_p):
        captured["user"] = user_p
        return "invalid"

    strategy_converter.convert_strategy_to_crave(
        src, name="TestEA", source_kind="auto", preset_keys=["InpLen", "TrailMult"], llm_fn=fake_llm, max_repairs=0
    )
    assert "MQL5 FAITHFUL-PORT CONTRACT" in captured["user"]
    assert "TrailMult" in captured["user"]
    assert "iCustom()" in captured["user"]


# ── 4. Registry Per-Asset Presets & Timeframes ────────────────────────────────

def _use_tmp_registry(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(strategy_registry, "STRATEGIES_FILE", tmp_path / "strategies.json")
    monkeypatch.setattr(strategy_registry, "LEGACY_CANDIDATES_FILE", tmp_path / "strategy_candidates.json")
    monkeypatch.setattr(strategy_registry, "CUSTOM_STRAT_DIR", tmp_path / "custom")
    (tmp_path / "custom").mkdir(parents=True, exist_ok=True)
    return tmp_path / "custom"


def test_registry_per_symbol_promotion_and_timeframe(monkeypatch, tmp_path):
    _use_tmp_registry(monkeypatch, tmp_path)
    strategy_registry.add_strategy({
        "id": "custom_multi",
        "name": "Multi Preset EA",
        "adapter": "custom:custom_multi",
        "timeframe": "1h",
        "enabled": True,
        "live_ready": False,
        "params_by_symbol": {
            "XAUUSD=X": {"timeframe": "15m", "params": {"period": 14}, "enabled": True, "live_ready": True},
            "GBPUSD=X": {"timeframe": "5m", "params": {"period": 28}, "enabled": True, "live_ready": False},
        },
    })

    # Per-asset timeframes match exact preset configs
    s = strategy_registry.get_strategy("custom_multi")
    assert strategy_registry.get_symbol_timeframe(s, "XAUUSD=X") == "15m"
    assert strategy_registry.get_symbol_timeframe(s, "GBPUSD=X") == "5m"
    assert strategy_registry.get_symbol_timeframe(s, "GOLD") == "15m"

    # Per-asset live_ready gate allows ONLY XAUUSD=X, blocks GBPUSD=X
    assert strategy_registry.is_live_ready("custom_multi", "XAUUSD=X") is True
    assert strategy_registry.is_live_ready("custom_multi", "GBPUSD=X") is False
    assert strategy_registry.is_live_ready("custom_multi") is True

    assert [x["id"] for x in strategy_registry.get_strategies_for_symbol("XAUUSD=X", only_active=True)] == ["custom_multi"]
    assert strategy_registry.get_strategies_for_symbol("GBPUSD=X", only_active=True) == []

    # Upsert 3rd asset preset & verify delete leaves others intact
    strategy_registry.upsert_symbol_preset("custom_multi", "BTCUSD", {"timeframe": "1h", "params": {"period": 10}})
    s2 = strategy_registry.get_strategy("custom_multi")
    assert "BTCUSDT" in s2["params_by_symbol"]
    assert s2["params_by_symbol"]["BTCUSDT"]["live_ready"] is False
    strategy_registry.delete_symbol_preset("custom_multi", "BTCUSDT")
    s3 = strategy_registry.get_strategy("custom_multi")
    assert "BTCUSDT" not in s3["params_by_symbol"]
    assert s3["params_by_symbol"]["XAUUSD=X"]["live_ready"] is True


def test_resolve_uses_per_symbol_params_and_timeframe(monkeypatch, tmp_path):
    from backtesting.pipeline import strategies as strat_mod

    custom_dir = _use_tmp_registry(monkeypatch, tmp_path)
    strat_code = """
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class DummyPresetStrat(Strategy):
    key = "dummy_preset"
    TIMEFRAME = "1h"
    INSTRUMENTS = ("XAUUSD=X", "GBPUSD=X")
    PARAMS = (ParamSpec("period", 10, 5, 50, 1, "int"),)
    def generate(self, df: pd.DataFrame) -> Signals:
        return Signals.empty(len(df))
"""
    (custom_dir / "custom_res1.py").write_text(strat_code, encoding="utf-8")
    strategy_registry.add_strategy({
        "id": "custom_res1",
        "name": "Dummy Preset",
        "adapter": "custom:custom_res1",
        "timeframe": "1h",
        "params": {"period": 10},
        "params_by_symbol": {
            "XAUUSD=X": {"timeframe": "15m", "params": {"period": 14}, "enabled": True, "live_ready": True},
            "GBPUSD=X": {"timeframe": "5m", "params": {"period": 30}, "enabled": True, "live_ready": False},
        },
    })

    monkeypatch.setattr(strat_mod, "_registry_def", lambda sid: strategy_registry.get_strategy(sid))
    # Place temporary file in strategies_custom/ (cleaned in finally) so real strat_mod.resolve() executes end-to-end
    custom_file = Path(__file__).resolve().parents[1] / "backtesting" / "strategies_custom" / "custom_res1.py"
    custom_file.write_text(strat_code, encoding="utf-8")
    try:
        st_gold, inf_gold = strat_mod.resolve("custom:custom_res1", "XAUUSD=X")
        st_gbp, inf_gbp = strat_mod.resolve("custom:custom_res1", "GBPUSD=X")
        assert st_gold.params["period"] == 14
        assert inf_gold["timeframe"] == "15m"
        assert st_gold.TIMEFRAME == "15m"
        assert st_gbp.params["period"] == 30
        assert inf_gbp["timeframe"] == "5m"
        assert st_gbp.TIMEFRAME == "5m"
    finally:
        custom_file.unlink(missing_ok=True)


# ── 5. Flask API Endpoint Tests ───────────────────────────────────────────────

def test_flask_preset_and_promote_endpoints(monkeypatch, tmp_path):
    import quant_server as qs

    custom_dir = _use_tmp_registry(monkeypatch, tmp_path)
    py_path = custom_dir / "custom_api1.py"
    strat_code = """
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class ApiPresetStrat(Strategy):
    key = "api_preset"
    TIMEFRAME = "1h"
    INSTRUMENTS = ("XAUUSD=X", "GBPUSD=X")
    PARAMS = (
        ParamSpec("period", 10, 5, 50, 1, "int"),
        ParamSpec("mult", 2.0, 1.0, 4.0, 0.25, "float"),
    )
    def generate(self, df: pd.DataFrame) -> Signals:
        return Signals.empty(len(df))
"""
    py_path.write_text(strat_code, encoding="utf-8")
    strategy_registry.add_strategy({
        "id": "custom_api1",
        "name": "API Preset EA",
        "adapter": "custom:custom_api1",
        "py_file": str(py_path),
        "timeframe": "1h",
        "enabled": True,
        "live_ready": False,
        "params_by_symbol": {
            "XAUUSD=X": {"timeframe": "15m", "params": {"period": 14}, "enabled": True, "live_ready": False},
            "GBPUSD=X": {"timeframe": "5m", "params": {"period": 20}, "enabled": True, "live_ready": False},
        },
    })

    client = qs.app.test_client()

    # parse_presets
    r = client.post("/api/strategies/parse_presets", json={
        "strategy_id": "custom_api1",
        "files": [{"name": "EA_GOLD_M15.set", "content": "InpPeriod=14\nmult=2.5\nMagic=1\n"}],
    })
    assert r.status_code == 200
    pd_data = r.get_json()
    assert pd_data["presets"][0]["symbol_guess"] == "XAUUSD=X"
    assert pd_data["presets"][0]["timeframe_guess"] == "15m"
    assert pd_data["presets"][0]["matched_params"] == {"period": 14, "mult": 2.5}
    assert pd_data["presets"][0]["unmatched_keys"] == ["Magic"]

    # group_files
    r_g = client.post("/api/strategies/group_files", json={
        "files": [
            {"name": "EA.mq5", "path": "EA.mq5", "content": "void OnTick(){}"},
            {"name": "EA_GOLD.set", "path": "EA_GOLD.set", "content": ""},
            {"name": "EA_GBPUSD.set", "path": "EA_GBPUSD.set", "content": ""},
        ]
    })
    assert r_g.status_code == 200
    assert r_g.get_json()["counts"]["presets"] == 2

    # Per-asset promote_live: ONLY XAUUSD=X has completed ROBUST + holdout PASS + matching code_hash/params 15m job
    import hashlib as _hl
    from backtesting.pipeline import strategies as _bt_strat
    st_gold_inst, _ = _bt_strat.build_sandboxed_strategy_from_source(
        strat_code, symbol="XAUUSD=X", params={"period": 14, "mult": 2.0}, filename=str(py_path), fallback_key="custom_api1"
    )
    gold_code_hash = _hl.sha256(type(st_gold_inst).__qualname__.encode("utf-8")).hexdigest()[:16]
    fake_jobs = [
        {
            "id": "job_gold_15m",
            "strategy_ref": "custom_api1",
            "symbol": "XAUUSD=X",
            "status": "completed",
            "verdict": "ROBUST",
            "params": {"timeframe": "15m"},
            "summary": {"live_parity": True, "holdout_status": "PASS"},
            "provenance": {
                "live_parity": True,
                "timeframe": "15m",
                "code_hash": gold_code_hash,
                "resolved_strategy_params": dict(st_gold_inst.params),
            },
        }
    ]
    # Also ensure promote_live checks real custom_api1 file in strategies_custom/ when resolving code_hash
    real_custom_file = Path(__file__).resolve().parents[1] / "backtesting" / "strategies_custom" / "custom_api1.py"
    real_custom_file.write_text(strat_code, encoding="utf-8")
    try:
        with patch("backtesting.pipeline.store.list_jobs", return_value=fake_jobs):
            rg = client.post("/api/strategies/custom_api1/promote_live", json={"symbol": "XAUUSD=X"})
            assert rg.status_code == 200
            assert rg.get_json()["live_ready"] is True

            rb = client.post("/api/strategies/custom_api1/promote_live", json={"symbol": "GBPUSD=X"})
            assert rb.status_code == 422

        # Job missing holdout_status == "PASS" must be blocked (422)
        fake_no_ho = [{**fake_jobs[0], "summary": {"live_parity": True, "holdout_status": "NOT_EVALUATED"}}]
        with patch("backtesting.pipeline.store.list_jobs", return_value=fake_no_ho):
            assert client.post("/api/strategies/custom_api1/promote_live", json={"symbol": "XAUUSD=X"}).status_code == 422
    finally:
        real_custom_file.unlink(missing_ok=True)

    assert strategy_registry.is_live_ready("custom_api1", "XAUUSD=X") is True
    assert strategy_registry.is_live_ready("custom_api1", "GBPUSD=X") is False

    # PATCH timeframe on live XAUUSD=X resets ONLY XAUUSD=X
    rp = client.patch("/api/strategies/custom_api1/presets/XAUUSD=X", json={"timeframe": "30m"})
    assert rp.status_code == 200
    assert rp.get_json()["reset_live_ready"] is True
    assert strategy_registry.is_live_ready("custom_api1", "XAUUSD=X") is False

    # Add 3rd preset via .set upload
    ra = client.post("/api/strategies/custom_api1/presets", json={
        "filename": "EA_EURUSD_M15.set",
        "set_content": "InpPeriod=18\nmult=1.75\nExtra=99\n",
    })
    assert ra.status_code == 201
    ad = ra.get_json()
    assert ad["symbol"] == "EURUSD=X"
    assert ad["timeframe"] == "15m"
    assert ad["unmatched_keys"] == ["Extra"]

    # DELETE preset leaves others untouched
    rd = client.delete("/api/strategies/custom_api1/presets/EURUSD=X")
    assert rd.status_code == 200
    assert "EURUSD=X" not in rd.get_json()["strategy"]["params_by_symbol"]
    assert "GBPUSD=X" in rd.get_json()["strategy"]["params_by_symbol"]


def test_converter_rejects_instruments_point_inference():
    bad_code = '''
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class BadPointStrat(Strategy):
    TIMEFRAME = "1h"
    INSTRUMENTS = ("GBPUSD=X", "XAUUSD=X")
    GATE_POLICY = "agnostic"
    EXECUTION_RULES = {"use_bias": False, "use_mtf": False, "use_legacy_gates": False}
    PARAMS = (ParamSpec("len", 5, 2, 20, 1, "int"),)
    def generate(self, df: pd.DataFrame) -> Signals:
        out = Signals.empty(len(df))
        pt = 0.01 if "XAU" in str(self.INSTRUMENTS) else 0.0001
        out.direction[-1] = 1
        out.conf[-1] = 75.0
        out.grade[-1] = 2
        out.risk_dist[-1] = pt * 10
        return out
'''
    ver = strategy_converter.verify_generated_strategy(bad_code, timeframe="1h")
    assert ver["ok"] is False
    assert "self.INSTRUMENTS" in ver["error"]

