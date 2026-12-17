# MeritQuant Memory System Audit
**Date:** 2026-12-17  
**Scope:** Full data flow from signal → order → fill → exit → memory write → memory read

---

## 1. Data Flow Map

```
SIGNAL (main.py scanner)
   │
   ▼
trader.execute()
   ├─ build_prompt()
   │    └─ memory_to_prompt()  ◄── reads data/memory.json  [INJECT STEP]
   │
   ├─ open_pos() on BUY decision
   │    └─ appends to portfolio["positions"] with entry_price
   │
   └─ Every scan cycle:
        ├─ update_prices()     → sets pos["current_price"], pos["unrealised_pct"]
        └─ run_sl_tp()
              ├─ triggers when unrealised_pct <= -0.08  or  >= 0.20
              ├─ close_pos(pos, reason)   [BUG #1]
              │    └─ creates trade dict with ACTUAL fill data
              │         exit_price = pos.get("current_price", pos["entry_price"])
              │                                                 ↑ BUG: fallback when None
              ├─ update_memory(trade_dict, memory)   [BUG #2]
              │    └─ lesson = trade.get("lesson", "Verify thesis confirmation...")
              │                                        ↑ BUG: hardcoded template always fires
              └─ save_memory() → data/memory.json
```

---

## 2. All Memory Files — What They Are

| File | Writer | Reader | Status |
|---|---|---|---|
| `data/memory.json` | `trader.py` → `update_memory()` | `trader.py` → `memory_to_prompt()` → Claude prompt | **ACTIVE but corrupt** |
| `data/trade_memory.json` | Old dead code (prev version of memory.py) | **Nobody** | **ORPHAN** — never read |
| `data/ai_memory.json` | `trading/memory.py` → `record_lesson()` | `trading/memory.py` → `get_memory_context()` | **DEAD MODULE** — neither function called from main flow |
| `data/trades.json` | `portfolio.py` → `save_trades()` | Excel/PDF reporters only | **CORRECT FILLS** but never fed to memory |
| `data/trade_log.json` | `trader.py` → trade log append | PDF/Excel reporters | Complete log, correct fills |

---

## 3. Root Cause Bugs

### Bug #1 — Zero prices in exit record (`trader.py:565`)

```python
# close_pos() line 565
exit_price = pos.get("current_price", pos["entry_price"])  # fallback = entry_price
pnl_usd    = pos.get("unrealised_pnl", 0)                 # 0 if price not updated
pnl_pct    = pos.get("unrealised_pct", 0)                 # 0 if price not updated
```

**When this fires:** If `update_prices()` hasn't refreshed the position before `run_sl_tp()` on that cycle (e.g., price fetch timeout, restart), `current_price` is absent or stale, pnl values are 0. The exit record then shows entry_price as exit_price, pnl=0.

**Fix:** Compute pnl from fills directly — never use cached unrealised values:
```python
exit_price = pos.get("current_price", pos["entry_price"])
pnl_usd    = (exit_price - pos["entry_price"]) * pos["shares"]
pnl_pct    = (exit_price - pos["entry_price"]) / pos["entry_price"]
```

---

### Bug #2 — Template lesson always fires (`trader.py:484`)

```python
# update_memory() line 484
"lesson": trade.get("lesson", "Verify thesis confirmation before full sizing.")
```

**Why:** No code anywhere sets `trade["lesson"]` before `update_memory()` is called. The `close_pos()` dict (line 559–577) has no "lesson" key. So the default string fires 100% of the time.

**All 2 entries in `data/memory.json`:**
```
AVGO: "Verify thesis confirmation before full sizing."
AMAT: "Verify thesis confirmation before full sizing."
```

**Fix:** Generate a real lesson from the trade's actual numbers (pnl%, holding period, RSI, sector, macro at entry).

---

### Bug #3 — Dead memory module (`trading/memory.py`)

`memory.py` has *better* logic than `trader.py`'s `update_memory()`:
- Keyword extraction: Fed, earnings, NFP
- Sector win/loss tracking
- Banned setup detection

But `record_lesson()` and `get_memory_context()` are **never called** from `trader.py` or `main.py`. The module is completely disconnected from the trading loop.

---

### Bug #4 — `trade_memory.json` is an orphan

This file has the `{"lessons": [...]}` schema matching an **old version** of `memory.py` that used `"data/trade_memory.json"` as its filename. No current Python file reads or writes it. Its data (MU, ANET, AMAT, LRCX, CDNS all showing `entry:0, exit:0, pnl_pct:-7.0`) represents the *intended stop %* hardcoded by the old code, not actual fills.

**Current code uses `data/memory.json`** (different schema: `{"losing_trades": [...]}`) written by `trader.py`.

---

### Bug #5 — `portfolio.py` fills never reach memory

`portfolio.py` has its own `execute_sell()` → `save_trades()` path that writes correct fills to `data/trades.json`. These fills ARE correct. But `trader.py`'s `run_sl_tp()` has its **own independent stop-loss system** and writes to `data/memory.json` via `update_memory()`. The two systems run in parallel with no data bridge.

---

## 4. What Claude Actually Sees

Via `memory_to_prompt()` injected into the prompt, Claude sees:

```
PAST LOSING TRADES — DO NOT REPEAT:
  • AVGO (2026-06-26) | -9.9% | Why: STOP LOSS at -9.9% | Lesson: Verify thesis confirmation before full sizing.
  • AMAT (2026-07-02) | -8.9% | Why: STOP LOSS at -8.9% | Lesson: Verify thesis confirmation before full sizing.
```

**What's missing:**
- Entry and exit fill prices
- Entry and exit timestamps
- Holding period
- Signal score and full reasoning at entry
- Macro snapshot at entry (VIX, 10y-2y spread, DXY)
- Technical snapshot (RSI, % above MAs, ATR, 52w-high distance)
- Root cause diagnosis (was it overextended entry? pre-market gap? stop too tight?)
- Any actionable rule (block same setup, require pullback, size in ATR units)

**Result:** The AI is told "don't repeat this" but given no information about *what made it wrong* or *how to detect it next time*.

---

## 5. MU June 4 Trade — What Actually Happened

From `data/trades.json`:
- **BUY:** 16 shares @ $1,079.57, June 4 12:00:58 UTC, signal score 5/10
- **SELL:** @ $988.34, June 4 13:56:26 UTC = **-8.45% in 1h56m**

**Real diagnosis:**
- Entry was pre-market (12:00 UTC = 8:00am ET, before 9:30am open)
- MU had run ~88% in prior months — was at 52-week high at entry
- Signal score was only 5/10 — below conviction threshold
- Gap through stop: intended -7%, actual fill -8.45% (1.45% of slippage)
- ATR at entry ~$42 → stop distance was only ~2.2 ATR (too tight for volatile semi at highs)

**What memory says:** `entry:0, exit:0, pnl_pct:-7.0, lesson:"LOSS on MU..."` — zero prices, wrong pnl%, no actual diagnosis.

---

## 6. The 8 Semis Losses

AVGO, AMAT, LRCX, TSM, QCOM, AMD, ARM, KLAC — all stopped out -8% to -14%.

**What memory says for each:** "Verify thesis confirmation before full sizing."  
**Root causes (never captured):**
- Multiple entries at 52-week highs after >60% 60-day runs (overextended_entry)
- Pre-market or after-hours entries with worse fill prices
- Stop too tight vs ATR for high-volatility semis in a gap-prone regime
- Same sector concentration — correlated exits when semis sector turned

---

## 7. Planned Fixes (Steps 2–6)

| Step | What | Key Change |
|---|---|---|
| 2 | Fix trade record | `close_pos()` computes pnl from fills; `update_memory()` stores rich record |
| 3 | Real diagnosis | Classify loss cause from taxonomy, generate lesson citing ≥2 numbers |
| 4 | Rule engine | Aggregate ≥3 same-cause losses → active rule → hard pre-trade filter |
| 5 | Backfill | Rebuild records for all historical losses from `data/trades.json` |
| 6 | Tests + replay | Unit tests, MU replay, 8-semis filter cost analysis |

**Config flag:** `MEMORY_RULES_ENFORCED` in `.env` / `config.py`, default on for paper trading.

---

*Existing memory files backed up to `memory_backup/20261217_042844/` before any changes.*
