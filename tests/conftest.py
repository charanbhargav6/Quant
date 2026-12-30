import atexit
import builtins
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ---------------------------------------------------------------------------
# Pytest DB & State Isolation: never mutate production Database/crave.db or State/
# ---------------------------------------------------------------------------
_PYTEST_ISO_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="crave_pytest_"))
_PYTEST_DB_DIR = _PYTEST_ISO_ROOT / "Database"
_PYTEST_STATE_DIR = _PYTEST_ISO_ROOT / "State"
_PYTEST_LOGS_DIR = _PYTEST_ISO_ROOT / "Logs"
_PYTEST_BT_DIR = _PYTEST_ISO_ROOT / "backtest_pipeline"
for _d in (_PYTEST_DB_DIR, _PYTEST_STATE_DIR, _PYTEST_LOGS_DIR, _PYTEST_BT_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def _cleanup_pytest_iso():
    try:
        shutil.rmtree(_PYTEST_ISO_ROOT, ignore_errors=True)
    except Exception:
        pass


atexit.register(_cleanup_pytest_iso)

os.environ.setdefault("CRAVE_DISABLE_CLOUD_MIRROR", "1")
os.environ.setdefault("CRAVE_NO_BG_THREADS", "1")
# Override any .env CRAVE_API_TOKEN so non-auth route tests run unblocked; auth tests set via monkeypatch.
os.environ["CRAVE_API_TOKEN"] = ""
os.environ["BT_CACHE_DIR"] = str(_PYTEST_BT_DIR / "mt5_cache")
os.environ["BT_RUNS_DIR"] = str(_PYTEST_BT_DIR / "backtests")
os.environ["BT_DB_PATH"] = str(_PYTEST_BT_DIR / "backtest_runs.db")

import config.config as _cfg  # noqa: E402

_cfg.DATABASE_DIR = _PYTEST_DB_DIR
_cfg.STATE_DIR = _PYTEST_STATE_DIR
_cfg.LOGS_DIR = _PYTEST_LOGS_DIR
_cfg.DB_PATH = _PYTEST_DB_DIR / "crave_test.db"
_cfg.STATE_FILE = _PYTEST_STATE_DIR / "crave_state_test.json"
_cfg.POSITIONS_FILE = _PYTEST_STATE_DIR / "crave_positions_test.json"
_cfg.BIAS_FILE = _PYTEST_STATE_DIR / "crave_bias_test.json"
_cfg.JOURNAL_FILE = _PYTEST_STATE_DIR / "crave_journal_test.json"

# Seed read-only copies of State/*.json into isolated temp State/ if present
for _fname in ("strategies.json", "strategy_candidates.json"):
    _src = ROOT / "State" / _fname
    if _src.is_file():
        try:
            shutil.copy2(_src, _PYTEST_STATE_DIR / _fname)
        except Exception:
            pass

import core.strategy_registry as _sr  # noqa: E402

_sr.STRATEGIES_FILE = _PYTEST_STATE_DIR / "strategies.json"
_sr.LEGACY_CANDIDATES_FILE = _PYTEST_STATE_DIR / "strategy_candidates.json"

import backtesting.pipeline.settings as _bt_settings  # noqa: E402

_bt_settings.CACHE_DIR = _PYTEST_BT_DIR / "mt5_cache"
_bt_settings.RUNS_DIR = _PYTEST_BT_DIR / "backtests"
_bt_settings.DB_PATH = _PYTEST_BT_DIR / "backtest_runs.db"
_bt_settings.CANDIDATES_FILE = _PYTEST_STATE_DIR / "strategy_candidates.json"

import intelligence.trade_autopsy as _ta  # noqa: E402
import content.trade_recap as _tr  # noqa: E402
import intelligence.jarvis_llm as _jl  # noqa: E402

_ta.AUTOPSY_DIR = _PYTEST_STATE_DIR / "autopsies"
_ta.LESSONS_FILE = _PYTEST_STATE_DIR / "lessons.json"
_ta.AUTOPSY_DIR.mkdir(parents=True, exist_ok=True)

_tr.RECAP_DIR = _PYTEST_STATE_DIR / "recaps"
_tr.PUBLIC_DASH = _PYTEST_STATE_DIR / "public_dashboard.html"
_tr.RECAP_DIR.mkdir(parents=True, exist_ok=True)

_jl._POSTMORTEM_DIR = _PYTEST_STATE_DIR / "postmortems"
_jl._POSTMORTEM_DIR.mkdir(parents=True, exist_ok=True)


def _make_live_order_blocker(target_name: str):
    def _blocked_live_order(*args, **kwargs):
        raise RuntimeError(
            f"Blocked unmocked live order call to {target_name} during pytest"
        )

    _blocked_live_order._crave_live_order_guard = True
    return _blocked_live_order


_GUARDED_MODULES = {
    "MetaTrader5": ((None, "order_send"), (None, "initialize"), (None, "login"), (None, "shutdown")),
    "alpaca.trading.client": (("TradingClient", "submit_order"),),
    "alpaca_trade_api.rest": (("REST", "submit_order"),),
    "kiteconnect": (("KiteConnect", "place_order"),),
    "ccxt": (("Exchange", "create_order"),),
}

_ORIG_POPEN = subprocess.Popen
if getattr(_ORIG_POPEN, "_crave_terminal_guard", None) is not True:
    def _guarded_popen(args, *pargs, **kwargs):
        cmd0 = str(args[0] if isinstance(args, (list, tuple)) and args else args or "").lower()
        if "terminal64" in cmd0 or "metaeditor64" in cmd0:
            raise RuntimeError(f"Blocked unmocked MT5 terminal launch during pytest: {cmd0}")
        return _ORIG_POPEN(args, *pargs, **kwargs)

    _guarded_popen._crave_terminal_guard = True
    subprocess.Popen = _guarded_popen


def _patch_guarded_module(mod_name: str, mod: object) -> None:
    if not isinstance(mod, types.ModuleType) or not getattr(mod, "__file__", None):
        return
    targets = _GUARDED_MODULES.get(mod_name)
    if not targets:
        return
    for cls_name, attr_name in targets:
        container = mod if cls_name is None else getattr(mod, cls_name, None)
        if container is None:
            continue
        existing = getattr(container, attr_name, None)
        if existing is None or getattr(existing, "_crave_live_order_guard", None) is True:
            continue
        label = f"{mod_name}.{attr_name}" if cls_name is None else f"{mod_name}.{cls_name}.{attr_name}"
        try:
            setattr(container, attr_name, _make_live_order_blocker(label))
        except Exception:
            pass


def _install_live_order_guards() -> None:
    # Eagerly guard MetaTrader5 if installed so collection-time calls also fail closed.
    try:
        import MetaTrader5  # noqa: F401
    except Exception:
        pass
    for mod_name in list(_GUARDED_MODULES):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            _patch_guarded_module(mod_name, mod)


_ORIG_IMPORT = builtins.__import__
if getattr(_ORIG_IMPORT, "_crave_import_guard", None) is not True:
    def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        mod = _ORIG_IMPORT(name, globals, locals, fromlist, level)
        for mod_name in _GUARDED_MODULES:
            loaded = sys.modules.get(mod_name)
            if loaded is not None:
                _patch_guarded_module(mod_name, loaded)
        return mod

    _guarded_import._crave_import_guard = True
    builtins.__import__ = _guarded_import


_install_live_order_guards()


def pytest_runtest_setup(item):
    os.environ["CRAVE_API_TOKEN"] = ""
    for mod_name in _GUARDED_MODULES:
        loaded = sys.modules.get(mod_name)
        if loaded is not None:
            _patch_guarded_module(mod_name, loaded)

