"""Signal generation.

With MT5 connected, the strategy chosen by STRATEGY (services/strategies.py)
is evaluated on closed MT5 bars for every pair. The result is kept in
`latest_decisions` for the auto-trader and turned into Signal objects for
the dashboard.

Without MT5 (e.g. on Render) only the original SMA/RSI signals are shown,
computed from daily ECB rates; nothing is traded.
"""
from __future__ import annotations
from datetime import datetime, timezone
from typing import List, Optional

import numpy as np
import pandas as pd

from config import settings
from models import Signal
from services import mt5_client, strategies
from services.market_data import usd_history, pair_series


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = -delta.clip(upper=0).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _sma_cross(df: pd.DataFrame, pair: str) -> Optional[Signal]:
    if len(df) < 55:
        return None
    close = df["Close"]
    sma20 = close.rolling(20).mean()
    sma50 = close.rolling(50).mean()
    prev_diff = sma20.iloc[-2] - sma50.iloc[-2]
    curr_diff = sma20.iloc[-1] - sma50.iloc[-1]
    if prev_diff <= 0 < curr_diff:
        direction, reason = "BUY", "SMA(20) crossed above SMA(50)"
    elif prev_diff >= 0 > curr_diff:
        direction, reason = "SELL", "SMA(20) crossed below SMA(50)"
    else:
        direction = "BUY" if curr_diff > 0 else "SELL"
        reason = f"SMA(20) {'above' if curr_diff > 0 else 'below'} SMA(50)"
    strength = float(min(abs(curr_diff) / close.iloc[-1] * 100, 1.0))
    return Signal(
        pair=pair,
        direction=direction,
        strength=round(strength, 3),
        strategy="SMA_20_50_cross",
        reason=reason,
        generated_at=datetime.now(timezone.utc),
    )


def _rsi_signal(df: pd.DataFrame, pair: str) -> Optional[Signal]:
    if len(df) < 20:
        return None
    rsi = _rsi(df["Close"])
    val = float(rsi.iloc[-1])
    if np.isnan(val):
        return None
    if val < 30:
        direction, reason, strength = "BUY", f"RSI={val:.1f} (oversold)", (30 - val) / 30
    elif val > 70:
        direction, reason, strength = "SELL", f"RSI={val:.1f} (overbought)", (val - 70) / 30
    else:
        direction, reason, strength = "HOLD", f"RSI={val:.1f}", 0.0
    return Signal(
        pair=pair,
        direction=direction,
        strength=round(min(strength, 1.0), 3),
        strategy="RSI_14",
        reason=reason,
        generated_at=datetime.now(timezone.utc),
    )


# pair -> what the strategy wants after the last closed bar; read by services/trader.py
latest_decisions: dict[str, dict] = {}


def _decide(pair: str, p: strategies.Params, timeframe: Optional[str] = None) -> tuple[dict, pd.DataFrame]:
    """timeframe: bars to use (default MT5_TIMEFRAME); risk profiles pass their own."""
    bars = mt5_client.rates_utc(pair, count=strategies.bars_needed(p) + 1,
                                timeframe=timeframe).iloc[:-1]  # drop the forming bar
    pip = mt5_client.pip_size(pair)
    bars, _ = strategies.repair_spikes(bars, pip)  # same bad-tick repair as the backtest
    row = strategies.compute(bars, p, pip).iloc[-1]
    entry = {1: "BUY", -1: "SELL"}.get(int(row["entry"]))
    decision = {
        "pair": pair,
        "entry": entry,
        "exit_long": bool(row["exit_long"]),
        "exit_short": bool(row["exit_short"]),
        "sl_pips": round(float(row["sl"]) / pip, 1) if entry else None,
        "tp_pips": round(float(row["tp"]) / pip, 1) if entry else None,
        "score": float(row["score"]),
        "bar_time": bars.index[-1].to_pydatetime(),
        "reason": strategies.describe(row, p),
    }
    return decision, bars


def generate_signals() -> List[Signal]:
    global latest_decisions
    use_mt5 = mt5_client.connect()
    usd_df = None
    if not use_mt5:
        latest_decisions = {}
        try:
            usd_df = usd_history()
        except Exception as e:
            print(f"[signals] failed: {e}")
            return []

    p = strategies.from_settings()
    signals: List[Signal] = []
    decisions: dict[str, dict] = {}
    for pair in settings.fx_pairs:
        try:
            if use_mt5:
                decision, df = _decide(pair, p)
                decisions[pair] = decision
                if p.strategy != "sma_rsi":
                    signals.append(Signal(
                        pair=pair,
                        direction=decision["entry"] or "HOLD",
                        strength=round(min(abs(decision["score"]), 1.0), 3),
                        strategy=p.strategy,
                        reason=decision["reason"],
                        generated_at=datetime.now(timezone.utc),
                    ))
                    continue
            else:
                df = pd.DataFrame({"Close": pair_series(pair, usd_df)})
            for fn in (_sma_cross, _rsi_signal):
                sig = fn(df, pair)
                if sig:
                    signals.append(sig)
        except Exception as e:
            print(f"[signals] {pair} failed: {e}")
    if use_mt5:
        latest_decisions = decisions
    return signals
