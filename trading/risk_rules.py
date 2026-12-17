"""
MeritQuant — hard portfolio rules enforced in code, not in the prompt.

Live evidence (Jun–Oct 2026, 113 closed trades):
  • 57% of holds were < 1 day on a "swing" mandate
  • 65 of 119 entries re-bought a ticker within 3 days of exiting it
  • 98 of 113 exits cited the same TNX > 4.5% prompt rule
  • Top entries: LRCX 15, GOOGL 14, AMAT 14, AVGO 11, MU 10 — one correlated bet

These rules remove that churn and concentration. Mechanical stops
(SL / TP / trailing / RISK-OFF) are NOT affected — they still fire any time.
"""

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from trading.market_clock import now_et, trading_days_between

MIN_HOLD_TRADING_DAYS = 3        # AI discretionary exits blocked before this…
HARD_EXIT_OVERRIDE_PCT = -0.05   # …unless the position is already down ≥5%
REENTRY_COOLDOWN_TRADING_DAYS = 5
MAX_PER_SECTOR = 3

HEDGE_TICKERS = {"VXX", "GLD", "TLT", "SH", "UVXY", "SQQQ", "SPXS", "PSQ", "TAIL"}

_BUCKETS = [  # first keyword match wins
    ("semi", "Semiconductors"), ("storage", "Semiconductors"),
    ("big tech", "Big Tech"), ("energy", "Energy"), ("oil", "Energy"),
    ("defence", "Defence"), ("health", "Healthcare"), ("biotech", "Healthcare"),
    ("financ", "Financials"), ("bank", "Financials"), ("consumer", "Consumer"),
    ("industr", "Industrials"), ("material", "Materials"), ("real estate", "Real Estate"),
    ("telecom", "Telecom & Media"), ("crypto", "Crypto"), ("bond", "Rates"),
    ("broad", "Broad Market"), ("international", "International"),
    ("leveraged", "Leveraged"), ("ev ", "EV & Clean Energy"),
]

_SECTOR_MAP: Optional[dict] = None


def _bucket(label: str) -> str:
    l = label.lower() + " "
    for key, bucket in _BUCKETS:
        if key in l:
            return bucket
    return label.strip()


def sector_map() -> dict:
    """Ticker → sector bucket, parsed from the section comments in universe.py."""
    global _SECTOR_MAP
    if _SECTOR_MAP is not None:
        return _SECTOR_MAP
    path = Path(__file__).resolve().parent.parent / "universe.py"
    out, in_block, label = {}, False, "Unclassified"
    for line in path.read_text().splitlines():
        s = line.strip()
        if re.match(r"^(US_STOCKS|SECTOR_ETFS)\s*=\s*\{", s):
            in_block, label = True, "Unclassified"
            continue
        if in_block and s == "}":
            in_block = False
            continue
        if not in_block:
            continue
        if s.startswith("#"):
            label = _bucket(s.lstrip("# "))
            continue
        m = re.match(r'^"([A-Z0-9.\-^=]+)"\s*:', s)
        if m:
            out.setdefault(m.group(1), label)
    _SECTOR_MAP = out
    return out


def sector_of(ticker: str) -> str:
    return sector_map().get(ticker.upper(), "Unclassified")


def _parse(ts: str) -> datetime:
    d = datetime.fromisoformat(ts[:26])
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def held_trading_days(pos: dict, now_utc: Optional[datetime] = None) -> int:
    try:
        entry = now_et(_parse(pos["entry_date"])).date()
    except Exception:
        return 999  # unknown entry date → don't block the exit
    return trading_days_between(entry, now_et(now_utc).date())


def exit_allowed(pos: dict, now_utc: Optional[datetime] = None) -> tuple:
    """Gate for AI discretionary EXIT decisions."""
    days = held_trading_days(pos, now_utc)
    if days >= MIN_HOLD_TRADING_DAYS:
        return True, ""
    pnl = pos.get("unrealised_pct", 0) or 0
    if pnl <= HARD_EXIT_OVERRIDE_PCT:
        return True, f"min-hold override (P&L {pnl*100:.1f}%)"
    return False, (f"min hold {MIN_HOLD_TRADING_DAYS} trading days — held {days}, "
                   f"P&L {pnl*100:+.1f}%")


def entry_allowed(ticker: str, portfolio: dict, trade_log: list,
                  now_utc: Optional[datetime] = None) -> tuple:
    """Gate for AI ENTER decisions: re-entry cooldown + sector cap."""
    ticker = ticker.upper()
    today = now_et(now_utc).date()

    for row in reversed(trade_log):
        if row.get("ticker") == ticker and row.get("type") in ("EXIT", "CLOSE"):
            try:
                exit_day = now_et(_parse(row.get("exit_date") or row["trade_date"])).date()
            except Exception:
                break
            gap = trading_days_between(exit_day, today)
            if gap < REENTRY_COOLDOWN_TRADING_DAYS:
                return False, (f"re-entry cooldown — exited {gap} trading day(s) ago, "
                               f"need {REENTRY_COOLDOWN_TRADING_DAYS}")
            break

    if ticker in HEDGE_TICKERS:
        return True, ""
    sector = sector_of(ticker)
    n = sum(1 for p in portfolio.get("positions", [])
            if p["ticker"] not in HEDGE_TICKERS and sector_of(p["ticker"]) == sector)
    if n >= MAX_PER_SECTOR:
        return False, f"sector cap — already {n} positions in {sector}"
    return True, ""


def prompt_block(portfolio: dict, trade_log: list, now_utc: Optional[datetime] = None) -> str:
    """Tell the model the hard constraints so it doesn't waste actions on blocked trades."""
    lines = [
        "HARD RULES ENFORCED IN CODE (actions that break them are rejected):",
        f"• Minimum hold: {MIN_HOLD_TRADING_DAYS} trading days before a discretionary EXIT, "
        f"unless the position is down ≥{abs(HARD_EXIT_OVERRIDE_PCT)*100:.0f}%. "
        "Stops/targets still fire automatically.",
        f"• Re-entry cooldown: no ENTER in a ticker exited within {REENTRY_COOLDOWN_TRADING_DAYS} trading days.",
        f"• Sector cap: max {MAX_PER_SECTOR} open positions per sector (hedges exempt).",
        "• Macro regime rules (TNX/DXY/VIX) govern NEW entries. They are not, on their own, "
        "a reason to exit a position inside its minimum hold.",
    ]
    locked = [f"{p['ticker']} ({held_trading_days(p, now_utc)}d)"
              for p in portfolio.get("positions", []) if not exit_allowed(p, now_utc)[0]]
    if locked:
        lines.append("• Positions inside min hold (EXIT will be rejected): " + ", ".join(locked))
    counts = {}
    for p in portfolio.get("positions", []):
        if p["ticker"] not in HEDGE_TICKERS:
            s = sector_of(p["ticker"])
            counts[s] = counts.get(s, 0) + 1
    full = [s for s, n in counts.items() if n >= MAX_PER_SECTOR]
    if full:
        lines.append("• Sectors at cap (no new entries): " + ", ".join(full))
    cooling = []
    today = now_et(now_utc).date()
    seen = set()
    for row in reversed(trade_log):
        tk = row.get("ticker")
        if row.get("type") in ("EXIT", "CLOSE") and tk not in seen:
            seen.add(tk)
            try:
                d = now_et(_parse(row.get("exit_date") or row["trade_date"])).date()
            except Exception:
                continue
            if trading_days_between(d, today) < REENTRY_COOLDOWN_TRADING_DAYS:
                cooling.append(tk)
        if len(seen) > 40:
            break
    if cooling:
        lines.append("• In re-entry cooldown (ENTER will be rejected): " + ", ".join(sorted(cooling)))
    return "\n".join(lines)
