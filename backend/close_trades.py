"""Close the bot's open trades on request. Demo accounts only.

    .venv\\Scripts\\python.exe close_trades.py              # everything the bot holds
    .venv\\Scripts\\python.exe close_trades.py EURUSD       # one or more pairs
    .venv\\Scripts\\python.exe close_trades.py --list       # just show what is open
    .venv\\Scripts\\python.exe close_trades.py --yes        # don't ask first
    .venv\\Scripts\\python.exe close_trades.py --night      # also no new trades until 06:00
    .venv\\Scripts\\python.exe close_trades.py --resume     # end the night pause early

Trades you opened yourself in MT5 are never touched. The bot keeps running and
can open new trades on its next signal, unless you use --night.
"""
from __future__ import annotations
import argparse
import sys
import time

from config import settings
from services import market_hours, mt5_client, pause, profiles


def _close(trades: list[dict]) -> int:
    """Close these trades. Returns how many could not be closed."""
    failed = 0
    for t in trades:
        try:
            res = mt5_client.close_position(t["ticket"])
        except Exception as e:  # e.g. the bot or a stop loss closed it a moment ago
            res = {"ok": False, "comment": str(e)}
        if res["ok"]:
            print(f"Closed {t['symbol']} {t['type']} at {res['price']}")
        else:
            failed += 1
            print(f"NOT closed: {t['symbol']} {t['type']}: {res['comment']}")
    return failed


RECHECK_SECS = 10


def _night_text(end) -> str:
    return (f"No new trades until {end:%a %d %b %H:%M}. After that the bot trades again by itself, "
            "as soon as the PC is awake.")


def _time(text: str) -> str:
    try:
        pause.next_local(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a time like 06:00")
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Close the bot's open trades (demo accounts only).")
    ap.add_argument("pairs", nargs="*", help="pairs to close, e.g. EURUSD GBPUSD (default: all)")
    ap.add_argument("--list", action="store_true", help="show open trades and stop")
    ap.add_argument("--yes", action="store_true", help="close without asking first")
    ap.add_argument("--night", nargs="?", const="06:00", type=_time, metavar="HH:MM",
                    help="close everything and open no new trades until this time (default 06:00)")
    ap.add_argument("--resume", action="store_true", help="end the night pause now")
    args = ap.parse_args(argv)
    if args.night and (args.pairs or args.list or args.resume):
        ap.error("--night closes everything; use it on its own or with --yes")
    if args.resume:
        pause.clear()
        print("Night pause ended. The bot can open new trades again.")
        return 0

    pairs = [p.upper().replace("/", "") for p in args.pairs if p.lower() != "all"]
    unknown = [p for p in pairs if p not in settings.fx_pairs]
    if unknown:
        print(f"Unknown pair: {', '.join(unknown)}. The bot trades {', '.join(settings.fx_pairs)}.")
        return 2
    if not mt5_client.connect():
        print("Can't connect to MT5. Open the MT5 terminal and try again.")
        return 1
    if not mt5_client.is_demo():
        print("Stopped: this isn't a demo account, so nothing was closed.")
        return 1

    names = {p.magic: p.name for p in profiles.PROFILES.values()}
    wanted = {mt5_client.symbol(p) for p in pairs}
    trades = [t for t in mt5_client.positions(bot_only=True) if not wanted or t["symbol"] in wanted]
    end, before = (pause.next_local(args.night) if args.night else None), pause.until()
    if end and not trades:
        pause.start(end)
        # the bot may have been opening a trade at this very moment
        time.sleep(RECHECK_SECS)
        trades = mt5_client.positions(bot_only=True)
        if not trades:
            print("The bot has no open trades.")
            print(_night_text(end))
            return 0
    if not trades:
        print(f"The bot has no open trades{' on ' + ', '.join(pairs) if pairs else ''}.")
        return 0

    print(f"{'Pair':<10}{'Type':<6}{'Lots':>5}  {'Profile':<14}{'Profit now':>10}")
    for t in trades:
        print(f"{t['symbol']:<10}{t['type']:<6}{t['volume']:>5.2f}  {names.get(t['magic'], '-'):<14}{t['profit']:>+10.2f}")
    print(f"{len(trades)} open, {sum(t['profit'] for t in trades):+.2f} USD in total")
    if args.list:
        return 0
    if not market_hours.is_open():
        print("The market is closed, so trades can't be closed until it reopens.")
        if end:
            pause.start(end)
            print(_night_text(end))
        return 1
    if not args.yes:
        try:
            answer = input("Close these trades now? Type yes: " if not end else
                           f"Close these trades and stop trading until {end:%H:%M}? Type yes: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            if end:
                pause.start(before) if before else pause.clear()
            print("Cancelled. Nothing was closed.")
            return 0

    if end:
        pause.start(end)  # before closing, so the bot can't replace them
    failed = _close(trades)
    print(f"{len(trades) - failed} of {len(trades)} closed.")
    if end:
        # catch a trade the bot was opening at the same moment, and retry any failures
        time.sleep(RECHECK_SECS)
        left = mt5_client.positions(bot_only=True)
        failed = _close(left) if left else 0
        print(_night_text(end))
    if failed:
        print(f"WARNING: {failed} trade(s) still open. Check them in MT5.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
