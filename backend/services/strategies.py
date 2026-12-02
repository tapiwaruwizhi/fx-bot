"""Trading strategies, shared by the live bot and the backtest.

`compute()` takes closed OHLC bars for one pair and returns, for every bar,
what the strategy wants after that bar closes. The live bot reads the last
row; the backtest replays every row. Because both use this one function,
the backtest tests exactly what the bot trades.

All indicators use plain rolling windows (no exponential smoothing), so the
result for a bar depends only on the last few hundred bars, however much
history is loaded.

Strategies (STRATEGY in .env):
  sma_rsi   The original rule. Score = SMA(20/50) gap + RSI(14) extremes;
            wants BUY/SELL whenever |score| >= AUTO_TRADE_MIN_SCORE, so it
            is in the market almost all the time. Fixed-pip SL/TP.
  trend     Filtered trend-following. Enters only on the bar where SMA(20)
            crosses SMA(50), only in the direction of the long trend (price
            vs SMA(TREND_FILTER_LEN)) and only if ADX(14) >= TREND_ADX_MIN.
            SL/TP are multiples of ATR(14), so they fit each pair's
            volatility. Exits early on the opposite cross.
  breakout  London-open breakout. Marks the high/low of the Asian session
            (BREAKOUT_ASIA_START_UTC..END), then takes the first close
            beyond that range before BREAKOUT_ENTRY_END_UTC. SL = the other
            side of the range, TP = BREAKOUT_RR x SL. One trade per pair
            per day, closed at BREAKOUT_EXIT_HOUR_UTC. Needs M15 or H1 bars.
  meanrev   Mean reversion: bets that a stretched price snaps back. Enters
            on the first close outside the Bollinger band (SMA(20) +/-
            MEANREV_BAND_K standard deviations), against the move, only if
            ADX(14) < MEANREV_ADX_MAX (i.e. no strong trend). TP = back at
            the SMA(20); SL = MEANREV_ATR_SL x ATR(14). Exits when price
            reaches the average.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from config import settings

NAMES = ("sma_rsi", "trend", "breakout", "meanrev")
# Event strategies signal once, on one bar; sma_rsi signals on every bar.
EVENT_BASED = {"trend", "breakout", "meanrev"}
MIN_BARS_SMA, MIN_BARS_RSI = 55, 20


@dataclass(frozen=True)
class Params:
    strategy: str = "sma_rsi"
    # sma_rsi
    min_score: float = 0.5
    sl_pips: float = 30
    tp_pips: float = 60
    # trend
    trend_filter_len: int = 200
    adx_min: float = 20
    atr_sl: float = 2.0
    atr_tp: float = 4.0
    # breakout (hours are UTC)
    asia_start: int = 0
    asia_end: int = 7
    entry_end: int = 10
    exit_hour: int = 20
    rr: float = 1.5
    # meanrev
    band_k: float = 2.0
    adx_max: float = 25
    mr_atr_sl: float = 2.0

    def label(self) -> str:
        if self.strategy == "sma_rsi":
            return f"score>={self.min_score:g} sl/tp {self.sl_pips:g}/{self.tp_pips:g}"
        if self.strategy == "trend":
            return f"adx>={self.adx_min:g} atr sl/tp {self.atr_sl:g}/{self.atr_tp:g}"
        if self.strategy == "meanrev":
            return f"band {self.band_k:g}sd adx<{self.adx_max:g} sl {self.mr_atr_sl:g}atr"
        return f"asia {self.asia_start}-{self.asia_end} rr {self.rr:g}"


def from_settings() -> Params:
    s = settings
    return Params(
        strategy=s.strategy.lower(),
        min_score=s.auto_trade_min_score, sl_pips=s.auto_trade_sl_pips, tp_pips=s.auto_trade_tp_pips,
        trend_filter_len=s.trend_filter_len, adx_min=s.trend_adx_min,
        atr_sl=s.trend_atr_sl, atr_tp=s.trend_atr_tp,
        asia_start=s.breakout_asia_start_utc, asia_end=s.breakout_asia_end_utc,
        entry_end=s.breakout_entry_end_utc, exit_hour=s.breakout_exit_hour_utc, rr=s.breakout_rr,
        band_k=s.meanrev_band_k, adx_max=s.meanrev_adx_max, mr_atr_sl=s.meanrev_atr_sl,
    )


def bars_needed(p: Params) -> int:
    """Closed bars the live bot must load for the last row to be valid."""
    if p.strategy == "trend":
        return max(300, p.trend_filter_len + 60)
    return 300


# --- data repair --------------------------------------------------------------

def repair_spikes(df: pd.DataFrame, pip: float, k: float = 10.0, floor_pips: float = 15.0) -> tuple[pd.DataFrame, int]:
    """Clip bad ticks. Demo price feeds sometimes print impossible prices for
    a bar or two (e.g. EURUSD at 1.49 while it trades at 1.16). Any price
    further than `k` typical bar ranges from the local median close is
    pulled back to that limit. Returns (repaired bars, number of bars changed).

    Real moves survive: the median follows a lasting move, and the limit is
    wide (10 typical bars, at least 15 pips). A genuine one-bar flash spike
    would be trimmed too; that is a deliberate trade-off.
    """
    ref = df["Close"].rolling(21, center=True, min_periods=5).median()
    typical = (df["High"] - df["Low"]).rolling(500, min_periods=50).median().bfill()
    limit = np.maximum(k * typical, floor_pips * pip)
    lo, hi = ref - limit, ref + limit
    bad = (df["High"] > hi) | (df["Low"] < lo)
    if not bad.any():
        return df, 0
    out = df.copy()
    for col in ("Open", "High", "Low", "Close"):
        out[col] = out[col].clip(lo, hi)
    return out, int(bad.sum())


# --- indicators ---------------------------------------------------------------

def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = -delta.clip(upper=0).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["Close"].shift(1)
    return pd.concat([df["High"] - df["Low"], (df["High"] - prev).abs(), (df["Low"] - prev).abs()],
                     axis=1).max(axis=1)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return true_range(df).rolling(period).mean()


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    up, down = df["High"].diff(), -df["Low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    tr_sum = true_range(df).rolling(period).sum().replace(0, np.nan)
    plus_di = 100 * plus_dm.rolling(period).sum() / tr_sum
    minus_di = 100 * minus_dm.rolling(period).sum() / tr_sum
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return dx.rolling(period).mean()


def net_scores(close: pd.Series) -> pd.Series:
    """SMA(20/50) gap strength + RSI(14) extreme strength, signed (+ = buy)."""
    n = np.arange(1, len(close) + 1)
    diff = close.rolling(20).mean() - close.rolling(50).mean()
    sma_strength = np.round(np.minimum(diff.abs() / close * 100, 1.0), 3)
    sma = np.where(diff > 0, sma_strength, -sma_strength)
    sma = np.where((n >= MIN_BARS_SMA) & diff.notna(), sma, 0.0)

    r = rsi(close)
    buy, sell = r < 30, r > 70
    rs = np.where(buy, (30 - r) / 30, np.where(sell, (r - 70) / 30, 0.0))
    rs = np.round(np.minimum(rs, 1.0), 3)
    rsi_score = np.where(buy, rs, np.where(sell, -rs, 0.0))
    rsi_score = np.where((n >= MIN_BARS_RSI) & r.notna(), rsi_score, 0.0)
    return pd.Series(sma + rsi_score, index=close.index)


# --- strategies ---------------------------------------------------------------

def _frame(df: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({"entry": 0, "exit_long": False, "exit_short": False,
                         "sl": np.nan, "tp": np.nan, "score": 0.0}, index=df.index)


def _sma_rsi(df: pd.DataFrame, p: Params, pip: float) -> pd.DataFrame:
    out = _frame(df)
    score = net_scores(df["Close"])
    out["score"] = score
    out["entry"] = np.where(score >= p.min_score, 1, np.where(score <= -p.min_score, -1, 0))
    out["sl"], out["tp"] = p.sl_pips * pip, p.tp_pips * pip
    return out


def _trend(df: pd.DataFrame, p: Params, pip: float) -> pd.DataFrame:
    out = _frame(df)
    close = df["Close"]
    diff = close.rolling(20).mean() - close.rolling(50).mean()
    prev = diff.shift(1)
    cross_up, cross_down = (diff > 0) & (prev <= 0), (diff < 0) & (prev >= 0)
    long_ma = close.rolling(p.trend_filter_len).mean()
    strength, a = adx(df), atr(df)
    ok = (strength >= p.adx_min) & a.notna() & long_ma.notna()
    out["entry"] = np.where(cross_up & (close > long_ma) & ok, 1,
                            np.where(cross_down & (close < long_ma) & ok, -1, 0))
    out["exit_long"], out["exit_short"] = cross_down, cross_up
    out["sl"], out["tp"] = p.atr_sl * a, p.atr_tp * a
    out["score"] = (strength / 100).fillna(0.0)
    return out


def _breakout(df: pd.DataFrame, p: Params, pip: float) -> pd.DataFrame:
    """df.index must be UTC."""
    out = _frame(df)
    hour = pd.Series(df.index.hour, index=df.index)
    day = pd.Series(df.index.normalize(), index=df.index)
    asia = (hour >= p.asia_start) & (hour < p.asia_end)
    hi = df["High"].where(asia).groupby(day).transform("max")
    lo = df["Low"].where(asia).groupby(day).transform("min")
    enough = asia.groupby(day).transform("sum") >= 4  # skip days with a broken Asian session
    window = (hour >= p.asia_end) & (hour < p.entry_end) & enough
    up, down = window & (df["Close"] > hi), window & (df["Close"] < lo)
    event = up | down
    first = event & (event.groupby(day).cumsum() == 1)  # one trade per pair per day
    out["entry"] = np.where(first & up, 1, np.where(first & down, -1, 0))
    risk = np.where(up, df["Close"] - lo, hi - df["Close"])
    risk = np.maximum(risk, 5 * pip)
    out["sl"], out["tp"] = risk, p.rr * risk
    width = (hi - lo).replace(0, np.nan)
    out["score"] = (np.where(up, df["Close"] - hi, lo - df["Close"]) / width).clip(0, 1).where(event, 0.0).fillna(0.0)
    done = (hour >= p.exit_hour) | (hour < p.asia_end)  # flat by the evening, never held overnight
    out["exit_long"], out["exit_short"] = done, done
    return out


def _meanrev(df: pd.DataFrame, p: Params, pip: float) -> pd.DataFrame:
    out = _frame(df)
    close = df["Close"]
    mid = close.rolling(20).mean()
    sd = close.rolling(20).std(ddof=0)
    upper, lower = mid + p.band_k * sd, mid - p.band_k * sd
    below, above = close < lower, close > upper
    strength, a = adx(df), atr(df)
    calm = (strength < p.adx_max) & a.notna()
    out["entry"] = np.where(below & ~below.shift(1, fill_value=False) & calm, 1,
                            np.where(above & ~above.shift(1, fill_value=False) & calm, -1, 0))
    out["sl"] = p.mr_atr_sl * a
    out["tp"] = np.maximum((close - mid).abs(), 0.5 * a)
    out["exit_long"], out["exit_short"] = close >= mid, close <= mid
    out["score"] = (((close - mid).abs() / sd.replace(0, np.nan)) / 4).clip(0, 1).fillna(0.0)
    return out


_FUNCS = {"sma_rsi": _sma_rsi, "trend": _trend, "breakout": _breakout, "meanrev": _meanrev}


def compute(df: pd.DataFrame, p: Params, pip: float) -> pd.DataFrame:
    """Per closed bar: entry (+1 buy / -1 sell / 0), exit_long, exit_short,
    sl and tp (distances in price units) and score (for ranking pairs)."""
    if p.strategy not in _FUNCS:
        raise ValueError(f"unknown STRATEGY '{p.strategy}'; use one of {', '.join(NAMES)}")
    return _FUNCS[p.strategy](df, p, pip)


def describe(row: pd.Series, p: Params) -> str:
    """Short human reason for the dashboard and log."""
    side = {1: "BUY", -1: "SELL", 0: "no entry"}[int(row["entry"])]
    if p.strategy == "sma_rsi":
        return f"net score {row['score']:+.3f} (needs {p.min_score:g})"
    if p.strategy == "trend":
        return f"{side}: SMA cross + trend filter, ADX {row['score'] * 100:.0f} (needs {p.adx_min:g})"
    if p.strategy == "meanrev":
        return (f"{side}: closed outside the {p.band_k:g}sd band, fading back to the average"
                if row["entry"] else "inside the bands")
    return f"{side}: Asian-range breakout" if row["entry"] else "no breakout"
