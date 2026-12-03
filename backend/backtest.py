"""Backtest the auto-trader on MT5 price history and compare strategies.

Uses the same strategy code as the live bot (services/strategies.py) and
the same trading rules as services/trader.py:
  * strategy exits, then entries inside the trading window only
  * one position per pair, max positions, optional ranking by score
  * stop loss / take profit, and the broker's spread on every entry and exit

Run it on the PC with MT5 (the terminal must be open and logged in):

    cd backend
    .venv\\Scripts\\python.exe backtest.py                       # all strategies, default grids
    .venv\\Scripts\\python.exe backtest.py --strategies trend --timeframes H1,H4
    .venv\\Scripts\\python.exe backtest.py --offline             # reuse cached data, no MT5
    .venv\\Scripts\\python.exe backtest.py --help

It only reads price history; it never places orders. Price data is cached
in backend/data/. Results are printed and saved to backend/backtests/.

Things it can't test: the news blackout and sentiment filter (no historical
news), and slippage.

Assumptions (all on the cautious side):
  * decisions are made at each bar open from closed bars; live, the bot
    checks every 15 minutes, so its entries can be a little later
  * if a bar touches both the stop loss and the take profit, the stop loss
    is assumed to have been hit first
  * the spread is MT5's recorded spread for each bar, plus --extra-spread
  * profit per pip is converted at today's exchange rate
  * MT5 often holds only ~1 bar per day for older dates; that sparse part
    is detected and dropped, so the tested period can be shorter than --days
  * demo feeds contain bad ticks (impossible one-bar prices); they are
    clipped (strategies.repair_spikes) and the count is printed. A feed
    with many of them can't be trusted for testing however it is cleaned.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from config import settings  # noqa: E402
from services import market_hours, mt5_client, strategies  # noqa: E402
from services.strategies import Params  # noqa: E402

DATA_DIR = HERE / "data"
OUT_DIR = HERE / "backtests"
TF_MINUTES = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
WARMUP = 260  # bars before the first trade, enough for every indicator


# --- data ---------------------------------------------------------------------

def load_history(pair: str, tf: str, days: int, offline: bool) -> tuple[pd.DataFrame, dict]:
    cache, meta_file = DATA_DIR / f"{pair}_{tf}.csv", DATA_DIR / f"{pair}_{tf}.json"
    count = int(days * 1440 / TF_MINUTES[tf] * 5 / 7) + 200  # trading bars + warm-up
    if not offline:
        df, meta = mt5_client.history(pair, tf, count)
        DATA_DIR.mkdir(exist_ok=True)
        df.to_csv(cache)
        meta_file.write_text(json.dumps(meta))
    elif cache.exists() and meta_file.exists():
        df = pd.read_csv(cache, index_col=0, float_precision="round_trip")  # exact, so --offline matches live
        df.index = pd.to_datetime(df.index)
        meta = json.loads(meta_file.read_text())
    else:
        raise SystemExit(f"--offline: no cached data for {pair} {tf}; run once with MT5 open first")
    return df.iloc[-count:], meta


def dense_tail(df: pd.DataFrame, tf: str) -> pd.DataFrame:
    """Drop the old part of the history where MT5 only has a few bars per day.
    A stretch is sparse when the typical gap between bars is over 1.5 bars."""
    if len(df) < 200:
        return df
    gap_min = df.index.to_series().diff().dt.total_seconds().div(60)
    typical = gap_min.rolling(50, min_periods=50).median()
    sparse = np.flatnonzero((typical > 1.5 * TF_MINUTES[tf]).to_numpy())
    return df.iloc[sparse[-1] + 1:] if len(sparse) else df


def server_to_utc(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """MT5 bar times are broker server time. Work out the offset from the data:
    the first bar after each weekend gap is the real weekly open (Sunday 17:00
    New York), whose UTC time market_hours knows."""
    times = index.to_pydatetime()
    offsets = np.full(len(times), np.nan)
    gaps = np.flatnonzero(np.diff(index.values) > np.timedelta64(36, "h")) + 1
    for g in gaps:
        t = times[g].replace(tzinfo=timezone.utc)
        week_open = market_hours.week_bounds(t)[0]
        true_open = min((week_open, week_open + timedelta(days=7)), key=lambda c: abs(t - c))
        hours = round((t - true_open).total_seconds() / 3600)
        if abs(hours) <= 14:  # a gap that isn't a weekend (missing data) gives nonsense
            offsets[g] = hours
    s = pd.Series(offsets).ffill().bfill()
    hours = s.fillna(0).to_numpy()
    return pd.DatetimeIndex(index - pd.to_timedelta(hours, unit="h")).tz_localize("UTC")


def prepare(pairs: list[str], tf: str, days: int, offline: bool, trim: bool = True,
            repair: bool = True) -> dict:
    """Load every pair and put the bars on real UTC time."""
    frames, metas, notes, spikes = {}, {}, [], {}
    for pair in pairs:
        df, meta = load_history(pair, tf, days, offline)
        before = len(df)
        if trim:
            df = dense_tail(df, tf)
        if len(df) < before:
            notes.append(f"{pair}: {before - len(df)} sparse old bars dropped")
        if len(df) < WARMUP + 100:
            raise SystemExit(f"{pair} {tf}: only {len(df)} usable bars. In MT5, open a {pair} {tf} chart "
                             "and scroll back (Home key) to download more history, then re-run.")
        df = df.copy()
        if repair:
            df, fixed = strategies.repair_spikes(df, meta["pip"])
            spikes[pair] = fixed
        df.index = server_to_utc(df.index)
        frames[pair], metas[pair] = df[~df.index.duplicated()], meta
    idx = pd.DatetimeIndex(sorted(set().union(*(f.index for f in frames.values()))))
    first = int(idx.searchsorted(max(f.index[WARMUP] for f in frames.values())))
    allowed = [market_hours.trading_window(t.to_pydatetime())[0] for t in idx]
    raw = {p: {c: f[c].reindex(idx).tolist() for c in ("Open", "High", "Low", "Close", "Spread")}
           for p, f in frames.items()}
    return {"tf": tf, "times": idx, "frames": frames, "metas": metas, "raw": raw,
            "allowed": allowed, "first": first, "notes": notes, "spikes": spikes}


def decisions(data: dict, p: Params) -> dict:
    """Strategy output per pair, shifted one bar: what is known at each bar's open."""
    idx, out = data["times"], {}
    for pair, f in data["frames"].items():
        d = strategies.compute(f, p, data["metas"][pair]["pip"]).shift(1)
        d = d.reindex(idx)
        out[pair] = {
            "entry": d["entry"].fillna(0).astype(int).tolist(),
            "exit_long": d["exit_long"].eq(True).tolist(),  # NaN (no bar / warm-up) -> False
            "exit_short": d["exit_short"].eq(True).tolist(),
            "sl": d["sl"].tolist(), "tp": d["tp"].tolist(), "score": d["score"].fillna(0.0).tolist(),
        }
    return out


# --- simulation ---------------------------------------------------------------

def simulate(data: dict, p: Params, max_positions: int, volume: float, extra_spread_pips: float,
             commission_per_lot: float, rank_by_score: bool, max_daily_losses: int = 0) -> list[dict]:
    """max_daily_losses: after this many losing trades in a UTC day, open no
    new trades until the next day (0 = no limit). Open trades are kept."""
    times, raw, metas, allowed = data["times"], data["raw"], data["metas"], data["allowed"]
    dec = decisions(data, p)
    pairs = list(raw)
    pos: dict[str, dict] = {}
    trades: list[dict] = []
    losses_on: dict = {}  # UTC date -> losing trades closed that day

    def close(pair: str, i: int, price: float, reason: str) -> None:
        q = pos.pop(pair)
        pip = metas[pair]["pip"]
        pips = (price - q["entry"]) / pip if q["dir"] == "BUY" else (q["entry"] - price) / pip
        per_pip = metas[pair]["profit_per_pip_per_lot"] or 10.0
        profit = round(pips * per_pip * volume - commission_per_lot * volume, 2)
        trades.append({
            "pair": pair, "direction": q["dir"], "opened": times[q["i"]], "closed": times[i],
            "entry": q["entry"], "exit": price, "reason": reason, "pips": round(pips, 1),
            "profit": profit,
        })
        if profit < 0:
            day = times[i].date()
            losses_on[day] = losses_on.get(day, 0) + 1

    for i in range(data["first"], len(times)):
        bars = {}
        for pair in pairs:
            c = raw[pair]
            o = c["Open"][i]
            if o == o:  # not NaN: this pair has a bar now
                spread = (c["Spread"][i] if c["Spread"][i] == c["Spread"][i] else 0.0) \
                    + extra_spread_pips * metas[pair]["pip"]
                bars[pair] = (o, c["High"][i], c["Low"][i], spread)

        # 1) price gapped through SL/TP at the open (e.g. Monday open)
        for pair in list(pos):
            if pair not in bars:
                continue
            o, _, _, spread = bars[pair]
            q = pos[pair]
            px = o if q["dir"] == "BUY" else o + spread  # BUY exits at bid, SELL at ask
            if (q["dir"] == "BUY" and (px <= q["sl"] or px >= q["tp"])) or \
               (q["dir"] == "SELL" and (px >= q["sl"] or px <= q["tp"])):
                close(pair, i, px, "gap")

        # 2) strategy exits (any time the market is open)
        for pair in list(pos):
            if pair not in bars:
                continue
            q, d = pos[pair], dec[pair]
            if (q["dir"] == "BUY" and d["exit_long"][i]) or (q["dir"] == "SELL" and d["exit_short"][i]):
                o, _, _, spread = bars[pair]
                close(pair, i, o if q["dir"] == "BUY" else o + spread, "exit")

        # 3) entries (same rules as trader.run), inside the trading window only
        stopped_today = max_daily_losses and losses_on.get(times[i].date(), 0) >= max_daily_losses
        if allowed[i] and not stopped_today:
            cands = [pair for pair in pairs if pair in bars and dec[pair]["entry"][i]]
            if rank_by_score:
                cands.sort(key=lambda pr: -abs(dec[pr]["score"][i]))
            for pair in cands:
                d = dec[pair]
                want = "BUY" if d["entry"][i] > 0 else "SELL"
                sl, tp = d["sl"][i], d["tp"][i]
                if sl != sl or tp != tp:
                    continue
                o, _, _, spread = bars[pair]
                existing = pos.get(pair)
                if existing and existing["dir"] == want:
                    continue
                if existing:
                    close(pair, i, o if existing["dir"] == "BUY" else o + spread, "signal")
                elif len(pos) >= max_positions:
                    continue
                if want == "BUY":
                    entry = o + spread
                    pos[pair] = {"dir": want, "entry": entry, "i": i, "sl": entry - sl, "tp": entry + tp}
                else:
                    entry = o
                    pos[pair] = {"dir": want, "entry": entry, "i": i, "sl": entry + sl, "tp": entry - tp}

        # 4) stop loss / take profit during the bar (stop loss first if both)
        for pair in list(pos):
            if pair not in bars:
                continue
            _, h, l, spread = bars[pair]
            q = pos[pair]
            if q["dir"] == "BUY":
                if l <= q["sl"]:
                    close(pair, i, q["sl"], "sl")
                elif h >= q["tp"]:
                    close(pair, i, q["tp"], "tp")
            else:
                if h + spread >= q["sl"]:
                    close(pair, i, q["sl"], "sl")
                elif l + spread <= q["tp"]:
                    close(pair, i, q["tp"], "tp")

    # still open at the end: close at the last price
    for pair in list(pos):
        c = raw[pair]
        last = max(j for j in range(len(times)) if c["Close"][j] == c["Close"][j])
        spread = c["Spread"][last] if c["Spread"][last] == c["Spread"][last] else 0.0
        close(pair, last, c["Close"][last] if pos[pair]["dir"] == "BUY" else c["Close"][last] + spread, "end")
    return trades


def metrics(trades: list[dict], start: datetime, end: datetime) -> dict:
    if not trades:
        return {"trades": 0}
    df = pd.DataFrame(trades).sort_values("closed")
    wins, losses = df[df.profit > 0], df[df.profit < 0]
    equity = df.profit.cumsum()
    mid = start + (end - start) / 2
    gross_loss = -losses.profit.sum()
    return {
        "trades": len(df),
        "win_rate_%": round(len(wins) / len(df) * 100, 1),
        "avg_win_pips": round(wins.pips.mean(), 1) if len(wins) else 0.0,
        "avg_loss_pips": round(losses.pips.mean(), 1) if len(losses) else 0.0,
        "profit_factor": round(wins.profit.sum() / gross_loss, 2) if gross_loss else float("inf"),
        "net_pips": round(df.pips.sum(), 1),
        "net_profit": round(df.profit.sum(), 2),
        "max_drawdown": round((equity.cummax().clip(lower=0) - equity).max(), 2),
        "1st_half": round(df[df.closed < mid].profit.sum(), 2),
        "2nd_half": round(df[df.closed >= mid].profit.sum(), 2),
    }


# --- timing ---------------------------------------------------------------------

# Trading sessions by UTC hour of entry (roughly; they shift an hour with daylight saving)
SESSIONS = [(0, 7, "1 Asia"), (7, 12, "2 London"), (12, 16, "3 London+NY"), (16, 21, "4 New York"),
            (21, 24, "5 Late/rollover")]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def timing_report(trades: list[dict], start: datetime, end: datetime, min_trades: int = 30) -> pd.DataFrame:
    """Profit by entry hour (UTC), weekday and session. A slot is flagged
    'avoid' only if it lost money in BOTH halves of the period and 'strong'
    only if it made money in both with profit factor >= 1.3, each with at
    least min_trades trades; one good or bad half is usually noise."""
    if not trades:
        return pd.DataFrame()
    df = pd.DataFrame(trades)
    opened = pd.to_datetime(df.opened, utc=True)
    df["hour"] = opened.dt.hour.map(lambda h: f"{h:02d}h")
    df["weekday"] = opened.dt.weekday.map(lambda d: f"{d} {WEEKDAYS[d]}")
    df["session"] = opened.dt.hour.map(lambda h: next(s for a, b, s in SESSIONS if a <= h < b))
    mid = pd.Timestamp(start + (end - start) / 2)
    df["half"] = np.where(opened < mid, 1, 2)
    rows = []
    for by in ("session", "weekday", "hour"):
        for slot, g in df.groupby(by):
            win, loss = g.profit[g.profit > 0].sum(), -g.profit[g.profit < 0].sum()
            pf = win / loss if loss else float("inf")
            h1, h2 = g.profit[g.half == 1].sum(), g.profit[g.half == 2].sum()
            flag = ""
            if len(g) >= min_trades and h1 < 0 and h2 < 0:
                flag = "avoid"
            elif len(g) >= min_trades and h1 > 0 and h2 > 0 and pf >= 1.3:
                flag = "strong"
            rows.append({"by": by, "slot": slot, "trades": len(g), "win_rate_%": round((g.profit > 0).mean() * 100, 1),
                         "profit_factor": round(pf, 2), "net_profit": round(g.profit.sum(), 2),
                         "1st_half": round(h1, 2), "2nd_half": round(h2, 2), "flag": flag})
    return pd.DataFrame(rows)


# --- risk profiles --------------------------------------------------------------

def run_profiles(args, pairs: list[str]) -> None:
    """Run the conservative / neutral / aggressive profiles side by side,
    split the common period into folds, and break each down by time."""
    from services.profiles import PROFILES
    names = [x.strip().lower() for x in args.profiles.split(",")] if args.profiles != "all" else list(PROFILES)
    profs = [PROFILES[n] for n in names]
    datas, results = {}, []
    t0 = time.time()
    for tf in dict.fromkeys(p.timeframe for p in profs):
        print(f"Loading {tf} history for {len(pairs)} pairs ...", flush=True)
        datas[tf] = prepare(pairs, tf, args.days, args.offline, trim=not args.keep_sparse,
                            repair=not args.keep_spikes)
    for prof in profs:
        data = datas[prof.timeframe]
        start, end = data["times"][data["first"]].to_pydatetime(), data["times"][-1].to_pydatetime()
        trades = simulate(data, prof.params, prof.max_positions, prof.volume, args.extra_spread,
                          args.commission, prof.rank_by_score, prof.max_daily_losses)
        results.append((prof, trades, start, end))

    # Folds over the period every profile covers, so they are compared like for like
    folds = args.walk_forward or 4
    c_start, c_end = max(pd.Timestamp(r[2]) for r in results), min(pd.Timestamp(r[3]) for r in results)
    edges = [c_start + (c_end - c_start) * j / folds for j in range(folds + 1)]

    OUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    rows, timings = [], {}
    for prof, trades, start, end in results:
        m = metrics(trades, start, end)
        fold_nets = [_score(_window(trades, edges[k], edges[k + 1]))[1] for k in range(folds)]
        rows.append({"profile": prof.name, "timeframe": prof.timeframe, "settings": prof.params.label(),
                     "lots": prof.volume, "max_open": prof.max_positions,
                     "daily_loss_stop": prof.max_daily_losses or "-", "days": (end - start).days, **m,
                     "profit/drawdown": round(m["net_profit"] / m["max_drawdown"], 2)
                     if m.get("max_drawdown") else None,
                     "folds_positive": f"{sum(x > 0 for x in fold_nets)}/{folds}",
                     "fold_profits": " ".join(f"{x:+.0f}" for x in fold_nets)})
        if trades:
            pd.DataFrame(trades).to_csv(OUT_DIR / f"{stamp}_trades_{prof.name}.csv", index=False)
        timings[prof.name] = timing_report(trades, start, end)
        timings[prof.name].to_csv(OUT_DIR / f"{stamp}_timing_{prof.name}.csv", index=False)
    table = pd.DataFrame(rows)
    table.to_csv(OUT_DIR / f"{stamp}_profiles.csv", index=False)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 500)
    cost = f", +{args.extra_spread:g} pips extra cost per trade" if args.extra_spread else ""
    print(f"\nRisk profiles ({time.time() - t0:.0f}s{cost}). Folds: {folds} equal slices of "
          f"{c_start:%d %b %Y} to {c_end:%d %b %Y}, settings fixed:\n")
    print(table.drop(columns=["settings"]).to_string(index=False))
    for prof in profs:
        print(f"  {prof.name}: {prof.timeframe} {prof.params.label()} - {prof.notes}")
    print("\nprofit/drawdown is the fairest way to compare: lot sizes differ, so raw profit doesn't.")

    for name, t in timings.items():
        if t.empty:
            continue
        print(f"\nTiming, {name} (UTC; 'avoid' = lost money in both halves, 'strong' = made money in both, PF >= 1.3):")
        print(t[t.by == "session"].drop(columns="by").to_string(index=False))
        print(t[t.by == "weekday"].drop(columns="by").to_string(index=False))
        flagged = t[(t.by == "hour") & (t.flag != "")]
        if len(flagged):
            print("  hours flagged:", ", ".join(f"{r.slot} {r.flag} ({r.net_profit:+.0f}, {r.trades} trades)"
                                                for r in flagged.itertuples()))
        else:
            print("  no single hour is consistently good or bad")
    print(f"\nSaved to {OUT_DIR / (stamp + '_profiles.csv')} (+ trade lists and timing tables per profile)")


# --- walk-forward ---------------------------------------------------------------

def _window(trades: list[dict], a: pd.Timestamp, b: pd.Timestamp) -> list[dict]:
    """Trades opened in [a, b). A trade belongs to the window it was opened in."""
    return [t for t in trades if a <= t["opened"] < b]


def _score(trades: list[dict]) -> tuple[int, float, float]:
    """(trades, net profit, profit factor)."""
    if not trades:
        return 0, 0.0, 0.0
    profits = np.array([t["profit"] for t in trades])
    loss = -profits[profits < 0].sum()
    pf = profits[profits > 0].sum() / loss if loss else float("inf")
    return len(trades), float(profits.sum()), float(pf)


def walk_forward(runs: list[dict], all_trades: dict, folds: int, min_trades: int, current) -> pd.DataFrame:
    """Anchored walk-forward. The common test period is cut into folds+1 equal
    chunks. For fold k, every setting is ranked on chunks 0..k-1 (in-sample)
    and the best one is then judged on chunk k, which it has not seen
    (out-of-sample). Repeated per strategy and across all strategies.

    Each setting is simulated once over the whole period, so indicators and
    open positions carry across chunk edges just as they would live."""
    start = max(r["start"] for r in runs)  # timeframes cover different spans; use the overlap
    end = min(r["end"] for r in runs)
    edges = [start + (end - start) * j / (folds + 1) for j in range(folds + 2)]
    groups = {"ALL": runs, **{s: [r for r in runs if r["strategy"] == s]
                               for s in dict.fromkeys(r["strategy"] for r in runs)}}
    cur = [r for r in runs if r["_key"] == current]
    if cur:
        groups["CURRENT (fixed)"] = cur

    rows = []
    for label, group in groups.items():
        oos, picks = [], []
        for k in range(1, folds + 1):
            best, best_net = None, -float("inf")
            for r in group:
                n, net, _ = _score(_window(all_trades[r["_key"]], edges[0], edges[k]))
                if n >= min_trades * k and net > best_net:
                    best, best_net = r, net
            if best is None:
                picks.append("-")
                continue
            test = _window(all_trades[best["_key"]], edges[k], edges[k + 1])
            oos += test
            picks.append(f"{best['timeframe']} {best['settings']}  "
                         f"in {best_net:+.0f} / out {_score(test)[1]:+.0f}")
        n, net, pf = _score(oos)
        fold_nets = [_score(_window(oos, edges[k], edges[k + 1]))[1] for k in range(1, folds + 1)]
        rows.append({"selector": label, "oos_trades": n, "oos_profit_factor": round(pf, 2),
                     "oos_net_profit": round(net, 2),
                     "folds_positive": f"{sum(x > 0 for x in fold_nets)}/{folds}",
                     "picks": picks})
    table = pd.DataFrame(rows)
    table.attrs["edges"] = edges
    return table


# --- command line -------------------------------------------------------------

def parse_pairs_of_numbers(text: str) -> list[tuple[float, float]]:
    return [tuple(float(x) for x in part.split("/")) for part in text.split(",")]  # type: ignore[misc]


def grid(strategy: str, tf: str, args, base: Params) -> list[Params]:
    """Parameter combinations to try for one strategy on one timeframe."""
    if strategy == "sma_rsi":
        return [replace(base, strategy=strategy, min_score=s, sl_pips=sl, tp_pips=tp)
                for s in args.scores for sl, tp in args.sl_tp]
    if strategy == "trend":
        return [replace(base, strategy=strategy, adx_min=a, atr_sl=sl, atr_tp=tp)
                for a in args.adx for sl, tp in args.atr]
    if strategy == "breakout":
        if TF_MINUTES[tf] > 60:
            return []  # needs intraday bars to see the Asian range
        return [replace(base, strategy=strategy, rr=rr, asia_end=end, entry_end=end + 3)
                for rr in args.rr for end in args.asia_end]
    if strategy == "meanrev":
        return [replace(base, strategy=strategy, band_k=k, adx_max=a, mr_atr_sl=sl)
                for k in args.bands for a in args.adx_max for sl in args.mr_sl]
    raise SystemExit(f"unknown strategy {strategy}; use one of {', '.join(strategies.NAMES)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Backtest the FX bot's strategies on MT5 history.")
    ap.add_argument("--days", type=int, default=365, help="history to request (default 365)")
    ap.add_argument("--strategies", default=",".join(strategies.NAMES), help="comma list (default: all)")
    ap.add_argument("--timeframes", default="H1,M15,H4", help="comma list, e.g. H1,M15 (default H1,M15,H4)")
    ap.add_argument("--pairs", default=",".join(settings.fx_pairs), help="comma list (default: config pairs)")
    ap.add_argument("--scores", default="0.05,0.1,0.2", help="sma_rsi: min scores to try")
    ap.add_argument("--sl-tp", default="20/40,30/60,50/100", help="sma_rsi: stop/target pips to try")
    ap.add_argument("--adx", default="0,20,25", help="trend: minimum ADX values to try (0 = no ADX filter)")
    ap.add_argument("--atr", default="1.5/3,2/4,3/6", help="trend: stop/target as multiples of ATR")
    ap.add_argument("--rr", default="1,1.5,2", help="breakout: reward/risk ratios to try")
    ap.add_argument("--asia-end", default="7,8", help="breakout: UTC hour the Asian range ends")
    ap.add_argument("--bands", default="2,2.5", help="meanrev: Bollinger band widths (std devs) to try")
    ap.add_argument("--adx-max", default="25,100", help="meanrev: only fade below this ADX (100 = no filter)")
    ap.add_argument("--mr-sl", default="2,3", help="meanrev: stop loss as multiples of ATR")
    ap.add_argument("--volume", type=float, default=settings.auto_trade_volume, help="lots per trade")
    ap.add_argument("--max-positions", type=int, default=settings.auto_trade_max_positions)
    ap.add_argument("--rank-by-score", action=argparse.BooleanOptionalAction,
                    default=settings.auto_trade_rank_by_score,
                    help="strongest signals get free slots first (default: AUTO_TRADE_RANK_BY_SCORE)")
    ap.add_argument("--extra-spread", type=float, default=0.0, help="extra pips of cost per trade")
    ap.add_argument("--commission", type=float, default=0.0, help="round-trip commission per lot")
    ap.add_argument("--offline", action="store_true", help="use cached data in backend/data/, no MT5")
    ap.add_argument("--keep-sparse", action="store_true", help="don't drop sparse old history (not advised)")
    ap.add_argument("--keep-spikes", action="store_true", help="don't repair bad ticks in the price data")
    ap.add_argument("--walk-forward", type=int, default=0, metavar="FOLDS",
                    help="also run an anchored walk-forward with this many out-of-sample folds (e.g. 4)")
    ap.add_argument("--wf-min-trades", type=int, default=20,
                    help="walk-forward: a setting needs this many in-sample trades per chunk to be picked")
    ap.add_argument("--profiles", nargs="?", const="all", default="",
                    help="run the risk profiles (services/profiles.py) instead of the strategy sweep: "
                         "all, or a comma list such as conservative,neutral. Includes a timing breakdown")
    args = ap.parse_args()

    pairs = [x.strip().upper() for x in args.pairs.split(",") if x.strip()]
    tfs = [x.strip().upper() for x in args.timeframes.split(",") if x.strip()]
    names = [x.strip().lower() for x in args.strategies.split(",") if x.strip()]
    args.scores = [float(x) for x in args.scores.split(",")]
    args.sl_tp = parse_pairs_of_numbers(args.sl_tp)
    args.adx = [float(x) for x in args.adx.split(",")]
    args.atr = parse_pairs_of_numbers(args.atr)
    args.rr = [float(x) for x in args.rr.split(",")]
    args.asia_end = [int(x) for x in args.asia_end.split(",")]
    args.bands = [float(x) for x in args.bands.split(",")]
    args.adx_max = [float(x) for x in args.adx_max.split(",")]
    args.mr_sl = [float(x) for x in args.mr_sl.split(",")]
    for tf in tfs:
        if tf not in TF_MINUTES or tf not in mt5_client.TIMEFRAMES:
            raise SystemExit(f"unknown timeframe {tf}; use one of {', '.join(mt5_client.TIMEFRAMES)}")
    if not args.offline and not mt5_client.connect():
        raise SystemExit("Can't connect to MT5. Open the terminal and log in, check MT5_ENABLED/MT5_* "
                         "in .env, or use --offline with cached data.")
    if args.profiles:
        run_profiles(args, pairs)
        return

    base = strategies.from_settings()
    current = (settings.mt5_timeframe.upper(), base)
    rows, all_trades = [], {}
    t0 = time.time()
    for tf in tfs:
        print(f"Loading {tf} history for {len(pairs)} pairs ...", flush=True)
        data = prepare(pairs, tf, args.days, args.offline, trim=not args.keep_sparse,
                       repair=not args.keep_spikes)
        start, end = data["times"][data["first"]].to_pydatetime(), data["times"][-1].to_pydatetime()
        dropped = f"; sparse older history dropped for {len(data['notes'])} pairs" if data["notes"] else ""
        print(f"  testing {start:%d %b %Y} to {end:%d %b %Y} ({(end - start).days} days){dropped}", flush=True)
        fixed = {k: v for k, v in data["spikes"].items() if v}
        if fixed:
            total = sum(len(f) for f in data["frames"].values())
            print(f"  repaired {sum(fixed.values())} bars with bad ticks ({sum(fixed.values()) / total:.1%}): "
                  + ", ".join(f"{k} {v}" for k, v in sorted(fixed.items(), key=lambda kv: -kv[1])), flush=True)
        for name in names:
            for p in grid(name, tf, args, base):
                trades = simulate(data, p, args.max_positions, args.volume, args.extra_spread,
                                  args.commission, args.rank_by_score)
                all_trades[(tf, p)] = trades
                rows.append({"strategy": name, "timeframe": tf, "settings": p.label(),
                             "now": "<-" if (tf, p) == current else "", "_key": (tf, p),
                             "_start": pd.Timestamp(start), "_end": pd.Timestamp(end),
                             "days": (end - start).days, **metrics(trades, start, end)})

    table = pd.DataFrame(rows).sort_values("net_profit", ascending=False, na_position="last")
    OUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    best_key = table.iloc[0]["_key"]
    for name, key in (("best", best_key), ("current", current)):
        if all_trades.get(key):
            pd.DataFrame(all_trades[key]).to_csv(OUT_DIR / f"{stamp}_trades_{name}.csv", index=False)
    wf = None
    if args.walk_forward > 0:
        runs = [{"strategy": r["strategy"], "timeframe": r["timeframe"], "settings": r["settings"],
                 "_key": r["_key"], "start": r["_start"], "end": r["_end"]} for r in rows]
        wf = walk_forward(runs, all_trades, args.walk_forward, args.wf_min_trades, current)
        wf.drop(columns="picks").to_csv(OUT_DIR / f"{stamp}_walkforward.csv", index=False)
    table = table.drop(columns=["_key", "_start", "_end"])
    table.to_csv(OUT_DIR / f"{stamp}_summary.csv", index=False)

    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 500)
    print(f"\nResults at {args.volume:g} lots, profit in account currency "
          f"({len(rows)} runs in {time.time() - t0:.0f}s; '<-' = your current .env settings):\n")
    print(table.to_string(index=False))
    print(f"\nSaved to {OUT_DIR / (stamp + '_summary.csv')} (+ trade lists for the best and current settings)")
    print("Trust a setting only if profit_factor is above ~1.2 with 100+ trades and BOTH halves are "
          "positive.\nThe best row of a sweep is usually partly luck.")

    if wf is not None:
        edges = wf.attrs["edges"]
        print(f"\nWalk-forward, {args.walk_forward} folds over {edges[0]:%d %b %Y} to {edges[-1]:%d %b %Y}. "
              f"Each fold picks the best setting by profit on everything before it, then trades it blind:\n")
        print(wf.drop(columns="picks").to_string(index=False))
        for _, r in wf.iterrows():
            print(f"\n  {r['selector']}:")
            for k, pick in enumerate(r["picks"], 1):
                print(f"    fold {k} ({edges[k]:%d %b} to {edges[k + 1]:%d %b}): {pick}")
        print("\nThe oos_ numbers are the honest ones: no setting was chosen using the data it is scored on. "
              "If a selector's oos_profit_factor\nis well below its in-sample results, the sweep's winner was "
              "mostly luck. 'CURRENT (fixed)' is your .env setting with no re-picking.")


if __name__ == "__main__":
    main()
