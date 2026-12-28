import builtins
import pathlib
import subprocess
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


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
    for mod_name in _GUARDED_MODULES:
        loaded = sys.modules.get(mod_name)
        if loaded is not None:
            _patch_guarded_module(mod_name, loaded)

