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


def parse_mt5_html_report(
    report_path,
    *,
    risk_frac: float = 0.01,
    deposit: float = None,
    symbol: str = "",
) -> dict:
    """
    Parse a MetaTrader 5 Strategy Tester HTML report (UTF-16LE/UTF-8) into CRAVE-compatible
    closed trades + summary metrics so exact MT5 results can enter Monte Carlo & Dashboard views.
    """
    import re as _re
    from datetime import datetime as _dt, timezone as _tz
    from bs4 import BeautifulSoup

    p = pathlib.Path(report_path)
    if not _safe_is_file(p):
        return {"ok": False, "error": f"MT5 report not found: {p}", "trades": [], "summary": {}}
    raw = p.read_bytes()
    text = raw.decode("utf-16", errors="ignore") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in raw[:64] else raw.decode("utf-8", errors="ignore")
    soup = BeautifulSoup(text, "html.parser")

    summary_kv = {}
    deals = []
    in_deals = False
    for tr in soup.find_all("tr"):
        cols = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if not cols:
            continue
        if len(cols) >= 2 and cols[0].endswith(":"):
            summary_kv[cols[0].rstrip(":").strip().lower()] = cols[1].strip()
        if "Deal" in cols and "Direction" in cols and "Type" in cols:
            in_deals = True
            continue
        if in_deals and len(cols) >= 12 and _re.match(r"\d{4}\.\d{2}\.\d{2}", cols[0]):
            deals.append(cols)

    def _num(s: str, default: float = 0.0) -> float:
        try:
            return float(str(s or "").replace(" ", "").replace(",", ""))
        except Exception:
            return default

    init_dep = float(deposit) if deposit is not None else _num(summary_kv.get("initial deposit"), 10000.0)
    if init_dep <= 0:
        init_dep = 10000.0
    rf = max(0.001, float(risk_frac or 0.01))

    trades = []
    open_legs = []
    running_bal = init_dep
    for c in deals:
        t_str, _did, dsym, typ, direction = c[0], c[1], c[2], c[3].lower(), c[4].lower()
        vol = _num(c[5])
        px = _num(c[6])
        comm = _num(c[8])
        swap = _num(c[9])
        prof = _num(c[10])
        bal_after = _num(c[11], running_bal)
        comment = c[12] if len(c) > 12 else ""
        try:
            ts = int(_dt.strptime(t_str[:19], "%Y.%m.%d %H:%M:%S").replace(tzinfo=_tz.utc).timestamp() * 10**9)
        except Exception:
            continue
        if direction == "in":
            open_legs.append({
                "t": ts, "d": 1 if typ == "buy" else -1, "vol": vol,
                "ep": px, "comm_in": comm, "sym": symbol or dsym, "bal_before": running_bal,
            })
        elif direction == "out" and open_legs:
            leg = open_legs.pop(0)
            net_usd = prof + swap + comm + leg["comm_in"]
            gross_usd = prof
            base_bal = leg["bal_before"] if leg["bal_before"] > 0 else init_dep
            risk_usd = max(1e-6, base_bal * rf)
            r_net = net_usd / risk_usd
            r_gross = gross_usd / risk_usd
            c_r = (r_gross - r_net)
            sl_est = leg["ep"] * rf
            com_low = comment.lower()
            out_lbl = "sl" if "sl" in com_low else ("tp" if "tp" in com_low else "signal_exit")
            trades.append({
                "i": len(trades), "e": len(trades), "xb": len(trades) + 1,
                "t": leg["t"], "x": ts, "d": leg["d"],
                "r": round(r_net, 4), "rg": round(r_gross, 4), "c": round(max(0.0, c_r), 4),
                "o": out_lbl, "cf": 100.0, "g": 2, "rg_": -1, "bars": 1,
                "ep": leg["ep"], "xp": px, "sl": round(leg["ep"] - leg["d"] * sl_est, 5),
                "sl_dist": round(sl_est, 5), "mae_r": round(min(0.0, r_net), 4), "mfe_r": round(max(0.0, r_net), 4),
                "size": vol, "size_mult": 1.0, "sym": leg["sym"],
                "profit_usd": round(net_usd, 2), "balance_after": round(bal_after, 2),
                "mt5_comment": comment,
            })
        running_bal = bal_after

    end_bal = trades[-1]["balance_after"] if trades else init_dep
    ret_pct = round((end_bal / init_dep - 1.0) * 100.0, 2)
    return {
        "ok": True,
        "report_path": str(p),
        "trades": trades,
        "summary": {
            "initial_deposit": init_dep,
            "ending_balance": end_bal,
            "net_profit_usd": round(end_bal - init_dep, 2),
            "return_pct": ret_pct,
            "mt5_profit_factor": _num(summary_kv.get("profit factor"), 0.0),
            "mt5_sharpe": _num(summary_kv.get("sharpe ratio"), 0.0),
            "mt5_summary": summary_kv,
        },
    }


def compile_and_deploy_ea(mq5_source_or_path: str, ea_name: str, terminal_path: str = None) -> dict:
    """Compile a user-uploaded .mq5 file via metaeditor64.exe and deploy .ex5 to terminal MQL5\\Experts."""
    import shutil
    tpath = terminal_path if (terminal_path and _safe_is_file(pathlib.Path(terminal_path))) else find_mt5_terminal()
    if not tpath:
        return {"ok": False, "error": "MT5 terminal not found"}
    data_dir = _terminal_data_dir(tpath)
    if not data_dir:
        return {"ok": False, "error": f"Could not locate MT5 data dir for {tpath}"}
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", ea_name.replace(".mq5", "").replace(".ex5", "")) or "CustomEA"
    exp_dir = data_dir / "MQL5" / "Experts"
    exp_dir.mkdir(parents=True, exist_ok=True)
    mq5_dest = exp_dir / f"{safe_name}.mq5"
    ex5_dest = exp_dir / f"{safe_name}.ex5"
    src_p = pathlib.Path(mq5_source_or_path)
    if len(mq5_source_or_path) < 512 and _safe_is_file(src_p):
        shutil.copy2(src_p, mq5_dest)
    else:
        mq5_dest.write_text(str(mq5_source_or_path), encoding="utf-8")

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
        subprocess.run([str(editor), f"/compile:{mq5_dest}", "/log"], timeout=45, check=False, **kw)
    except Exception as e:
        return {"ok": False, "error": f"MetaEditor compile failed: {e}"}
    if not _safe_is_file(ex5_dest):
        log_file = mq5_dest.with_suffix(".log")
        detail = ""
        if _safe_is_file(log_file):
            try:
                detail = log_file.read_text(encoding="utf-16", errors="ignore")[-400:]
            except Exception:
                detail = ""
        return {"ok": False, "error": f"Compilation produced no .ex5. {detail}".strip()}
    return {"ok": True, "ea_name": safe_name, "ex5_path": str(ex5_dest)}


def write_tester_set_file(params: dict, set_name: str, terminal_path: str = None, raw_set_text: str = None) -> dict:
    """Write a MetaTrader 5 Tester .set file into MQL5\\Profiles\\Tester for ExpertParameters."""
    tpath = terminal_path if (terminal_path and _safe_is_file(pathlib.Path(terminal_path))) else find_mt5_terminal()
    if not tpath:
        return {"ok": False, "error": "MT5 terminal not found"}
    data_dir = _terminal_data_dir(tpath)
    if not data_dir:
        return {"ok": False, "error": f"Could not locate MT5 data dir for {tpath}"}
    safe_set = re.sub(r"[^A-Za-z0-9_.-]", "_", set_name.replace(".set", "")) or "crave_params"
    tester_dir = data_dir / "MQL5" / "Profiles" / "Tester"
    tester_dir.mkdir(parents=True, exist_ok=True)
    set_path = tester_dir / f"{safe_set}.set"
    if raw_set_text:
        set_path.write_text(str(raw_set_text), encoding="utf-16")
    else:
        lines = []
        for k, v in (params or {}).items():
            if k in ("server_utc_offset_h", "server_dst_mode"):
                continue
            val = ("true" if v else "false") if isinstance(v, bool) else str(v)
            lines.append(f"{k}={val}")
        set_path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-16")
    return {"ok": True, "set_filename": f"{safe_set}.set", "path": str(set_path)}


def run_mt5_native_backtest(
    symbol: str,
    strategy_ea: str,
    from_date: str,
    to_date: str,
    *,
    deposit: float = 10000.0,
    leverage: int = 100,
    timeframe: str = "M15",
    data_mode: str = "ticks",
    expert_parameters: str = None,
    terminal_path: str = None,
    relaunch: bool = True,
    job_id: str = None,
    risk_frac: float = 0.01,
    timeout_s: float = 240.0,
    cancel=None,
) -> dict:
    """Execute MT5 Strategy Tester headlessly (ShutdownTerminal=1, Visual=0) and parse its HTML deal report."""
    res = trigger_mt5_backtest(
        symbol, strategy_ea, from_date, to_date,
        deposit=deposit, leverage=leverage, timeframe=timeframe, data_mode=data_mode,
        terminal_path=terminal_path, relaunch=relaunch, job_id=job_id,
        expert_parameters=expert_parameters, visual=False, shutdown_terminal=True,
    )
    if not res.get("ok"):
        return res
    rpath = pathlib.Path(res["report_path"])
    pid = int(res.get("pid") or 0)
    t0 = time.time()
    # Wait for report creation/update and MT5 process shutdown
    while (time.time() - t0) < timeout_s:
        if cancel:
            cancel()
        still_alive = False
        try:
            import psutil
            still_alive = psutil.pid_exists(pid)
        except Exception:
            still_alive = False
        if not still_alive and _safe_is_file(rpath) and rpath.stat().st_mtime >= t0 - 2.0:
            break
        time.sleep(0.5)
    if not _safe_is_file(rpath):
        return {"ok": False, "error": f"MT5 Strategy Tester finished without generating report at {rpath}", **res}
    parsed = parse_mt5_html_report(rpath, risk_frac=risk_frac, deposit=deposit, symbol=symbol)
    if not parsed.get("ok"):
        return parsed
    return {**res, **parsed}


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
    expert_parameters: str = None,
    visual: bool = True,
    shutdown_terminal: bool = False,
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
        f"Visual={1 if visual else 0}",
        "ReplaceReport=1",
        f"ShutdownTerminal={1 if shutdown_terminal else 0}",
        f"Report={rel_report_name}",
        "",
    ]
    if expert_parameters:
        lines.insert(2, f"ExpertParameters={expert_parameters}")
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
