"""
CRAVE — Unified Economic & Breaking Event Calendar Guard
=========================================================
Manages hard no-trade blackout windows, event-volatility scaling, Surprise Z-scores,
and point-in-time historical event queries for both live trading and backtest parity.

Sources:
  1. TradingView Economic Calendar API
  2. ForexFactory weekly JSON feed (via NewsSentinel or direct)
  3. Built-in 2025-2027 FOMC / RBI MPC / monthly NFP fallback schedules
  4. SQLite ``econ_events`` persistence (including breaking X/Twitter & central bank wires)
"""

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
import time
import requests

from intelligence.event_classifier import (
    classify_event,
    compute_surprise_z,
    deduplicate_events,
    extract_assets,
    make_event_uid,
)

logger = logging.getLogger("crave.economic_calendar")

CRAVE_ROOT = Path(os.environ.get("CRAVE_ROOT", Path(__file__).resolve().parents[1]))
CACHE_PATH = CRAVE_ROOT / "data" / "calendar_cache.json"
CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)

BLACKOUT_BEFORE_MIN = 30
BLACKOUT_AFTER_MIN = 30
PRE_EVENT_WARN_MIN = 60

# Confirmed FOMC rate decision dates 2025-2027 (UTC 18:00/19:00 release window)
FOMC_DATES_2025_2027 = [
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18",
    "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-05-06", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-10-27", "2027-12-08",
]

# Confirmed / scheduled RBI MPC dates 2025-2027 (India, UTC 04:30/05:00 release)
RBI_DATES_2025_2027 = [
    "2025-02-07", "2025-04-09", "2025-06-06", "2025-08-06",
    "2025-10-08", "2025-12-05",
    "2026-02-06", "2026-04-07", "2026-06-05", "2026-08-05",
    "2026-10-07", "2026-12-04",
    "2027-02-05", "2027-04-07", "2027-06-04", "2027-08-06",
]

FOREXFACTORY_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def _parse_utc(ts: Any) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _symbol_matches_assets(symbol: str, assets: List[str]) -> bool:
    if not symbol or not assets:
        return True
    sym_up = symbol.upper()
    sym_base = sym_up.replace("=X", "")
    for a in assets:
        au = str(a or "").upper()
        if not au:
            continue
        ab = au.replace("=X", "")
        if au in sym_up or sym_up in au or ab in sym_base or sym_base in ab:
            return True
    return False


class EconomicCalendar:
    """Unified economic calendar + breaking event gate backed by SQLite & JSON cache."""

    def __init__(self, db_manager=None):
        self._db = db_manager
        self._cache: List[Dict[str, Any]] = []
        self._cache_ts: float = 0.0
        self._refresh_interval = 3600 * 6
        self._load_cache()
        self._inject_known_events()
        self._sync_to_db(self._cache)

    def _get_db(self):
        if self._db is not None:
            return self._db
        try:
            from core.database_manager import db
            return db
        except Exception:
            return None

    def _sync_to_db(self, events: List[Dict[str, Any]]) -> None:
        database = self._get_db()
        if database is None or not events:
            return
        normalized = []
        for ev in events:
            hist = database.get_event_surprise_history(ev.get("title") or ev.get("name") or "")
            classified = classify_event(ev, history_pairs=hist, use_llm=False)
            normalized.append(classified)
        try:
            database.upsert_econ_events(normalized)
        except Exception as exc:
            logger.debug(f"[EconCal] DB sync skipped: {exc}")

    def ingest_events(self, raw_events: List[Dict[str, Any]], use_llm: bool = False) -> List[Dict[str, Any]]:
        """Classify, deduplicate, and persist calendar/breaking events into memory + SQLite."""
        if not raw_events:
            return []
        database = self._get_db()
        classified: List[Dict[str, Any]] = []
        for raw in raw_events:
            hist = database.get_event_surprise_history(raw.get("title") or raw.get("name") or raw.get("event") or "") if database else []
            item = classify_event(raw, history_pairs=hist, use_llm=use_llm)
            # Normalize legacy calendar keys alongside unified schema keys
            item.setdefault("name", item["title"])
            item.setdefault("datetime", item["event_utc"])
            item.setdefault("impact", item["impact_tier"])
            classified.append(item)

        deduped = deduplicate_events(classified)
        if database and deduped:
            try:
                database.upsert_econ_events(deduped)
            except Exception as exc:
                logger.debug(f"[EconCal] ingest DB error: {exc}")

        existing = {e.get("event_uid") or make_event_uid(e.get("kind", "scheduled"), e.get("name", ""), e.get("datetime", "")): e for e in self._cache}
        for item in deduped:
            existing[item["event_uid"]] = item
        self._cache = list(existing.values())
        self._save_cache()
        return deduped

    def _all_events(self, now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
        events_by_uid: Dict[str, Dict[str, Any]] = {}
        for e in self._cache:
            uid = e.get("event_uid") or make_event_uid(e.get("kind", "scheduled"), e.get("name") or e.get("title", ""), e.get("datetime") or e.get("event_utc", ""))
            events_by_uid[uid] = e

        database = self._get_db()
        if database is not None:
            try:
                as_of = now_utc.astimezone(timezone.utc).isoformat() if now_utc else None
                db_rows = database.get_econ_events(as_of_utc=as_of, limit=400)
                for r in db_rows:
                    r.setdefault("name", r.get("title", ""))
                    r.setdefault("datetime", r.get("event_utc", ""))
                    r.setdefault("impact", r.get("impact_tier", "medium"))
                    events_by_uid[r["event_uid"]] = r
            except Exception as exc:
                logger.debug(f"[EconCal] DB query fallback: {exc}")
        return list(events_by_uid.values())

    # ─────────────────────────────────────────────────────────────────────────
    # MAIN BLACKOUT & RISK-SCALING CHECKS
    # ─────────────────────────────────────────────────────────────────────────

    def is_blackout_now(
        self,
        symbol: str = "",
        now_utc: Optional[datetime] = None,
        before_min: int = BLACKOUT_BEFORE_MIN,
        after_min: int = BLACKOUT_AFTER_MIN,
    ) -> Dict[str, Any]:
        """Return active blackout status for ``symbol`` at ``now_utc`` (defaults to current UTC)."""
        if now_utc is None:
            self._maybe_refresh()
        now = _parse_utc(now_utc) or datetime.now(timezone.utc)
        events = self._all_events(now_utc=now if now_utc is not None else None)

        upcoming: List[tuple] = []
        for event in events:
            impact = str(event.get("impact_tier") or event.get("impact") or "high").lower()
            if impact not in ("critical", "high"):
                continue
            event_dt = _parse_utc(event.get("event_utc") or event.get("datetime"))
            if event_dt is None:
                continue
            assets = event.get("assets") or event.get("affects") or []
            if symbol and not _symbol_matches_assets(symbol, assets):
                continue

            kind = str(event.get("kind") or "scheduled")
            eff_before = 0 if kind.startswith("breaking") else int(before_min)
            eff_after = 20 if kind.startswith("breaking") else int(after_min)
            before_start = event_dt - timedelta(minutes=eff_before)
            after_end = event_dt + timedelta(minutes=eff_after)

            if before_start <= now <= after_end:
                mins_until_clear = max(0, int((after_end - now).total_seconds() / 60))
                title = event.get("title") or event.get("name") or "High-Impact Event"
                return {
                    "blackout": True,
                    "reason": (
                        f"🚫 {title} ({impact.upper()}) blackout window "
                        f"({eff_before}m before / {eff_after}m after). "
                        f"Clears in {mins_until_clear} min."
                    ),
                    "event": event,
                    "minutes_until_clear": mins_until_clear,
                    "next_event": None,
                }

            if event_dt > now:
                upcoming.append((event_dt, event))

        next_event = None
        if upcoming:
            upcoming.sort(key=lambda pair: pair[0])
            nxt_dt, nxt_ev = upcoming[0]
            next_event = {**nxt_ev, "minutes_away": int((nxt_dt - now).total_seconds() / 60)}

        return {
            "blackout": False,
            "reason": "",
            "event": None,
            "minutes_until_clear": 0,
            "next_event": next_event,
        }

    def get_event_volatility_scale(self, symbol: str = "", now_utc: Optional[datetime] = None) -> float:
        """Return position risk multiplier based on event proximity (0.0 blackout, 0.5 pre/post caution, 1.0 normal)."""
        status = self.is_blackout_now(symbol, now_utc=now_utc)
        if status.get("blackout"):
            return 0.0
        nxt = status.get("next_event")
        if nxt and int(nxt.get("minutes_away", 999)) <= PRE_EVENT_WARN_MIN:
            return 0.5
        return 1.0

    def get_upcoming_events(self, hours: int = 24, symbol: str = "", now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Return upcoming events in the next N hours sorted ascending."""
        if now_utc is None:
            self._maybe_refresh()
        now = _parse_utc(now_utc) or datetime.now(timezone.utc)
        cutoff = now + timedelta(hours=hours)
        result = []
        for e in self._all_events():
            dt = _parse_utc(e.get("event_utc") or e.get("datetime"))
            if dt is None or not (now <= dt <= cutoff):
                continue
            assets = e.get("assets") or e.get("affects") or []
            if symbol and not _symbol_matches_assets(symbol, assets):
                continue
            in_min = int((dt - now).total_seconds() / 60)
            result.append({
                **e,
                "name": e.get("title") or e.get("name", ""),
                "datetime": dt.isoformat(),
                "in_minutes": in_min,
            })
        return sorted(result, key=lambda item: item["in_minutes"])

    def export_historical_events(
        self,
        start_utc: str,
        end_utc: str,
        symbol: str = "",
        impact_tiers: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Export point-in-time historical events for BacktestContext / backtest parity."""
        tiers = [t.lower() for t in (impact_tiers or ["critical", "high"])]
        start_dt = _parse_utc(start_utc)
        end_dt = _parse_utc(end_utc)
        out: List[Dict[str, Any]] = []
        for ev in self._all_events():
            imp = str(ev.get("impact_tier") or ev.get("impact") or "high").lower()
            if tiers and imp not in tiers:
                continue
            dt = _parse_utc(ev.get("event_utc") or ev.get("datetime"))
            if dt is None:
                continue
            if start_dt and dt < start_dt:
                continue
            if end_dt and dt > end_dt:
                continue
            assets = ev.get("assets") or ev.get("affects") or []
            if symbol and not _symbol_matches_assets(symbol, assets):
                continue
            out.append({
                "event_uid": ev.get("event_uid", ""),
                "title": ev.get("title") or ev.get("name", ""),
                "kind": ev.get("kind", "scheduled"),
                "impact_tier": imp,
                "event_utc": dt.isoformat(),
                "published_utc": ev.get("published_utc") or dt.isoformat(),
                "surprise_z": ev.get("surprise_z"),
                "directional_bias": ev.get("directional_bias", "neutral"),
                "assets": assets,
            })
        return sorted(out, key=lambda e: e["event_utc"])

    # ─────────────────────────────────────────────────────────────────────────
    # DATA REFRESH
    # ─────────────────────────────────────────────────────────────────────────

    def _maybe_refresh(self):
        if time.time() - self._cache_ts < self._refresh_interval:
            return
        try:
            fetched: List[Dict[str, Any]] = []
            fetched.extend(self._fetch_tradingview())
            fetched.extend(self._fetch_forex_factory())
            if fetched:
                self.ingest_events(fetched, use_llm=False)
            self._inject_known_events()
            self._sync_to_db(self._cache)
            self._cache_ts = time.time()
            self._save_cache()
            logger.info(f"[EconCal] Refreshed: {len(self._cache)} events cached")
        except Exception as exc:
            logger.debug(f"[EconCal] Refresh failed (using cached): {exc}")

    def _fetch_tradingview(self) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        try:
            now = datetime.now(timezone.utc)
            start = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            end = (now + timedelta(days=14)).strftime("%Y-%m-%d")
            resp = requests.get(
                "https://economic-calendar.tradingview.com/events",
                params={
                    "from": f"{start}T00:00:00.000Z",
                    "to": f"{end}T23:59:59.000Z",
                    "countries": "US,EU,GB,JP,IN",
                    "importance": "1",
                },
                timeout=10,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if resp.status_code == 200:
                for e in resp.json().get("result", []):
                    title = e.get("title", "Unknown")
                    country = e.get("country", "")
                    dt_str = e.get("date", "")
                    actual = "" if e.get("actual") is None else str(e.get("actual"))
                    forecast = "" if e.get("forecast") is None else str(e.get("forecast"))
                    prev = "" if e.get("previous") is None else str(e.get("previous"))
                    events.append({
                        "kind": "scheduled",
                        "source": "tradingview",
                        "title": title,
                        "name": title,
                        "event_utc": dt_str,
                        "datetime": dt_str,
                        "country": country,
                        "currency": e.get("currency", ""),
                        "impact": "high",
                        "impact_tier": "high",
                        "actual": actual,
                        "forecast": forecast,
                        "previous": prev,
                        "assets": self._get_affects(country, title),
                    })
        except Exception as exc:
            logger.debug(f"[EconCal] TradingView calendar fetch failed: {exc}")
        return events

    def _fetch_forex_factory(self) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        try:
            resp = requests.get(FOREXFACTORY_URL, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code == 200:
                for e in resp.json():
                    imp_raw = str(e.get("impact") or "").lower()
                    if imp_raw not in ("high", "medium"):
                        continue
                    dt_raw = str(e.get("date") or "").strip()
                    dt_parsed = _parse_utc(dt_raw)
                    dt_iso = dt_parsed.isoformat() if dt_parsed else datetime.now(timezone.utc).isoformat()
                    ccy = str(e.get("country") or "").upper()
                    title = str(e.get("title") or "")
                    events.append({
                        "kind": "scheduled",
                        "source": "forexfactory",
                        "title": title,
                        "name": title,
                        "event_utc": dt_iso,
                        "datetime": dt_iso,
                        "currency": ccy,
                        "country": ccy[:2] if len(ccy) >= 2 else "",
                        "impact": imp_raw,
                        "impact_tier": imp_raw,
                        "actual": str(e.get("actual") or ""),
                        "forecast": str(e.get("forecast") or ""),
                        "previous": str(e.get("previous") or ""),
                        "assets": extract_assets(title, currency=ccy),
                    })
        except Exception as exc:
            logger.debug(f"[EconCal] ForexFactory calendar fetch failed: {exc}")
        return events

    def _inject_known_events(self):
        """Inject known 2025-2027 FOMC, RBI, and monthly NFP windows into cache."""
        existing_keys = {f"{e.get('name') or e.get('title', '')}_{str(e.get('datetime') or e.get('event_utc', ''))[:13]}" for e in self._cache}
        now = datetime.now(timezone.utc)

        for date_str in FOMC_DATES_2025_2027:
            event_dt = f"{date_str}T19:00:00+00:00"
            key = f"FOMC Rate Decision_{event_dt[:13]}"
            if key not in existing_keys:
                existing_keys.add(key)
                self._cache.append({
                    "kind": "scheduled",
                    "source": "schedule_fallback",
                    "name": "FOMC Rate Decision",
                    "title": "FOMC Rate Decision",
                    "datetime": event_dt,
                    "event_utc": event_dt,
                    "country": "US",
                    "currency": "USD",
                    "impact": "critical",
                    "impact_tier": "critical",
                    "affects": ["EURUSD=X", "GBPUSD=X", "XAUUSD=X", "SPY", "BTCUSDT", "NIFTY50"],
                    "assets": ["EURUSD=X", "GBPUSD=X", "XAUUSD=X", "SPY", "BTCUSDT", "NIFTY50"],
                })

        for date_str in RBI_DATES_2025_2027:
            event_dt = f"{date_str}T04:30:00+00:00"
            key = f"RBI MPC Rate Decision_{event_dt[:13]}"
            if key not in existing_keys:
                existing_keys.add(key)
                self._cache.append({
                    "kind": "scheduled",
                    "source": "schedule_fallback",
                    "name": "RBI MPC Rate Decision",
                    "title": "RBI MPC Rate Decision",
                    "datetime": event_dt,
                    "event_utc": event_dt,
                    "country": "IN",
                    "currency": "INR",
                    "impact": "high",
                    "impact_tier": "high",
                    "affects": ["NIFTY50", "BANKNIFTY", "USDINR"],
                    "assets": ["NIFTY50", "BANKNIFTY", "USDINR"],
                })

        for month_offset in range(-1, 6):
            year = now.year + (now.month - 1 + month_offset) // 12
            month = (now.month - 1 + month_offset) % 12 + 1
            first_friday = self._first_friday(year, month)
            if first_friday:
                event_dt = first_friday.strftime("%Y-%m-%dT13:30:00+00:00")
                key = f"NFP (Non-Farm Payrolls)_{event_dt[:13]}"
                if key not in existing_keys:
                    existing_keys.add(key)
                    self._cache.append({
                        "kind": "scheduled",
                        "source": "schedule_fallback",
                        "name": "NFP (Non-Farm Payrolls)",
                        "title": "NFP (Non-Farm Payrolls)",
                        "datetime": event_dt,
                        "event_utc": event_dt,
                        "country": "US",
                        "currency": "USD",
                        "impact": "critical",
                        "impact_tier": "critical",
                        "affects": ["EURUSD=X", "GBPUSD=X", "XAUUSD=X", "SPY", "USDJPY=X"],
                        "assets": ["EURUSD=X", "GBPUSD=X", "XAUUSD=X", "SPY", "USDJPY=X"],
                    })

    def _first_friday(self, year: int, month: int) -> Optional[datetime]:
        for day in range(1, 8):
            try:
                d = datetime(year, month, day, tzinfo=timezone.utc)
                if d.weekday() == 4:
                    return d
            except Exception:
                pass
        return None

    def _get_affects(self, country: str, title: str) -> List[str]:
        return extract_assets(title, country=country)

    def _load_cache(self):
        try:
            if CACHE_PATH.exists():
                data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                self._cache = data.get("events", [])
                self._cache_ts = data.get("ts", 0.0)
        except Exception:
            self._cache = []
            self._cache_ts = 0.0

    def _save_cache(self):
        try:
            CACHE_PATH.write_text(json.dumps({"events": self._cache, "ts": self._cache_ts}, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.debug(f"[EconCal] Cache save failed: {exc}")

    _COUNTRY_TO_CCY = {
        "US": "USD", "EU": "EUR", "EZ": "EUR", "GB": "GBP", "UK": "GBP",
        "JP": "JPY", "IN": "INR", "CA": "CAD", "AU": "AUD", "NZ": "NZD", "CH": "CHF",
    }

    def check_red_folder(self, currencies=("USD",), window_mins: int = 90) -> Dict[str, Any]:
        """Return nearest high/critical event within ``window_mins`` for requested currencies."""
        if isinstance(currencies, str):
            currencies = (currencies,)
        currencies_upper = [str(c).strip().upper() for c in currencies if str(c).strip()] or ["USD"]
        try:
            self._maybe_refresh()
        except Exception as exc:
            logger.debug(f"[EconCal] check_red_folder refresh skipped: {exc}")

        now = datetime.now(timezone.utc)
        upcoming: List[Dict[str, Any]] = []
        for ev in self._all_events():
            impact = str(ev.get("impact_tier") or ev.get("impact") or "").lower()
            if impact not in ("critical", "high"):
                continue
            ev_ccy = str(ev.get("currency") or "").strip().upper()
            if not ev_ccy:
                ev_ccy = self._COUNTRY_TO_CCY.get(str(ev.get("country") or "").strip().upper(), "")
            if not any(c in ev_ccy for c in currencies_upper):
                continue
            dt = _parse_utc(ev.get("event_utc") or ev.get("datetime"))
            if dt is None:
                continue
            mins_away = int((dt - now).total_seconds() / 60)
            if abs(mins_away) <= int(window_mins):
                upcoming.append({
                    "is_danger": True,
                    "event_name": ev.get("title") or ev.get("name") or "Unknown",
                    "currency": ev_ccy,
                    "time_to_event_mins": mins_away,
                })

        if upcoming:
            nearest = min(upcoming, key=lambda e: abs(e["time_to_event_mins"]))
            logger.warning(
                f"[EconCal] RED FOLDER: {nearest['event_name']} "
                f"({nearest['currency']}) in {nearest['time_to_event_mins']}min"
            )
            return nearest
        return {"is_danger": False, "event_name": "No immediate threats."}

    def upcoming_summary(self) -> str:
        events = self.get_upcoming_events(hours=24)
        if not events:
            return "📅 No high-impact events in next 24h"
        e = events[0]
        h = e["in_minutes"] // 60
        m = e["in_minutes"] % 60
        return f"📅 Next event: {e['name']} in {h}h {m}m"


_calendar_instance: Optional[EconomicCalendar] = None


def get_calendar() -> EconomicCalendar:
    global _calendar_instance
    if _calendar_instance is None:
        _calendar_instance = EconomicCalendar()
    return _calendar_instance
