"""
scripts/backfill_memory.py — Rebuild TradeRecord store from data/trades.json

Pairs BUY and SELL records to construct complete TradeRecords with real fills.
Skips records that fail validation. Never deletes or overwrites existing files.

Usage:
    python scripts/backfill_memory.py [--dry-run]
"""
from __future__ import annotations
import json
import sys
import os
import logging
from datetime import datetime, timezone
from pathlib import Path

# Allow running from project root
sys.path.insert(0, str(Path(__file__).parent.parent))
os.chdir(Path(__file__).parent.parent)

from trading.trade_memory import (
    TradeRecord, validate_record, diagnose_loss,
    save_trade_record, _load_records, _detect_session, _infer_sector, _utcnow
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("backfill")

TRADES_FILE = "data/trades.json"


def load_trades() -> list[dict]:
    p = Path(TRADES_FILE)
    if not p.exists():
        log.error(f"{TRADES_FILE} not found")
        return []
    return json.loads(p.read_text())


def pair_trades(raw: list[dict]) -> list[tuple[dict, dict]]:
    """Match BUY → SELL pairs by ticker, in chronological order."""
    buys:  dict[str, list[dict]] = {}
    pairs: list[tuple[dict, dict]] = []

    for trade in reversed(raw):  # oldest-first
        t = trade.get("type", trade.get("action", "")).upper()
        ticker = (trade.get("ticker") or "").upper()
        if t in ("BUY", "ENTER"):
            buys.setdefault(ticker, []).append(trade)
        elif t in ("SELL", "CLOSE", "EXIT"):
            if buys.get(ticker):
                buy = buys[ticker].pop(0)
                pairs.append((buy, trade))
            else:
                log.debug(f"SELL {ticker} without matching BUY — skipping")

    return pairs


def build_record(buy: dict, sell: dict) -> TradeRecord | None:
    ticker    = (buy.get("ticker") or sell.get("ticker", "")).upper()
    entry_p   = float(buy.get("price", buy.get("entry_price", 0)))
    exit_p    = float(sell.get("price", sell.get("sell_price", sell.get("exit_price", 0))))
    shares    = float(buy.get("shares", sell.get("shares", 0)))

    if entry_p <= 0 or exit_p <= 0 or shares <= 0:
        log.warning(f"Skip {ticker}: bad fills entry={entry_p} exit={exit_p} shares={shares}")
        return None

    pnl_pct  = (exit_p - entry_p) / entry_p
    pnl_usd  = shares * (exit_p - entry_p)
    stop_pct = 0.08
    intended = entry_p * (1 - stop_pct)
    slip_pct = max(0.0, (intended - exit_p) / entry_p) if pnl_pct < 0 else 0.0

    entry_ts = buy.get("date", buy.get("entry_date", buy.get("trade_date", _utcnow())))
    exit_ts  = sell.get("date", sell.get("exit_date", sell.get("trade_date", _utcnow())))

    # Holding hours
    try:
        e_dt = datetime.fromisoformat(entry_ts.replace("Z", "+00:00"))
        x_dt = datetime.fromisoformat(exit_ts.replace("Z", "+00:00"))
        holding_h = round((x_dt - e_dt).total_seconds() / 3600, 2)
    except Exception:
        holding_h = 0.0

    return TradeRecord(
        ticker            = ticker,
        side              = "LONG",
        shares            = shares,
        entry_fill_price  = entry_p,
        exit_fill_price   = exit_p,
        entry_ts_utc      = entry_ts,
        exit_ts_utc       = exit_ts,
        holding_hours     = holding_h,
        realized_pnl_pct  = round(pnl_pct, 6),
        realized_pnl_usd  = round(pnl_usd, 2),
        intended_stop_price = intended,
        stop_slippage_pct   = round(slip_pct, 6),
        session             = _detect_session(entry_ts),
        signal_score        = float(buy.get("score", buy.get("conviction", 0)) or 0),
        signal_reasoning    = (buy.get("reasoning") or buy.get("thesis_summary") or "")[:500],
        sector              = buy.get("sector") or _infer_sector(ticker),
        catalyst_type       = buy.get("catalyst_type"),
        source              = "backfill",
    )


def main(dry_run: bool = False):
    existing = {r.get("record_id") for r in _load_records()}
    raw      = load_trades()
    pairs    = pair_trades(raw)
    log.info(f"Found {len(raw)} trade events → {len(pairs)} BUY/SELL pairs")

    saved = skipped = invalid = 0
    for buy, sell in pairs:
        r = build_record(buy, sell)
        if r is None:
            invalid += 1
            continue

        # Diagnose losses
        if r.realized_pnl_pct < 0:
            r = diagnose_loss(r)

        try:
            validate_record(r)
        except Exception as e:
            log.warning(f"Validation failed {r.ticker}: {e}")
            invalid += 1
            continue

        if r.record_id in existing:
            skipped += 1
            continue

        if dry_run:
            log.info(f"[dry-run] Would save: {r.ticker} entry={r.entry_fill_price} "
                     f"exit={r.exit_fill_price} pnl={r.realized_pnl_pct*100:.2f}% "
                     f"cause={r.loss_cause}")
            saved += 1
        else:
            try:
                save_trade_record(r)
                log.info(f"Saved {r.ticker} {r.realized_pnl_pct*100:+.2f}% cause={r.loss_cause}")
                saved += 1
            except Exception as e:
                log.error(f"Save failed {r.ticker}: {e}")
                invalid += 1

    log.info(f"Done: saved={saved} skipped={skipped} invalid={invalid}")


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    main(dry_run=dry)
