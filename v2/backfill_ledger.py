#!/usr/bin/env python3
"""
Backfill / recompute the live paper-trade ledger from real daily closes.

Why this exists
---------------
Before the live-mark fix (commit 685f029), the paper-trade runner sometimes
marked positions with a NaN price (yfinance returned a partial/unsettled last
row). The downstream guard then carried the last good value forward, so the
portfolio value *froze* for days at a time (identical $ and 0.00% day return)
and one row printed `nan` outright. SPY kept moving because it used a different
path. Those stale rows are baked into the committed ledger.

What this does
--------------
Rebuilds every ledger row's **valuation** from canonical daily closes:

  1. Reconstruct each agent's exact holdings per day by replaying the recorded
     fills from inception. (This is exact: replaying claude_aggressive's fills
     reproduces the authoritative state file's cash to the cent and shares to
     6 dp.)
  2. Fetch real daily closes for every ticker ever held (+ SPY) over the span.
  3. value(day) = cash(day) + Σ shares(day) · close(day); recompute day_ret,
     cum_ret, cash_pct, n_positions, and a running max_drawdown.
  4. Rewrite ledger.json and ledger.md (reusing live_runner.render_markdown),
     after backing up the original to ledger_raw_backup.json.

What this deliberately does NOT do
----------------------------------
It is a **revaluation only**. It keeps the trades that actually executed exactly
as recorded — it does not retroactively trigger stop-losses or invent fills for
the days the runner was flying blind, because those trades never happened. It
therefore corrects what the portfolio was *worth*, not what it *did*.

Usage
-----
  # On the GitHub Actions runner (has Yahoo access):
  python3 v2/backfill_ledger.py --dir v2/data/paper/portfolios

  # Offline / testing with a precomputed closes file {ticker:{date:close}}:
  python3 v2/backfill_ledger.py --dir <dir> --closes closes.json

  # Preview without writing:
  python3 v2/backfill_ledger.py --dir <dir> --dry-run
"""

import argparse
import json
import math
import sys
from pathlib import Path

V2_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(V2_DIR))
from live_runner import render_markdown  # noqa: E402  (pure; reuse exact format)

STARTING_CAPITAL = 10000.0


# ── holdings reconstruction ────────────────────────────────────────────────

def _finite_pos(x):
    return isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def all_fill_tickers(rows, agent_id):
    """Every ticker that appears in any recorded fill (held or not)."""
    s = set()
    for r in rows:
        for f in r.get("agents", {}).get(agent_id, {}).get("fills_today", []):
            if f.get("ticker"):
                s.add(f["ticker"])
    return s


def replay_holdings(rows, agent_id, dates=None, closes=None):
    """Replay recorded fills from inception.

    Returns (holdings_by_date, cleaned_fills_by_date, repriced):
      holdings_by_date[date] = {"cash", "shares": {ticker: shares}} after fills
      cleaned_fills_by_date[date] = that day's fills with any corrupt (non-finite
          or <=0) price repriced at the day's real close, so the output ledger is
          valid and self-consistent. A fill that still can't be priced (e.g. a
          delisted ticker with no close) is dropped from the reconstruction.
      repriced = list of (date, action, ticker, old_price, new_price|None)

    A corrupt price is an artifact of the NaN-mark bug, not a real executed
    price; repricing a *recorded* trade at the real close is a revaluation, not
    an invented trade.
    """
    cash = STARTING_CAPITAL
    shares = {}
    holdings, cleaned, repriced = {}, {}, []
    for r in rows:
        day_fills = []
        for f in r.get("agents", {}).get(agent_id, {}).get("fills_today", []):
            price, sh, tkr = f.get("price"), f.get("shares"), f.get("ticker")
            if not _finite_pos(price):
                rp = close_on(closes, tkr, r["date"], dates) if closes else None
                repriced.append((r["date"], f.get("action"), tkr, price, rp))
                if not _finite_pos(rp):
                    continue  # unpriceable (e.g. delisted) -> drop from replay
                price = rp
            nf = dict(f); nf["price"] = round(price, 4)
            day_fills.append(nf)
            if f.get("action") == "BUY":
                cash -= sh * price
                shares[tkr] = shares.get(tkr, 0.0) + sh
            elif f.get("action") == "SELL":
                cash += sh * price
                shares[tkr] = shares.get(tkr, 0.0) - sh
                if abs(shares[tkr]) < 1e-9:
                    shares.pop(tkr, None)
        holdings[r["date"]] = {"cash": cash, "shares": dict(shares)}
        cleaned[r["date"]] = day_fills
    return holdings, cleaned, repriced


def tickers_ever_held(holdings_by_date):
    s = set()
    for h in holdings_by_date.values():
        s.update(t for t, sh in h["shares"].items() if abs(sh) > 1e-9)
    return s


# ── price source ───────────────────────────────────────────────────────────

def closes_from_file(path):
    with open(path) as fh:
        return json.load(fh)


def closes_from_yahoo(tickers, start, end):
    """{ticker: {date_iso: close}} via yfinance (runner has network)."""
    import yfinance as yf
    from datetime import date, timedelta
    end_excl = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
    tickers = sorted(tickers)
    data = yf.download(tickers, start=start, end=end_excl, interval="1d",
                       auto_adjust=True, progress=False, group_by="ticker",
                       threads=False)
    out = {}
    for t in tickers:
        out[t] = {}
        try:
            col = data[t]["Close"] if len(tickers) > 1 else data["Close"]
        except Exception:
            continue
        for ts, val in col.items():
            if val is not None and math.isfinite(float(val)):
                out[t][ts.date().isoformat()] = float(val)
    return out


def close_on(closes, ticker, date_iso, dates):
    """Close for ticker on date, forward-filling the last known close on gaps."""
    series = closes.get(ticker, {})
    if date_iso in series:
        return series[date_iso]
    # forward-fill: last available close on or before date_iso
    prior = [d for d in dates if d <= date_iso and d in series]
    if prior:
        return series[prior[-1]]
    return None


# ── recompute ──────────────────────────────────────────────────────────────

def recompute(rows, agents, closes, holdings, cleaned_fills):
    dates = [r["date"] for r in rows]
    inception = dates[0]

    # SPY buy & hold from inception.
    spy_inception = close_on(closes, "SPY", inception, dates)
    spy_shares = (STARTING_CAPITAL / spy_inception) if spy_inception else None

    prev_val = {aid: None for aid in agents}
    peak = {aid: STARTING_CAPITAL for aid in agents}
    new_rows = []
    warnings = []

    for r in rows:
        d = r["date"]
        nr = {"date": d, "agents": {}}
        for aid in agents:
            h = holdings[aid].get(d, {"cash": STARTING_CAPITAL, "shares": {}})
            cash, shrs = h["cash"], h["shares"]
            equity = 0.0
            for t, sh in shrs.items():
                c = close_on(closes, t, d, dates)
                if c is None:
                    warnings.append(f"{d} {aid}: no close for {t}, valued at 0")
                    c = 0.0
                equity += sh * c
            value = cash + equity
            pv = prev_val[aid]
            day_ret = (value / pv - 1.0) if pv else 0.0
            cum_ret = value / STARTING_CAPITAL - 1.0
            peak[aid] = max(peak[aid], value)
            dd = (peak[aid] - value) / peak[aid] if peak[aid] else 0.0
            orig = r.get("agents", {}).get(aid, {})
            nr["agents"][aid] = {
                "value": round(value, 2),
                "day_ret": round(day_ret, 6),
                "cum_ret": round(cum_ret, 6),
                "cash_pct": round(100.0 * cash / value, 1) if value else 0.0,
                "n_positions": len([t for t, sh in shrs.items() if abs(sh) > 1e-9]),
                "positions": sorted(shrs.keys()),
                "max_drawdown": round(dd, 6),
                # executed trades preserved, with corrupt prices repriced at close
                "fills_today": cleaned_fills[aid].get(d, []),
                "pending_next_open": orig.get("pending_next_open", []),
            }
            prev_val[aid] = value
        if spy_shares is not None:
            sc = close_on(closes, "SPY", d, dates)
            sv = spy_shares * sc if sc else STARTING_CAPITAL
            nr["spy"] = {"value": round(sv, 2),
                         "cum_ret": round(sv / STARTING_CAPITAL - 1.0, 6)}
        elif "spy" in r:
            nr["spy"] = r["spy"]
        new_rows.append(nr)
    return new_rows, warnings


def _assert_finite(obj):
    """Raise if any non-finite float remains (keeps ledger.json valid JSON)."""
    json.dumps(obj, allow_nan=False)


# ── main ───────────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="paper portfolios dir")
    ap.add_argument("--closes", help="precomputed closes JSON {ticker:{date:close}}")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    d = Path(args.dir)
    rows = json.load(open(d / "ledger.json"))
    rows.sort(key=lambda r: r["date"])
    meta = json.load(open(d / "paper_meta.json")) if (d / "paper_meta.json").exists() else {}
    agents = meta.get("agents") or sorted(rows[-1].get("agents", {}).keys())
    primary = meta.get("primary") or agents[0]
    dates = [r["date"] for r in rows]

    # Phase 1: every ticker in any fill (so we can price even corrupt sells).
    needed = {"SPY"}
    for aid in agents:
        needed |= all_fill_tickers(rows, aid)

    if args.closes:
        closes = closes_from_file(args.closes)
    else:
        print(f"Fetching closes for {len(needed)} tickers {dates[0]}..{dates[-1]} ...")
        closes = closes_from_yahoo(needed, dates[0], dates[-1])
    missing = [t for t in needed if not closes.get(t)]
    if missing:
        print(f"WARNING: no closes for: {', '.join(sorted(missing))}")

    # Phase 2: replay holdings using closes (reprices corrupt fills), recompute.
    holdings, cleaned_fills = {}, {}
    for aid in agents:
        h, cf, repriced = replay_holdings(rows, aid, dates, closes)
        holdings[aid], cleaned_fills[aid] = h, cf
        for (dt, act, tkr, old, new) in repriced:
            how = f"repriced @ {new:.4f}" if new is not None else "DROPPED (no close)"
            print(f"  reprice {aid} {dt} {act} {tkr}: {old} -> {how}")

    new_rows, warnings = recompute(rows, agents, closes, holdings, cleaned_fills)
    for w in warnings:
        print("  ", w)
    _assert_finite(new_rows)

    # Report the deltas on the primary agent.
    print(f"\nRevaluation deltas ({primary}):")
    oldmap = {r["date"]: r for r in rows}
    for nr in new_rows:
        o = oldmap[nr["date"]]["agents"].get(primary, {}).get("value")
        n = nr["agents"][primary]["value"]
        flag = "" if (isinstance(o, (int, float)) and math.isfinite(o)
                      and abs(o - n) < 0.005) else "  <-- changed"
        oshow = f"{o:,.2f}" if isinstance(o, (int, float)) and math.isfinite(o) else str(o)
        print(f"  {nr['date']}  {oshow:>12} -> {n:>12,.2f}{flag}")

    if args.dry_run:
        print("\n[dry-run] nothing written.")
        return 0

    backup = d / "ledger_raw_backup.json"
    if not backup.exists():
        backup.write_text(json.dumps(rows, indent=1))
        print(f"\nBacked up original -> {backup}")
    (d / "ledger.json").write_text(json.dumps(new_rows, indent=1))
    (d / "ledger.md").write_text(render_markdown(meta, new_rows, primary))
    print(f"Rewrote {d/'ledger.json'} and {d/'ledger.md'} ({len(new_rows)} rows).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
