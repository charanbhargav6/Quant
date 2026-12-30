"""
backtesting/pipeline/code_validator.py
========================================
Layer 1 AST safety gate for user-uploaded Python strategy code.

Rules:
  • Only the imports in ALLOWED_IMPORTS are permitted.
  • Names / calls in BLOCKED_NAMES are forbidden anywhere in the code.
  • The module must contain exactly ONE class that:
      - inherits from "Strategy"
      - has a generate(self, df) method

This runs BEFORE any execution and uses only ast (safe static analysis).
"""
import ast
import atexit
import hashlib
import json
import os
import pathlib
import queue
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
from typing import NamedTuple

# ── allow-list ────────────────────────────────────────────────────────────────
ALLOWED_IMPORTS: set[str] = {
    "numpy",
    "pandas",
    "math",
    "statistics",
    "datetime",
    "dataclasses",
    "typing",
    "collections",
    "itertools",
    "functools",
    "abc",
    # CRAVE strategy contract
    "backtesting.pipeline.strategies",
}

ALLOWED_FROM_STRATEGIES: set[str] = {
    "Strategy",
    "Signals",
    "ParamSpec",
    "GRADE_RANK",
    "OPTIONAL_SIGNAL_FIELDS",
    "wilder_atr",
    "broker_server_time",
}

_BLOCKED_IO_ATTRS: set[str] = {
    "read_csv", "read_table", "read_fwf", "read_clipboard", "read_excel",
    "read_json", "read_html", "read_xml", "read_hdf", "read_feather",
    "read_parquet", "read_orc", "read_stata", "read_sas", "read_spss",
    "read_pickle", "read_sql", "read_sql_query", "read_sql_table", "read_gbq",
    "to_pickle", "to_csv", "to_parquet", "to_json", "to_excel", "to_hdf",
    "to_feather", "to_sql", "to_html", "to_xml", "to_clipboard",
    "load", "save", "savez", "savez_compressed", "savetxt", "loadtxt",
    "genfromtxt", "fromfile", "tofile", "memmap",
}

_BLOCKED_MODULE_ATTRS: set[str] = _BLOCKED_IO_ATTRS | {
    "eval", "exec", "compat", "testing", "io", "core",
}

# ── block-list (import names AND direct name references) ─────────────────────
BLOCKED_NAMES: set[str] = {
    "os", "sys", "subprocess", "socket",
    "urllib", "urllib3", "requests", "httpx", "aiohttp",
    "pathlib", "shutil", "glob", "tempfile", "io",
    "open",          # built-in file open
    "eval", "exec", "compile",
    "ctypes", "cffi",
    "importlib", "__import__",
    "breakpoint", "input",
    "pickle", "shelve", "marshal",
    "pty", "tty", "termios",
    "threading", "multiprocessing", "concurrent",
    "signal", "resource",
    "builtins", "__builtins__",
    "getattr", "setattr", "delattr",
    "globals", "locals", "vars", "dir",
    "memoryview", "object", "type",
}

BLOCKED_IMPORTS: set[str] = BLOCKED_NAMES | {"http", "ftplib"}

BLOCKED_CALLS: set[str] = {
    "open", "exec", "eval", "compile", "__import__", "input",
    "getattr", "setattr", "delattr", "globals", "locals", "vars", "breakpoint",
}


class ValidationResult(NamedTuple):
    ok: bool
    class_name: str           # detected strategy class name (empty if none found)
    errors: list[str]
    warnings: list[str]


# ── visitor ───────────────────────────────────────────────────────────────────
class _SafetyVisitor(ast.NodeVisitor):
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.strategy_classes: list[str] = []
        self._allowed_roots = {
            a.split(".")[0] for a in ALLOWED_IMPORTS if not a.startswith("backtesting")
        }

    def _root_name(self, node: ast.expr) -> str:
        """Return the top-level dotted name from an import alias or attribute chain."""
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return self._root_name(node.value)
        return ""

    def _is_allowed_module(self, mod: str) -> bool:
        if not mod:
            return False
        parts = mod.split(".")
        if parts[0] in BLOCKED_NAMES:
            return False
        if parts[0] == "backtesting":
            return mod == "backtesting.pipeline.strategies"
        return parts[0] in self._allowed_roots

    # ── imports ──────────────────────────────────────────────────────────────
    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            mod = alias.name
            root = mod.split(".")[0]
            if root in BLOCKED_NAMES:
                self.errors.append(
                    f"Line {node.lineno}: blocked import '{mod}'"
                )
            elif not self._is_allowed_module(mod):
                self.errors.append(
                    f"Line {node.lineno}: import '{mod}' is not in the allowed list"
                )

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = node.module or ""
        if node.level and node.level > 0:
            self.errors.append(
                f"Line {node.lineno}: relative imports are not allowed"
            )
            return
        if not module:
            self.errors.append(
                f"Line {node.lineno}: empty module import is not allowed"
            )
            return
        root = module.split(".")[0]
        if root in BLOCKED_NAMES:
            self.errors.append(
                f"Line {node.lineno}: blocked import 'from {module}'"
            )
            return
        if not self._is_allowed_module(module):
            self.errors.append(
                f"Line {node.lineno}: import 'from {module}' is not in the allowed list"
            )
            return
        for alias in node.names:
            sym = alias.name
            if sym == "*":
                self.errors.append(
                    f"Line {node.lineno}: wildcard import 'from {module} import *' is not allowed"
                )
            elif sym in BLOCKED_NAMES or sym in _BLOCKED_MODULE_ATTRS:
                self.errors.append(
                    f"Line {node.lineno}: blocked imported name '{sym}' from '{module}'"
                )
            elif module == "backtesting.pipeline.strategies" and sym not in ALLOWED_FROM_STRATEGIES:
                self.errors.append(
                    f"Line {node.lineno}: '{sym}' is not in allowed strategy contract exports"
                )

    # ── dangerous name references ────────────────────────────────────────────
    def visit_Name(self, node: ast.Name):
        if node.id in BLOCKED_NAMES or (node.id.startswith("__") and node.id.endswith("__")):
            self.errors.append(
                f"Line {node.lineno}: use of blocked name '{node.id}'"
            )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        # Catch things like os.system, dunder reflection (.__class__.__subclasses__), or pandas/numpy I/O
        root = self._root_name(node)
        if root in BLOCKED_NAMES:
            self.errors.append(
                f"Line {node.lineno}: attribute access on blocked module '{root}'"
            )
        if node.attr.startswith("__") and node.attr.endswith("__") and node.attr != "__init__":
            self.errors.append(
                f"Line {node.lineno}: dunder attribute access '{node.attr}' is forbidden"
            )
        if node.attr in _BLOCKED_IO_ATTRS or (node.attr in _BLOCKED_MODULE_ATTRS and root in ("pd", "pandas", "np", "numpy")):
            self.errors.append(
                f"Line {node.lineno}: blocked I/O or eval attribute '{root}.{node.attr}'"
            )
        self.generic_visit(node)

    # ── __dunder__ attribute writes ──────────────────────────────────────────
    def visit_Assign(self, node: ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Attribute):
                if target.attr.startswith("__") and target.attr.endswith("__"):
                    self.errors.append(
                        f"Line {node.lineno}: dunder attribute assignment '{target.attr}' is forbidden"
                    )
        self.generic_visit(node)

    # ── class detection ──────────────────────────────────────────────────────
    def visit_ClassDef(self, node: ast.ClassDef):
        def _is_strategy_base(b: ast.expr) -> bool:
            if isinstance(b, ast.Name):
                return b.id == "Strategy"
            if isinstance(b, ast.Attribute):
                return b.attr == "Strategy"
            return False

        if any(_is_strategy_base(b) for b in node.bases):
            # Check for generate(self, df) or generate_with_context(self, df, ctx)
            has_generate = any(
                isinstance(item, ast.FunctionDef) and item.name in ("generate", "generate_with_context")
                for item in node.body
            )
            if has_generate:
                self.strategy_classes.append(node.name)
            else:
                self.warnings.append(
                    f"Class '{node.name}' inherits Strategy but has no generate(self, df) method"
                )
        self.generic_visit(node)


# ── public API ────────────────────────────────────────────────────────────────
def validate_strategy_code(source: str) -> ValidationResult:
    """
    Validate uploaded Python strategy code using AST analysis only (no execution).

    Returns
    -------
    ValidationResult with fields:
        ok          : True if safe and structurally valid
        class_name  : Name of the Strategy subclass found
        errors      : List of blocking issues
        warnings    : List of non-blocking concerns
    """
    source = textwrap.dedent(source)

    # 1. Parse
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return ValidationResult(
            ok=False,
            class_name="",
            errors=[f"SyntaxError line {exc.lineno}: {exc.msg}"],
            warnings=[],
        )

    # 2. Walk
    visitor = _SafetyVisitor()
    visitor.visit(tree)

    # 3. Structural check
    if len(visitor.strategy_classes) == 0:
        visitor.errors.append(
            "No class inheriting from Strategy with generate(self, df) found. "
            "Define: class MyStrat(Strategy): def generate(self, df) -> Signals"
        )
    elif len(visitor.strategy_classes) > 1:
        visitor.warnings.append(
            f"Multiple Strategy subclasses found: {visitor.strategy_classes}. "
            f"Only the first ({visitor.strategy_classes[0]}) will be registered."
        )

    class_name = visitor.strategy_classes[0] if visitor.strategy_classes else ""
    return ValidationResult(
        ok=len(visitor.errors) == 0,
        class_name=class_name,
        errors=visitor.errors,
        warnings=visitor.warnings,
    )


_SANDBOX_RUNNER_CODE = r'''
import builtins, io, json, os, pathlib, socket, subprocess, sys
import numpy as np
import pandas as pd

repo_root = sys.argv[1]
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from backtesting.pipeline.strategies import Strategy, Signals, ParamSpec

# Lock down environment inside sandbox worker
_keep_env = {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "LANG", "LC_ALL",
             "PYTHONIOENCODING", "TMP", "TEMP", "HOME", "USERPROFILE", "BT_SANDBOX_WORKER"}
for _ek in list(os.environ.keys()):
    if _ek not in _keep_env:
        os.environ.pop(_ek, None)

# Block network access
def _block_net(*args, **kwargs):
    raise PermissionError("sandbox: network access disabled")

socket.socket = _block_net
socket.create_connection = _block_net
socket.getaddrinfo = _block_net
socket.gethostbyname = _block_net

# Block subprocesses / shell execution
def _block_proc(*args, **kwargs):
    raise PermissionError("sandbox: process execution disabled")

os.system = _block_proc
os.popen = _block_proc
for _fn in ("spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
            "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe", "fork"):
    if hasattr(os, _fn):
        setattr(os, _fn, _block_proc)
subprocess.Popen = _block_proc
subprocess.run = _block_proc
subprocess.call = _block_proc
subprocess.check_call = _block_proc
subprocess.check_output = _block_proc

# Restrict filesystem: deny all writes; allow reads only inside stdlib / site-packages / strategy contract
_ALLOWED_READ_ROOTS = []
for _rt in {sys.prefix, sys.base_prefix, sys.exec_prefix}:
    if _rt:
        _ALLOWED_READ_ROOTS.append(pathlib.Path(_rt).resolve())
_repo_p = pathlib.Path(repo_root).resolve()
_ALLOWED_READ_FILES = {
    (_repo_p / "backtesting" / "pipeline" / fn).resolve()
    for fn in ("strategies.py", "settings.py", "strategies_sweep.py", "__init__.py")
}
_real_open = builtins.open

def _safe_open(file, mode="r", *args, **kwargs):
    m = str(mode or "r")
    if any(ch in m for ch in ("w", "a", "x", "+")):
        raise PermissionError("sandbox: filesystem write disabled")
    if isinstance(file, (str, bytes, os.PathLike)):
        p = pathlib.Path(os.fsdecode(file)).resolve()
        ok = (p in _ALLOWED_READ_FILES) or any(
            p == r or r in p.parents for r in _ALLOWED_READ_ROOTS
        )
        if not ok:
            raise PermissionError(f"sandbox: file read denied for {p.name}")
    else:
        raise PermissionError("sandbox: raw file descriptor open disabled")
    return _real_open(file, mode, *args, **kwargs)

builtins.open = _safe_open
io.open = _safe_open

_MOD_CACHE = {}
_DF_CACHE = {}

def _df_from_json(raw):
    d = pd.DataFrame(raw)
    if "time" in d.columns:
        d["time"] = pd.to_datetime(d["time"], utc=True)
    return d

def _ser(arr):
    if arr is None:
        return None
    return [None if (isinstance(x, float) and np.isnan(x)) else x for x in np.asarray(arr).tolist()]

def _handle(req):
    mode = req.get("mode", "generate")
    code_key = req.get("code_key") or "default"
    if code_key not in _MOD_CACHE:
        code = req["code"]
        class_name = req.get("class_name") or ""
        ns = {}
        exec(compile(code, req.get("filename", "<sandbox_strategy>"), "exec"), ns)
        cls = ns.get(class_name) if class_name else None
        if cls is None:
            for v in ns.values():
                if isinstance(v, type) and issubclass(v, Strategy) and v is not Strategy:
                    cls = v
                    break
        if cls is None:
            raise RuntimeError("No Strategy subclass found in sandbox module")
        _MOD_CACHE[code_key] = cls
    cls = _MOD_CACHE[code_key]
    params = req.get("params") or {}
    meta = req.get("meta") or {}
    inst = cls(params=params, **meta) if meta else cls(params=params)
    if isinstance(meta, dict):
        if meta.get("timeframe"):
            inst.TIMEFRAME = meta["timeframe"]
        if meta.get("instruments"):
            inst.INSTRUMENTS = tuple(meta["instruments"])
        if meta.get("aux_timeframes"):
            inst.AUX_TIMEFRAMES = tuple(meta["aux_timeframes"])

    if mode == "meta":
        return {
            "key": getattr(inst, "key", cls.__name__),
            "label": getattr(inst, "label", cls.__name__),
            "class_name": cls.__name__,
            "timeframe": getattr(inst, "TIMEFRAME", None),
            "market": getattr(inst, "MARKET", None),
            "aux_symbols": list(getattr(inst, "AUX_SYMBOLS", ()) or ()),
            "aux_timeframes": list(getattr(inst, "AUX_TIMEFRAMES", ()) or ()),
            "gate_policy": getattr(inst, "GATE_POLICY", "legacy"),
            "allow_reversal": bool(getattr(inst, "ALLOW_REVERSAL", False)),
            "eod_flatten": bool(getattr(inst, "EOD_FLATTEN", False)),
            "pending_ttl_bars": int(getattr(inst, "PENDING_TTL_BARS", 10)),
            "exit_stop_label": getattr(inst, "EXIT_STOP_LABEL", "channel_exit"),
            "execution_rules": dict(getattr(inst, "EXECUTION_RULES", {}) or {}),
            "partial_stages": getattr(inst, "PARTIAL_STAGES", None),
            "instruments": list(getattr(inst, "INSTRUMENTS", ()) or ()),
            "uses_context": bool(inst.uses_context()),
            "params": [
                {"name": p.name, "default": p.default, "lo": p.lo, "hi": p.hi, "step": p.step, "kind": p.kind,
                 "tunable": bool(getattr(p, "tunable", True))}
                for p in (getattr(cls, "PARAMS", ()) or ())
            ],
        }

    def _resolve_df_arg(val, val_id):
        if isinstance(val, dict):
            df_obj = _df_from_json(val)
            if val_id:
                if val_id in _DF_CACHE:
                    _DF_CACHE.pop(val_id, None)
                elif len(_DF_CACHE) >= 64:
                    _DF_CACHE.pop(next(iter(_DF_CACHE)), None)
                _DF_CACHE[val_id] = df_obj
            return df_obj
        if val_id and val_id in _DF_CACHE:
            return _DF_CACHE[val_id]
        if val_id:
            raise RuntimeError(f"Missing DataFrame payload in sandbox request ({val_id})")
        return val

    df_id = req.get("df_id")
    if "df" in req and req["df"] is not None:
        df = _df_from_json(req["df"])
        if df_id:
            if df_id in _DF_CACHE:
                _DF_CACHE.pop(df_id, None)
            elif len(_DF_CACHE) >= 64:
                _DF_CACHE.pop(next(iter(_DF_CACHE)), None)
            _DF_CACHE[df_id] = df
    elif df_id and df_id in _DF_CACHE:
        df = _DF_CACHE[df_id]
    else:
        raise RuntimeError("Missing DataFrame payload in sandbox request")

    if mode == "generate_with_context":
        ctx_in = req.get("data_ctx") or {}
        ctx_ids = req.get("ctx_ids") or {}
        aux_ids = ctx_ids.get("aux") or {}
        htf_ids = ctx_ids.get("htf") or {}
        tf_ids = ctx_ids.get("tf") or {}
        d_ctx = {
            "symbol": ctx_in.get("symbol"),
            "meta": ctx_in.get("meta") or {},
            "aux": {
                k: _resolve_df_arg((ctx_in.get("aux") or {}).get(k), aux_ids.get(k))
                for k in set((ctx_in.get("aux") or {}).keys()) | set(aux_ids.keys())
            },
            "htf": {
                k: _resolve_df_arg((ctx_in.get("htf") or {}).get(k), htf_ids.get(k))
                for k in set((ctx_in.get("htf") or {}).keys()) | set(htf_ids.keys())
            },
            "tf": {
                k: _resolve_df_arg((ctx_in.get("tf") or {}).get(k), tf_ids.get(k))
                for k in set((ctx_in.get("tf") or {}).keys()) | set(tf_ids.keys())
            },
        }
        sig = inst.generate_with_context(df, d_ctx)
    else:
        sig = inst.generate(df)

    out = {
        "direction": _ser(sig.direction),
        "conf": _ser(sig.conf),
        "grade": _ser(sig.grade),
        "risk_dist": _ser(sig.risk_dist),
    }
    for fn in ("exit_signal", "exit_stop_px", "tp_dist", "trail_atr_mult",
               "max_hold_bars", "eod_flatten", "order_type", "limit_price",
               "alt_order_type", "alt_limit_price", "alt_risk_dist", "alt_tp_dist",
               "size_mult", "slippage_px"):
        val = getattr(sig, fn, None)
        if val is not None:
            out[fn] = _ser(val)
    return out

if "--loop" in sys.argv:
    for _line in sys.stdin:
        _line = _line.strip()
        if not _line:
            continue
        try:
            _res = _handle(json.loads(_line))
            sys.stdout.write(json.dumps({"ok": True, "result": _res}) + "\n")
        except Exception as _exc:
            sys.stdout.write(json.dumps({"ok": False, "error": f"{type(_exc).__name__}: {_exc}"}) + "\n")
        sys.stdout.flush()
else:
    _req = json.loads(sys.stdin.read())
    sys.stdout.write(json.dumps(_handle(_req)))
'''


def _build_clean_env(sbx_dir: str) -> dict:
    clean_env = {}
    for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "LANG", "LC_ALL",
              "PYTHONIOENCODING", "CONDA_PREFIX", "VIRTUAL_ENV"):
        if k in os.environ:
            clean_env[k] = os.environ[k]
    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
    clean_env["PYTHONNOUSERSITE"] = "1"
    clean_env["BT_SANDBOX_WORKER"] = "1"
    clean_env["TMP"] = sbx_dir
    clean_env["TEMP"] = sbx_dir
    clean_env["HOME"] = sbx_dir
    clean_env["USERPROFILE"] = sbx_dir
    return clean_env


def _df_to_json_dict(d):
    import numpy as _np
    import pandas as _pd
    if d is None or isinstance(d, (list, dict)):
        return d
    out_d = {}
    for col in d.columns:
        ser = d[col]
        if _pd.api.types.is_datetime64_any_dtype(ser):
            out_d[col] = [x.isoformat() if _pd.notna(x) else None for x in ser]
        else:
            out_d[col] = [None if (_pd.isna(x) or (isinstance(x, float) and not _np.isfinite(x))) else x for x in ser.tolist()]
    return out_d


class _SandboxWorker:
    """Persistent isolated subprocess worker for fast repeated calls on one strategy code hash."""

    def __init__(self, code_key: str, mem_mb: int = 512):
        self.code_key = code_key
        self.mem_mb = mem_mb
        self._lock = threading.Lock()
        self._proc = None
        self._tmp = None
        self._sent_code = False
        self._sent_dfs: set[str] = set()
        self._repo_root = str(pathlib.Path(__file__).resolve().parents[2])

    def _start(self):
        self._tmp = tempfile.mkdtemp(prefix="crave_sbx_w_")
        env = _build_clean_env(self._tmp)
        kw = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "bufsize": 1,
            "cwd": self._tmp,
            "env": env,
        }
        if os.name != "nt":
            mem_bytes = int(self.mem_mb) * 1024 * 1024
            def _preexec():
                import resource as _res
                _res.setrlimit(_res.RLIMIT_AS, (mem_bytes, mem_bytes))
            kw["preexec_fn"] = _preexec
        else:
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _SANDBOX_RUNNER_CODE, self._repo_root, "--loop"],
            **kw,
        )
        self._sent_code = False
        self._sent_dfs.clear()

    def close(self):
        proc, self._proc = self._proc, None
        tmp, self._tmp = self._tmp, None
        self._sent_code = False
        self._sent_dfs.clear()
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)

    def call(self, payload: dict, timeout_s: float = 25.0) -> dict:
        with self._lock:
            for _attempt in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    self._start()
                req = dict(payload)
                req["code_key"] = self.code_key
                if self._sent_code:
                    req.pop("code", None)
                df_id = req.get("df_id")
                sent_ctx_ids = []
                if _attempt == 0 and df_id and df_id in self._sent_dfs:
                    req.pop("df", None)
                ctx_ids = req.get("ctx_ids") or {}
                if _attempt == 0 and ctx_ids and isinstance(req.get("data_ctx"), dict):
                    dctx_req = {k: (dict(v) if isinstance(v, dict) else v) for k, v in req["data_ctx"].items()}
                    for sec in ("aux", "htf", "tf"):
                        s_ids = ctx_ids.get(sec) or {}
                        s_map = dctx_req.get(sec)
                        if isinstance(s_map, dict):
                            for k_item, cid in s_ids.items():
                                if cid:
                                    sent_ctx_ids.append(cid)
                                    if cid in self._sent_dfs and k_item in s_map:
                                        s_map.pop(k_item, None)
                    req["data_ctx"] = dctx_req
                else:
                    for sec in ("aux", "htf", "tf"):
                        for cid in (ctx_ids.get(sec) or {}).values():
                            if cid:
                                sent_ctx_ids.append(cid)
                line = json.dumps(req) + "\n"
                q: queue.Queue = queue.Queue(maxsize=1)

                def _io():
                    try:
                        self._proc.stdin.write(line)
                        self._proc.stdin.flush()
                        resp_line = self._proc.stdout.readline()
                        q.put((True, resp_line))
                    except Exception as exc:
                        q.put((False, exc))

                t = threading.Thread(target=_io, daemon=True)
                t.start()
                try:
                    ok, val = q.get(timeout=timeout_s)
                except queue.Empty:
                    self.close()
                    raise TimeoutError(f"Sandboxed strategy timed out after {timeout_s}s")
                if not ok or not val:
                    stderr_tail = ""
                    try:
                        if self._proc and self._proc.poll() is not None and self._proc.stderr:
                            stderr_tail = self._proc.stderr.read()[-400:]
                    except Exception:
                        pass
                    self.close()
                    raise RuntimeError(f"Sandboxed strategy worker crashed: {val or stderr_tail}")
                self._sent_code = True
                resp = json.loads(val)
                if not resp.get("ok"):
                    err_msg = str(resp.get("error") or "")
                    if _attempt == 0 and (df_id or sent_ctx_ids) and ("Missing DataFrame payload" in err_msg or "No Strategy subclass" in err_msg):
                        if df_id:
                            self._sent_dfs.discard(df_id)
                        for cid in sent_ctx_ids:
                            self._sent_dfs.discard(cid)
                        if "No Strategy subclass" in err_msg:
                            self._sent_code = False
                        continue
                    raise RuntimeError(f"Sandboxed strategy execution error: {err_msg}")
                if df_id:
                    self._sent_dfs.add(df_id)
                for cid in sent_ctx_ids:
                    self._sent_dfs.add(cid)
                return resp["result"]


_WORKER_POOL: dict[str, _SandboxWorker] = {}
_POOL_LOCK = threading.Lock()


def _shutdown_sandbox_workers():
    with _POOL_LOCK:
        for w in list(_WORKER_POOL.values()):
            w.close()
        _WORKER_POOL.clear()


atexit.register(_shutdown_sandbox_workers)


def get_sandbox_worker(source: str, mem_mb: int = 512) -> _SandboxWorker:
    code_key = hashlib.sha256(textwrap.dedent(source).encode("utf-8", errors="replace")).hexdigest()[:16]
    with _POOL_LOCK:
        w = _WORKER_POOL.get(code_key)
        if w is None:
            if len(_WORKER_POOL) >= 8:
                oldest_k = next(iter(_WORKER_POOL))
                _WORKER_POOL.pop(oldest_k).close()
            w = _SandboxWorker(code_key, mem_mb=mem_mb)
            _WORKER_POOL[code_key] = w
        return w


def _df_hash_id(frame) -> str | None:
    try:
        import pandas as _pd
        if not isinstance(frame, _pd.DataFrame):
            return None
        t0 = str(frame["time"].iloc[0]) if ("time" in frame.columns and len(frame)) else ""
        t1 = str(frame["time"].iloc[-1]) if ("time" in frame.columns and len(frame)) else ""
        h_cols = [
            c for c in ("open", "high", "low", "close", "volume", "tick_count", "spread", "spread_max", "slippage")
            if c in frame.columns
        ]
        h_val = int(_pd.util.hash_pandas_object(frame[h_cols], index=False).sum()) if h_cols else 0
        return f"{len(frame)}:{t0}:{t1}:{h_val}"
    except Exception:
        return None


def run_strategy_in_sandbox(
    source: str,
    df,
    *,
    class_name: str = "",
    params: dict | None = None,
    meta: dict | None = None,
    mode: str = "generate",
    data_ctx: dict | None = None,
    timeout_s: float = 20.0,
    mem_mb: int = 512,
    filename: str = "<sandbox_strategy>",
    persistent: bool = False,
) -> dict:
    """Execute untrusted strategy code in an isolated subprocess (stripped env, empty CWD, network/write/proc disabled)."""
    clean_src = textwrap.dedent(source)
    eff_timeout = max(float(timeout_s), 60.0) if mode == "generate_with_context" else float(timeout_s)
    payload = {
        "mode": mode,
        "code": clean_src,
        "class_name": class_name,
        "params": dict(params or {}),
        "meta": dict(meta or {}),
        "filename": filename,
    }
    if mode != "meta" and df is not None:
        df_id = _df_hash_id(df) if persistent else None
        if df_id:
            payload["df_id"] = df_id
        payload["df"] = _df_to_json_dict(df)
    if mode == "generate_with_context" and data_ctx is not None:
        ctx_payload = {"symbol": data_ctx.get("symbol"), "meta": dict(data_ctx.get("meta") or {})}
        ctx_ids = {}
        for sec in ("aux", "htf", "tf"):
            src_map = data_ctx.get(sec) or {}
            ctx_payload[sec] = {k: _df_to_json_dict(v) for k, v in src_map.items()}
            if persistent:
                sec_ids = {}
                for k, v in src_map.items():
                    cid = _df_hash_id(v)
                    if cid:
                        sec_ids[k] = cid
                if sec_ids:
                    ctx_ids[sec] = sec_ids
        payload["data_ctx"] = ctx_payload
        if ctx_ids:
            payload["ctx_ids"] = ctx_ids

    if persistent:
        return get_sandbox_worker(clean_src, mem_mb=mem_mb).call(payload, timeout_s=eff_timeout)

    repo_root = str(pathlib.Path(__file__).resolve().parents[2])
    with tempfile.TemporaryDirectory(prefix="crave_sbx_") as sbx_dir:
        clean_env = _build_clean_env(sbx_dir)
        proc_kw = {
            "input": json.dumps(payload),
            "text": True,
            "capture_output": True,
            "cwd": sbx_dir,
            "env": clean_env,
            "timeout": timeout_s,
        }
        if os.name != "nt":
            def _preexec():
                import resource as _res
                mem_bytes = int(mem_mb) * 1024 * 1024
                _res.setrlimit(_res.RLIMIT_AS, (mem_bytes, mem_bytes))
                _res.setrlimit(_res.RLIMIT_CPU, (max(1, int(timeout_s)), max(1, int(timeout_s))))
            proc_kw["preexec_fn"] = _preexec
        else:
            proc_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        res = subprocess.run([sys.executable, "-I", "-c", _SANDBOX_RUNNER_CODE, repo_root], **proc_kw)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"Sandboxed strategy execution failed (exit={res.returncode}): {err[-600:]}")
        return json.loads(res.stdout)


def ai_review_strategy_code(source: str, class_name: str = "") -> dict:
    """
    Layer 2 AI Council code review (advisory + safety double-check).
    Runs ONLY after AST gate passes. Never executes the uploaded code.
    Gracefully returns reviewed=False if no LLM provider is configured/reachable.
    """
    try:
        from intelligence.agent_council import BaseAgent
        agent = BaseAgent()
        sys_prompt = (
            "You are a quantitative security and trading logic reviewer for the CRAVE platform. "
            "Analyze the Python trading strategy class below for: "
            "(1) any hidden unsafe behavior, resource exhaustion/infinite loops, or obfuscation; "
            "(2) true look-ahead bias (e.g. .shift(-1), rolling(..., center=True), unshifted HTF resample().ffill() peeking at unfinished bars); "
            "(3) obvious strategy logic bugs (such as RangeIndex vs DatetimeIndex reindexing producing all NaNs or 0 signals). "
            "IMPORTANT CRAVE CONVENTIONS (NOT bugs): "
            "(a) Swing detection using confirmation bar c with centre p = c - lb and window [p - lb : p + lb + 1] ending at c is STRICTLY CAUSAL; "
            "(b) Mapping HTF values via pd.merge_asof(..., direction='backward') on closed bar timestamps (open + step) is STRICTLY CAUSAL; "
            "(c) RISK_PER_TRADE = 1.0 means 1.0% equity in CRAVE (percentage units). "
            'Respond ONLY with compact JSON: {"safe": true/false, "lookahead_risk": true/false, "summary": "1-2 sentences", "concerns": ["..."]}.'
        )
        prompt = f"Strategy class: {class_name or 'Unknown'}\n\n```python\n{source[:12000]}\n```"
        raw = agent._call_llm(prompt, sys_prompt, max_tokens=700)
        if not raw:
            return {"reviewed": False, "safe": False, "summary": "AI Council offline — failed closed on safety review.", "concerns": ["AI Council unavailable"]}
        import json as _json, re as _re
        m = _re.search(r"\{.*\}", raw, _re.S)
        if m:
            parsed = _json.loads(m.group(0))
            return {
                "reviewed": True,
                "safe": bool(parsed.get("safe", False)),
                "lookahead_risk": bool(parsed.get("lookahead_risk", False)),
                "summary": str(parsed.get("summary") or raw[:240]),
                "concerns": list(parsed.get("concerns") or []),
            }
        return {"reviewed": True, "safe": False, "summary": raw[:240], "concerns": ["AI review returned non-JSON response"]}
    except Exception as exc:
        return {"reviewed": False, "safe": False, "summary": f"AI review error ({exc}) — failed closed.", "concerns": [str(exc)]}
