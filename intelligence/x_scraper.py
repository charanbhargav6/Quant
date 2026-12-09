"""
CRAVE — Multi-Source X (Twitter) & Official Institutional Wire Monitor
======================================================================
Monitors high-signal macro/policy/crypto handles & central bank feeds:
  1. Official X API v2 recent search (when X_BEARER_TOKEN is configured)
  2. SocialData / Apify / RSSHub relay endpoints (when configured)
  3. Official Central Bank & Regulatory RSS/Atom feeds (Fed, ECB, BOE, RBI, SEC, BLS)
  4. Public Nitter RSS failover

Every signal runs through ``intelligence.event_classifier`` (2-stage classifier
+ deduplication) and persists into SQLite ``econ_events`` via ``EconomicCalendar``.
"""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional
import xml.etree.ElementTree as ET
import requests

from intelligence.event_classifier import classify_event, deduplicate_events

try:
    import feedparser as _feedparser
except Exception:  # optional dependency in minimal environments
    _feedparser = None

logger = logging.getLogger("crave.x_scraper")

NITTER_INSTANCES = [
    "https://nitter.net",
    "https://nitter.privacydev.net",
    "https://nitter.poast.org",
    "https://nitter.cz",
]

MONITORED_ACCOUNTS: Dict[str, Dict[str, Any]] = {
    "DeItaone": {
        "name": "Walter Bloomberg",
        "assets": ["EURUSD=X", "XAUUSD=X", "SPY", "BTCUSDT"],
    },
    "FirstSquawk": {
        "name": "First Squawk",
        "assets": ["EURUSD=X", "XAUUSD=X", "SPY", "USDJPY=X"],
    },
    "WatcherGuru": {
        "name": "Watcher.Guru",
        "assets": ["BTCUSDT", "ETHUSDT", "SPY"],
    },
    "realDonaldTrump": {
        "name": "Donald Trump",
        "assets": ["BTCUSDT", "EURUSD=X", "XAUUSD=X", "SPY"],
    },
    "federalreserve": {
        "name": "Federal Reserve",
        "assets": ["EURUSD=X", "XAUUSD=X", "BTCUSDT", "SPY"],
    },
    "elonmusk": {
        "name": "Elon Musk",
        "assets": ["BTCUSDT", "ETHUSDT"],
    },
    "saylor": {
        "name": "Michael Saylor",
        "assets": ["BTCUSDT"],
    },
}

OFFICIAL_RSS: Dict[str, str] = {
    "Fed Speeches": "https://www.federalreserve.gov/feeds/speeches.xml",
    "Fed Press Release": "https://www.federalreserve.gov/feeds/press_all.xml",
    "ECB": "https://www.ecb.europa.eu/rss/pr.html",
    "BOE": "https://www.bankofengland.co.uk/rss/news",
    "RBI": "https://rbi.org.in/pressreleases_rss.xml",
    "SEC": "https://www.sec.gov/news/pressreleases.rss",
    "BLS": "https://www.bls.gov/feed/bls_latest.rss",
}


def parse_rss_entries(content_or_url: str, timeout: int = 10) -> List[Dict[str, str]]:
    """Parse RSS/Atom via feedparser if available, else via requests + stdlib ElementTree."""
    if _feedparser is not None:
        feed = _feedparser.parse(content_or_url)
        return [
            {
                "title": str(e.get("title", "") or ""),
                "summary": str(e.get("summary", "") or e.get("description", "") or ""),
                "published": str(e.get("published", "") or e.get("updated", "") or ""),
                "link": str(e.get("link", "") or ""),
                "id": str(e.get("id", "") or e.get("link", "") or ""),
            }
            for e in (feed.entries or [])
        ]

    xml_text = content_or_url
    if content_or_url.startswith("http://") or content_or_url.startswith("https://"):
        resp = requests.get(content_or_url, timeout=timeout, headers={"User-Agent": "CRAVE-Quant/1.0"})
        if resp.status_code != 200:
            return []
        xml_text = resp.text

    entries: List[Dict[str, str]] = []
    try:
        root = ET.fromstring(xml_text)
        # Support RSS <item> and Atom <entry>
        items = root.findall(".//item")
        if not items:
            items = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for it in items:
            def _txt(*tags: str) -> str:
                for tag in tags:
                    el = it.find(tag) or it.find(f"{{http://www.w3.org/2005/Atom}}{tag}")
                    if el is not None:
                        if tag == "link" and el.attrib.get("href"):
                            return el.attrib["href"]
                        if el.text:
                            return el.text.strip()
                return ""

            link = _txt("link")
            entries.append({
                "title": _txt("title"),
                "summary": _txt("description", "summary", "content"),
                "published": _txt("pubDate", "published", "updated"),
                "link": link,
                "id": _txt("guid", "id") or link,
            })
    except Exception:
        return []
    return entries


class XScraper:
    """Monitor X/Twitter accounts and official institution feeds into the unified event store."""

    REFRESH_INTERVAL = 60
    MAX_POST_AGE_H = 12

    def __init__(self):
        self._cache: List[Dict[str, Any]] = []
        self._seen_ids: set = set()
        self._lock = threading.Lock()
        self._running = False
        self._nitter_idx = 0

    def start(self):
        if self._running:
            return
        self._running = True
        threading.Thread(target=self._refresh_loop, daemon=True, name="XScraper").start()
        logger.info("[XScraper] Started multi-source X + central bank monitor")

    def stop(self):
        self._running = False

    def get_recent_signals(self, max_age_mins: int = 30) -> List[Dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_mins)
        with self._lock:
            return [
                s for s in self._cache
                if self._parse_ts(s.get("timestamp") or s.get("published_utc", "")) > cutoff
                and s.get("urgency") in ("immediate", "watch")
            ]

    def get_asset_signals(self, crave_symbol: str, max_age_mins: int = 60) -> List[Dict[str, Any]]:
        recent = self.get_recent_signals(max_age_mins)
        return [s for s in recent if crave_symbol in s.get("assets", [])]

    def _refresh_loop(self):
        self._do_refresh()
        while self._running:
            time.sleep(self.REFRESH_INTERVAL)
            self._do_refresh()

    def _do_refresh(self):
        try:
            raw_signals: List[Dict[str, Any]] = []
            x_posts = self._fetch_x_api_v2()
            if not x_posts:
                x_posts = self._fetch_socialdata_or_relays()
            if not x_posts:
                x_posts = self._fetch_nitter_rss()
            raw_signals.extend(x_posts)
            raw_signals.extend(self._fetch_official_rss())

            use_llm = os.environ.get("CRAVE_EVENT_LLM", "0") == "1"
            classified = [classify_event(s, use_llm=use_llm) for s in raw_signals]
            deduped = deduplicate_events(classified)

            for sig in deduped:
                sig["timestamp"] = sig.get("published_utc")
                sig["text"] = sig.get("title")
                sig["sentiment"] = sig.get("directional_bias", "neutral")
                sig["signal_strength"] = sig.get("bias_confidence", 0.5)
                sig["urgency"] = (
                    "immediate"
                    if sig.get("impact_tier") in ("critical", "high") and float(sig.get("bias_confidence") or 0.0) >= 0.45
                    else "watch"
                )

            with self._lock:
                for sig in deduped:
                    uid = sig.get("event_uid", "")
                    if uid and uid not in self._seen_ids:
                        self._seen_ids.add(uid)
                        self._cache.append(sig)
                cutoff = datetime.now(timezone.utc) - timedelta(hours=self.MAX_POST_AGE_H)
                self._cache = [s for s in self._cache if self._parse_ts(s.get("timestamp", "")) > cutoff]

            if deduped:
                try:
                    from engines.economic_calendar import get_calendar
                    get_calendar().ingest_events(deduped, use_llm=False)
                except Exception as exc:
                    logger.debug(f"[XScraper] Calendar ingest skipped: {exc}")
        except Exception as exc:
            logger.error(f"[XScraper] Refresh error: {exc}")

    # ── Source 1: Official X API v2 ───────────────────────────────────────────
    def _fetch_x_api_v2(self) -> List[Dict[str, Any]]:
        token = os.environ.get("X_BEARER_TOKEN", "").strip()
        if not token:
            return []
        handles = " OR ".join(f"from:{u}" for u in MONITORED_ACCOUNTS)
        try:
            resp = requests.get(
                "https://api.twitter.com/2/tweets/search/recent",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "query": f"({handles}) -is:retweet",
                    "max_results": 25,
                    "tweet.fields": "created_at,author_id",
                    "expansions": "author_id",
                    "user.fields": "username,name",
                },
                timeout=10,
            )
            if resp.status_code != 200:
                return []
            payload = resp.json()
            users = {u["id"]: u for u in payload.get("includes", {}).get("users", [])}
            out = []
            for tw in payload.get("data", []):
                u = users.get(tw.get("author_id", ""), {})
                uname = u.get("username", "unknown")
                cfg = MONITORED_ACCOUNTS.get(uname, {})
                out.append({
                    "id": tw.get("id", ""),
                    "kind": "breaking_x",
                    "source": "x_api_v2",
                    "account": f"@{uname}",
                    "title": tw.get("text", ""),
                    "text": tw.get("text", ""),
                    "timestamp": tw.get("created_at") or datetime.now(timezone.utc).isoformat(),
                    "assets": cfg.get("assets", []),
                    "url": f"https://x.com/{uname}/status/{tw.get('id', '')}",
                })
            return out
        except Exception as exc:
            logger.debug(f"[XScraper] X API v2 failed: {exc}")
            return []

    # ── Source 2: SocialData / RSSHub Relays ──────────────────────────────────
    def _fetch_socialdata_or_relays(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        sd_key = os.environ.get("SOCIALDATA_API_KEY", "").strip()
        if sd_key:
            handles = " OR ".join(f"from:{u}" for u in MONITORED_ACCOUNTS)
            try:
                resp = requests.get(
                    "https://api.socialdata.tools/twitter/search",
                    headers={"Authorization": f"Bearer {sd_key}", "Accept": "application/json"},
                    params={"query": f"({handles}) -filter:retweets", "type": "Latest"},
                    timeout=10,
                )
                if resp.status_code == 200:
                    for tw in resp.json().get("tweets", [])[:25]:
                        uname = (tw.get("user") or {}).get("screen_name", "unknown")
                        cfg = MONITORED_ACCOUNTS.get(uname, {})
                        out.append({
                            "id": str(tw.get("id_str") or tw.get("id") or ""),
                            "kind": "breaking_x",
                            "source": "socialdata",
                            "account": f"@{uname}",
                            "title": tw.get("full_text") or tw.get("text") or "",
                            "text": tw.get("full_text") or tw.get("text") or "",
                            "timestamp": self._normalize_ts(tw.get("tweet_created_at", "")),
                            "assets": cfg.get("assets", []),
                            "url": f"https://x.com/{uname}/status/{tw.get('id_str') or tw.get('id') or ''}",
                        })
            except Exception as exc:
                logger.debug(f"[XScraper] SocialData failed: {exc}")

        relay_urls = [u.strip().rstrip("/") for u in os.environ.get("X_RELAY_URLS", "").split(",") if u.strip()]
        for base in relay_urls:
            for uname, cfg in MONITORED_ACCOUNTS.items():
                try:
                    for entry in parse_rss_entries(f"{base}/twitter/user/{uname}")[:5]:
                        out.append({
                            "id": entry["id"],
                            "kind": "breaking_x",
                            "source": "rsshub",
                            "account": f"@{uname}",
                            "title": entry["title"] or entry["summary"],
                            "timestamp": self._normalize_ts(entry["published"]),
                            "assets": cfg.get("assets", []),
                            "url": entry["link"],
                        })
                except Exception:
                    continue
        return out

    # ── Source 3: Nitter RSS Failover ─────────────────────────────────────────
    def _fetch_nitter_rss(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for username, cfg in MONITORED_ACCOUNTS.items():
            for _ in range(len(NITTER_INSTANCES)):
                instance = NITTER_INSTANCES[self._nitter_idx % len(NITTER_INSTANCES)]
                try:
                    entries = parse_rss_entries(f"{instance}/{username}/rss", timeout=8)
                    if not entries:
                        self._nitter_idx += 1
                        continue
                    for entry in entries[:5]:
                        text = entry["title"] or entry["summary"]
                        if not text:
                            continue
                        results.append({
                            "id": entry["id"],
                            "kind": "breaking_x",
                            "source": "nitter",
                            "account": f"@{username}",
                            "title": text,
                            "timestamp": self._normalize_ts(entry["published"]),
                            "assets": cfg.get("assets", []),
                            "url": entry["link"],
                        })
                    break
                except Exception:
                    self._nitter_idx += 1
        return results

    # ── Source 4: Official Central Bank / SEC / BLS Feeds ─────────────────────
    def _fetch_official_rss(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for source_name, url in OFFICIAL_RSS.items():
            try:
                for entry in parse_rss_entries(url, timeout=8)[:4]:
                    text = f"{entry['title']} {entry['summary']}".strip()
                    if not text:
                        continue
                    results.append({
                        "id": entry["id"] or entry["link"],
                        "kind": "central_bank",
                        "source": "official_rss",
                        "account": source_name,
                        "title": entry["title"][:240] or text[:240],
                        "summary": text[:400],
                        "timestamp": self._normalize_ts(entry["published"]),
                        "url": entry["link"],
                    })
            except Exception as exc:
                logger.debug(f"[XScraper] {source_name} RSS failed: {exc}")
        return results

    def _normalize_ts(self, ts: str) -> str:
        if not ts:
            return datetime.now(timezone.utc).isoformat()
        try:
            return parsedate_to_datetime(ts).astimezone(timezone.utc).isoformat()
        except Exception:
            try:
                dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()
            except Exception:
                return datetime.now(timezone.utc).isoformat()

    def _parse_ts(self, ts: str) -> datetime:
        if not ts:
            return datetime.min.replace(tzinfo=timezone.utc)
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)


_scraper: Optional[XScraper] = None


def get_x_scraper() -> XScraper:
    global _scraper
    if _scraper is None:
        _scraper = XScraper()
    return _scraper
