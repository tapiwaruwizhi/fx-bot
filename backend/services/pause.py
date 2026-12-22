"""Overnight pause: no new trades until a set time (`scripts\\sell.ps1 --night`).

The end time is kept in data/pause.json, so it survives restarts and sleep. If
the PC is asleep when the pause ends, the bot simply trades again on waking.
"""
from __future__ import annotations
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple

from services import market_hours

FILE = Path(__file__).resolve().parent.parent / "data" / "pause.json"


def next_local(hhmm: str, now: Optional[datetime] = None) -> datetime:
    """The next time this computer's clock shows HH:MM."""
    t = datetime.strptime(hhmm, "%H:%M")
    local = (now or datetime.now(timezone.utc)).astimezone()
    end = local.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    return end if end > local else end + timedelta(days=1)


def start(until: datetime) -> None:
    FILE.parent.mkdir(exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"until": until.astimezone(timezone.utc).isoformat()}))
    tmp.replace(FILE)


def clear() -> None:
    FILE.unlink(missing_ok=True)


def until(now: Optional[datetime] = None) -> Optional[datetime]:
    """When the pause ends, or None if trading isn't paused."""
    try:
        end = datetime.fromisoformat(json.loads(FILE.read_text())["until"])
        return end if (now or datetime.now(timezone.utc)) < end else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"[pause] ignoring unreadable {FILE.name}: {e}")
        return None


def trading_window() -> Tuple[bool, str]:
    """market_hours.trading_window, plus the pause."""
    end = until()
    if end:
        return False, f"paused for the night until {end.astimezone():%a %d %b %H:%M}"
    return market_hours.trading_window()
