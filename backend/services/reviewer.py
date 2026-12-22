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
"Daily Results" tab (services/sheets.py).

Every run also looks back RECHECK_DAYS days: it fills in days that were missed
while the PC or bot was off, and corrects rows whose numbers have changed. That
happens when the PC wakes from sleep and MT5 hasn't yet downloaded the trades
the broker closed in the meantime.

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
RECHECK_DAYS = 30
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
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
    balance = mt5_client.balance_at(midnight)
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
                     d["net"], balance, _notes(book, d, _stats(last_30))])
    return rows


def _load() -> dict[tuple[str, str], list]:
    if not LOG.exists():
        return {}
    with LOG.open(newline="", encoding="utf-8") as f:
        return {(r["Date"], r["Profile"]): [r[c] for c in COLUMNS] for r in csv.DictReader(f)}


def _changed(old: list, new: list) -> bool:
    """The recorded row is out of date. Fewer trades than before means MT5's
    history is incomplete right now, so that never overwrites anything."""
    if int(new[3]) < int(old[3]):
        return False
    if [int(x) for x in old[3:6]] != [int(x) for x in new[3:6]] or abs(float(old[7]) - float(new[7])) > 0.005:
        return True
    return new[8] is not None and (old[8] in ("", None) or abs(float(old[8]) - float(new[8])) > 0.005)


def _save(rows: dict[tuple[str, str], list]) -> None:
    order = {b["name"]: i for i, b in enumerate(_books())}
    LOG.parent.mkdir(exist_ok=True)
    tmp = LOG.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for key in sorted(rows, key=lambda k: (k[0], order.get(k[1], 99), k[1])):
            w.writerow(["" if v is None else v for v in rows[key]])
    tmp.replace(LOG)


def run(day: date | None = None) -> list[list]:
    """Review `day`, or by default every day up to yesterday (UTC) that is
    missing or out of date. Returns the rows written."""
    if not settings.daily_review_enabled:
        return []
    rows = _load()
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    if day:
        days = [day]
    else:
        first = min((date.fromisoformat(k[0]) for k in rows), default=yesterday)
        first = max(first, yesterday - timedelta(days=RECHECK_DAYS))
        days = [first + timedelta(days=i) for i in range((yesterday - first).days + 1)]
    recorded_days = {k[0] for k in rows}
    written = []
    for d in days:
        for r in review(d):
            key = (r[0], r[1])
            if key in rows:
                if not _changed(rows[key], r):
                    continue
                what = "corrected"
            elif r[0] in recorded_days and d != yesterday:
                continue  # a profile added later: don't invent rows for days before it
            else:
                what = "added"
            rows[key] = r
            written.append(r)
            print(f"[review] {what} {r[0]} {r[1]}: {r[3]} trades, net {r[7]:+.2f}. {r[9]}")
    if written:
        _save(rows)
    sync_sheet()
    return written


def sync_sheet() -> int:
    """Bring the Google sheet in line with the CSV, so a failed upload is retried
    next time. Returns the number of rows added or corrected."""
    if not sheets.configured() or not LOG.exists():
        return 0
    with LOG.open(newline="", encoding="utf-8") as f:
        rows = [[r[c] for c in COLUMNS] for r in csv.DictReader(f)]
    try:
        n = sheets.sync_daily_results(rows)
        if n:
            print(f"[review] wrote {n} rows to Google Sheets")
        return n
    except Exception as e:
        print(f"[review] could not write to Google Sheets (will retry): {type(e).__name__} {e}")
        return 0
