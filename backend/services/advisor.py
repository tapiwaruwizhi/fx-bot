"""Weekly AI advisor: Claude reviews how the bot is trading and suggests changes.

Every week (Saturday 08:00 UTC by default, after the Friday close) it
gathers, for the last ADVISOR_DAYS days:

  * each risk profile's live results next to its backtest
  * results broken down by pair, session, weekday and close reason
  * the daily review rows (logs/daily_results.csv)
  * how often the AI news analyst's calls matched what prices did in the
    two hours after each headline, and how the keyword gauge did on the
    same headlines

Claude Opus 5.5 reads it and returns up to five suggestions, each with the
exact setting to change, the evidence, a confidence level and the risk. If
there isn't enough data to say anything, it says so instead.

Nothing is changed automatically. Suggestions are:
  * emailed to EMAIL_TO (services/emailer.py) when SMTP is set up
  * added to the Google sheet's "Suggestions" tab with Status "New"
  * saved to logs/advice/<date>.md and logs/advice.jsonl

Run by hand from backend/:  python -m services.advisor [--no-email]
"""
from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Literal, Optional

import anthropic
from pydantic import BaseModel

from config import settings
from services import emailer, mt5_client, news_ai, profiles, reviewer, sheets

LOGS = Path(__file__).resolve().parent.parent / "logs"
SESSIONS = [(0, 7, "Asia"), (7, 12, "London"), (12, 16, "London+NY"), (16, 21, "New York"), (21, 24, "Late")]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
NEWS_HORIZON_H = 2     # judge a headline call by the move over the next 2 hours
NEWS_FLAT_PCT = 0.05   # moves smaller than this count as no move


class Suggestion(BaseModel):
    title: str
    applies_to: str              # a profile name, "all", or "news"
    change: str                  # the exact setting(s) to change, old -> new
    evidence: str
    confidence: Literal["low", "medium", "high"]
    risk: str


class Advice(BaseModel):
    summary: str
    enough_data: bool
    suggestions: List[Suggestion]


SYSTEM = """You are reviewing an automated forex trading bot that runs on a DEMO
account. It trades mean reversion (fading closes outside Bollinger bands) under
several risk profiles side by side. You get its live results, each profile's
backtest expectations, breakdowns by pair, session, weekday and exit reason,
and an evaluation of its AI news analyst.

Suggest at most five changes that the evidence supports. For each one give
the exact setting to change (environment variable or profile parameter, old
value -> new value), the numbers behind it, a confidence level and what could
go wrong. Prefer small, reversible changes: dropping a pair, skipping a
session, pausing a profile, cutting lot size, or turning a news filter on or
off.

Be strict about sample size. Fewer than about 30 trades in a group is weak
evidence; say so and use low confidence, or suggest waiting. One bad week is
usually noise. If nothing is clearly supported, set enough_data to false,
explain what data is missing, and return no suggestions or only "keep
collecting" ones. Never suggest real-money trading. Write plainly for the
owner, who is not a quant: short sentences, no jargon without a gloss."""


# --- data -------------------------------------------------------------------

def _session(hour: int) -> str:
    return next(s for a, b, s in SESSIONS if a <= hour < b)


def _group(trades: list[dict], key) -> dict:
    out: dict = {}
    for t in trades:
        out.setdefault(key(t), []).append(t)
    return {k: _summary(v) for k, v in sorted(out.items())}


def _summary(trades: list[dict]) -> dict:
    s = reviewer._stats(trades)
    pf = s["pf"]
    return {"trades": s["n"], "win_rate_pct": round(s["win_rate"], 1), "net_profit": s["net"],
            "profit_factor": None if pf == float("inf") else round(pf, 2), "max_drawdown": round(s["dd"], 2)}


def _books() -> list[dict]:
    profs = profiles.active()
    if profs:
        return [{"name": p.name, "magic": p.magic, "since": p.live_since,
                 "settings": {"timeframe": p.timeframe, "band_k": p.params.band_k, "adx_max": p.params.adx_max,
                              "stop_atr": p.params.mr_atr_sl, "lots": p.volume, "max_positions": p.max_positions,
                              "max_daily_losses": p.max_daily_losses, "rank_by_score": p.rank_by_score},
                 "backtest": {"win_rate_pct": p.expected_win_rate, "profit_factor": p.expected_profit_factor,
                              "max_drawdown": p.expected_max_drawdown}} for p in profs]
    return [{"name": settings.strategy, "magic": settings.mt5_magic, "since": "",
             "settings": {"timeframe": settings.mt5_timeframe, "lots": settings.auto_trade_volume}, "backtest": {}}]


def trading_data(days: int) -> dict:
    trades = mt5_client.bot_deals(days=days)
    out = []
    for b in _books():
        mine = [t for t in trades if t["magic"] == b["magic"] and t["opened_utc"] >= b["since"]]
        opened = lambda t: datetime.fromisoformat(t["opened_utc"])
        out.append({
            "profile": b["name"],
            "live_since": b["since"] or "every trade under its magic number counts (it has had its own since it went live)", "settings": b["settings"],
            "backtest": b["backtest"], "live": _summary(mine),
            "by_pair": _group(mine, lambda t: t["symbol"]),
            "by_session_utc": _group(mine, lambda t: _session(opened(t).hour)),
            "by_weekday": _group(mine, lambda t: WEEKDAYS[opened(t).weekday()]),
            "by_direction": _group(mine, lambda t: t["direction"]),
            "by_close_reason": _group(mine, lambda t: t["close_reason"]),
        })
    return {"profiles": out}


def daily_rows(days: int) -> list[dict]:
    if not reviewer.LOG.exists():
        return []
    since = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    with reviewer.LOG.open(newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["Date"] >= since]


class _Moves:
    """Each currency's move against the US dollar from H1 bars."""

    def __init__(self, days: int):
        self.count = days * 24 + 72
        self.bars: dict = {}

    def _pair(self, cur: str) -> tuple[Optional[str], int]:
        for p in settings.fx_pairs:
            if p == f"{cur}USD":
                return p, 1
            if p == f"USD{cur}":
                return p, -1
        return None, 0

    def _vs_usd(self, cur: str, t0: datetime) -> Optional[float]:
        pair, sign = self._pair(cur)
        if not pair:
            return None
        if pair not in self.bars:
            self.bars[pair] = mt5_client.rates_utc(pair, self.count, "H1")
        df = self.bars[pair]
        after = df[df.index >= t0.replace(minute=0, second=0, microsecond=0)]
        if len(after) < NEWS_HORIZON_H:
            return None
        p0, p1 = after["Open"].iloc[0], after["Close"].iloc[NEWS_HORIZON_H - 1]
        return (p1 / p0 - 1) * 100 * sign

    def move(self, cur: str, t0: datetime) -> Optional[float]:
        """% move of `cur` over the next NEWS_HORIZON_H hours (+ = it strengthened)."""
        if cur != "USD":
            return self._vs_usd(cur, t0)
        others = [m for c in ("EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD")
                  if (m := self._vs_usd(c, t0)) is not None]
        return -sum(others) / len(others) if others else None


def news_check(days: int) -> dict:
    """Hit rate of the AI analyst's currency calls, and of the keyword gauge on
    the same headlines, judged by the move over the next two hours."""
    if not news_ai.LOG.exists():
        return {"note": "no AI news judgments yet"}
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    moves = _Moves(days)
    tally = {"ai": {}, "keyword": {}}
    first, too_recent = None, 0

    def count(kind: str, group: str, direction: float, move: Optional[float]) -> None:
        if move is None:
            return
        g = tally[kind].setdefault(group, {"calls": 0, "right": 0, "wrong": 0, "no_move": 0})
        g["calls"] += 1
        if abs(move) < NEWS_FLAT_PCT:
            g["no_move"] += 1
        elif (move > 0) == (direction > 0):
            g["right"] += 1
        else:
            g["wrong"] += 1

    with news_ai.LOG.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if r.get("type") == "cost" or "skipped" in r or not r.get("relevant"):
                continue
            t0 = datetime.fromisoformat(r["published"])
            first = min(first or t0, t0)
            if t0 > now - timedelta(hours=NEWS_HORIZON_H):
                too_recent += 1
            if not since <= t0 <= now - timedelta(hours=NEWS_HORIZON_H):
                continue
            for e in r.get("effects", []):
                d = 1 if e["direction"] == "up" else -1
                m = moves.move(e["currency"], t0)
                count("ai", f"impact {r['impact']}", d, m)
                count("ai", f"strength {e['strength']}", d, m)
                count("ai", "all", d, m)
            for cur, s in (r.get("keyword") or {}).items():
                count("keyword", "all", s, moves.move(cur, t0))
    for kind in tally.values():
        for g in kind.values():
            decided = g["right"] + g["wrong"]
            g["right_pct_of_moves"] = round(g["right"] / decided * 100, 1) if decided else None
    return {"horizon_hours": NEWS_HORIZON_H, "flat_below_pct": NEWS_FLAT_PCT,
            "first_headline_judged": first.isoformat(timespec="minutes") if first else None,
            "too_recent_to_score": too_recent, **tally}


def gather(days: int) -> dict:
    account = mt5_client.account() or {}
    return {
        "as_of_utc": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "period_days": days,
        "account": {"balance": account.get("balance"), "equity": account.get("equity"),
                    "currency": account.get("currency")},
        "strategy": settings.strategy,
        "context": ["Strategy switched to meanrev on 2026-12-02; risk profiles went live on 2026-12-03.",
                    "On 2026-12-22 conservative went from 0.01 lots and 2 open trades to 0.02 and 4, and "
                    "neutral from 0.01 and 3 to 0.02 and 6. Earlier trades were at the old size, so compare "
                    "win rate and profit factor across that date, not dollar amounts.",
                    "The AI news analyst went live on 2026-12-03 and only scores the market's reaction "
                    "two hours after a headline, so early weeks have few or no scored calls.",
                    "A profile with 0 trades may simply have had no setup: conservative needs a close "
                    "outside 2.5 sd bands while ADX(14) is below 25."],
        "news_settings": {"NEWS_BLACKOUT_ENABLED": settings.news_blackout_enabled,
                          "NEWS_SENTIMENT_FILTER": settings.news_sentiment_filter,
                          "NEWS_AI_ENABLED": settings.news_ai_enabled,
                          "NEWS_AI_SHOCK_BLACKOUT": settings.news_ai_shock_blackout},
        "trading": trading_data(days),
        "daily_review_rows": daily_rows(days),
        "news_analyst_check": news_check(days),
    }


# --- Claude -----------------------------------------------------------------

def ask(data: dict) -> tuple[Advice, float]:
    client = anthropic.Anthropic(api_key=settings.anthropic_api_key or None, timeout=600.0, max_retries=2)
    model = settings.advisor_model
    extra = {}
    if model in news_ai._FALLBACK_MODELS:
        extra = {"extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"},
                 "extra_body": {"fallbacks": "default"}}
    resp = client.messages.parse(
        model=model,
        max_tokens=16000,
        system=SYSTEM,
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": "Bot data (JSON):\n" + json.dumps(data, indent=1, default=str)}],
        output_format=Advice,
        **extra,
    )
    cost = news_ai._cost(model, resp.usage)
    if resp.stop_reason == "refusal" or resp.parsed_output is None:
        raise RuntimeError(f"no usable advice (stop_reason {resp.stop_reason})")
    return resp.parsed_output, cost


# --- output -----------------------------------------------------------------

def to_text(advice: Advice, data: dict, cost: float) -> str:
    lines = [advice.summary, ""]
    if not advice.enough_data:
        lines += ["Not enough data yet for firm conclusions.", ""]
    for i, s in enumerate(advice.suggestions, 1):
        lines += [f"{i}. {s.title}  [{s.applies_to}, confidence {s.confidence}]",
                  f"   Change:   {s.change}", f"   Evidence: {s.evidence}", f"   Risk:     {s.risk}", ""]
    if not advice.suggestions:
        lines += ["No changes suggested this week.", ""]
    lines += ["Results so far:"]
    for p in data["trading"]["profiles"]:
        lv = p["live"]
        lines.append(f"  {p['profile']}: {lv['trades']} trades, net {lv['net_profit']:+.2f}, "
                     f"win rate {lv['win_rate_pct']}%, profit factor {lv['profit_factor']}")
    ai = data["news_analyst_check"].get("ai", {}).get("all")
    if ai:
        lines.append(f"  News analyst: right {ai['right_pct_of_moves']}% of {ai['right'] + ai['wrong']} calls "
                     f"that saw a move ({ai['no_move']} saw no move)")
    lines += ["", "Nothing has been changed. Reply in the Claude Code session to apply a suggestion.",
              f"Model {settings.advisor_model}, cost ${cost:.3f}."]
    return "\n".join(lines)


def _save(day: str, advice: Advice, data: dict, text: str, cost: float) -> None:
    (LOGS / "advice").mkdir(parents=True, exist_ok=True)
    (LOGS / "advice" / f"{day}.md").write_text(f"# fx-bot advice {day}\n\n{text}\n", encoding="utf-8")
    with (LOGS / "advice.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"date": day, "model": settings.advisor_model, "cost_usd": round(cost, 4),
                            "advice": advice.model_dump(), "data": data}, default=str) + "\n")


def run(send_email: bool = True) -> tuple[Advice, str]:
    if not mt5_client.connect():
        raise RuntimeError("MT5 not connected")
    day = datetime.now(timezone.utc).date().isoformat()
    data = gather(settings.advisor_days)
    advice, cost = ask(data)
    text = to_text(advice, data, cost)
    _save(day, advice, data, text, cost)
    print(f"[advisor] {len(advice.suggestions)} suggestions, cost ${cost:.3f}")
    if sheets.configured():
        try:
            n = sheets.append_suggestions(day, settings.advisor_model, advice.suggestions)
            print(f"[advisor] wrote {n} rows to Google Sheets")
        except Exception as e:
            print(f"[advisor] could not write to Google Sheets: {type(e).__name__} {e}")
    if send_email and emailer.configured():
        n = len(advice.suggestions)
        emailer.send(f"fx-bot weekly advice {day}: {n} suggestion{'s' * (n != 1)}", text)
        print(f"[advisor] emailed {emailer.recipient()}")
    elif send_email:
        print("[advisor] email not configured; saved to logs/advice only")
    return advice, text


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(run(send_email="--no-email" not in sys.argv)[1])
