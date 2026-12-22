"""Close the bot's open trades on request. Demo accounts only.

    .venv\\Scripts\\python.exe close_trades.py              # everything the bot holds
    .venv\\Scripts\\python.exe close_trades.py EURUSD       # one or more pairs
    .venv\\Scripts\\python.exe close_trades.py --list       # just show what is open
    .venv\\Scripts\\python.exe close_trades.py --yes        # don't ask first

Trades you opened yourself in MT5 are never touched. The bot keeps running and
can open new trades on its next signal.
"""
from __future__ import annotations
import argparse
import sys

from config import settings
from services import market_hours, mt5_client, profiles


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Close the bot's open trades (demo accounts only).")
    ap.add_argument("pairs", nargs="*", help="pairs to close, e.g. EURUSD GBPUSD (default: all)")
    ap.add_argument("--list", action="store_true", help="show open trades and stop")
    ap.add_argument("--yes", action="store_true", help="close without asking first")
    args = ap.parse_args(argv)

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
        return 1
    if not args.yes:
        try:
            answer = input("Close these trades now? Type yes: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled. Nothing was closed.")
            return 0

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
    print(f"{len(trades) - failed} of {len(trades)} closed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
