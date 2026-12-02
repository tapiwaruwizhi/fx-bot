"""Auto-trading: turn the strategy's decisions into MT5 market orders.

OFF by default (AUTO_TRADE_ENABLED=false). Even when on, it refuses to
trade unless the connected MT5 account is a DEMO account.

Each run (after every signal refresh), for the decisions in
services/signals.latest_decisions:

  1. Exits. If the strategy says to leave a position (trend: opposite
     crossover; breakout: end of day), close it. Done whenever the market
     is open.
  2. Entries, only inside the trading window (not on the weekend, nor just
     after the Sunday open / before the Friday close; services/market_hours.py):
       * skip a pair during a news blackout or against news sentiment
         (services/news_guard.py)
       * already positioned the same way -> nothing to do
       * positioned the other way -> close it, then open the new trade
       * otherwise open only if fewer than AUTO_TRADE_MAX_POSITIONS are open
       * trend/breakout signals fire on one bar, so each is acted on once
     With AUTO_TRADE_RANK_BY_SCORE=true the strongest signals get the free
     slots first; otherwise pairs are taken in config order.

One bot position per pair, identified by the magic number. SL/TP come from
the strategy (fixed pips for sma_rsi, ATR-based for trend, range-based for
breakout).
"""
from __future__ import annotations

from config import settings
from services import market_hours, mt5_client, news_guard, strategies

# pair -> bar time of the signal last acted on (event strategies only)
_acted_on: dict[str, object] = {}


def _close(pair: str, existing: dict, why: str, actions: list[dict]) -> bool:
    res = mt5_client.close_position(existing["ticket"])
    actions.append({"pair": pair, "action": "CLOSE", "why": why, "ticket": existing["ticket"], **res})
    return bool(res["ok"])


def run(decisions: dict[str, dict]) -> list[dict]:
    """Act on the latest decisions. Returns a log of actions taken."""
    if not settings.auto_trade_enabled or not decisions:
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

    strategy = settings.strategy.lower()
    event_based = strategy in strategies.EVENT_BASED
    open_by_symbol = {p["symbol"]: p for p in mt5_client.positions(bot_only=True)}
    actions: list[dict] = []

    # 1) exits
    for pair, d in decisions.items():
        sym = mt5_client.symbol(pair)
        existing = open_by_symbol.get(sym)
        if existing and ((existing["type"] == "BUY" and d["exit_long"]) or
                         (existing["type"] == "SELL" and d["exit_short"])):
            try:
                if _close(pair, existing, "strategy exit", actions):
                    open_by_symbol.pop(sym, None)
            except Exception as e:
                actions.append({"pair": pair, "action": "CLOSE", "ok": False, "comment": str(e)})

    # 2) entries
    allowed, reason = market_hours.trading_window()
    if not allowed:
        print(f"[trader] no new trades: {reason}")
    else:
        candidates = [(pair, d) for pair, d in decisions.items() if d["entry"]]
        if settings.auto_trade_rank_by_score:
            candidates.sort(key=lambda c: -abs(c[1]["score"]))
        for pair, d in candidates:
            want = d["entry"]
            sym = mt5_client.symbol(pair)
            existing = open_by_symbol.get(sym)
            try:
                if existing and existing["type"] == want:
                    continue  # already positioned
                if event_based and _acted_on.get(pair) == d["bar_time"]:
                    continue  # this signal was already traded
                blocked, why = news_guard.blackout(pair)
                if not blocked:
                    blocked, why = news_guard.against_sentiment(pair, want)
                if blocked:
                    print(f"[trader] {pair} {want} skipped: {why}")
                    continue
                if existing:
                    if not _close(pair, existing, "reversal", actions):
                        continue
                    open_by_symbol.pop(sym, None)
                elif len(open_by_symbol) >= settings.auto_trade_max_positions:
                    continue

                res = mt5_client.open_market(
                    pair,
                    want,
                    volume=settings.auto_trade_volume,
                    sl_pips=d["sl_pips"],
                    tp_pips=d["tp_pips"],
                    comment=f"fx-bot {strategy} {d['score']:+.2f}",
                )
                actions.append({"pair": pair, "action": want, "strategy": strategy,
                                "score": round(d["score"], 3), "sl_pips": d["sl_pips"],
                                "tp_pips": d["tp_pips"], "reason": d["reason"], **res})
                if res["ok"]:
                    open_by_symbol[sym] = {"type": want, "ticket": res.get("order")}
                    _acted_on[pair] = d["bar_time"]
            except Exception as e:
                actions.append({"pair": pair, "action": want, "ok": False, "comment": str(e)})

    for a in actions:
        print(f"[trader] {a}")
    return actions
