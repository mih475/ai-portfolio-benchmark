"""
Regression tests for live paper-trade price marking — stdlib only (the one
DataFrame-based case skips cleanly when pandas is absent, as in the CI image).

Covers three fixes to the live/paper price path:

  1. day_ohlc live branch picks the most recent bar with a FINITE close, not a
     blind iloc[-1]. yfinance can return a partial/unsettled last row (NaN close)
     for the just-closed session; marking a position NaN froze its value when the
     downstream guard carried the last good price forward.
  2. is_live() anchors "today" to the US/Eastern market date, not UTC. The daily
     cron commits after 00:00 UTC (evening ET), so a UTC date.today() read as
     tomorrow and misrouted the current session to the historical path.
  3. PortfolioSimulator.execute_pending_orders never fills at a non-finite or
     non-positive price in non-strict (live/paper) mode — a delisted ticker's
     NaN open used to book $nan proceeds and permanently poison cash.

Run:  python3 v2/tests/test_live_mark.py
"""

import sys
import traceback
from datetime import date, timedelta
from pathlib import Path

V2_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V2_DIR))

import price_provider  # noqa: E402  (stdlib-only at import; pandas is lazy)
from portfolio_simulator import PortfolioSimulator, Position  # noqa: E402

TESTS = []
def test(fn):
    TESTS.append(fn)
    return fn


# ── Fix 2: is_live anchors to the Eastern market date, not UTC ──────────────

@test
def t_is_live_uses_market_today(monkeypatch=None):
    fixed = date(2026, 12, 29)
    orig = price_provider._market_today
    price_provider._market_today = lambda: fixed
    try:
        assert price_provider.is_live(None) is True, "None must be live"
        assert price_provider.is_live(fixed) is True, "the market 'today' must be live"
        assert price_provider.is_live(fixed + timedelta(days=1)) is True, "future is live"
        assert price_provider.is_live(fixed - timedelta(days=1)) is False, "past is historical"
    finally:
        price_provider._market_today = orig


@test
def t_market_today_returns_a_date():
    # Must not raise and must give a date even if zoneinfo data were missing.
    assert isinstance(price_provider._market_today(), date)


# ── Fix 3: never fill a live/paper order at a non-finite / non-positive price ─

def _sim_with_position():
    import tempfile
    rules = __import__("types").SimpleNamespace(
        min_stock_price=3.0, max_stock_price=50.0, max_position_pct=0.25,
        min_position_pct=0.05, max_positions=15, max_daily_buys=3,
        slippage_pct=0.001, fractional_shares=True, long_only=True,
        stop_loss_required=True, execution_model="T+1_OPEN",
        stop_trigger_model="OHLC",
    )
    sim = PortfolioSimulator("test_agent", 0.0, rules, Path(tempfile.mkdtemp()))
    sim.positions["XYZ"] = Position("XYZ", shares=100, entry_price=10.0,
                                    entry_date="2026-07-01", stop_loss_price=9.0,
                                    current_price=10.0)
    sim.cash = 0.0
    return sim


@test
def t_sell_skipped_on_nan_open():
    import math
    for bad in (float("nan"), float("inf"), 0.0, -5.0):
        sim = _sim_with_position()
        sim.submit_orders([{"action": "SELL", "ticker": "XYZ", "allocation_pct": 100}],
                          "2026-07-01")
        sim.execute_pending_orders({"XYZ": bad}, "2026-07-02")
        assert math.isfinite(sim.cash), f"cash went non-finite on open={bad}: {sim.cash}"
        assert sim.cash == 0.0, f"no proceeds should be booked on open={bad}: {sim.cash}"
        assert "XYZ" in sim.positions, f"position should be retained on open={bad}"


@test
def t_good_sell_still_fills():
    # The guard must not break a normal fill.
    sim = _sim_with_position()
    sim.submit_orders([{"action": "SELL", "ticker": "XYZ", "allocation_pct": 100}],
                      "2026-07-01")
    sim.execute_pending_orders({"XYZ": 12.00}, "2026-07-02")
    assert "XYZ" not in sim.positions
    assert abs(sim.cash - 100 * 12.00 * (1 - 0.001)) < 1e-6, sim.cash


# ── Fix 1: day_ohlc live branch drops a trailing NaN-close bar ──────────────

@test
def t_day_ohlc_skips_trailing_nan_close():
    try:
        import pandas as pd
    except Exception:
        print("  SKIP  t_day_ohlc_skips_trailing_nan_close (pandas unavailable)")
        return
    idx = pd.to_datetime(["2026-12-24", "2026-12-28", "2026-12-29"])
    # Last row (the just-closed, unsettled session) has a NaN close.
    frame = pd.DataFrame(
        {"Open":  [10.0, 10.5, 10.8],
         "High":  [10.4, 10.9, 11.0],
         "Low":   [ 9.8, 10.2, 10.6],
         "Close": [10.2, 10.7, float("nan")]},
        index=idx,
    )
    def fake_download(tickers, **kwargs):
        return frame
    out = price_provider.day_ohlc(["ABC"], as_of=None, _downloader=fake_download)
    assert "ABC" in out, f"should still return a mark: {out}"
    assert abs(out["ABC"]["close"] - 10.7) < 1e-9, f"should use last finite close 10.7: {out}"


@test
def t_day_ohlc_empty_when_all_nan_close():
    try:
        import pandas as pd
    except Exception:
        print("  SKIP  t_day_ohlc_empty_when_all_nan_close (pandas unavailable)")
        return
    idx = pd.to_datetime(["2026-12-28", "2026-12-29"])
    frame = pd.DataFrame(
        {"Open": [10.0, 10.5], "High": [10.4, 10.9],
         "Low": [9.8, 10.2], "Close": [float("nan"), float("nan")]},
        index=idx,
    )
    out = price_provider.day_ohlc(["ABC"], as_of=None, _downloader=lambda t, **k: frame)
    assert out == {}, f"no finite close -> no mark, got {out}"


def main():
    passed = failed = 0
    for fn in TESTS:
        try:
            fn(); passed += 1; print(f"  PASS  {fn.__name__}")
        except Exception:
            failed += 1; print(f"  FAIL  {fn.__name__}"); traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed, {len(TESTS)} total")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
