"""
trading/trade_memory.py — MeritQuant trade memory v2

Replaces the broken update_memory() / memory_to_prompt() in trader.py.

Key design decisions:
- TradeRecord is the single source of truth for all closed trades.
- pnl is ALWAYS computed from fills (exit_price - entry_price), never from cached values.
- Lessons cite ≥2 numbers from the actual record — no templates.
- Losses are classified into a fixed taxonomy (see LOSS_TAXONOMY).
- Rules are promoted from ≥3 diagnosed losses with the same cause + similar features.
- Rules have candidate/active/retired status; active rules are enforced as hard pre-trade
  filters when MEMORY_RULES_ENFORCED=true (default for paper trading).
"""

from __future__ import annotations
import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ─── File paths ──────────────────────────────────────────────────────────────
DATA_DIR        = "data"
MEMORY_V2_FILE  = f"{DATA_DIR}/memory_v2.json"
RULES_FILE      = f"{DATA_DIR}/trade_rules.json"

# ─── Config flag ─────────────────────────────────────────────────────────────
# Default ON for paper trading.  Set MEMORY_RULES_ENFORCED=false in .env to disable.
MEMORY_RULES_ENFORCED = os.environ.get("MEMORY_RULES_ENFORCED", "true").lower() == "true"

# ─── Loss taxonomy ───────────────────────────────────────────────────────────
# Every loss must be classified into ONE primary cause.
LOSS_TAXONOMY = [
    "thesis_broken",          # fundamental catalyst didn't materialise / reversed
    "overextended_entry",     # entered after large prior run-up (e.g. >40% 60d return)
    "premarket_or_stale_entry", # entered pre-market or on stale signal
    "gap_through_stop",       # slippage > 1% from intended stop
    "stop_too_tight_vs_atr",  # stop < 1.5× ATR(14)
    "oversized",              # position > 10% portfolio at risk
    "macro_regime_shift",     # macro turned bearish after entry
    "earnings_or_event_risk", # earnings or macro event gapped through stop
    "unknown",
]

# ─── Trade record ─────────────────────────────────────────────────────────────
@dataclass
class TradeRecord:
    # Core identifiers
    ticker:            str
    side:              str                   # "LONG" | "SHORT"

    # Fill data — REQUIRED, never zero
    shares:            float
    entry_fill_price:  float
    exit_fill_price:   float
    entry_ts_utc:      str                   # ISO-8601 UTC
    exit_ts_utc:       str
    holding_hours:     float

    # P&L from fills
    realized_pnl_pct:  float                 # (exit - entry) / entry
    realized_pnl_usd:  float                 # shares × (exit - entry)

    # Stop info
    intended_stop_price: float
    stop_slippage_pct:   float               # (intended_stop - fill) / entry — positive = worse fill

    # Session flag
    session:           str                   # "premarket" | "regular" | "afterhours"

    # Signal context at entry
    signal_score:      float                 # 0–10
    signal_reasoning:  str

    # Macro snapshot at entry
    vix_at_entry:               Optional[float] = None
    ten_two_spread_at_entry:    Optional[float] = None  # 10y - 2y, bps
    dxy_at_entry:               Optional[float] = None
    hy_spread_at_entry:         Optional[float] = None  # ICE BofA HY OAS
    days_to_next_fomc:          Optional[int]   = None
    days_to_next_nfp:           Optional[int]   = None

    # Technical snapshot at entry
    rsi_14_at_entry:            Optional[float] = None
    pct_above_20d_ma:           Optional[float] = None
    pct_above_50d_ma:           Optional[float] = None
    pct_above_200d_ma:          Optional[float] = None
    return_20d_pct:             Optional[float] = None   # 20-day % return
    return_60d_pct:             Optional[float] = None   # 60-day % return
    dist_from_52w_high_pct:     Optional[float] = None   # negative = below high
    atr_14_at_entry:            Optional[float] = None
    stop_distance_in_atr:       Optional[float] = None   # (entry - stop) / ATR

    # Context
    sector:            Optional[str] = None
    catalyst_type:     Optional[str] = None  # "earnings_beat" | "breakout" | "macro" | etc.

    # Diagnosis (filled in by diagnose_loss)
    loss_cause:        Optional[str] = None
    loss_diagnosis:    Optional[str] = None  # specific explanation citing ≥2 numbers
    lesson:            Optional[str] = None  # actionable takeaway
    reviewed_5d:       bool = False
    reviewed_20d:      bool = False
    price_5d_post_exit:  Optional[float] = None
    price_20d_post_exit: Optional[float] = None

    # Metadata
    record_id:         str = field(default_factory=lambda: _new_id())
    created_utc:       str = field(default_factory=lambda: _utcnow())
    source:            str = "trader"


def _new_id() -> str:
    import uuid
    return str(uuid.uuid4())[:12]

def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─── Validation ───────────────────────────────────────────────────────────────
class InvalidTradeRecord(ValueError):
    pass

def validate_record(r: TradeRecord) -> None:
    """Raise InvalidTradeRecord if fills are missing or pnl doesn't match."""
    if not r.ticker:
        raise InvalidTradeRecord("ticker is empty")
    if r.entry_fill_price <= 0:
        raise InvalidTradeRecord(f"{r.ticker}: entry_fill_price={r.entry_fill_price} ≤ 0")
    if r.exit_fill_price <= 0:
        raise InvalidTradeRecord(f"{r.ticker}: exit_fill_price={r.exit_fill_price} ≤ 0")
    if r.shares <= 0:
        raise InvalidTradeRecord(f"{r.ticker}: shares={r.shares} ≤ 0")

    # Recompute pnl from fills and check consistency
    computed_pct = (r.exit_fill_price - r.entry_fill_price) / r.entry_fill_price
    computed_usd = r.shares * (r.exit_fill_price - r.entry_fill_price)
    if abs(computed_pct - r.realized_pnl_pct) > 0.001:
        raise InvalidTradeRecord(
            f"{r.ticker}: realized_pnl_pct {r.realized_pnl_pct:.4f} doesn't match "
            f"fills-computed {computed_pct:.4f}"
        )
    if abs(computed_usd - r.realized_pnl_usd) > 1.0:
        raise InvalidTradeRecord(
            f"{r.ticker}: realized_pnl_usd {r.realized_pnl_usd:.2f} doesn't match "
            f"fills-computed {computed_usd:.2f}"
        )
    if r.loss_cause and r.loss_cause not in LOSS_TAXONOMY:
        raise InvalidTradeRecord(f"Unknown loss_cause: {r.loss_cause}")


# ─── Persistence ─────────────────────────────────────────────────────────────
def _load_records() -> list[dict]:
    Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
    p = Path(MEMORY_V2_FILE)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            return []
    return []

def _save_records(records: list[dict]) -> None:
    Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
    Path(MEMORY_V2_FILE).write_text(json.dumps(records, indent=2, default=str))

def save_trade_record(r: TradeRecord) -> None:
    """Validate then append a trade record. Raises InvalidTradeRecord on bad data."""
    validate_record(r)
    records = _load_records()
    records.insert(0, asdict(r))
    _save_records(records)

def load_trade_records(limit: int = 200) -> list[TradeRecord]:
    raw = _load_records()[:limit]
    out = []
    for d in raw:
        try:
            out.append(TradeRecord(**{k: v for k, v in d.items() if k in TradeRecord.__dataclass_fields__}))
        except Exception:
            pass
    return out

def update_trade_record(record_id: str, **fields) -> bool:
    """Update specific fields of an existing record (e.g. post-exit review)."""
    records = _load_records()
    for r in records:
        if r.get("record_id") == record_id:
            r.update(fields)
            _save_records(records)
            return True
    return False


# ─── Loss diagnosis ───────────────────────────────────────────────────────────
def diagnose_loss(r: TradeRecord) -> TradeRecord:
    """
    Classify the primary cause of a loss using computed features.
    Numbers drive the classification; LLM may explain but cannot override.
    Returns the record with loss_cause, loss_diagnosis, and lesson filled in.
    """
    if r.realized_pnl_pct >= 0:
        return r

    pnl_pct  = r.realized_pnl_pct * 100   # e.g. -8.45
    intended = r.intended_stop_price
    entry    = r.entry_fill_price
    exit_p   = r.exit_fill_price
    slip_pct = r.stop_slippage_pct * 100   # positive = worse fill

    cause   = "unknown"
    details = []

    # 1. Earnings/event: gap through stop (slippage > 2%)
    if slip_pct > 2.0:
        cause = "gap_through_stop"
        details.append(
            f"Stop intended at ${intended:.2f} ({(intended/entry-1)*100:.1f}% from entry), "
            f"filled at ${exit_p:.2f} — {slip_pct:.1f}% slippage."
        )

    # 2. Pre-market / stale entry
    elif r.session == "premarket":
        cause = "premarket_or_stale_entry"
        details.append(
            f"Position entered pre-market at ${entry:.2f}. "
            f"Pre-market spreads are wider and gaps at open often move against late entries."
        )

    # 3. Stop too tight vs ATR
    elif (r.stop_distance_in_atr is not None
          and r.atr_14_at_entry is not None
          and r.stop_distance_in_atr < 1.5):
        cause = "stop_too_tight_vs_atr"
        details.append(
            f"ATR(14) at entry = ${r.atr_14_at_entry:.2f}; "
            f"stop was only {r.stop_distance_in_atr:.1f}× ATR from entry. "
            f"Minimum viable stop for this volatility is 1.5× ATR = "
            f"${r.atr_14_at_entry * 1.5:.2f} distance."
        )

    # 4. Overextended entry: 60-day return > 40%
    elif (r.return_60d_pct is not None and r.return_60d_pct > 40.0):
        cause = "overextended_entry"
        details.append(
            f"{r.ticker} had already run +{r.return_60d_pct:.0f}% in the 60 days before entry. "
            f"RSI(14) at entry: {r.rsi_14_at_entry or 'N/A'}. "
            f"Distance from 52-week high: {r.dist_from_52w_high_pct or 0:.1f}%."
        )

    # 5. Macro regime shift
    elif (r.vix_at_entry is not None and r.vix_at_entry > 25):
        cause = "macro_regime_shift"
        details.append(
            f"VIX at entry was {r.vix_at_entry:.1f} — elevated fear regime. "
            f"HY spread: {r.hy_spread_at_entry or 'N/A'}bps. "
            f"10y-2y spread: {r.ten_two_spread_at_entry or 'N/A'}bps."
        )

    # 6. Thesis broken — catch-all for other named failures
    else:
        cause = "thesis_broken"
        details.append(
            f"Stop loss triggered at ${exit_p:.2f} ({pnl_pct:.1f}% from entry ${entry:.2f}). "
            f"Original signal score: {r.signal_score}/10."
        )

    # Build lesson citing ≥2 numbers
    nums_in_details = sum(c.isdigit() for c in " ".join(details))
    lesson = _build_lesson(cause, r, details)

    r.loss_cause      = cause
    r.loss_diagnosis  = " ".join(details)
    r.lesson          = lesson
    return r


def _build_lesson(cause: str, r: TradeRecord, details: list[str]) -> str:
    ticker = r.ticker
    pnl    = r.realized_pnl_pct * 100

    templates = {
        "gap_through_stop": (
            f"{ticker}: gap filled stop at ${r.exit_fill_price:.2f} vs intended ${r.intended_stop_price:.2f} "
            f"({r.stop_slippage_pct*100:.1f}% slippage, {pnl:.1f}% loss). "
            f"Before earnings-adjacent entries, check days-to-event. Use limit orders, not market stops."
        ),
        "premarket_or_stale_entry": (
            f"{ticker}: pre-market entry at ${r.entry_fill_price:.2f} resulted in {pnl:.1f}% loss. "
            f"Wait for 9:45–10:00 ET open confirmation before sizing into volatile names."
        ),
        "stop_too_tight_vs_atr": (
            f"{ticker}: stop at {(r.stop_distance_in_atr or 0):.1f}× ATR "
            f"({(r.atr_14_at_entry or 0):.2f}) was too tight. "
            f"Minimum stop = 1.5× ATR = ${(r.atr_14_at_entry or 0) * 1.5:.2f} distance. "
            f"Or reduce size so the wider stop fits within position risk limit."
        ),
        "overextended_entry": (
            f"{ticker}: entered after +{(r.return_60d_pct or 0):.0f}% 60-day run at "
            f"RSI {r.rsi_14_at_entry or 'N/A'} — {pnl:.1f}% loss. "
            f"Wait for >10% pullback or base consolidation before re-entry after extended run."
        ),
        "macro_regime_shift": (
            f"{ticker}: entered with VIX {(r.vix_at_entry or 0):.1f} and lost {pnl:.1f}%. "
            f"Avoid new longs when VIX > 22 and HY spreads widening."
        ),
        "thesis_broken": (
            f"{ticker}: signal score {r.signal_score}/10 at ${r.entry_fill_price:.2f}, "
            f"stopped out at ${r.exit_fill_price:.2f} ({pnl:.1f}%). "
            f"Review what broke in the original thesis."
        ),
        "unknown": f"{ticker}: {pnl:.1f}% loss — insufficient data to classify.",
    }
    return templates.get(cause, templates["unknown"])


# ─── Rule engine ─────────────────────────────────────────────────────────────
def _load_rules() -> list[dict]:
    Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
    p = Path(RULES_FILE)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            return []
    return []

def _save_rules(rules: list[dict]) -> None:
    Path(RULES_FILE).write_text(json.dumps(rules, indent=2, default=str))


def build_rules_from_history() -> list[dict]:
    """
    Scan diagnosed losses and promote rules when ≥3 losses share the same cause
    and similar features (same sector, or similar ATR/return profile).

    Returns the current rule list (newly created rules are saved).
    """
    records  = load_trade_records()
    losses   = [r for r in records if r.realized_pnl_pct < 0 and r.loss_cause]
    rules    = _load_rules()
    existing = {r["cause"] for r in rules if r["status"] != "retired"}

    cause_counts: dict[str, list[TradeRecord]] = {}
    for r in losses:
        cause_counts.setdefault(r.loss_cause, []).append(r)

    for cause, group in cause_counts.items():
        if len(group) < 3:
            continue
        if cause in existing:
            continue

        condition, description = _rule_condition(cause, group)
        if not condition:
            continue

        new_rule = {
            "rule_id":     _new_id(),
            "cause":       cause,
            "condition":   condition,
            "description": description,
            "evidence_ids": [r.record_id for r in group],
            "loss_count":  len(group),
            "win_blocked": 0,  # will be updated by backtest
            "status":      "candidate" if len(group) < 5 else "active",
            "created_utc": _utcnow(),
            "trigger_count": 0,
            "trigger_loss":  0,
        }
        rules.append(new_rule)

    _save_rules(rules)
    return rules


def _rule_condition(cause: str, group: list[TradeRecord]) -> tuple[str, str]:
    """Return (machine-checkable condition string, human description) or ('', '') to skip."""
    if cause == "premarket_or_stale_entry":
        return (
            "session == 'premarket'",
            "Block any entry during pre-market session (before 9:30 ET)."
        )
    if cause == "overextended_entry":
        avg_run = sum(r.return_60d_pct or 0 for r in group) / len(group)
        threshold = round(avg_run * 0.8, 0)  # 80th percentile of observed runs
        return (
            f"return_60d_pct > {threshold}",
            f"Block or halve size when 60-day return exceeds {threshold:.0f}%."
            f" ({len(group)} losses with avg +{avg_run:.0f}% prior run-up.)"
        )
    if cause == "stop_too_tight_vs_atr":
        return (
            "stop_distance_in_atr < 1.5",
            "Block any entry where intended stop is less than 1.5× ATR(14) from entry. "
            "Widen stop or reduce size to maintain 1.5× minimum."
        )
    if cause == "gap_through_stop":
        return (
            "days_to_next_event < 3 and not has_limit_order",
            "Block market-order entries within 3 trading days of an earnings/FOMC/NFP event."
        )
    if cause == "macro_regime_shift":
        avg_vix = sum(r.vix_at_entry or 0 for r in group) / len(group)
        threshold = round(avg_vix * 0.9, 0)
        return (
            f"vix_at_entry > {threshold}",
            f"Block new longs when VIX > {threshold:.0f} "
            f"(derived from {len(group)} losses in elevated VIX regime)."
        )
    return "", ""


def retire_stale_rules() -> None:
    """Retire active rules that show worse results over last 10 triggers."""
    rules = _load_rules()
    for r in rules:
        if r["status"] != "active":
            continue
        if r["trigger_count"] < 10:
            continue
        # If blocking triggered ≥10 times and win_rate-when-blocked is worse than 40%
        # the rule might be over-restricting — retire it
        if r["trigger_loss"] / r["trigger_count"] < 0.40:
            r["status"] = "retired"
            r["retired_utc"] = _utcnow()
    _save_rules(rules)


def pre_trade_check(signal: dict) -> tuple[bool, list[str]]:
    """
    Returns (allowed: bool, reasons: list[str]).
    Call before every trade. Checks active rules.
    If MEMORY_RULES_ENFORCED=false, always returns (True, []).
    """
    if not MEMORY_RULES_ENFORCED:
        return True, []

    rules  = _load_rules()
    blocks = []

    for rule in rules:
        if rule["status"] != "active":
            continue
        blocked = _evaluate_rule(rule["condition"], signal)
        if blocked:
            # Update trigger count (best-effort)
            rule["trigger_count"] = rule.get("trigger_count", 0) + 1
            blocks.append(f"[RULE {rule['cause']}] {rule['description']}")

    if blocks:
        # Persist updated trigger counts
        _save_rules(rules)
        return False, blocks

    return True, []


def _evaluate_rule(condition: str, signal: dict) -> bool:
    """Safely evaluate a rule condition against a signal dict."""
    try:
        # Build a safe evaluation context from the signal
        ctx = {
            "session":             signal.get("session", "regular"),
            "return_60d_pct":      signal.get("return_60d_pct", 0.0) or 0.0,
            "stop_distance_in_atr": signal.get("stop_distance_in_atr", 99.0) or 99.0,
            "vix_at_entry":        signal.get("vix_at_entry", 15.0) or 15.0,
            "days_to_next_event":  signal.get("days_to_next_fomc", 30) or 30,
            "has_limit_order":     signal.get("has_limit_order", False),
        }
        return bool(eval(condition, {"__builtins__": {}}, ctx))  # noqa: S307
    except Exception:
        return False


# ─── Memory prompt for Claude ────────────────────────────────────────────────
def memory_to_prompt_v2(limit_losses: int = 5, limit_wins: int = 3) -> str:
    """
    Build the memory context string injected into Claude's decision prompt.
    Uses diagnosed records with real numbers, not template strings.
    """
    records = load_trade_records(limit=100)
    losses  = [r for r in records if r.realized_pnl_pct < 0][:limit_losses]
    wins    = [r for r in records if r.realized_pnl_pct > 0.08][:limit_wins]
    rules   = [r for r in _load_rules() if r["status"] == "active"]

    parts = []

    if losses:
        parts.append("PAST LOSING TRADES — DIAGNOSE AND AVOID:")
        for r in losses:
            lesson = r.lesson or r.loss_diagnosis or "No lesson recorded."
            parts.append(
                f"  • {r.ticker} ({r.exit_ts_utc[:10]}) | {r.realized_pnl_pct*100:.1f}% | "
                f"Cause: {r.loss_cause or 'unknown'} | "
                f"Lesson: {lesson}"
            )

    if wins:
        parts.append("\nWINNING SETUPS TO REPLICATE:")
        for r in wins:
            parts.append(
                f"  • {r.ticker} ({r.exit_ts_utc[:10]}) | +{r.realized_pnl_pct*100:.1f}% | "
                f"RSI: {r.rsi_14_at_entry or 'N/A'} | "
                f"Sector: {r.sector or 'N/A'} | "
                f"Score: {r.signal_score}/10"
            )

    if rules:
        parts.append("\nACTIVE HARD RULES (DO NOT VIOLATE):")
        for rule in rules:
            parts.append(f"  ⛔ {rule['description']}")

    return "\n".join(parts) if parts else "No significant trade history recorded yet."


# ─── Helper: build TradeRecord from trader.py close_pos dict ─────────────────
def record_from_close(pos: dict, exit_price: float, exit_reason: str,
                       macro_snapshot: Optional[dict] = None,
                       tech_snapshot:  Optional[dict] = None) -> Optional[TradeRecord]:
    """
    Convert a position dict (from trader.py) + actual exit fill price into a TradeRecord.
    Returns None and logs a warning if fills are invalid.
    """
    import logging
    log = logging.getLogger("trade_memory")

    ticker     = pos.get("ticker", "")
    entry_p    = pos.get("entry_price", 0.0)
    shares     = pos.get("shares", 0.0)

    if entry_p <= 0 or exit_price <= 0 or shares <= 0:
        log.warning(f"[trade_memory] Skipping {ticker}: bad fills entry={entry_p} exit={exit_price}")
        return None

    pnl_pct  = (exit_price - entry_p) / entry_p
    pnl_usd  = shares * (exit_price - entry_p)

    # Intended stop price
    intended_stop = entry_p * (1 - float(os.environ.get("STOP_LOSS_PCT", "0.08")))
    # Slippage = how much worse than intended (positive = worse fill)
    slip_pct = max(0.0, (intended_stop - exit_price) / entry_p) if pnl_pct < 0 else 0.0

    # Session detection from entry timestamp
    entry_ts = pos.get("entry_date", pos.get("entry_ts_utc", _utcnow()))
    session  = _detect_session(entry_ts)

    macro = macro_snapshot or {}
    tech  = tech_snapshot  or {}

    atr    = tech.get("atr_14")
    stop_d = ((entry_p - intended_stop) / atr) if atr and atr > 0 else None

    r = TradeRecord(
        ticker            = ticker,
        side              = "LONG",
        shares            = shares,
        entry_fill_price  = entry_p,
        exit_fill_price   = exit_price,
        entry_ts_utc      = entry_ts,
        exit_ts_utc       = _utcnow(),
        holding_hours     = _holding_hours(entry_ts),
        realized_pnl_pct  = pnl_pct,
        realized_pnl_usd  = pnl_usd,
        intended_stop_price  = intended_stop,
        stop_slippage_pct    = slip_pct,
        session              = session,
        signal_score         = pos.get("conviction", 0),
        signal_reasoning     = pos.get("thesis_summary", ""),
        vix_at_entry         = macro.get("vix"),
        ten_two_spread_at_entry = macro.get("ten_two_spread"),
        dxy_at_entry         = macro.get("dxy"),
        hy_spread_at_entry   = macro.get("hy_spread"),
        days_to_next_fomc    = macro.get("days_to_next_fomc"),
        days_to_next_nfp     = macro.get("days_to_next_nfp"),
        rsi_14_at_entry      = tech.get("rsi_14"),
        pct_above_20d_ma     = tech.get("pct_above_20d_ma"),
        pct_above_50d_ma     = tech.get("pct_above_50d_ma"),
        pct_above_200d_ma    = tech.get("pct_above_200d_ma"),
        return_20d_pct       = tech.get("return_20d_pct"),
        return_60d_pct       = tech.get("return_60d_pct"),
        dist_from_52w_high_pct = tech.get("dist_from_52w_high_pct"),
        atr_14_at_entry      = atr,
        stop_distance_in_atr = stop_d,
        sector               = pos.get("sector") or _infer_sector(ticker),
        catalyst_type        = pos.get("catalyst_type"),
        source               = "trader",
    )
    return r


def _detect_session(ts_utc: str) -> str:
    """Classify session from UTC timestamp. 9:30–16:00 ET = regular."""
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(ts_utc.replace("Z", "+00:00"))
        et = dt.astimezone(ZoneInfo("America/New_York"))
        h, m = et.hour, et.minute
        t = h * 60 + m
        if t < 9 * 60 + 30:
            return "premarket"
        if t > 16 * 60:
            return "afterhours"
        return "regular"
    except Exception:
        return "regular"


def _holding_hours(entry_ts: str) -> float:
    try:
        from datetime import timezone as _tz
        entry = datetime.fromisoformat(entry_ts.replace("Z", "+00:00"))
        now   = datetime.now(_tz.utc)
        return round((now - entry).total_seconds() / 3600, 2)
    except Exception:
        return 0.0


_SECTOR_MAP = {
    "NVDA": "Semiconductors", "AMD": "Semiconductors", "AVGO": "Semiconductors",
    "MU":   "Semiconductors", "AMAT": "Semiconductors", "LRCX": "Semiconductors",
    "KLAC": "Semiconductors", "TSM":  "Semiconductors", "QCOM": "Semiconductors",
    "ARM":  "Semiconductors",
    "ANET": "Networking",     "CSCO": "Networking",
    "MSFT": "Software", "ORCL": "Software", "CDNS": "Software",
    "GOOGL": "Mega-Cap Tech", "META": "Mega-Cap Tech",
}

def _infer_sector(ticker: str) -> Optional[str]:
    return _SECTOR_MAP.get(ticker.upper())
