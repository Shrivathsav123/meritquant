"""
MeritQuant — single source of truth for the paper ledger.

`data/trade_log.json` is the ledger. Cash is never trusted from a stored field:
it is recomputed by replaying every fill from a fixed base. A replay that
produces a non-finite number is a hard error — the trader refuses to persist
state rather than silently writing NaN (which is what happened on 6 Oct 2026).

Base: on 2026-06-18 the current trader (positions.json era) started with the
equity carried over from the June ledger (trades.json): $173,754.78.
Replay from that base reproduces the stored cash of $110,711.76 on 2026-10-05
to the cent, which validates the method.
"""

import math
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from trading.market_clock import ET, REGULAR_OPEN, is_trading_day

log = logging.getLogger("ai_trader.ledger")

STARTING_CAPITAL = 183_000.0
LEDGER_BASE_CASH = 173_754.78
LEDGER_BASE_DATE = "2026-06-18"

EXIT_TYPES = ("EXIT", "CLOSE")
POSITION_NUMERIC_FIELDS = ("shares", "entry_price", "cost_basis_total",
                           "current_price", "current_value",
                           "unrealised_pnl", "unrealised_pct")


class LedgerError(RuntimeError):
    pass


def finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def valid_price(x) -> bool:
    return finite(x) and x > 0


# ── Historical price proxy for repairs ───────────────────────────────────────
def fill_date_for(ts_iso: str):
    """Trading date whose close is the best proxy for a fill at `ts_iso` (UTC).

    In-session or after-close fills → that day's close.
    Pre-open fills → previous trading day's close.
    """
    ts = datetime.fromisoformat(ts_iso[:26])
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    t = ts.astimezone(ET)
    d = t.date()
    if not is_trading_day(d) or t.time() < REGULAR_OPEN:
        d -= timedelta(days=1)
        while not is_trading_day(d):
            d -= timedelta(days=1)
    return d


def yahoo_close_on(ticker: str, ts_iso: str) -> Optional[float]:
    """Unadjusted daily close used as fill proxy. Network call (yfinance)."""
    import yfinance as yf
    d = fill_date_for(ts_iso)
    try:
        hist = yf.Ticker(ticker).history(start=d - timedelta(days=7),
                                         end=d + timedelta(days=1),
                                         auto_adjust=False)
    except Exception as e:  # pragma: no cover - network
        log.warning(f"repair lookup {ticker} {d}: {e}")
        return None
    if hist is None or hist.empty:
        return None
    hist = hist[hist["Close"].notna() & (hist["Close"] > 0)]
    hist = hist[[idx.date() <= d for idx in hist.index]]
    if hist.empty:
        return None
    return float(hist["Close"].iloc[-1])


# ── Repair ───────────────────────────────────────────────────────────────────
def repair_trade_log(trade_log: list,
                     price_fn: Callable[[str, str], Optional[float]] = yahoo_close_on
                     ) -> tuple:
    """Fill non-finite prices/shares in the ledger in place.

    Returns (repairs, unresolved) — lists of human-readable strings.
    """
    repairs, unresolved = [], []
    open_entries = {}

    for row in trade_log:
        ticker = row.get("ticker", "")
        when = row.get("trade_date") or row.get("exit_date") or row.get("entry_date") or ""
        cost = row.get("cost_basis_total")

        if row.get("type") == "ENTER":
            if not valid_price(row.get("entry_price")):
                px = price_fn(ticker, row.get("entry_date") or when)
                if valid_price(px):
                    row["entry_price"] = px
                    row["current_price"] = px
                    row["current_value"] = cost
                    row["unrealised_pnl"] = 0.0
                    row["unrealised_pct"] = 0.0
                    row["price_repaired"] = "daily_close_proxy"
                    repairs.append(f"ENTER {ticker} {when[:16]}: entry_price ← {px:.2f}")
                else:
                    unresolved.append(f"ENTER {ticker} {when[:16]}: entry price unavailable")
            if valid_price(row.get("entry_price")) and finite(cost) and not finite(row.get("shares")):
                row["shares"] = cost / row["entry_price"]
                repairs.append(f"ENTER {ticker}: shares ← {row['shares']:.4f}")
            open_entries[ticker] = row

        elif row.get("type") in EXIT_TYPES:
            entry = open_entries.pop(ticker, None)
            touched = False
            if not finite(row.get("shares")) and entry and finite(entry.get("shares")):
                row["shares"] = entry["shares"]; touched = True
            if not valid_price(row.get("entry_price")) and entry and valid_price(entry.get("entry_price")):
                row["entry_price"] = entry["entry_price"]; touched = True
            if not valid_price(row.get("exit_price")):
                px = price_fn(ticker, row.get("exit_date") or when)
                if valid_price(px):
                    row["exit_price"] = px
                    row["price_repaired"] = "daily_close_proxy"
                    touched = True
                    repairs.append(f"EXIT {ticker} {when[:16]}: exit_price ← {px:.2f}")
                else:
                    unresolved.append(f"EXIT {ticker} {when[:16]}: exit price unavailable")
            if touched or not finite(row.get("exit_value")) or not finite(row.get("pnl_usd")):
                if finite(row.get("shares")) and valid_price(row.get("exit_price")) and finite(cost):
                    row["exit_value"] = row["exit_price"] * row["shares"]
                    row["pnl_usd"] = row["exit_value"] - cost
                    row["pnl_pct"] = row["pnl_usd"] / cost
                    if touched:
                        repairs.append(f"EXIT {ticker}: pnl ← {row['pnl_usd']:+.2f}")
    return repairs, unresolved


# ── Replay ───────────────────────────────────────────────────────────────────
def replay(trade_log: list, base_cash: float = LEDGER_BASE_CASH) -> tuple:
    """Replay every fill. Returns (cash, open_entries {ticker: ENTER row}, realised_pnl)."""
    cash, realised, open_entries = base_cash, 0.0, {}
    for i, row in enumerate(trade_log):
        t = row.get("type")
        if t == "ENTER":
            cost = row.get("cost_basis_total")
            if not finite(cost):
                raise LedgerError(f"row {i} ENTER {row.get('ticker')}: non-finite cost")
            cash -= cost
            open_entries[row["ticker"]] = row
        elif t in EXIT_TYPES:
            proceeds = row.get("exit_value")
            if not finite(proceeds):
                raise LedgerError(f"row {i} {t} {row.get('ticker')}: non-finite exit_value")
            cash += proceeds
            if finite(row.get("pnl_usd")):
                realised += row["pnl_usd"]
            open_entries.pop(row["ticker"], None)
    if not finite(cash):
        raise LedgerError("replayed cash is non-finite")
    return cash, open_entries, realised


# ── Reconcile live state against the ledger ──────────────────────────────────
def reconcile(portfolio: dict, trade_log: list) -> list:
    """Overwrite portfolio cash with the replayed value and heal position rows.

    Returns a list of issues found (empty list = clean).
    """
    issues = []
    cash, open_entries, _ = replay(trade_log)

    stored = portfolio.get("cash")
    if not finite(stored) or abs(stored - cash) > 0.01:
        issues.append(f"cash {stored} → {cash:.2f} (replayed)")
    portfolio["cash"] = cash

    held = {p["ticker"] for p in portfolio.get("positions", [])}
    ledger_open = set(open_entries)
    if held != ledger_open:
        issues.append(f"positions mismatch: state={sorted(held)} ledger={sorted(ledger_open)}")
        # The ledger wins: rebuild missing positions, drop phantom ones.
        kept = [p for p in portfolio.get("positions", []) if p["ticker"] in ledger_open]
        for tk in sorted(ledger_open - held):
            e = open_entries[tk]
            kept.append({k: e.get(k) for k in (
                "ticker", "shares", "entry_price", "cost_basis_total", "thesis_summary",
                "catalyst", "technical_setup", "risk_factors", "balance_sheet_read",
                "conviction", "tier", "entry_date")})
        portfolio["positions"] = kept

    for p in portfolio.get("positions", []):
        e = open_entries.get(p["ticker"], {})
        for f in ("shares", "entry_price", "cost_basis_total"):
            if not finite(p.get(f)) and finite(e.get(f)):
                issues.append(f"{p['ticker']}.{f} {p.get(f)} → {e[f]}")
                p[f] = e[f]
        if not valid_price(p.get("current_price")):
            p["current_price"] = p.get("entry_price")
        p["current_value"] = p["current_price"] * p["shares"]
        p["unrealised_pnl"] = p["current_value"] - p["cost_basis_total"]
        p["unrealised_pct"] = p["unrealised_pnl"] / p["cost_basis_total"]

    portfolio["total_value"] = cash + sum(p["current_value"] for p in portfolio["positions"])
    assert_finite_state(portfolio)
    return issues


def assert_finite_state(portfolio: dict):
    bad = []
    for k in ("cash", "total_value"):
        if not finite(portfolio.get(k)):
            bad.append(f"{k}={portfolio.get(k)}")
    for p in portfolio.get("positions", []):
        for f in POSITION_NUMERIC_FIELDS:
            if f in p and not finite(p[f]):
                bad.append(f"{p.get('ticker')}.{f}={p[f]}")
    if bad:
        raise LedgerError("non-finite portfolio state: " + ", ".join(bad))


def performance_summary(portfolio: dict, trade_log: list) -> dict:
    cash, _, realised = replay(trade_log)
    equity = portfolio.get("total_value", cash)
    return {
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "realised_since_base": round(realised, 2),
        "return_vs_183k_pct": round((equity / STARTING_CAPITAL - 1) * 100, 2),
    }
