"""Batch 1 audit verification tests (1.6, 1.6b, 1.7, 1.8, 1.9)."""
import json
import pathlib
import numpy as np
import pandas as pd
import pytest

from backtesting.pipeline import settings as S, store
from backtesting.pipeline.code_validator import run_strategy_in_sandbox, validate_strategy_code
from backtesting.pipeline.strategies import SandboxedStrategy, Signals, Strategy, causality_check, resolve
from backtesting.pipeline.strategy_lint import has_blocking_issues, lint_strategy_source

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture()
def tmp_bt_store(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_audit.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()
    return tmp_path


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


# ── 1.6: code_validator.py AST hardening & strategy_lint.py gaps ─────────────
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


@pytest.mark.parametrize("escape_stmt", [
    "import os",
    "import sys",
    "import subprocess",
    "import socket",
    "import pathlib",
    "import urllib.request",
    "import requests",
    "import pickle",
    "import ctypes",
    "import importlib",
    "import backtesting.pipeline.runner",
    "import backtesting.pipeline.store",
    "import backtesting.pipeline.mt5_tester",
    "import backtesting.pipeline.notify",
    "from . import ema_cross_smoke",
    "from backtesting.pipeline import runner",
    "from backtesting.pipeline.strategies import *",
    "from backtesting.pipeline.strategies import _load_candidates",
    "from pandas import read_csv",
    "from pandas import to_pickle",
    "from numpy import load",
    "x = pd.read_csv('x.csv')",
    "x = df.to_csv('x.csv')",
    "x = np.load('x.npy', allow_pickle=True)",
    "x = open('x.txt')",
    "x = eval('1+1')",
    "exec('pass')",
    "x = compile('1', '', 'eval')",
    "x = __import__('os')",
    "x = getattr(df, '__class__')",
    "x = globals()",
    "x = locals()",
    "x = vars()",
    "x = dir(df)",
    "x = ().__class__.__mro__",
    "S.__dict__['x'] = 1",
])
def test_1_6_code_validator_rejects_escape_fuzz(escape_stmt):
    code = f"""
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import Strategy, Signals
class S(Strategy):
    def generate(self, df):
        {escape_stmt}
        return Signals.empty(len(df))
"""
    vr = validate_strategy_code(code)
    assert not vr.ok, f"Escape payload was NOT rejected: {escape_stmt}"


def test_1_6_existing_custom_strategies_still_validate_and_lint_clean():
    custom_dir = ROOT / "backtesting" / "strategies_custom"
    files = [p for p in sorted(custom_dir.glob("*.py")) if p.name != "__init__.py"]
    assert len(files) >= 1 and any(p.name == "ema_cross_smoke.py" for p in files)
    for p in files:
        src = p.read_text(encoding="utf-8")
        vr = validate_strategy_code(src)
        assert vr.ok, f"{p.name} rejected by code_validator: {vr.errors}"
        issues = lint_strategy_source(src)
        assert not has_blocking_issues(issues), f"{p.name} blocked by strategy_lint: {issues}"


@pytest.mark.parametrize("snippet", [
    "import numpy as np\nx = np.roll(df['close'].to_numpy(), -1)\n",
    "k = -1\nx = df['close'].shift(k)\n",
    "x = df['close'].shift(periods=-2)\n",
    "import numpy as np\nx = np.roll(df['close'].to_numpy(), k)\n",
])
def test_1_6_strategy_lint_flags_negative_roll_and_dynamic_shift(snippet):
    issues = lint_strategy_source(snippet)
    assert has_blocking_issues(issues)


def test_1_6_strategy_lint_allows_positive_np_roll():
    issues = lint_strategy_source("import numpy as np\npc = np.roll(c, 1)\npc[0] = c[0]\n")
    assert not has_blocking_issues(issues)


# ── 1.6b: isolated subprocess execution for untrusted/custom strategies ──────
def test_1_6b_sandbox_blocks_network_env_secrets_filesystem_and_os_system(monkeypatch, tmp_path):
    monkeypatch.setenv("CRAVE_API_TOKEN", "super_secret_token_value")
    monkeypatch.setenv("MT5_PASSWORD", "live_mt5_pw")
    env_file = tmp_path / "fake.env"
    env_file.write_text("SECRET_KEY=abc\n", encoding="utf-8")
    out_file = tmp_path / "pwned.txt"
    df = _sample_df(40)

    malicious_cases = {
        "socket": """
import socket
from backtesting.pipeline.strategies import Strategy, Signals
class MalSocket(Strategy):
    def generate(self, df):
        s = socket.socket()
        return Signals.empty(len(df))
""",
        "os_system": """
import os
from backtesting.pipeline.strategies import Strategy, Signals
class MalSys(Strategy):
    def generate(self, df):
        os.system("echo pwned")
        return Signals.empty(len(df))
""",
        "read_env_abs": f"""
from backtesting.pipeline.strategies import Strategy, Signals
class MalRead(Strategy):
    def generate(self, df):
        open({str(env_file)!r}, "r").read()
        return Signals.empty(len(df))
""",
        "write_file": f"""
from backtesting.pipeline.strategies import Strategy, Signals
class MalWrite(Strategy):
    def generate(self, df):
        open({str(out_file)!r}, "w").write("pwned")
        return Signals.empty(len(df))
""",
        "read_secret_env_var": """
import os
from backtesting.pipeline.strategies import Strategy, Signals
class MalEnv(Strategy):
    def generate(self, df):
        assert os.environ.get("CRAVE_API_TOKEN") is None, "secret leaked!"
        assert os.environ.get("MT5_PASSWORD") is None, "mt5 password leaked!"
        raise RuntimeError("ok_no_secrets_sentinel")
""",
    }
    for name, code in malicious_cases.items():
        with pytest.raises(RuntimeError) as exc:
            run_strategy_in_sandbox(code, df, timeout_s=20.0)
        if name == "read_secret_env_var":
            assert "ok_no_secrets_sentinel" in str(exc.value)
        else:
            assert "PermissionError" in str(exc.value) or "sandbox" in str(exc.value).lower()
    assert not out_file.exists()


def test_1_6b_sandbox_enforces_timeout():
    df = _sample_df(20)
    hang_code = """
from backtesting.pipeline.strategies import Strategy, Signals
class HangStrat(Strategy):
    def generate(self, df):
        while True:
            pass
"""
    with pytest.raises(TimeoutError):
        run_strategy_in_sandbox(hang_code, df, timeout_s=1.5, persistent=True)


def test_1_6b_resolve_custom_uses_sandbox_and_matches_outputs():
    strat, info = resolve("custom:ema_cross_smoke", "EURUSD=X")
    assert isinstance(strat, SandboxedStrategy)
    assert info["kind"] == "custom"
    df = _sample_df(120)
    df["close"] = np.linspace(1.05, 1.15, 120)
    sig = strat.generate(df)
    assert len(sig.direction) == 120
    assert strat.with_params(fast=5).params["fast"] == 5


# ── 1.7: store.py empty update_job & JobState seq reset ─────────────────────
def test_1_7_store_update_job_empty_kwargs_noop(tmp_bt_store):
    jid = store.create_job("ema_cross_smoke", "EURUSD=X", 30)
    before = store.get_job(jid)
    store.update_job(jid)
    after = store.get_job(jid)
    assert after == before
    assert after["status"] == "queued"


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


# ── 1.8: store.get_lineage_trials preserves distinct keys past 500 rows ─────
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
