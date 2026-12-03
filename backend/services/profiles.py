"""Risk profiles: three ready-made ways to run the bot, from careful to bold.

A profile fixes the timeframe, the strategy settings and the money rules.
The backtest runs them side by side (`backtest.py --profiles`); later the
live bot can run each one under its own magic number.

All three use meanrev, the only strategy that held up out of sample in the
2026-12-02 walk-forward. They differ in how often they trade, how much they
risk per trade and how many trades they hold at once:

  conservative  H1, wide bands (2.5 sd) and only when ADX < 25 (no trend),
                a wide stop, 0.01 lots, at most 2 trades open, and no new
                trades for the rest of the UTC day after 2 losing trades.
  neutral       What the live bot runs now: H1, 2 sd bands, no ADX filter,
                stop 2 x ATR, 0.01 lots, at most 3 trades open.
  aggressive    M15 (about 4x as many signals), 2 sd bands, stop 3 x ATR,
                0.03 lots, at most 6 trades open, no daily stop.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from services.strategies import Params


@dataclass(frozen=True)
class Profile:
    name: str
    timeframe: str
    params: Params
    volume: float                 # lots per trade
    max_positions: int            # trades open at once, across all pairs
    max_daily_losses: int = 0     # no new trades for the rest of the UTC day after this many losers (0 = off)
    rank_by_score: bool = False   # strongest signals get free slots first
    magic_offset: int = 0         # added to MT5_MAGIC when run live
    notes: str = field(default="", compare=False)


_MEANREV = Params(strategy="meanrev")

PROFILES: dict[str, Profile] = {
    "conservative": Profile(
        name="conservative", timeframe="H1",
        params=replace(_MEANREV, band_k=2.5, adx_max=25, mr_atr_sl=3.0),
        volume=0.01, max_positions=2, max_daily_losses=2, rank_by_score=True, magic_offset=1,
        notes="fewer, stronger fades; stops for the day after 2 losers"),
    "neutral": Profile(
        name="neutral", timeframe="H1",
        params=replace(_MEANREV, band_k=2.0, adx_max=100, mr_atr_sl=2.0),
        volume=0.01, max_positions=3, magic_offset=2,
        notes="the current live settings"),
    "aggressive": Profile(
        name="aggressive", timeframe="M15",
        params=replace(_MEANREV, band_k=2.0, adx_max=100, mr_atr_sl=3.0),
        volume=0.03, max_positions=6, magic_offset=3,
        notes="M15 signals, 3x size, more trades open"),
}
