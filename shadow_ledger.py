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
  * a bot only logs a blocked entry on a tick where it is running and holds
    nothing, so no line means no signal only where its log shows such a
    tick. Where it shows none (bot down, bot holding a position, log missing
    or cut short) the replay's own signal is used, and the report says where;
  * prices are the unadjusted ones the bots saw and booked; the RSI is worked
    out on dividend-adjusted bars, as the bots' is. (One price is not the
    unadjusted one: on the morning a dividend takes effect, a bot's first
    look of the day is on yesterday's last print already adjusted for it);
  * the RSI's average is started again at the first hourly bar a bot would
    have fetched (the last 380 hours), as the bots' is, not carried on from
    the first bar on file, and it is checked against the RSI the bots logged:
    if the two disagree no ledger is printed;
  * no decision is made on the bar of a session's last minute: it finishes
    at the close, when no bot is looking, and reaches the bots next morning;
  * the replay's prices are compared with the prices the bots recorded, each
    bot's startup banner is compared with the sealed settings, and the whole
    thing is run a second time with the replay finding every entry itself, as
    a check on the first.

It stops, printing no ledger, rather than replay something else: if its rule
is not the sealed one, if its RSI is not the RSI the bots logged, if a bot's
log was written on another clock, if the market's closes do not reach back
far enough to work out a session's gate, or if --root is not the folder the
bots run in.

    .venv/bin/python shadow_ledger.py
    .venv/bin/python shadow_ledger.py --csv scratch/shadow_ledger.csv
    .venv/bin/python shadow_ledger.py --snapshot scratch/shadow_2026-11-27.pkl

--snapshot keeps the bars a run was made from, so the same figures can be
printed again: what the bots wrote down after those bars were fetched is left
out. Without it every run fetches fresh bars, and today's are still moving.
"""
import argparse
import csv
import fnmatch
import glob
import json
import os
import pickle
import re
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import backtest_regime_gate as bt  # noqa: E402
from utils import market_gate  # noqa: E402

REGISTRATION = os.path.join(HERE, "experiments", "2026-11-stocks-mean-reversion-v5.json")
WARMUP_DAYS = 45            # calendar days of bars before the start, to settle the RSI
MATCH_WINDOW_SEC = 300      # two entries this close in time are called the same entry
# A bot's tick, holding nothing, answers for the bars that came into view
# within this many seconds of it. The loop runs slightly slower than the bars,
# so a running bot steps over a bar now and then and never sees a session's
# last one. Measured on the twelve logs, 2026-11-17 to 11-27: no two ticks in
# a session more than 66 seconds apart (34,998 gaps), and none of the 238
# bars stepped over more than 60 seconds from a tick. 90 leaves room for a
# slow tick; a bot silent for more than three minutes leaves bars nobody
# answers for.
COVER_SEC = 90
NS_SEC = 1_000_000_000
NS_MIN = 60 * NS_SEC
NEW_YORK = "America/New_York"
LOG_ZONE = NEW_YORK         # the clock the bots' text logs are written on: their machine's
CLOSE_SLACK_SEC = 300       # a tick begun before the close can be logged a little after it

# The bots' RSI is not one Wilder average carried on from the first bar on
# file. On every tick stock_bot.py fetches the hourly bars of the last
# 2 * (STOCK_CANDLE_BARS + long SMA window + 10) hours and starts the average
# again at the first of them (fetch_bars; its tail(n) never binds, a session
# has seven to nine hourly bars). Both settings live in .env, which this
# report does not read. 380 = 2 * (150 + 30 + 10) is the window the bots' own
# logged RSI fits: on 2026-11-27, 35,034 of 35,094 ticks within 0.1, against
# 88% at 378 hours, 79% at 382 and 53% with no window at all. Every run that
# has bot logs is held to that (rsi_mismatches), so a changed setting stops
# the report instead of quietly replaying another RSI.
BOT_WINDOW_HOURS = 380
RSI_TOLERANCE = 0.1         # the bots log their RSI to one decimal place
# The share of one bot's logged RSI the replay must come that close to. On the
# same day the worst ticker on the right window had 99.4%, and the best ticker
# on a window two hours out had 95.9%; 98% sits between them.
RSI_MUST_AGREE = 0.98
# Ticks a bot may miss by whatever the share (see rsi_mismatches). The 2% rule
# takes over at 500 ticks, a session and a third. Under that the honest misses
# come in runs: of 29 session opens from 2026-10-19 tried as a start, an
# allowance of 2 would have refused a correct report after 13 of them and 10
# after 2. The price is paid inside those 500 ticks: every bot on a window an
# hour out was still stopped after each of the 29 starts, but minutes later
# than at 2 (8 at the median, 17 at worst), and one bot alone on another
# window can pass for its whole first session (META on 720 hours from v5's
# start: stopped at 2 from 09:48 that day, at 10 not until 09:37 the next).
RSI_MAY_MISS = 10

# Names the bots, the dashboard, the observer and the reports read as real
# trades, state or signals. The shadow ledger must never be written where one
# of them would pick it up.
LIVE_LEDGER_PATTERNS = ("completed_trades*", "trades.csv", "trades_dry.csv",
                        "state.json*", "state_*.json*", "signal_log_*",
                        "order_journal_*", "fcr_signals_*", "observer.jsonl")
# Folders that hold an order-sending bot's own files; everything in them is
# taken as that bot's.
LIVE_FOLDERS = ("broker_paper", "live")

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
    replayed = {"rsi_period": bt.RSI_PERIOD, "oversold": bt.OVERSOLD, "overbought": bt.OVERBOUGHT,
                "stop_loss_pct": bt.STOP_LOSS, "take_profit_pct": bt.TAKE_PROFIT,
                "trailing_stop_pct": bt.TRAIL, "trailing_activation_pct": bt.TRAIL_ACTIVATION,
                "cooldown_hours_after_loss": bt.COOLDOWN_HOURS, "trade_amount_usd": bt.USD}
    pairs = [(name, cfg.get(name), mine) for name, mine in replayed.items()]
    pairs += [("trend_gate.days", gate.get("days"), bt.TREND_DAYS),
              ("trend_gate.symbol", gate.get("symbol"), bt.MARKET)]
    out = []
    for name, sealed, replayed in pairs:
        same = (sealed == replayed if isinstance(replayed, str)
                else sealed is not None and float(sealed) == float(replayed))
        if not same:
            out.append(f"{name}: sealed {sealed!r}, replay {replayed!r}")
    return out


def to_ns(stamp):
    """
    An ISO time as UTC nanoseconds. A time with no zone is taken as UTC. A
    blank or missing time is an error like any other that cannot be read:
    pandas would otherwise hand back its "no time", the earliest moment there is.
    So is a year too far off to count in nanoseconds.
    """
    ts = pd.Timestamp(stamp)
    if ts is pd.NaT:
        raise ValueError(f"not a time: {stamp!r}")
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    try:
        return int(ts.value)
    except OverflowError:
        raise ValueError(f"not a time: {stamp!r}") from None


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


def closes_wanted_from(started, days):
    """
    The first day of the market's daily closes to ask for. The first session
    is the one that needs the oldest closes: `days` completed ones before the
    start. So this is measured back from the start, which never moves, and not
    from the day of the run: a window that slides with the run date drops the
    early sessions' closes once the experiment has run long enough. Three
    calendar days a session and a month over is far more than weekends and
    holidays take.
    """
    return started - timedelta(days=days * 3 + 30)


def gate_unknown(sessions, market_closes, days):
    """
    The sessions whose gate cannot be worked out from these closes: fewer
    than `days` completed ones before them. gate_by_session calls them shut,
    which is right for a bot that could not read the market and wrong for a
    report that was handed too short a history.
    """
    return [name for name, _, _ in sessions
            if len(market_gate.completed_closes(market_closes, date.fromisoformat(name))) < days]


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
    """
    {ticker: entry time} for positions the simulated bots hold now. Stops
    if one of them has no entry time or one that cannot be read: when that
    ticker was free to enter would be a guess. A bot writes the time as
    text; a number would be read as a moment in 1970.
    """
    out = {}
    for path in sorted(glob.glob(os.path.join(root, "state_stock_*_paper.json"))):
        try:
            with open(path) as handle:
                state = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(state, dict) and state.get("position") == "LONG":
            ticker = os.path.basename(path)[len("state_stock_"):-len("_paper.json")].upper()
            entered = state.get("entry_time")
            try:
                if not isinstance(entered, str):
                    raise TypeError("not text")
                to_ns(entered)
            except (TypeError, ValueError):
                raise SystemExit(
                    f"  {os.path.basename(path)} holds a position whose entry time cannot be read "
                    f"({entered!r}), so there is no telling when {ticker} was free; "
                    f"nothing was run.")
            out[ticker] = entered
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


def as_of(rows, open_entry, until):
    """
    A ticker's ledger rows and open position as they stood at `until`, the
    moment the bars end. A trade entered later is not there yet, and one
    closed later was still open then. None for `until` changes nothing.
    """
    if until is None:
        return rows, open_entry
    if open_entry and to_ns(open_entry) > until:
        open_entry = None
    kept = []
    for row in rows:
        try:
            entered, left = to_ns(row["entry_time"]), to_ns(row["exit_time"])
        except (KeyError, TypeError, ValueError):
            kept.append(row)
            continue
        if entered > until:
            continue
        if left > until:
            open_entry = row["entry_time"]
        else:
            kept.append(row)
    return kept, open_entry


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


def looked_at(view, sessions):
    """
    The view without the moments no bot ever decided on. A bot looks only
    while its market is open, and a bar is seen a minute after it starts, so
    the bar that starts in a session's last minute is first there to be seen
    at the close, when the bot has stopped looking. What happened in that
    minute reaches the bot the next morning, in the look it takes at the
    open and at that look's price. Measured against the bots' logs: over
    twelve bots and eight sessions no tick came at or after a close.

    Every array of the view loses the same moments, because bt.simulate walks
    them by index: the replay can then neither enter nor leave there. The RSI
    is not touched: that minute's price still closes its hourly bar.
    """
    if len(view["t"]) == 0:
        return view
    closes = np.array([s[2] for s in sessions], dtype=np.int64)
    keep = view["known"] < closes[view["sess"]]
    return {key: value[keep] for key, value in view.items()}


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


def covered_by_log(view, flat, held=None, reach_sec=COVER_SEC):
    """
    Mark the view's moments the bot's log answers for: did the rule want in
    here or not. `flat` and `held` are the bot's ticks holding nothing and
    holding a position.

    A bot logs "Entry blocked" on every tick it holds nothing and the rule
    wants in, so no line means no signal at the moments it was looking at on
    such a tick, and at the few it stepped over between two of them (any that
    came into view within `reach_sec` of one). Nothing can be read from a
    moment it looked at while holding a position, or from one with no tick
    near it: the bot was down, or the log does not hold that stretch.
    """
    known = view.get("known")
    if known is None:
        known = view["t"]
    if flat is None or len(flat) == 0 or len(known) == 0:
        return np.zeros(len(known), dtype=bool)
    flat = np.asarray(flat)
    after = np.searchsorted(flat, known)
    apart = np.minimum(np.abs(known - flat[np.maximum(after - 1, 0)]),
                       np.abs(flat[np.minimum(after, len(flat) - 1)] - known))
    near = apart <= reach_sec * NS_SEC
    return (logged_entries(view, flat) | near) & ~logged_entries(view, held)


def replay(ticker, view, from_ns, block=None, entries=None):
    """
    The bot's decisions from `from_ns` on. Returns (closed trades, open
    position or None). `block` marks the moments an entry is refused; None is
    no gate. `entries` replaces the replay's own entry signal.

    `from_ns` is a time on the bot's clock, and a bot sees a bar a minute
    after the bar's own time, so the cut is made on when a moment was seen:
    the first entry can be at the first moment seen after `from_ns`. The
    moment the bot was still looking at then is allowed only if `entries`
    asks for it; the caller answers for the bot having ticked on it at or
    after `from_ns`. A view with no "known" times is cut on its bar times.
    """
    if from_ns is None or len(view["t"]) == 0:
        return [], None
    if entries is not None:
        view = with_entries(view, entries)
    if view.get("known") is None:
        first = int(np.searchsorted(view["t"], from_ns, side="left"))
    else:
        first = int(seen_index(view, from_ns)) + 1
        if entries is not None and first > 0 and entries[first - 1]:
            first -= 1
    # Refused rather than cut off, so a trade's entry_i is the view's index.
    early = np.arange(len(view["t"])) < first
    closed, still = bt.simulate(ticker, view, block=early if block is None else block | early)
    if still:
        # Marked at the last price in hand, whether or not a bot decided on it.
        mark_t, mark_px = (view.get("last") or (int(view["t"][-1]), float(view["px"][-1])))[:2]
        still = {**still, "mark_t": mark_t, "mark_px": mark_px}
        still["ledger_pct"] = (still["mark_px"] / still["entry_px"] - 1.0) * 100.0
    return closed, still


# ── what the bots themselves wrote down ──────────────────────────────────────
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ ")
_RSI = re.compile(r"\bRSI=(\d+(?:\.\d+)?)\[")
# What a bot prints of its own settings each time it starts.
_PRINTED = (
    (re.compile(r"Strategy: (\S+)"), ("strategy",)),
    (re.compile(r"RSI (\d+)/(\d+) \| SL=([\d.]+)% \| TP=([\d.]+)%"),
     ("oversold", "overbought", "stop_loss_pct", "take_profit_pct")),
    (re.compile(r"Trade size: \$([\d.]+)"), ("trade_amount_usd",)),
    (re.compile(r"Trend gate: no new entry while (\S+)'s last close is below its (\d+)-session average"),
     ("trend_gate.symbol", "trend_gate.days")),
)


def read_bot_log(log_path, since_ns=0, until_ns=None):
    """
    What one bot wrote in its text log from `since_ns` to `until_ns`, as UTC
    nanoseconds, oldest first. None if the log cannot be read.

      blocked       the ticks it logged an entry it was not allowed to take
      flat          the ticks it logged its indicators while holding nothing
      held          the ticks it logged them while holding a position
      rsi_at, rsi   every tick that printed an RSI, and that RSI
      starts        one {setting: text as printed} for each startup banner
                    that covers the period: the last before it, each one in it
      volume_refused   buys its volume filter refused, a filter that is not
                    in the registration and is not replayed

    The log's clock is the bots' machine's, which keeps New York time; it is
    read as that whatever zone this report runs in.
    """
    clock = ZoneInfo(LOG_ZONE)

    def wall(ns):                                # as the log stamps it; stamps sort as text
        return pd.Timestamp(ns, tz="UTC").tz_convert(LOG_ZONE).strftime("%Y-%m-%d %H:%M:%S")

    first, last = wall(since_ns), (None if until_ns is None else wall(until_ns))
    starts, banner, volume_refused = [], None, 0
    # No clock is more than a day from UTC, so a line dated before this is too
    # old whatever the zone. Most of a long log is, and is skipped unread.
    oldest = (datetime.fromtimestamp(since_ns // NS_SEC, timezone.utc)
              - timedelta(days=1)).strftime("%Y-%m-%d")
    blocked, flat, held, rsi = [], [], [], []
    try:
        with open(log_path, errors="replace") as handle:
            for line in handle:
                if "Stock Trading Bot" in line:
                    banner = None
                    if last is None or line[:19] <= last:
                        if line[:19] < first:
                            starts = []          # an earlier start: only the last one still holds
                        banner = {"at": line[:19]}
                        starts.append(banner)
                    continue
                if banner is not None:
                    if "=====" in line:          # the rule that ends a banner
                        banner = None
                        continue
                    for pattern, names in _PRINTED:
                        found = pattern.search(line)
                        if found:
                            banner.update(zip(names, found.groups()))
                if line[:10] < oldest:
                    continue
                refused, ticked = "Entry blocked" in line, "Indicators |" in line
                volume = "BUY blocked: volume" in line
                stamp = _STAMP.match(line) if refused or ticked or volume else None
                if not stamp:
                    continue
                local = datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M:%S")
                ns = int(local.replace(tzinfo=clock).timestamp()) * NS_SEC
                if ns < since_ns or (until_ns is not None and ns > until_ns):
                    continue
                if volume:
                    volume_refused += 1
                    continue
                if refused:
                    blocked.append(ns)
                    continue
                if "Position: NONE" in line:
                    flat.append(ns)
                elif "Position: " in line:
                    held.append(ns)
                value = _RSI.search(line)
                if value:
                    rsi.append((ns, float(value.group(1))))
    except OSError:
        return None
    rsi.sort()
    return {"blocked": np.array(sorted(blocked), dtype=np.int64),
            "flat": np.array(sorted(flat), dtype=np.int64),
            "held": np.array(sorted(held), dtype=np.int64),
            "rsi_at": np.array([ns for ns, _ in rsi], dtype=np.int64),
            "rsi": np.array([value for _, value in rsi], dtype=float),
            "starts": starts, "volume_refused": volume_refused}


def refuse_misread_log(ticker, ticks, sessions):
    """
    Stop if a blocked-entry line falls outside market hours. A bot logs one
    only while the market is open, so a line anywhere else means the log was
    not written on the clock it is read on, and every entry taken from it
    would be hours out. Lines after the last session are left alone: that is
    a log newer than the bars, not a wrong clock.
    """
    if ticks is None or len(ticks) == 0 or not sessions:
        return
    opens = np.array([s[1] for s in sessions], dtype=np.int64)
    closes = np.array([s[2] for s in sessions], dtype=np.int64) + CLOSE_SLACK_SEC * NS_SEC
    k = np.searchsorted(opens, ticks, side="right") - 1
    out = ticks[((k < 0) | (ticks > closes[np.maximum(k, 0)])) & (ticks <= closes[-1])]
    if len(out):
        raise SystemExit(
            f"  {ticker}'s log has {len(out)} blocked-entry lines outside market hours, the first at "
            f"{_et(int(out[0]), '%Y-%m-%d %H:%M')} ET.\n"
            f"    A bot logs one only while the market is open, so that log was not written on "
            f"{LOG_ZONE} time, which is how it is read. Nothing was run.")


def matched(entry_ns, others, window_sec=MATCH_WINDOW_SEC):
    """Is one of the sorted moments in `others` within the window of this one?"""
    if others is None or len(others) == 0:
        return False
    k = int(np.searchsorted(others, entry_ns))
    near = [abs(int(others[j]) - entry_ns) for j in (k - 1, k) if 0 <= j < len(others)]
    return min(near) <= window_sec * NS_SEC


def rsi_check(view, when, logged):
    """
    (ticks compared, ticks where the replay's RSI for the moment the bot was
    looking at is within RSI_TOLERANCE of the RSI the bot logged). A tick
    logged after the view's last bar is left out: the bot was looking at bars
    this run does not have.
    """
    if len(when) == 0 or len(view["t"]) == 0:
        return 0, 0
    known = view.get("known")
    if known is None:
        known = view["t"]
    k = seen_index(view, when)
    use = (k >= 0) & (when < known[-1] + NS_MIN)
    gap = np.abs(view["rsi"][k[use]] - logged[use])
    return int(use.sum()), int((gap <= RSI_TOLERANCE + 1e-9).sum())


def rsi_mismatches(result):
    """
    The tickers whose logged RSI the replay does not reproduce. Empty when
    every one does, or when nothing was logged to compare. Each ticker is
    judged alone, since a bot can be given its own long SMA window. The few
    honest misses are ticks logged in the second a new bar arrived, or on a
    stale bar after the hour turned; a ticker is allowed RSI_MAY_MISS of them
    however few ticks it has, so the first minutes of a run cannot stop it.
    """
    return [f"{ticker}: {close} of {n} logged RSI values within {RSI_TOLERANCE} of the replay's"
            for ticker, n, close in result["rsi_check"]
            if n - close > max(RSI_MAY_MISS, (1 - RSI_MUST_AGREE) * n)]


def price_gaps(view, signal_csv, since_ns=0, until_ns=None):
    """
    Percent gaps between the price the bot recorded and the replay's price
    for the moment the bot was looking at, one per signal-log row since
    `since_ns` and no later than `until_ns`.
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
        if until_ns is not None and when > until_ns:
            continue
        k = int(seen_index(view, when))
        if k < 0 or seen <= 0:
            continue
        out.append((float(view["px"][k]) / seen - 1.0) * 100.0)
    return out


def setting_mismatches(reg, starts):
    """
    Where a bot's startup banners differ from the sealed settings, one line
    each. Empty when every banner shows them all. A setting a banner does not
    show at all (a bot started with no gate, say) counts as different.
    """
    cfg = reg.get("config") or {}
    gate = cfg.get("trend_gate") or {}
    sealed = [(name, cfg.get(name)) for name in (
        "strategy", "oversold", "overbought", "stop_loss_pct", "take_profit_pct", "trade_amount_usd")]
    sealed += [("trend_gate.symbol", gate.get("symbol")), ("trend_gate.days", gate.get("days"))]
    out = []
    for begun in starts:
        for name, want in sealed:
            printed = begun.get(name)
            try:
                same = printed == want if isinstance(want, str) else float(printed) == float(want)
            except (TypeError, ValueError):
                same = False
            if not same:
                out.append(f"started {begun['at']}, {name}: sealed {want!r}, bot printed {printed!r}")
    return out


def adjusted_result(view, trade):
    """
    A trade's result in percent at dividend- and split-adjusted prices, if an
    adjustment took effect while it was held. None if none did, or if the view
    has only one set of prices. It is told from the adjusted price over the
    unadjusted one at the entry and at the exit (the last bar in hand if the
    trade is still open): the two differ by more than a cent's rounding only
    when an adjustment fell between them.
    """
    adjusted = view.get("adjusted")
    if adjusted is None:
        return None
    t, px = view["t"], view["px"]

    def moment(when, price):
        # The look at the open and the first bar can share a time; the price tells them apart.
        k = int(np.searchsorted(t, when, side="left"))
        return k + 1 if k + 1 < len(t) and t[k + 1] == when and px[k] != price else k

    a = trade["entry_i"] if "entry_i" in trade else moment(trade["entry_t"], trade["entry_px"])
    if "exit_t" in trade:
        b = moment(trade["exit_t"], trade["exit_px"])
        seen, kept = float(px[b]), float(adjusted[b])
    else:
        _, seen, kept = view.get("last") or (None, float(px[-1]), float(adjusted[-1]))
    cent = 0.01 * (1.0 / px[a] + 1.0 / seen)
    if abs(adjusted[a] / px[a] - kept / seen) <= cent:
        return None
    return (kept / float(adjusted[a]) - 1.0) * 100.0


# ── putting it together ──────────────────────────────────────────────────────
def window_rsi(ts, px, view, hours=None):
    """
    The RSI the way the bots get it: Wilder's average started again at the
    first hourly bar a bot would have fetched at that moment (the bars of the
    last `hours` hours), not carried on from the first bar on file. Returns
    (RSI with the bar in progress, RSI of the bar before it) for every moment
    of the view. The hourly bars and the formula are bt.bot_view's.
    """
    hours = BOT_WINDOW_HOURS if hours is None else hours
    rsi, prev = np.full(len(view["t"]), np.nan), np.full(len(view["t"]), np.nan)
    if len(rsi) == 0:
        return rsi, prev
    bucket = ts // bt.NS_HOUR
    new_bar = np.r_[True, bucket[1:] != bucket[:-1]]
    bar_id = np.cumsum(new_bar) - 1
    bar_start = bucket[new_bar] * bt.NS_HOUR
    hclose = px[np.r_[np.nonzero(new_bar)[0][1:] - 1, len(ts) - 1]]
    delta = np.diff(hclose)                       # delta[i]: from bar i to bar i + 1
    gain, loss = np.where(delta > 0, delta, 0.0), np.where(delta < 0, -delta, 0.0)

    # The one-minute bar each moment shows: its own, or for the look at the
    # open (seen the moment it happens) the last one before it.
    at = np.maximum(np.searchsorted(ts, view["t"], side="left") - (view["known"] == view["t"]), 0)
    done = bar_id[at] - 1                         # the last finished hourly bar
    move = px[at] - hclose[np.maximum(done, 0)]
    # A bot asks for the bars from (now - hours) on, and its now is some
    # seconds after the moment could be seen, so a bar that started exactly
    # `hours` before that has just dropped out.
    first = np.searchsorted(bar_start, view["known"] - hours * bt.NS_HOUR, side="right")

    a = 1.0 / bt.RSI_PERIOD
    for f in np.unique(first):                    # one new first bar an hour, so few of these
        sel = np.nonzero(first == f)[0]
        i = done[sel] - f                         # finished bars after the window's first
        top = max(int(i.max()), 0)
        ag = bt.wilder(np.r_[np.nan, gain[f:f + top]], bt.RSI_PERIOD)
        al = bt.wilder(np.r_[np.nan, loss[f:f + top]], bt.RSI_PERIOD)
        j = np.clip(i, 0, top)
        going = i >= 1                            # the average has a bar behind it
        up = np.where(move[sel] > 0, move[sel], 0.0)
        down = np.where(move[sel] < 0, -move[sel], 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            ag_now = np.where(going, ag[j] * (1 - a) + a * up, up)
            al_now = np.where(going, al[j] * (1 - a) + a * down, down)
            rsi[sel] = np.where((i >= 0) & (al_now > 0), 100 - 100 / (1 + ag_now / al_now), np.nan)
            prev[sel] = np.where(going & (al[j] > 0), 100 - 100 / (1 + ag[j] / al[j]), np.nan)
    return rsi, prev


def bot_view(series, sessions):
    """
    The bot's view of one ticker. `series` is (times, adjusted prices) or
    (times, adjusted prices, unadjusted prices): the RSI comes from the
    adjusted ones and the price from the unadjusted ones when they are given,
    but for the look at the open on the morning an adjustment takes effect,
    which a bot sees on yesterday's print already adjusted.
    The RSI is the bots' (window_rsi), for entries and for the exit alike.
    Only moments a bot looked at are kept (looked_at); "last" is the time,
    price and adjusted price of the last bar in hand, kept or not, to mark an
    open position at. "adjusted" is there when both sets of prices are.
    """
    ts, adjusted = series[0], series[1]
    if len(ts) == 0 or not any(ts[0] < s[2] for s in sessions):
        # Nothing for a bot to look at: no session yet, or no bar until after
        # the last one closed. bt.bot_view cannot build a view of nothing.
        none = np.array([], dtype=np.int64)
        return {"t": none, "px": none.astype(float), "rsi": none.astype(float),
                "prev": none.astype(float), "sess": none, "known": none, "last": None}
    view = bt.bot_view(ts, adjusted, sessions)
    priced = view["px"]
    if len(series) > 2 and series[2] is not None:
        view["adjusted"] = priced           # kept to tell a dividend or split inside a trade
        view["px"] = bt.bot_view(ts, series[2], sessions)["px"]
    view["known"] = known_at(view, sessions)
    if "adjusted" in view:
        # The look at the open is on the last earlier print. On the morning a
        # dividend or split takes effect a bot is handed that print already
        # adjusted for it, so it is priced the way the session's own bars
        # are. Which way that is shows only once the session has a bar.
        look = np.nonzero((view["known"] == view["t"])[:-1])[0]
        look = look[view["sess"][look + 1] == view["sess"][look]]
        was = view["adjusted"][look] / view["px"][look]
        now = view["adjusted"][look + 1] / view["px"][look + 1]
        moved = np.abs(was - now) > 0.01 * (1.0 / view["px"][look] + 1.0 / view["px"][look + 1])
        # A price that is not adjusted comes back untouched, to the last
        # digit. So where every bar of the session is the same both ways,
        # nothing later is mixed in and nothing was rounded: there any
        # difference at the look is an adjustment, however few cents.
        bar = view["known"] != view["t"]
        differ = np.bincount(view["sess"][bar], (view["adjusted"] != view["px"])[bar], len(sessions))
        moved |= differ[view["sess"][look]] == 0
        view["px"][look[moved]] = view["adjusted"][look[moved]] / now[moved]
    view["rsi"], view["prev"] = window_rsi(ts, adjusted, view)
    last = (int(view["t"][-1]), float(view["px"][-1]), float(priced[-1]))
    view = looked_at(view, sessions)
    view["last"] = last
    return view


def opened_by(sessions, when):
    """
    The sessions that had opened by `when`. The calendar lists today before
    its bell, and a session that has not opened has nothing to replay: its
    look at the open would be a decision at a time that has not come, on a
    price from before it.
    """
    return [s for s in sessions if s[1] <= when]


def build(reg, minutes, sessions, market_closes, ledgers, opens, log_dir=None, until=None):
    """
    Everything the report prints, from data already in hand. `minutes` is
    {ticker: (time ns array, adjusted prices[, unadjusted prices])};
    `sessions` is [(date, open ns, close ns)] from the start on. Without
    `log_dir` the replay finds every entry itself.

    `until` is when the bars were fetched. The logs and ledgers are read as
    they are now, which can be days after a saved snapshot's bars end; what
    the bots wrote down after `until` is left out, or every later log line
    would be taken for a look at the snapshot's last bar. A session that had
    not opened by then is left out too. Not given, it is two minutes after
    the last bar in hand began: one for the bar to finish, one in which a
    bot's tick can still be looking at it. While the gate is shut the
    replay's own signal is not used on what came into view in the last
    COVER_SEC before `until`: the bot's log may yet answer for it.
    """
    start = start_ns(reg)
    days = int(reg["config"]["trend_gate"]["days"])
    cooldown_ns = int(float(reg["config"]["cooldown_hours_after_loss"]) * bt.NS_HOUR)
    in_hand = [int(s[0][-1]) for s in minutes.values() if s is not None and len(s[0])]
    # A session that had not opened when the bars were fetched has not
    # happened yet, whatever the calendar says. The fetch time is the clock
    # for that and not the newest bar: in a session's first minute there is
    # often no bar from the minute before the bell, and the bots are already
    # looking. With no fetch time the bars are the only clock, and a session
    # has opened if the last of them had finished by its bell.
    opened = until
    if until is None and in_hand:
        opened, until = max(in_hand) + NS_MIN, max(in_hand) + 2 * NS_MIN
    if opened is not None:
        sessions = opened_by(sessions, opened)
    gate = gate_by_session(sessions, market_closes, days)

    result = {"start": start, "sessions": [(s[0], bool(b)) for s, b in zip(sessions, gate)],
              "no_gate": [], "no_gate_open": [], "with_gate": [], "with_gate_open": [],
              "own": [], "own_open": [],
              "held_at_start": [], "cooling_at_start": [], "unread_rows": 0,
              "price_gaps": [], "logs_read": 0, "last_bar": 0,
              "uncovered": [], "banners": 0, "banner_bots": 0, "settings_wrong": [],
              "volume_refusals": [], "no_bars": [],
              "real_closed": 0, "real_open": 0, "blocked_ticks": 0, "rsi_check": []}

    for ticker in reg["symbols"]:
        rows, held = as_of(ledgers.get(ticker, []), opens.get(ticker), until)
        for row in rows:
            # A row whose time cannot be read is left out, here and by
            # free_from, and the report says how many there were.
            try:
                entered = to_ns(row["entry_time"])
                if entered < start:
                    to_ns(row["exit_time"])
            except (KeyError, TypeError, ValueError):
                result["unread_rows"] += 1
                continue
            if entered >= start:
                result["real_closed"] += 1
        if held and to_ns(held) >= start:
            result["real_open"] += 1

        series = minutes.get(ticker)
        if series is None or len(series[0]) == 0:
            result["no_bars"].append(ticker)     # the report says so: its totals are short of it
            continue
        view = bot_view(series, sessions)
        if len(view["t"]) == 0:
            if sessions:                         # bars, but none until after the last close
                result["no_bars"].append(ticker)
            continue
        block = gate[view["sess"]]
        result["last_bar"] = max(result["last_bar"], view["last"][0])
        free = free_from(rows, held, start, cooldown_ns)
        # With no cooldown, free_from is when a position from before the start
        # really closed: later than the start only if it was held over it.
        if free is None or free_from(rows, None, start, 0) > start:
            result["held_at_start"].append((ticker, free))
        elif free > start:
            result["cooling_at_start"].append((ticker, free))

        own = own_entries(view)
        if free is not None:
            # Its own signal counts only on moments first seen once free.
            own &= view["known"] > free
        log = None
        if log_dir:
            log = read_bot_log(os.path.join(log_dir, f"stock_{ticker.lower()}.log"), start, until)
            result["price_gaps"] += price_gaps(
                view, os.path.join(log_dir, f"signal_log_stock-{ticker.lower()}.csv"), start, until)
        if log is not None:
            # Gate shut: where the bot itself logged a blocked entry. Where
            # its log cannot say (bot down or holding a position, log cut
            # short), where the replay's RSI says buy.
            # Gate open: where the replay's RSI says buy.
            refuse_misread_log(ticker, log["blocked"], sessions)
            result["logs_read"] += 1
            result["blocked_ticks"] += len(log["blocked"])
            result["rsi_check"].append((ticker,) + rsi_check(view, log["rsi_at"], log["rsi"]))
            # What the bot itself printed of its settings, against the seal.
            if log["starts"]:
                result["banner_bots"] += 1
                result["banners"] += len(log["starts"])
                result["settings_wrong"] += [
                    f"{ticker} {x}" for x in setting_mismatches(reg, log["starts"])]
            if log["volume_refused"]:
                result["volume_refusals"].append((ticker, log["volume_refused"]))
            # A line logged before the ticker was free is not an entry: the
            # bot logs blocked entries all through a cooldown.
            said = log["blocked"]
            logged = logged_entries(view, said if free is None else said[said >= free])
            covered = covered_by_log(view, log["flat"], log["held"])
            # What came into view in the last COVER_SEC before the logs end
            # may simply not have been ticked on yet: a bot's first tick of
            # the day comes up to a minute after the bell. Its log is still
            # to answer for those moments, so the replay's own signal waits
            # for the next run instead of making an entry the bot may refuse.
            covered |= view["known"] > until - COVER_SEC * NS_SEC
            entries = logged | (own & ~(block & covered))
        else:
            logged = covered = np.zeros(len(own), dtype=bool)
            entries = own
        if log_dir and free is not None:
            # Gate shut, the ticker free to enter, and no word from the bot.
            shut = block & (view["t"] >= free)
            alone = np.nonzero(shut & ~covered)[0]
            if len(alone):
                result["uncovered"].append(
                    (ticker, len(alone), int(shut.sum()), int(view["t"][alone[0]]),
                     int(view["t"][alone[-1]]), log is not None))

        # First the check run: the replay finding every entry itself.
        closed, still = replay(ticker, view, free)
        result["own"] += closed
        if still:
            result["own_open"].append(still)
        own_times = np.array(sorted(x["entry_t"] for x in closed + ([still] if still else [])),
                             dtype=np.int64)

        closed, still = replay(ticker, view, free, entries=entries)
        for trade in closed + ([still] if still else []):
            # The look at the open and the first bar can share a time, so the
            # entry time alone does not say which moment of the view it was.
            trade["gate_blocked"] = bool(block[trade["entry_i"]])
            trade["from_log"] = bool(logged[trade["entry_i"]])
            trade["own_agrees"] = matched(trade["entry_t"], own_times)
            trade["adjusted_pct"] = adjusted_result(view, trade)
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


def _table(say, title, heads, trades, end):
    """One table. `end` is "exit" for closed trades, "mark" for positions still open."""
    if not trades:
        return
    say(f"  {title} (times ET)")
    say(f"    ticker  entered       at        {heads}   $        gate   entry from"
        + ("  exit" if end == "exit" else ""))
    for x in trades:
        say(f"    {x['ticker']:<6}  {_et(x['entry_t'])}  {x['entry_px']:>9.2f}  "
            f"{_et(x[end + '_t'])}  {x[end + '_px']:>9.2f}  {x['ledger_pct']:>+6.2f}%  "
            f"{_money(x['ledger_pct'] / 100.0 * bt.USD):>7}  "
            f"{'shut' if x['gate_blocked'] else 'open':<5}  {_source(x):<10}"
            + (f"  {EXIT_WORDS.get(x['why'], x['why'])}" if end == "exit" else ""))
    say("")


def render(result, name="stocks v5"):
    out = []
    say = out.append
    sessions = result["sessions"]
    open_days = [day for day, blocked in sessions if not blocked]
    say(f"Shadow ledger: {name} with the trend gate off")
    say("A replay of the bots' rule on one-minute bars. Not trades, and no part of v5's result.")
    say("")
    say(f"  From {_et(result['start'], '%Y-%m-%d %H:%M')} ET to the last bar at "
        f"{_et(result['last_bar'], '%Y-%m-%d %H:%M') if result['last_bar'] else 'n/a'} ET.")
    say(f"  Sessions: {len(sessions)}. Gate shut on {len(sessions) - len(open_days)} of them"
        + (f", open on {', '.join(open_days)}." if open_days else "."))
    for ticker, free in result["held_at_start"]:
        say(f"  {ticker} was holding a position from before the start: "
            + ("still is, so it is left out." if free is None
               else f"free to enter from {_et(free)} ET."))
    for ticker, free in result["cooling_at_start"]:
        say(f"  {ticker} had closed at a loss before the start and was still in its cooldown: "
            f"free to enter from {_et(free)} ET.")
    if result["unread_rows"]:
        say(f"  Rows of the bots' ledgers with a time that could not be read: {result['unread_rows']}. "
            "They are not counted below and hold no ticker.")
    if result["no_bars"]:
        say(f"  WARNING: no bars in hand for {', '.join(result['no_bars'])} that a bot could have "
            "looked at: left out of every replay figure below.")
    if result["settings_wrong"]:
        say("  WARNING: a bot's startup banner does not show the sealed settings, so what follows "
            "is not a replay of what that bot was running:")
        for line in result["settings_wrong"]:
            say(f"    {line}")
    if result["volume_refusals"]:
        say("  WARNING: a volume filter, which is not in the registration and is not replayed, refused "
            "buys since the start: "
            + ", ".join(f"{ticker} {n}" for ticker, n in result["volume_refusals"]) + ".")
    say("")

    closed, still = result["no_gate"], result["no_gate_open"]
    totals = tally(closed)
    say(f"  Real bots (gate on)      {result['real_closed']} closed, {result['real_open']} open")
    say(f"  Replay with the gate     {len(result['with_gate'])} closed, "
        f"{len(result['with_gate_open'])} open   (should match the line above)")
    say(f"  Replay with no gate      {totals['n']} closed, {len(still)} open")
    say("")
    if totals["n"]:
        pf = "n/a (no losses)" if totals["pf"] is None else f"{totals['pf']:.2f}"
        say(f"  Closed, no gate: {totals['wins']} of {totals['n']} won, {_money(totals['usd'])} "
            f"at ${bt.USD:.0f} a trade, profit factor {pf}.")
        say(f"  The same after {bt.SLIPPAGE * 100:.2f}% slippage a side: "
            f"{_money(totals['usd_after_slippage'])}.")
    if still:
        unreal = sum(p["ledger_pct"] for p in still) / 100.0 * bt.USD
        say(f"  Open, no gate: {len(still)}, {_money(unreal)} at the last bar. Not closed, so not a result.")
    if not totals["n"] and not still:
        say("  The rule made no entry in this period with or without the gate.")
    say("")

    _table(say, "Closed trades, no gate", "left          at        result", closed, "exit")
    _table(say, "Still open, no gate", "last bar      at        so far", still, "mark")

    say("  How close the replay is to the bots")
    entries = closed + still
    if result["logs_read"]:
        from_log = sum(1 for x in entries if x["from_log"])
        say(f"    Bot logs read: {result['logs_read']}, holding {result['blocked_ticks']} "
            f"blocked-entry lines since the start. {from_log} of the {len(entries)} entries above "
            f"are taken from them.")
        shown = ("" if not result["banners"]
                 else " They do not all show the sealed settings: see the warning above."
                 if result["settings_wrong"]
                 else " Each shows the sealed strategy, RSI levels, stop, target, trade size and gate.")
        say(f"    Startup banners covering the period: {result['banners']}, from "
            f"{result['banner_bots']} of the {result['logs_read']} bots read.{shown}")
        say("    A banner does not show the trailing stop, the cooldown or a volume filter. The replay takes "
            "the sealed ones and no volume filter; while the gate is shut a bot never reaches that filter, "
            "so its log cannot say whether one is set.")
        for ticker, count, of, first, last, has_log in result["uncovered"]:
            if not has_log:
                say(f"    {ticker}: no bot log found. The replay's own signal is used for all "
                    f"{of:,} of its minutes with the gate shut.")
                continue
            say(f"    {ticker}: for {count:,} of its {of:,} minutes with the gate shut the bot's log "
                f"has no tick on which it held nothing (bot down, holding a position, or log incomplete), "
                f"between {_et(first)} and {_et(last)} ET. The replay's own signal is used there.")
    else:
        say("    No bot logs were read: every entry above is the replay's own.")
    compared = sum(n for _, n, _ in result["rsi_check"])
    if compared:
        say(f"    RSI: {compared} ticks compared, {sum(c for _, _, c in result['rsi_check'])} within "
            f"{RSI_TOLERANCE} of the RSI the bots logged (average restarted on the last "
            f"{BOT_WINDOW_HOURS} hours of bars, as theirs is).")
    else:
        say(f"    RSI: the bots logged none to compare with, so the {BOT_WINDOW_HOURS}-hour window "
            f"its average is restarted on is unchecked.")
    own, own_open = result["own"], result["own_open"]
    o = tally(own)
    agree = sum(1 for x in entries if x["own_agrees"])
    say(f"    Run again with the replay finding every entry itself: {o['n']} closed, {len(own_open)} open, "
        f"{_money(o['usd'])} closed.")
    if entries:
        say(f"    It puts an entry within {MATCH_WINDOW_SEC // 60} minutes of {agree} "
            f"of the {len(entries)} above.")
    gaps = [abs(g) for g in result["price_gaps"]]
    if gaps:
        same = sum(1 for g in gaps if g < 0.005)
        say(f"    Price: the bots recorded {len(gaps)} prices since the start. The replay has the same "
            f"price (within 0.005%) for {same} of them; the largest gap is {max(gaps):.3f}%.")
    say("")
    say("  Read with care")
    say("    Prices are the signal's, as in the real ledger; nothing was bought or sold.")
    moved = [x for x in entries if x["adjusted_pct"] is not None]
    if moved:
        say(f"    A dividend or split took effect inside {len(moved)} of the trades above, and prices here "
            "are unadjusted, as the bots' are: "
            + "; ".join(f"{x['ticker']} entered {_et(x['entry_t'])} is {x['ledger_pct']:+.2f}% here, "
                        f"{x['adjusted_pct']:+.2f}% adjusted for it" for x in moved) + ".")
    shut = [x for x in entries if x["gate_blocked"]]
    guessed = sum(1 for x in shut if not x["from_log"])
    if guessed:
        say(f"    {guessed} of the {len(shut)} entries while the gate was shut are the replay's own signal, "
            f"not a bot's logged one; every exit is the replay's.")
    elif shut:
        say("    Entries while the gate was shut are the bots' own logged signals; "
            "every exit is the replay's.")
    else:
        say("    No entry above was made while the gate was shut; every exit is the replay's.")
    say("    Times are the one-minute bar a decision was made on; the bot's own tick is "
        "about a minute later. A time at the opening bell can instead be the bot's first look "
        "of the day, made seconds after the bell on the last price before it.")
    say("    No decision is made on the bar of a session's last minute: it finishes at the close, "
        "when no bot is looking.")
    worth = totals["n"] * bt.EFFECTIVE_SYMBOLS / len(bt.TICKERS)
    say(f"    Twelve tickers count as about {bt.EFFECTIVE_SYMBOLS} independent ones, so "
        f"{totals['n']} closed is about {worth:.0f} trades' worth of evidence.")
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


def _is_shadow_ledger(path):
    """True if the file starts with the shadow ledger's own header."""
    try:
        with open(path, "rb") as handle:
            first = handle.readline(4096)
    except OSError:
        return False
    return first.rstrip(b"\r\n") == ",".join(CSV_FIELDS).encode()


def refuse_live_name(path):
    """Stop if the file is one that is read as real, or is already there and
    is not a shadow ledger from an earlier run."""
    # The name as given, and the file a link by that name really points at.
    for seen in (os.path.abspath(path), os.path.realpath(path)):
        name = os.path.basename(seen)
        folder = os.path.basename(os.path.dirname(seen))
        for pattern in LIVE_LEDGER_PATTERNS:
            if fnmatch.fnmatch(name, pattern):
                raise SystemExit(
                    f"  Will not write the shadow ledger to {name}: files named {pattern} "
                    f"are read as real trades, state or signals by the bots, the "
                    f"dashboard and the reports.")
        if folder in LIVE_FOLDERS:
            raise SystemExit(
                f"  Will not write the shadow ledger into {folder}/: that folder holds "
                f"the files of a bot that sends orders.")
    # Writing starts the file again from nothing, so only a shadow ledger from
    # an earlier run may be written over.
    if os.path.lexists(path) and not _is_shadow_ledger(path):
        raise SystemExit(
            f"  Will not write the shadow ledger over {path}: it is already there "
            f"and is not a shadow ledger. Give another name, or move it away first.")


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
    sessions = opened_by(sessions, to_ns(now))     # today is listed before its bell

    daily = bars(market, TimeFrame.Day, closes_wanted_from(started, days), now)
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
    if not any(os.path.exists(os.path.join(args.root, f"state_stock_{ticker.lower()}_paper.json"))
               for ticker in reg["symbols"]):
        # A side checkout has none of the bots' files: no logs, no ledgers, no
        # positions held at the start. A report from there is only the
        # replay's guesses and would read as if it were the bots' own.
        raise SystemExit(
            f"  No state_stock_*_paper.json for any of the {len(reg['symbols'])} tickers in {args.root}: "
            f"that is not the folder the bots run in; nothing was run.\n"
            f"    Pass the bots' folder with --root.")
    real_open(args.root)    # stops here, before anything is fetched, on an entry time it cannot read

    if args.snapshot and os.path.exists(args.snapshot):
        with open(args.snapshot, "rb") as handle:
            got = pickle.load(handle)
    else:
        got = fetch(reg)
        if args.snapshot:
            os.makedirs(os.path.dirname(os.path.abspath(args.snapshot)), exist_ok=True)
            with open(args.snapshot, "wb") as handle:
                pickle.dump(got, handle)

    days = int(reg["config"]["trend_gate"]["days"])
    unknown = gate_unknown(got["sessions"], got["market_closes"], days)
    if unknown:
        raise SystemExit(
            f"  The market's daily closes do not reach back far enough; nothing was run.\n"
            f"    The gate needs {days} closes before a session and {len(unknown)} "
            f"session(s) have fewer, {unknown[0]} to {unknown[-1]}.\n"
            f"    Counting them as shut would drop trades the rule made. Fetch the bars again"
            + (", to a new --snapshot file." if args.snapshot else "."))

    try:
        fetched = to_ns(got["fetched"]) if got.get("fetched") else None
    except (TypeError, ValueError):
        fetched = None      # no time to go by: build stops at the last bar
    if fetched is not None and any(s is not None and len(s[0]) and s[0][-1] > fetched
                                   for s in got["minutes"].values()):
        fetched = None      # a bar in hand began after it: not when these bars were fetched
    result = build(reg, got["minutes"], got["sessions"], got["market_closes"],
                   real_trades(args.root), real_open(args.root),
                   log_dir=os.path.join(args.root, "logs"), until=fetched)
    wrong = rsi_mismatches(result)
    if wrong:
        raise SystemExit(
            "  The replay's RSI is not the RSI the bots logged; no ledger is printed.\n"
            f"  It restarts the average on the last {BOT_WINDOW_HOURS} hours of hourly bars "
            f"(BOT_WINDOW_HOURS), and {RSI_MUST_AGREE:.0%} of each bot's ticks must agree.\n"
            "  Has STOCK_CANDLE_BARS or a long SMA window changed in .env?\n    "
            + "\n    ".join(wrong))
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
