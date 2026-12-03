"""Daily profit and loss review, one row per risk profile per UTC day.

Runs just after midnight UTC for the day before (and catches up on the day
before at start-up if it was missed). For each profile it counts the trades
closed that day, adds up profit, and compares the last 30 days with the
profile's backtest. When live trading drifts from what was tested it writes
a short note with a suggested action, e.g.:

  * profit factor below 1 over 30 days         -> consider pausing it
  * win rate 10+ points below the backtest      -> edge may not be real
  * drawdown deeper than the backtest's worst    -> cut lots or pause
  * daily loss stop reached

Rows always go to logs/daily_results.csv. If GOOGLE_SHEET_ID and
GOOGLE_SERVICE_ACCOUNT_FILE are set they are also written to the sheet's
"Daily Results" tab (services/sheets.py). A day already recorded for a
profile is never written twice.

Without risk profiles (AUTO_TRADE_PROFILES empty) the single setup is
reviewed as one row named after its strategy.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from config import settings
from services import mt5_client, profiles, sheets

LOG = Path(__file__).resolve().parent.parent / "logs" / "daily_results.csv"
COLUMNS = ["Date", "Profile", "Magic number", "Trades closed", "Wins", "Losses",
           "Win rate", "Net profit (USD)", "Balance at close (USD)", "Notes"]
MIN_TRADES_TO_JUDGE = 30  # fewer trades than this over 30 days says little either way


def _books() -> list[dict]:
    profs = profiles.active()
    if profs:
        return [{"name": p.name, "magic": p.magic, "max_daily_losses": p.max_daily_losses,
                 "win_rate": p.expected_win_rate, "pf": p.expected_profit_factor,
                 "max_dd": p.expected_max_drawdown, "since": p.live_since} for p in profs]
    return [{"name": settings.strategy.lower(), "magic": settings.mt5_magic, "max_daily_losses": 0,
             "win_rate": 0.0, "pf": 0.0, "max_dd": 0.0, "since": ""}]


def _stats(trades: list[dict]) -> dict:
    profits = [t["profit"] for t in trades]
    wins, losses = [p for p in profits if p > 0], [p for p in profits if p < 0]
    gross_loss = -sum(losses)
    equity, peak, dd = 0.0, 0.0, 0.0
    for p in profits:  # trades are in closing order
        equity += p
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return {"n": len(profits), "wins": len(wins), "losses": len(losses), "net": round(sum(profits), 2),
            "win_rate": len(wins) / len(profits) * 100 if profits else 0.0,
            "pf": sum(wins) / gross_loss if gross_loss else float("inf"), "dd": dd}


def _notes(book: dict, day_stats: dict, month: dict) -> str:
    notes = []
    if book["max_daily_losses"] and day_stats["losses"] >= book["max_daily_losses"]:
        notes.append(f"Daily loss stop reached ({day_stats['losses']} losing trades).")
    if month["n"] >= MIN_TRADES_TO_JUDGE:
        if month["pf"] < 1.0:
            notes.append(f"Losing over 30 days: profit factor {month['pf']:.2f} on {month['n']} trades"
                         f" (backtest {book['pf']:.2f}). Consider pausing this profile.")
        if book["win_rate"] and month["win_rate"] < book["win_rate"] - 10:
            notes.append(f"Win rate {month['win_rate']:.0f}% over 30 days vs {book['win_rate']:.0f}% in the"
                         " backtest. The tested edge may come from bad ticks in the demo data; watch closely.")
    if book["max_dd"] and month["dd"] > book["max_dd"]:
        notes.append(f"30-day drawdown {month['dd']:.2f} is deeper than the backtest's worst"
                     f" ({book['max_dd']:.2f}). Cut the lot size or pause.")
    if not notes and month["n"] >= MIN_TRADES_TO_JUDGE:
        notes.append(f"In line with the backtest (30 days: {month['n']} trades, win rate"
                     f" {month['win_rate']:.0f}%, profit factor {month['pf']:.2f}).")
    return " ".join(notes)


def review(day: date) -> list[list]:
    """Rows for `day` (UTC), one per book, in the sheet's column order."""
    if not mt5_client.connect():
        raise RuntimeError("MT5 not connected")
    account = mt5_client.account() or {}
    trades = mt5_client.bot_deals(days=(datetime.now(timezone.utc).date() - day).days + 31)
    start_30 = (day - timedelta(days=29)).isoformat()
    rows = []
    for book in _books():
        mine = [t for t in trades if t["magic"] == book["magic"] and t["opened_utc"] >= book["since"]]
        on_day = [t for t in mine if t["closed_utc"][:10] == day.isoformat()]
        last_30 = [t for t in mine if start_30 <= t["closed_utc"][:10] <= day.isoformat()]
        d = _stats(on_day)
        rows.append([day.isoformat(), book["name"], book["magic"], d["n"], d["wins"], d["losses"],
                     None,  # win rate: the sheet works it out; left blank so its formula fills it
                     d["net"], account.get("balance"), _notes(book, d, _stats(last_30))])
    return rows


def _recorded() -> set[tuple[str, str]]:
    if not LOG.exists():
        return set()
    with LOG.open(newline="", encoding="utf-8") as f:
        return {(r["Date"], r["Profile"]) for r in csv.DictReader(f)}


def run(day: date | None = None) -> list[list]:
    """Review `day` (default: yesterday, UTC) and record rows not yet recorded."""
    if not settings.daily_review_enabled:
        return []
    day = day or (datetime.now(timezone.utc).date() - timedelta(days=1))
    done = _recorded()
    rows = [r for r in review(day) if (r[0], r[1]) not in done]
    if rows:
        LOG.parent.mkdir(exist_ok=True)
        new_file = not LOG.exists()
        with LOG.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(COLUMNS)
            for r in rows:
                w.writerow(["" if v is None else v for v in r])
        for r in rows:
            print(f"[review] {r[0]} {r[1]}: {r[3]} trades, net {r[7]:+.2f}. {r[9]}")
    sync_sheet()
    return rows


def sync_sheet() -> int:
    """Copy every row of the CSV that the Google sheet doesn't have yet, so a
    failed upload is retried next time. Returns the number of rows written."""
    if not sheets.configured() or not LOG.exists():
        return 0
    with LOG.open(newline="", encoding="utf-8") as f:
        rows = [[r[c] for c in COLUMNS] for r in csv.DictReader(f)]
    try:
        n = sheets.append_daily_results(rows)
        if n:
            print(f"[review] wrote {n} rows to Google Sheets")
        return n
    except Exception as e:
        print(f"[review] could not write to Google Sheets (will retry): {type(e).__name__} {e}")
        return 0
