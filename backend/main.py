"""FastAPI entrypoint for the FX bot.

Endpoints
---------
GET  /health              — liveness
GET  /api/news            — latest headlines
GET  /api/signals         — current signals
GET  /api/prices          — latest FX prices
GET  /api/calendar        — economic calendar
GET  /api/snapshot        — everything in one call (used by dashboard on load)
GET  /api/account         — MT5 account, open positions, recent auto-trades
GET  /api/stats?days=30    — results of the bot's closed demo trades
GET  /api/sentiment       — news sentiment per currency and pair, upcoming high-impact events
WS   /ws                  — pushes snapshots as they refresh
"""
from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import List, Optional, Set

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from config import settings
from models import DashboardSnapshot, NewsItem, PriceTick, Signal, CalendarEvent
from services.news import fetch_all_news
from services.prices import fetch_prices
from services import signals as signals_service
from services.signals import generate_signals
from services.calendar import fetch_calendar
from services import market_hours, mt5_client, news_guard, performance, sentiment, trader


# --- in-memory cache -------------------------------------------------------

class Cache:
    news: List[NewsItem] = []
    prices: List[PriceTick] = []
    signals: List[Signal] = []
    calendar: List[CalendarEvent] = []
    trades: List[dict] = []  # recent auto-trade actions, newest last
    updated_at: datetime = datetime.now(timezone.utc)

    @classmethod
    def snapshot(cls) -> DashboardSnapshot:
        return DashboardSnapshot(
            prices=cls.prices,
            news=cls.news,
            signals=cls.signals,
            calendar=cls.calendar,
            generated_at=cls.updated_at,
        )


# --- websocket hub ---------------------------------------------------------

class Hub:
    def __init__(self) -> None:
        self.clients: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, payload: dict) -> None:
        dead: list[WebSocket] = []
        for ws in self.clients:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


hub = Hub()


# --- refresh jobs ----------------------------------------------------------

async def refresh_news() -> None:
    Cache.news = await fetch_all_news()
    news_guard.update_sentiment(Cache.news)
    Cache.updated_at = datetime.now(timezone.utc)
    await hub.broadcast({"type": "news", "data": [n.model_dump(mode="json") for n in Cache.news]})


async def refresh_prices() -> None:
    Cache.prices = await asyncio.to_thread(fetch_prices)
    Cache.updated_at = datetime.now(timezone.utc)
    await hub.broadcast({"type": "prices", "data": [p.model_dump(mode="json") for p in Cache.prices]})


async def refresh_signals() -> None:
    Cache.signals = await asyncio.to_thread(generate_signals)
    Cache.updated_at = datetime.now(timezone.utc)
    await hub.broadcast({"type": "signals", "data": [s.model_dump(mode="json") for s in Cache.signals]})

    actions = await asyncio.to_thread(trader.run, signals_service.latest_decisions)
    if actions:
        Cache.trades = (Cache.trades + actions)[-100:]
        await hub.broadcast({"type": "trades", "data": actions})


async def refresh_calendar() -> None:
    events = await fetch_calendar()
    if events or not Cache.calendar:  # keep the last good calendar if a fetch fails
        Cache.calendar = events
    news_guard.update_events(events)
    Cache.updated_at = datetime.now(timezone.utc)
    await hub.broadcast({"type": "calendar", "data": [c.model_dump(mode="json") for c in Cache.calendar]})


# --- lifespan --------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.mt5_enabled:
        await asyncio.to_thread(mt5_client.connect)

    # Prime the cache
    # News and calendar first, so the trader knows about blackouts before its first run
    await asyncio.gather(refresh_news(), refresh_calendar(), return_exceptions=True)
    await asyncio.gather(refresh_prices(), refresh_signals(), return_exceptions=True)

    scheduler = AsyncIOScheduler()
    scheduler.add_job(refresh_news, "interval", seconds=settings.news_refresh_secs)
    scheduler.add_job(refresh_prices, "interval", seconds=settings.prices_refresh_secs)
    scheduler.add_job(refresh_signals, "interval", seconds=settings.signals_refresh_secs)
    scheduler.add_job(refresh_calendar, "interval", seconds=settings.calendar_refresh_secs)
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)
        mt5_client.shutdown()


app = FastAPI(title="FX Bot", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- routes ----------------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "updated_at": Cache.updated_at.isoformat(),
        "counts": {
            "news": len(Cache.news),
            "prices": len(Cache.prices),
            "signals": len(Cache.signals),
            "calendar": len(Cache.calendar),
        },
        "mt5": {
            "enabled": settings.mt5_enabled,
            "available": mt5_client.mt5 is not None,
            "auto_trade": settings.auto_trade_enabled,
        },
        "strategy": settings.strategy,
        "trading_window": _trading_window(),
        "news": news_guard.status(settings.fx_pairs),
    }


def _trading_window() -> dict:
    allowed, reason = market_hours.trading_window()
    return {"allowed": allowed, "reason": reason}


@app.get("/api/news", response_model=List[NewsItem])
def get_news() -> List[NewsItem]:
    return Cache.news


@app.get("/api/prices", response_model=List[PriceTick])
def get_prices() -> List[PriceTick]:
    return Cache.prices


@app.get("/api/signals", response_model=List[Signal])
def get_signals() -> List[Signal]:
    return Cache.signals


@app.get("/api/calendar", response_model=List[CalendarEvent])
def get_calendar() -> List[CalendarEvent]:
    return Cache.calendar


@app.get("/api/snapshot", response_model=DashboardSnapshot)
def get_snapshot() -> DashboardSnapshot:
    return Cache.snapshot()


@app.get("/api/account")
def get_account() -> dict:
    account: Optional[dict] = mt5_client.account()
    return {
        "connected": account is not None,
        "account": account,
        "positions": mt5_client.positions() if account else [],
        "auto_trade_enabled": settings.auto_trade_enabled,
        "trading_window": _trading_window(),
        "recent_trades": Cache.trades[-20:],
    }


@app.get("/api/sentiment")
def get_sentiment() -> dict:
    """Recency-weighted headline sentiment (rough keyword gauge, -1..+1)."""
    by_currency = news_guard.currency_sentiment()
    pairs = {}
    for pair in settings.fx_pairs:
        bias, n = sentiment.pair_bias(pair, by_currency)
        pairs[pair] = {"bias": bias, "headlines": n}
    return {"currencies": by_currency, "pairs": pairs, **news_guard.status(settings.fx_pairs)}


@app.get("/api/stats")
def get_stats(days: int = 30) -> dict:
    """Win rate, profit factor and per-pair results of the bot's closed trades."""
    return performance.bot_trade_stats(days)


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await hub.connect(ws)
    try:
        # Send initial snapshot on connect
        await ws.send_json({"type": "snapshot", "data": Cache.snapshot().model_dump(mode="json")})
        while True:
            await ws.receive_text()  # keepalive / ignore client msgs
    except WebSocketDisconnect:
        hub.disconnect(ws)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.host, port=settings.port, reload=True)
