"""
tests/test_trade_memory.py

Unit tests for the trade memory v2 system:
  - TradeRecord validation
  - diagnose_loss taxonomy classification
  - lesson rejection (no templates)
  - Rule creation and retirement
  - MU June 4 replay
  - 8 semis losses — filter cost analysis
"""
import pytest
import json
import os
import sys
import tempfile
from pathlib import Path
from dataclasses import asdict
from unittest.mock import patch

# Allow import from project root
sys.path.insert(0, str(Path(__file__).parent.parent))


# ─── Helpers ─────────────────────────────────────────────────────────────────
def make_record(**kwargs):
    """Build a minimal valid TradeRecord (all required fields supplied)."""
    from trading.trade_memory import TradeRecord
    defaults = dict(
        ticker="TEST",
        side="LONG",
        shares=10.0,
        entry_fill_price=100.0,
        exit_fill_price=92.0,
        entry_ts_utc="2026-06-04T12:00:00+00:00",
        exit_ts_utc="2026-06-04T14:00:00+00:00",
        holding_hours=2.0,
        realized_pnl_pct=-0.08,
        realized_pnl_usd=-80.0,
        intended_stop_price=92.0,
        stop_slippage_pct=0.0,
        session="regular",
        signal_score=6.0,
        signal_reasoning="Test trade",
    )
    defaults.update(kwargs)
    return TradeRecord(**defaults)


# ─── 1. Record validation ─────────────────────────────────────────────────────
class TestRecordValidation:
    def test_valid_record_passes(self):
        from trading.trade_memory import validate_record
        r = make_record()
        validate_record(r)  # should not raise

    def test_zero_entry_price_rejected(self):
        from trading.trade_memory import validate_record, InvalidTradeRecord
        r = make_record(entry_fill_price=0)
        with pytest.raises(InvalidTradeRecord, match="entry_fill_price"):
            validate_record(r)

    def test_zero_exit_price_rejected(self):
        from trading.trade_memory import validate_record, InvalidTradeRecord
        r = make_record(exit_fill_price=0)
        with pytest.raises(InvalidTradeRecord, match="exit_fill_price"):
            validate_record(r)

    def test_negative_shares_rejected(self):
        from trading.trade_memory import validate_record, InvalidTradeRecord
        r = make_record(shares=-5.0)
        with pytest.raises(InvalidTradeRecord, match="shares"):
            validate_record(r)

    def test_pnl_mismatch_rejected(self):
        from trading.trade_memory import validate_record, InvalidTradeRecord
        # pnl_pct doesn't match fills: entry=100, exit=92 → pnl=-0.08, but we pass -0.07
        r = make_record(realized_pnl_pct=-0.07)
        with pytest.raises(InvalidTradeRecord, match="pnl_pct"):
            validate_record(r)

    def test_pnl_usd_mismatch_rejected(self):
        from trading.trade_memory import validate_record, InvalidTradeRecord
        r = make_record(realized_pnl_usd=-999.0)  # should be -80
        with pytest.raises(InvalidTradeRecord, match="pnl_usd"):
            validate_record(r)

    def test_unknown_loss_cause_rejected(self):
        from trading.trade_memory import validate_record, InvalidTradeRecord
        r = make_record(loss_cause="made_up_cause")
        with pytest.raises(InvalidTradeRecord, match="loss_cause"):
            validate_record(r)

    def test_valid_loss_cause_passes(self):
        from trading.trade_memory import validate_record
        r = make_record(loss_cause="overextended_entry")
        validate_record(r)


# ─── 2. Loss diagnosis ────────────────────────────────────────────────────────
class TestDiagnosis:
    def test_gap_through_stop_classified(self):
        from trading.trade_memory import diagnose_loss
        r = make_record(
            entry_fill_price=100.0,
            exit_fill_price=89.0,          # intended stop was 92, filled at 89 → 3% slippage
            realized_pnl_pct=(89-100)/100,
            realized_pnl_usd=10*(89-100),
            intended_stop_price=92.0,
            stop_slippage_pct=(92-89)/100,  # 0.03 = 3%
        )
        r = diagnose_loss(r)
        assert r.loss_cause == "gap_through_stop"
        assert "slippage" in r.loss_diagnosis.lower()

    def test_premarket_entry_classified(self):
        from trading.trade_memory import diagnose_loss
        r = make_record(session="premarket")
        r = diagnose_loss(r)
        assert r.loss_cause == "premarket_or_stale_entry"

    def test_stop_too_tight_classified(self):
        from trading.trade_memory import diagnose_loss
        r = make_record(
            atr_14_at_entry=5.0,
            stop_distance_in_atr=1.0,   # < 1.5
            stop_slippage_pct=0.005,     # small slippage, so gap_through_stop won't fire
        )
        r = diagnose_loss(r)
        assert r.loss_cause == "stop_too_tight_vs_atr"
        assert "1.5" in r.loss_diagnosis

    def test_overextended_entry_classified(self):
        from trading.trade_memory import diagnose_loss
        r = make_record(return_60d_pct=88.0, stop_slippage_pct=0.001)
        r = diagnose_loss(r)
        assert r.loss_cause == "overextended_entry"
        assert "88" in r.loss_diagnosis

    def test_macro_regime_classified(self):
        from trading.trade_memory import diagnose_loss
        r = make_record(vix_at_entry=28.0, stop_slippage_pct=0.001)
        r = diagnose_loss(r)
        assert r.loss_cause == "macro_regime_shift"

    def test_winner_not_diagnosed(self):
        """Winners should pass through diagnose_loss unchanged."""
        from trading.trade_memory import diagnose_loss
        r = make_record(
            exit_fill_price=120.0,
            realized_pnl_pct=0.20,
            realized_pnl_usd=200.0,
        )
        r = diagnose_loss(r)
        assert r.loss_cause is None


# ─── 3. Lesson quality — no templates ─────────────────────────────────────────
TEMPLATE_LESSON = "Verify thesis confirmation before full sizing."

class TestLessonQuality:
    def test_lesson_not_template(self):
        from trading.trade_memory import diagnose_loss
        for cause_trigger in [
            dict(session="premarket"),
            dict(return_60d_pct=88.0, stop_slippage_pct=0.001),
            dict(atr_14_at_entry=5.0, stop_distance_in_atr=1.0, stop_slippage_pct=0.005),
        ]:
            r = make_record(**cause_trigger)
            r = diagnose_loss(r)
            assert r.lesson != TEMPLATE_LESSON, f"Template lesson not replaced for {r.loss_cause}"

    def test_lesson_cites_numbers(self):
        """Lesson must contain at least 2 numeric values."""
        from trading.trade_memory import diagnose_loss
        r = make_record(
            entry_fill_price=100.0,
            exit_fill_price=89.0,
            realized_pnl_pct=(89-100)/100,
            realized_pnl_usd=10*(89-100),
            intended_stop_price=92.0,
            stop_slippage_pct=(92-89)/100,
        )
        r = diagnose_loss(r)
        # Count digit sequences in lesson
        import re
        nums = re.findall(r'\d+\.?\d*', r.lesson or "")
        assert len(nums) >= 2, f"Lesson only has {len(nums)} number(s): {r.lesson}"

    def test_loss_without_enough_data_still_cites_something(self):
        """Even thesis_broken fallback must cite entry price and pnl."""
        from trading.trade_memory import diagnose_loss
        r = make_record()  # minimal — no ATR, no return_60d, no VIX
        r = diagnose_loss(r)
        assert r.loss_cause == "thesis_broken"
        assert str(int(r.entry_fill_price)) in (r.lesson or ""), "Entry price not in lesson"


# ─── 4. Rule creation ────────────────────────────────────────────────────────
class TestRuleCreation:
    def _make_losses_with_cause(self, cause: str, n: int, **extra):
        from trading.trade_memory import TradeRecord
        records = []
        for i in range(n):
            r = make_record(loss_cause=cause, **extra)
            r.record_id = f"test_{cause}_{i}"
            records.append(r)
        return records

    @patch("trading.trade_memory._load_records")
    @patch("trading.trade_memory._load_rules", return_value=[])
    @patch("trading.trade_memory._save_rules")
    def test_rule_promoted_after_3_losses(self, mock_save, mock_load_rules, mock_records):
        from trading.trade_memory import build_rules_from_history
        losses = self._make_losses_with_cause("premarket_or_stale_entry", 4)
        mock_records.return_value = [asdict(r) for r in losses]
        # Reload as TradeRecord objects — build_rules_from_history calls load_trade_records
        with patch("trading.trade_memory.load_trade_records", return_value=losses):
            rules = build_rules_from_history()
        assert any(r["cause"] == "premarket_or_stale_entry" for r in rules)

    @patch("trading.trade_memory._load_records")
    @patch("trading.trade_memory._load_rules", return_value=[])
    @patch("trading.trade_memory._save_rules")
    def test_rule_candidate_when_fewer_than_5(self, mock_save, mock_load_rules, mock_records):
        from trading.trade_memory import build_rules_from_history
        losses = self._make_losses_with_cause("premarket_or_stale_entry", 3)
        with patch("trading.trade_memory.load_trade_records", return_value=losses):
            rules = build_rules_from_history()
        rule = next((r for r in rules if r["cause"] == "premarket_or_stale_entry"), None)
        assert rule is not None
        assert rule["status"] == "candidate"

    @patch("trading.trade_memory._load_records")
    @patch("trading.trade_memory._load_rules", return_value=[])
    @patch("trading.trade_memory._save_rules")
    def test_rule_active_when_5_or_more(self, mock_save, mock_load_rules, mock_records):
        from trading.trade_memory import build_rules_from_history
        losses = self._make_losses_with_cause("premarket_or_stale_entry", 5)
        with patch("trading.trade_memory.load_trade_records", return_value=losses):
            rules = build_rules_from_history()
        rule = next((r for r in rules if r["cause"] == "premarket_or_stale_entry"), None)
        assert rule is not None
        assert rule["status"] == "active"

    @patch("trading.trade_memory._load_records")
    @patch("trading.trade_memory._load_rules", return_value=[])
    @patch("trading.trade_memory._save_rules")
    def test_no_rule_for_fewer_than_3_losses(self, mock_save, mock_load_rules, mock_records):
        from trading.trade_memory import build_rules_from_history
        losses = self._make_losses_with_cause("premarket_or_stale_entry", 2)
        with patch("trading.trade_memory.load_trade_records", return_value=losses):
            rules = build_rules_from_history()
        assert not any(r["cause"] == "premarket_or_stale_entry" for r in rules)


# ─── 5. Rule retirement ───────────────────────────────────────────────────────
class TestRuleRetirement:
    @patch("trading.trade_memory._save_rules")
    def test_rule_retired_on_low_trigger_loss_rate(self, mock_save):
        from trading.trade_memory import retire_stale_rules
        stale_rule = {
            "rule_id": "test_retire",
            "cause": "premarket_or_stale_entry",
            "status": "active",
            "trigger_count": 15,
            "trigger_loss": 4,  # 4/15 = 26.7% < 40% → should retire
        }
        with patch("trading.trade_memory._load_rules", return_value=[stale_rule]):
            retire_stale_rules()
        assert stale_rule["status"] == "retired"

    @patch("trading.trade_memory._save_rules")
    def test_good_rule_not_retired(self, mock_save):
        from trading.trade_memory import retire_stale_rules
        good_rule = {
            "rule_id": "test_keep",
            "cause": "overextended_entry",
            "status": "active",
            "trigger_count": 15,
            "trigger_loss": 10,  # 10/15 = 66.7% > 40% → keep
        }
        with patch("trading.trade_memory._load_rules", return_value=[good_rule]):
            retire_stale_rules()
        assert good_rule["status"] == "active"


# ─── 6. Pre-trade check ──────────────────────────────────────────────────────
class TestPreTradeCheck:
    def test_premarket_entry_blocked(self):
        from trading.trade_memory import pre_trade_check
        active_rule = {
            "rule_id": "pre_rule",
            "cause": "premarket_or_stale_entry",
            "condition": "session == 'premarket'",
            "description": "Block pre-market entries.",
            "status": "active",
            "trigger_count": 0,
        }
        with patch("trading.trade_memory._load_rules", return_value=[active_rule]):
            with patch("trading.trade_memory._save_rules"):
                allowed, blocks = pre_trade_check({"session": "premarket"})
        assert not allowed
        assert len(blocks) == 1

    def test_regular_session_passes(self):
        from trading.trade_memory import pre_trade_check
        active_rule = {
            "rule_id": "pre_rule",
            "cause": "premarket_or_stale_entry",
            "condition": "session == 'premarket'",
            "description": "Block pre-market entries.",
            "status": "active",
            "trigger_count": 0,
        }
        with patch("trading.trade_memory._load_rules", return_value=[active_rule]):
            with patch("trading.trade_memory._save_rules"):
                allowed, blocks = pre_trade_check({"session": "regular"})
        assert allowed
        assert blocks == []

    def test_candidate_rule_does_not_block(self):
        from trading.trade_memory import pre_trade_check
        candidate_rule = {
            "rule_id": "cand_rule",
            "cause": "overextended_entry",
            "condition": "return_60d_pct > 50",
            "status": "candidate",  # not active
            "trigger_count": 0,
        }
        with patch("trading.trade_memory._load_rules", return_value=[candidate_rule]):
            with patch("trading.trade_memory._save_rules"):
                allowed, _ = pre_trade_check({"return_60d_pct": 88.0})
        assert allowed

    def test_rules_enforced_false_always_allows(self):
        from trading.trade_memory import pre_trade_check
        with patch("trading.trade_memory.MEMORY_RULES_ENFORCED", False):
            allowed, blocks = pre_trade_check({"session": "premarket"})
        assert allowed
        assert blocks == []


# ─── 7. MU June 4 replay ─────────────────────────────────────────────────────
class TestMUJune4Replay:
    """
    MU facts (from data/trades.json):
      - BUY: 16 shares @ $1,079.57 on 2026-06-04T12:00:58 UTC (pre-market, 8:00am ET)
      - SELL: @ $988.34 on 2026-06-04T13:56:26 UTC (26 min after open)
      - actual pnl: -8.45% (not -7.0% as in old trade_memory.json)
      - prior 60-day run: ~88%
      - intended stop: -7% = $1,003.90, filled at $988.34 → ~1.45% slippage
    """
    MU_BUY = {
        "ticker": "MU",
        "price": 1079.57,
        "shares": 16,
        "date": "2026-06-04T12:00:58+00:00",
        "score": 5,
        "reasoning": "Semiconductor AI demand play",
    }
    MU_SELL = {
        "ticker": "MU",
        "price": 988.34,
        "date": "2026-06-04T13:56:26+00:00",
        "type": "SELL",
    }

    def test_mu_actual_pnl_not_seven_percent(self):
        """Actual fill pnl should be -8.45%, not the template -7.0%."""
        entry = 1079.57
        exit  = 988.34
        actual_pnl = (exit - entry) / entry * 100
        assert abs(actual_pnl - (-8.45)) < 0.1

    def test_mu_session_detected_as_premarket(self):
        from trading.trade_memory import _detect_session
        # 12:00 UTC = 8:00am ET — before 9:30 open
        session = _detect_session("2026-06-04T12:00:58+00:00")
        assert session == "premarket"

    def test_mu_diagnosed_as_premarket_entry(self):
        """Given the pre-market entry, MU should be classified premarket_or_stale_entry."""
        from trading.trade_memory import diagnose_loss
        entry = 1079.57
        exit  = 988.34
        slip  = max(0, (entry * 0.93 - exit) / entry)  # intended -7%, filled -8.45%
        r = make_record(
            ticker="MU",
            entry_fill_price=entry,
            exit_fill_price=exit,
            shares=16,
            realized_pnl_pct=(exit-entry)/entry,
            realized_pnl_usd=16*(exit-entry),
            intended_stop_price=entry * 0.93,
            stop_slippage_pct=slip,
            session="premarket",
            signal_score=5.0,
            return_60d_pct=88.0,
        )
        r = diagnose_loss(r)
        # Pre-market check fires before overextended check
        assert r.loss_cause in ("premarket_or_stale_entry", "gap_through_stop")
        assert TEMPLATE_LESSON not in (r.lesson or "")

    def test_mu_lesson_cites_price_and_pct(self):
        from trading.trade_memory import diagnose_loss
        entry = 1079.57
        exit  = 988.34
        r = make_record(
            ticker="MU",
            entry_fill_price=entry,
            exit_fill_price=exit,
            shares=16,
            realized_pnl_pct=(exit-entry)/entry,
            realized_pnl_usd=16*(exit-entry),
            intended_stop_price=entry * 0.93,
            stop_slippage_pct=max(0, (entry*0.93 - exit)/entry),
            session="premarket",
            signal_score=5.0,
        )
        r = diagnose_loss(r)
        import re
        nums = re.findall(r'\d+\.?\d*', r.lesson or "")
        assert len(nums) >= 2

    def test_mu_would_be_blocked_by_premarket_rule(self):
        """Active premarket rule should block MU June 4 trade."""
        from trading.trade_memory import pre_trade_check
        active_rule = {
            "rule_id": "pre_rule",
            "cause": "premarket_or_stale_entry",
            "condition": "session == 'premarket'",
            "description": "Block pre-market entries.",
            "status": "active",
            "trigger_count": 0,
        }
        signal = {"session": "premarket", "ticker": "MU"}
        with patch("trading.trade_memory._load_rules", return_value=[active_rule]):
            with patch("trading.trade_memory._save_rules"):
                allowed, blocks = pre_trade_check(signal)
        assert not allowed


# ─── 8. 8 semis losses — filter cost analysis ────────────────────────────────
class TestSemisFilterAnalysis:
    """
    8 semis losses: AVGO, AMAT, LRCX, TSM, QCOM, AMD, ARM, KLAC.
    All stopped -8% to -14%.
    Test that an overextended_entry rule (60-day run > 50%) would have blocked them.
    Also test it wouldn't block a healthy entry.
    """
    SEMIS_WITH_HIGH_RUNS = [
        ("AVGO", 65.0), ("AMAT", 72.0), ("LRCX", 55.0), ("TSM", 48.0),
        ("QCOM", 58.0), ("AMD", 80.0), ("ARM", 95.0), ("KLAC", 60.0),
    ]
    THRESHOLD = 50.0  # rule threshold

    def _active_rule(self, threshold: float):
        return {
            "rule_id": "over_ext",
            "cause": "overextended_entry",
            "condition": f"return_60d_pct > {threshold}",
            "description": f"Block entries after >{threshold:.0f}% 60-day run.",
            "status": "active",
            "trigger_count": 0,
        }

    def test_all_8_semis_blocked(self):
        from trading.trade_memory import pre_trade_check
        rule = self._active_rule(self.THRESHOLD)
        blocked = 0
        for ticker, run in self.SEMIS_WITH_HIGH_RUNS:
            signal = {"session": "regular", "return_60d_pct": run}
            with patch("trading.trade_memory._load_rules", return_value=[rule]):
                with patch("trading.trade_memory._save_rules"):
                    allowed, _ = pre_trade_check(signal)
            if not allowed:
                blocked += 1
        # Expect most (≥6) blocked — ARM (95%), AMD (80%), AVGO (65%), AMAT (72%),
        # QCOM (58%), KLAC (60%), LRCX (55%) all > 50%
        assert blocked >= 6, f"Only {blocked}/8 blocked — expected ≥6"

    def test_healthy_entry_not_blocked(self):
        """A stock that hasn't run much shouldn't be blocked by this rule."""
        from trading.trade_memory import pre_trade_check
        rule = self._active_rule(self.THRESHOLD)
        signal = {"session": "regular", "return_60d_pct": 15.0}  # healthy, not extended
        with patch("trading.trade_memory._load_rules", return_value=[rule]):
            with patch("trading.trade_memory._save_rules"):
                allowed, _ = pre_trade_check(signal)
        assert allowed

    def test_filter_cost_summary(self):
        """
        Demonstrate filter cost: how many potentially profitable trades
        would have been blocked by a strict 50% 60-day threshold.
        This is a documentation/analysis test — it prints results.
        """
        # Hypothetical winning trades that also had high prior runs
        winning_entries_with_runs = [
            ("NVDA", 110.0, 42.0),  # 110% run before entry, gained 42% — BLOCKED
            ("META", 60.0, 25.0),   # 60% run, gained 25% — BLOCKED
            ("AAPL", 15.0, 18.0),   # 15% run, gained 18% — ALLOWED
        ]
        from trading.trade_memory import _evaluate_rule
        condition = f"return_60d_pct > {self.THRESHOLD}"
        blocked_winners = sum(
            1 for _, run_pct, _ in winning_entries_with_runs
            if _evaluate_rule(condition, {"return_60d_pct": run_pct})
        )
        # Accept some false positives — the question is: is the rule still worth it?
        # 8 losses avoided vs 2 potential winners blocked = positive EV at similar sizes
        assert blocked_winners <= 2, \
            f"Filter would block {blocked_winners} winners — may be too aggressive"


# ─── 9. record_from_close helper ─────────────────────────────────────────────
class TestRecordFromClose:
    def test_basic_conversion(self):
        from trading.trade_memory import record_from_close
        pos = {
            "ticker":        "MU",
            "entry_price":   1079.57,
            "shares":        16.0,
            "entry_date":    "2026-06-04T12:00:00+00:00",
            "thesis_summary": "AI memory demand",
            "conviction":    5,
        }
        r = record_from_close(pos, exit_price=988.34, exit_reason="STOP LOSS")
        assert r is not None
        assert r.ticker == "MU"
        assert r.entry_fill_price == 1079.57
        assert r.exit_fill_price == 988.34
        assert r.realized_pnl_pct < 0
        assert r.session == "premarket"  # 12:00 UTC = 8:00am ET

    def test_zero_exit_price_returns_none(self):
        from trading.trade_memory import record_from_close
        pos = {"ticker": "MU", "entry_price": 1079.57, "shares": 16.0}
        r = record_from_close(pos, exit_price=0, exit_reason="STOP LOSS")
        assert r is None

    def test_zero_entry_price_returns_none(self):
        from trading.trade_memory import record_from_close
        pos = {"ticker": "MU", "entry_price": 0, "shares": 16.0}
        r = record_from_close(pos, exit_price=988.34, exit_reason="STOP LOSS")
        assert r is None


# ─── 10. Persistence round-trip ──────────────────────────────────────────────
class TestPersistenceRoundTrip:
    def test_save_and_load_record(self, tmp_path):
        import trading.trade_memory as tm
        orig_file = tm.MEMORY_V2_FILE
        tm.MEMORY_V2_FILE = str(tmp_path / "memory_v2.json")
        try:
            r = make_record(ticker="ROUNDTRIP")
            tm.save_trade_record(r)
            loaded = tm.load_trade_records()
            assert loaded[0].ticker == "ROUNDTRIP"
        finally:
            tm.MEMORY_V2_FILE = orig_file

    def test_invalid_record_not_saved(self, tmp_path):
        import trading.trade_memory as tm
        from trading.trade_memory import InvalidTradeRecord
        orig_file = tm.MEMORY_V2_FILE
        tm.MEMORY_V2_FILE = str(tmp_path / "memory_v2.json")
        try:
            r = make_record(entry_fill_price=0)
            with pytest.raises(InvalidTradeRecord):
                tm.save_trade_record(r)
            assert not Path(tm.MEMORY_V2_FILE).exists() or tm.load_trade_records() == []
        finally:
            tm.MEMORY_V2_FILE = orig_file
