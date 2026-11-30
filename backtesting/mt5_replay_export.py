"""
backtesting/mt5_replay_export.py
=================================
Exports CRAVE backtest trades to %APPDATA%\\MetaQuotes\\Terminal\\Common\\Files\\crave_replay.csv
so CraveReplayEA can replay them tick-by-tick in MT5 Strategy Tester.

CSV format (comma-separated, with header):
  entry_time,exit_time,direction,volume,sl_price,tp_price,symbol,exit_reason

Datetime format: YYYY.MM.DD HH:MM:SS  (required by MQL5 StringToTime, in MT5 broker server time)
"""
import csv
import json
import logging
import os
import pathlib
from datetime import datetime, timezone

log = logging.getLogger("crave.mt5_replay_export")


def _common_files_dir() -> pathlib.Path:
    appdata = os.environ.get("APPDATA") or str(pathlib.Path.home() / "AppData" / "Roaming")
    return pathlib.Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files"


def _to_server_dt(ts) -> datetime | None:
    """Convert UTC ns-epoch / Timestamp / datetime / ISO str -> MT5 broker server datetime."""
    utc_dt = None
    if isinstance(ts, (int, float)) and ts > 1e15:
        # Nanoseconds since epoch (BacktestContext stores t/x as int64 ns UTC)
        utc_dt = datetime.fromtimestamp(float(ts) / 1e9, tz=timezone.utc)
    elif hasattr(ts, "to_pydatetime"):
        utc_dt = ts.to_pydatetime()
        if utc_dt.tzinfo is None:
            utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    elif isinstance(ts, datetime):
        utc_dt = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    elif ts is not None:
        try:
            utc_dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if utc_dt.tzinfo is None:
                utc_dt = utc_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    if utc_dt is None:
        return None
    try:
        from backtesting.pipeline.mt5_downloader import ServerClock
        return ServerClock().utc_to_server_dt(utc_dt)
    except Exception:
        return utc_dt


def _fmt_dt(ts) -> str:
    dt = _to_server_dt(ts)
    if dt is not None:
        return dt.strftime("%Y.%m.%d %H:%M:%S")
    return str(ts)


def _safe_volume(
    deposit: float,
    leverage: int,
    risk_frac: float,
    sl_dist_price: float,
    contract_size: float = 100_000.0,
    entry_price: float = 0.0,
) -> float:
    """
    Calculate lot size risking `risk_frac` of deposit at 1R stop distance,
    capped by margin available from deposit * leverage.
    """
    if sl_dist_price <= 1e-9 or contract_size <= 0:
        return 0.01
    risk_usd = max(1.0, float(deposit) * float(risk_frac))
    vol = risk_usd / (sl_dist_price * contract_size)
    # Margin cap: do not exceed 50% of buying power
    if entry_price > 0 and leverage > 0:
        max_margin_vol = (float(deposit) * float(leverage) * 0.5) / (entry_price * contract_size)
        if max_margin_vol > 0:
            vol = min(vol, max_margin_vol)
    return round(max(0.01, min(100.0, vol)), 2)


def _resolve_mt5_symbol(symbol: str) -> str:
    try:
        from backtesting.mt5_tester import resolve_mt5_symbol
        return resolve_mt5_symbol(symbol)
    except Exception:
        return symbol.replace("=X", "").replace("-", "")


def export_crave_replay(
    trades: list,
    symbol: str,
    deposit: float = 10_000.0,
    leverage: int = 100,
    meta: dict = None,
    ctx=None,
    job_id: str = "",
    strategy_name: str = "",
) -> dict:
    """
    Write crave_replay.csv + crave_replay_meta.json to MT5 Common Files.

    Supports both:
      - Engine trades from BacktestContext.run(): {"i", "t" (ns UTC), "x" (ns UTC), "d", "o", ...}
      - Explicit dicts with {"entry_time", "exit_time", "d", "entry_price", "sl", "tp", "volume"}
    """
    meta = meta or {}
    out_dir = _common_files_dir()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"ok": False, "error": f"Cannot create Common\\Files dir: {e}"}

    csv_path = out_dir / "crave_replay.csv"
    meta_path = out_dir / "crave_replay_meta.json"

    mt5_sym = meta.get("mt5_symbol") or _resolve_mt5_symbol(symbol)
    contract_size = float(meta.get("contract_size") or 100_000.0)
    risk_frac = float(getattr(getattr(ctx, "base_cfg", None), "risk_per_trade", 0.01) if ctx else 0.01)

    sig = None
    if ctx is not None:
        try:
            sig = ctx.signals()
        except Exception:
            sig = None

    rows = []
    for t in trades or []:
        entry_raw = t.get("entry_time") or t.get("entry_ts") or t.get("t")
        exit_raw  = t.get("exit_time")  or t.get("exit_ts")  or t.get("x")
        if entry_raw is None or exit_raw is None:
            continue

        d = 1 if int(t.get("d", 1)) > 0 else -1
        direction = "BUY" if d > 0 else "SELL"

        entry_price = float(t.get("entry_price") or t.get("ep") or 0.0)
        sl_price    = float(t.get("sl") or t.get("sl_price") or 0.0)
        tp_price    = float(t.get("tp") or t.get("tp_price") or 0.0)
        sl_dist     = abs(entry_price - sl_price) if (entry_price > 0 and sl_price > 0) else 0.0

        # Derive exact entry price & 1R SL distance from BacktestContext when engine trade dict is passed
        if ctx is not None and "i" in t:
            j = int(t["i"])
            e = min(j + 1, ctx.n - 1)
            if entry_price <= 0:
                entry_price = float(ctx.O[e])
            if sl_dist <= 0:
                rd = float(sig.risk_dist[j]) if (sig is not None and j < len(sig.risk_dist)) else float("nan")
                if rd == rd and rd > 0:  # finite & positive
                    sl_dist = rd
                elif j < len(ctx.ATR):
                    sl_dist = float(ctx.ATR[j] * ctx.base_cfg.sl_mult)
                if sl_dist > 0 and sl_price <= 0:
                    sl_price = max(0.0, entry_price - d * sl_dist)

        if t.get("volume"):
            volume = round(max(0.01, min(100.0, float(t["volume"]))), 2)
        else:
            volume = _safe_volume(deposit, leverage, risk_frac, sl_dist, contract_size, entry_price)

        rows.append({
            "entry_time":  _fmt_dt(entry_raw),
            "exit_time":   _fmt_dt(exit_raw),
            "direction":   direction,
            "volume":      volume,
            "sl_price":    round(sl_price, 5),
            "tp_price":    round(tp_price, 5),
            "symbol":      mt5_sym,
            "exit_reason": str(t.get("o") or t.get("exit_reason") or "timeout"),
        })

    if not rows:
        return {"ok": False, "error": "No valid trades with timestamps to export"}

    try:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "entry_time", "exit_time", "direction", "volume",
                "sl_price", "tp_price", "symbol", "exit_reason",
            ])
            writer.writeheader()
            writer.writerows(rows)
    except Exception as e:
        return {"ok": False, "error": f"CSV write failed: {e}"}

    try:
        meta_obj = {
            "strategy_name": strategy_name,
            "symbol":        symbol,
            "mt5_symbol":    mt5_sym,
            "job_id":        job_id,
            "trade_count":   len(rows),
            "exported_at":   datetime.now(timezone.utc).isoformat(),
        }
        meta_path.write_text(json.dumps(meta_obj, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning("Could not write meta JSON: %s", e)

    log.info("crave_replay.csv written: %d rows -> %s", len(rows), csv_path)
    return {"ok": True, "path": str(csv_path), "trade_count": len(rows)}
