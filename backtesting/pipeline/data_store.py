"""
On-disk MT5 history cache (one file per UTC day of M1 bars) + M15 builder + quality report.

M1 columns (all UTC, BID-based like MT5 bars):
  time, open, high, low, close, tick_count, spread_mean, spread_max (PRICE units), real_volume, source
"""
import json, os, re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import numpy as np
import pandas as pd
from . import settings as S

try:
    import pyarrow  # noqa: F401
    _PARQUET = True
except Exception:       # pragma: no cover
    _PARQUET = False

M1_COLS = ["time", "open", "high", "low", "close", "tick_count",
           "spread_mean", "spread_max", "real_volume", "source"]

def safe_name(sym: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", sym)

def is_crypto(sym: str) -> bool:
    s = sym.upper()
    return s.endswith("USDT") or s.startswith(("BTC", "ETH", "SOL", "XRP", "DOGE")) or s.endswith("-USD")

def sym_dir(sym: str, cache_dir: Path = None) -> Path:
    d = Path(cache_dir or S.CACHE_DIR) / safe_name(sym)
    (d / "M1").mkdir(parents=True, exist_ok=True)
    return d

def _atomic_write(path: Path, writer):
    tmp = path.with_suffix(path.suffix + ".tmp")
    writer(tmp)
    os.replace(tmp, path)

def write_day(sym: str, day: date, df: pd.DataFrame, cache_dir=None):
    d = sym_dir(sym, cache_dir) / "M1"
    if _PARQUET:
        _atomic_write(d / f"{day.isoformat()}.parquet", lambda p: df.to_parquet(p, index=False))
    else:
        _atomic_write(d / f"{day.isoformat()}.csv.gz", lambda p: df.to_csv(p, index=False, compression="gzip"))

def _read_file(p: Path) -> pd.DataFrame:
    if p.suffix == ".parquet":
        df = pd.read_parquet(p)
    else:
        df = pd.read_csv(p, compression="gzip")
    df["time"] = pd.to_datetime(df["time"], utc=True)
    return df

def read_days(sym: str, start: date, end: date, cache_dir=None) -> pd.DataFrame:
    d = sym_dir(sym, cache_dir) / "M1"
    parts, cur = [], start
    while cur <= end:
        for ext in ("parquet", "csv.gz"):
            p = d / f"{cur.isoformat()}.{ext}"
            if p.exists():
                parts.append(_read_file(p)); break
        cur += timedelta(days=1)
    if not parts:
        return pd.DataFrame(columns=M1_COLS)
    out = pd.concat(parts, ignore_index=True).drop_duplicates("time").sort_values("time")
    return out.reset_index(drop=True)

# ── manifest (per-symbol meta.json) ──────────────────────────────────────────
def load_meta(sym: str, cache_dir=None) -> dict:
    p = sym_dir(sym, cache_dir) / "meta.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"symbol": sym, "days": {}}

def save_meta(sym: str, meta: dict, cache_dir=None):
    p = sym_dir(sym, cache_dir) / "meta.json"
    _atomic_write(p, lambda t: t.write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8"))

# ── M15 bars ─────────────────────────────────────────────────────────────────
def build_bars(m1: pd.DataFrame, minutes: int = None) -> pd.DataFrame:
    """M1 -> N-minute bars. volume = tick count (MT5 'volume' for FX/CFD is tick volume)."""
    minutes = minutes or S.BAR_MINUTES
    if m1.empty:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume",
                                     "spread", "spread_max", "real_volume"])
    x = m1.set_index("time")
    w = x["tick_count"].astype(float)
    g = x.resample(f"{minutes}min", closed="left", label="left")
    out = pd.DataFrame({
        "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
        "close": g["close"].last(), "volume": g["tick_count"].sum(),
        "spread_max": g["spread_max"].max(), "real_volume": g["real_volume"].sum(),
    })
    sw = (x["spread_mean"].fillna(0) * w).resample(f"{minutes}min", closed="left", label="left").sum()
    ws = w.resample(f"{minutes}min", closed="left", label="left").sum()
    out["spread"] = (sw / ws.replace(0, np.nan)).fillna(x["spread_mean"].resample(f"{minutes}min").mean())
    out = out.dropna(subset=["open", "high", "low", "close"]).reset_index()
    out["spread"] = out["spread"].fillna(out["spread"].median() if out["spread"].notna().any() else 0.0)
    return out

def quality_report(bars: pd.DataFrame, sym: str, start: date, end: date, bar_minutes: int = None) -> dict:
    """Honest data-quality summary. `coverage` = share of expected trading sessions with usable bars."""
    bar_minutes = int(bar_minutes or S.BAR_MINUTES)
    crypto = is_crypto(sym)
    exp_days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if not crypto:
        exp_days = [d for d in exp_days if d.weekday() < 5]
    if bars.empty:
        return {"ok": False, "coverage": 0.0, "bars": 0, "expected_days": len(exp_days), "reason": "no data"}

    t = bars["time"]
    if bar_minutes >= 10080:
        # Weekly bars: compare ISO (year, week) buckets rather than per-day counts
        iso_exp = {(d.isocalendar()[0], d.isocalendar()[1]) for d in exp_days}
        iso_have = set(zip(t.dt.isocalendar().year.astype(int), t.dt.isocalendar().week.astype(int)))
        cov = len(iso_exp & iso_have) / max(1, len(iso_exp))
        exp_count, have_count = len(iso_exp), len(iso_exp & iso_have)
        min_total_bars = max(4, min(20, exp_count // 2))
    elif bar_minutes >= 1440:
        # Daily bars: 1 bar per active session day is full coverage
        have_days = set(t.dt.date)
        cov = len(have_days & set(exp_days)) / max(1, len(exp_days))
        exp_count, have_count = len(exp_days), len(have_days & set(exp_days))
        min_total_bars = max(15, min(60, exp_count // 2))
    else:
        per_day = bars.groupby(t.dt.date).size()
        if bar_minutes <= 15:
            min_bars = 24 if crypto else 12
        else:
            bars_per_day_full = max(1, (1440 if crypto else 960) // bar_minutes)
            min_bars = max(1, bars_per_day_full // 3)
        have = {d for d, n in per_day.items() if n >= min_bars}
        cov = len([d for d in exp_days if d in have]) / max(1, len(exp_days))
        exp_count, have_count = len(exp_days), len(have & set(exp_days))
        expected_bars = max(1, len(exp_days) * max(1, (1440 if crypto else 960) // bar_minutes))
        min_total_bars = 600 if bar_minutes <= 15 else max(25, min(600, int(expected_bars * 0.25)))

    gaps = t.diff().dt.total_seconds().div(60)
    gap_limit_min = max(120, bar_minutes * 4) if bar_minutes < 1440 else (bar_minutes * 3)
    # a gap is suspicious if it exceeds gap_limit_min and is NOT a weekend/holiday closure
    wk = (t.dt.dayofweek.isin([4, 5, 6]) | (t.shift(1).dt.dayofweek == 4))
    bad = gaps[(gaps > gap_limit_min) & ~wk] if not crypto else gaps[gaps > gap_limit_min]
    sp = bars["spread"]
    med = float(sp[sp > 0].median()) if (sp > 0).any() else 0.0
    vol_kind = "real" if bars["real_volume"].sum() > 0 else "tick_count"
    return {
        "ok": cov >= S.MIN_COVERAGE and len(bars) > min_total_bars,
        "coverage": round(float(cov), 4), "bars": int(len(bars)),
        "first": t.iloc[0].isoformat(), "last": t.iloc[-1].isoformat(),
        "expected_days": exp_count, "days_with_data": have_count,
        "suspicious_gaps": int(len(bad)),
        "dup_times": int(t.duplicated().sum()),
        "zero_spread_pct": round(float((sp <= 0).mean() * 100), 2),
        "spread_median_price": med,
        "spread_outliers": int((sp > 20 * med).sum()) if med > 0 else 0,
        "volume_kind": vol_kind,
        "ohlc_violations": int(((bars["high"] < bars[["open", "close"]].max(axis=1) - 1e-12) |
                                (bars["low"] > bars[["open", "close"]].min(axis=1) + 1e-12)).sum()),
    }

def load_bars(sym: str, days: int = None, end: date = None, cache_dir=None,
              start: date = None, bar_minutes: int = None):
    """Return (bars, quality, meta) for the date window.

    Accepts either `days` (rolling window ending at `end`) or an explicit
    `start` / `end` pair.  `bar_minutes` overrides the default resampling
    granularity (default: settings.BAR_MINUTES).
    """
    end = end or datetime.now(timezone.utc).date()
    if start is None:
        days = int(days or S.DEFAULT_DAYS)
        start = end - timedelta(days=days)
    elif days is None:
        days = (end - start).days
    eff_min = int(bar_minutes or S.BAR_MINUTES)
    m1 = read_days(sym, start, end, cache_dir)
    bars = build_bars(m1, minutes=eff_min)
    return bars, quality_report(bars, sym, start, end, bar_minutes=eff_min), load_meta(sym, cache_dir)
