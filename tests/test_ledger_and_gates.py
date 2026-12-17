"""Tests for the Day 1/Day 2 rebuild: ledger replay & repair, market clock, risk rules,
and the trader's execute() gates."""
import copy
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from trading import ledger, market_clock, risk_rules  # noqa: E402

NAN = float("nan")


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


# ── market clock ──────────────────────────────────────────────────────────────
class TestMarketClock:
    def test_open_winter_est(self):
        assert market_clock.is_market_open(utc(2026, 12, 17, 14, 37))      # 09:37 EST
        assert not market_clock.is_market_open(utc(2026, 12, 17, 14, 29))  # 09:29 EST

    def test_open_summer_edt(self):
        assert market_clock.is_market_open(utc(2026, 7, 15, 13, 31))       # 09:31 EDT
        assert not market_clock.is_market_open(utc(2026, 7, 15, 20, 0))    # 16:00 EDT

    def test_late_cron_runs_are_closed(self):
        # The real late runs that wrote NaN prices / burned API calls off-hours
        assert not market_clock.is_market_open(utc(2026, 10, 6, 0, 59))
        assert not market_clock.is_market_open(utc(2026, 12, 16, 6, 47))

    def test_weekend_and_holiday(self):
        assert not market_clock.is_market_open(utc(2026, 12, 19, 16, 0))   # Saturday
        assert not market_clock.is_market_open(utc(2026, 12, 25, 16, 0))   # Christmas
        assert not market_clock.is_market_open(utc(2026, 11, 26, 16, 0))   # Thanksgiving

    def test_early_close(self):
        assert market_clock.is_market_open(utc(2026, 12, 24, 17, 30))      # 12:30 EST
        assert not market_clock.is_market_open(utc(2026, 12, 24, 18, 30))  # 13:30 EST
        assert market_clock.current_session(utc(2026, 12, 24, 17, 30)) == "AM"
        assert market_clock.current_session(utc(2026, 12, 24, 17, 59)) is None

    def test_sessions(self):
        assert market_clock.current_session(utc(2026, 12, 17, 14, 32)) is None  # 09:32
        assert market_clock.current_session(utc(2026, 12, 17, 15, 47)) == "AM"
        assert market_clock.current_session(utc(2026, 12, 17, 19, 37)) == "PM"
        assert market_clock.current_session(utc(2026, 12, 17, 20, 55)) is None  # 15:55
        assert market_clock.session_key(utc(2026, 12, 17, 19, 37)) == "2026-12-17:PM"

    def test_trading_days_between(self):
        from datetime import date
        assert market_clock.trading_days_between(date(2026, 12, 18), date(2026, 12, 21)) == 1  # Fri→Mon
        assert market_clock.trading_days_between(date(2026, 12, 23), date(2026, 12, 28)) == 2  # skips Xmas


# ── ledger: real data ─────────────────────────────────────────────────────────
@pytest.fixture
def real_log():
    return json.loads((ROOT / "data" / "trade_log.json").read_text())


def _upto(log, day):
    return [r for r in log if (r.get("trade_date") or "")[:10] <= day]


class TestLedgerRealData:
    def test_replay_reproduces_stored_cash_oct5(self, real_log):
        cash, open_, _ = ledger.replay(_upto(real_log, "2026-10-05"))
        assert round(cash, 2) == 110711.76
        assert sorted(open_) == ["CRM", "JPM", "LRCX", "XOM"]

    def test_unrepaired_full_log_is_rejected(self, real_log):
        if all(ledger.finite(r.get("exit_value", 0) or 0) for r in real_log):
            pytest.skip("ledger already repaired in data/")
        with pytest.raises(ledger.LedgerError):
            ledger.replay(real_log)

    def test_repair_then_replay(self, real_log):
        px = {"LRCX": 346.10, "CRM": 230.15, "GOOGL": 347.80}
        repairs, unresolved = ledger.repair_trade_log(real_log, lambda t, ts: px.get(t))
        assert not unresolved
        cash, open_, _ = ledger.replay(real_log)
        assert math.isfinite(cash)
        assert sorted(open_) == ["CRM", "JPM", "XOM"]
        for r in real_log:
            for f in ("entry_price", "shares", "exit_price", "exit_value", "pnl_usd"):
                if f in r and r[f] is not None:
                    assert ledger.finite(r[f]), (r["ticker"], f)

    def test_reconcile_heals_nan_portfolio(self, real_log):
        ledger.repair_trade_log(real_log, lambda t, ts: 300.0)
        state = json.loads((ROOT / "data" / "positions.json").read_text())
        state["cash"] = NAN
        state["total_value"] = NAN
        issues = ledger.reconcile(state, real_log)
        assert issues
        assert ledger.finite(state["cash"]) and ledger.finite(state["total_value"])
        ledger.assert_finite_state(state)


# ── ledger: unit ──────────────────────────────────────────────────────────────
class TestLedgerUnit:
    def test_unresolved_when_no_price(self):
        log = [{"type": "ENTER", "ticker": "X", "entry_price": NAN, "shares": NAN,
                "cost_basis_total": 18000, "trade_date": "2026-10-06T00:59:19"}]
        _, unresolved = ledger.repair_trade_log(log, lambda t, ts: None)
        assert unresolved

    def test_exit_inherits_shares_from_entry(self):
        log = [
            {"type": "ENTER", "ticker": "G", "entry_price": NAN, "shares": NAN,
             "cost_basis_total": 18000, "entry_date": "2026-10-06T00:59:19",
             "trade_date": "2026-10-06T00:59:19"},
            {"type": "EXIT", "ticker": "G", "entry_price": NAN, "shares": NAN, "exit_price": 360.0,
             "cost_basis_total": 18000, "exit_value": NAN, "pnl_usd": NAN,
             "exit_date": "2026-10-06T19:05:35", "trade_date": "2026-10-06T19:05:35"},
        ]
        ledger.repair_trade_log(log, lambda t, ts: 300.0)
        assert log[0]["shares"] == pytest.approx(60.0)
        assert log[1]["shares"] == pytest.approx(60.0)
        assert log[1]["pnl_usd"] == pytest.approx(60 * 360 - 18000)

    def test_fill_date_after_hours_uses_same_day(self):
        from datetime import date
        assert ledger.fill_date_for("2026-10-06T00:59:19") == date(2026, 10, 5)  # 20:59 ET Mon
        assert ledger.fill_date_for("2026-10-06T19:05:35") == date(2026, 10, 6)
        assert ledger.fill_date_for("2026-10-06T12:00:00") == date(2026, 10, 5)  # pre-open

    def test_assert_finite(self):
        with pytest.raises(ledger.LedgerError):
            ledger.assert_finite_state({"cash": NAN, "total_value": 1.0, "positions": []})


# ── risk rules ────────────────────────────────────────────────────────────────
NOW = utc(2026, 12, 17, 19, 37)  # Thu PM session


def pos(ticker, entry_iso, pnl=0.0):
    return {"ticker": ticker, "entry_date": entry_iso, "unrealised_pct": pnl,
            "shares": 10, "entry_price": 100, "cost_basis_total": 1000}


class TestRiskRules:
    def test_sector_map(self):
        for t in ("LRCX", "AMAT", "MU", "NVDA"):
            assert risk_rules.sector_of(t) == "Semiconductors"
        assert risk_rules.sector_of("JPM") == "Financials"
        assert risk_rules.sector_of("XOM") == "Energy"

    def test_min_hold_blocks_early_exit(self):
        ok, why = risk_rules.exit_allowed(pos("LRCX", "2026-12-16T15:00:00", -0.01), NOW)
        assert not ok and "min hold" in why

    def test_min_hold_override_on_big_loss(self):
        ok, _ = risk_rules.exit_allowed(pos("LRCX", "2026-12-16T15:00:00", -0.06), NOW)
        assert ok

    def test_exit_allowed_after_hold(self):
        ok, _ = risk_rules.exit_allowed(pos("LRCX", "2026-12-11T15:00:00", 0.02), NOW)
        assert ok

    def test_reentry_cooldown(self):
        log = [{"type": "EXIT", "ticker": "AMAT", "exit_date": "2026-12-15T19:00:00",
                "trade_date": "2026-12-15T19:00:00"}]
        ok, why = risk_rules.entry_allowed("AMAT", {"positions": []}, log, NOW)
        assert not ok and "cooldown" in why
        log[0]["exit_date"] = log[0]["trade_date"] = "2026-12-08T19:00:00"
        ok, _ = risk_rules.entry_allowed("AMAT", {"positions": []}, log, NOW)
        assert ok

    def test_sector_cap(self):
        port = {"positions": [pos(t, "2026-12-01T15:00:00") for t in ("NVDA", "AMD", "MU")]}
        ok, why = risk_rules.entry_allowed("LRCX", port, [], NOW)
        assert not ok and "sector cap" in why
        assert risk_rules.entry_allowed("JPM", port, [], NOW)[0]
        assert risk_rules.entry_allowed("GLD", port, [], NOW)[0]  # hedge exempt

    def test_prompt_block_lists_locks(self):
        port = {"positions": [pos("MU", "2026-12-16T15:00:00")]}
        block = risk_rules.prompt_block(port, [], NOW)
        assert "MU" in block and "min hold" in block.lower()


# ── trader.execute gates ──────────────────────────────────────────────────────
@pytest.fixture
def trader():
    from unittest.mock import MagicMock
    env = {"ANTHROPIC_API_KEY": "x", "TELEGRAM_TOKEN": "x", "TELEGRAM_CHAT_ID": "x"}
    stubs = {}
    if isinstance(sys.modules.get("reportlab"), MagicMock):   # conftest stubbed it
        for m in ("reportlab.lib", "reportlab.lib.colors", "reportlab.lib.pagesizes",
                  "reportlab.lib.styles", "reportlab.lib.units", "reportlab.platypus",
                  "reportlab.lib.enums"):
            stubs[m] = MagicMock()
    if isinstance(sys.modules.get("openpyxl"), MagicMock):
        stubs["openpyxl.styles"] = MagicMock()
    with patch.dict(os.environ, env), patch.dict(sys.modules, stubs):
        sys.modules.pop("trading.trader", None)
        import importlib
        t = importlib.import_module("trading.trader")
        yield t


class TestExecuteGates:
    def test_nan_cash_never_trades(self, trader):
        port = {"cash": NAN, "positions": []}
        dec = {"actions": [{"ticker": "JPM", "action": "ENTER", "conviction": 8}]}
        with patch.object(trader, "fetch_price", return_value=300.0):
            port, log, taken = trader.execute(dec, port, [])
        assert taken == [] and port["positions"] == []

    def test_nan_price_never_enters(self, trader):
        port = {"cash": 100_000.0, "positions": []}
        dec = {"actions": [{"ticker": "JPM", "action": "ENTER", "conviction": 8}]}
        with patch.object(trader, "fetch_price", return_value=None):
            port, log, taken = trader.execute(dec, port, [])
        assert taken == [] and port["cash"] == 100_000.0

    def test_sector_cap_enforced_in_execute(self, trader):
        port = {"cash": 100_000.0,
                "positions": [pos(t, "2026-12-01T15:00:00") for t in ("NVDA", "AMD", "MU")]}
        dec = {"actions": [{"ticker": "LRCX", "action": "ENTER", "conviction": 9}]}
        with patch.object(trader, "fetch_price", return_value=300.0):
            port, log, taken = trader.execute(dec, port, [])
        assert taken == []
        assert dec["rejected_by_rules"][0]["ticker"] == "LRCX"

    def test_min_hold_enforced_in_execute(self, trader):
        p = pos("MU", datetime.now(timezone.utc).isoformat(), -0.01)
        p.update(current_price=99.0, current_value=990.0)
        port = {"cash": 50_000.0, "positions": [p]}
        dec = {"actions": [{"ticker": "MU", "action": "EXIT"}]}
        port, log, taken = trader.execute(dec, port, [])
        assert taken == [] and len(port["positions"]) == 1

    def test_fetch_price_rejects_nan(self, trader):
        import pandas as pd
        idx = pd.DatetimeIndex([pd.Timestamp.now(tz="UTC")])
        frame = pd.DataFrame({"Close": [NAN]}, index=idx)
        with patch.object(trader.yf, "Ticker") as T:
            T.return_value.history.return_value = frame
            assert trader.fetch_price("GOOGL") is None
