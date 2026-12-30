"""
On-disk MT5 history cache (one file per UTC day of M1 bars) + M15 builder + quality report.

M1 columns (all UTC, BID-based like MT5 bars):
  time, open, high, low, close, tick_count, spread_mean, spread_max (PRICE units), real_volume, source
"""
import hashlib, json, os, re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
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

def sym_dir(sym: str, cache_dir: Path = None, create: bool = True) -> Path:
    d = Path(cache_dir or S.CACHE_DIR) / safe_name(sym)
    if create:
        (d / "M1").mkdir(parents=True, exist_ok=True)
    return d

def _atomic_write(path: Path, writer):
    tmp = path.with_suffix(path.suffix + ".tmp")
    writer(tmp)
    os.replace(tmp, path)

def _invalidate_tf_cache(sym: str, cache_dir=None):
    tf_dir = sym_dir(sym, cache_dir) / "TF"
    if tf_dir.exists():
        for f in tf_dir.iterdir():
            try:
                f.unlink()
            except Exception:
                pass

def write_day(sym: str, day: date, df: pd.DataFrame, cache_dir=None):
    d = sym_dir(sym, cache_dir) / "M1"
    if _PARQUET:
        _atomic_write(d / f"{day.isoformat()}.parquet", lambda p: df.to_parquet(p, index=False))
    else:
        _atomic_write(d / f"{day.isoformat()}.csv.gz", lambda p: df.to_csv(p, index=False, compression="gzip"))
    _invalidate_tf_cache(sym, cache_dir)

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
    p = sym_dir(sym, cache_dir, create=False) / "meta.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"symbol": sym, "days": {}}

def save_meta(sym: str, meta: dict, cache_dir=None):
    p = sym_dir(sym, cache_dir) / "meta.json"
    _atomic_write(p, lambda t: t.write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8"))

def compute_dataset_hash(bars: pd.DataFrame) -> str:
    """Deterministic full-content SHA-256 version hash for an OHLCV+spread DataFrame."""
    if bars is None or bars.empty:
        return "empty"
    t_ns = pd.DatetimeIndex(pd.to_datetime(bars["time"], utc=True)).as_unit("ns").asi8
    h = hashlib.sha256()
    h.update(f"{len(bars)}:{int(t_ns[0])}:{int(t_ns[-1])}:".encode("utf-8"))
    cols = [c for c in ("time", "open", "high", "low", "close", "spread", "volume") if c in bars.columns]
    if cols:
        norm = {}
        for c in cols:
            if c == "time":
                norm[c] = t_ns
            else:
                norm[c] = pd.to_numeric(bars[c], errors="coerce").to_numpy(dtype="float64")
        h.update(pd.util.hash_pandas_object(pd.DataFrame(norm), index=False).to_numpy(dtype="uint64").tobytes())
    return h.hexdigest()[:16]

# ── generic OHLCV resampling & CSV/Parquet loader ────────────────────────────
def _shift_to_broker_clock(ts: pd.Series, winter=None, rule=None) -> pd.Series:
    from .mt5_downloader import ServerClock
    clk = ServerClock(winter=winter, rule=rule)
    offs = clk.offset_hours(ts)
    return ts + pd.to_timedelta(offs, unit="h")


def _broker_day_open_utc(srv_days: pd.Series, winter=None, rule=None) -> pd.Series:
    """Inverse of _shift_to_broker_clock for server midnight timestamps -> exact UTC open."""
    from .mt5_downloader import ServerClock
    clk = ServerClock(winter=winter, rule=rule)
    srv_naive = pd.to_datetime(srv_days)
    if getattr(srv_naive.dt, "tz", None) is not None:
        srv_naive = srv_naive.dt.tz_localize(None)
    approx = srv_naive.dt.tz_localize("UTC") - pd.to_timedelta(float(clk.winter), unit="h")
    dst = clk._dst_utc(approx)
    utc = approx - pd.to_timedelta(dst.astype(float), unit="h")
    # Second pass handles exact DST fall-back / spring-forward boundary
    dst2 = clk._dst_utc(utc)
    return approx - pd.to_timedelta(dst2.astype(float), unit="h")

def _fill_zero_spreads(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """
    Replace missing/zero spreads using a causal data-derived positive estimate.
    - All positive -> no-op.
    - All <= 0 -> leave as 0.0 (never guess a fixed spread) and flag all_zero=True.
    - Mixed -> causal expanding median of prior positive spreads (leading zeros before the
      first positive bar use the earliest observed positive window median).
    """
    if df is None or df.empty or "spread" not in df.columns:
        return df, {"count": 0, "all_zero": False, "method": "none"}
    out = df.copy()
    sp = pd.to_numeric(out["spread"], errors="coerce")
    pos = sp.where(sp > 0, np.nan)
    n_pos = int(pos.notna().sum())
    if n_pos == 0:
        out["spread"] = sp.fillna(0.0).clip(lower=0.0)
        if "spread_max" in out.columns:
            out["spread_max"] = pd.to_numeric(out["spread_max"], errors="coerce").fillna(out["spread"]).clip(lower=0.0)
        return out, {"count": 0, "all_zero": True, "method": "none"}
    bad = (~sp.notna()) | (sp <= 0)
    n_bad = int(bad.sum())
    if n_bad == 0:
        if "spread_max" in out.columns:
            sm = pd.to_numeric(out["spread_max"], errors="coerce")
            out["spread_max"] = np.maximum(sm.fillna(sp), sp)
        return out, {"count": 0, "all_zero": False, "method": "none"}
    exp_med = pos.expanding(min_periods=1).median().ffill()
    early_med = float(pos.dropna().iloc[:min(20, n_pos)].median())
    fill_series = exp_med.fillna(early_med)
    sp_clean = sp.where(~bad, fill_series)
    out["spread"] = sp_clean
    if "spread_max" in out.columns:
        sm = pd.to_numeric(out["spread_max"], errors="coerce")
        sm_pos = sm.where(sm > 0, np.nan)
        sm_clean = sm_pos.where(sm_pos.notna(), sp_clean)
        out["spread_max"] = np.maximum(sm_clean, sp_clean)
    return out, {
        "count": n_bad,
        "all_zero": False,
        "method": "causal_expanding_positive_median",
        "median_fill_px": round(float(sp_clean[bad].median()), 8),
    }


def _resample_ohlcv(bars: pd.DataFrame, minutes: int, d1_mode: str = "utc",
                    winter=None, rule=None) -> pd.DataFrame:
    """Resample OHLCV+spread DataFrame upward cleanly to `minutes`."""
    if bars.empty:
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume",
                                     "spread", "spread_max", "real_volume"])
    x = bars.copy()
    x["time"] = pd.to_datetime(x["time"], utc=True)
    x = x.sort_values("time").drop_duplicates("time")
    vol_col = "tick_count" if "tick_count" in x.columns else "volume"
    sp_col = "spread_mean" if "spread_mean" in x.columns else ("spread" if "spread" in x.columns else None)
    if sp_col is None:
        x["_sp"] = 0.0; sp_col = "_sp"
    if "spread_max" not in x.columns:
        x["spread_max"] = x[sp_col]
    if "real_volume" not in x.columns:
        x["real_volume"] = 0.0
    if vol_col not in x.columns:
        x[vol_col] = 0.0

    sp_raw = pd.to_numeric(x[sp_col], errors="coerce")
    has_pos_sp = bool((sp_raw > 0).any())
    # Exclude zero/missing sub-bar spreads from volume-weighted bar averages when real quotes exist
    x["_sp_v"] = sp_raw.where(sp_raw > 0, np.nan) if has_pos_sp else sp_raw.fillna(0.0)
    sm_raw = pd.to_numeric(x["spread_max"], errors="coerce")
    x["_sm_v"] = sm_raw.where(sm_raw > 0, np.nan) if (sm_raw > 0).any() else x["_sp_v"]

    # Broker D1 alignment shifts UTC -> server time before calendar-day aggregation
    if minutes == 1440 and d1_mode == "broker":
        srv = _shift_to_broker_clock(x["time"], winter=winter, rule=rule)
        x["_grp"] = srv.dt.floor("D")
        g = x.groupby("_grp", sort=True)
        out = pd.DataFrame({
            "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
            "close": g["close"].last(), "volume": g[vol_col].sum(),
            "spread_max": g["_sm_v"].max(), "real_volume": g["real_volume"].sum(),
        })
        w = x[vol_col].astype(float).where(x["_sp_v"].notna(), 0.0)
        sw = (x["_sp_v"].fillna(0.0) * w).groupby(x["_grp"]).sum()
        ws = w.groupby(x["_grp"]).sum()
        out["spread"] = (sw / ws.replace(0, np.nan)).fillna(x.groupby("_grp")["_sp_v"].mean())
        out = out.dropna(subset=["open", "high", "low", "close"])
        out.insert(0, "time", _broker_day_open_utc(pd.Series(out.index), winter=winter, rule=rule).to_numpy())
        out = out.reset_index(drop=True)
        out, _ = _fill_zero_spreads(out)
        return out

    x = x.set_index("time")
    w = x[vol_col].astype(float).where(x["_sp_v"].notna(), 0.0)
    rule = "W-SUN" if minutes >= 10080 else f"{minutes}min"
    kw = {"closed": "right", "label": "left"} if rule == "W-SUN" else {"closed": "left", "label": "left"}
    g = x.resample(rule, **kw)
    out = pd.DataFrame({
        "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
        "close": g["close"].last(), "volume": g[vol_col].sum(),
        "spread_max": g["_sm_v"].max(), "real_volume": g["real_volume"].sum(),
    })
    sw = (x["_sp_v"].fillna(0.0) * w).resample(rule, **kw).sum()
    ws = w.resample(rule, **kw).sum()
    out["spread"] = (sw / ws.replace(0, np.nan)).fillna(x["_sp_v"].resample(rule, **kw).mean())
    out = out.dropna(subset=["open", "high", "low", "close"]).reset_index()
    out, _ = _fill_zero_spreads(out)
    return out

def build_bars(m1: pd.DataFrame, minutes: int = None, d1_mode: str = "utc",
               winter=None, rule=None) -> pd.DataFrame:
    """M1 -> N-minute bars. volume = tick count (MT5 'volume' for FX/CFD is tick volume)."""
    minutes = int(minutes or S.BAR_MINUTES)
    return _resample_ohlcv(m1, minutes, d1_mode=d1_mode, winter=winter, rule=rule)

def _infer_point_size(df: pd.DataFrame, symbol: str = "") -> float:
    """Infer MT5 point tick size (10^-digits) from OHLC decimal precision & scale."""
    max_dec = 0
    for col in ("open", "high", "low", "close"):
        for v in df[col].dropna().iloc[:200]:
            s = f"{float(v):.6f}".rstrip("0").rstrip(".")
            if "." in s:
                max_dec = max(max_dec, len(s.split(".", 1)[1]))
    sym_u = str(symbol or "").upper()
    med_close = float(df["close"].dropna().median()) if "close" in df.columns and df["close"].notna().any() else 0.0
    is_jpy = "JPY" in sym_u
    # Most MT5 FX pairs quote 5 decimals (3 for JPY pairs, 2 for metals/indices);
    # float parsing strips trailing zeroes (e.g. 1.10100 -> 1.101).
    if max_dec == 4:
        max_dec = 5
    elif not is_jpy and not is_crypto(sym_u) and 0.0 < med_close < 20.0 and 2 <= max_dec <= 4:
        max_dec = 5
    elif max_dec <= 1:
        max_dec = 2
    return float(10.0 ** (-min(6, max_dec)))

def load_ohlcv_file(path, symbol: str = "CUSTOM", target_minutes: int = None,
                    contract_size: float = None, spread_default: float = 0.0,
                    d1_mode: str = None, spread_units: str = "auto",
                    point: float = None,
                    allow_zero_spread: Optional[bool] = None) -> tuple[pd.DataFrame, dict, dict]:
    """Generic CSV / CSV.GZ / Parquet / MT5-export loader supporting points vs price spreads."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"OHLCV data file not found: {p}")
    if p.suffix.lower() == ".parquet":
        raw = pd.read_parquet(p)
    else:
        raw = pd.read_csv(p, compression="infer")
        if len(raw.columns) == 1:
            raw = pd.read_csv(p, compression="infer", sep=None, engine="python")
    orig_cols = [str(c).strip() for c in raw.columns]
    had_mt5_spread = any(c.upper() == "<SPREAD>" for c in orig_cols)
    raw.columns = [re.sub(r"[<>]", "", c).strip().lower() for c in orig_cols]

    if "date" in raw.columns and "time" in raw.columns:
        raw["time"] = pd.to_datetime(raw["date"].astype(str) + " " + raw["time"].astype(str), utc=True)
    else:
        tcol = next((c for c in ("time", "timestamp", "datetime", "date") if c in raw.columns), None)
        if tcol is None:
            raise ValueError("OHLCV file must contain a time/timestamp/datetime/date column")
        raw["time"] = pd.to_datetime(raw[tcol], utc=True)
    for req in ("open", "high", "low", "close"):
        if req not in raw.columns:
            raise ValueError(f"OHLCV file missing required column '{req}'")
        raw[req] = pd.to_numeric(raw[req], errors="coerce")
    if "volume" not in raw.columns:
        vsrc = (
            raw["tick_volume"] if "tick_volume" in raw.columns else
            raw["tickvol"] if "tickvol" in raw.columns else
            raw["tick_count"] if "tick_count" in raw.columns else
            raw["vol"] if "vol" in raw.columns else
            pd.Series(0.0, index=raw.index)
        )
        raw["volume"] = pd.to_numeric(vsrc, errors="coerce").fillna(0.0)
    has_spread_col = ("spread" in raw.columns) or ("spread_mean" in raw.columns)
    if "spread" not in raw.columns:
        ssrc = raw["spread_mean"] if "spread_mean" in raw.columns else pd.Series(float(spread_default), index=raw.index)
        raw["spread"] = pd.to_numeric(ssrc, errors="coerce").fillna(float(spread_default))
    else:
        raw["spread"] = pd.to_numeric(raw["spread"], errors="coerce").fillna(float(spread_default))
    if "spread_max" not in raw.columns:
        raw["spread_max"] = raw["spread"]
    else:
        raw["spread_max"] = pd.to_numeric(raw["spread_max"], errors="coerce").fillna(raw["spread"])
    if "real_volume" not in raw.columns:
        raw["real_volume"] = pd.to_numeric(raw["vol"], errors="coerce").fillna(0.0) if "vol" in raw.columns else 0.0

    # Check cached broker metadata for real point & contract_size before decimal inference
    cached_meta = load_meta(symbol) if symbol and symbol != "CUSTOM" else {}
    if point is None and cached_meta.get("point"):
        point = cached_meta["point"]
    if contract_size is None and cached_meta.get("contract_size"):
        contract_size = cached_meta["contract_size"]

    # Handle MT5 points-based spread vs price-unit spread safely
    spread_note = None
    nz = raw["spread"][raw["spread"] > 0]
    med_close = float(raw["close"].dropna().median()) if raw["close"].notna().any() else 0.0
    if not nz.empty and med_close > 0:
        med_sp = float(nz.median())
        if spread_units == "points":
            eff_pt = float(point) if (point is not None and float(point) > 0) else _infer_point_size(raw, symbol=symbol)
            raw["spread"] = raw["spread"] * eff_pt
            raw["spread_max"] = raw["spread_max"] * eff_pt
            spread_note = f"converted from points using point={eff_pt}"
        elif spread_units == "auto":
            looks_int = bool(np.allclose(nz.iloc[:200], np.round(nz.iloc[:200]), atol=1e-9))
            if looks_int and (had_mt5_spread or med_sp > 0.002 * med_close):
                eff_pt = float(point) if (point is not None and float(point) > 0) else _infer_point_size(raw, symbol=symbol)
                conv_med = med_sp * eff_pt
                if conv_med >= 0.02 * med_close:
                    raise ValueError(
                        f"Spread values (median={med_sp}) remain unrealistic even after point={eff_pt} conversion "
                        f"vs price={med_close}; supply explicit `point` or `spread_units='price'`."
                    )
                raw["spread"] = raw["spread"] * eff_pt
                raw["spread_max"] = raw["spread_max"] * eff_pt
                spread_note = f"auto-converted MT5 points (point={eff_pt}, median {med_sp:g} pts -> {conv_med:.6f})"
            elif med_sp > 0.02 * med_close:
                raise ValueError(
                    f"Spread column median={med_sp} exceeds 2% of price={med_close}; "
                    "pass `spread_units='points'` (with `point=...`) if spread is in MT5 points."
                )

    df = raw[["time", "open", "high", "low", "close", "volume", "spread", "spread_max", "real_volume"]].dropna(subset=["open", "high", "low", "close"])
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    df, zero_fill_info = _fill_zero_spreads(df)
    if len(df) >= 2:
        inferred_min = max(1, int(round(df["time"].diff().dt.total_seconds().median() / 60.0)))
    else:
        inferred_min = int(target_minutes or S.BAR_MINUTES)
    eff_min = int(target_minutes or inferred_min)
    eff_d1 = d1_mode or S.D1_ROLLOVER_MODE
    if eff_min < inferred_min:
        raise ValueError(f"Cannot downsample {inferred_min}m file to finer {eff_min}m bars")
    if target_minutes and eff_min > inferred_min:
        df = _resample_ohlcv(
            df, eff_min, d1_mode=eff_d1,
            winter=cached_meta.get("server_utc_offset_winter"),
            rule=cached_meta.get("server_dst_rule"),
        )
    start_d, end_d = df["time"].iloc[0].date(), df["time"].iloc[-1].date()
    eff_allow_zero = (not has_spread_col and float(spread_default) == 0.0) if allow_zero_spread is None else bool(allow_zero_spread)
    q = quality_report(
        df, symbol, start_d, end_d, bar_minutes=eff_min,
        allow_zero_spread=eff_allow_zero, d1_mode=eff_d1,
    )
    dhash = compute_dataset_hash(df)
    meta = {
        "symbol": symbol, "source_file": str(p), "native_minutes": inferred_min,
        "bar_minutes": eff_min, "data_hash": dhash, "contract_size": contract_size,
        "spread_conversion": spread_note,
        "zero_spread_filled": zero_fill_info,
        "volume_kind": "real" if df["real_volume"].sum() > 0 else "tick_count",
    }
    return df, q, meta

def quality_report(bars: pd.DataFrame, sym: str, start: date, end: date,
                   bar_minutes: int = None, allow_zero_spread: bool = False,
                   d1_mode: str = "utc") -> dict:
    """Honest data-quality summary. `coverage` = share of expected trading sessions with usable bars."""
    bar_minutes = int(bar_minutes or S.BAR_MINUTES)
    crypto = is_crypto(sym)
    exp_days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if not crypto:
        exp_days = [d for d in exp_days if d.weekday() < 5]
    if bars.empty:
        return {"ok": False, "coverage": 0.0, "bars": 0, "expected_days": len(exp_days), "reason": "no data"}

    t = pd.to_datetime(bars["time"], utc=True)
    if bar_minutes >= 10080:
        # Weekly bars: W-SUN (label="left") stamps bars on Sunday 00:00 UTC for the Mon-Fri week starting next day
        iso_exp = {
            (d + timedelta(days=1 if d.weekday() == 6 else 0)).isocalendar()[:2]
            for d in exp_days
        }
        t_wk = t + pd.to_timedelta((t.dt.weekday == 6).astype(int), unit="D")
        iso_have = set(zip(t_wk.dt.isocalendar().year.astype(int), t_wk.dt.isocalendar().week.astype(int)))
        cov = len(iso_exp & iso_have) / max(1, len(iso_exp))
        exp_count, have_count = len(iso_exp), len(iso_exp & iso_have)
        min_total_bars = max(4, min(20, exp_count // 2))
    elif bar_minutes >= 1440:
        # Daily bars: 1 bar per active session day is full coverage
        t_eff = _shift_to_broker_clock(t) if d1_mode == "broker" else t
        have_days = set(t_eff.dt.date)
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
    sp = pd.to_numeric(bars["spread"], errors="coerce").fillna(0.0) if "spread" in bars.columns else pd.Series(0.0, index=bars.index)
    med = float(sp[sp > 0].median()) if (sp > 0).any() else 0.0
    zero_sp_pct = round(float((sp <= 0).mean() * 100), 2)
    dup_times = int(t.duplicated().sum())
    ohlc_violations = int(((bars["high"] < bars[["open", "close"]].max(axis=1) - 1e-12) |
                           (bars["low"] > bars[["open", "close"]].min(axis=1) + 1e-12)).sum())
    vol_kind = "real" if ("real_volume" in bars.columns and bars["real_volume"].sum() > 0) else "tick_count"

    reasons = []
    if cov < S.MIN_COVERAGE or len(bars) <= min_total_bars:
        reasons.append(f"insufficient coverage/bars (cov={cov:.3f}, bars={len(bars)}/{min_total_bars})")
    if ohlc_violations > 0:
        reasons.append(f"ohlc_violations={ohlc_violations}")
    if dup_times > 0:
        reasons.append(f"dup_times={dup_times}")
    if (not allow_zero_spread) and zero_sp_pct >= 99.9:
        reasons.append(f"all-zero spread ({zero_sp_pct}%)")

    return {
        "ok": len(reasons) == 0,
        "reason": "; ".join(reasons) if reasons else "",
        "coverage": round(float(cov), 4), "bars": int(len(bars)),
        "first": t.iloc[0].isoformat(), "last": t.iloc[-1].isoformat(),
        "expected_days": exp_count, "days_with_data": have_count,
        "suspicious_gaps": int(len(bad)),
        "dup_times": dup_times,
        "zero_spread_pct": zero_sp_pct,
        "spread_median_price": med,
        "spread_outliers": int((sp > 20 * med).sum()) if med > 0 else 0,
        "volume_kind": vol_kind,
        "ohlc_violations": ohlc_violations,
    }

def _m1_window_sig(sym: str, start: date, end: date, cache_dir=None, d1_mode: str = None) -> str:
    d = sym_dir(sym, cache_dir) / "M1"
    meta = load_meta(sym, cache_dir)
    winter = meta.get("server_utc_offset_winter")
    if winter is None:
        winter = S.SERVER_UTC_OFFSET_WINTER
    rule = meta.get("server_dst_rule") or S.SERVER_DST_RULE
    eff_d1 = d1_mode or S.D1_ROLLOVER_MODE
    h = hashlib.sha256()
    h.update(f"clk:{winter}:{rule}:{eff_d1}|".encode("utf-8"))
    cur = start
    while cur <= end:
        for ext in ("parquet", "csv.gz"):
            p = d / f"{cur.isoformat()}.{ext}"
            if p.exists():
                st = p.stat()
                h.update(f"{p.name}:{st.st_mtime_ns}:{st.st_size}|".encode("utf-8"))
                break
        cur += timedelta(days=1)
    return h.hexdigest()[:16]

def load_bars(sym: str, days: int = None, end: date = None, cache_dir=None,
              start: date = None, bar_minutes: int = None, d1_mode: str = None,
              allow_zero_spread: bool = False):
    """Return (bars, quality, meta) for the date window (using pre-cached resampled TF bars when M1 is unchanged)."""
    end = end or datetime.now(timezone.utc).date()
    if start is None:
        days = int(days or S.DEFAULT_DAYS)
        start = end - timedelta(days=days)
    elif days is None:
        days = (end - start).days
    eff_min = int(bar_minutes or S.BAR_MINUTES)
    eff_d1 = d1_mode or S.D1_ROLLOVER_MODE
    meta = load_meta(sym, cache_dir)

    bars = None
    tf_dir = sym_dir(sym, cache_dir) / "TF"
    ext = "parquet" if _PARQUET else "csv.gz"
    stem = f"{eff_min}m_{eff_d1}_{start.isoformat()}_{end.isoformat()}"
    tf_path = tf_dir / f"{stem}.{ext}"
    sig_path = tf_dir / f"{stem}.sig"
    m1_sig = _m1_window_sig(sym, start, end, cache_dir, d1_mode=eff_d1) if eff_min > 1 else None
    if m1_sig and tf_path.exists() and sig_path.exists():
        try:
            if sig_path.read_text(encoding="utf-8").strip() == m1_sig:
                bars = _read_file(tf_path)
        except Exception:
            bars = None

    if bars is None:
        m1 = read_days(sym, start, end, cache_dir)
        bars = build_bars(
            m1, minutes=eff_min, d1_mode=eff_d1,
            winter=meta.get("server_utc_offset_winter"),
            rule=meta.get("server_dst_rule"),
        )
        if m1_sig and not bars.empty:
            try:
                tf_dir.mkdir(parents=True, exist_ok=True)
                if _PARQUET:
                    _atomic_write(tf_path, lambda p: bars.to_parquet(p, index=False))
                else:
                    _atomic_write(tf_path, lambda p: bars.to_csv(p, index=False, compression="gzip"))
                _atomic_write(sig_path, lambda p: p.write_text(m1_sig, encoding="utf-8"))
            except Exception:
                pass

    meta["data_hash"] = compute_dataset_hash(bars)
    meta["d1_mode"] = eff_d1
    return bars, quality_report(
        bars, sym, start, end, bar_minutes=eff_min,
        allow_zero_spread=allow_zero_spread, d1_mode=eff_d1,
    ), meta


def load_econ_events(sym: str, start: date = None, end: date = None, impact_tiers=None):
    """Export historical point-in-time economic & breaking events for backtest parity."""
    try:
        from engines.economic_calendar import get_calendar
        s_iso = f"{start.isoformat()}T00:00:00+00:00" if start else "2020-01-01T00:00:00+00:00"
        e_iso = f"{end.isoformat()}T23:59:59+00:00" if end else datetime.now(timezone.utc).isoformat()
        return get_calendar().export_historical_events(s_iso, e_iso, symbol=sym, impact_tiers=impact_tiers)
    except Exception:
        return []
