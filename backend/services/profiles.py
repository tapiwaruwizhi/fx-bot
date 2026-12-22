"""Risk profiles: three ready-made ways to run the bot, from careful to bold.

A profile fixes the timeframe, the strategy settings and the money rules.
The backtest runs them side by side (`backtest.py --profiles`); later the
live bot can run each one under its own magic number.

All three use meanrev, the only strategy that held up out of sample in the
2026-12-02 walk-forward. They differ in how often they trade, how much they
risk per trade and how many trades they hold at once:

  conservative  H1, wide bands (2.5 sd) and only when ADX < 25 (no trend),
                a wide stop, 0.02 lots, at most 4 trades open, and no new
                trades for the rest of the UTC day after 2 losing trades.
  neutral       The bot's original meanrev rules: H1, 2 sd bands, no ADX filter,
                stop 2 x ATR, 0.02 lots, at most 6 trades open.
  aggressive    M15 (about 4x as many signals), 2 sd bands, stop 3 x ATR,
                0.03 lots, at most 6 trades open, no daily stop.

Together they can hold at most 0.38 lots, trades worth roughly 40% of the
100k demo balance. Conservative and neutral were raised on 2026-12-22 from
0.01 lots with 2 and 3 trades open; aggressive was left alone.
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
    # Backtest results (data to 2026-12-03, no extra cost; conservative and neutral
    # re-run 2026-12-22 at their new sizes), used by the daily
    # review to spot live trading drifting away from what was tested
    expected_win_rate: float = field(default=0.0, compare=False)      # %
    expected_profit_factor: float = field(default=0.0, compare=False)
    expected_max_drawdown: float = field(default=0.0, compare=False)  # account currency
    # UTC time the profile's rules went live. Trades opened earlier under the same
    # magic number (e.g. the old sma_rsi trades under neutral's) are left out of the review
    live_since: str = field(default="", compare=False)

    @property
    def magic(self) -> int:
        from config import settings
        return settings.mt5_magic + self.magic_offset


_MEANREV = Params(strategy="meanrev")

PROFILES: dict[str, Profile] = {
    "conservative": Profile(
        name="conservative", timeframe="H1",
        params=replace(_MEANREV, band_k=2.5, adx_max=25, mr_atr_sl=3.0),
        volume=0.02, max_positions=4, max_daily_losses=2, rank_by_score=True, magic_offset=1,
        notes="fewer, stronger fades; stops for the day after 2 losers",
        expected_win_rate=65.1, expected_profit_factor=1.54, expected_max_drawdown=74.63),
    # neutral keeps the bot's original magic number, so it carries on managing
    # trades opened before profiles were switched on
    "neutral": Profile(
        name="neutral", timeframe="H1",
        params=replace(_MEANREV, band_k=2.0, adx_max=100, mr_atr_sl=2.0),
        volume=0.02, max_positions=6, magic_offset=0,
        notes="the original meanrev rules",
        expected_win_rate=56.4, expected_profit_factor=1.47, expected_max_drawdown=203.55,
        live_since="2026-12-02T11:40:00+00:00"),  # bot restarted on meanrev
    "aggressive": Profile(
        name="aggressive", timeframe="M15",
        params=replace(_MEANREV, band_k=2.0, adx_max=100, mr_atr_sl=3.0),
        volume=0.03, max_positions=6, magic_offset=3,
        notes="M15 signals, 3x size, more trades open",
        expected_win_rate=62.8, expected_profit_factor=1.62, expected_max_drawdown=1242.69),
}


def active() -> list[Profile]:
    """Profiles named in AUTO_TRADE_PROFILES, in that order (empty = profiles off)."""
    from config import settings
    names = [n.strip().lower() for n in settings.auto_trade_profiles.split(",") if n.strip()]
    unknown = [n for n in names if n not in PROFILES]
    if unknown:
        raise ValueError(f"AUTO_TRADE_PROFILES: unknown profile(s) {unknown}; use {list(PROFILES)}")
    return [PROFILES[n] for n in names]


def all_magics() -> set[int]:
    """Every magic number the bot may have traded under."""
    from config import settings
    return {settings.mt5_magic} | {p.magic for p in PROFILES.values()}
