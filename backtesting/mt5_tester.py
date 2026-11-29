"""
MT5 Strategy Tester trigger.

Writes a tester.ini config and launches MetaTrader 5 terminal in Strategy Tester mode.
MT5 path is resolved from env var MT5_TERMINAL_PATH or the standard install location.

Usage:
    from backtesting.mt5_tester import trigger_mt5_backtest
    result = trigger_mt5_backtest("EURUSD", "MyEA", "2024.01.01", "2024.12.31",
                                   deposit=10000, leverage=100, timeframe="M15")
"""
import os
import pathlib
import subprocess
import logging

log = logging.getLogger("crave.mt5_tester")

# Standard MT5 install paths (Windows)
_CANDIDATE_PATHS = [
    os.environ.get("MT5_TERMINAL_PATH", ""),
    r"C:\Program Files\MetaTrader 5\terminal64.exe",
    r"C:\Program Files (x86)\MetaTrader 5\terminal64.exe",
    r"C:\MetaTrader 5\terminal64.exe",
]

MODEL_MAP = {
    "ticks": 0,       # Every tick (most accurate)
    "ohlc":  1,       # OHLC M1 (open prices of M1 bars)
    "open":  2,       # Open prices only (fastest)
    "m1":    1,       # alias
}

TIMEFRAME_MAP = {
    "1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30",
    "1h": "H1", "4h": "H4", "1d": "D1", "1w": "W1",
    # already-mapped strings pass through:
    "M1": "M1", "M5": "M5", "M15": "M15", "M30": "M30",
    "H1": "H1", "H4": "H4", "D1": "D1", "W1": "W1",
}


def _find_terminal() -> str:
    """Return path to terminal64.exe or empty string if not found."""
    for p in _CANDIDATE_PATHS:
        if p and pathlib.Path(p).is_file():
            return str(p)
    return ""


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
) -> dict:
    """
    Write a tester.ini and launch MT5 terminal in Strategy Tester mode.

    Args:
        symbol:       Trading symbol, e.g. "EURUSD"
        strategy_ea:  EA name as it appears in MT5 (without .ex5 extension)
        from_date:    "YYYY.MM.DD" or "YYYY-MM-DD"
        to_date:      "YYYY.MM.DD" or "YYYY-MM-DD"
        deposit:      Starting account balance
        leverage:     Leverage ratio (e.g. 100 for 1:100)
        timeframe:    "M15", "H1", etc. (or short forms like "15m", "1h")
        data_mode:    "ticks" (every tick), "m1"/"ohlc" (OHLC M1), "open" (open prices only)
        report_dir:   Where to save the INI + HTML report (default: State/backtests/mt5_reports)
        login:        MT5 account number (optional)
        server:       MT5 server name (optional)

    Returns:
        dict with keys: ok, pid (if launched), report_path, ini_path, error (if failed)
    """
    terminal_path = _find_terminal()
    if not terminal_path:
        return {
            "ok": False,
            "error": "MT5 terminal not found. Set MT5_TERMINAL_PATH env var or install MT5 at the standard path.",
        }

    # Normalise dates: accept YYYY-MM-DD and convert to YYYY.MM.DD (MT5 format)
    from_date_mt5 = str(from_date).replace("-", ".")
    to_date_mt5   = str(to_date).replace("-", ".")

    # Resolve timeframe
    tf = TIMEFRAME_MAP.get(str(timeframe), str(timeframe))

    # Resolve model
    model = MODEL_MAP.get(str(data_mode).lower(), 0)

    # Report directory
    _report_dir = pathlib.Path(report_dir) if report_dir else pathlib.Path("State") / "backtests" / "mt5_reports"
    _report_dir.mkdir(parents=True, exist_ok=True)

    _safe_sym = symbol.replace("=", "_").replace("/", "_")
    report_path = _report_dir / f"{_safe_sym}_{from_date_mt5}_{to_date_mt5}.html"
    ini_path    = _report_dir / "tester.ini"

    # Build INI content
    lines = [
        "[Tester]",
        f"Expert={strategy_ea}",
        f"Symbol={symbol}",
        f"Period={tf}",
        f"Deposit={int(deposit)}",
        f"Leverage=1:{int(leverage)}",
        f"Model={model}",
        f"FromDate={from_date_mt5}",
        f"ToDate={to_date_mt5}",
        f"Report={report_path}",
        "UseDate=1",
        "OptimizationCriterion=0",
        "",
    ]
    if login:
        lines.insert(1, f"Login={int(login)}")
    if server:
        lines.insert(2, f"Server={server}")

    ini_content = "\r\n".join(lines)

    try:
        ini_path.write_text(ini_content, encoding="utf-8")
    except OSError as e:
        return {"ok": False, "error": f"Could not write tester.ini: {e}"}

    log.info("Launching MT5 Strategy Tester: %s /config:%s", terminal_path, ini_path)
    try:
        proc = subprocess.Popen(
            [terminal_path, f"/config:{ini_path}"],
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        return {
            "ok": True,
            "pid": proc.pid,
            "terminal_path": terminal_path,
            "report_path": str(report_path),
            "ini_path": str(ini_path),
            "symbol": symbol,
            "ea": strategy_ea,
            "from_date": from_date_mt5,
            "to_date": to_date_mt5,
            "timeframe": tf,
            "model": model,
            "deposit": deposit,
            "leverage": leverage,
        }
    except OSError as e:
        return {"ok": False, "error": f"Failed to launch MT5 terminal: {e}", "ini_path": str(ini_path)}


def find_mt5_terminal() -> str:
    """Public helper to check if MT5 is available."""
    return _find_terminal()
