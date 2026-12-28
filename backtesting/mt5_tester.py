"""
MT5 Strategy Tester trigger.

Discovers installed MetaTrader 5 terminals, scans their MQL5\\Experts folders
for compiled .ex5 Expert Advisors, writes a tester.ini config, and launches
MetaTrader 5 Strategy Tester cleanly.

Note on Windows single-instance behavior:
MetaTrader 5 ignores `/config:...` when that exact `terminal64.exe` binary is
already running. When `relaunch=True` (default for explicit tester triggers)
and the target terminal is running, this module can gracefully close and
relaunch it with `/config:tester.ini` (with `ShutdownTerminal=0` so it stays
open), or target another installed terminal.
"""
import logging
import os
import pathlib
import re
import subprocess
import time
import uuid

try:
    from dotenv import load_dotenv
    load_dotenv(pathlib.Path(__file__).resolve().parent.parent / ".env", override=False)
except Exception:
    pass

log = logging.getLogger("crave.mt5_tester")

_CANDIDATE_PATHS = [
    r"C:\Program Files\MetaTrader 5\terminal64.exe",
    r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe",
    r"C:\Program Files\XM Global MT5\terminal64.exe",
    r"C:\Program Files\Vantage Markets MT5 Terminal\terminal64.exe",
]

MODEL_MAP = {
    "ticks": 0,   # Every tick
    "ohlc":  1,   # 1 minute OHLC
    "m1":    1,
    "open":  2,   # Open prices only
}

TIMEFRAME_MAP = {
    "1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30",
    "1h": "H1", "4h": "H4", "1d": "D1", "1w": "W1",
    "M1": "M1", "M5": "M5", "M15": "M15", "M30": "M30",
    "H1": "H1", "H4": "H4", "D1": "D1", "W1": "W1",
}


def _safe_is_file(p: pathlib.Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def _safe_is_dir(p: pathlib.Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _read_origin_text(orig: pathlib.Path) -> str:
    raw = orig.read_bytes()
    return raw.decode("utf-16", errors="ignore") if b"\x00" in raw else raw.decode("utf-8", errors="ignore")


def _discover_installed_candidates() -> list[str]:
    """Return candidate terminal64.exe paths: env/official first, plus MetaQuotes origin.txt & Program Files."""
    candidates = list(_CANDIDATE_PATHS)
    env_p = os.environ.get("MT5_TERMINAL_PATH", "")
    if env_p:
        candidates.insert(0, env_p)

    # 1. %APPDATA%\MetaQuotes\Terminal\*\origin.txt records every launched MT5 install folder
    appdata = os.environ.get("APPDATA")
    if appdata:
        mq_root = pathlib.Path(appdata) / "MetaQuotes" / "Terminal"
        if _safe_is_dir(mq_root):
            try:
                for sub in sorted(mq_root.iterdir()):
                    orig = sub / "origin.txt"
                    if _safe_is_dir(sub) and _safe_is_file(orig):
                        try:
                            inst_dir = _read_origin_text(orig).strip()
                            if inst_dir:
                                candidates.append(str(pathlib.Path(inst_dir) / "terminal64.exe"))
                        except Exception:
                            continue
            except OSError:
                pass

    # 2. Scan standard Program Files directories one level deep for broker/prop-firm MT5 installs
    for pf_env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        pf_val = os.environ.get(pf_env)
        if not pf_val:
            continue
        pf_root = pathlib.Path(pf_val)
        if not _safe_is_dir(pf_root):
            continue
        try:
            for sub in sorted(pf_root.iterdir()):
                if _safe_is_dir(sub):
                    exe = sub / "terminal64.exe"
                    if _safe_is_file(exe):
                        candidates.append(str(exe))
        except OSError:
            continue

    return candidates


def _dedup_paths():
    seen = set()
    out = []
    for p in _discover_installed_candidates():
        if not p:
            continue
        norm = str(pathlib.Path(p))
        key = norm.lower()
        if key not in seen and _safe_is_file(pathlib.Path(norm)):
            seen.add(key)
            out.append(norm)
    return out


def _running_terminal_pids(terminal_path: str) -> list[int]:
    """Return PIDs of running processes whose executable matches terminal_path."""
    target = str(pathlib.Path(terminal_path)).lower()
    pids = []
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "exe"]):
            try:
                exe = (proc.info.get("exe") or "").lower()
                if exe == target:
                    pids.append(int(proc.info["pid"]))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        pass
    return pids


def _terminal_data_dir(terminal_path: str) -> pathlib.Path | None:
    """Find %APPDATA%\\MetaQuotes\\Terminal\\<HASH> matching terminal_path via origin.txt."""
    install_dir = str(pathlib.Path(terminal_path).parent).rstrip("\\/").lower()
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    mq_root = pathlib.Path(appdata) / "MetaQuotes" / "Terminal"
    if not _safe_is_dir(mq_root):
        return None
    try:
        subs = list(mq_root.iterdir())
    except OSError:
        return None
    for sub in subs:
        if not _safe_is_dir(sub):
            continue
        orig = sub / "origin.txt"
        if not _safe_is_file(orig):
            continue
        try:
            if _read_origin_text(orig).strip().rstrip("\\/").lower() == install_dir:
                return sub
        except Exception:
            continue
    return None


def list_terminal_eas(terminal_path: str = None) -> list[dict]:
    """Scan MQL5\\Experts for compiled .ex5 Expert Advisors for the given terminal."""
    tpath = terminal_path or find_mt5_terminal()
    if not tpath:
        return []
    eas = []
    seen = set()
    search_roots = []
    data_dir = _terminal_data_dir(tpath)
    if data_dir and _safe_is_dir(data_dir / "MQL5" / "Experts"):
        search_roots.append(data_dir / "MQL5" / "Experts")
    prog_exp = pathlib.Path(tpath).parent / "MQL5" / "Experts"
    if _safe_is_dir(prog_exp):
        search_roots.append(prog_exp)

    for root in search_roots:
        try:
            files = sorted(root.rglob("*.ex5"))
        except OSError:
            continue
        for f in files:
            rel = str(f.relative_to(root)).replace("/", "\\")
            if rel.lower().endswith(".ex5"):
                ea_ref = rel[:-4]
            else:
                ea_ref = rel
            if ea_ref.lower() in seen:
                continue
            seen.add(ea_ref.lower())
            is_custom = "\\" not in ea_ref
            eas.append({
                "name": ea_ref,
                "label": ea_ref,
                "custom": is_custom,
            })

    # Sort custom EAs at the root first, then Advisors/Examples
    eas.sort(key=lambda x: (0 if x["custom"] else 1, x["name"].lower()))
    return eas


def list_terminals() -> list[dict]:
    """List installed MT5 terminals with running status and discovered EAs."""
    out = []
    for idx, p in enumerate(_dedup_paths()):
        pids = _running_terminal_pids(p)
        eas = list_terminal_eas(p)
        out.append({
            "path": p,
            "name": pathlib.Path(p).parent.name,
            "default": idx == 0,
            "running": bool(pids),
            "pids": pids,
            "eas": eas,
        })
    return out


def find_mt5_terminal() -> str:
    """Return preferred path to terminal64.exe or empty string if none found."""
    paths = _dedup_paths()
    return paths[0] if paths else ""


def deploy_replay_ea(terminal_path: str = None, force_compile: bool = False) -> dict:
    """
    Ensure mt5/CraveReplayEA.mq5 is compiled to .ex5 and deployed into the
    target terminal's MQL5\\Experts folder.
    """
    import shutil
    tpath = terminal_path if (terminal_path and _safe_is_file(pathlib.Path(terminal_path))) else find_mt5_terminal()
    if not tpath:
        return {"ok": False, "error": "No MT5 terminal found"}

    root = pathlib.Path(__file__).resolve().parent.parent
    mq5_path = root / "mt5" / "CraveReplayEA.mq5"
    ex5_path = root / "mt5" / "CraveReplayEA.ex5"
    if not _safe_is_file(mq5_path):
        return {"ok": False, "error": f"Source missing: {mq5_path}"}

    need_compile = force_compile or not _safe_is_file(ex5_path)
    if not need_compile:
        try:
            need_compile = mq5_path.stat().st_mtime > ex5_path.stat().st_mtime
        except OSError:
            need_compile = True

    if need_compile:
        # Prefer metaeditor64.exe alongside target terminal, fallback to official MetaTrader 5 / XM
        editors = [
            pathlib.Path(tpath).parent / "metaeditor64.exe",
            pathlib.Path(r"C:\Program Files\MetaTrader 5\metaeditor64.exe"),
            pathlib.Path(r"C:\Program Files\XM Global MT5\metaeditor64.exe"),
        ]
        editor = next((e for e in editors if _safe_is_file(e)), None)
        if not editor:
            return {"ok": False, "error": "metaeditor64.exe not found"}
        try:
            kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
            subprocess.run(
                [str(editor), f"/compile:{mq5_path}", "/log"],
                timeout=30, check=False, **kw,
            )
        except Exception as e:
            return {"ok": False, "error": f"MetaEditor compile failed: {e}"}
        if not _safe_is_file(ex5_path):
            log_file = mq5_path.with_suffix(".log")
            detail = ""
            if _safe_is_file(log_file):
                try:
                    detail = log_file.read_text(encoding="utf-16", errors="ignore")[-400:]
                except Exception:
                    detail = ""
            return {"ok": False, "error": f"Compilation produced no .ex5. {detail}".strip()}

    deployed = []
    data_dir = _terminal_data_dir(tpath)
    if data_dir:
        dest_dir = data_dir / "MQL5" / "Experts"
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / "CraveReplayEA.ex5"
            shutil.copy2(ex5_path, dest)
            deployed.append(str(dest))
        except OSError as e:
            log.warning("Could not copy CraveReplayEA.ex5 to data_dir: %s", e)

    if not deployed:
        return {"ok": False, "error": f"Could not deploy CraveReplayEA.ex5 to terminal data dir ({tpath})"}
    return {"ok": True, "ex5_path": str(ex5_path), "deployed": deployed}


def get_replay_csv_status() -> dict:
    """Return existence and metadata of Common\\Files\\crave_replay.csv."""
    import json
    appdata = os.environ.get("APPDATA") or str(pathlib.Path.home() / "AppData" / "Roaming")
    common = pathlib.Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files"
    csv_path = common / "crave_replay.csv"
    meta_path = common / "crave_replay_meta.json"
    meta = {}
    if _safe_is_file(meta_path):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "exists": _safe_is_file(csv_path),
        "path": str(csv_path),
        "meta": meta,
    }


def resolve_mt5_symbol(crave_symbol: str) -> str:
    """Map CRAVE symbol (e.g. EURUSD=X, XAUUSD=X) to MT5 broker symbol."""
    if not crave_symbol:
        return ""
    try:
        from brokers.mt5_agent import SYMBOL_MAP
        if crave_symbol in SYMBOL_MAP:
            return SYMBOL_MAP[crave_symbol]
    except Exception:
        pass
    return (
        crave_symbol.replace("=X", "")
        .replace("-USD", "USD")
        .replace("USDT", "USD")
    )


def trigger_mt5_backtest(
    symbol: str,
    strategy_ea: str,
    from_date: str,
    to_date: str,
    deposit: float = 10000.0,
    leverage: int = 100,
    timeframe: str = "M15",
    data_mode: str = "ticks",
    report_dir: str = None,
    login: int = None,
    server: str = None,
    terminal_path: str = None,
    relaunch: bool = False,
    job_id: str = None,
) -> dict:
    """
    Write a tester.ini and launch MT5 terminal in Strategy Tester mode.
    """
    tpath = terminal_path if (terminal_path and _safe_is_file(pathlib.Path(terminal_path))) else find_mt5_terminal()
    if not tpath:
        return {
            "ok": False,
            "error": "MT5 terminal not found. Set MT5_TERMINAL_PATH in .env or install MetaTrader 5.",
        }

    mt5_symbol = resolve_mt5_symbol(symbol)
    if not mt5_symbol:
        return {"ok": False, "error": "MT5 symbol is empty."}

    # Resolve EA: strip trailing .ex5 if user typed it; auto-deploy CraveReplayEA when used
    ea_name = (strategy_ea or "").strip()
    if ea_name.lower().endswith(".ex5"):
        ea_name = ea_name[:-4]
    if not ea_name:
        available = list_terminal_eas(tpath)
        replay = next((e["name"] for e in available if e["name"].lower() == "cravereplayea"), None)
        preferred = replay or next((e["name"] for e in available if e["custom"]), None) or (
            available[0]["name"] if available else "CraveReplayEA"
        )
        ea_name = preferred
    if ea_name.lower() == "cravereplayea":
        dep = deploy_replay_ea(tpath)
        if not dep.get("ok"):
            return {"ok": False, "error": f"CraveReplayEA deploy failed: {dep.get('error')}"}

    from_date_mt5 = str(from_date).replace("-", ".")[:10]
    to_date_mt5   = str(to_date).replace("-", ".")[:10]
    tf = TIMEFRAME_MAP.get(str(timeframe), str(timeframe))
    model = MODEL_MAP.get(str(data_mode).lower(), 0)

    try:
        from backtesting.pipeline import settings as _S
        _root_dir = pathlib.Path(_S.ROOT)
    except Exception:
        _root_dir = pathlib.Path(__file__).resolve().parent.parent
    _report_dir = pathlib.Path(report_dir) if report_dir else (_root_dir / "State" / "backtests" / "mt5_reports")
    _report_dir.mkdir(parents=True, exist_ok=True)

    _safe_sym = re.sub(r"[^A-Za-z0-9_.-]", "_", mt5_symbol)
    # MT5 Tester writes Report relative to the terminal data folder
    rel_report_name = f"Reports\\crave_{_safe_sym}_{from_date_mt5}_{to_date_mt5}.html"
    data_dir = _terminal_data_dir(tpath)
    actual_report_path = str(data_dir / rel_report_name) if data_dir else rel_report_name
    _ini_tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(job_id)) if job_id else f"{_safe_sym}_{uuid.uuid4().hex[:8]}"
    ini_path = (_report_dir / f"tester_{_ini_tag}.ini").resolve()

    lines = [
        "[Tester]",
        f"Expert={ea_name}",
        f"Symbol={mt5_symbol}",
        f"Period={tf}",
        f"Deposit={max(100, int(round(float(deposit))))}",
        f"Leverage=1:{int(leverage)}",
        f"Model={model}",
        f"FromDate={from_date_mt5}",
        f"ToDate={to_date_mt5}",
        "UseDate=1",
        "Optimization=0",
        "ForwardMode=0",
        "Visual=1",
        "ReplaceReport=1",
        "ShutdownTerminal=0",
        f"Report={rel_report_name}",
        "",
    ]
    if login:
        lines.insert(1, f"Login={int(login)}")
    if server:
        lines.insert(2, f"Server={server}")

    try:
        ini_path.write_text("\r\n".join(lines), encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": f"Could not write tester.ini: {e}"}

    # Handle already-running terminal (MT5 ignores /config: if same exe is already open)
    running_pids = _running_terminal_pids(tpath)
    relaunched = False
    if running_pids:
        if not relaunch:
            return {
                "ok": False,
                "already_running": True,
                "ini_path": str(ini_path),
                "error": (
                    f"{pathlib.Path(tpath).parent.name} is already running (PID {running_pids[0]}). "
                    "MT5 ignores /config while open — enable 'Relaunch MT5 if running' or pick an idle terminal."
                ),
            }
        try:
            import psutil
            for pid in running_pids:
                try:
                    p = psutil.Process(pid)
                    p.terminate()
                except Exception:
                    pass
            # Wait briefly for terminal lock release
            deadline = time.time() + 8.0
            while time.time() < deadline and _running_terminal_pids(tpath):
                time.sleep(0.35)
            for pid in _running_terminal_pids(tpath):
                try:
                    psutil.Process(pid).kill()
                except Exception:
                    pass
            time.sleep(0.5)
            relaunched = True
        except Exception as e:
            return {"ok": False, "error": f"Could not close running MT5 terminal to apply /config: {e}"}

    log.info("Launching MT5 Strategy Tester: %s /config:%s", tpath, ini_path)
    try:
        kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
        proc = subprocess.Popen([tpath, f"/config:{ini_path}"], **kw)
        return {
            "ok": True,
            "pid": proc.pid,
            "terminal_path": tpath,
            "terminal_name": pathlib.Path(tpath).parent.name,
            "relaunched": relaunched,
            "report_path": actual_report_path,
            "ini_path": str(ini_path),
            "symbol": mt5_symbol,
            "ea": ea_name,
            "from_date": from_date_mt5,
            "to_date": to_date_mt5,
            "timeframe": tf,
            "model": model,
            "deposit": deposit,
            "leverage": leverage,
        }
    except OSError as e:
        return {"ok": False, "error": f"Failed to launch MT5 terminal: {e}", "ini_path": str(ini_path)}
