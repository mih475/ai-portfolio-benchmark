"""
Regression tests for backfill_ledger — stdlib only.

Validates the valuation-only ledger recompute: exact holdings replay from
recorded fills, mark-to-market from real closes, cum/day returns, repricing of
corrupt (NaN) fill prices at the day's close, and finite-JSON output.

Run:  python3 v2/tests/test_backfill.py
"""

import json
import math
import sys
import traceback
from pathlib import Path

V2_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V2_DIR))
import backfill_ledger as B  # noqa: E402

TESTS = []
def test(fn):
    TESTS.append(fn)
    return fn

def approx(a, b, tol=1e-6):
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def _rows():
    return [
        {"date": "2026-01-02", "agents": {"x": {"fills_today": []}}},
        {"date": "2026-01-05", "agents": {"x": {"fills_today": [
            {"action": "BUY", "ticker": "AAA", "shares": 100.0, "price": 10.0,
             "trigger": "AGENT"}]}}},
        {"date": "2026-01-06", "agents": {"x": {"fills_today": []}}},
        {"date": "2026-01-07", "agents": {"x": {"fills_today": [
            {"action": "SELL", "ticker": "AAA", "shares": 100.0,
             "price": float("nan"), "trigger": "AGENT"}]}}},
    ]

def _closes():
    return {
        "AAA": {"2026-01-05": 10.0, "2026-01-06": 12.0, "2026-01-07": 15.0},
        "SPY": {"2026-01-02": 100.0, "2026-01-05": 101.0,
                "2026-01-06": 102.0, "2026-01-07": 103.0},
    }


def _run():
    rows = _rows()
    dates = [r["date"] for r in rows]
    closes = _closes()
    h, cf, repriced = B.replay_holdings(rows, "x", dates, closes)
    new_rows, warnings = B.recompute(rows, ["x"], closes, {"x": h}, {"x": cf})
    return rows, dates, closes, h, cf, repriced, new_rows


@test
def t_inception_is_starting_capital():
    _, _, _, _, _, _, nr = _run()
    assert approx(nr[0]["agents"]["x"]["value"], 10000.0), nr[0]
    assert approx(nr[0]["agents"]["x"]["cum_ret"], 0.0)


@test
def t_mark_to_market_value():
    # day2: cash 9000 + 100 shares * 12.0 close = 10200
    _, _, _, _, _, _, nr = _run()
    assert approx(nr[2]["agents"]["x"]["value"], 10200.0), nr[2]
    assert approx(nr[2]["agents"]["x"]["cash_pct"], round(100 * 9000 / 10200, 1), tol=1e-3)


@test
def t_nan_sell_repriced_at_close():
    _, _, _, _, cf, repriced, nr = _run()
    # the corrupt SELL is repriced at the 2026-01-07 close (15.0)
    assert repriced and repriced[0][2] == "AAA" and approx(repriced[0][4], 15.0)
    sell = nr[3]["agents"]["x"]["fills_today"][0]
    assert approx(sell["price"], 15.0), sell
    # after selling 100 @ 15 -> cash 9000 + 1500 = 10500, no positions
    assert approx(nr[3]["agents"]["x"]["value"], 10500.0), nr[3]
    assert nr[3]["agents"]["x"]["n_positions"] == 0


@test
def t_cum_and_day_returns():
    _, _, _, _, _, _, nr = _run()
    assert approx(nr[3]["agents"]["x"]["cum_ret"], 0.05), nr[3]          # 10500/10000-1
    assert approx(nr[2]["agents"]["x"]["day_ret"], 10200/10000 - 1)      # vs prior 10000


@test
def t_spy_buy_and_hold():
    _, _, _, _, _, _, nr = _run()
    # SPY from 100 -> 103 => +3% by the last row
    assert approx(nr[-1]["spy"]["cum_ret"], 0.03), nr[-1]["spy"]


@test
def t_output_is_finite_json():
    *_, nr = _run()
    B._assert_finite(nr)   # raises if any NaN/inf slipped through


@test
def t_close_on_forward_fills():
    dates = ["2026-01-05", "2026-01-06", "2026-01-07"]
    closes = {"AAA": {"2026-01-05": 10.0, "2026-01-07": 15.0}}
    # 2026-01-06 missing -> carry 2026-01-05's close forward
    assert B.close_on(closes, "AAA", "2026-01-06", dates) == 10.0
    # before any close -> None
    assert B.close_on(closes, "AAA", "2026-01-01", dates) is None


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
