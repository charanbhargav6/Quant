"""
MT5 .set Preset Parser, MQL5 Input Extractor & Multi-File Strategy Bundler
===========================================================================
Deterministic (zero-LLM) helpers for:
  1. Parsing MetaTrader 5 `.set` parameter files (UTF-16LE/BE, UTF-8, Latin-1)
     including optimization syntax `key=value||start||step||stop||Y/N`.
  2. Mapping MT5 broker symbol names (GOLD -> XAUUSD=X, BTCUSD -> BTCUSDT, etc.)
     and detecting timeframe hints (M5 -> 5m, M15 -> 15m, H1 -> 1h, ...).
  3. Matching preset keys against a strategy's ParamSpec names without silent drops.
  4. Grouping multi-file / folder uploads into independent strategy bundles so
     unrelated strategies never get mixed into one CRAVE Python class.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union


# Known MT5 / common filename aliases -> canonical CRAVE symbol
_MT5_SYMBOL_ALIASES: Dict[str, str] = {
    "GOLD": "XAUUSD=X",
    "XAUUSD": "XAUUSD=X",
    "XAU": "XAUUSD=X",
    "GCF": "XAUUSD=X",
    "SILVER": "XAGUSD=X",
    "XAGUSD": "XAGUSD=X",
    "XAG": "XAGUSD=X",
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "USDJPY": "USDJPY=X",
    "AUDUSD": "AUDUSD=X",
    "USDCAD": "USDCAD=X",
    "USDCHF": "USDCHF=X",
    "NZDUSD": "NZDUSD=X",
    "EURJPY": "EURJPY=X",
    "GBPJPY": "GBPJPY=X",
    "EURGBP": "EURGBP=X",
    "BTCUSD": "BTCUSDT",
    "BTCUSDT": "BTCUSDT",
    "BTC": "BTCUSDT",
    "ETHUSD": "ETHUSDT",
    "ETHUSDT": "ETHUSDT",
    "ETH": "ETHUSDT",
    "SOLUSD": "SOLUSDT",
    "SOLUSDT": "SOLUSDT",
    "SOL": "SOLUSDT",
}

_TF_PATTERNS: List[Tuple[str, str]] = [
    (r"(?:^|[_\-\s\.])(1m|m1|1min)(?:$|[_\-\s\.])", "1m"),
    (r"(?:^|[_\-\s\.])(5m|m5|5min)(?:$|[_\-\s\.])", "5m"),
    (r"(?:^|[_\-\s\.])(15m|m15|15min)(?:$|[_\-\s\.])", "15m"),
    (r"(?:^|[_\-\s\.])(30m|m30|30min)(?:$|[_\-\s\.])", "30m"),
    (r"(?:^|[_\-\s\.])(1h|h1|60m|1hr|60min)(?:$|[_\-\s\.])", "1h"),
    (r"(?:^|[_\-\s\.])(4h|h4|240m|4hr)(?:$|[_\-\s\.])", "4h"),
    (r"(?:^|[_\-\s\.])(1d|d1|daily)(?:$|[_\-\s\.])", "1d"),
    (r"(?:^|[_\-\s\.])(1w|w1|weekly)(?:$|[_\-\s\.])", "1w"),
]

_TF_VALUE_MAP: Dict[str, str] = {
    "1": "1m", "m1": "1m", "1m": "1m", "1min": "1m", "period_m1": "1m",
    "5": "5m", "m5": "5m", "5m": "5m", "5min": "5m", "period_m5": "5m",
    "15": "15m", "m15": "15m", "15m": "15m", "15min": "15m", "period_m15": "15m",
    "30": "30m", "m30": "30m", "30m": "30m", "30min": "30m", "period_m30": "30m",
    "60": "1h", "h1": "1h", "1h": "1h", "60m": "1h", "60min": "1h", "1hr": "1h", "period_h1": "1h", "16385": "1h",
    "240": "4h", "h4": "4h", "4h": "4h", "240m": "4h", "4hr": "4h", "period_h4": "4h", "16388": "4h",
    "1440": "1d", "d1": "1d", "1d": "1d", "1440m": "1d", "daily": "1d", "period_d1": "1d", "16408": "1d",
    "10080": "1w", "w1": "1w", "1w": "1w", "weekly": "1w", "period_w1": "1w", "32769": "1w",
}

_TF_MINUTES_ORDER: Dict[str, int] = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080,
}

LOGIC_EXTS = {".py", ".pine", ".mq5", ".mqh", ".txt", ".md"}
PRESET_EXTS = {".set"}
PRIMARY_STRATEGY_EXTS = {".mq5", ".pine"}


def normalize_timeframe_label(tf: Optional[str], fallback: str = "") -> str:
    """Normalize timeframe strings like 'M15', 'PERIOD_H1', '60m', '1h', 'W1' -> '15m', '1h', '1w'."""
    raw = str(tf or "").strip().lower()
    if not raw:
        return fallback
    return _TF_VALUE_MAP.get(raw, raw if raw in {"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"} else fallback)


def normalize_symbol_key(sym: Optional[str]) -> str:
    """Map MT5/user symbol strings to canonical CRAVE symbol keys."""
    raw = str(sym or "").strip().upper()
    if not raw:
        return ""
    if raw in _MT5_SYMBOL_ALIASES:
        return _MT5_SYMBOL_ALIASES[raw]
    # Check hyphenated crypto forms like BTC-USD
    compact = re.sub(r"[^A-Z0-9]", "", raw)
    if compact in _MT5_SYMBOL_ALIASES:
        return _MT5_SYMBOL_ALIASES[compact]
    # Strip trailing broker suffixes (e.g., XAUUSDm, EURUSD.raw, GOLD#)
    stripped = re.sub(r"(?:[._#]?[A-Z]{1,4}|MICRO|PRO|ECN|RAW|STD)$", "", raw)
    compact_stripped = re.sub(r"[^A-Z0-9]", "", stripped)
    if compact_stripped in _MT5_SYMBOL_ALIASES:
        return _MT5_SYMBOL_ALIASES[compact_stripped]
    # Also try matching known 6-letter forex/metal prefix
    for alias, canon in _MT5_SYMBOL_ALIASES.items():
        if len(alias) >= 6 and compact.startswith(alias) and len(compact) <= len(alias) + 4:
            return canon
    if raw.endswith("=X") or raw.endswith("USDT") or raw.endswith("-USD"):
        return raw
    return raw


def decode_uploaded_text(content: Union[str, bytes], is_base64: bool = False) -> str:
    """Decode text or base64-encoded bytes from MT5 .set / source files (handles UTF-16LE/BE)."""
    if isinstance(content, str) and is_base64:
        raw_bytes = base64.b64decode(content)
    elif isinstance(content, bytes):
        raw_bytes = content
    else:
        # Handle string that may still contain a UTF-8 BOM
        return str(content or "").lstrip("\ufeff")

    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16", errors="replace").lstrip("\ufeff")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig", errors="replace")
    # Heuristic for BOM-less UTF-16LE (common in MT5 exported .set files)
    if len(raw_bytes) >= 4 and raw_bytes.count(b"\x00") > len(raw_bytes) // 5:
        try:
            return raw_bytes.decode("utf-16-le", errors="replace").lstrip("\ufeff")
        except Exception:
            pass
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="replace")


def _coerce_value(raw: str):
    s = str(raw).strip()
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[-+]?\d+", s):
        try:
            return int(s)
        except ValueError:
            return s
    if re.fullmatch(r"[-+]?(?:\d+\.\d*|\.\d+)(?:[eE][-+]?\d+)?", s):
        try:
            return float(s)
        except ValueError:
            return s
    return s


def guess_symbol_from_name(name: str) -> str:
    """Extract a canonical CRAVE symbol from a filename like 'MyEA_GOLD_M15.set'."""
    stem = Path(str(name or "")).stem.upper()
    tokens = [t for t in re.split(r"[^A-Z0-9]+", stem) if t]
    # Check exact longer aliases first (e.g. XAUUSD, EURUSD, BTCUSDT, GOLD)
    sorted_aliases = sorted(_MT5_SYMBOL_ALIASES.keys(), key=len, reverse=True)
    for tok in tokens:
        if tok in _MT5_SYMBOL_ALIASES:
            return _MT5_SYMBOL_ALIASES[tok]
    for tok in tokens:
        for alias in sorted_aliases:
            if len(alias) >= 6 and tok.startswith(alias):
                return _MT5_SYMBOL_ALIASES[alias]
            if len(alias) in (4, 6) and alias == tok:
                return _MT5_SYMBOL_ALIASES[alias]
    # Fallback substring search only for unambiguous >= 6 char pairs
    joined = "_".join(tokens)
    for alias in sorted_aliases:
        if len(alias) >= 6 and alias in joined:
            return _MT5_SYMBOL_ALIASES[alias]
    return ""


def guess_timeframe_from_name(name: str) -> str:
    """Extract a normalized timeframe hint from a filename like 'MyEA_GBPUSD_M5.set'."""
    stem = f" {Path(str(name or '')).stem.lower()} "
    for pat, tf in _TF_PATTERNS:
        if re.search(pat, stem):
            return tf
    return ""


def infer_precision_timeframe(params: dict, chart_tf: str = "") -> dict:
    """Detect sub-hour schedule minutes (e.g. 03:05/18:55) and auxiliary calc timeframes in .set inputs."""
    import math as _math

    calc_tfs: List[str] = []
    nonzero_mins: List[int] = []
    for k, v in (params or {}).items():
        kl = str(k or "").strip().lower()
        if re.search(
            r"(?:range|calc|signal|entry|filter|bias|trend|htf|ltf).*(?:tf|timeframe|period)"
            r"|(?:tf|timeframe|period).*(?:range|calc|signal|entry|filter)",
            kl,
        ):
            ntf = normalize_timeframe_label(str(v), "")
            if ntf and ntf not in calc_tfs:
                calc_tfs.append(ntf)

        is_min_param = (
            (kl.endswith("min") or kl.endswith("minute") or kl.endswith("minutes"))
            and not re.match(r"^min(?:range|lot|pts|points|pct|percent|dist|sl|tp|bars|trades|vol)", kl)
        )
        if is_min_param and isinstance(v, (int, float)) and not isinstance(v, bool):
            iv = int(round(float(v)))
            if 1 <= iv <= 59 and float(v) == float(iv):
                nonzero_mins.append(iv)

    minute_tf = ""
    if nonzero_mins:
        g = nonzero_mins[0]
        for mv in nonzero_mins[1:]:
            g = _math.gcd(g, mv)
        if g % 30 == 0:
            minute_tf = "30m"
        elif g % 15 == 0:
            minute_tf = "15m"
        elif g % 5 == 0:
            minute_tf = "5m"
        else:
            minute_tf = "1m"

    calc_tf = ""
    if calc_tfs:
        calc_tf = min(calc_tfs, key=lambda x: _TF_MINUTES_ORDER.get(x, 60))

    rec_tf = ""
    if minute_tf:
        rec_tf = minute_tf
    elif calc_tf and _TF_MINUTES_ORDER.get(calc_tf, 60) >= 5:
        rec_tf = calc_tf

    norm_chart = normalize_timeframe_label(chart_tf, "")
    warn = ""
    if norm_chart and minute_tf:
        if _TF_MINUTES_ORDER.get(norm_chart, 60) > _TF_MINUTES_ORDER.get(minute_tf, 60):
            warn = (
                f"Preset uses sub-hour minute offsets ({sorted(set(nonzero_mins))}); "
                f"'{norm_chart}' bars cannot resolve them cleanly — '{minute_tf}' is recommended."
            )

    return {
        "calc_timeframe": calc_tf,
        "precision_timeframe": minute_tf,
        "recommended_timeframe": rec_tf or norm_chart,
        "timeframe_warning": warn,
    }


def parse_set_text(
    content: Union[str, bytes],
    filename: str = "",
    is_base64: bool = False,
) -> dict:
    """
    Parse an MT5 .set file into structured parameters, optimization bounds,
    and symbol/timeframe hints.

    Returns:
        {
          "filename": str,
          "symbol_guess": str,
          "timeframe_guess": str,
          "params": {key: typed_value},
          "ranges": {key: {"start": ..., "step": ..., "stop": ..., "optimize": bool}},
          "count": int,
          "skipped_lines": int,
        }
    """
    text = decode_uploaded_text(content, is_base64=is_base64)
    params: Dict[str, object] = {}
    ranges: Dict[str, dict] = {}
    skipped = 0

    for line in text.splitlines():
        ls = line.strip()
        if not ls or ls.startswith(";") or ls.startswith("#") or ls.startswith("//"):
            continue
        if "=" not in ls:
            skipped += 1
            continue
        key, rhs = ls.split("=", 1)
        key = key.strip()
        if not key or key.startswith("["):
            continue
        parts = rhs.split("||")
        val = _coerce_value(parts[0])
        params[key] = val
        if len(parts) >= 5:
            ranges[key] = {
                "start": _coerce_value(parts[1]),
                "step": _coerce_value(parts[2]),
                "stop": _coerce_value(parts[3]),
                "optimize": parts[4].strip().upper() in ("Y", "1", "TRUE"),
            }

    # Symbol detection: explicit parameter overrides filename guess
    sym_guess = ""
    for k, v in params.items():
        if k.lower() in ("symbol", "pair", "instrument", "sym") and isinstance(v, str) and v.strip():
            sym_guess = normalize_symbol_key(v)
            break
    if not sym_guess and filename:
        sym_guess = guess_symbol_from_name(filename)

    # Timeframe detection: explicit parameter overrides filename guess, then sub-hour schedule precision
    tf_guess = ""
    for k, v in params.items():
        if k.lower() in ("timeframe", "tf", "period", "chart_tf", "inp_tf", "inptimeframe"):
            norm_tf = normalize_timeframe_label(str(v), "")
            if norm_tf:
                tf_guess = norm_tf
                break
    if not tf_guess and filename:
        tf_guess = guess_timeframe_from_name(filename)

    tf_info = infer_precision_timeframe(params, chart_tf=tf_guess or "")
    eff_tf_guess = tf_guess or tf_info.get("precision_timeframe") or ""

    return {
        "filename": filename,
        "symbol_guess": sym_guess,
        "timeframe_guess": eff_tf_guess,
        "calc_timeframe_guess": tf_info.get("calc_timeframe") or "",
        "precision_timeframe_guess": tf_info.get("precision_timeframe") or "",
        "recommended_timeframe": tf_info.get("recommended_timeframe") or eff_tf_guess,
        "timeframe_warning": tf_info.get("timeframe_warning") or "",
        "params": params,
        "ranges": ranges,
        "count": len(params),
        "skipped_lines": skipped,
    }


def _norm_key(name: str) -> str:
    s = str(name or "").strip().lower()
    # Strip explicit prefixed forms like "p_period", "inp_period", "param_period"
    s = re.sub(r"^(?:input|param|inp|p)[_\-\s]+", "", s)
    # Strip camelCase MT5 prefixes like "InpPeriod" -> "period" (never bare single 'p'!)
    s = re.sub(r"^(?:input|param|inp)(?=[a-z0-9])", "", s)
    return s.replace("_", "").replace("-", "").replace(" ", "")


def diff_preset_keys(preset_params: dict, valid_param_names: List[str]) -> dict:
    """
    Match preset keys against strategy ParamSpec names (exact first, then
    case/prefix/underscore-insensitive). Returns matched/unmatched clearly so
    dropped keys are never hidden.
    """
    if not preset_params:
        return {"matched": {}, "unmatched": [], "normalized_params": {}}
    if not valid_param_names:
        return {"matched": dict(preset_params), "unmatched": [], "normalized_params": dict(preset_params)}

    exact_map = {n.lower(): n for n in valid_param_names}
    norm_map = {_norm_key(n): n for n in valid_param_names}

    matched: Dict[str, object] = {}
    unmatched: List[str] = []
    for k, v in preset_params.items():
        kl = str(k).strip().lower()
        target = exact_map.get(kl) or norm_map.get(_norm_key(k))
        if target:
            matched[target] = v
        else:
            unmatched.append(k)

    return {
        "matched": matched,
        "unmatched": unmatched,
        "normalized_params": dict(matched),
    }


def extract_mql5_inputs(source: str) -> List[dict]:
    """Extract `input` / `sinput` variable declarations from MQL5 source code."""
    out: List[dict] = []
    pat = re.compile(
        r"^\s*(?:input|sinput)\s+(?:const\s+)?([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;]+);",
        re.MULTILINE,
    )
    for m in pat.finditer(str(source or "")):
        raw_type, name, raw_val = m.group(1), m.group(2), m.group(3).strip()
        raw_val = re.sub(r"//.*$", "", raw_val).strip()
        out.append({
            "name": name,
            "mql_type": raw_type,
            "default": _coerce_value(raw_val),
        })
    return out


def _stem_prefix(name: str) -> str:
    stem = Path(name).stem.lower()
    # Strip trailing symbol/timeframe suffixes like _gold, _eurusd, _m15, _h1
    parts = [p for p in re.split(r"[_\-\s\.]+", stem) if p]
    while len(parts) > 1 and (
        parts[-1].upper() in _MT5_SYMBOL_ALIASES
        or normalize_timeframe_label(parts[-1], "") != ""
        or parts[-1] in ("set", "preset", "cfg", "config", "helper", "helpers", "utils", "common", "lib")
    ):
        parts.pop()
    return parts[0] if parts else stem


def _is_primary_py_strategy(text: str) -> bool:
    return bool(re.search(r"class\s+\w+\s*\(\s*Strategy\s*\)|def\s+generate(?:_with_context)?\s*\(", text))


def group_uploaded_files(files: List[dict]) -> dict:
    """
    Classify uploaded files (including folder uploads with relative paths) into
    independent strategy bundles so multi-strategy folders never merge unrelated
    strategies together.

    Each item in `files`: {"name": str, "path": str (optional), "text": str}
    """
    norm_files = []
    for f in files or []:
        name = str(f.get("name") or f.get("path") or "file").strip()
        rel_path = str(f.get("path") or name).replace("\\", "/")
        ext = Path(name).suffix.lower()
        text = str(f.get("text") or "")
        parent = str(Path(rel_path).parent).replace("\\", "/")
        if parent == ".":
            parent = ""
        norm_files.append({
            "name": Path(name).name,
            "path": rel_path,
            "parent": parent,
            "ext": ext,
            "text": text,
            "prefix": _stem_prefix(name),
        })

    # Identify primary logic files vs helper/include files vs preset (.set) files
    primaries = []
    helpers = []
    presets = []
    others = []

    for nf in norm_files:
        if nf["ext"] in PRESET_EXTS:
            presets.append(nf)
        elif nf["ext"] in PRIMARY_STRATEGY_EXTS:
            primaries.append(nf)
        elif nf["ext"] == ".mqh":
            helpers.append(nf)
        elif nf["ext"] == ".py":
            if _is_primary_py_strategy(nf["text"]):
                primaries.append(nf)
            else:
                helpers.append(nf)
        elif nf["ext"] in {".txt", ".md"}:
            helpers.append(nf)
        else:
            others.append(nf)

    bundles: List[dict] = []

    def _bundle_id(idx: int) -> str:
        return f"bundle_{idx + 1}"

    def _detect_kind(logic_list: List[dict]) -> str:
        exts = {x["ext"] for x in logic_list}
        if ".mq5" in exts or ".mqh" in exts:
            return "mql5"
        if ".pine" in exts:
            return "pinescript"
        if ".py" in exts:
            return "python"
        return "auto"

    # Build one bundle per primary strategy file
    for i, pf in enumerate(primaries):
        bundles.append({
            "id": _bundle_id(i),
            "name": Path(pf["name"]).stem.replace("_", " ").replace("-", " ").strip() or f"Strategy {i + 1}",
            "folder": pf["parent"],
            "prefix": pf["prefix"],
            "source_kind": _detect_kind([pf]),
            "logic_files": [pf["path"]],
            "preset_files": [],
        })

    # If no explicit primary file was found, group helpers by parent folder (or 1 bundle)
    if not bundles and helpers:
        by_folder: Dict[str, List[dict]] = {}
        for hf in helpers:
            by_folder.setdefault(hf["parent"], []).append(hf)
        for i, (folder, hlist) in enumerate(sorted(by_folder.items())):
            bname = (Path(folder).name if folder else Path(hlist[0]["name"]).stem).replace("_", " ").replace("-", " ").strip()
            bundles.append({
                "id": _bundle_id(i),
                "name": bname or f"Strategy {i + 1}",
                "folder": folder,
                "prefix": hlist[0]["prefix"],
                "source_kind": _detect_kind(hlist),
                "logic_files": [h["path"] for h in hlist],
                "preset_files": [],
            })
        helpers = []

    # Attach helper files (.mqh, helper .py, .txt, .md) to best matching bundle
    for hf in helpers:
        matched_b = None
        # 1. Explicit #include or Python import match inside a primary file
        hstem = Path(hf["name"]).stem
        for b in bundles:
            for lpath in b["logic_files"]:
                lobj = next((x for x in norm_files if x["path"] == lpath), None)
                if not lobj:
                    continue
                if hf["ext"] == ".mqh" and re.search(rf'#include\s*[<"].*{re.escape(hf["name"])}[>"]', lobj["text"], re.I):
                    matched_b = b
                    break
                if hf["ext"] == ".py" and re.search(rf"\b(?:from|import)\s+.*\b{re.escape(hstem)}\b", lobj["text"]):
                    matched_b = b
                    break
            if matched_b:
                break
        # 2. Same subfolder match (when unique)
        if not matched_b and hf["parent"]:
            same_dir = [b for b in bundles if b["folder"] == hf["parent"]]
            if len(same_dir) == 1:
                matched_b = same_dir[0]
        # 3. Same filename prefix
        if not matched_b:
            same_pref = [b for b in bundles if b["prefix"] == hf["prefix"]]
            if same_pref:
                matched_b = same_pref[0]
        # 4. Only one bundle exists -> attach there
        if not matched_b and len(bundles) == 1:
            matched_b = bundles[0]

        if matched_b:
            matched_b["logic_files"].append(hf["path"])
            matched_b["source_kind"] = _detect_kind([x for x in norm_files if x["path"] in matched_b["logic_files"]])
        else:
            bundles.append({
                "id": _bundle_id(len(bundles)),
                "name": Path(hf["name"]).stem.replace("_", " ").replace("-", " ").strip(),
                "folder": hf["parent"],
                "prefix": hf["prefix"],
                "source_kind": _detect_kind([hf]),
                "logic_files": [hf["path"]],
                "preset_files": [],
            })

    # Attach .set preset files to matching bundle (same folder -> same prefix -> single bundle -> first bundle)
    for sf in presets:
        matched_b = None
        if sf["parent"]:
            same_dir = [b for b in bundles if b["folder"] == sf["parent"]]
            if len(same_dir) == 1:
                matched_b = same_dir[0]
        if not matched_b:
            same_pref = [b for b in bundles if b["prefix"] == sf["prefix"]]
            if same_pref:
                matched_b = same_pref[0]
        if not matched_b and bundles:
            matched_b = bundles[0]
        if matched_b:
            matched_b["preset_files"].append(sf["path"])

    # Clean internal keys from response
    out_bundles = [
        {
            "id": b["id"],
            "name": b["name"],
            "folder": b["folder"],
            "source_kind": b["source_kind"],
            "logic_files": b["logic_files"],
            "preset_files": b["preset_files"],
        }
        for b in bundles
    ]

    return {
        "bundles": out_bundles,
        "unsupported_files": [o["path"] for o in others],
        "counts": {
            "total": len(norm_files),
            "logic": sum(len(b["logic_files"]) for b in out_bundles),
            "presets": len(presets),
            "bundles": len(out_bundles),
        },
    }


# ── Smart Source Compaction (prevents blind src[:8000] truncation of MQL5/code) ──

_MQL5_BOILERPLATE_PREFIXES = (
    "dash", "deletedashboard", "updatedashboard", "updatecomment",
    "applytheme", "drawrange", "deleterangeobjects", "sidetext",
    "dbg", "ff", "jsonstr", "newsadd", "newssort", "newsload",
    "newsparse", "newscurrency", "newscheckcoverage", "loadnews",
    "newswindowactive", "validinputtime", "validateinputs",
    "ondeinit",
)

_MQL5_TRADING_KEYWORDS = re.compile(
    r"\b(OnTick|OnBar|OnInit|CalcDistance|ModeDistance|CalcLots|LotsForRisk|"
    r"CalculateRange|PrepareRange|BuildOrder|StartSide|CheckCross|RunSide|"
    r"MaintainOrders|ManageStops|ClosePositions|DeletePending|NewDay|"
    r"CopyRates|CopyBuffer|BuyStop|SellStop|OrderSend|PositionModify|"
    r"PositionClose|iMA|iATR|iBands|iRSI|iADX|iStochastic|iCustom)\b"
)


def _split_mql5_blocks(text: str) -> List[Tuple[str, str]]:
    """Split MQL5 source into top-level (header_or_func_name, block_text) chunks."""
    lines = text.splitlines(keepends=True)
    blocks: List[Tuple[str, str]] = []
    cur: List[str] = []
    cur_name = "__header__"
    depth = 0
    in_func = False
    func_sig_pat = re.compile(
        r"^\s*(?:void|int|long|ulong|double|bool|string|datetime|color|ENUM_[A-Z0-9_]+)\s+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*\("
    )
    pending_name: Optional[str] = None

    for line in lines:
        stripped = line.strip()
        if not in_func and depth == 0:
            m = func_sig_pat.match(line)
            if m and not stripped.endswith(";"):
                # Flush accumulated header/globals before starting a new function
                if cur and pending_name is None:
                    blocks.append((cur_name, "".join(cur)))
                    cur = []
                pending_name = m.group(1)
        cur.append(line)
        # Count braces outside // comments and simple string literals
        code_part = re.sub(r"//.*", "", line)
        code_part = re.sub(r'"(?:\\.|[^"\\])*"', '""', code_part)
        opens = code_part.count("{")
        closes = code_part.count("}")
        if opens > 0 and pending_name is not None and not in_func:
            in_func = True
            cur_name = pending_name
            pending_name = None
        depth += opens - closes
        if depth <= 0:
            depth = 0
            if in_func:
                blocks.append((cur_name, "".join(cur)))
                cur = []
                in_func = False
                cur_name = "__globals__"
            elif stripped.endswith(";") and pending_name is not None:
                pending_name = None

    if cur:
        blocks.append((cur_name, "".join(cur)))
    return blocks


def _strip_mql5_noise(text: str) -> str:
    """Remove pure decorative comment banners and collapse redundant horizontal spacing."""
    out_lines: List[str] = []
    for line in text.splitlines():
        ls = line.strip()
        # Drop pure decorative section banner lines like //+----+ or //---
        if re.fullmatch(r"//[+\-=*\s|]+", ls):
            continue
        # Drop pure standalone comment lines when compacting aggressively
        if ls.startswith("//"):
            continue
        # Collapse runs of alignment spaces outside strings (preserves indentation)
        m = re.match(r"^(\s*)(.*)$", line)
        indent, rest = m.group(1), m.group(2)
        if rest:
            rest = re.sub(r" {2,}", " ", rest)
            out_lines.append(indent + rest)
    return "\n".join(out_lines)


def compact_strategy_source(
    source: str,
    source_kind: str = "auto",
    max_chars: int = 26000,
) -> str:
    """
    Shrink oversized strategy files intelligently WITHOUT chopping off OnTick()
    or core trading logic.

    - If already <= max_chars: returns source unchanged.
    - For MQL5: drops chart UI, dashboard, theme, HTTP/ForexFactory/news-file
      boilerplate while keeping enums, inputs, defines, globals, and ALL core
      trading/range/order/stop/exit functions (OnInit, OnTick, CalcDistance,
      CalculateRange, BuildOrder, MaintainOrders, ManageStops, NewDay, etc.).
    - For any other oversized source: preserves head + tail so entry/exit logic
      at the bottom of the file is never lost.
    """
    text = str(source or "").replace("\r\n", "\n")
    if len(text) <= max_chars:
        return text

    is_mql5 = str(source_kind or "").lower() in ("mql5", "mq5", "mt5") or bool(
        re.search(r"\b(OnTick|OnInit|#property\s+copyright|CopyRates|CTrade)\b", text)
    )

    if is_mql5:
        blocks = _split_mql5_blocks(text)
        kept: List[str] = []
        omitted: List[str] = []
        for name, body in blocks:
            low = name.lower()
            if name in ("__header__", "__globals__"):
                cleaned = body.strip()
                if cleaned and any(ln.strip() and not ln.strip().startswith("//") for ln in cleaned.splitlines()):
                    kept.append(cleaned)
                continue
            is_boiler = any(low.startswith(pref) for pref in _MQL5_BOILERPLATE_PREFIXES)
            is_core = bool(re.search(r"^(OnInit|OnTick|OnBar|NewDay|CalcDistance|ModeDistance|CalcLots|LotsForRisk|CalculateRange|PrepareRange|BuildOrder|StartSide|CheckCross|RunSide|MaintainOrders|ManageStops|ClosePositions|DeletePending|ScanTrades|RecountTrades)$", name, re.I))
            if is_boiler and not is_core:
                omitted.append(name)
                continue
            kept.append(body.strip())

        note = (
            f"// [CRAVE COMPACTOR: omitted {len(omitted)} UI/news/HTTP helper function(s): "
            + ", ".join(omitted[:30])
            + ("..." if len(omitted) > 30 else "")
            + "]"
        ) if omitted else ""

        compacted = "\n\n".join(x for x in ([kept[0], note, *kept[1:]] if (kept and note) else kept) if x)
        if len(compacted) <= max_chars:
            return compacted

        # Second pass: strip banner comments & alignment whitespace while keeping ALL trading functions
        compacted_slim = "\n\n".join(
            s for s in (
                _strip_mql5_noise(x) if not x.startswith("// [CRAVE COMPACTOR") else x
                for x in ([kept[0], note, *kept[1:]] if (kept and note) else kept)
            ) if s
        )
        if len(compacted_slim) <= max_chars:
            return compacted_slim

        # Third pass: prioritize header (enums/inputs) + core trading keyword functions (slimmed)
        kept_core: List[str] = []
        if note:
            kept_core.append(note)
        for name, body in blocks:
            low = name.lower()
            if name == "__header__" or (
                (not any(low.startswith(pref) for pref in _MQL5_BOILERPLATE_PREFIXES) or low in ("oninit", "ontick", "onbar"))
                and (_MQL5_TRADING_KEYWORDS.search(name) or _MQL5_TRADING_KEYWORDS.search(body))
            ):
                s = _strip_mql5_noise(body.strip())
                if s:
                    kept_core.append(s)
        compacted_core = "\n\n".join(kept_core)
        if len(compacted_core) <= max_chars:
            return compacted_core
        text = compacted_core

    # Head + tail fallback so OnTick()/final signal logic is always retained
    head_len = int(max_chars * 0.55)
    tail_len = max_chars - head_len - 120
    return (
        text[:head_len].rstrip()
        + f"\n\n// ... [CRAVE COMPACTOR: truncated {len(text) - head_len - tail_len} middle chars to keep head + trading tail] ...\n\n"
        + text[-tail_len:].lstrip()
    )

