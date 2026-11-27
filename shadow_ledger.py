#!/usr/bin/env python3
"""
Shadow ledger: what stocks v5 would have traded with the trend gate off.

Why. v5 is v4's rule plus one thing, the gate: no new entry while SPY's last
close is below its 50-session average. While the gate is shut the twelve bots
buy nothing, so the ledgers say nothing, and nobody can see what the gate is
costing or saving. This report answers that without touching the bots: it
replays the same rule with no gate over the same days and keeps the trades it
would have made beside the real ones.

It is a replay, not a second experiment. Nothing here counts toward v5, and
nothing here is a reason to change v5 before its stop. The registration is
read, never written.

How. The replay is backtest_regime_gate.py's, the one v5's rule was tested
with: one-minute IEX bars, hourly bars built from them including the one still
forming, RSI 14, and the bot's exits in the bot's order. This file adds what a
replay of the present needs:

  * it starts where the registration starts, and a ticker that was still
    holding a position opened before then is not free until that position
    really closed (plus the six-hour cooldown if it closed at a loss);
  * the gate for each session is worked out by utils/market_gate.py, the
    module the bots use, on the same daily closes;
  * while the gate is shut, the entries are not the replay's guess. They are
    the moments that bot itself logged "Entry blocked", which it does on
    every tick the rule wanted in. Only the exits are replayed. (The signal
    log cannot be used for this: it keeps one row per hourly candle, and most
    blocked entries come later in the candle than its first minute.) While
    the gate is open the replay finds the entries itself;
  * prices are the unadjusted ones the bots saw and booked; the RSI is worked
    out on dividend-adjusted bars, as the bots' is;
  * the replay's prices are compared with the prices the bots recorded, and
    the whole thing is run a second time with the replay finding every entry
    itself, as a check on the first.

    .venv/bin/python shadow_ledger.py
    .venv/bin/python shadow_ledger.py --csv scratch/shadow_ledger.csv
    .venv/bin/python shadow_ledger.py --snapshot scratch/shadow_2026-11-27.pkl

--snapshot keeps the bars a run was made from, so the same figures can be
printed again; without it every run fetches fresh bars, and today's are still
moving.
"""
import argparse
import csv
import fnmatch
import glob
import json
import os
import pickle
import re
import statistics
import sys
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import backtest_regime_gate as bt  # noqa: E402
from utils import market_gate  # noqa: E402

REGISTRATION = os.path.join(HERE, "experiments", "2026-11-stocks-mean-reversion-v5.json")
WARMUP_DAYS = 45            # calendar days of bars before the start, to settle the RSI
MATCH_WINDOW_SEC = 300      # two entries this close in time are called the same entry
NS_SEC = 1_000_000_000
NS_MIN = 60 * NS_SEC
NEW_YORK = "America/New_York"

# Names the dashboard, the observer and the reports read as real trades. The
# shadow ledger must never be written where one of them would pick it up.
LIVE_LEDGER_PATTERNS = ("completed_trades_*", "trades.csv", "trades_dry.csv")

EXIT_WORDS = {"stop": "Stop Loss Triggered", "target": "Take Profit Triggered",
              "trail": "Trailing Stop", "rsi": "RSI fell back through 65"}

CSV_FIELDS = ["ticker", "entry_time", "exit_time", "entry_price", "exit_price",
              "exit_reason", "gross_pct", "pnl_usd", "gate_at_entry",
              "entry_from", "mode"]


# ── the registration ─────────────────────────────────────────────────────────
def registration(path=REGISTRATION):
    with open(path) as handle:
        return json.load(handle)


def rule_mismatches(reg):
    """
    Where the replay's numbers differ from the sealed ones. Empty when they
    agree. The replay's are constants in backtest_regime_gate.py; if either
    side ever changes, this report must stop rather than replay another rule.
    """
    cfg = reg.get("config") or {}
    gate = cfg.get("trend_gate") or {}
    pairs = [
        ("rsi_period", cfg.get("rsi_period"), bt.RSI_PERIOD),
        ("oversold", cfg.get("oversold"), bt.OVERSOLD),
        ("overbought", cfg.get("overbought"), bt.OVERBOUGHT),
        ("stop_loss_pct", cfg.get("stop_loss_pct"), bt.STOP_LOSS),
        ("take_profit_pct", cfg.get("take_profit_pct"), bt.TAKE_PROFIT),
        ("trailing_stop_pct", cfg.get("trailing_stop_pct"), bt.TRAIL),
        ("trailing_activation_pct", cfg.get("trailing_activation_pct"), bt.TRAIL_ACTIVATION),
        ("cooldown_hours_after_loss", cfg.get("cooldown_hours_after_loss"), bt.COOLDOWN_HOURS),
        ("trade_amount_usd", cfg.get("trade_amount_usd"), bt.USD),
        ("trend_gate.days", gate.get("days"), bt.TREND_DAYS),
        ("trend_gate.symbol", gate.get("symbol"), bt.MARKET),
    ]
    out = []
    for name, sealed, replayed in pairs:
        same = (sealed == replayed if isinstance(replayed, str)
                else sealed is not None and float(sealed) == float(replayed))
        if not same:
            out.append(f"{name}: sealed {sealed!r}, replay {replayed!r}")
    return out


def to_ns(stamp):
    """An ISO time as UTC nanoseconds. A time with no zone is taken as UTC."""
    ts = pd.Timestamp(stamp)
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return int(ts.value)


def start_ns(reg):
    """v5 counts a trade if it was entered on or after this moment."""
    return to_ns(reg["started"])


# ── the gate, per session ────────────────────────────────────────────────────
def gate_by_session(sessions, market_closes, days):
    """
    For each session, whether the gate blocks entries: the rule in
    utils/market_gate.py on the closes of sessions completed before it.
    Unknown blocks, as it does in the bots.
    """
    out = []
    for name, _, _ in sessions:
        done = market_gate.completed_closes(market_closes, date.fromisoformat(name))
        blocked, _, _ = market_gate.evaluate([c for _, c in done], days)
        out.append(True if blocked is None else bool(blocked))
    return np.array(out, dtype=bool)


# ── what was really open when v5 started ─────────────────────────────────────
def real_trades(root=HERE):
    """Closed trades from the simulated bots' ledgers, by ticker."""
    out = {}
    for path in sorted(glob.glob(os.path.join(root, "completed_trades_stock_*_paper.csv"))):
        with open(path, newline="") as handle:
            for row in csv.DictReader(handle):
                out.setdefault((row.get("ticker") or "").upper(), []).append(row)
    return out


def real_open(root=HERE):
    """{ticker: entry time} for positions the simulated bots hold now."""
    out = {}
    for path in sorted(glob.glob(os.path.join(root, "state_stock_*_paper.json"))):
        try:
            with open(path) as handle:
                state = json.load(handle)
        except (OSError, ValueError):
            continue
        if state.get("position") == "LONG" and state.get("entry_time"):
            ticker = os.path.basename(path)[len("state_stock_"):-len("_paper.json")].upper()
            out[ticker] = state["entry_time"]
    return out


def free_from(rows, open_entry, start, cooldown_ns):
    """
    The first moment an ungated bot could have opened a position in a ticker.

    Normally the start. Later if a position opened before the start was still
    held then: it is free when that position really closed, plus the cooldown
    if it closed at a loss. None if such a position is still open now.
    """
    if open_entry and to_ns(open_entry) < start:
        return None
    free = start
    for row in rows or []:
        try:
            entered, left = to_ns(row["entry_time"]), to_ns(row["exit_time"])
            lost = float(row.get("pnl_usd") or 0) < 0
        except (KeyError, TypeError, ValueError):
            continue
        if entered >= start:
            continue
        free = max(free, left + (cooldown_ns if lost else 0))
    return free


# ── the replay ───────────────────────────────────────────────────────────────
def own_entries(view):
    """The moments the replay's own RSI says buy."""
    with np.errstate(invalid="ignore"):
        return (view["prev"] < bt.OVERSOLD) & (view["rsi"] >= bt.OVERSOLD)


def with_entries(view, wanted):
    """
    The same view with its entry signal replaced by `wanted`, so that
    bt.simulate, which finds entries from the RSI, enters exactly there and
    nowhere else. Exits are untouched: an exit needs the last finished bar
    above the overbought line, which no moment changed here has.
    """
    prev, rsi = view["prev"].copy(), view["rsi"].copy()
    prev[own_entries(view) & ~wanted] = np.nan
    prev[wanted] = bt.OVERSOLD - 1.0
    rsi[wanted] = bt.OVERSOLD
    return {**view, "prev": prev, "rsi": rsi}


def known_at(view, sessions):
    """
    When each moment of the view was there for a bot to see. A bot's price is
    the close of the last one-minute bar that has finished, so a bar is seen
    a minute after it starts; the look at the open is seen at the open.
    Measured against the prices the bots recorded: see price_gaps.
    """
    t, sess = view["t"], view["sess"]
    if len(t) == 0:
        return t.copy()
    opens = np.array([s[1] for s in sessions], dtype=np.int64)
    first = np.r_[True, sess[1:] != sess[:-1]]
    opening_look = first & (t == opens[sess])
    return np.where(opening_look, t, t + NS_MIN)


def seen_index(view, when):
    """Index of the last moment of the view a bot had seen by `when` (-1: none)."""
    known = view.get("known")
    if known is None:
        known = view["t"]
    return np.searchsorted(known, when, side="right") - 1


def logged_entries(view, ticks):
    """Mark the view's moments the bot was looking at when it logged a blocked entry."""
    wanted = np.zeros(len(view["t"]), dtype=bool)
    if ticks is not None and len(ticks) and len(wanted):
        k = seen_index(view, np.asarray(ticks))
        wanted[k[k >= 0]] = True
    return wanted


def replay(ticker, view, from_ns, block=None, entries=None):
    """
    The bot's decisions from `from_ns` on. Returns (closed trades, open
    position or None). `block` marks the moments an entry is refused; None is
    no gate. `entries` replaces the replay's own entry signal.
    """
    if from_ns is None or len(view["t"]) == 0:
        return [], None
    if entries is not None:
        view = with_entries(view, entries)
    k = int(np.searchsorted(view["t"], from_ns, side="left"))
    part = {key: view[key][k:] for key in ("t", "px", "rsi", "prev", "sess")}
    if len(part["t"]) == 0:
        return [], None
    closed, still = bt.simulate(ticker, part, block=None if block is None else block[k:])
    if still:
        still = dict(still)
        still["mark_t"] = int(part["t"][-1])
        still["mark_px"] = float(part["px"][-1])
        still["ledger_pct"] = (still["mark_px"] / still["entry_px"] - 1.0) * 100.0
    return closed, still


# ── what the bots themselves wrote down ──────────────────────────────────────
_BLOCKED = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ .*Entry blocked")


def blocked_ticks(log_path, since_ns=0):
    """
    The moments a bot logged an entry it was not allowed to take, as UTC
    nanoseconds, oldest first. The log's clock is this machine's local time.
    """
    out = []
    try:
        with open(log_path, errors="replace") as handle:
            for line in handle:
                found = _BLOCKED.match(line)
                if not found:
                    continue
                local = datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S")
                ns = int(local.astimezone(timezone.utc).timestamp()) * NS_SEC
                if ns >= since_ns:
                    out.append(ns)
    except OSError:
        return None
    return np.array(sorted(out), dtype=np.int64)


def matched(entry_ns, others, window_sec=MATCH_WINDOW_SEC):
    """Is one of the sorted moments in `others` within the window of this one?"""
    if others is None or len(others) == 0:
        return False
    k = int(np.searchsorted(others, entry_ns))
    near = [abs(int(others[j]) - entry_ns) for j in (k - 1, k) if 0 <= j < len(others)]
    return min(near) <= window_sec * NS_SEC


def price_gaps(view, signal_csv, since_ns=0):
    """
    Percent gaps between the price the bot recorded and the replay's price
    for the moment the bot was looking at, one per signal-log row since
    `since_ns`.
    """
    out = []
    try:
        with open(signal_csv, newline="") as handle:
            rows = list(csv.DictReader(handle))
    except OSError:
        return out
    t = view["t"]
    for row in rows:
        try:
            when, seen = to_ns(row["timestamp"]), float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if when < since_ns or len(t) == 0:
            continue
        k = int(seen_index(view, when))
        if k < 0 or seen <= 0:
            continue
        out.append((float(view["px"][k]) / seen - 1.0) * 100.0)
    return out


# ── putting it together ──────────────────────────────────────────────────────
def bot_view(series, sessions):
    """
    The bot's view of one ticker. `series` is (times, adjusted prices) or
    (times, adjusted prices, unadjusted prices): the RSI comes from the
    adjusted ones and the price from the unadjusted ones when they are given.
    """
    ts, adjusted = series[0], series[1]
    view = bt.bot_view(ts, adjusted, sessions)
    if len(series) > 2 and series[2] is not None:
        view["px"] = bt.bot_view(ts, series[2], sessions)["px"]
    view["known"] = known_at(view, sessions)
    return view


def build(reg, minutes, sessions, market_closes, ledgers, opens, log_dir=None):
    """
    Everything the report prints, from data already in hand. `minutes` is
    {ticker: (time ns array, adjusted prices[, unadjusted prices])};
    `sessions` is [(date, open ns, close ns)] from the start on. Without
    `log_dir` the replay finds every entry itself.
    """
    start = start_ns(reg)
    days = int(reg["config"]["trend_gate"]["days"])
    cooldown_ns = int(float(reg["config"]["cooldown_hours_after_loss"]) * bt.NS_HOUR)
    gate = gate_by_session(sessions, market_closes, days)

    result = {"start": start, "sessions": [(s[0], bool(b)) for s, b in zip(sessions, gate)],
              "no_gate": [], "no_gate_open": [], "with_gate": [], "with_gate_open": [],
              "own": [], "own_open": [],
              "held_at_start": [], "price_gaps": [], "logs_read": 0, "last_bar": 0,
              "real_closed": 0, "real_open": 0, "blocked_ticks": 0}

    for ticker in reg["symbols"]:
        rows = ledgers.get(ticker, [])
        result["real_closed"] += sum(
            1 for r in rows if r.get("entry_time") and to_ns(r["entry_time"]) >= start)
        if ticker in opens and to_ns(opens[ticker]) >= start:
            result["real_open"] += 1

        series = minutes.get(ticker)
        if series is None or len(series[0]) == 0:
            continue
        view = bot_view(series, sessions)
        if len(view["t"]) == 0:
            continue
        block = gate[view["sess"]]
        result["last_bar"] = max(result["last_bar"], int(view["t"][-1]))
        free = free_from(rows, opens.get(ticker), start, cooldown_ns)
        if free is None or free > start:
            result["held_at_start"].append((ticker, free))

        own = own_entries(view)
        ticks = None
        if log_dir:
            ticks = blocked_ticks(os.path.join(log_dir, f"stock_{ticker.lower()}.log"), start)
            result["price_gaps"] += price_gaps(
                view, os.path.join(log_dir, f"signal_log_stock-{ticker.lower()}.csv"), start)
        if ticks is not None:
            # Gate shut: where the bot itself logged a blocked entry.
            # Gate open: where the replay's RSI says buy.
            result["logs_read"] += 1
            result["blocked_ticks"] += len(ticks)
            logged = logged_entries(view, ticks)
            entries = logged | (own & ~block)
        else:
            logged = np.zeros(len(own), dtype=bool)
            entries = own

        # The replay finding every entry itself: the check on the above.
        closed, still = replay(ticker, view, free)
        result["own"] += closed
        if still:
            result["own_open"].append(still)
        own_times = np.array(sorted(x["entry_t"] for x in closed + ([still] if still else [])),
                             dtype=np.int64)

        closed, still = replay(ticker, view, free, entries=entries)
        for trade in closed + ([still] if still else []):
            # The look at the open and the first bar can share a time, so an
            # entry time can name two moments of the view; either will do.
            k = min(int(np.searchsorted(view["t"], trade["entry_t"], side="left")), len(block) - 1)
            trade["gate_blocked"] = bool(block[k])
            trade["from_log"] = bool(logged[k:k + 2].any()) if ticks is not None else False
            trade["own_agrees"] = matched(trade["entry_t"], own_times)
        result["no_gate"] += closed
        if still:
            result["no_gate_open"].append(still)

        closed, still = replay(ticker, view, free, block)
        result["with_gate"] += closed
        if still:
            result["with_gate_open"].append(still)

    for key in ("no_gate", "no_gate_open", "with_gate", "with_gate_open", "own", "own_open"):
        result[key].sort(key=lambda x: (x["entry_t"], x["ticker"]))
    return result


def tally(trades, usd=None):
    """Count, wins, dollars and profit factor at the ledger's own prices."""
    usd = bt.USD if usd is None else usd
    pct = [t["ledger_pct"] for t in trades]
    gains = sum(p for p in pct if p > 0)
    losses = -sum(p for p in pct if p <= 0)
    return {
        "n": len(pct), "wins": sum(1 for p in pct if p > 0),
        "usd": sum(pct) / 100.0 * usd,
        "usd_after_slippage": sum(t.get("pct", t["ledger_pct"]) for t in trades) / 100.0 * usd,
        "pf": (gains / losses) if losses > 0 else None,
    }


# ── printing ─────────────────────────────────────────────────────────────────
def _et(ns, fmt="%m-%d %H:%M"):
    return pd.Timestamp(ns, tz="UTC").tz_convert(NEW_YORK).strftime(fmt)


def _money(value):
    return f"{'-' if value < 0 else '+'}${abs(value):.2f}"


def _source(trade):
    return "bot log" if trade["from_log"] else "replay"


def render(result, name="stocks v5"):
    out = []
    say = out.append
    sessions = result["sessions"]
    off = [s for s, blocked in sessions if blocked]
    say(f"Shadow ledger: {name} with the trend gate off")
    say("A replay of the bots' rule on one-minute bars. Not trades, and no part of v5's result.")
    say("")
    say(f"  From {_et(result['start'], '%Y-%m-%d %H:%M')} ET to the last bar at "
        f"{_et(result['last_bar'], '%Y-%m-%d %H:%M') if result['last_bar'] else 'n/a'} ET.")
    say(f"  Sessions: {len(sessions)}. Gate shut on {len(off)} of them"
        + (f", open on {', '.join(s for s, b in sessions if not b)}." if len(off) < len(sessions) else "."))
    for ticker, free in result["held_at_start"]:
        say(f"  {ticker} was holding a position from before the start: "
            + ("still is, so it is left out." if free is None
               else f"free to enter from {_et(free)} ET."))
    say("")

    closed, still = result["no_gate"], result["no_gate_open"]
    t = tally(closed)
    say(f"  Real bots (gate on)      {result['real_closed']} closed, {result['real_open']} open")
    say(f"  Replay with the gate     {len(result['with_gate'])} closed, "
        f"{len(result['with_gate_open'])} open   (should match the line above)")
    line = (f"  Replay with no gate      {t['n']} closed, {len(still)} open")
    say(line)
    say("")
    if t["n"]:
        pf = "n/a (no losses)" if t["pf"] is None else f"{t['pf']:.2f}"
        say(f"  Closed, no gate: {t['wins']} of {t['n']} won, {_money(t['usd'])} at ${bt.USD:.0f} a trade, "
            f"profit factor {pf}.")
        say(f"  The same after {bt.SLIPPAGE * 100:.2f}% slippage a side: {_money(t['usd_after_slippage'])}.")
    if still:
        unreal = sum(p["ledger_pct"] for p in still) / 100.0 * bt.USD
        say(f"  Open, no gate: {len(still)}, {_money(unreal)} at the last bar. Not closed, so not a result.")
    if not t["n"] and not still:
        say("  The rule made no entry in this period with or without the gate.")
    say("")

    if closed:
        say("  Closed trades, no gate (times ET)")
        say("    ticker  entered       at        left          at        result   $        gate   entry from  exit")
        for x in closed:
            say(f"    {x['ticker']:<6}  {_et(x['entry_t'])}  {x['entry_px']:>9.2f}  "
                f"{_et(x['exit_t'])}  {x['exit_px']:>9.2f}  {x['ledger_pct']:>+6.2f}%  "
                f"{_money(x['ledger_pct'] / 100.0 * bt.USD):>7}  "
                f"{'shut' if x['gate_blocked'] else 'open':<5}  {_source(x):<10}  "
                f"{EXIT_WORDS.get(x['why'], x['why'])}")
        say("")
    if still:
        say("  Still open, no gate (times ET)")
        say("    ticker  entered       at        last bar      at        so far   $        gate   entry from")
        for x in still:
            say(f"    {x['ticker']:<6}  {_et(x['entry_t'])}  {x['entry_px']:>9.2f}  "
                f"{_et(x['mark_t'])}  {x['mark_px']:>9.2f}  {x['ledger_pct']:>+6.2f}%  "
                f"{_money(x['ledger_pct'] / 100.0 * bt.USD):>7}  "
                f"{'shut' if x['gate_blocked'] else 'open':<5}  {_source(x):<10}")
        say("")

    say("  How close the replay is to the bots")
    entries = closed + still
    if result["logs_read"]:
        from_log = sum(1 for x in entries if x["from_log"])
        say(f"    Bot logs read: {result['logs_read']}, holding {result['blocked_ticks']} blocked-entry lines "
            f"since the start. {from_log} of the {len(entries)} entries above are taken from them.")
    else:
        say("    No bot logs were read: every entry above is the replay's own.")
    own, own_open = result["own"], result["own_open"]
    o = tally(own)
    agree = sum(1 for x in entries if x["own_agrees"])
    say(f"    Run again with the replay finding every entry itself: {o['n']} closed, {len(own_open)} open, "
        f"{_money(o['usd'])} closed.")
    if entries:
        say(f"    It puts an entry within {MATCH_WINDOW_SEC // 60} minutes of {agree} of the {len(entries)} above.")
    gaps = [abs(g) for g in result["price_gaps"]]
    if gaps:
        same = sum(1 for g in gaps if g < 0.005)
        say(f"    Price: the bots recorded {len(gaps)} prices since the start. The replay has the same "
            f"price (within 0.005%) for {same} of them; the largest gap is {max(gaps):.3f}%.")
    say("")
    say("  Read with care")
    say("    Prices are the signal's, as in the real ledger; nothing was bought or sold.")
    say("    Entries while the gate was shut are the bots' own logged signals; every exit is the replay's.")
    say("    Times are the one-minute bar a decision was made on; the bot's own tick is about a minute later.")
    say(f"    Twelve tickers count as about {bt.EFFECTIVE_SYMBOLS} independent ones, so "
        f"{t['n']} closed is about {t['n'] * bt.EFFECTIVE_SYMBOLS / len(bt.TICKERS):.0f} trades' worth of evidence.")
    say("    v5 is judged on its own ledger at its stop. This is context for that, not a second verdict.")
    return "\n".join(out)


def csv_rows(result):
    rows = []
    for x in result["no_gate"] + result["no_gate_open"]:
        done = "exit_t" in x
        rows.append({
            "ticker": x["ticker"],
            "entry_time": pd.Timestamp(x["entry_t"], tz="UTC").isoformat(),
            "exit_time": pd.Timestamp(x["exit_t"], tz="UTC").isoformat() if done else "",
            "entry_price": round(x["entry_px"], 4),
            "exit_price": round(x["exit_px"], 4) if done else "",
            "exit_reason": EXIT_WORDS.get(x["why"], x["why"]) if done else "",
            "gross_pct": round(x["ledger_pct"], 4) if done else "",
            "pnl_usd": round(x["ledger_pct"] / 100.0 * bt.USD, 4) if done else "",
            "gate_at_entry": "shut" if x["gate_blocked"] else "open",
            "entry_from": _source(x),
            "mode": "SHADOW",
        })
    return rows


def refuse_live_name(path):
    """Stop if the file name is one that is read as a real ledger."""
    name = os.path.basename(path)
    for pattern in LIVE_LEDGER_PATTERNS:
        if fnmatch.fnmatch(name, pattern):
            raise SystemExit(
                f"  Will not write the shadow ledger to {name}: files named {pattern} "
                f"are read as real trades by the dashboard and the reports.")


def write_csv(result, path):
    refuse_live_name(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(csv_rows(result))


# ── fetching ─────────────────────────────────────────────────────────────────
def fetch(reg, now=None):
    """Bars, sessions and the market's daily closes from Alpaca, read only."""
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetCalendarRequest
    from utils.alpaca_http import with_timeout

    key, secret = bt._keys()
    if not key or not secret:
        raise SystemExit("  ALPACA_API_KEY / ALPACA_SECRET_KEY not set; this report needs them to read bars.")
    data = with_timeout(StockHistoricalDataClient(key, secret))
    trading = with_timeout(TradingClient(key, secret, paper=True))

    now = now or datetime.now(timezone.utc)
    started = pd.Timestamp(reg["started"], tz="UTC").to_pydatetime()
    market = reg["config"]["trend_gate"]["symbol"]
    days = int(reg["config"]["trend_gate"]["days"])

    def bars(symbol, frame, lo, hi, adjustment=Adjustment.ALL):
        df = data.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=frame, start=lo, end=hi,
            adjustment=adjustment, feed=DataFeed.IEX)).df
        if df is None or df.empty:
            return None
        if isinstance(df.index, pd.MultiIndex):
            df = df.xs(symbol, level=0)
        df = df.sort_index()
        return df[~df.index.duplicated()]

    minutes = {}
    lo = started - timedelta(days=WARMUP_DAYS)
    for ticker in reg["symbols"]:
        adjusted = bars(ticker, TimeFrame.Minute, lo, now)
        unadjusted = bars(ticker, TimeFrame.Minute, lo, now, Adjustment.RAW)
        if adjusted is None or unadjusted is None:
            minutes[ticker] = (np.array([], dtype=np.int64), np.array([]), np.array([]))
            continue
        # The same bars priced two ways; keep only minutes present in both.
        both = adjusted[["close"]].join(unadjusted[["close"]], how="inner",
                                        lsuffix="_adjusted", rsuffix="_raw")
        minutes[ticker] = (bt._ns(both.index),
                           both["close_adjusted"].to_numpy(dtype=float),
                           both["close_raw"].to_numpy(dtype=float))

    calendar = trading.get_calendar(GetCalendarRequest(
        start=started.date(), end=market_gate.new_york_date(now)))
    sessions = []
    for day in calendar:
        opened = pd.Timestamp(day.open).tz_localize(NEW_YORK).tz_convert("UTC")
        closed = pd.Timestamp(day.close).tz_localize(NEW_YORK).tz_convert("UTC")
        sessions.append((str(day.date), int(opened.value), int(closed.value)))

    daily = bars(market, TimeFrame.Day, now - timedelta(days=days * 3 + 30 + WARMUP_DAYS), now)
    stamps = pd.DatetimeIndex(daily.index).tz_convert(NEW_YORK)
    closes = [(stamp.date(), float(close)) for stamp, close in zip(stamps, daily["close"])]
    return {"minutes": minutes, "sessions": sessions, "market_closes": closes,
            "fetched": now.isoformat()}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--registration", default=REGISTRATION)
    parser.add_argument("--csv", default="", help="also write the shadow trades here")
    parser.add_argument("--snapshot", default="",
                        help="read the bars from this file if it exists, else fetch and save them there")
    parser.add_argument("--root", default=HERE,
                        help="folder holding the bots' ledgers, state files and logs/")
    args = parser.parse_args(argv)

    reg = registration(args.registration)
    wrong = rule_mismatches(reg)
    if wrong:
        raise SystemExit("  The replay's rule is not the sealed one; nothing was run.\n    "
                         + "\n    ".join(wrong))
    if args.csv:
        refuse_live_name(args.csv)

    if args.snapshot and os.path.exists(args.snapshot):
        with open(args.snapshot, "rb") as handle:
            got = pickle.load(handle)
    else:
        got = fetch(reg)
        if args.snapshot:
            os.makedirs(os.path.dirname(os.path.abspath(args.snapshot)), exist_ok=True)
            with open(args.snapshot, "wb") as handle:
                pickle.dump(got, handle)

    result = build(reg, got["minutes"], got["sessions"], got["market_closes"],
                   real_trades(args.root), real_open(args.root),
                   log_dir=os.path.join(args.root, "logs"))
    print()
    print(render(result, name=reg.get("name", "stocks v5")))
    print(f"\n  Bars fetched {got.get('fetched', 'unknown')}.")
    if args.csv:
        write_csv(result, args.csv)
        print(f"  Shadow trades written to {args.csv}.")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
