"""News awareness for the auto-trader.

1. Event blackout. High-impact calendar events (rate decisions, US jobs
   data, CPI...) cause spikes and wide spreads that hit stops at random.
   No new trade is opened on a pair from NEWS_BLACKOUT_BEFORE_MIN before
   to NEWS_BLACKOUT_AFTER_MIN after an event for either of its currencies.
   Open trades are left alone.

   With NEWS_AI_SHOCK_BLACKOUT=true the same applies for a while after an
   unscheduled high-impact headline (services/news_ai.py).

2. Sentiment filter (off by default, NEWS_SENTIMENT_FILTER=true to enable).
   Skips a trade when recent headlines lean clearly the other way. The
   headline scoring is rough and can't be backtested, so this is opt-in.

main.py feeds this module the latest calendar and headlines. Every event
seen is also saved to data/calendar_history.json, so that later backtests
can replay the blackout (the free calendar feed only covers the current
week, so history has to be collected as we go).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import settings
from services import news_ai, sentiment

HISTORY_FILE = Path(__file__).resolve().parent.parent / "data" / "calendar_history.json"

_events: list = []                      # CalendarEvent objects, last good fetch
_events_at: Optional[datetime] = None
_currency_sentiment: Dict[str, dict] = {}


def _impacts() -> set:
    return {x.strip().lower() for x in settings.news_blackout_impacts.split(",") if x.strip()}


def update_events(events: list) -> None:
    """Keep the last good calendar: a failed fetch returns [] and must not wipe it."""
    global _events, _events_at
    if not events:
        return
    _events, _events_at = list(events), datetime.now(timezone.utc)
    try:
        HISTORY_FILE.parent.mkdir(exist_ok=True)
        history = json.loads(HISTORY_FILE.read_text()) if HISTORY_FILE.exists() else {}
        for e in events:
            history[e.id] = {"time": e.time.isoformat(), "currency": e.currency, "title": e.title,
                             "impact": e.impact, "forecast": e.forecast, "previous": e.previous}
        HISTORY_FILE.write_text(json.dumps(history, indent=0))
    except Exception as exc:  # history is a nice-to-have; never break the refresh
        print(f"[news_guard] could not save calendar history: {exc}")


def update_sentiment(news_items: list) -> None:
    global _currency_sentiment
    _currency_sentiment = sentiment.aggregate(news_items)


def currency_sentiment() -> Dict[str, dict]:
    return _currency_sentiment


def _affects(event, pair: str) -> bool:
    cur = (event.currency or "").upper()
    return cur in (pair[:3], pair[3:]) or cur == "ALL"


def blackout(pair: str, now: Optional[datetime] = None) -> Tuple[bool, str]:
    """(blocked, reason) for opening a new trade on `pair` right now."""
    if not settings.news_blackout_enabled:
        return False, ""
    now = now or datetime.now(timezone.utc)
    before = timedelta(minutes=settings.news_blackout_before_min)
    after = timedelta(minutes=settings.news_blackout_after_min)
    impacts = _impacts()
    for e in _events:
        if e.impact in impacts and _affects(e, pair) and e.time - before <= now <= e.time + after:
            mins = round((e.time - now).total_seconds() / 60)
            when = f"in {mins} min" if mins > 0 else f"{-mins} min ago"
            return True, f"news blackout: {e.currency} {e.title} ({when})"
    if settings.news_ai_shock_blackout and news_ai.enabled():
        for sh in news_ai.shocks(now):
            hit = [c for c in sh["currencies"] if c in (pair[:3], pair[3:])]
            if hit:
                mins = round((now - sh["published"]).total_seconds() / 60)
                return True, f"news shock: {'/'.join(hit)} {sh['title'][:80]} ({mins} min ago)"
    return False, ""


def against_sentiment(pair: str, direction: str) -> Tuple[bool, str]:
    """(blocked, reason): recent headlines lean clearly against this trade."""
    if not settings.news_sentiment_filter:
        return False, ""
    bias, n = sentiment.pair_bias(pair, _currency_sentiment)
    if n < 3:
        return False, ""
    t = settings.news_sentiment_threshold
    if (direction == "BUY" and bias <= -t) or (direction == "SELL" and bias >= t):
        return True, f"news sentiment {bias:+.2f} from {n} headlines is against a {direction}"
    return False, ""


def upcoming(hours: float = 24, now: Optional[datetime] = None) -> List[dict]:
    """High-impact events in the next `hours`, soonest first."""
    now = now or datetime.now(timezone.utc)
    impacts = _impacts()
    out = [e for e in _events if e.impact in impacts and now <= e.time <= now + timedelta(hours=hours)]
    return [{"time": e.time.isoformat(), "currency": e.currency, "title": e.title, "impact": e.impact}
            for e in sorted(out, key=lambda e: e.time)]


def status(pairs: List[str]) -> dict:
    blocked = {}
    for p in pairs:
        b, why = blackout(p)
        if b:
            blocked[p] = why
    return {
        "blackout_enabled": settings.news_blackout_enabled,
        "calendar_events": len(_events),
        "calendar_updated": _events_at.isoformat() if _events_at else None,
        "blocked_pairs": blocked,
        "next_high_impact": upcoming(24)[:5],
        "sentiment_filter": settings.news_sentiment_filter,
        "ai_analyst": news_ai.status(),
    }
