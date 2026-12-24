"""Batch 1 audit proof tests (strict xfail on unfixed code; Step 0.4a)."""
import json
import numpy as np
import pandas as pd
import pytest

from backtesting.pipeline import settings as S, store
from backtesting.pipeline.code_validator import validate_strategy_code
from backtesting.pipeline.strategies import Signals, Strategy, causality_check
from backtesting.pipeline.strategy_lint import has_blocking_issues, lint_strategy_source


@pytest.fixture()
def tmp_bt_store(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_audit.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    return tmp_path


# ── 1.6: code_validator.py AST bypasses & strategy_lint.py gaps ─────────────
@pytest.mark.xfail(strict=True, reason="audit 1.6: code_validator allows dunder reads/subclasses RCE")
def test_1_6_code_validator_blocks_dunder_subclasses():
    code = """
from backtesting.pipeline.strategies import Strategy, Signals
class S(Strategy):
    def generate(self, df):
        objs = ().__class__.__base__.__subclasses__()
        return Signals.empty(len(df))
"""
    vr = validate_strategy_code(code)
    assert not vr.ok


@pytest.mark.xfail(strict=True, reason="audit 1.6: code_validator allows importing blocked names from allowed modules")
def test_1_6_code_validator_blocks_importfrom_runner_os():
    code = """
from backtesting.pipeline.strategies import Strategy, Signals
from backtesting.pipeline.runner import os as my_os
class S(Strategy):
    def generate(self, df):
        return Signals.empty(len(df))
"""
    vr = validate_strategy_code(code)
    assert not vr.ok


@pytest.mark.xfail(strict=True, reason="audit 1.6: code_validator allows unsafe pandas I/O / pickle imports")
def test_1_6_code_validator_blocks_pandas_read_pickle():
    code = """
from backtesting.pipeline.strategies import Strategy, Signals
from pandas import read_pickle
class S(Strategy):
    def generate(self, df):
        return Signals.empty(len(df))
"""
    vr = validate_strategy_code(code)
    assert not vr.ok


@pytest.mark.xfail(strict=True, reason="audit 1.6: code_validator allows __builtins__ + getattr escape")
def test_1_6_code_validator_blocks_builtins_getattr():
    code = """
from backtesting.pipeline.strategies import Strategy, Signals
class S(Strategy):
    def generate(self, df):
        imp = getattr(__builtins__, 'get', None) or __builtins__['__import__']
        m = imp('o' + 's')
        return Signals.empty(len(df))
"""
    vr = validate_strategy_code(code)
    assert not vr.ok


@pytest.mark.xfail(strict=True, reason="audit 1.6: strategy_lint misses np.roll(arr, -1) and dynamic shift(-k)")
@pytest.mark.parametrize("snippet", [
    "import numpy as np\nx = np.roll(df['close'].to_numpy(), -1)\n",
    "k = -1\nx = df['close'].shift(k)\n",
])
def test_1_6_strategy_lint_flags_negative_roll_and_dynamic_shift(snippet):
    issues = lint_strategy_source(snippet)
    assert has_blocking_issues(issues)


# ── 1.7: store.py empty update_job & JobState seq reset ─────────────────────
@pytest.mark.xfail(strict=True, reason="audit 1.7: store.update_job(jid) with no kwargs raises OperationalError")
def test_1_7_store_update_job_empty_kwargs_noop(tmp_bt_store):
    jid = store.create_job("ema_cross_smoke", "EURUSD=X", 30)
    store.update_job(jid)


@pytest.mark.xfail(strict=True, reason="audit 1.7: JobState resets seq to 0 on reopen while appending events.jsonl")
def test_1_7_store_jobstate_seq_continues_on_reopen(tmp_bt_store):
    jid = store.create_job("ema_cross_smoke", "EURUSD=X", 30)
    meta = {"created_at": store.now(), "strategy_ref": "s", "strategy_name": "S", "symbol": "EURUSD=X", "days": 30}
    js1 = store.JobState(jid, meta)
    js1.emit("t1")
    js1.emit("t2")
    js1.close()
    js2 = store.JobState(jid, meta)
    js2.emit("t3")
    js2.close()
    seqs = [json.loads(ln)["seq"] for ln in (S.RUNS_DIR / jid / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert seqs == [1, 2, 3]


# ── 1.8: store.get_lineage_trials truncates distinct keys past 500 rows ─────
@pytest.mark.xfail(strict=True, reason="audit 1.8: get_lineage_trials(limit=500) truncates older distinct (code_hash, params_hash)")
def test_1_8_get_lineage_trials_preserves_distinct_keys_past_500(tmp_bt_store):
    rows_old = [
        (store.now(), "j0", "lin_trunc", "s", "c0", f"p_old_{i}", "EURUSD=X", "15m", "dh", "w0", "full", None, None, 0.1, 40, 1.0, None)
        for i in range(10)
    ]
    rows_new = [
        (store.now(), "j1", "lin_trunc", "s", "c1", f"p_new_{w % 25}", "EURUSD=X", "15m", "dh", f"w{w}", "is", 0.5, None, 0.1, 40, 1.0, None)
        for w in range(510)
    ]
    with store.conn() as c:
        c.executemany(
            "INSERT INTO trials(created_at,job_id,lineage_id,strategy_ref,code_hash,params_hash,"
            "symbol,timeframe,data_hash,window_key,split,is_sharpe,oos_sharpe,expectancy_r,trades,sharpe,returns_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows_old + rows_new,
        )
    got = store.get_lineage_trials("lin_trunc")
    distinct_got = {(r["code_hash"], r["params_hash"]) for r in got}
    assert len(distinct_got) == 35


# ── 1.9: strategies.py causality_check aux_data econ_events & htf/symbol ────
def _sample_df(n: int = 300) -> pd.DataFrame:
    t = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    return pd.DataFrame({
        "time": t,
        "open": np.full(n, 1.10),
        "high": np.full(n, 1.11),
        "low": np.full(n, 1.09),
        "close": np.full(n, 1.10),
        "volume": np.full(n, 100.0),
        "spread": np.full(n, 0.0001),
    })


@pytest.mark.xfail(strict=True, reason="audit 1.9: causality_check crashes when aux_data contains non-DataFrame econ_events list")
def test_1_9_causality_check_handles_econ_events_list():
    class _CtxStrat(Strategy):
        key = "ctx_econ"
        GATE_POLICY = "agnostic"

        def generate(self, df):
            return Signals.empty(len(df))

        def generate_with_context(self, df, data_ctx):
            sig = Signals.empty(len(df))
            sig.direction[50] = 1
            return sig

    res = causality_check(_CtxStrat(), _sample_df(), aux_data={"econ_events": [{"event_utc": "2025-01-02T12:00:00Z"}]})
    assert res["ok"] is True


@pytest.mark.xfail(strict=True, reason="audit 1.9: causality_check omits htf and symbol in data_ctx vs engine.signals()")
def test_1_9_causality_check_provides_htf_and_symbol_in_data_ctx():
    class _HtfCtxStrat(Strategy):
        key = "ctx_htf"
        GATE_POLICY = "agnostic"

        def generate(self, df):
            return Signals.empty(len(df))

        def generate_with_context(self, df, data_ctx):
            assert "htf" in data_ctx and "1h" in data_ctx["htf"]
            assert data_ctx.get("symbol") == "EURUSD=X"
            return Signals.empty(len(df))

    res = causality_check(_HtfCtxStrat(symbol="EURUSD=X"), _sample_df())
    assert res["ok"] is True
