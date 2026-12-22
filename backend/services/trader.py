"""Auto-trading: turn the strategy's decisions into MT5 market orders.

OFF by default (AUTO_TRADE_ENABLED=false). Even when on, it refuses to
trade unless the connected MT5 account is a DEMO account.

There are two ways to run it:

  * Single setup (AUTO_TRADE_PROFILES empty): STRATEGY, MT5_TIMEFRAME and
    AUTO_TRADE_* from .env, under MT5_MAGIC.
  * Risk profiles (AUTO_TRADE_PROFILES=conservative,neutral,aggressive):
    each profile in services/profiles.py trades as its own "book", with its
    own timeframe, settings, lots and position limit, under MT5_MAGIC + its
    offset. Books never touch each other's positions, so two profiles can
    hold the same pair (the account must allow hedging).

Each run (after every signal refresh), for every book:

  1. Exits. If the strategy says to leave a position (meanrev: back at the
     average; trend: opposite crossover; breakout: end of day), close it.
     Done whenever the market is open.
  2. Entries, only inside the trading window (not on the weekend, nor just
     after the Sunday open / before the Friday close; services/market_hours.py):
       * none for the rest of the UTC day once the book has had
         max_daily_losses losing trades that day (profiles only)
       * skip a pair during a news blackout or against news sentiment
         (services/news_guard.py)
       * already positioned the same way -> nothing to do
       * positioned the other way -> close it, then open the new trade
       * otherwise open only if the book has fewer than its maximum open
       * trend/breakout/meanrev signals fire on one bar, so each is acted on once
     With rank-by-score the strongest signals get the free slots first;
     otherwise pairs are taken in config order.

SL/TP come from the strategy (fixed pips for sma_rsi, ATR-based otherwise).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from config import settings
from services import market_hours, mt5_client, news_guard, pause, profiles, strategies

# (magic, pair) -> bar time of the signal last acted on (event strategies only)
_acted_on: dict[tuple[int, str], object] = {}


@dataclass(frozen=True)
class Book:
    """One set of trading rules and the positions it owns."""
    label: str
    params: strategies.Params
    timeframe: str
    magic: int
    volume: float
    max_positions: int
    max_daily_losses: int
    rank_by_score: bool


def books() -> list[Book]:
    profs = profiles.active()
    if profs:
        return [Book(p.name, p.params, p.timeframe, p.magic, p.volume, p.max_positions,
                     p.max_daily_losses, p.rank_by_score) for p in profs]
    return [Book(settings.strategy.lower(), strategies.from_settings(), settings.mt5_timeframe.upper(),
                 settings.mt5_magic, settings.auto_trade_volume, settings.auto_trade_max_positions,
                 0, settings.auto_trade_rank_by_score)]


def _close(pair: str, existing: dict, why: str, actions: list[dict], label: str) -> bool:
    res = mt5_client.close_position(existing["ticket"])
    actions.append({"book": label, "pair": pair, "action": "CLOSE", "why": why, "ticket": existing["ticket"], **res})
    return bool(res["ok"])


def losses_today(magic: int) -> int:
    """Losing trades the book closed so far this UTC day."""
    today = datetime.now(timezone.utc).date().isoformat()
    return sum(1 for t in mt5_client.bot_deals(days=2, magics={magic})
               if t["closed_utc"][:10] == today and t["profit"] < 0)


def _decisions(book: Book) -> dict[str, dict]:
    from services.signals import _decide  # signals imports this module's callers; avoid a cycle
    out = {}
    for pair in settings.fx_pairs:
        try:
            out[pair] = _decide(pair, book.params, book.timeframe)[0]
        except Exception as e:
            print(f"[trader] {book.label} {pair}: no decision ({e})")
    return out


def _run_book(book: Book, decisions: dict[str, dict], allowed: bool, reason: str) -> list[dict]:
    event_based = book.params.strategy in strategies.EVENT_BASED
    open_by_symbol = {p["symbol"]: p for p in mt5_client.positions(magic=book.magic)}
    actions: list[dict] = []

    # 1) exits
    for pair, d in decisions.items():
        sym = mt5_client.symbol(pair)
        existing = open_by_symbol.get(sym)
        if existing and ((existing["type"] == "BUY" and d["exit_long"]) or
                         (existing["type"] == "SELL" and d["exit_short"])):
            try:
                if _close(pair, existing, "strategy exit", actions, book.label):
                    open_by_symbol.pop(sym, None)
            except Exception as e:
                actions.append({"book": book.label, "pair": pair, "action": "CLOSE", "ok": False, "comment": str(e)})

    # 2) entries
    if not allowed:
        print(f"[trader] {book.label}: no new trades: {reason}")
        return actions
    if book.max_daily_losses:
        lost = losses_today(book.magic)
        if lost >= book.max_daily_losses:
            print(f"[trader] {book.label}: no new trades today ({lost} losing trades, limit {book.max_daily_losses})")
            return actions

    candidates = [(pair, d) for pair, d in decisions.items() if d["entry"]]
    if book.rank_by_score:
        candidates.sort(key=lambda c: -abs(c[1]["score"]))
    for pair, d in candidates:
        want = d["entry"]
        sym = mt5_client.symbol(pair)
        existing = open_by_symbol.get(sym)
        try:
            if existing and existing["type"] == want:
                continue  # already positioned
            if event_based and _acted_on.get((book.magic, pair)) == d["bar_time"]:
                continue  # this signal was already traded
            blocked, why = news_guard.blackout(pair)
            if not blocked:
                blocked, why = news_guard.against_sentiment(pair, want)
            if blocked:
                print(f"[trader] {book.label} {pair} {want} skipped: {why}")
                continue
            if existing:
                if not _close(pair, existing, "reversal", actions, book.label):
                    continue
                open_by_symbol.pop(sym, None)
            elif len(open_by_symbol) >= book.max_positions:
                continue

            res = mt5_client.open_market(
                pair, want, volume=book.volume, sl_pips=d["sl_pips"], tp_pips=d["tp_pips"],
                comment=f"fx-bot {book.label[:12]} {d['score']:+.2f}", magic=book.magic,
            )
            actions.append({"book": book.label, "pair": pair, "action": want, "strategy": book.params.strategy,
                            "timeframe": book.timeframe, "volume": book.volume,
                            "score": round(d["score"], 3), "sl_pips": d["sl_pips"],
                            "tp_pips": d["tp_pips"], "reason": d["reason"], **res})
            if res["ok"]:
                open_by_symbol[sym] = {"type": want, "ticket": res.get("order")}
                _acted_on[(book.magic, pair)] = d["bar_time"]
        except Exception as e:
            actions.append({"book": book.label, "pair": pair, "action": want, "ok": False, "comment": str(e)})
    return actions


def run(decisions: dict[str, dict]) -> list[dict]:
    """Act on the latest decisions. `decisions` are the single setup's (from
    services/signals); risk profiles work out their own on their timeframes.
    Returns a log of actions taken."""
    if not settings.auto_trade_enabled:
        return []
    if not market_hours.is_open():
        print(f"[trader] not trading: {market_hours.trading_window()[1]}")
        return []
    if not mt5_client.connect():
        print("[trader] MT5 not connected; skipping")
        return []
    if not mt5_client.is_demo():
        print("[trader] REFUSING to trade: connected account is not a demo account")
        return []

    if not mt5_client.feed_is_live(5):
        # e.g. the PC just woke and MT5 is still reconnecting: the prices are old
        print("[trader] waiting for live prices")
        return []

    allowed, reason = pause.trading_window()
    use_profiles = bool(profiles.active())
    actions: list[dict] = []
    for book in books():
        book_decisions = _decisions(book) if use_profiles else decisions
        if book_decisions:
            actions += _run_book(book, book_decisions, allowed, reason)

    for a in actions:
        print(f"[trader] {a}")
    return actions
