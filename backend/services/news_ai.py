"""AI news analyst: Claude reads new headlines and judges what they mean for FX.

The keyword scorer in services/sentiment.py only sees words. This asks Claude
for each new headline:

  * is it relevant to currencies at all?
  * which currencies it moves, which way, and how strongly
  * impact (low / medium / high)
  * was it scheduled (a data release, a planned rate decision) or a surprise

What happens with the answer:

  1. The headline's `currencies` scores are replaced by Claude's (the keyword
     scores are kept under `ai.keyword`), so /api/sentiment and the optional
     sentiment filter (NEWS_SENTIMENT_FILTER) use them.
  2. With NEWS_AI_SHOCK_BLACKOUT=true, an unscheduled high-impact headline
     stops new trades on that currency's pairs for NEWS_AI_SHOCK_BLACKOUT_MIN
     (services/news_guard.py). Off by default.
  3. Every judgment is appended to logs/news_ai.jsonl. This can't be
     backtested (old headlines aren't available), so the log is how to judge
     it later against what prices actually did.

Cost control: only headlines younger than NEWS_AI_MAX_AGE_MIN and not judged
before are sent, in batches, at low effort. Spending is worked out from each
response's token counts; past NEWS_AI_DAILY_BUDGET_USD nothing more is sent
until the next UTC day.

Needs NEWS_AI_ENABLED=true and ANTHROPIC_API_KEY in .env. Without them
nothing here runs and the keyword scores are used as before.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Literal, Optional

import anthropic
from pydantic import BaseModel

from config import settings

LOG = Path(__file__).resolve().parent.parent / "logs" / "news_ai.jsonl"
BATCH = 25  # headlines per request

# USD per million tokens (input, output), Anthropic API list prices 2026-11.
# Thinking tokens are billed as output. Unknown models are costed as Opus.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
# Models that accept the server-side refusal fallback
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5", "claude-fable-5-1", "claude-fable-5-2"}

Currency = Literal["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"]
STRENGTH = {"weak": 0.33, "moderate": 0.67, "strong": 1.0}
IMPACT_WEIGHT = {"low": 0.5, "medium": 0.8, "high": 1.0}


class CurrencyEffect(BaseModel):
    currency: Currency
    direction: Literal["up", "down"]
    strength: Literal["weak", "moderate", "strong"]


class Judgment(BaseModel):
    id: str
    relevant: bool
    impact: Literal["low", "medium", "high"]
    scheduled: bool
    effects: List[CurrencyEffect]
    reason: str


class Batch(BaseModel):
    judgments: List[Judgment]


SYSTEM = """You are an FX news analyst for an automated trading bot that trades the
major pairs (USD, EUR, GBP, JPY, AUD, CAD, CHF, NZD).

For each headline, judge its likely effect on those currencies over the next
few hours:
- relevant: false if it has no plausible effect on any of the eight currencies
  (company news, sport, unrelated politics); then leave effects empty.
- effects: only currencies the news itself is about or clearly moves. "up"
  means the currency strengthens. Judge the news, not the words: "dollar falls
  less than feared" is not bearish USD; a central bank cut that was fully
  expected is weak at most. Market commentary or a forecast is weaker than new
  data or a policy decision.
- impact: high for rate decisions, surprise central bank action or
  intervention, major data surprises (jobs, CPI, GDP) and geopolitical shocks;
  medium for notable data or official comments; low otherwise.
- scheduled: true if it reports a planned release or meeting (including its
  result); false for surprises such as unannounced intervention, emergency
  moves or sudden political events.
- reason: one short sentence.

Return one judgment per headline, using its id."""


_client: Optional[anthropic.AsyncAnthropic] = None
_judged: Dict[str, dict] = {}       # headline id -> judgment (+ published, title)
_spend: Dict[str, float] = {}       # UTC date -> USD
_last_error: str = ""
_loaded = False


def enabled() -> bool:
    return settings.news_ai_enabled


def _get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        # an empty key falls back to the SDK's own lookup (ANTHROPIC_API_KEY in the environment)
        _client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key or None,
                                           timeout=90.0, max_retries=2)
    return _client


def _load() -> None:
    """Reload the last two days of judgments and today's spend after a restart."""
    global _loaded
    _loaded = True
    if not LOG.exists():
        return
    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with LOG.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") == "cost":
                _spend[r["day"]] = _spend.get(r["day"], 0.0) + r["usd"]
            elif r.get("published", "") >= cutoff:
                _judged[r["id"]] = r


def _write(records: List[dict]) -> None:
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _cost(model: str, usage) -> float:
    p_in, p_out = PRICES.get(model, PRICES["claude-opus-5-5"])
    tokens_in = (usage.input_tokens + (usage.cache_creation_input_tokens or 0) * 1.25
                 + (usage.cache_read_input_tokens or 0) * 0.1)
    return (tokens_in * p_in + usage.output_tokens * p_out) / 1_000_000


def spent_today() -> float:
    return round(_spend.get(datetime.now(timezone.utc).date().isoformat(), 0.0), 4)


async def _ask(items: list) -> List[Judgment]:
    """One request for up to BATCH headlines. Raises on API errors."""
    lines = [f"[{it.id}] ({it.published:%Y-%m-%d %H:%M} UTC, {it.source}) {it.title}"
             + (f" -- {it.summary[:300]}" if it.summary and it.summary != it.title else "")
             for it in items]
    model = settings.news_ai_model
    extra = {}
    if model in _FALLBACK_MODELS:  # if this model declines, the API retries on another one
        extra = {"extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"},
                 "extra_body": {"fallbacks": "default"}}
    resp = await _get_client().messages.parse(
        model=model,
        max_tokens=16000,
        system=SYSTEM,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": "Headlines:\n" + "\n".join(lines)}],
        output_format=Batch,
        **extra,
    )
    day = datetime.now(timezone.utc).date().isoformat()
    usd = _cost(model, resp.usage)
    _spend[day] = _spend.get(day, 0.0) + usd
    _write([{"type": "cost", "day": day, "model": model, "usd": round(usd, 6),
             "input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
             "headlines": len(items)}])
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined this batch")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise RuntimeError(f"no usable answer (stop_reason {resp.stop_reason})")
    return resp.parsed_output.judgments


async def analyse(items: list) -> int:
    """Judge headlines not judged yet. Returns how many were judged this time."""
    global _last_error
    if not enabled():
        return 0
    if not _loaded:
        _load()
    now = datetime.now(timezone.utc)
    max_age = timedelta(minutes=settings.news_ai_max_age_min)
    seen_titles = {j.get("title", "").lower() for j in _judged.values()}
    pending, titles = [], set()
    for it in items:
        t = it.title.strip().lower()
        if it.id in _judged or t in seen_titles or t in titles or now - it.published > max_age:
            continue
        titles.add(t)
        pending.append(it)
    done = 0
    for i in range(0, len(pending), BATCH):
        if spent_today() >= settings.news_ai_daily_budget_usd:
            _last_error = f"daily budget ${settings.news_ai_daily_budget_usd:.2f} reached"
            break
        chunk = pending[i:i + BATCH]
        try:
            judgments = await _ask(chunk)
        except anthropic.AuthenticationError:
            _last_error = "ANTHROPIC_API_KEY was rejected"
            break
        except anthropic.RateLimitError:
            _last_error = "rate limited; will retry next refresh"
            break
        except anthropic.APIStatusError as e:
            _last_error = f"API error {e.status_code}: {e.message}"
            break
        except anthropic.APIConnectionError:
            _last_error = "could not reach the Anthropic API"
            break
        except RuntimeError as e:  # refusal / unusable answer: don't send this batch again
            _last_error = str(e)
            for it in chunk:
                _judged[it.id] = {"id": it.id, "title": it.title, "published": it.published.isoformat(),
                                  "skipped": str(e)}
            continue
        by_id = {it.id: it for it in chunk}
        records = []
        for j in judgments:
            it = by_id.get(j.id)
            if it is None:
                continue
            r = {"id": j.id, "time": now.isoformat(), "model": settings.news_ai_model,
                 "published": it.published.isoformat(), "source": it.source, "title": it.title,
                 "keyword": it.currencies, **j.model_dump(exclude={"id"})}
            _judged[j.id] = r
            records.append(r)
        _write(records)
        done += len(records)
        _last_error = ""
    if done:
        print(f"[news_ai] judged {done} headlines, spent today ${spent_today():.4f}")
    return done


def _scores(j: dict) -> Dict[str, float]:
    if not j.get("relevant"):
        return {}
    w = IMPACT_WEIGHT.get(j.get("impact"), 0.5)
    out: Dict[str, float] = {}
    for e in j.get("effects", []):
        s = STRENGTH.get(e["strength"], 0.33) * w * (1 if e["direction"] == "up" else -1)
        out[e["currency"]] = round(max(-1.0, min(1.0, out.get(e["currency"], 0.0) + s)), 3)
    return {c: s for c, s in out.items() if s}


def apply(items: list) -> None:
    """Put Claude's judgments on the headlines (in place). Headlines it hasn't
    judged keep their keyword scores."""
    if not enabled():
        return
    for it in items:
        j = _judged.get(it.id)
        if not j or "skipped" in j:
            continue
        keyword = j.get("keyword", it.currencies)
        it.currencies = _scores(j)
        it.ai = {"relevant": j["relevant"], "impact": j["impact"], "scheduled": j["scheduled"],
                 "reason": j["reason"], "keyword": keyword}


def shocks(now: Optional[datetime] = None) -> List[dict]:
    """Unscheduled high-impact headlines still inside the shock window."""
    now = now or datetime.now(timezone.utc)
    window = timedelta(minutes=settings.news_ai_shock_blackout_min)
    out = []
    for j in _judged.values():
        if not j.get("relevant") or j.get("impact") != "high" or j.get("scheduled", True):
            continue
        published = datetime.fromisoformat(j["published"])
        if now - window <= published <= now + timedelta(minutes=5):
            out.append({"published": published, "title": j["title"],
                        "currencies": sorted({e["currency"] for e in j.get("effects", [])})})
    return out


def status() -> dict:
    return {
        "enabled": enabled(),
        "model": settings.news_ai_model,
        "spent_today_usd": spent_today(),
        "daily_budget_usd": settings.news_ai_daily_budget_usd,
        "judged_headlines": sum(1 for j in _judged.values() if "skipped" not in j),
        "shock_blackout": settings.news_ai_shock_blackout,
        "last_error": _last_error or None,
    }
