"""
MeritQuant — NYSE market clock.

Every trade decision is gated on the US equity market actually being open.
GitHub Actions cron runs have been observed firing 7–17 hours late, so the
scheduler can never be trusted to say "it is market open". The code decides.

DST-correct via zoneinfo (America/New_York). Holiday calendar is hard-coded
for 2026–2027 from the NYSE published schedule — extend it each December.
"""

from datetime import datetime, date, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)

# Decision sessions (ET). One AI decision per session per day.
#   AM: 09:35–12:59   PM: 13:00–15:50 (13:00–12:50 on early-close days → none)
AM_SESSION = (time(9, 35), time(12, 59))
PM_SESSION = (time(13, 0), time(15, 50))

NYSE_HOLIDAYS = {
    # 2026
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    # 2027
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
}

NYSE_EARLY_CLOSES = {
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
}


def now_et(now_utc: Optional[datetime] = None) -> datetime:
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(ET)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in NYSE_HOLIDAYS


def close_time(d: date) -> time:
    return EARLY_CLOSE if d in NYSE_EARLY_CLOSES else REGULAR_CLOSE


def is_market_open(now_utc: Optional[datetime] = None) -> bool:
    t = now_et(now_utc)
    if not is_trading_day(t.date()):
        return False
    return REGULAR_OPEN <= t.time() < close_time(t.date())


def current_session(now_utc: Optional[datetime] = None) -> Optional[str]:
    """Return 'AM', 'PM' or None if no decision session is active."""
    t = now_et(now_utc)
    if not is_market_open(now_utc):
        return None
    tt = t.time()
    c = close_time(t.date())
    last_decision = time(c.hour - 1, 50)          # 10 min before the close
    if AM_SESSION[0] <= tt <= min(AM_SESSION[1], last_decision):
        return "AM"
    if PM_SESSION[0] <= tt <= min(PM_SESSION[1], last_decision):
        return "PM"
    return None


def session_key(now_utc: Optional[datetime] = None) -> Optional[str]:
    """e.g. '2026-12-17:AM' — used to run at most one decision per session."""
    s = current_session(now_utc)
    if s is None:
        return None
    return f"{now_et(now_utc).date().isoformat()}:{s}"


def trading_days_between(start: date, end: date) -> int:
    """Number of NYSE trading days strictly after `start` up to and including `end`."""
    if end <= start:
        return 0
    n, d = 0, start
    from datetime import timedelta
    while d < end:
        d += timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n
