"""
Two-Stage High-Impact Event & Breaking News Classifier.

Stage 1 (Fast Deterministic Rule/Entity Filter):
  - Normalizes & deduplicates overlapping breaking news items from X + wires
  - Scores source credibility cleanly
  - Extracts macro currencies & maps them to CRAVE symbols
  - Detects event category (rate_decision, inflation_print, labor_report,
    tariff_geopolitics, exchange_outage, earnings, macro)
  - Computes Surprise Z-Score = (Actual - Forecast) / Historical_StdDev

Stage 2 (LLM Semantic Scorer via intelligence/llm_router):
  - Optionally enriches breaking/ambiguous events with impact_tier,
    directional_bias, bias_confidence, horizon, and concise event summary,
    with deterministic Stage 1 fallback when LLM keys are absent or rate-limited.
"""

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


SOURCE_CREDIBILITY: Dict[str, float] = {
    "official_rss": 0.98,
    "federal_reserve": 0.98,
    "ecb": 0.97,
    "boe": 0.97,
    "boj": 0.97,
    "rbi": 0.97,
    "sec": 0.97,
    "bls": 0.98,
    "tradingview": 0.92,
    "forexfactory": 0.92,
    "investing": 0.90,
    "x_api_v2": 0.88,
    "socialdata": 0.86,
    "apify": 0.84,
    "rsshub": 0.82,
    "nitter": 0.78,
    "newsapi": 0.78,
    "gdelt": 0.75,
    "gnews": 0.74,
    "schedule_fallback": 0.90,
}

WIRE_HANDLE_BOOST: Dict[str, float] = {
    "@federalreserve": 0.98,
    "@ecb": 0.97,
    "@bankofengland": 0.97,
    "@secgov": 0.97,
    "@deitaone": 0.93,
    "@firstsquawk": 0.92,
    "@watcherguru": 0.85,
    "@realdonaldtrump": 0.90,
    "@elonmusk": 0.84,
    "@saylor": 0.80,
}

CURRENCY_TO_ASSETS: Dict[str, List[str]] = {
    "USD": ["EURUSD=X", "GBPUSD=X", "USDJPY=X", "AUDUSD=X", "XAUUSD=X", "BTCUSDT", "SPY"],
    "EUR": ["EURUSD=X", "EURGBP=X", "EURJPY=X"],
    "GBP": ["GBPUSD=X", "EURGBP=X"],
    "JPY": ["USDJPY=X", "EURJPY=X"],
    "AUD": ["AUDUSD=X"],
    "CHF": ["USDCHF=X", "EURUSD=X"],
    "INR": ["NIFTY50", "BANKNIFTY", "USDINR"],
    "XAU": ["XAUUSD=X", "XAGUSD=X"],
    "BTC": ["BTCUSDT", "ETHUSDT"],
}

CATEGORY_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("rate_decision", ("fomc", "rate decision", "interest rate", "ecb", "boe", "boj", "rbi", "mpc", "powell", "lagarde", "bailey", "ueda", "taper", "qe", "fed")),
    ("inflation_print", ("cpi", "pce", "ppi", "inflation", "consumer price", "core price")),
    ("labor_report", ("nfp", "non-farm", "nonfarm", "payroll", "unemployment", "jobless", "adp", "jolts")),
    ("tariff_geopolitics", ("tariff", "sanction", "trade war", "missile", "invasion", "ceasefire", "embargo", "conflict")),
    ("exchange_outage", ("hack", "exploit", "outage", "halt", "insolvency", "depeg", "sec", "etf approval", "binance", "coinbase")),
    ("earnings", ("earnings", "eps", "guidance", "revenue beat", "revenue miss", "quarterly results")),
)

ENTITY_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("XAUUSD=X", ("gold", "xau", "bullion", "precious metal", "safe haven")),
    ("EURUSD=X", ("euro", "eurusd", "ecb", "eurozone", "lagarde", "usd", "dollar", "fed", "powell", "fomc", "cpi", "nfp")),
    ("GBPUSD=X", ("pound", "sterling", "gbpusd", "boe", "bank of england", "bailey")),
    ("USDJPY=X", ("yen", "usdjpy", "boj", "bank of japan", "ueda")),
    ("AUDUSD=X", ("aussie", "audusd", "rba", "australia")),
    ("BTCUSDT", ("bitcoin", "btc", "spot etf", "microstrategy", "saylor", "crypto")),
    ("ETHUSDT", ("ethereum", "eth", "defi")),
    ("SPY", ("s&p", "sp500", "nasdaq", "dow", "fomc", "cpi", "nfp", "powell", "tariff", "earnings", "spy")),
    ("NIFTY50", ("nifty", "rbi", "india", "sensex", "banknifty")),
)


def parse_numeric_release(val: Any) -> Optional[float]:
    """Parse macro strings like '256K', '3.1%', '-0.2M', '$1.5B', '+150,000' -> float."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().upper().replace(",", "").replace("$", "").replace("%", "").replace("+", "")
    if not s or s in ("-", "--", "N/A", "NA", "NONE"):
        return None
    mult = 1.0
    if s.endswith("K"):
        mult, s = 1e3, s[:-1]
    elif s.endswith("M"):
        mult, s = 1e6, s[:-1]
    elif s.endswith("B"):
        mult, s = 1e9, s[:-1]
    elif s.endswith("T"):
        mult, s = 1e12, s[:-1]
    try:
        num = float(s) * mult
        return num if math.isfinite(num) else None
    except ValueError:
        return None


def compute_surprise_z(
    actual: Any,
    forecast: Any,
    history_pairs: Optional[Iterable[Tuple[Any, Any]]] = None,
) -> Optional[float]:
    """Compute standardized economic surprise Z-score: (Actual - Forecast) / HistStd."""
    a = parse_numeric_release(actual)
    f = parse_numeric_release(forecast)
    if a is None or f is None:
        return None
    diff = a - f
    diffs: List[float] = []
    for ha, hf in (history_pairs or ()):
        pa = parse_numeric_release(ha)
        pf = parse_numeric_release(hf)
        if pa is not None and pf is not None:
            diffs.append(pa - pf)
    if len(diffs) >= 3:
        mean = sum(diffs) / len(diffs)
        var = sum((x - mean) ** 2 for x in diffs) / max(1, len(diffs) - 1)
        std = math.sqrt(var)
    else:
        std = 0.0
    if std <= 1e-9:
        # Safe fallback dispersion proportional to consensus magnitude (or 1.0 for near-zero consensus)
        std = max(abs(f) * 0.15, abs(diff) * 0.5, 1e-3) if (abs(f) > 1e-9 or abs(diff) > 1e-9) else 1.0
    z = max(-10.0, min(10.0, diff / std))
    return round(float(z), 3)


def make_event_uid(kind: str, title: str, event_utc: str, extra_id: str = "") -> str:
    """Create a deterministic, collision-resistant event UID."""
    norm_title = re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()
    bucket = str(extra_id or "").strip() or str(event_utc or "")[:13]
    raw = f"{kind}|{norm_title[:100]}|{bucket}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:20]


def detect_category(text: str, currency: str = "") -> str:
    low = str(text or "").lower()
    for cat, kws in CATEGORY_KEYWORDS:
        if any(kw in low for kw in kws):
            return cat
    return "macro"


def extract_assets(text: str, currency: str = "", country: str = "", seed_assets: Optional[Iterable[str]] = None) -> List[str]:
    low = str(text or "").lower()
    found: List[str] = []
    for a in (seed_assets or ()):
        if a and a not in found:
            found.append(a)
    ccy = str(currency or "").upper()
    if ccy in CURRENCY_TO_ASSETS:
        for a in CURRENCY_TO_ASSETS[ccy]:
            if a not in found:
                found.append(a)
    ctry = str(country or "").upper()
    ctry_ccy = {"US": "USD", "EU": "EUR", "EA": "EUR", "EZ": "EUR", "GB": "GBP", "UK": "GBP", "JP": "JPY", "IN": "INR", "AU": "AUD"}.get(ctry)
    if ctry_ccy and ctry_ccy in CURRENCY_TO_ASSETS:
        for a in CURRENCY_TO_ASSETS[ctry_ccy]:
            if a not in found:
                found.append(a)
    for sym, kws in ENTITY_PATTERNS:
        if any(kw in low for kw in kws) and sym not in found:
            found.append(sym)
    return found


def compute_credibility(source: str, account: str = "") -> float:
    base = SOURCE_CREDIBILITY.get(str(source or "").lower(), 0.70)
    acct = str(account or "").strip().lower()
    if acct and acct in WIRE_HANDLE_BOOST:
        return round(max(base, WIRE_HANDLE_BOOST[acct]), 2)
    return round(base, 2)


def _stage1_sentiment_and_impact(text: str, category: str, surprise_z: Optional[float], credibility: float, raw_impact: str = "") -> Tuple[str, str, float, str]:
    low = str(text or "").lower()
    raw_imp = str(raw_impact or "").lower()

    if raw_imp in ("critical", "high", "medium", "low"):
        impact = raw_imp
    elif any(k in low for k in ("emergency", "fomc", "nfp", "non-farm", "cpi", "rate decision", "tariff", "hack", "outage", "powell", "war")):
        impact = "critical" if credibility >= 0.90 and any(k in low for k in ("fomc", "emergency", "nfp", "rate decision")) else "high"
    elif category in ("rate_decision", "inflation_print", "labor_report", "tariff_geopolitics", "exchange_outage"):
        impact = "high"
    else:
        impact = "medium"

    if surprise_z is not None and abs(surprise_z) >= 2.0 and impact == "high":
        impact = "critical"

    bull_hits = sum(1 for k in ("cut", "dovish", "stimulus", "rally", "surge", "beat", "approval", "etf approved", "ceasefire", "deal") if k in low)
    bear_hits = sum(1 for k in ("hike", "hawkish", "tighten", "tariff", "sanction", "recession", "miss", "hack", "outage", "war", "plunge", "crash") if k in low)

    bias = "neutral"
    conf = 0.35
    if surprise_z is not None:
        if surprise_z >= 0.5:
            bias = "bullish"
            conf = min(0.95, 0.55 + 0.12 * min(abs(surprise_z), 3.0))
        elif surprise_z <= -0.5:
            bias = "bearish"
            conf = min(0.95, 0.55 + 0.12 * min(abs(surprise_z), 3.0))
    elif bull_hits > bear_hits:
        bias = "bullish"
        conf = min(0.85, 0.50 + 0.15 * bull_hits)
    elif bear_hits > bull_hits:
        bias = "bearish"
        conf = min(0.85, 0.50 + 0.15 * bear_hits)

    horizon = "macro_shift" if category in ("rate_decision", "inflation_print", "tariff_geopolitics") else "spike_minutes"
    return impact, bias, round(float(conf), 2), horizon


def deduplicate_events(events: List[Dict[str, Any]], similarity_threshold: float = 0.72) -> List[Dict[str, Any]]:
    """Deduplicate breaking items across X + newswires using normalized token Jaccard overlap + credibility priority."""
    ordered = sorted(events, key=lambda e: float(e.get("credibility") or 0.0), reverse=True)
    kept: List[Dict[str, Any]] = []
    kept_tokens: List[Tuple[str, set]] = []
    for ev in ordered:
        title = str(ev.get("title") or ev.get("text") or "").strip()
        ts_day = str(ev.get("event_utc") or "")[:10]
        toks = set(re.findall(r"[a-z0-9]{2,}", title.lower()))
        if not toks:
            continue
        is_dup = False
        for k_day, k_toks in kept_tokens:
            if k_day and ts_day and k_day != ts_day:
                continue
            inter = len(toks & k_toks)
            union = len(toks | k_toks)
            if union > 0 and (inter / union) >= similarity_threshold:
                is_dup = True
                break
        if not is_dup:
            kept.append(ev)
            kept_tokens.append((ts_day, toks))
    return kept


def classify_event(
    raw_item: Dict[str, Any],
    *,
    history_pairs: Optional[Iterable[Tuple[Any, Any]]] = None,
    use_llm: bool = False,
    llm_fn: Optional[Callable[[str, str], str]] = None,
) -> Dict[str, Any]:
    """
    Classify a raw calendar event, X post, or news headline via Stage 1 (rules/entities/Z-score)
    and optional Stage 2 LLM semantic classification.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    kind = str(raw_item.get("kind") or ("breaking_x" if raw_item.get("account") else "scheduled"))
    source = str(raw_item.get("source") or ("nitter" if raw_item.get("account") else "unknown")).lower()
    account = str(raw_item.get("account") or "")
    title = str(raw_item.get("title") or raw_item.get("name") or raw_item.get("event") or raw_item.get("text") or "").strip()
    text_body = f"{title} {raw_item.get('summary') or ''} {raw_item.get('text') or ''}".strip()
    currency = str(raw_item.get("currency") or "").upper()
    country = str(raw_item.get("country") or "").upper()
    event_utc = str(raw_item.get("event_utc") or raw_item.get("datetime") or raw_item.get("time_utc") or raw_item.get("timestamp") or raw_item.get("published") or now_iso)
    published_utc = str(raw_item.get("published_utc") or raw_item.get("timestamp") or raw_item.get("published") or event_utc)
    actual = str(raw_item.get("actual") or "").strip()
    forecast = str(raw_item.get("forecast") or "").strip()
    previous = str(raw_item.get("previous") or "").strip()

    category = raw_item.get("category") or detect_category(text_body, currency=currency)
    credibility = compute_credibility(source, account=account)
    assets = extract_assets(text_body, currency=currency, country=country, seed_assets=raw_item.get("assets") or raw_item.get("affects"))
    surprise_z = raw_item.get("surprise_z")
    if surprise_z is None:
        surprise_z = compute_surprise_z(actual, forecast, history_pairs=history_pairs)

    impact, bias, bias_conf, horizon = _stage1_sentiment_and_impact(
        text_body, category, surprise_z, credibility, raw_impact=str(raw_item.get("impact_tier") or raw_item.get("impact") or "")
    )
    summary = str(raw_item.get("summary") or title[:240])

    # Stage 2: Optional semantic upgrade via LLM Router on breaking / high-uncertainty items
    if use_llm and title:
        try:
            sys_prompt = (
                "You are a quantitative macro & breaking news classifier. "
                'Reply ONLY with JSON: {"impact_tier":"critical|high|medium|low",'
                '"directional_bias":"bullish|bearish|hawkish|dovish|neutral|volatile",'
                '"bias_confidence":0.0,"horizon":"spike_minutes|macro_shift","summary":"1 sentence"}.'
            )
            user_prompt = f"Source: {source} {account}\nCurrency: {currency}\nHeadline/Post: {text_body[:800]}"
            if llm_fn is not None:
                raw_llm = llm_fn(sys_prompt, user_prompt)
            else:
                from intelligence.llm_router import get_llm_router
                raw_llm, _prov, _model = get_llm_router().chat_simple(
                    user_prompt, system=sys_prompt, timeout=15.0, max_tokens=220, temperature=0.1
                )
            m = re.search(r"\{.*\}", str(raw_llm or ""), re.S)
            if m:
                parsed = json.loads(m.group(0))
                if parsed.get("impact_tier") in ("critical", "high", "medium", "low"):
                    impact = parsed["impact_tier"]
                if parsed.get("directional_bias") in ("bullish", "bearish", "hawkish", "dovish", "neutral", "volatile"):
                    bias = parsed["directional_bias"]
                if parsed.get("bias_confidence") is not None:
                    bias_conf = max(0.0, min(1.0, float(parsed["bias_confidence"])))
                if parsed.get("horizon") in ("spike_minutes", "macro_shift"):
                    horizon = parsed["horizon"]
                if parsed.get("summary"):
                    summary = str(parsed["summary"])[:400]
        except Exception:
            pass  # Deterministic Stage 1 already populated all fields

    uid = str(raw_item.get("event_uid") or make_event_uid(kind, title, event_utc, extra_id=str(raw_item.get("id") or "")))
    return {
        "event_uid": uid,
        "kind": kind,
        "source": source,
        "category": category,
        "title": title[:300],
        "currency": currency,
        "country": country,
        "impact_tier": impact,
        "event_utc": event_utc,
        "published_utc": published_utc,
        "ingested_utc": now_iso,
        "actual": actual,
        "forecast": forecast,
        "previous": previous,
        "surprise_z": surprise_z,
        "directional_bias": bias,
        "bias_confidence": bias_conf,
        "horizon": horizon,
        "credibility": credibility,
        "assets": assets,
        "affects": assets,
        "summary": summary,
        "url": str(raw_item.get("url") or ""),
        "account": account,
    }
