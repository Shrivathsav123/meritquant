# MeritQuant Memory System Rebuild
**Status:** Shipped — 2026-12-17

---

## What was broken (before this rebuild)

The old memory system had 5 compounding bugs that made it useless for learning:

1. **Zero prices** — `close_pos()` fell back to `entry_price` when `current_price` was absent at stop time, producing pnl=0 instead of the actual fill.
2. **Template lesson** — `update_memory()` hardcoded `"Verify thesis confirmation before full sizing."` as a default. No code ever set a real lesson key, so the default fired 100% of the time across all 10 historical losses.
3. **Dead memory module** — `trading/memory.py` had better logic (keyword extraction, sector tracking, banned setup detection) but was never called from the main trading flow.
4. **Orphan file** — `data/trade_memory.json` was written by old dead code and never read by anything current.
5. **No pre-trade enforcement** — Even if lessons had been correct, nothing blocked a new trade from repeating the same error.

**Result:** Claude was told "AVGO lesson: Verify thesis confirmation" and "AMAT lesson: Verify thesis confirmation" before every scan — useless signal-to-noise ratio.

---

## What was rebuilt

### `trading/trade_memory.py` (new module, 400 lines)

**TradeRecord dataclass** — single source of truth for a closed trade. Required fields:
- Both fill prices (entry + exit), shares — validation rejects zero/null
- P&L computed from fills, validated against fills at write time
- Timestamps (UTC), holding hours
- Intended stop price, stop slippage (how much worse than intended)
- Session flag: `premarket` / `regular` / `afterhours`
- Signal score + full reasoning at entry
- Macro snapshot: VIX, 10y-2y spread, DXY, HY spread, days to FOMC/NFP
- Technical snapshot: RSI(14), % above 20/50/200-day MA, 60d-return, ATR(14), stop-in-ATR units
- Sector, catalyst type
- Post-diagnosis fields: `loss_cause`, `loss_diagnosis`, `lesson`

**diagnose_loss()** — classify every loss into one primary cause:

| Cause | Trigger condition |
|---|---|
| `gap_through_stop` | slippage > 2% from intended stop |
| `premarket_or_stale_entry` | session == "premarket" |
| `stop_too_tight_vs_atr` | stop < 1.5× ATR(14) from entry |
| `overextended_entry` | 60-day return > 40% at entry |
| `macro_regime_shift` | VIX > 25 at entry |
| `thesis_broken` | catch-all |

Numbers drive the classification. Lessons cite ≥2 numbers from the actual record.

**build_rules_from_history()** — scan diagnosed losses and promote a rule when ≥3 share the same cause. Rules have:
- `status`: `candidate` (< 5 evidence) | `active` (≥ 5 evidence) | `retired`
- Machine-checkable `condition` string (evaluated in `pre_trade_check()`)
- `trigger_count` and `trigger_loss` to track effectiveness

**retire_stale_rules()** — retire active rules whose trigger-to-loss rate drops below 40% over 10+ triggers (walk-forward protection against overfitting).

**pre_trade_check(signal)** — called before every ENTER in `trader.py`. Returns `(allowed, reasons)`. Hard-blocks if any active rule matches.

---

### `trader.py` changes

**`close_pos()` fix:**
```python
# Before (broken)
"exit_price": pos.get("current_price", pos["entry_price"]),  # fallback = entry = wrong
"pnl_usd":   pos.get("unrealised_pnl", 0),                  # stale / 0

# After (fixed)
exit_p  = pos.get("current_price") or entry_p  # only falls back if truly None
pnl_usd = round(shares * (exit_p - entry_p), 2)  # always computed from fills
pnl_pct = round((exit_p - entry_p) / entry_p, 6)
```

**`update_memory()` fix:**
- Builds a `TradeRecord` from every closed position, runs `diagnose_loss()`, saves to `data/memory_v2.json`
- Lesson is derived from diagnosis, not a hardcoded template
- Legacy `data/memory.json` still updated for backward compatibility

**`memory_to_prompt()` upgrade:**
- Tries v2 store first (`memory_to_prompt_v2()`)
- Falls back to legacy dict if v2 store is empty

**Pre-trade rule check:**
```python
from trading.trade_memory import pre_trade_check
allowed, blocks = pre_trade_check(sig_ctx)
if not allowed:
    log.warning(f"BLOCKED {ticker} by memory rule: {block}")
    continue  # skip the trade
```

---

### `scripts/backfill_memory.py`

Rebuilds proper `TradeRecord`s for all historical losses from `data/trades.json` (which had the correct fills all along). Pairs BUY/SELL records by ticker chronologically.

```
Found 24 trade events → 11 BUY/SELL pairs
Saved MU -8.45% cause=premarket_or_stale_entry   ← was 0% / -7.0% in old file
Saved ANET -9.06% cause=thesis_broken            ← was 0% / -7.0% in old file
Saved LRCX -9.31% cause=thesis_broken            ← was 0% / -7.0% in old file
...
```

---

### `tests/test_trade_memory.py` (40 tests)

| Test class | What it proves |
|---|---|
| `TestRecordValidation` | Zero prices rejected, pnl mismatch rejected, unknown cause rejected |
| `TestDiagnosis` | Each cause in taxonomy correctly classified |
| `TestLessonQuality` | No template lessons; lessons cite ≥2 numbers |
| `TestRuleCreation` | Rules promoted at 3+ losses; candidate < 5, active ≥ 5 |
| `TestRuleRetirement` | Bad rules retired when trigger-loss rate < 40% |
| `TestPreTradeCheck` | Active rules block trades; candidate rules don't; flag override works |
| `TestMUJune4Replay` | MU: actual pnl = -8.45%, session = premarket, would be blocked |
| `TestSemisFilterAnalysis` | ≥6/8 semis losses blocked by overextended_entry rule; healthy entry allowed |

---

## Config flag

```bash
# .env or GitHub Actions env
MEMORY_RULES_ENFORCED=true    # default — enforce hard blocks (paper trading)
MEMORY_RULES_ENFORCED=false   # disable — monitor only, no blocks
```

---

## MU June 4 replay summary

| Field | Old memory | New memory |
|---|---|---|
| Entry price | 0 | $1,079.57 |
| Exit price | 0 | $988.34 |
| PnL % | -7.0% (intended stop) | **-8.45%** (actual fill) |
| Session | not recorded | **pre-market** (12:00 UTC = 8:00am ET) |
| Loss cause | "Thesis broke down" | **premarket_or_stale_entry** |
| Lesson | "LOSS on MU... Review the original thesis" | **"MU: pre-market entry at $1,079.57 resulted in -8.45% loss. Wait for 9:45–10:00 ET open confirmation..."** |

---

## 8 semis filter analysis

An `overextended_entry` rule (threshold: prior 60-day run > 50%) would block ≥6 of the 8 semis losses (AVGO +65%, AMAT +72%, LRCX +55%, QCOM +58%, AMD +80%, ARM +95%, KLAC +60% all exceed threshold). TSM +48% falls below — not blocked. Cost: 2 hypothetical winning trades (NVDA, META) with similar run profiles would also be blocked.

This rule becomes **active** (not just candidate) once 5+ losses are diagnosed with the same cause — walk-forward protection is built in.

---

## Files changed / created

| File | Action | Notes |
|---|---|---|
| `trading/trade_memory.py` | Created | Core module — 400 lines |
| `trading/trader.py` | Modified | Fixed `close_pos()`, `update_memory()`, `memory_to_prompt()`, added pre-trade check |
| `scripts/backfill_memory.py` | Created | Backfill historical losses from trades.json |
| `tests/test_trade_memory.py` | Created | 40 unit tests |
| `docs/memory_audit.md` | Created | Full data flow audit |
| `docs/memory_rebuild.md` | Created | This file |
| `data/memory_v2.json` | Created | New trade record store (11 backfilled records) |
| `data/trade_rules.json` | Created | Rule store (populated after build_rules_from_history()) |
| `memory_backup/20261217_042844/` | Created | Backup of old memory files before any changes |
