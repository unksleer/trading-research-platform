"""
The shadow ledger: what stocks v5 would have traded with the trend gate off.

While the gate is shut the twelve bots buy nothing and their ledgers say
nothing. shadow_ledger.py replays the same rule without the gate so the gate's
cost and saving can be seen. These tests pin the things that would make that
replay a different rule, or let it be mistaken for real trades:

  * the replay's numbers are the sealed registration's;
  * while the gate is shut, entries are the moments the bot itself logged a
    blocked entry, at the price the bot was looking at;
  * exits are backtest_regime_gate.simulate's, untouched;
  * a ticker holding a position from before the start is not free until it
    really closed, plus the cooldown after a loss;
  * the output can never be written under a name read as a real ledger, and
    the registration is never written.
"""
import copy
import csv
import hashlib
import inspect
import json
import os
import pickle
import sys
import time
from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, DIR)

import backtest_regime_gate as bt  # noqa: E402
import shadow_ledger as sl  # noqa: E402

MIN = sl.NS_MIN
HOUR = bt.NS_HOUR
OPEN = pd.Timestamp("2026-11-18 14:30", tz="UTC").value     # 09:30 in New York
START = pd.Timestamp("2026-11-17", tz="UTC").value


def make_view(prices, rsi=None, prev=None, first=OPEN):
    """A view of one session, one moment a minute, no entry or exit signal
    unless rsi/prev say so."""
    n = len(prices)
    return {"t": first + np.arange(n, dtype=np.int64) * MIN,
            "px": np.array(prices, dtype=float),
            "rsi": np.full(n, 50.0) if rsi is None else np.array(rsi, dtype=float),
            "prev": np.full(n, 50.0) if prev is None else np.array(prev, dtype=float),
            "sess": np.zeros(n, dtype=np.int64)}


def ny(ns):
    """A moment as a bot stamps it in its log: New York wall time."""
    return f"{pd.Timestamp(int(ns), tz='UTC').tz_convert(sl.LOG_ZONE):%Y-%m-%d %H:%M:%S}"


def backtest_view(ts, px, sessions):
    """backtest_regime_gate's own view, less the moments no bot looks at."""
    view = bt.bot_view(ts, px, sessions)
    view["known"] = sl.known_at(view, sessions)
    return sl.looked_at(view, sessions)


def bots_folder(path):
    """Make `path` pass for the folder the bots run in: one flat bot's state file."""
    (path / "state_stock_zz_paper.json").write_text(json.dumps({"position": "NONE"}))
    return path


def ny_ns(wall):
    """The moment a New York wall time names, as UTC nanoseconds."""
    return int(pd.Timestamp(wall, tz=sl.LOG_ZONE).value)


# ── the rule is the sealed one ──────────────────────────────────────────────

def test_the_replay_runs_the_sealed_rule():
    assert sl.rule_mismatches(sl.registration()) == []


def test_a_different_gate_is_named():
    reg = copy.deepcopy(sl.registration())
    reg["config"]["trend_gate"]["days"] = 200
    assert sl.rule_mismatches(reg)[0].startswith("trend_gate.days")


def test_main_stops_before_replaying_another_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched"))
    reg = copy.deepcopy(sl.registration())
    reg["config"]["stop_loss_pct"] = 3.0
    path = tmp_path / "reg.json"
    path.write_text(json.dumps(reg))
    with pytest.raises(SystemExit) as stop:
        sl.main(["--registration", str(path), "--snapshot", str(tmp_path / "none.pkl")])
    assert "not the sealed one" in str(stop.value)


# ── entries: where the bot logged a block, at the price it was looking at ───

def test_a_bar_is_seen_a_minute_after_it_starts_and_the_open_at_the_open():
    sessions = [("2026-11-18", OPEN, OPEN + 390 * MIN)]
    view = make_view([100, 101, 102, 103])
    view["t"] = np.array([OPEN, OPEN, OPEN + MIN, OPEN + 2 * MIN])   # look at the open, then bars
    known = sl.known_at(view, sessions)
    assert list(known - OPEN) == [0, MIN, 2 * MIN, 3 * MIN]


def test_a_tick_maps_to_the_last_bar_that_had_finished():
    sessions = [("2026-11-18", OPEN, OPEN + 390 * MIN)]
    view = make_view([100, 101, 102, 103])
    view["t"] = np.array([OPEN, OPEN, OPEN + MIN, OPEN + 2 * MIN])
    view["known"] = sl.known_at(view, sessions)
    sec = sl.NS_SEC
    assert sl.seen_index(view, OPEN + 4 * sec) == 0            # 09:30:04: the look at the open
    assert sl.seen_index(view, OPEN + 59 * sec) == 0
    assert sl.seen_index(view, OPEN + 61 * sec) == 1           # the 09:30 bar has finished
    assert sl.seen_index(view, OPEN + 2 * MIN + 30 * sec) == 2
    assert sl.seen_index(view, OPEN - sec) == -1               # nothing seen yet


def test_entry_is_taken_where_the_bot_logged_a_block():
    prices = [100.0] * 10 + [94.9] + [94.9] * 5
    view = make_view(prices)
    view["known"] = view["t"] + MIN
    tick = int(view["t"][3]) + MIN + 20 * sl.NS_SEC             # bot looking at bar 3
    wanted = sl.logged_entries(view, np.array([tick]))
    assert list(np.nonzero(wanted)[0]) == [3]
    closed, still = sl.replay("ZZ", view, START, entries=wanted)
    assert still is None and len(closed) == 1
    trade = closed[0]
    assert trade["entry_t"] == int(view["t"][3]) and trade["entry_px"] == 100.0
    assert trade["why"] == "stop" and trade["exit_px"] == 94.9


def test_no_entry_without_a_logged_block_even_if_the_replay_sees_one():
    n = 12
    rsi, prev = [50.0] * n, [50.0] * n
    prev[4], rsi[4] = 34.0, 36.0                                # the replay's own signal
    view = make_view([100.0] * n, rsi=rsi, prev=prev)
    assert sl.replay("ZZ", view, START)[1] is not None           # on its own it enters
    nothing = np.zeros(n, dtype=bool)
    assert sl.replay("ZZ", view, START, entries=nothing) == ([], None)


def test_replacing_the_entries_leaves_every_exit_signal_alone():
    rng = np.random.default_rng(3)
    n = 400
    rsi, prev = rng.uniform(20, 80, n), rng.uniform(20, 80, n)
    view = make_view(100 + rng.normal(0, 1, n).cumsum() * 0.1, rsi=rsi, prev=prev)
    wanted = rng.random(n) < 0.05
    changed = sl.with_entries(view, wanted)
    assert (sl.own_entries(changed) == wanted).all()
    sells = lambda v: (v["prev"] > bt.OVERBOUGHT) & (v["rsi"] <= bt.OVERBOUGHT)   # noqa: E731
    keep = ~wanted
    with np.errstate(invalid="ignore"):
        assert (sells(changed)[keep] == sells(view)[keep]).all()


def test_given_its_own_entries_the_replay_is_the_backtests():
    ts, px, sessions = _minutes()
    view = bt.bot_view(ts, px, sessions)
    mine = sl.replay("ZZ", view, 0, entries=sl.own_entries(view))
    theirs = bt.simulate("ZZ", view)
    assert len(theirs[0]) >= 3, "the made-up bars must trade, or this proves nothing"
    assert [(x["entry_t"], x["exit_t"], x["why"]) for x in mine[0]] == \
           [(x["entry_t"], x["exit_t"], x["why"]) for x in theirs[0]]
    assert (mine[1] is None) == (theirs[1] is None)


def test_an_open_position_is_marked_at_the_last_price_and_not_closed():
    view = make_view([100.0, 100.0, 101.0, 102.0])
    wanted = np.array([True, False, False, False])
    closed, still = sl.replay("ZZ", view, START, entries=wanted)
    assert closed == []
    assert still["mark_px"] == 102.0 and still["ledger_pct"] == pytest.approx(2.0)


def test_replay_starts_no_earlier_than_the_ticker_is_free():
    view = make_view([100.0] * 10)
    wanted = np.zeros(10, dtype=bool)
    wanted[[2, 7]] = True
    _, still = sl.replay("ZZ", view, int(view["t"][5]), entries=wanted)
    assert still["entry_t"] == int(view["t"][7])
    assert sl.replay("ZZ", view, None, entries=wanted) == ([], None)


# ── what was really open when v5 started ────────────────────────────────────

def _row(entered, left, pnl):
    return {"entry_time": entered, "exit_time": left, "pnl_usd": str(pnl)}


COOL = 6 * HOUR


def test_a_free_ticker_starts_at_the_start():
    assert sl.free_from([], None, START, COOL) == START
    old = [_row("2026-11-03T14:31:00+00:00", "2026-11-12T14:41:00+00:00", 1.05)]
    assert sl.free_from(old, None, START, COOL) == START


def test_a_position_from_before_the_start_holds_the_ticker_until_it_closed():
    rows = [_row("2026-11-13T18:58:00+00:00", "2026-11-19T15:31:00+00:00", 1.79)]
    assert sl.free_from(rows, None, START, COOL) == sl.to_ns("2026-11-19T15:31:00+00:00")


def test_a_loss_on_that_position_adds_the_cooldown():
    rows = [_row("2026-11-16T14:30:00+00:00", "2026-11-20T14:30:00+00:00", -5.15)]
    assert sl.free_from(rows, None, START, COOL) == sl.to_ns("2026-11-20T20:30:00+00:00")


def test_a_loss_just_before_the_start_carries_its_cooldown_over():
    rows = [_row("2026-11-16T15:00:00+00:00", "2026-11-16T21:00:00+00:00", -5.0)]
    assert sl.free_from(rows, None, START, COOL) == sl.to_ns("2026-11-17T03:00:00+00:00")


def test_a_position_from_before_the_start_still_open_leaves_the_ticker_out():
    assert sl.free_from([], "2026-11-13T18:58:00+00:00", START, COOL) is None


def test_trades_entered_after_the_start_do_not_hold_the_ticker():
    rows = [_row("2026-11-18T15:00:00+00:00", "2026-11-19T15:00:00+00:00", -5.0)]
    assert sl.free_from(rows, None, START, COOL) == START
    assert sl.free_from([], "2026-11-18T15:00:00+00:00", START, COOL) == START


# ── the gate, per session ───────────────────────────────────────────────────

def _closes(values, last_day=date(2026, 11, 16)):
    days = [last_day - timedelta(days=i) for i in range(len(values))][::-1]
    return list(zip(days, values))


def test_gate_is_shut_when_the_last_close_is_below_its_average():
    sessions = [("2026-11-17", 0, 0)]
    assert list(sl.gate_by_session(sessions, _closes([100.0] * 49 + [99.0]), 50)) == [True]
    assert list(sl.gate_by_session(sessions, _closes([100.0] * 49 + [101.0]), 50)) == [False]


def test_gate_uses_only_sessions_finished_before_the_one_asked_about():
    closes = _closes([100.0] * 49 + [101.0]) + [(date(2026, 11, 17), 50.0)]
    sessions = [("2026-11-17", 0, 0), ("2026-11-18", 0, 0)]
    assert list(sl.gate_by_session(sessions, closes, 50)) == [False, True]


def test_too_few_closes_is_unknown_and_unknown_blocks():
    assert list(sl.gate_by_session([("2026-11-17", 0, 0)], _closes([100.0] * 10), 50)) == [True]


# ── what the bots wrote down ────────────────────────────────────────────────

def test_a_missing_log_is_not_an_empty_one(tmp_path):
    assert sl.read_bot_log(str(tmp_path / "absent.log")) is None


def test_price_gaps_compare_the_bots_price_with_what_it_was_looking_at(tmp_path):
    view = make_view([100.0, 101.0, 102.0])
    view["known"] = view["t"] + MIN
    path = tmp_path / "signal.csv"
    stamp = pd.Timestamp(int(view["t"][1]) + MIN + 5 * sl.NS_SEC, tz="UTC").isoformat()
    path.write_text(f"timestamp,close\n{stamp},101.0\n{stamp},100.0\n")
    assert sl.price_gaps(view, str(path)) == pytest.approx([0.0, 1.0])
    assert sl.price_gaps(view, str(tmp_path / "absent.csv")) == []


def test_two_moments_within_the_window_are_the_same_entry():
    others = np.array([OPEN, OPEN + 60 * MIN], dtype=np.int64)
    assert sl.matched(OPEN + 4 * MIN, others)
    assert not sl.matched(OPEN + 30 * MIN, others)
    assert not sl.matched(OPEN, np.array([], dtype=np.int64))


# ── the whole report, on made-up bars ───────────────────────────────────────

def _minutes(seed=11, days=40, start="2026-10-05 14:30"):
    """Random-walk minute bars, 390 a session on weekdays."""
    rng = np.random.default_rng(seed)
    ts, sessions = [], []
    t0 = pd.Timestamp(start, tz="UTC").value
    d = 0
    while len(sessions) < days:
        o = t0 + d * 24 * HOUR
        d += 1
        if pd.Timestamp(o, tz="UTC").weekday() >= 5:
            continue
        ts += [o - 45 * MIN, o - 20 * MIN]
        ts += [o + k * MIN for k in range(390)]
        sessions.append((str(pd.Timestamp(o, tz="UTC").date()), o, o + 390 * MIN))
    ts = np.array(ts, dtype=np.int64)
    px = 100 * np.exp(np.cumsum(rng.normal(0, 0.0015, len(ts))))
    return ts, px, sessions


def _world(market_last=90.0):
    """A registration, bars and sessions for one made-up ticker."""
    reg = copy.deepcopy(sl.registration())
    reg["symbols"] = ["ZZ"]
    ts, px, sessions = _minutes()
    reg["started"] = sessions[20][0]
    closes = _closes([100.0] * 59 + [market_last],
                     last_day=date.fromisoformat(sessions[20][0]) - timedelta(days=1))
    return reg, {"ZZ": (ts, px)}, sessions[20:], closes


def test_with_the_gate_shut_the_gated_replay_trades_nothing():
    reg, minutes, sessions, closes = _world(market_last=90.0)
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    assert all(blocked for _, blocked in out["sessions"])
    assert out["with_gate"] == [] and out["with_gate_open"] == []
    assert len(out["no_gate"]) >= 2, "the made-up bars must trade, or this proves nothing"
    assert all(x["gate_blocked"] and not x["from_log"] for x in out["no_gate"])


def test_with_the_gate_open_both_replays_are_the_same():
    reg, minutes, sessions, closes = _world(market_last=110.0)
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    assert not any(blocked for _, blocked in out["sessions"])
    key = lambda x: (x["entry_t"], x["exit_t"])                 # noqa: E731
    assert [key(x) for x in out["with_gate"]] == [key(x) for x in out["no_gate"]]
    assert len(out["no_gate"]) >= 2


def test_with_logs_a_shut_gate_takes_only_the_logged_entries(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    tick = sessions[2][1] + 100 * MIN + 30 * sl.NS_SEC          # mid-session, third day
    _bot_log(logs / "stock_zz.log", sessions, blocked=[tick])   # running and flat all the way
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    entries = out["no_gate"] + out["no_gate_open"]
    assert len(entries) == 1 and entries[0]["from_log"] and entries[0]["gate_blocked"]
    assert entries[0]["entry_t"] == sessions[2][1] + 99 * MIN   # the bar that had finished
    assert out["logs_read"] == 1 and out["blocked_ticks"] == 1
    assert len(out["own"]) >= 2                                  # the check run still finds its own
    assert out["uncovered"] == []
    assert "are the bots' own logged signals" in sl.render(out)


def test_report_says_what_it_is_and_prints_every_trade():
    reg, minutes, sessions, closes = _world()
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    text = sl.render(out)
    assert "Not trades, and no part of v5's result." in text
    assert "This is context for that, not a second verdict." in text
    assert text.count("  ZZ  ") == len(out["no_gate"]) + len(out["no_gate_open"])


def test_report_with_nothing_to_show_still_prints():
    reg = copy.deepcopy(sl.registration())
    reg["symbols"] = ["ZZ"]
    out = sl.build(reg, {}, [], [], {}, {})
    assert "made no entry" in sl.render(out)


# ── never mistaken for real trades, never writing the registration ──────────

@pytest.mark.parametrize("name", [
    "completed_trades_stock_spy_paper.csv", "completed_trades_shadow.csv",
    "trades.csv", "trades_dry.csv", "sub/completed_trades_stock_zz.csv",
])
def test_will_not_write_under_a_name_read_as_a_real_ledger(tmp_path, name):
    with pytest.raises(SystemExit):
        sl.write_csv({"no_gate": [], "no_gate_open": []}, str(tmp_path / name))
    assert not (tmp_path / name).exists()


def test_main_from_a_snapshot_prints_writes_shadow_rows_and_touches_nothing_else(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched"))
    reg, minutes, sessions, closes = _world()
    reg_path = tmp_path / "reg.json"
    reg_path.write_text(json.dumps(reg))
    before = hashlib.sha256(reg_path.read_bytes()).hexdigest()
    sealed = hashlib.sha256(open(sl.REGISTRATION, "rb").read()).hexdigest()
    snap = tmp_path / "snap.pkl"
    snap.write_bytes(pickle.dumps({"minutes": minutes, "sessions": sessions,
                                   "market_closes": closes, "fetched": "made up"}))
    out_csv = tmp_path / "out" / "shadow.csv"
    code = sl.main(["--registration", str(reg_path), "--snapshot", str(snap),
                    "--root", str(bots_folder(tmp_path)), "--csv", str(out_csv)])
    assert code == 0
    assert "Shadow ledger:" in capsys.readouterr().out
    rows = list(csv.DictReader(open(out_csv)))
    assert rows and all(r["mode"] == "SHADOW" for r in rows)
    assert hashlib.sha256(reg_path.read_bytes()).hexdigest() == before
    assert hashlib.sha256(open(sl.REGISTRATION, "rb").read()).hexdigest() == sealed
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "out", "reg.json", "snap.pkl", "state_stock_zz_paper.json"]


def test_the_report_cannot_place_an_order():
    src = open(os.path.join(DIR, "shadow_ledger.py")).read()
    for word in ("submit_order", "place_buy", "place_sell", "close_position", "import stock_bot"):
        assert word not in src


# ── never written where it could be taken for the real thing ──────────────────

@pytest.mark.parametrize("name", [
    "completed_trades.csv", "completed_trades.csv.bak",
    "state.json", "state_stock_spy_paper.json", "state_fcr_spy_paper.json.bak",
    "signal_log_stock-spy.csv", "order_journal_stock_spy.json",
    "fcr_signals_spy.jsonl", "observer.jsonl",
    "broker_paper/shadow.csv", "live/shadow.csv",
])
def test_will_not_write_under_a_name_read_as_real_trades_state_or_signals(tmp_path, name):
    with pytest.raises(SystemExit):
        sl.write_csv({"no_gate": [], "no_gate_open": []}, str(tmp_path / name))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("already_there", [
    "pair,entry_time,exit_time\nBTC-USDC,real,real\n", "not a ledger at all\n", ""])
def test_will_not_write_over_a_file_that_is_not_a_shadow_ledger(tmp_path, already_there):
    path = tmp_path / "shadow.csv"
    path.write_text(already_there)
    with pytest.raises(SystemExit):
        sl.write_csv({"no_gate": [], "no_gate_open": []}, str(path))
    assert path.read_text() == already_there


def test_will_not_write_through_a_link_to_a_real_ledger(tmp_path):
    real = tmp_path / "kept" / "completed_trades_stock_zz_paper.csv"
    real.parent.mkdir()
    link = tmp_path / "shadow.csv"
    link.symlink_to(real)                       # points at a ledger not yet written
    with pytest.raises(SystemExit):
        sl.write_csv({"no_gate": [], "no_gate_open": []}, str(link))
    assert not real.exists()
    real.write_text(",".join(sl.CSV_FIELDS) + "\n")     # even one that looks like ours
    with pytest.raises(SystemExit):
        sl.write_csv({"no_gate": [], "no_gate_open": []}, str(link))
    assert real.read_text() == ",".join(sl.CSV_FIELDS) + "\n"


def test_a_shadow_ledger_from_an_earlier_run_is_written_over(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=110.0)
    path = tmp_path / "shadow.csv"
    sl.write_csv(sl.build(reg, minutes, sessions, closes, {}, {}), str(path))
    assert len(path.read_text().splitlines()) > 1
    sl.write_csv({"no_gate": [], "no_gate_open": []}, str(path))
    assert path.read_text().splitlines() == [",".join(sl.CSV_FIELDS)]


def test_main_refuses_the_shared_live_ledger_and_leaves_it_as_it_was(tmp_path):
    reg, minutes, sessions, closes = _world()
    reg_path = tmp_path / "reg.json"
    reg_path.write_text(json.dumps(reg))
    snap = tmp_path / "snap.pkl"
    snap.write_bytes(pickle.dumps({"minutes": minutes, "sessions": sessions,
                                   "market_closes": closes, "fetched": "made up"}))
    ledger = tmp_path / "completed_trades.csv"
    ledger.write_text("pair,entry_time,exit_time\nBTC-USDC,real,real\n")
    with pytest.raises(SystemExit):
        sl.main(["--registration", str(reg_path), "--snapshot", str(snap),
                 "--root", str(tmp_path), "--csv", str(ledger)])
    assert ledger.read_text() == "pair,entry_time,exit_time\nBTC-USDC,real,real\n"


# ── the market's closes reach back far enough ─────────────────────────────────

def _weekday_closes(first, last):
    """A close for every weekday from `first` to `last`, rising a dollar a day."""
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    return [(d, 100.0 + i) for i, d in enumerate(d for d in days if d.weekday() < 5)]


def test_the_closes_asked_for_reach_far_enough_before_the_start_however_late_the_run():
    started = datetime(2026, 11, 17, tzinfo=timezone.utc)
    # Measured from the start alone: no run date goes in, so none can move it.
    wanted = sl.closes_wanted_from(started, 50)
    # Read 223 days in, the longest the registration expects the run to take.
    history = _weekday_closes(date(2025, 11, 17), date(2027, 6, 28))
    got = [(d, c) for d, c in history if d >= wanted.date()]
    before = [d for d, _ in got if d < started.date()]
    assert len(before) >= 50 + 15, "room for every holiday there could be"
    sessions = [("2026-11-17", 0, 0), ("2026-11-18", 0, 0), ("2027-06-28", 0, 0)]
    assert sl.gate_unknown(sessions, got, 50) == []
    assert list(sl.gate_by_session(sessions, got, 50)) == [False, False, False]
    # What the report used to ask for on that day, 225 days back from the run,
    # leaves the first session one close and calls a rising market shut.
    slid = [(d, c) for d, c in history if d >= date(2027, 6, 28) - timedelta(days=225)]
    assert sl.gate_unknown(sessions, slid, 50) == ["2026-11-17", "2026-11-18"]
    assert list(sl.gate_by_session(sessions, slid, 50)) == [True, True, False]


def test_fetch_asks_for_closes_from_before_the_start_not_from_before_today():
    src = inspect.getsource(sl.fetch)
    assert "TimeFrame.Day, closes_wanted_from(started, days), now)" in src
    assert "now - timedelta" not in src


def test_main_stops_when_the_closes_are_too_few_to_work_out_a_sessions_gate(tmp_path, capsys):
    reg, minutes, sessions, closes = _world(market_last=110.0)
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]
    reg_path = tmp_path / "reg.json"
    reg_path.write_text(json.dumps(reg))
    snap = tmp_path / "snap.pkl"
    # The last 55 closes: enough for the later sessions, not for the first ones.
    snap.write_bytes(pickle.dumps({"minutes": minutes, "sessions": sessions,
                                   "market_closes": closes[-55:], "fetched": "made up"}))
    with pytest.raises(SystemExit) as stop:
        sl.main(["--registration", str(reg_path), "--snapshot", str(snap), "--root", str(bots_folder(tmp_path))])
    assert "Shadow ledger:" not in capsys.readouterr().out
    assert sl.gate_unknown(sessions, closes, 50) == []
    short = sl.gate_unknown(sessions, closes[-55:], 50)
    assert short and short[0] == sessions[0][0] and len(short) < len(sessions)
    assert "do not reach back far enough" in str(stop.value) and short[0] in str(stop.value)


# ── a session that has not opened ─────────────────────────────────────────────

def _before_the_bell(minutes, sessions, day, morning=1.0):
    """The bars in hand twenty minutes before session `day` opens, and the
    calendar as it is then: that session already listed. `morning` scales
    that morning's prints."""
    ts, px = minutes["ZZ"]
    keep = ts < sessions[day][1]
    ts, px = ts[keep], px[keep].copy()
    px[ts > sessions[day - 1][2]] *= morning
    return {"ZZ": (ts, px)}, sessions[:day + 1]


def test_a_session_has_opened_at_its_bell_and_not_a_moment_before():
    sessions = [("2026-11-18", OPEN, OPEN + 390 * MIN),
                ("2026-11-19", OPEN + 24 * HOUR, OPEN + 24 * HOUR + 390 * MIN)]
    assert sl.opened_by(sessions, OPEN + 24 * HOUR) == sessions
    assert sl.opened_by(sessions, OPEN + 24 * HOUR - 1) == sessions[:1]
    assert sl.opened_by(sessions, OPEN - 1) == []


def test_a_session_that_has_not_opened_is_not_replayed(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    tick = sessions[2][1] + 380 * MIN + 30 * sl.NS_SEC          # late on the third day
    (logs / "stock_zz.log").write_text(_blocked_line(tick))
    # The fourth morning, before the bell, the price is a tenth lower.
    early, listed = _before_the_bell(minutes, sessions, 3, morning=0.9)
    out = sl.build(reg, early, listed, closes, {}, {}, log_dir=str(logs))
    bell = sessions[3][1]
    assert [name for name, _ in out["sessions"]] == [s[0] for s in sessions[:3]]
    assert out["last_bar"] == sessions[2][1] + 389 * MIN        # the third day's last bar
    assert out["no_gate"] == [], "nothing is stopped out at a bell that has not rung"
    held = out["no_gate_open"]
    assert len(held) == 1 and held[0]["entry_t"] == sessions[2][1] + 379 * MIN
    assert held[0]["mark_t"] == out["last_bar"] < bell
    for key in ("own", "own_open", "with_gate", "with_gate_open"):
        assert all(x.get(f, 0) < bell for x in out[key] for f in ("entry_t", "exit_t", "mark_t"))


def test_a_session_is_replayed_once_a_bar_has_finished_at_its_bell():
    reg, minutes, sessions, closes = _world()
    early, listed = _before_the_bell(minutes, sessions, 3)
    ts, px = early["ZZ"]
    bell = sessions[3][1]
    early = {"ZZ": (np.r_[ts, bell - MIN], np.r_[px, px[-1]])}  # the 09:29 bar: done at 09:30
    out = sl.build(reg, early, listed, closes, {}, {})
    assert len(out["sessions"]) == 4 and out["last_bar"] == bell   # the look at the open


def test_before_the_first_bell_there_is_nothing_to_replay():
    reg, minutes, sessions, closes = _world()
    ts, px = minutes["ZZ"]
    keep = ts < sessions[0][1]
    out = sl.build(reg, {"ZZ": (ts[keep], px[keep])}, sessions[:1], closes, {}, {})
    assert out["sessions"] == [] and out["last_bar"] == 0
    assert out["no_gate"] == [] and out["no_gate_open"] == [] and out["own_open"] == []
    assert "Sessions: 0." in sl.render(out) and "made no entry" in sl.render(out)


# ── what was written after the bars end ───────────────────────────────────────

def _blocked_line(tick):
    """A bot's blocked-entry log line written at `tick`."""
    return f"{ny(tick)},000 [stock/ZZ] INFO - Entry blocked — RSI recovered through 35\n"


def test_what_a_bot_wrote_after_the_bars_end_is_not_a_look_at_the_last_bar(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    last_bar = int(minutes["ZZ"][0][-1])
    logs = tmp_path / "logs"
    logs.mkdir()
    # An old snapshot's bars, read beside today's logs: written two days on.
    later = last_bar + 48 * HOUR
    _bot_log(logs / "stock_zz.log", sessions)                   # running and flat to the last bar
    with open(logs / "stock_zz.log", "a") as handle:
        handle.write(_blocked_line(later))
    stamp = pd.Timestamp(later, tz="UTC").isoformat()
    (logs / "signal_log_stock-zz.csv").write_text(f"timestamp,close\n{stamp},1.0\n")
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    assert out["logs_read"] == 1 and out["blocked_ticks"] == 0
    assert out["no_gate"] == [] and out["no_gate_open"] == []
    assert out["price_gaps"] == []


def test_main_reads_the_logs_only_as_far_as_the_snapshot_was_fetched(tmp_path, capsys):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    reg_path = tmp_path / "reg.json"
    reg_path.write_text(json.dumps(reg))
    last_bar = int(minutes["ZZ"][0][-1])
    fetched = last_bar + 30 * MIN
    snap = tmp_path / "snap.pkl"
    snap.write_bytes(pickle.dumps({"minutes": minutes, "sessions": sessions, "market_closes": closes,
                                   "fetched": pd.Timestamp(fetched, tz="UTC").isoformat()}))
    logs = tmp_path / "logs"
    logs.mkdir()
    # One line before the fetch (the bot was looking at the last bar), and
    # three written after it, which these bars cannot place.
    _bot_log(logs / "stock_zz.log", sessions)                   # running and flat to the last bar
    with open(logs / "stock_zz.log", "a") as handle:
        handle.write(_blocked_line(fetched - 10 * MIN)
                     + "".join(_blocked_line(fetched + k * 24 * HOUR) for k in (1, 2, 3)))
    out_csv = tmp_path / "out" / "shadow.csv"
    sl.main(["--registration", str(reg_path), "--snapshot", str(snap),
             "--root", str(bots_folder(tmp_path)), "--csv", str(out_csv)])
    assert "holding 1 blocked-entry lines since the start" in capsys.readouterr().out
    rows = list(csv.DictReader(open(out_csv)))
    # The last bar a bot decides on is the one before the session's last minute.
    assert [r["entry_time"] for r in rows] == [pd.Timestamp(last_bar - MIN, tz="UTC").isoformat()]
    assert rows[0]["entry_from"] == "bot log" and rows[0]["exit_time"] == ""


def test_real_trades_are_counted_as_they_stood_when_the_bars_end():
    reg, minutes, sessions, closes = _world()
    end = pd.Timestamp(int(minutes["ZZ"][0][-1]) + MIN, tz="UTC")
    day = timedelta(days=1)
    ledgers = {"ZZ": [
        _row((end - 5 * day).isoformat(), (end - 4 * day).isoformat(), 1.0),    # closed by then
        _row((end - 2 * day).isoformat(), (end + 1 * day).isoformat(), 1.0),    # still open then
        _row((end + 2 * day).isoformat(), (end + 3 * day).isoformat(), 1.0)]}   # not entered yet
    out = sl.build(reg, minutes, sessions, closes, ledgers, {"ZZ": (end + 4 * day).isoformat()})
    assert out["real_closed"] == 1 and out["real_open"] == 1


def test_a_position_from_before_the_start_that_closed_after_the_bars_end_is_still_held():
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    end = pd.Timestamp(int(minutes["ZZ"][0][-1]) + MIN, tz="UTC")
    ledgers = {"ZZ": [_row((start - timedelta(days=3)).isoformat(),
                           (end + timedelta(days=1)).isoformat(), 1.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers, {})
    assert out["held_at_start"] == [("ZZ", None)]
    assert "still is, so it is left out" in sl.render(out)


# ── the clock the logs are written on ─────────────────────────────────────────

def test_blocked_entries_are_read_from_a_bot_log_in_new_york_time(tmp_path):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-11-17 12:06:19,101 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered through 35 "
        "(35.0 -> 38.4); SPY closed 740.04 on 2026-11-16: entries off\n"
        "2026-11-17 12:06:19,100 [stock/ZZ] INFO - Indicators | RSI=38.4 | Position: NONE\n"
        "Traceback (most recent call last):\n"
        "2026-11-10 12:00:00,000 [stock/ZZ] INFO - ⚠️  Entry blocked — before the start\n")
    want = pd.Timestamp("2026-11-17 17:06:19", tz="UTC").value   # 12:06:19 in New York
    got = sl.read_bot_log(str(log), since_ns=want - HOUR)["blocked"]
    assert list(got) == [want]
    assert len(sl.read_bot_log(str(log))["blocked"]) == 2


@pytest.fixture
def run_in_zone(monkeypatch):
    """Put this process on another clock, as a container or a TZ variable would."""
    def switch(zone):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
    yield switch
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("zone", ["UTC", "Asia/Tokyo", "America/New_York"])
def test_a_bot_log_reads_the_same_whatever_zone_the_report_is_run_in(tmp_path, run_in_zone, zone):
    log = tmp_path / "stock_zz.log"
    log.write_text("2026-11-17 12:06:19,101 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered\n")
    run_in_zone(zone)
    assert list(sl.read_bot_log(str(log))["blocked"]) == [pd.Timestamp("2026-11-17 17:06:19", tz="UTC").value]


def _log_line(ns, zone=sl.NEW_YORK):
    """A blocked-entry line as a bot on `zone`'s clock writes it. The bots' is New York's."""
    wall = pd.Timestamp(ns, tz="UTC").tz_convert(zone)
    return f"{wall:%Y-%m-%d %H:%M:%S},000 [stock/ZZ] INFO - Entry blocked — RSI recovered through 35\n"


def test_a_log_written_on_another_clock_stops_the_report(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    tick = sessions[2][1] + 100 * MIN + 30 * sl.NS_SEC          # mid-session, third day
    (logs / "stock_zz.log").write_text(_log_line(tick, zone="UTC"))
    with pytest.raises(SystemExit) as stop:
        sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    assert "ZZ" in str(stop.value) and "outside market hours" in str(stop.value)


def test_a_line_just_after_the_close_or_after_the_last_session_does_not_stop_the_report(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    slow = sessions[2][2] + 3 * sl.NS_SEC                       # a tick begun before the close
    newer = sessions[-1][2] + 20 * HOUR                         # a log newer than the bars
    (logs / "stock_zz.log").write_text(_log_line(slow) + _log_line(newer))
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    assert out["logs_read"] == 1


# ── the RSI is the bots' ──────────────────────────────────────────────────────

def _as_the_bot(ts, px, now, hours=380):
    """stock_bot.py's RSI for a tick at `now`: the hourly bars fetch_bars
    asks for (from `hours` before now; 380 is what the bots run with), then
    compute_indicators as it is written there. Returns (RSI, RSI of the bar
    before)."""
    done = ts + MIN <= now                                      # one-minute bars that have finished
    closes = pd.Series(px[done], index=pd.DatetimeIndex(ts[done], tz="UTC"))
    hourly = closes.groupby(closes.index.floor("h")).last()
    hourly = hourly[hourly.index >= pd.Timestamp(now - hours * HOUR, tz="UTC")]
    delta = hourly.reset_index(drop=True).diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta).clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - (100 / (1 + gain / loss.replace(0, float("nan"))))
    return float(rsi.iloc[-1]), float(rsi.iloc[-2])


def _log_of(view, rsi, path, every=7):
    """A bot log with the Indicators line a bot would have written twenty
    seconds after it could see every `every`th moment of the view. Returns
    how many lines."""
    lines = []
    for k in range(0, len(view["t"]), every):
        lines.append(f"{ny(int(view['known'][k]) + 20 * sl.NS_SEC)},000 [stock/ZZ] INFO - Indicators | SMA_short=100.0000 | "
                     f"SMA_long=100.0000 | short is 0.000% ABOVE long | spread=0.000% | "
                     f"RSI={rsi[k]:.1f}[40.0-70.0] | Position: NONE\n")
    path.write_text("".join(lines))
    return len(lines)


def _snapshot_run(tmp_path):
    """A made-up world on disk for main(): returns (arguments, the ticker's
    bars, its view, the log to write, the CSV main would write)."""
    reg, minutes, sessions, closes = _world()
    (tmp_path / "reg.json").write_text(json.dumps(reg))
    (tmp_path / "snap.pkl").write_bytes(pickle.dumps(
        {"minutes": minutes, "sessions": sessions, "market_closes": closes, "fetched": "made up"}))
    (tmp_path / "logs").mkdir()
    out_csv = tmp_path / "out" / "shadow.csv"
    argv = ["--registration", str(tmp_path / "reg.json"), "--snapshot", str(tmp_path / "snap.pkl"),
            "--root", str(bots_folder(tmp_path)), "--csv", str(out_csv)]
    return argv, minutes["ZZ"], sl.bot_view(minutes["ZZ"], sessions), tmp_path / "logs" / "stock_zz.log", out_csv


def test_the_rsi_is_the_bots_average_restarted_on_the_bars_it_fetches():
    ts, px, sessions = _minutes()
    view = sl.bot_view((ts, px), sessions[20:])                 # 28 days of bars before the first moment
    on_the_hour = np.nonzero(view["known"] % HOUR == 0)[0][:25]  # a bar exactly 380 hours old has just gone
    picked = np.r_[on_the_hour, np.random.default_rng(5).choice(len(view["t"]), 60, replace=False)]
    assert len(on_the_hour) == 25
    for k in picked:
        now, before = _as_the_bot(ts, px, int(view["known"][k]) + sl.NS_SEC)
        # simulate reads these two for the entry through 35 and the exit through 65 alike
        assert view["rsi"][k] == pytest.approx(now, abs=1e-9)
        assert view["prev"][k] == pytest.approx(before, abs=1e-9)


def test_on_a_window_longer_than_the_bars_the_rsi_is_the_backtests():
    ts, px, sessions = _minutes()
    view = sl.bot_view((ts, px), sessions)
    theirs = backtest_view(ts, px, sessions)
    rsi, prev = sl.window_rsi(ts, px, view, hours=100_000)
    have = ~np.isnan(theirs["rsi"])
    assert have.sum() > 15_000
    assert rsi[have] == pytest.approx(theirs["rsi"][have], abs=1e-9)
    assert prev[have] == pytest.approx(theirs["prev"][have], abs=1e-9, nan_ok=True)
    short, _ = sl.window_rsi(ts, px, view)
    assert np.nanmax(np.abs(short - theirs["rsi"])[-3000:]) > 0.01, "the window must matter, or this proves nothing"


def test_the_rsi_a_bot_logged_is_read_from_its_log_on_the_bots_clock(tmp_path):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-11-10 12:00:00,000 [stock/ZZ] INFO - Indicators | SMA_short=1.0000 | SMA_long=1.0000 | "
        "short is 0.000% ABOVE long | spread=0.000% | RSI=50.0[40.0-70.0] | Position: NONE\n"
        "2026-11-24 09:30:55,339 [stock/ZZ] INFO - Indicators | SMA_short=720.8900 | SMA_long=716.2122 | "
        "short is 0.653% ABOVE long | spread=0.653% | RSI=46.6[40.0-70.0] | Position: NONE\n"
        "2026-11-24 09:30:55,400 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered through 35 (34.9 -> 37.4)\n"
        "2026-11-24 09:31:55,339 [stock/ZZ] INFO - Indicators | SMA_short=nan | SMA_long=nan | "
        "RSI=nan[40.0-70.0] | Position: NONE\n"
        "Traceback (most recent call last):\n")
    want = ny_ns("2026-11-24 09:30:55")
    read = sl.read_bot_log(str(log), since_ns=want - HOUR)
    assert list(read["rsi_at"]) == [want] and list(read["rsi"]) == [46.6]
    assert list(read["blocked"]) == [want] and list(read["flat"]) == [want, want + MIN]
    assert len(sl.read_bot_log(str(log))["rsi"]) == 2
    assert sl.read_bot_log(str(tmp_path / "absent.log")) is None


def test_each_logged_rsi_is_compared_with_the_moment_the_bot_was_looking_at():
    view = make_view([100.0] * 4, rsi=[40.0, 50.0, 60.0, 70.0])
    view["known"] = view["t"] + MIN
    tick = lambda k: int(view["known"][k]) + 20 * sl.NS_SEC     # noqa: E731
    when = np.array([tick(0) - MIN, tick(0), tick(1), tick(2), tick(3), tick(3) + MIN])
    logged = np.array([40.0, 40.1, 50.3, 59.95, 70.0, 70.0])
    # Before the first bar could be seen there is nothing to compare; after
    # the last one the bot was looking at bars this run has not got; 50.3 is
    # a miss.
    assert sl.rsi_check(view, when, logged) == (4, 3)
    assert sl.rsi_check(view, when[:0], logged[:0]) == (0, 0)


def test_a_bot_whose_logged_rsi_the_replay_misses_is_named():
    # 17 misses in 3,000 is the worst real ticker on the right window; ten
    # misses are allowed however few the ticks; nothing logged is not a miss.
    fine = {"rsi_check": [("AA", 3000, 2983), ("BB", 40, 30), ("CC", 0, 0)]}
    assert sl.rsi_mismatches(fine) == []
    # 95.9% is the best real ticker on a window two hours out.
    wrong = {"rsi_check": [("AA", 3000, 2983), ("BB", 3000, 2877), ("DD", 40, 29)]}
    assert [line.split(":")[0] for line in sl.rsi_mismatches(wrong)] == ["BB", "DD"]


def test_main_prints_how_many_logged_rsi_values_the_replay_reproduces(tmp_path, capsys):
    argv, _, view, log, out_csv = _snapshot_run(tmp_path)
    n = _log_of(view, view["rsi"], log)
    assert sl.main(argv) == 0
    assert n > 1000 and f"RSI: {n} ticks compared, {n} within 0.1" in capsys.readouterr().out
    assert out_csv.exists()


def test_main_prints_no_ledger_when_the_bots_logged_another_rsi(tmp_path, capsys):
    argv, (ts, px), view, log, out_csv = _snapshot_run(tmp_path)
    theirs, _ = sl.window_rsi(ts, px, view, hours=24)           # bots fetching a day of bars, not 380 hours
    _log_of(view, theirs, log)
    with pytest.raises(SystemExit) as stop:
        sl.main(argv)
    assert "not the RSI the bots logged" in str(stop.value) and "\n    ZZ: " in str(stop.value)
    assert "Shadow ledger:" not in capsys.readouterr().out
    assert not out_csv.exists()


def test_without_a_logged_rsi_the_report_says_the_window_is_unchecked():
    reg, minutes, sessions, closes = _world()
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    assert out["rsi_check"] == [] and sl.rsi_mismatches(out) == []
    assert f"the {sl.BOT_WINDOW_HOURS}-hour window its average is restarted on is unchecked" in sl.render(out)


# ── where the bot's log cannot say ────────────────────────────────────────────

def _bot_log(path, sessions, blocked=(), down=None, holding=None):
    """A bot's log: a tick half a minute into every minute of every session,
    holding nothing. `blocked` ticks also log a blocked entry. Between the two
    moments of `down` it writes nothing; between those of `holding` it holds a
    position."""
    lines = []
    for _, opened, closed in sessions:
        for tick in range(opened + 30 * sl.NS_SEC, closed, MIN):
            if down and down[0] <= tick <= down[1]:
                continue
            stamp = f"{ny(tick)},000 [stock/ZZ] INFO - "
            held = holding and holding[0] <= tick <= holding[1]
            lines.append(f"{stamp}Indicators | Position: {'LONG' if held else 'NONE'}\n")
            if tick in blocked:
                lines.append(f"{stamp}⚠️  Entry blocked — RSI recovered through 35\n")
    path.write_text("".join(lines))


def test_ticks_holding_nothing_and_ticks_holding_a_position_are_read_apart(tmp_path):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-10-01 10:00:00,000 [stock/ZZ] INFO - Indicators | RSI=50.0 | Position: NONE\n"
        "2026-11-17 12:06:19,100 [stock/ZZ] INFO - Indicators | RSI=38.4 | Position: NONE\n"
        "2026-11-17 12:06:19,101 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered through 35\n"
        "2026-11-17 12:07:19,100 [stock/ZZ] INFO - Indicators | RSI=38.4 | Position: LONG\n"
        "2026-11-17 12:07:19,101 [stock/ZZ] INFO - Holding 0.1 ZZ | Entry=$1 | Current=$1\n")
    flat = ny_ns("2026-11-17 12:06:19")
    read = sl.read_bot_log(str(log), flat - HOUR)
    assert list(read["flat"]) == [flat] and list(read["held"]) == [flat + MIN]
    assert list(read["blocked"]) == [flat]
    assert len(sl.read_bot_log(str(log))["flat"]) == 2


def test_a_bar_the_bot_stepped_over_is_covered_and_a_long_silence_is_not():
    view = make_view([100.0] * 30)
    view["known"] = view["t"] + MIN
    looking_at = lambda bar, late=20: int(view["known"][bar]) + late * sl.NS_SEC   # noqa: E731
    # Bar 1 is stepped over (ticks 70 s apart), then nothing between bars 4 and 20.
    flat = np.array([looking_at(0, 55), looking_at(2, 5), looking_at(3), looking_at(4),
                     looking_at(20), looking_at(21)])
    covered = sl.covered_by_log(view, flat)
    # A tick answers for what came into view up to 90 s either side of it.
    assert list(np.nonzero(~covered)[0]) == list(range(6, 19)) + list(range(23, 30))
    # The same ticks, but the bot was holding a position when it looked at bar 3.
    covered = sl.covered_by_log(view, np.delete(flat, 2), held=np.array([looking_at(3)]))
    assert not covered[3] and covered[[0, 1, 2, 4]].all()
    assert not sl.covered_by_log(view, np.array([], dtype=np.int64)).any()
    assert not sl.covered_by_log(view, None).any()


@pytest.mark.parametrize("why", ["down", "holding"])
def test_where_the_bot_was_down_or_holding_the_replays_own_signal_is_used(tmp_path, why):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    alone = sl.build(reg, minutes, sessions, closes, {}, {})
    first = min(x["entry_t"] for x in alone["own"] + alone["own_open"])   # the replay's first own entry
    lo, hi = first - 20 * MIN, first + 20 * MIN
    logs = tmp_path / "logs"
    logs.mkdir()
    _bot_log(logs / "stock_zz.log", sessions, **{why: (lo, hi)})
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    entries = out["no_gate"] + out["no_gate_open"]
    assert entries and entries[0]["entry_t"] == first
    assert all(lo <= x["entry_t"] <= hi and x["gate_blocked"] and not x["from_log"] for x in entries)
    (ticker, count, of, first_alone, last_alone, has_log), = out["uncovered"]
    assert ticker == "ZZ" and has_log and 0 < count <= 42 and count < of
    assert lo - 2 * MIN <= first_alone <= last_alone <= hi     # a tick looks at the bar before it
    text = sl.render(out)
    assert f"ZZ: for {count} of its {of:,} minutes with the gate shut the bot's log has no tick" in text
    assert f"{len(entries)} of the {len(entries)} entries while the gate was shut are the replay's own" in text
    assert "are the bots' own logged signals" not in text


def test_a_log_that_starts_after_the_start_speaks_only_from_where_it_starts(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    alone = sl.build(reg, minutes, sessions, closes, {}, {})
    logs = tmp_path / "logs"
    logs.mkdir()
    _bot_log(logs / "stock_zz.log", sessions[9:])                # nothing for the first nine sessions
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    begins = sessions[9][1]
    own = [x["entry_t"] for x in alone["own"] + alone["own_open"]]
    early = [t for t in own if t < begins]
    assert early and len(early) < len(own), "the made-up bars must trade before and after, or this proves nothing"
    assert [x["entry_t"] for x in out["no_gate"] + out["no_gate_open"]] == early
    (ticker, count, of, first_alone, last_alone, has_log), = out["uncovered"]
    assert has_log and first_alone == sessions[0][1] and sessions[8][1] < last_alone < begins


def test_an_empty_or_missing_log_is_not_a_log_of_no_signals(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    reg["symbols"] = ["YY", "ZZ"]                                # the same bars under two names
    minutes["YY"] = minutes["ZZ"]
    alone = sl.build(reg, minutes, sessions, closes, {}, {})
    key = lambda x: (x["ticker"], x["entry_t"], x["exit_t"])    # noqa: E731
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "stock_zz.log").write_text("")                      # ZZ's log is empty, YY has none
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    assert len(out["no_gate"]) >= 4
    assert [key(x) for x in out["no_gate"]] == [key(x) for x in alone["no_gate"]]
    assert not any(x["from_log"] for x in out["no_gate"])
    (yy, count_yy, of_yy, _, _, yy_has_log), (zz, count_zz, of_zz, _, _, zz_has_log) = out["uncovered"]
    assert (yy, zz) == ("YY", "ZZ") and count_yy == of_yy == count_zz == of_zz
    assert zz_has_log and not yy_has_log
    text = sl.render(out)
    assert "YY: no bot log found" in text
    assert f"ZZ: for {count_zz:,} of its {of_zz:,} minutes with the gate shut the bot's log has no tick" in text
    assert "are the bots' own logged signals" not in text


def test_the_report_only_calls_entries_the_bots_own_when_every_one_is():
    reg, minutes, sessions, closes = _world(market_last=90.0)
    out = sl.build(reg, minutes, sessions, closes, {}, {})       # no logs: every entry is the replay's
    shut = [x for x in out["no_gate"] + out["no_gate_open"] if x["gate_blocked"]]
    text = sl.render(out)
    assert shut and "are the bots' own logged signals" not in text
    assert f"{len(shut)} of the {len(shut)} entries while the gate was shut are the replay's own signal" in text


# ── run from the folder the bots run in ────────────────────────────────────

def test_main_stops_in_a_folder_that_holds_none_of_the_bots_state_files(tmp_path, capsys, monkeypatch):
    """A side checkout has no logs, ledgers or state files. A report from
    there would be the replay's guesses, with nothing held back at the start."""
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched before refusing the folder"))
    with pytest.raises(SystemExit) as stop:
        sl.main(["--root", str(tmp_path), "--snapshot", str(tmp_path / "none.pkl")])
    assert "not the folder the bots run in" in str(stop.value) and "--root" in str(stop.value)
    assert "Shadow ledger:" not in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


# ── the headline numbers ─────────────────────────────────────────────────

def test_the_tally_counts_wins_dollars_and_profit_factor_at_ledger_prices():
    trades = [{"ledger_pct": 2.0, "pct": 1.8}, {"ledger_pct": 1.0, "pct": 0.8},
              {"ledger_pct": -5.0, "pct": -5.2}, {"ledger_pct": 0.0, "pct": -0.2}]
    t = sl.tally(trades)
    assert (t["n"], t["wins"]) == (4, 2)                         # breaking even is not a win
    assert t["usd"] == pytest.approx(-2.00)                      # (2 + 1 - 5 + 0)% of $100
    assert t["usd_after_slippage"] == pytest.approx(-2.80)       # the backtest's own slipped figures
    assert t["pf"] == pytest.approx(3.0 / 5.0)
    assert sl.tally(trades[:2])["pf"] is None                    # no losses: no profit factor
    assert sl.tally(trades, usd=10.0)["usd"] == pytest.approx(-0.20)
    assert sl.tally([])["n"] == 0 and sl.tally([])["usd"] == 0


def _result():
    """A result written out by hand: two closed trades, one open, every figure known."""
    t0 = pd.Timestamp("2026-11-18 15:00", tz="UTC").value        # 10:00 in New York
    won = {"ticker": "ZZ", "entry_t": t0, "exit_t": t0 + HOUR, "entry_px": 100.0, "exit_px": 102.0,
           "why": "trail", "ledger_pct": 2.0, "pct": 1.8,
           "gate_blocked": True, "from_log": True, "own_agrees": True, "adjusted_pct": None}
    lost = {"ticker": "YY", "entry_t": t0 + 2 * HOUR, "exit_t": t0 + 3 * HOUR, "entry_px": 50.0,
            "exit_px": 47.5, "why": "stop", "ledger_pct": -5.0, "pct": -5.2,
            "gate_blocked": False, "from_log": False, "own_agrees": False, "adjusted_pct": None}
    held = {"ticker": "XX", "entry_t": t0 + HOUR, "entry_px": 10.0, "mark_t": t0 + 4 * HOUR,
            "mark_px": 10.1, "ledger_pct": 1.0,
            "gate_blocked": True, "from_log": True, "own_agrees": True, "adjusted_pct": 1.5}
    return {"start": START, "last_bar": t0 + 4 * HOUR,
            "sessions": [("2026-11-17", True), ("2026-11-18", True), ("2026-11-19", False)],
            "held_at_start": [("QQ", None), ("LL", t0)],
            "no_gate": [won, lost], "no_gate_open": [held],
            "with_gate": [lost], "with_gate_open": [],
            "own": [won], "own_open": [], "price_gaps": [0.0, 0.001, -0.2],
            "logs_read": 3, "blocked_ticks": 7, "real_closed": 1, "real_open": 2,
            "uncovered": [], "rsi_check": [("ZZ", 100, 99), ("YY", 50, 50)],
            "cooling_at_start": [("CC", t0 + HOUR)], "unread_rows": 2,
            "banners": 6, "banner_bots": 3, "settings_wrong": [], "volume_refusals": [],
            "no_bars": []}


def test_report_prints_the_figures_it_was_given_in_new_york_time():
    text = sl.render(_result())
    for wanted in (
            "From 2026-11-16 19:00 ET to the last bar at 2026-11-18 14:00 ET.",
            "Sessions: 3. Gate shut on 2 of them, open on 2026-11-19.",
            "QQ was holding a position from before the start: still is, so it is left out.",
            "LL was holding a position from before the start: free to enter from 11-18 10:00 ET.",
            "CC had closed at a loss before the start and was still in its cooldown: "
            "free to enter from 11-18 11:00 ET.",
            "Rows of the bots' ledgers with a time that could not be read: 2.",
            "RSI: 150 ticks compared, 149 within 0.1 of the RSI the bots logged",
            "Startup banners covering the period: 6, from 3 of the 3 bots read. Each shows the sealed",
            "inside 1 of the trades above, and prices here are unadjusted, as the bots' are: "
            "XX entered 11-18 11:00 is +1.00% here, +1.50% adjusted for it.",
            "Real bots (gate on)      1 closed, 2 open",
            "Replay with the gate     1 closed, 0 open",
            "Replay with no gate      2 closed, 1 open",
            "Closed, no gate: 1 of 2 won, -$3.00 at $100 a trade, profit factor 0.40.",
            "The same after 0.10% slippage a side: -$3.40.",
            "Open, no gate: 1, +$1.00 at the last bar.",
            "Bot logs read: 3, holding 7 blocked-entry lines since the start. "
            "2 of the 3 entries above are taken from them.",
            "finding every entry itself: 1 closed, 0 open, +$2.00 closed.",
            "It puts an entry within 5 minutes of 2 of the 3 above.",
            "the bots recorded 3 prices since the start. The replay has the same "
            "price (within 0.005%) for 2 of them; the largest gap is 0.200%."):
        assert wanted in text, wanted
    row = {line.split()[0]: line.split() for line in text.splitlines()
           if line.startswith("    ") and line.split()[0] in ("ZZ", "YY", "XX")}
    assert row["ZZ"] == ["ZZ", "11-18", "10:00", "100.00", "11-18", "11:00", "102.00", "+2.00%",
                         "+$2.00", "shut", "bot", "log", "Trailing", "Stop"]
    assert row["YY"] == ["YY", "11-18", "12:00", "50.00", "11-18", "13:00", "47.50", "-5.00%",
                         "-$5.00", "open", "replay", "Stop", "Loss", "Triggered"]
    assert row["XX"] == ["XX", "11-18", "11:00", "10.00", "11-18", "14:00", "10.10", "+1.00%",
                         "+$1.00", "shut", "bot", "log"]


def test_the_csv_carries_every_shadow_trade_closed_and_open(tmp_path):
    rows = sl.csv_rows(_result())
    assert rows[0] == {
        "ticker": "ZZ", "entry_time": "2026-11-18T15:00:00+00:00",
        "exit_time": "2026-11-18T16:00:00+00:00", "entry_price": 100.0, "exit_price": 102.0,
        "exit_reason": "Trailing Stop", "gross_pct": 2.0, "pnl_usd": 2.0,
        "gate_at_entry": "shut", "entry_from": "bot log", "mode": "SHADOW"}
    assert (rows[1]["ticker"], rows[1]["pnl_usd"], rows[1]["gate_at_entry"], rows[1]["entry_from"]) \
        == ("YY", -5.0, "open", "replay")
    still = rows[2]                                              # open: entered, nothing else
    assert (still["ticker"], still["entry_price"], still["gate_at_entry"]) == ("XX", 10.0, "shut")
    assert [still[k] for k in ("exit_time", "exit_price", "exit_reason", "gross_pct", "pnl_usd")] == [""] * 5
    path = tmp_path / "shadow.csv"
    sl.write_csv(_result(), str(path))
    written = list(csv.DictReader(open(path)))
    assert [r["ticker"] for r in written] == ["ZZ", "YY", "XX"]
    assert list(written[0]) == sl.CSV_FIELDS


# ── B: a ticker held from before the start, through build ───────────────────

def test_a_ticker_held_from_before_the_start_trades_nothing_until_it_is_free():
    reg, minutes, sessions, closes = _world()
    start = sl.start_ns(reg)
    stamp = lambda ns: pd.Timestamp(ns, tz="UTC").isoformat()    # noqa: E731
    free_run = sl.build(reg, minutes, sessions, closes, {}, {})
    assert len(free_run["no_gate"]) >= 2, "the made-up bars must trade, or this proves nothing"
    first = free_run["no_gate"][0]["entry_t"]
    left = first + HOUR                                          # the real position closed after that, at a loss
    ledgers = {"ZZ": [_row(stamp(start - 72 * HOUR), stamp(left), -5.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers, {})
    assert out["held_at_start"] == [("ZZ", left + COOL)]
    entered = [x["entry_t"] for key in ("no_gate", "no_gate_open", "own", "own_open") for x in out[key]]
    assert entered and min(entered) >= left + COOL               # the first entry is gone, the rest are not
    assert out["real_closed"] == 0                               # entered before the start: not a v5 trade

    still_held = sl.build(reg, minutes, sessions, closes, {}, {"ZZ": stamp(start - 72 * HOUR)})
    assert still_held["held_at_start"] == [("ZZ", None)]
    assert [still_held[key] for key in ("no_gate", "no_gate_open", "own", "own_open")] == [[], [], [], []]
    assert still_held["real_open"] == 0
    assert "ZZ was holding a position from before the start: still is" in sl.render(still_held)


def test_no_trade_is_entered_before_the_start_even_with_earlier_sessions_in_view():
    reg, minutes, _, closes = _world()
    _, _, every_session = _minutes()                             # twenty sessions before the start, twenty after
    start = sl.start_ns(reg)
    early, _ = sl.replay("ZZ", sl.bot_view(minutes["ZZ"], every_session), 0)
    assert early and early[0]["entry_t"] < start, "the made-up bars must trade before the start"
    out = sl.build(reg, minutes, every_session, closes, {}, {})
    entered = [x["entry_t"] for key in ("no_gate", "no_gate_open", "own", "own_open",
                                        "with_gate", "with_gate_open") for x in out[key]]
    assert entered and min(entered) >= start


def test_real_trades_are_counted_from_the_start_on_and_not_before():
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    day = timedelta(days=1)
    ledgers = {"ZZ": [
        _row((start - 3 * day).isoformat(), (start - 2 * day).isoformat(), 1.0),     # before: v4's
        _row(start.isoformat(), (start + day).isoformat(), 1.0),                     # at the start: counts
        _row((start + day).isoformat(), (start + 2 * day).isoformat(), 1.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers, {"ZZ": start.isoformat()})
    assert out["real_closed"] == 2 and out["real_open"] == 1


# ── C: logs with the gate shut on some sessions and open on others ──────────

def _write_log(folder, sessions, ticks, name="stock_zz.log"):
    """A log folder with one bot's log: running and holding nothing through
    every session, and logging a blocked entry at each of `ticks`."""
    folder.mkdir(exist_ok=True)
    _bot_log(folder / name, sessions)
    with open(folder / name, "a") as handle:
        handle.write("".join(_blocked_line(t) for t in ticks))
    return str(folder)


def test_with_logs_a_gate_that_reopens_goes_back_to_the_replays_own_entries(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    # Shut for the first three sessions, open from the fourth.
    closes += [(date.fromisoformat(s[0]), 90.0 if i < 2 else 200.0) for i, s in enumerate(sessions)]
    tick = sessions[2][1] + 100 * MIN + 30 * sl.NS_SEC
    before_start = sl.start_ns(reg) - 24 * HOUR
    out = sl.build(reg, minutes, sessions, closes, {}, {},
                   log_dir=_write_log(tmp_path / "logs", sessions, [before_start, tick]))
    assert [b for _, b in out["sessions"]][:5] == [True, True, True, False, False]
    assert out["blocked_ticks"] == 1                             # the line from before the start is not counted
    entries = out["no_gate"] + out["no_gate_open"]
    kinds = [(x["gate_blocked"], x["from_log"]) for x in entries]
    assert kinds[0] == (True, True)                              # gate shut: the bot's logged signal
    assert entries[0]["entry_t"] == sessions[2][1] + 99 * MIN
    assert (False, False) in kinds, "the made-up bars must trade while the gate is open"
    assert (True, False) not in kinds and (False, True) not in kinds
    # The gated replay takes the open-gate entries and never the logged one.
    assert out["with_gate"] + out["with_gate_open"]
    assert all(x["entry_t"] >= sessions[3][1] for x in out["with_gate"] + out["with_gate_open"])


def test_an_entry_logged_on_the_first_bar_of_a_session_is_still_from_the_log(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    tick = sessions[2][1] + 90 * sl.NS_SEC                       # 09:31:30: the 09:30 bar has finished
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=_write_log(tmp_path / "logs", sessions, [tick]))
    entries = out["no_gate"] + out["no_gate_open"]
    assert len(entries) == 1 and entries[0]["entry_t"] == sessions[2][1]
    assert entries[0]["from_log"] and entries[0]["gate_blocked"]


def test_each_entry_is_checked_against_the_replay_finding_its_own(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    own = sl.build(reg, minutes, sessions, closes, {}, {})["own"]
    assert own, "the made-up bars must trade, or this proves nothing"
    same_bar = own[0]["entry_t"] + MIN + 30 * sl.NS_SEC          # the bot looking at the bar the replay entered on
    elsewhere = sessions[2][1] + 100 * MIN + 30 * sl.NS_SEC
    assert all(abs(x["entry_t"] - elsewhere) > 30 * MIN for x in own)
    for tick, agrees in ((same_bar, True), (elsewhere, False)):
        out = sl.build(reg, minutes, sessions, closes, {}, {},
                       log_dir=_write_log(tmp_path / f"logs_{agrees}", sessions, [tick]))
        assert [x["own_agrees"] for x in out["no_gate"] + out["no_gate_open"]] == [agrees]


def test_the_signal_log_is_found_and_only_its_rows_since_the_start_are_compared(tmp_path):
    reg, minutes, sessions, closes = _world()
    view = sl.bot_view(minutes["ZZ"], sessions)
    k = int(np.searchsorted(view["t"], sessions[2][1] + 100 * MIN))
    stamp = lambda ns: pd.Timestamp(int(ns), tz="UTC").isoformat()    # noqa: E731
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "signal_log_stock-zz.csv").write_text(
        "timestamp,pair,candle_time,close\n"
        f"{stamp(sl.start_ns(reg) - HOUR)},STOCK-ZZ,x,1.0\n"                      # before the start
        f"{stamp(view['t'][k] + MIN + 5 * sl.NS_SEC)},STOCK-ZZ,x,{view['px'][k]:.8f}\n")
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    assert out["price_gaps"] == pytest.approx([0.0], abs=1e-6)


# ── D: the price is the unadjusted one, the RSI the adjusted one's ──────────

def test_prices_are_the_unadjusted_ones_and_the_rsi_is_the_adjusted_ones():
    ts, adjusted, sessions = _minutes()
    paid = sessions[25][1] - HOUR                                # a dividend goes ex on this session
    raw = np.where(ts < paid, adjusted * 1.03, adjusted)         # what the bots saw and booked before it
    plain = sl.bot_view((ts, adjusted), sessions)
    view = sl.bot_view((ts, adjusted, raw), sessions)
    on_raw = backtest_view(ts, raw, sessions)
    assert not np.array_equal(on_raw["rsi"], backtest_view(ts, adjusted, sessions)["rsi"], equal_nan=True), \
        "the dividend must move the RSI"
    for key in ("t", "sess", "rsi", "prev", "known"):
        assert np.array_equal(view[key], plain[key], equal_nan=True), key
    assert np.array_equal(view["px"], on_raw["px"]) and not np.array_equal(view["px"], plain["px"])
    assert np.array_equal(sl.bot_view((ts, adjusted, None), sessions)["px"], plain["px"])


def test_the_ledger_books_the_unadjusted_price():
    reg, minutes, sessions, closes = _world()
    ts, px = minutes["ZZ"]
    plain = sl.build(reg, minutes, sessions, closes, {}, {})["no_gate"]
    booked = sl.build(reg, {"ZZ": (ts, px, px * 1.03)}, sessions, closes, {}, {})["no_gate"]
    assert plain and [x["entry_t"] for x in booked] == [x["entry_t"] for x in plain]
    assert [x["entry_px"] for x in booked] == pytest.approx([x["entry_px"] * 1.03 for x in plain])
    assert [x["exit_px"] for x in booked] == pytest.approx([x["exit_px"] * 1.03 for x in plain])


# ── E: the bots' files, read from the folder given ──────────────────────────

def test_ledgers_and_state_files_are_the_simulated_bots_own(tmp_path):
    (tmp_path / "completed_trades_stock_zz_paper.csv").write_text(
        "ticker,entry_time,exit_time,pnl_usd\n"
        "zz,2026-11-13T18:58:00+00:00,2026-11-19T15:31:00+00:00,1.79\n"
        "ZZ,2026-11-20T15:00:00+00:00,2026-11-20T16:00:00+00:00,-5.0\n")
    (tmp_path / "completed_trades_stock_yy_live.csv").write_text(
        "ticker,entry_time,exit_time,pnl_usd\nYY,2026-11-20T15:00:00+00:00,2026-11-20T16:00:00+00:00,1.0\n")
    (tmp_path / "state_stock_zz_paper.json").write_text(
        json.dumps({"position": "LONG", "entry_time": "2026-11-13T18:58:00+00:00"}))
    (tmp_path / "state_stock_yy_paper.json").write_text(json.dumps({"position": "NONE", "entry_time": None}))
    (tmp_path / "state_stock_xx_paper.json").write_text("{ not json")
    (tmp_path / "state_stock_ww_live.json").write_text(
        json.dumps({"position": "LONG", "entry_time": "2026-11-13T18:58:00+00:00"}))
    trades = sl.real_trades(str(tmp_path))
    assert list(trades) == ["ZZ"] and len(trades["ZZ"]) == 2
    assert sl.real_open(str(tmp_path)) == {"ZZ": "2026-11-13T18:58:00+00:00"}


def test_main_reads_ledgers_state_and_logs_from_the_root_it_is_given(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched although a snapshot was given"))
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    (tmp_path / "reg.json").write_text(json.dumps(reg))
    (tmp_path / "snap.pkl").write_bytes(pickle.dumps(
        {"minutes": minutes, "sessions": sessions, "market_closes": closes, "fetched": "made up"}))
    root = tmp_path / "root"
    root.mkdir()
    (root / "completed_trades_stock_zz_paper.csv").write_text(
        "ticker,entry_time,exit_time,pnl_usd\n"
        f"ZZ,{(start + timedelta(days=1)).isoformat()},{(start + timedelta(days=2)).isoformat()},1.0\n")
    (root / "state_stock_zz_paper.json").write_text(
        json.dumps({"position": "LONG", "entry_time": (start + timedelta(days=3)).isoformat()}))
    _write_log(root / "logs", sessions, [sessions[2][1] + 100 * MIN + 30 * sl.NS_SEC])
    assert sl.main(["--registration", str(tmp_path / "reg.json"), "--snapshot", str(tmp_path / "snap.pkl"),
                    "--root", str(root)]) == 0
    text = capsys.readouterr().out
    assert "Real bots (gate on)      1 closed, 1 open" in text
    assert "Bot logs read: 1, holding 1 blocked-entry lines since the start. 1 of the 1 entries" in text


def test_main_refuses_a_live_ledger_name_before_it_fetches_anything(tmp_path, monkeypatch):
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched before refusing the name"))
    with pytest.raises(SystemExit) as stop:
        sl.main(["--csv", str(tmp_path / "trades.csv"), "--snapshot", str(tmp_path / "none.pkl")])
    assert "Will not write" in str(stop.value)


def test_main_fetches_once_and_then_prints_the_same_report_from_the_snapshot(tmp_path, monkeypatch, capsys):
    reg, minutes, sessions, closes = _world()
    (tmp_path / "reg.json").write_text(json.dumps(reg))
    calls = []

    def fetch_once(_reg):
        calls.append(1)
        return {"minutes": minutes, "sessions": sessions, "market_closes": closes, "fetched": "made up"}

    monkeypatch.setattr(sl, "fetch", fetch_once)
    snap = tmp_path / "kept" / "snap.pkl"
    args = ["--registration", str(tmp_path / "reg.json"), "--snapshot", str(snap), "--root", str(bots_folder(tmp_path))]
    assert sl.main(args) == 0
    first = capsys.readouterr().out
    assert snap.exists() and sl.main(args) == 0
    assert capsys.readouterr().out == first and calls == [1]


# ── F: the sealed rule, every number of it ──────────────────────────────────

@pytest.mark.parametrize("key, value", [
    ("rsi_period", 9), ("oversold", 30), ("overbought", 70), ("stop_loss_pct", 4.0),
    ("take_profit_pct", 10.0), ("trailing_stop_pct", 2.0), ("trailing_activation_pct", 2.0),
    ("cooldown_hours_after_loss", 0), ("trade_amount_usd", 10.0),
])
def test_every_sealed_number_is_checked_and_a_missing_one_is_a_difference(key, value):
    reg = copy.deepcopy(sl.registration())
    reg["config"][key] = value
    wrong = sl.rule_mismatches(reg)
    assert len(wrong) == 1 and wrong[0].startswith(key)
    del reg["config"][key]
    wrong = sl.rule_mismatches(reg)
    assert len(wrong) == 1 and wrong[0].startswith(key)


def test_a_different_gate_symbol_is_named():
    reg = copy.deepcopy(sl.registration())
    reg["config"]["trend_gate"]["symbol"] = "QQQ"
    wrong = sl.rule_mismatches(reg)
    assert len(wrong) == 1 and wrong[0].startswith("trend_gate.symbol")


def test_gate_averages_exactly_the_number_of_closes_it_is_given():
    sessions = [("2026-11-17", 0, 0)]
    # Fifty closes back is in the average; fifty-one back is not.
    assert list(sl.gate_by_session(sessions, _closes([1000.0, 200.0] + [100.0] * 48 + [101.0]), 50)) == [True]
    assert list(sl.gate_by_session(sessions, _closes([1000.0] + [100.0] * 49 + [100.5]), 50)) == [False]


# ── G: times, and the edges of a minute ─────────────────────────────────────

def test_times_are_utc_moments_whatever_zone_they_are_written_in():
    assert sl.to_ns("2026-11-18T14:30:00+00:00") == OPEN
    assert sl.to_ns("2026-11-18T09:30:00-05:00") == OPEN         # the same moment, written in New York
    assert sl.to_ns("2026-11-18 14:30:00") == OPEN               # no zone: UTC
    assert sl.start_ns({"started": "2026-11-17"}) == START
    assert sl.start_ns(sl.registration()) == pd.Timestamp(sl.registration()["started"], tz="UTC").value


def test_a_tick_exactly_on_the_minute_sees_the_bar_that_has_just_finished():
    sessions = [("2026-11-18", OPEN, OPEN + 390 * MIN)]
    view = make_view([100, 101, 102, 103])
    view["t"] = np.array([OPEN, OPEN, OPEN + MIN, OPEN + 2 * MIN])
    view["known"] = sl.known_at(view, sessions)
    assert sl.seen_index(view, OPEN) == 0                        # 09:30:00: the look at the open
    assert sl.seen_index(view, OPEN + MIN) == 1                  # 09:31:00: the 09:30 bar
    assert sl.seen_index(view, OPEN + 2 * MIN) == 2


def test_a_session_with_no_look_at_the_open_starts_with_a_bar():
    sessions = [("2026-11-18", OPEN, OPEN + 390 * MIN)]
    view = make_view([100, 101], first=OPEN + 5 * MIN)           # nothing printed before 09:35
    assert list(sl.known_at(view, sessions) - OPEN) == [6 * MIN, 7 * MIN]


def test_a_block_logged_before_the_first_bar_marks_nothing_and_one_on_it_marks_it():
    view = make_view([100.0] * 5)
    view["known"] = view["t"] + MIN
    early = int(view["t"][0]) - 30 * MIN
    assert not sl.logged_entries(view, np.array([early])).any()
    on_first = int(view["known"][0]) + sl.NS_SEC
    assert list(np.nonzero(sl.logged_entries(view, np.array([early, on_first])))[0]) == [0]


def test_the_gate_stays_lined_up_when_the_replay_starts_late():
    view = make_view([100.0] * 10)
    wanted = np.zeros(10, dtype=bool)
    wanted[[6, 8]] = True
    block = np.zeros(10, dtype=bool)
    block[6] = True                                              # the gate refuses the first of them
    _, still = sl.replay("ZZ", view, int(view["t"][5]), block=block, entries=wanted)
    assert still["entry_t"] == int(view["t"][8])
    _, still = sl.replay("ZZ", view, int(view["t"][6]), entries=wanted)
    assert still["entry_t"] == int(view["t"][6])                 # free from a moment includes that moment
    assert still["mark_t"] == int(view["t"][-1])


def test_the_edges_of_what_holds_a_ticker():
    at_start = pd.Timestamp(START, tz="UTC").isoformat()
    assert sl.free_from([], at_start, START, COOL) == START      # opened at the start: a v5 position
    assert sl.free_from([_row(at_start, "2026-11-20T14:30:00+00:00", -5.0)], None, START, COOL) == START
    flat = [_row("2026-11-16T14:30:00+00:00", "2026-11-20T14:30:00+00:00", 0.0)]
    assert sl.free_from(flat, None, START, COOL) == sl.to_ns("2026-11-20T14:30:00+00:00")   # no loss, no cooldown
    torn = [{"entry_time": "2026-11-16T14:30:00+00:00", "exit_time": "2026-11-2", "pnl_usd": "n/a"},
            {"entry_time": "2026-11-16T14:30:00+00:00"},
            _row("2026-11-13T18:58:00+00:00", "2026-11-19T15:31:00+00:00", 1.79)]
    assert sl.free_from(torn, None, START, COOL) == sl.to_ns("2026-11-19T15:31:00+00:00")   # a torn row is skipped


def test_the_replays_own_entry_is_the_backtests_at_the_line_itself():
    view = make_view([100.0] * 4, rsi=[36.0, 35.0, 36.0, 34.9], prev=[35.0, 34.9, 34.9, 34.0])
    assert list(sl.own_entries(view)) == [False, True, True, False]
    before = {key: value.copy() for key, value in view.items()}
    sl.with_entries(view, np.array([True, False, False, False]))
    assert all(np.array_equal(view[key], before[key]) for key in view)   # the view given is left as it was


def test_the_window_for_the_same_entry_includes_its_edge():
    others = np.array([OPEN], dtype=np.int64)
    assert sl.matched(OPEN + 5 * MIN, others) and sl.matched(OPEN - 5 * MIN, others)
    assert not sl.matched(OPEN + 5 * MIN + 1, others)


def test_price_gaps_skip_rows_from_before_the_start_and_before_the_first_bar(tmp_path):
    view = make_view([100.0, 101.0, 102.0])
    view["known"] = view["t"] + MIN
    stamp = lambda ns: pd.Timestamp(int(ns), tz="UTC").isoformat()    # noqa: E731
    path = tmp_path / "signal.csv"
    path.write_text("timestamp,close\n"
                    f"{stamp(view['t'][0] - HOUR)},50.0\n"            # before anything was seen
                    f"{stamp(view['t'][0] + MIN + 5 * sl.NS_SEC)},100.0\n"
                    f"{stamp(view['t'][2] + MIN + 5 * sl.NS_SEC)},102.0\n")
    assert sl.price_gaps(view, str(path)) == pytest.approx([0.0, 0.0])
    assert sl.price_gaps(view, str(path), since_ns=int(view["t"][2])) == pytest.approx([0.0])


# ── H: the log's clock is the machine's, pinned so the test means it ────────

@pytest.fixture
def machine_in_new_york():
    """The bots stamp their logs in the machine's local time. Pin it for one
    test, so it means the same on a laptop in New York and a container in UTC."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    yield
    if before is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = before
    time.tzset()


def test_a_log_line_is_read_in_the_machines_time_and_only_entry_blocks_count(tmp_path, machine_in_new_york):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-11-17 12:06:19,101 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered through 35 "
        "(35.0 -> 38.4); SPY closed 740.04 on 2026-11-16: entries off\n"
        "2026-11-17 12:07:19,101 [stock/ZZ] INFO - ⚠️  BUY blocked: cooldown 1.0h / 6h after loss\n"
        "2026-11-17 12:08:19,101 [stock/ZZ] INFO - ⚠️  BUY blocked: volume ratio 0.40 < 1.00\n"
        "2026-07-15 12:06:19,101 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered through 35\n")
    assert list(sl.read_bot_log(str(log))["blocked"]) == [
        pd.Timestamp("2026-07-15 16:06:19", tz="UTC").value,     # summer, UTC-4; and oldest first
        pd.Timestamp("2026-11-17 17:06:19", tz="UTC").value]     # winter, UTC-5
    edge = pd.Timestamp("2026-11-17 17:06:19", tz="UTC").value
    assert len(sl.read_bot_log(str(log), since_ns=edge)["blocked"]) == 1   # a line at the start itself counts
    assert len(sl.read_bot_log(str(log), since_ns=edge + 1)["blocked"]) == 0


# ── I: more than one ticker ─────────────────────────────────────────────────

def test_two_tickers_are_added_up_and_listed_in_the_order_they_were_entered():
    reg, minutes, sessions, closes = _world()
    ts, px, _ = _minutes(seed=5)
    reg["symbols"] = ["ZZ", "YY"]
    minutes["YY"] = (ts, px)
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    since = _row((start + timedelta(days=1)).isoformat(), (start + timedelta(days=2)).isoformat(), 1.0)
    out = sl.build(reg, minutes, sessions, closes, {"ZZ": [since], "YY": [since, since]},
                   {"ZZ": (start + timedelta(days=3)).isoformat(), "YY": (start + timedelta(days=3)).isoformat()})
    assert out["real_closed"] == 3 and out["real_open"] == 2

    def alone(ticker):
        one = dict(reg, symbols=[ticker])
        return sl.build(one, minutes, sessions, closes, {}, {})["no_gate"]

    joined = [x["entry_t"] for x in alone("ZZ") + alone("YY")]
    assert joined != sorted(joined), "the two tickers' trades must interleave, or this proves nothing"
    assert [x["entry_t"] for x in out["no_gate"]] == sorted(joined)
    assert {x["ticker"] for x in out["no_gate"]} == {"ZZ", "YY"}


# ── the first tick once a ticker is free ──────────────────────────────────────

def test_the_first_tick_after_the_ticker_is_free_is_not_cut_off():
    # Free at 09:35:10 on the bot's clock. Its next tick, a minute later, is
    # looking at the 09:35 bar, and that bar's own time is before 09:35:10.
    view = make_view([100.0] * 10)
    view["known"] = view["t"] + MIN
    free = OPEN + 5 * MIN + 10 * sl.NS_SEC
    wanted = sl.logged_entries(view, np.array([free + MIN]))
    assert list(np.nonzero(wanted)[0]) == [5]
    _, still = sl.replay("ZZ", view, free, entries=wanted)
    assert still is not None and still["entry_t"] == OPEN + 5 * MIN
    # A thin ticker with no 09:35 bar: that tick is still looking at 09:34.
    thin = {key: np.delete(value, 5) for key, value in view.items()}
    wanted = sl.logged_entries(thin, np.array([free + MIN]))
    _, still = sl.replay("ZZ", thin, free, entries=wanted)
    assert still is not None and still["entry_t"] == OPEN + 4 * MIN


def test_the_replays_own_signal_counts_from_the_first_bar_seen_once_free():
    free = OPEN + 5 * MIN + 10 * sl.NS_SEC

    def enters(bar):
        rsi, prev = [50.0] * 10, [50.0] * 10
        prev[bar], rsi[bar] = 34.0, 36.0
        view = make_view([100.0] * 10, rsi=rsi, prev=prev)
        view["known"] = view["t"] + MIN
        return sl.replay("ZZ", view, free)[1] is not None

    assert not enters(4)            # the bar the bot was looking at when it came free
    assert enters(5)                # the 09:35 bar, first seen at 09:36:00


def test_a_block_logged_inside_the_cooldown_is_no_entry_and_the_first_after_it_is(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    left = sessions[2][1] + 5 * MIN + 10 * sl.NS_SEC            # a loss at 09:35:10, third day
    free = left + COOL                                          # 15:35:10 on the bot's clock
    stamp = lambda ns: pd.Timestamp(ns, tz="UTC").isoformat()   # noqa: E731
    ledgers = {"ZZ": [_row(stamp(sl.start_ns(reg) - 24 * HOUR), stamp(left), -5.0)]}
    logs = tmp_path / "logs"
    logs.mkdir()

    def entered(tick):
        _write_log(logs, sessions, [tick])
        out = sl.build(reg, minutes, sessions, closes, ledgers, {}, log_dir=str(logs))
        assert out["held_at_start"] == [("ZZ", free)]
        return [x["entry_t"] for x in out["no_gate"] + out["no_gate_open"]]

    # Either tick is looking at the 15:34 bar, which finished at 15:35:00.
    assert entered(free - 5 * sl.NS_SEC) == []                  # 15:35:05, still cooling
    assert entered(free + 20 * sl.NS_SEC) == [sessions[2][1] + 364 * MIN]


def test_the_replays_own_signal_on_a_bar_seen_before_the_ticker_was_free_is_no_entry(monkeypatch):
    reg, minutes, sessions, closes = _world(market_last=110.0)  # gate open, no logs
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]
    sessions = sessions[:2]
    first, second = sessions[0][1], sessions[1][1]
    left = first + 2 * MIN + 10 * sl.NS_SEC                     # a loss; cools until after the close
    stamp = lambda ns: pd.Timestamp(ns, tz="UTC").isoformat()   # noqa: E731
    ledgers = {"ZZ": [_row(stamp(sl.start_ns(reg) - 24 * HOUR), stamp(left), -5.0)]}

    def entered(bar):
        view = make_view([100.0] * 10)                          # five bars each day
        view["t"] = np.r_[first + np.arange(5) * MIN, second + np.arange(5) * MIN]
        view["sess"] = np.repeat([0, 1], 5)
        view["prev"][bar], view["rsi"][bar] = 34.0, 36.0
        view["known"] = sl.known_at(view, sessions)
        view["last"] = (int(view["t"][-1]), 100.0)
        monkeypatch.setattr(sl, "bot_view", lambda series, sessions: view)
        out = sl.build(reg, minutes, sessions, closes, ledgers, {})
        return [x["entry_t"] for x in out["no_gate"] + out["no_gate_open"]]

    assert entered(4) == []         # the day's last bar: what the bot was looking at all evening
    assert entered(5) == [second]   # the next open, the first thing seen once free


# ── rows that cannot be read, and nothing to replay ───────────────────────────

@pytest.mark.parametrize("blank", ["", None, "NaT"])
def test_a_blank_or_missing_time_is_an_error_not_the_beginning_of_time(blank):
    with pytest.raises(ValueError):
        sl.to_ns(blank)


def test_a_ledger_row_with_a_blank_time_does_not_hold_the_ticker():
    no_entry = [_row("", "2026-11-20T14:30:00+00:00", -5.15)]
    assert sl.free_from(no_entry, None, START, COOL) == START
    no_exit = [_row("2026-11-13T18:58:00+00:00", None, 1.79)]
    assert sl.free_from(no_exit, None, START, COOL) == START


def _log_a_block(logs, tick):
    (logs / "stock_zz.log").write_text(_blocked_line(tick))


def test_an_entry_the_replay_found_is_not_the_bots_because_a_block_was_logged_a_minute_later(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=110.0)
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]      # gate open throughout
    first = sl.build(reg, minutes, sessions, closes, {}, {})["no_gate"][0]
    view = sl.bot_view(minutes["ZZ"], sessions)
    at = int(np.nonzero(view["t"] == first["entry_t"])[0][-1])
    _log_a_block(tmp_path, int(view["known"][at + 1]) + 20 * sl.NS_SEC)  # looking at the next moment
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(tmp_path))
    same = [x for x in out["no_gate"] if x["entry_t"] == first["entry_t"]]
    assert len(same) == 1 and not same[0]["gate_blocked"]
    assert not same[0]["from_log"]


@pytest.mark.parametrize("unreadable", ["not a time", "", None])
def test_a_ledger_row_whose_time_cannot_be_read_is_left_out_and_the_report_says_so(unreadable):
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    after = (start + timedelta(days=1)).isoformat()
    ledgers = {"ZZ": [_row(unreadable, after, -5.0), _row(after, after, 1.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers, {})
    assert out["held_at_start"] == []
    assert out["real_closed"] == 1 and out["unread_rows"] == 1
    assert "could not be read: 1." in sl.render(out)
    assert "could not be read" not in sl.render(sl.build(reg, minutes, sessions, closes, {}, {}))


def test_before_the_first_session_the_report_still_prints():
    reg, minutes, sessions, closes = _world()
    out = sl.build(reg, minutes, [], closes, {}, {})
    assert out["sessions"] == [] and out["no_gate"] == [] and out["own"] == []
    assert "made no entry" in sl.render(out)
    ts, px = minutes["ZZ"]
    late = ts >= sessions[0][2]                                  # no bar until the session was over
    out = sl.build(reg, {"ZZ": (ts[late], px[late])}, sessions[:1], closes, {}, {})
    assert "made no entry" in sl.render(out)


def test_a_cooldown_running_past_the_start_is_not_called_holding_a_position():
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    lost = {"ZZ": [_row((start - timedelta(hours=9)).isoformat(),
                        (start - timedelta(hours=3)).isoformat(), -5.0)]}
    out = sl.build(reg, minutes, sessions, closes, lost, {})
    free = sl.start_ns(reg) + 3 * HOUR
    assert out["held_at_start"] == [] and out["cooling_at_start"] == [("ZZ", free)]
    text = sl.render(out)
    assert "was holding a position" not in text and "still in its cooldown" in text
    assert all(x["entry_t"] >= free for x in out["no_gate"] + out["no_gate_open"])

    held = {"ZZ": [_row((start - timedelta(hours=9)).isoformat(),
                        (start + timedelta(hours=30)).isoformat(), -5.0)]}
    out = sl.build(reg, minutes, sessions, closes, held, {})
    assert out["held_at_start"] == [("ZZ", sl.start_ns(reg) + 36 * HOUR)]
    assert out["cooling_at_start"] == []
    assert "ZZ was holding a position from before the start" in sl.render(out)


# ── the bar of a session's last minute ────────────────────────────────────────

def _two_sessions(last_minute=100.0, overnight=100.0, minutes=390):
    """Two sessions of flat one-minute bars at 100, a print before each open.
    The first session's last-minute bar and the print before the second open
    are priced as given; the second session carries on from that print."""
    first, second = OPEN, OPEN + 24 * HOUR
    ts = ([first - 20 * MIN] + [first + k * MIN for k in range(minutes)]
          + [second - 20 * MIN] + [second + k * MIN for k in range(minutes)])
    px = ([100.0] * minutes + [last_minute] + [overnight] * (minutes + 1))
    sessions = [("2026-11-18", first, first + minutes * MIN),
                ("2026-11-19", second, second + minutes * MIN)]
    return (np.array(ts, dtype=np.int64), np.array(px, dtype=float)), sessions


def test_the_bar_of_a_sessions_last_minute_is_not_a_moment_the_bot_decides_on():
    series, sessions = _two_sessions()
    view = sl.bot_view(series, sessions)
    closes = np.array([s[2] for s in sessions])[view["sess"]]
    assert (view["known"] < closes).all()                       # seen while the market was open
    assert not (view["t"] == closes - MIN).any()                # so never the 15:59 bar
    for _, opened, closed in sessions:
        assert (view["t"] == closed - 2 * MIN).sum() == 1       # the 15:58 bar is still there
        assert (view["t"] == opened).sum() == 2                 # and the look at the open, and the first bar
    assert len({len(view[key]) for key in ("t", "px", "rsi", "prev", "sess", "known")}) == 1


def test_a_half_day_loses_its_own_last_minute_and_no_other():
    series, sessions = _two_sessions(minutes=210)               # 09:30 to 13:00
    view = sl.bot_view(series, sessions)
    in_first = view["t"][view["sess"] == 0]
    assert in_first[-1] == sessions[0][2] - 2 * MIN             # 12:58, not 12:59
    assert len(in_first) == 1 + 210 - 1                         # the look at the open, every bar but the last


def test_a_stop_first_touched_in_the_last_minute_is_taken_at_the_next_open():
    # 100 all day, 94 in the last minute (through the 5% stop), 93 before the next open.
    series, sessions = _two_sessions(last_minute=94.0, overnight=93.0)
    view = sl.bot_view(series, sessions)
    wanted = np.zeros(len(view["t"]), dtype=bool)
    wanted[5] = True
    closed, still = sl.replay("ZZ", view, START, entries=wanted)
    assert still is None and len(closed) == 1
    trade = closed[0]
    assert trade["why"] == "stop"
    assert trade["exit_t"] == sessions[1][1]                    # the look at the next open
    assert trade["exit_px"] == 93.0                             # at the price the bot saw then


def test_an_open_position_is_marked_at_the_last_price_in_hand_though_no_bot_decided_on_it():
    series, sessions = _two_sessions()
    series[1][-1] = 103.0                                       # the last minute of the last session
    series[1][-2] = 101.0                                       # the minute before it
    view = sl.bot_view(series, sessions)
    assert view["t"][-1] == sessions[1][2] - 2 * MIN            # the last bar a bot decides on
    wanted = np.zeros(len(view["t"]), dtype=bool)
    wanted[5] = True
    closed, still = sl.replay("ZZ", view, START, entries=wanted)
    assert closed == []
    assert still["mark_t"] == sessions[1][2] - MIN
    assert still["mark_px"] == 103.0 and still["ledger_pct"] == pytest.approx(3.0)


def test_no_trade_enters_or_leaves_in_a_sessions_last_minute_and_the_report_says_so():
    reg, minutes, sessions, closes = _world()
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    assert out["last_bar"] == sessions[-1][2] - MIN             # the last bar in hand
    last_minutes = {s[2] - MIN for s in sessions}
    for key in ("no_gate", "no_gate_open", "own", "own_open"):
        for trade in out[key]:
            assert trade["entry_t"] not in last_minutes
            assert trade.get("exit_t") not in last_minutes
    assert "No decision is made on the bar of a session's last minute" in sl.render(out)


# ── what the bots say they are running ──────────────────────────────────────

def _banner(when, rsi="35/65", stop="5.0", target="8.0", size="100.0", gate=True,
            strategy="RSI_MEAN_REVERSION"):
    """The lines a bot logs each time it starts. `when` is New York wall time."""
    lines = ["=" * 60, "Stock Trading Bot — ZZ (PAPER)", f"  Strategy: {strategy}",
             f"  RSI {rsi} | SL={stop}% | TP={target}%",
             f"  RSI filter: [40.0–70.0] | Trade size: ${size}",
             "  Base URL: https://paper-api.alpaca.markets/v2"]
    if gate:
        lines.append("  Trend gate: no new entry while SPY's last close is below its 50-session average")
    lines += ["=" * 60, "State loaded: position=NONE"]
    return "".join(_logged(when, line) for line in lines)


def _logged(when, text):
    return f"{when:%Y-%m-%d %H:%M:%S},000 [stock/ZZ] INFO - {text}\n"


def _printed(**changed):
    """What a banner showing the sealed settings is read as."""
    return {"at": "2026-11-16 10:25:08", "strategy": "RSI_MEAN_REVERSION", "oversold": "35",
            "overbought": "65", "stop_loss_pct": "5.0", "take_profit_pct": "8.0",
            "trade_amount_usd": "100.0", "trend_gate.symbol": "SPY", "trend_gate.days": "50",
            **changed}


def test_the_banners_covering_the_period_are_read_from_a_bot_log(tmp_path):
    since = datetime(2026, 11, 17, 0, 0, 0)                     # New York wall time, the log's clock
    log = tmp_path / "stock_zz.log"
    log.write_text(
        _banner(since - timedelta(days=80), rsi="30/70", stop="2.0", target="4.0", size="10.0", gate=False)
        + _logged(since - timedelta(days=2), "⚠️  BUY blocked: volume ratio 0.20 < 0.50")
        + _banner(since - timedelta(days=1))
        + _logged(since + timedelta(hours=10), "Trend gate: SPY closed 740.04 on 2026-11-16, -3.08% "
                                               "below its 200-session average 763.54: entries off")
        + _logged(since + timedelta(hours=11), "⚠️  BUY blocked: volume ratio 0.31 < 0.50")
        + _banner(since + timedelta(days=7), stop="4.0"))
    read = sl.read_bot_log(str(log), ny_ns("2026-11-17 00:00:00"))
    starts, refused = read["starts"], read["volume_refused"]
    assert starts == [_printed(at="2026-11-16 00:00:00"),       # the last start before, and each one after
                      _printed(at="2026-11-24 00:00:00", stop_loss_pct="4.0")]
    assert refused == 1                                          # the one before the period is not counted
    read = sl.read_bot_log(str(log))
    everything, ever = read["starts"], read["volume_refused"]
    assert len(everything) == 3 and ever == 2
    assert "trend_gate.days" not in everything[0] and everything[0]["oversold"] == "30"


def test_banners_showing_the_sealed_settings_are_not_named():
    assert sl.setting_mismatches(sl.registration(), [_printed(), _printed()]) == []


@pytest.mark.parametrize("key, value", [
    ("strategy", "SMA_CROSSOVER"), ("oversold", "30"), ("overbought", "70"),
    ("stop_loss_pct", "4.0"), ("take_profit_pct", "10.0"), ("trade_amount_usd", "10.0"),
    ("trend_gate.symbol", "QQQ"), ("trend_gate.days", "200"),
])
def test_a_banner_that_differs_from_the_seal_is_named(key, value):
    wrong = sl.setting_mismatches(sl.registration(), [_printed(), _printed(**{key: value})])
    assert len(wrong) == 1 and f"{key}: sealed" in wrong[0] and repr(value) in wrong[0]
    assert "2026-11-16 10:25:08" in wrong[0]


def test_a_setting_a_banner_does_not_show_counts_as_different():
    no_gate = _printed()
    del no_gate["trend_gate.symbol"], no_gate["trend_gate.days"]
    wrong = sl.setting_mismatches(sl.registration(), [no_gate])
    assert len(wrong) == 2 and all("bot printed None" in line for line in wrong)


def _report_from_a_log(tmp_path, lines):
    """The report for the made-up ticker with this bot log; `lines` is given
    the start as New York wall time."""
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    start = datetime.strptime(ny(sl.start_ns(reg)), "%Y-%m-%d %H:%M:%S")
    (logs / "stock_zz.log").write_text(lines(start))
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    return out, sl.render(out)


def test_the_report_says_the_banners_show_the_sealed_settings(tmp_path):
    out, text = _report_from_a_log(tmp_path, lambda start: (
        _banner(start - timedelta(days=1)) + _banner(start + timedelta(days=3))))
    assert (out["banners"], out["banner_bots"], out["settings_wrong"]) == (2, 1, [])
    assert ("Startup banners covering the period: 2, from 1 of the 1 bots read. "
            "Each shows the sealed strategy") in text
    assert "WARNING" not in text


def test_the_report_warns_before_any_figure_when_a_bot_started_with_other_settings(tmp_path):
    out, text = _report_from_a_log(tmp_path, lambda start: (
        _banner(start - timedelta(days=1)) + _banner(start + timedelta(days=3), stop="4.0")))
    assert len(out["settings_wrong"]) == 1
    assert "WARNING: a bot's startup banner does not show the sealed settings" in text
    assert "stop_loss_pct: sealed 5.0, bot printed '4.0'" in text
    assert text.index("WARNING") < text.index("Real bots")
    assert "Each shows the sealed" not in text and "see the warning above" in text


def test_the_report_warns_when_a_volume_filter_refused_a_buy(tmp_path):
    out, text = _report_from_a_log(tmp_path, lambda start: (
        _banner(start - timedelta(days=1))
        + _logged(start + timedelta(days=2), "⚠️  BUY blocked: volume ratio 0.31 < 0.50")))
    assert out["volume_refusals"] == [("ZZ", 1)]
    assert "WARNING: a volume filter" in text and "since the start: ZZ 1." in text


def test_a_log_with_no_banner_is_not_said_to_show_the_sealed_settings(tmp_path):
    out, text = _report_from_a_log(tmp_path, lambda start: _logged(start + timedelta(days=2), "nothing"))
    assert "Startup banners covering the period: 0, from 0 of the 1 bots read." in text
    assert "Each shows the sealed" not in text and "WARNING" not in text


# ── a dividend or split inside a trade ──────────────────────────────────────

def test_the_adjusted_prices_are_kept_beside_the_ones_the_bots_saw():
    ts, px, sessions = _minutes()
    view = sl.bot_view((ts, px, px * 2.0), sessions)
    assert (view["px"] == view["adjusted"] * 2.0).all()
    assert "adjusted" not in sl.bot_view((ts, px), sessions)


def test_a_dividend_inside_a_trade_is_told_from_the_two_sets_of_prices():
    view = make_view([100.0, 100.0, 99.0, 101.0])                # unadjusted, as the bots saw them
    view["adjusted"] = view["px"] * np.array([0.99, 0.99, 1.0, 1.0])   # ex-dividend at the third
    t = [int(x) for x in view["t"]]
    across = {"entry_t": t[0], "entry_px": 100.0, "exit_t": t[3], "exit_px": 101.0}
    assert sl.adjusted_result(view, across) == pytest.approx((101.0 / 99.0 - 1) * 100)
    assert sl.adjusted_result(view, {"entry_t": t[1], "entry_px": 100.0}) == \
        pytest.approx((101.0 / 99.0 - 1) * 100)                  # still open: marked at the last bar
    before = {"entry_t": t[0], "entry_px": 100.0, "exit_t": t[1], "exit_px": 100.0}
    after = {"entry_t": t[2], "entry_px": 99.0, "exit_t": t[3], "exit_px": 101.0}
    assert sl.adjusted_result(view, before) is None and sl.adjusted_result(view, after) is None
    del view["adjusted"]
    assert sl.adjusted_result(view, across) is None              # one set of prices: nothing to tell


def test_a_cents_rounding_of_the_adjusted_price_is_not_a_dividend():
    view = make_view([2.47, 2.50, 2.29])
    view["adjusted"] = np.round(view["px"] * 0.9951, 2)          # one factor throughout, to the cent
    t = [int(x) for x in view["t"]]
    held = {"entry_t": t[0], "entry_px": 2.47, "exit_t": t[2], "exit_px": 2.29}
    assert sl.adjusted_result(view, held) is None


def test_the_look_at_the_open_and_the_first_bar_are_told_apart_by_price():
    # Ex-dividend day with no print before the open: the look at the open is
    # on yesterday's price, the first bar on today's, and both are at the open.
    view = make_view([100.0, 100.0, 99.2, 99.6])
    view["t"] = np.array([OPEN - 1000 * MIN, OPEN, OPEN, OPEN + MIN])
    view["adjusted"] = np.array([99.0, 99.0, 99.2, 99.6])
    out_on_first_bar = {"entry_t": OPEN - 1000 * MIN, "entry_px": 100.0, "exit_t": OPEN, "exit_px": 99.2}
    assert sl.adjusted_result(view, out_on_first_bar) == pytest.approx((99.2 / 99.0 - 1) * 100)
    in_on_first_bar = {"entry_t": OPEN, "entry_px": 99.2, "exit_t": OPEN + MIN, "exit_px": 99.6}
    assert sl.adjusted_result(view, in_on_first_bar) is None
    in_at_the_look = {"entry_t": OPEN, "entry_px": 100.0, "exit_t": OPEN + MIN, "exit_px": 99.6}
    assert sl.adjusted_result(view, in_at_the_look) == pytest.approx((99.6 / 99.0 - 1) * 100)


def test_the_report_names_a_trade_a_dividend_fell_inside():
    reg, minutes, sessions, closes = _world()
    ts, px = minutes["ZZ"]
    ex = sessions[9][1] - 45 * MIN                               # first print of the ex-dividend day
    seen = np.where(ts < ex, px / 0.99, px)                      # unadjusted: 1% higher before it
    out = sl.build(reg, {"ZZ": (ts, px, seen)}, sessions, closes, {}, {})
    trades = out["no_gate"] + out["no_gate_open"]
    inside = [x for x in trades if x["entry_t"] < ex <= x.get("exit_t", x.get("mark_t"))]
    assert inside, "the made-up dividend must fall inside a trade, or this proves nothing"
    assert [x for x in trades if x["adjusted_pct"] is not None] == inside
    assert all(x["adjusted_pct"] == pytest.approx(((1 + x["ledger_pct"] / 100) / 0.99 - 1) * 100)
               for x in inside)
    text = sl.render(out)
    assert f"A dividend or split took effect inside {len(inside)} of the trades above" in text
    plain = sl.build(reg, minutes, sessions, closes, {}, {})
    assert all(x["adjusted_pct"] is None for x in plain["no_gate"] + plain["no_gate_open"])
    assert "A dividend or split" not in sl.render(plain)


# ── found by the review of the merged file ──────────────────────────────────

def test_a_run_in_a_sessions_first_minute_puts_the_bots_first_ticks_in_that_session(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    # Half a minute after the fourth bell. The last print is twenty minutes
    # old (most mornings have no 09:29 bar), a tenth below yesterday, and
    # the bot has already ticked on it and logged a blocked entry.
    early, listed = _before_the_bell(minutes, sessions, 3, morning=0.9)
    bell = sessions[3][1]
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "stock_zz.log").write_text(_blocked_line(bell + 20 * sl.NS_SEC))
    out = sl.build(reg, early, listed, closes, {}, {}, log_dir=str(logs), until=bell + 30 * sl.NS_SEC)
    assert out["sessions"][-1][0] == sessions[3][0], "the bars were fetched after the bell"
    entered = out["no_gate"] + out["no_gate_open"]
    assert len(entered) == 1 and entered[0]["from_log"]
    assert entered[0]["entry_t"] == bell, "the look at the open, not yesterday's last bar"
    assert entered[0]["entry_px"] == early["ZZ"][1][-1]


def _no_print_before_the_bell():
    """_minutes() with only the bars of the sessions themselves, so that each
    look at the open is on the last print of the day before."""
    ts, px, sessions = _minutes()
    regular = np.zeros(len(ts), dtype=bool)
    for _, opened, closed in sessions:
        regular |= (ts >= opened) & (ts < closed)
    return ts[regular], px[regular], sessions


def _look(view, bell):
    """Where in the view the look at the open of the session opening at `bell` is."""
    return int(np.nonzero((view["t"] == bell) & (view["known"] == bell))[0][0])


def test_the_look_at_the_open_on_an_ex_dividend_morning_is_priced_as_the_bot_saw_it():
    # No print before the bell, as for JNJ on 2026-11-24: the look at the open
    # is on yesterday's last print, which the bot is handed already adjusted.
    ts, adjusted, sessions = _no_print_before_the_bell()
    paid = sessions[25][1]
    raw = np.where(ts < paid, adjusted * 1.03, adjusted)
    view = sl.bot_view((ts, adjusted, raw), sessions)
    look = _look(view, paid)
    yesterday = adjusted[np.searchsorted(ts, paid) - 1]
    assert view["adjusted"][look] == yesterday
    assert view["px"][look] == pytest.approx(yesterday), "not the unadjusted print, 3% higher"
    others = np.arange(len(view["t"])) != look
    assert np.array_equal(view["px"][others], backtest_view(ts, raw, sessions)["px"][others])


def test_the_look_on_an_ex_dividend_morning_is_adjusted_for_that_dividend_and_not_a_later_one():
    # Two dividends in the bars. On the morning of the first, a bot is handed
    # yesterday's print with the first taken out and the second, weeks off,
    # still in: priced as that session's own bars are.
    ts, adjusted, sessions = _no_print_before_the_bell()
    first, second = sessions[25][1], sessions[30][1]
    raw = adjusted * np.where(ts < first, 1.03 * 1.02, np.where(ts < second, 1.02, 1.0))
    view = sl.bot_view((ts, adjusted, raw), sessions)
    for bell, still_to_come in ((first, 1.02), (second, 1.0)):
        yesterday = adjusted[np.searchsorted(ts, bell) - 1]
        assert view["px"][_look(view, bell)] == pytest.approx(yesterday * still_to_come, rel=1e-12)
    others = np.ones(len(view["t"]), dtype=bool)
    others[[_look(view, first), _look(view, second)]] = False
    assert np.array_equal(view["px"][others], backtest_view(ts, raw, sessions)["px"][others])


def test_a_dividend_at_the_open_is_told_from_rounding_at_the_price_of_a_real_share():
    # About $270 a share, every price to the cent as the tape has it, and a
    # dividend of half a percent: JNJ's on 2026-11-24.
    ts, walk, sessions = _no_print_before_the_bell()
    paid = sessions[25][1]
    raw = np.round(walk * 2.7, 2)
    adjusted = np.where(ts < paid, np.round(raw * 0.99504, 2), raw)
    view = sl.bot_view((ts, adjusted, raw), sessions)
    on_raw = backtest_view(ts, raw, sessions)
    look = _look(view, paid)
    # Small as it is, the dividend is seen.
    assert view["px"][look] == adjusted[np.searchsorted(ts, paid) - 1] != on_raw["px"][look]
    # On the 25 mornings before it the two sets of prices differ by the
    # dividend and a cent's rounding. The rounding is not a dividend.
    others = np.arange(len(view["t"])) != look
    assert np.array_equal(view["px"][others], on_raw["px"][others])


def test_a_look_at_a_session_with_no_bar_is_not_adjusted_for_tomorrows_dividend():
    # Nothing prints on one day, before the bell or after it. The dividend
    # takes effect the next morning, and that morning has a print before the
    # bell. On the quiet day a bot looked at the day before's last print, and
    # nothing had been taken out of it yet.
    ts, adjusted, sessions = _minutes()
    quiet, after = sessions[25], sessions[26]
    keep = (ts < quiet[1] - HOUR) | (ts >= quiet[2])
    ts, adjusted = ts[keep], adjusted[keep]
    paid = after[1] - HOUR                                       # that morning's prints are after it too
    raw = np.where(ts < paid, adjusted * 1.03, adjusted)
    view = sl.bot_view((ts, adjusted, raw), sessions)
    on_raw = backtest_view(ts, raw, sessions)
    look = _look(view, quiet[1])
    assert view["sess"][look + 1] != view["sess"][look], "the quiet session must hold its look and nothing else"
    assert view["px"][look] == raw[np.searchsorted(ts, quiet[1]) - 1]
    assert np.array_equal(view["px"], on_raw["px"])


def test_a_position_whose_entry_time_cannot_be_read_stops_the_report(tmp_path):
    (tmp_path / "state_stock_zz_paper.json").write_text(
        json.dumps({"position": "LONG", "entry_time": "yesterday-ish"}))
    with pytest.raises(SystemExit) as stop:
        sl.real_open(str(tmp_path))
    assert "state_stock_zz_paper.json" in str(stop.value) and "nothing was run" in str(stop.value)


def test_an_entry_on_the_first_bar_is_not_mistaken_for_the_look_at_the_same_price():
    # Ex-dividend morning; the first bar closes where yesterday's last print
    # did. The trade went in on the first bar: nothing was adjusted inside it.
    view = make_view([100.0, 100.0, 100.0, 101.0])
    view["t"] = np.array([OPEN - 1000 * MIN, OPEN, OPEN, OPEN + MIN])
    view["adjusted"] = np.array([99.0, 99.0, 100.0, 101.0])
    on_first_bar = {"entry_i": 2, "entry_t": OPEN, "entry_px": 100.0, "exit_t": OPEN + MIN, "exit_px": 101.0}
    assert sl.adjusted_result(view, on_first_bar) is None
    at_the_look = {**on_first_bar, "entry_i": 1}
    assert sl.adjusted_result(view, at_the_look) == pytest.approx((101.0 / 99.0 - 1) * 100)


def test_a_ticker_with_no_bars_is_named_and_not_just_missing():
    reg, minutes, sessions, closes = _world()
    reg["symbols"] = ["ZZ", "YY"]
    none = np.array([], dtype=np.int64)
    out = sl.build(reg, {**minutes, "YY": (none, none.astype(float), none.astype(float))}, sessions, closes, {}, {})
    assert out["no_bars"] == ["YY"]
    assert "no bars in hand for YY" in sl.render(out)
    early = sl.build(reg, {**minutes, "YY": (none, none.astype(float), none.astype(float))},
                     sessions[:0], closes, {}, {})
    assert early["no_bars"] == ["YY"], "no bars at all is said before the first session too"
    reg["symbols"] = ["ZZ"]                                      # bars but no session yet is not that
    assert "no bars in hand" not in sl.render(sl.build(reg, minutes, sessions[:0], closes, {}, {}))


def test_a_session_is_not_replayed_if_the_bars_were_fetched_before_its_bell(tmp_path):
    # Fetched half a minute before the fourth bell, with the 09:29 bar already
    # in hand: by the bars' clock alone that session would have opened.
    reg, minutes, sessions, closes = _world(market_last=90.0)
    early, listed = _before_the_bell(minutes, sessions, 3, morning=0.9)
    ts, px = early["ZZ"]
    bell = sessions[3][1]
    early = {"ZZ": (np.r_[ts, bell - MIN], np.r_[px, px[-1]])}
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "stock_zz.log").write_text(_blocked_line(sessions[2][1] + 380 * MIN + 30 * sl.NS_SEC))
    out = sl.build(reg, early, listed, closes, {}, {}, log_dir=str(logs), until=bell - 30 * sl.NS_SEC)
    assert [name for name, _ in out["sessions"]] == [s[0] for s in sessions[:3]]
    assert out["no_gate"] == [], "nothing is stopped out at a bell that has not rung"
    held, = out["no_gate_open"]
    assert held["mark_t"] == out["last_bar"] == sessions[2][1] + 389 * MIN
    # The same bars with no fetch time: the 09:29 bar has finished, so it has.
    assert len(sl.build(reg, early, listed, closes, {}, {})["sessions"]) == 4


# ── gaps found by mutation: figures in today's report nothing pinned ─────────

def test_an_entry_logged_on_the_look_at_the_open_is_from_the_log_too(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    ts, px = minutes["ZZ"]
    bell = sessions[2][1]
    tick = bell + 20 * sl.NS_SEC                                # 09:30:20: no bar of the day has finished
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=_write_log(tmp_path / "logs", sessions, [tick]))
    entries = out["no_gate"] + out["no_gate_open"]
    assert len(entries) == 1 and entries[0]["entry_t"] == bell
    # The look at the open, on the last print before the bell: not the 09:30
    # bar, which has the same time and comes next in the view.
    assert entries[0]["entry_px"] == px[ts == bell - 20 * MIN][0] != px[ts == bell][0]
    assert entries[0]["from_log"] and entries[0]["gate_blocked"]
    text = sl.render(out)
    assert "1 of the 1 entries above are taken from them" in text
    assert "are the bots' own logged signals" in text
    assert "A time at the opening bell can instead be the bot's first look of the day" in text


def test_a_ticker_free_at_the_start_is_called_neither_holding_nor_cooling():
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    hours = lambda n: (start - timedelta(hours=n)).isoformat()  # noqa: E731
    # A loss whose cooldown ran out an hour before the start, then a win.
    over = {"ZZ": [_row(hours(30), hours(7), -5.0), _row(hours(5), hours(1), 2.0)]}
    for ledgers in ({}, over):
        out = sl.build(reg, minutes, sessions, closes, ledgers, {})
        assert out["held_at_start"] == [] and out["cooling_at_start"] == []
        text = sl.render(out)
        assert "was holding a position" not in text and "still in its cooldown" not in text


def test_minutes_before_a_held_ticker_is_free_are_not_minutes_the_log_should_answer_for(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)   # gate shut on every session
    stamp = lambda ns: pd.Timestamp(ns, tz="UTC").isoformat()   # noqa: E731
    left = sessions[3][1] + 100 * MIN + 10 * sl.NS_SEC          # held from before the start to 11:10:10, a win
    ledgers = {"ZZ": [_row(stamp(sl.start_ns(reg) - 72 * HOUR), stamp(left), 1.0)]}
    logs = tmp_path / "logs"
    logs.mkdir()
    # The bot's log shows it holding that position, then flat on every tick.
    _bot_log(logs / "stock_zz.log", sessions, holding=(sessions[0][1], left))
    out = sl.build(reg, minutes, sessions, closes, ledgers, {}, log_dir=str(logs))
    assert out["held_at_start"] == [("ZZ", left)]
    assert out["uncovered"] == []
    assert "has no tick on which it held nothing" not in sl.render(out)

    # The same, with the bot down for half an hour three days after it was free.
    lo, hi = sessions[6][1] + 50 * MIN, sessions[6][1] + 80 * MIN
    _bot_log(logs / "stock_zz.log", sessions, holding=(sessions[0][1], left), down=(lo, hi))
    out = sl.build(reg, minutes, sessions, closes, ledgers, {}, log_dir=str(logs))
    (ticker, count, of, first_alone, last_alone, has_log), = out["uncovered"]
    view = sl.bot_view(minutes["ZZ"], sessions)
    assert ticker == "ZZ" and has_log and 25 <= count <= 35
    assert of == int((view["t"] >= left).sum()) < len(view["t"])   # the minutes since it was free, all of them shut
    assert lo - 2 * MIN <= first_alone <= last_alone <= hi
    assert f"ZZ: for {count} of its {of:,} minutes with the gate shut the bot's log has no tick" in sl.render(out)


def test_a_dividend_is_told_from_rounding_at_the_price_of_a_real_share():
    # In at 278.97, stopped at 264.96; the adjusted prices are one factor
    # below, each rounded to the cent, here as far apart as rounding can put them.
    factor = 0.9952
    view = make_view([278.97, 270.00, 264.96])
    view["adjusted"] = view["px"] * factor + np.array([0.0049, 0.0, -0.0049])
    t = [int(x) for x in view["t"]]
    held = {"entry_t": t[0], "entry_px": 278.97, "exit_t": t[2], "exit_px": 264.96}
    assert sl.adjusted_result(view, held) is None
    # Four cents more than that between the two is no rounding: a dividend.
    view["adjusted"][0] -= 0.04
    assert sl.adjusted_result(view, held) == pytest.approx((view["adjusted"][2] / view["adjusted"][0] - 1) * 100)


def test_the_rsi_logged_while_holding_a_position_is_read_and_compared_too(tmp_path):
    log = tmp_path / "stock_zz.log"
    line = ("{} [stock/ZZ] INFO - Indicators | SMA_short=1.0000 | SMA_long=1.0000 | short is 0.000% ABOVE long | "
            "spread=0.000% | RSI={}[40.0-70.0] | Position: {}\n")
    log.write_text(line.format("2026-11-24 09:30:55,339", "61.2", "LONG")
                   + line.format("2026-11-24 09:31:55,339", "44.0", "NONE"))
    first = ny_ns("2026-11-24 09:30:55")
    read = sl.read_bot_log(str(log))
    assert list(read["held"]) == [first] and list(read["flat"]) == [first + MIN]
    assert list(read["rsi_at"]) == [first, first + MIN] and list(read["rsi"]) == [61.2, 44.0]


# ── gaps found by mutation: figures and stops no run has reached yet ─────────

def test_a_ticker_with_no_bar_yet_today_does_not_take_today_from_the_others(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    ts, px = minutes["ZZ"]
    reg["symbols"] = ["YY", "ZZ"]
    quiet = ts < sessions[-1][1] - 45 * MIN                      # YY: nothing printed since yesterday's close
    minutes["YY"] = (ts[quiet], px[quiet])
    tick = sessions[-1][1] + 100 * MIN + 30 * sl.NS_SEC          # ZZ logs a blocked entry today
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=_write_log(tmp_path / "logs", sessions, [tick]))
    assert [name for name, _ in out["sessions"]] == [s[0] for s in sessions]
    assert out["last_bar"] == sessions[-1][2] - MIN
    assert out["blocked_ticks"] == 1
    mine = [x for x in out["no_gate"] + out["no_gate_open"] if x["ticker"] == "ZZ"]
    assert [(x["entry_t"], x["from_log"]) for x in mine] == [(sessions[-1][1] + 99 * MIN, True)]


def test_a_trade_or_position_entered_after_the_bars_end_is_not_there_yet():
    reg, minutes, sessions, closes = _world()
    end = pd.Timestamp(int(minutes["ZZ"][0][-1]) + MIN, tz="UTC")
    day = timedelta(days=1)
    later = _row((end + 1 * day).isoformat(), (end + 2 * day).isoformat(), 1.0)
    held_later = (end + 3 * day).isoformat()
    assert sl.as_of([later], held_later, int(end.value)) == ([], None)
    assert sl.as_of([later], held_later, None) == ([later], held_later)
    for ledgers, opens in (({"ZZ": [later]}, {}), ({}, {"ZZ": held_later})):
        out = sl.build(reg, minutes, sessions, closes, ledgers, opens)
        assert out["real_closed"] == 0 and out["real_open"] == 0


def test_with_the_gate_open_the_gated_replay_waits_for_a_held_ticker_as_well():
    reg, minutes, sessions, closes = _world(market_last=110.0)
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]      # gate open throughout
    stamp = lambda ns: pd.Timestamp(ns, tz="UTC").isoformat()   # noqa: E731
    free_run = sl.build(reg, minutes, sessions, closes, {}, {})
    assert len(free_run["with_gate"]) >= 2, "the made-up bars must trade, or this proves nothing"
    left = free_run["with_gate"][0]["entry_t"] + HOUR            # the real position closed after that, at a profit
    ledgers = {"ZZ": [_row(stamp(sl.start_ns(reg) - 72 * HOUR), stamp(left), 1.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers, {})
    assert out["held_at_start"] == [("ZZ", left)]
    key = lambda x: (x["entry_t"], x.get("exit_t"))             # noqa: E731
    gated = out["with_gate"] + out["with_gate_open"]
    assert gated and min(x["entry_t"] for x in gated) >= left
    assert [key(x) for x in gated] == [key(x) for x in out["no_gate"] + out["no_gate_open"]]
    # And in the replay itself: a gate that refuses nothing still starts no earlier.
    view = make_view([100.0] * 10)
    wanted = np.zeros(10, dtype=bool)
    wanted[[2, 7]] = True
    _, still = sl.replay("ZZ", view, int(view["t"][5]), block=np.zeros(10, dtype=bool), entries=wanted)
    assert still["entry_t"] == int(view["t"][7])


def test_exactly_enough_closes_work_out_a_gate_and_one_fewer_does_not():
    session = [("2026-11-17", 0, 0)]
    enough, short = _closes([100.0] * 49 + [101.0]), _closes([100.0] * 48 + [101.0])
    assert sl.gate_unknown(session, enough, 50) == []
    assert list(sl.gate_by_session(session, enough, 50)) == [False]
    assert sl.gate_unknown(session, short, 50) == ["2026-11-17"]
    assert list(sl.gate_by_session(session, short, 50)) == [True]   # shut only for want of a close: main must stop


def test_an_earlier_banner_that_differs_is_named_though_a_later_one_shows_the_seal(tmp_path):
    wrong = sl.setting_mismatches(sl.registration(), [_printed(stop_loss_pct="4.0"),
                                                      _printed(at="2026-11-24 09:00:00")])
    assert len(wrong) == 1 and "2026-11-16 10:25:08" in wrong[0] and "stop_loss_pct" in wrong[0]
    out, text = _report_from_a_log(tmp_path, lambda start: (
        _banner(start - timedelta(days=1), stop="4.0") + _banner(start + timedelta(days=3))))
    assert len(out["settings_wrong"]) == 1
    assert "WARNING: a bot's startup banner does not show the sealed settings" in text


def test_a_banner_is_placed_on_the_logs_clock_and_one_after_the_bars_end_is_left_out(tmp_path):
    since = pd.Timestamp("2026-11-17 00:00", tz="UTC").value    # 19:00 the evening before, in New York
    until = ny_ns("2026-11-24 12:00:00")
    log = tmp_path / "stock_zz.log"
    log.write_text(
        _banner(datetime(2026, 11, 16, 10, 0, 0), stop="4.0")   # before the start: it still held at the start
        + _banner(datetime(2026, 11, 16, 21, 0, 0))             # two hours into the period, the same New York day
        + _banner(datetime(2026, 11, 24, 14, 0, 0), stop="3.0"))  # two hours after the bars end
    starts = sl.read_bot_log(str(log), since, until)["starts"]
    assert [begun["at"] for begun in starts] == ["2026-11-16 10:00:00", "2026-11-16 21:00:00"]
    assert len(sl.read_bot_log(str(log), since)["starts"]) == 3


def test_a_buy_the_cooldown_refused_is_not_one_the_volume_filter_refused(tmp_path):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-11-17 12:07:19,101 [stock/ZZ] INFO - ⚠️  BUY blocked: cooldown 1.0h / 6h after loss\n"
        "2026-11-17 12:08:19,101 [stock/ZZ] INFO - ⚠️  BUY blocked: volume ratio 0.40 < 1.00\n")
    assert sl.read_bot_log(str(log))["volume_refused"] == 1


def test_a_log_on_a_clock_behind_new_york_stops_the_report_on_the_first_morning(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    tick = sessions[0][1] + 100 * MIN + 30 * sl.NS_SEC          # mid-session on the first day
    (logs / "stock_zz.log").write_text(_log_line(tick, zone="America/Los_Angeles"))   # read three hours early
    with pytest.raises(SystemExit) as stop:
        sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    assert "ZZ" in str(stop.value) and "outside market hours" in str(stop.value)


def test_a_row_from_before_the_start_whose_exit_cannot_be_read_is_counted_as_unread():
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    ledgers = {"ZZ": [_row((start - timedelta(days=3)).isoformat(), "not a time", 1.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers, {})
    assert out["unread_rows"] == 1 and out["held_at_start"] == [] and out["real_closed"] == 0
    assert "could not be read: 1." in sl.render(out)


def test_main_runs_in_a_folder_that_holds_some_of_the_bots_state_files(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched although a snapshot was given"))
    reg, minutes, sessions, closes = _world()
    reg["symbols"] = ["YY", "ZZ"]                                # YY's bot has no state file
    minutes["YY"] = minutes["ZZ"]
    (tmp_path / "reg.json").write_text(json.dumps(reg))
    (tmp_path / "snap.pkl").write_bytes(pickle.dumps(
        {"minutes": minutes, "sessions": sessions, "market_closes": closes, "fetched": "made up"}))
    assert sl.main(["--registration", str(tmp_path / "reg.json"), "--snapshot", str(tmp_path / "snap.pkl"),
                    "--root", str(bots_folder(tmp_path))]) == 0
    assert "Shadow ledger:" in capsys.readouterr().out


def test_the_last_bar_in_hand_is_kept_with_the_price_the_bots_saw_and_the_adjusted_one():
    ts, px, sessions = _minutes()
    view = sl.bot_view((ts, px, px * 2.0), sessions)
    assert view["t"][-1] == ts[-1] - MIN                         # the last bar a bot decides on
    assert view["last"] == (int(ts[-1]), px[-1] * 2.0, px[-1])   # the last in hand: time, price, adjusted price
    assert sl.bot_view((ts, px), sessions)["last"] == (int(ts[-1]), px[-1], px[-1])
    wanted = np.zeros(len(view["t"]), dtype=bool)
    wanted[-5] = True
    _, still = sl.replay("ZZ", view, START, entries=wanted)
    assert still["mark_t"] == int(ts[-1]) and still["mark_px"] == px[-1] * 2.0


def test_an_open_trade_with_a_dividend_inside_is_adjusted_to_the_last_bar_in_hand():
    view = make_view([100.0, 100.0, 99.0, 101.0])                # the moments a bot decided on
    view["adjusted"] = view["px"] * np.array([0.99, 0.99, 1.0, 1.0])
    view["last"] = (int(view["t"][-1]) + MIN, 103.0, 103.0)      # the session's last minute, kept for the mark
    still = {"entry_t": int(view["t"][1]), "entry_px": 100.0}
    assert sl.adjusted_result(view, still) == pytest.approx((103.0 / 99.0 - 1) * 100)


def test_a_line_written_the_evening_before_the_starts_utc_day_is_still_read(tmp_path):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-11-16 18:59:59,000 [stock/ZZ] INFO - ⚠️  Entry blocked — a second before the start\n"
        "2026-11-16 19:30:00,000 [stock/ZZ] INFO - ⚠️  Entry blocked — half an hour into it\n")
    since = pd.Timestamp("2026-11-17 00:00", tz="UTC").value    # 19:00 on the 16th in New York
    assert list(sl.read_bot_log(str(log), since)["blocked"]) == [pd.Timestamp("2026-11-17 00:30", tz="UTC").value]


def test_with_no_fetch_time_the_logs_are_read_to_two_minutes_after_the_last_bar_began(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    ts, px = minutes["ZZ"]
    last_bar = sessions[-1][1] + 200 * MIN                       # a run made in the middle of a session
    so_far = {"ZZ": (ts[ts <= last_bar], px[ts <= last_bar])}

    def read(tick):
        folder = tmp_path / f"logs_{tick}"
        out = sl.build(reg, so_far, sessions, closes, {}, {}, log_dir=_write_log(folder, sessions, [tick]))
        return out["blocked_ticks"], [x["entry_t"] for x in out["no_gate"] + out["no_gate_open"]]

    assert read(last_bar + 90 * sl.NS_SEC) == (1, [last_bar])    # the bar has finished and a tick is looking at it
    assert read(last_bar + 150 * sl.NS_SEC) == (0, [])           # by now a bot is looking at a bar not in hand


def test_a_tick_answers_for_the_bar_it_is_looking_at_however_old_and_reaches_ninety_seconds():
    view = make_view([100.0] * 20)
    view["known"] = view["t"] + MIN
    # One tick: bars seen up to 90 s either side of it are answered for.
    covered = sl.covered_by_log(view, np.array([int(view["known"][5]) + 30 * sl.NS_SEC]))
    assert list(np.nonzero(covered)[0]) == [4, 5, 6, 7]
    # A thin ticker with no bar for eight minutes: a bot back up five minutes
    # after bar 5 came into view is still looking at it.
    thin = {key: np.delete(value, slice(6, 13)) for key, value in view.items()}
    covered = sl.covered_by_log(thin, np.array([int(view["known"][5]) + 300 * sl.NS_SEC]))
    assert list(np.nonzero(covered)[0]) == [5]


def test_the_bar_a_bot_looked_at_while_holding_is_not_answered_for_by_the_next_flat_tick(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    alone = sl.build(reg, minutes, sessions, closes, {}, {})
    first = min(x["entry_t"] for x in alone["own"] + alone["own_open"])   # the replay's first own entry
    assert (first - sessions[0][1]) % MIN == 0 and first not in [s[1] for s in sessions]
    logs = tmp_path / "logs"
    logs.mkdir()
    # Holding up to and on the tick that looked at that bar; flat from the next tick, 60 s on.
    _bot_log(logs / "stock_zz.log", sessions, holding=(first - 20 * MIN, first + MIN + 30 * sl.NS_SEC))
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    entries = out["no_gate"] + out["no_gate_open"]
    assert entries and entries[0]["entry_t"] == first and not entries[0]["from_log"]


@pytest.mark.parametrize("header", [
    # A simulated stock bot's own ledger: its first five columns are the shadow ledger's.
    "ticker,entry_time,exit_time,entry_price,exit_price,entry_reason,exit_reason,gross_pct,net_pct,pnl_usd,shares,mode",
    ",".join(sl.CSV_FIELDS) + ",shares"])
def test_will_not_write_over_a_real_stock_ledger_kept_under_another_name(tmp_path, header):
    path = tmp_path / "kept_for_later.csv"
    path.write_text(header + "\nZZ,real,real,1,2,x,y,1,1,1,1,PAPER\n")
    with pytest.raises(SystemExit):
        sl.write_csv({"no_gate": [], "no_gate_open": []}, str(path))
    assert path.read_text().startswith(header + "\nZZ,real")


def test_will_not_write_through_a_link_named_as_a_real_ledger_or_one_that_points_nowhere(tmp_path):
    (tmp_path / "kept").mkdir()
    ours = tmp_path / "kept" / "shadow_from_before.csv"
    ours.write_text(",".join(sl.CSV_FIELDS) + "\n")
    named_live = tmp_path / "completed_trades_stock_zz_paper.csv"
    named_live.symlink_to(ours)                                  # read as a real ledger, whatever it points at
    with pytest.raises(SystemExit):
        sl.write_csv(_result(), str(named_live))
    assert ours.read_text() == ",".join(sl.CSV_FIELDS) + "\n"
    nowhere = tmp_path / "kept" / "notes.csv"
    dangling = tmp_path / "shadow.csv"
    dangling.symlink_to(nowhere)                                 # there, and not a shadow ledger
    with pytest.raises(SystemExit):
        sl.write_csv(_result(), str(dangling))
    assert not nowhere.exists()


def test_a_ticker_with_no_bars_does_not_stop_the_tickers_after_it():
    reg, minutes, sessions, closes = _world()
    alone = sl.build(reg, minutes, sessions, closes, {}, {})
    assert len(alone["no_gate"]) >= 2, "the made-up bars must trade, or this proves nothing"
    none = np.array([], dtype=np.int64)
    reg["symbols"] = ["WW", "XX", "YY", "VV", "ZZ"]              # WW was never fetched
    minutes.update({"XX": (none, none.astype(float), none.astype(float)), "YY": None})
    # VV has a bar, but none a bot could have looked at: its one print came
    # after the last close. Nothing to replay, and the report names it too.
    minutes["VV"] = (np.array([sessions[-1][2] + HOUR], dtype=np.int64), np.array([100.0]))
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    key = lambda x: (x["ticker"], x["entry_t"], x.get("exit_t"))   # noqa: E731
    for name in ("no_gate", "no_gate_open", "own", "own_open"):
        assert [key(x) for x in out[name]] == [key(x) for x in alone[name]]
    assert out["last_bar"] == alone["last_bar"]
    assert out["no_bars"] == ["WW", "XX", "YY", "VV"] and alone["no_bars"] == []
    assert "no bars in hand for WW, XX, YY, VV that a bot could have looked at" in sl.render(out)


def test_a_session_is_not_replayed_while_the_last_bar_before_its_bell_is_still_forming():
    reg, minutes, sessions, closes = _world()
    early, listed = _before_the_bell(minutes, sessions, 3)
    ts, px = early["ZZ"]
    bell = sessions[3][1]
    early = {"ZZ": (np.r_[ts, bell - 2 * MIN], np.r_[px, px[-1]])}  # the 09:28 bar: done at 09:29
    out = sl.build(reg, early, listed, closes, {}, {})
    assert len(out["sessions"]) == 3 and out["last_bar"] == sessions[2][1] + 389 * MIN


def test_the_replays_own_signal_on_the_bar_forming_when_the_ticker_came_free_is_an_entry(monkeypatch):
    reg, minutes, sessions, closes = _world(market_last=110.0)  # gate open, no logs
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]
    sessions = sessions[:1]
    first = sessions[0][1]
    left = first + 2 * MIN + 10 * sl.NS_SEC                     # a win closed at 09:32:10: free at once
    stamp = lambda ns: pd.Timestamp(ns, tz="UTC").isoformat()   # noqa: E731
    ledgers = {"ZZ": [_row(stamp(sl.start_ns(reg) - 24 * HOUR), stamp(left), 1.0)]}

    def entered(bar):
        view = make_view([100.0] * 5, first=first + MIN)        # the 09:31 bar on: no print before the open
        view["prev"][bar], view["rsi"][bar] = 34.0, 36.0
        view["known"] = sl.known_at(view, sessions)
        view["last"] = (int(view["t"][-1]), 100.0)
        monkeypatch.setattr(sl, "bot_view", lambda series, sessions: view)
        out = sl.build(reg, minutes, sessions, closes, ledgers, {})
        assert out["held_at_start"] == [("ZZ", left)]
        return [x["entry_t"] for x in out["no_gate"] + out["no_gate_open"]]

    assert entered(0) == []                         # the 09:31 bar, seen at 09:32:00, before it was free
    assert entered(1) == [first + 2 * MIN]          # the 09:32 bar, forming then and first seen at 09:33:00


def test_an_entry_at_the_first_look_of_the_day_the_gate_shuts_is_labelled_shut(monkeypatch):
    reg, minutes, sessions, closes = _world(market_last=110.0)  # open on the first day
    closes += [(date.fromisoformat(sessions[0][0]), 50.0)]      # and shut from the second
    sessions = sessions[:2]
    first, second = sessions[0][1], sessions[1][1]
    view = make_view([100.0] * 10)                              # five bars each day
    view["t"] = np.r_[first + np.arange(5) * MIN, second + np.arange(5) * MIN]
    view["sess"] = np.repeat([0, 1], 5)
    view["prev"][5], view["rsi"][5] = 34.0, 36.0                # the replay's own signal at the second open
    view["known"] = sl.known_at(view, sessions)
    view["last"] = (int(view["t"][-1]), 100.0)
    monkeypatch.setattr(sl, "bot_view", lambda series, sessions: view)
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    assert [blocked for _, blocked in out["sessions"]] == [False, True]
    held, = out["no_gate_open"]
    assert held["entry_t"] == second and held["gate_blocked"] and not held["from_log"]
    assert out["with_gate"] == [] and out["with_gate_open"] == []


def test_an_open_position_the_replay_found_itself_is_counted_among_its_own_signals():
    result = _result()
    result["no_gate_open"][0]["from_log"] = False                # XX, still open, entered while the gate was shut
    text = sl.render(result)
    assert "1 of the 2 entries while the gate was shut are the replay's own signal" in text
    assert "1 of the 3 entries above are taken from them" in text


def test_a_line_stamped_at_the_moment_the_bars_end_is_read_and_one_a_second_later_is_not(tmp_path):
    log = tmp_path / "stock_zz.log"
    edge = ny_ns("2026-11-17 12:06:19")
    log.write_text(_blocked_line(edge) + _blocked_line(edge + sl.NS_SEC))
    assert list(sl.read_bot_log(str(log), 0, edge)["blocked"]) == [edge]
    assert len(sl.read_bot_log(str(log), 0, edge + sl.NS_SEC)["blocked"]) == 2


def test_a_recorded_price_a_hundredth_of_a_percent_out_is_not_the_same_price():
    result = _result()
    result["price_gaps"] = [0.0, 0.004, -0.01, 0.2]
    assert ("the bots recorded 4 prices since the start. The replay has the same "
            "price (within 0.005%) for 2 of them; the largest gap is 0.200%.") in sl.render(result)


# ── found by the attack on the last fixes ───────────────────────────────────

def test_the_replays_own_signal_waits_for_a_bot_that_has_not_ticked_yet(tmp_path):
    # Ten seconds after the fourth bell. The morning's two prints fell a tenth
    # and came half of it back, so the replay's own RSI says buy at the look
    # at the open. The bot has not ticked today: its first tick comes up to a
    # minute after the bell, and while the gate is shut it is the bot's word
    # that makes an entry.
    reg, minutes, sessions, closes = _world(market_last=90.0)
    early, listed = _before_the_bell(minutes, sessions, 3)
    ts, px = early["ZZ"]
    bell = sessions[3][1]
    px[ts == bell - 45 * MIN] *= 0.90
    px[ts == bell - 20 * MIN] *= 0.95
    view = sl.bot_view(early["ZZ"], listed)
    assert view["t"][-1] == bell and sl.own_entries(view)[-1], "the replay must want in, or this proves nothing"
    logs = tmp_path / "logs"
    logs.mkdir()
    _bot_log(logs / "stock_zz.log", sessions[:3])                # running and flat to yesterday's close
    for seconds in (10, sl.COVER_SEC - 1):
        out = sl.build(reg, early, listed, closes, {}, {}, log_dir=str(logs), until=bell + seconds * sl.NS_SEC)
        assert out["sessions"][-1][0] == sessions[3][0]
        assert out["no_gate"] + out["no_gate_open"] == [], "an entry the bot may yet refuse"
        assert out["uncovered"] == [], "a bot that has not ticked yet is not a bot that is down"
    # Still no tick once a tick could no longer answer for the look: now the
    # bot is down, and the replay's own signal is all there is.
    out = sl.build(reg, early, listed, closes, {}, {}, log_dir=str(logs), until=bell + sl.COVER_SEC * sl.NS_SEC)
    entered, = out["no_gate"] + out["no_gate_open"]
    assert entered["entry_t"] == bell and not entered["from_log"]
    assert [u[:2] for u in out["uncovered"]] == [("ZZ", 1)]


def test_a_fetch_time_from_before_the_bars_end_is_not_believed(tmp_path, capsys):
    # A stamp written as a bare number reads as a moment in 1970, and one
    # written as a date reads as that day's midnight. Both are before bars
    # the snapshot itself holds, so neither is when those bars were fetched:
    # the report goes by the bars, as it does for a stamp it cannot read.
    reg, minutes, sessions, closes = _world(market_last=90.0)
    ts, px = minutes["ZZ"]
    quiet = ts < sessions[-2][2]
    minutes["YY"] = (ts[quiet], px[quiet])                       # one ticker with no bar that late does not vouch for it
    (tmp_path / "reg.json").write_text(json.dumps(reg))
    argv = ["--registration", str(tmp_path / "reg.json"), "--snapshot", str(tmp_path / "snap.pkl"),
            "--root", str(bots_folder(tmp_path))]
    printed = []
    for stamp in ("made up", 1795805677.46, sessions[-1][0]):
        (tmp_path / "snap.pkl").write_bytes(pickle.dumps(
            {"minutes": minutes, "sessions": sessions, "market_closes": closes, "fetched": stamp}))
        sl.main(argv)
        printed.append(capsys.readouterr().out.split("Bars fetched")[0])
    assert f"Sessions: {len(sessions)}." in printed[0]
    assert printed[1] == printed[0], "a number is not a fetch time"
    assert printed[2] == printed[0], "midnight before the last session is not when its bars were fetched"


def test_a_dividend_of_a_cent_or_two_on_a_cheap_share_is_seen_at_the_open():
    # About $2.47 a share, LPL's price, where two cents is 0.8% and still no
    # more than a cent's rounding each way. But the morning's own bars are the
    # same both ways, so nothing was rounded: the bot was handed yesterday's
    # print with the dividend out of it.
    ts, walk, sessions = _no_print_before_the_bell()
    raw = np.round(walk * 0.0204, 2)
    paid = sessions[25][1]
    yesterday = np.searchsorted(ts, paid) - 1
    for cents in (0.01, 0.02):
        adjusted = np.where(ts < paid, np.round(raw - cents, 2), raw)
        view = sl.bot_view((ts, adjusted, raw), sessions)
        look = _look(view, paid)
        assert view["px"][look] == adjusted[yesterday] == pytest.approx(raw[yesterday] - cents)
        # Every other morning the two sets of prices differ by the same cents
        # on both sides of the bell, or by nothing: no look is touched.
        others = np.arange(len(view["t"])) != look
        assert np.array_equal(view["px"][others], backtest_view(ts, raw, sessions)["px"][others])


def test_a_five_cent_dividend_is_seen_at_the_open_with_a_later_one_still_in_the_bars():
    # About $270 a share, prices to the cent. Five cents is under 0.02% of
    # that, two and a half times what a cent's rounding each way can do, and
    # a 1% dividend weeks later is mixed into every price before it.
    ts, walk, sessions = _no_print_before_the_bell()
    raw = np.round(walk * 2.7, 2)
    small, later = sessions[25][1], sessions[32][1]
    handed = np.where(ts < small, raw - 0.05, raw)               # as fetched before the later one
    adjusted = np.where(ts < later, np.round(handed * 0.99, 2), raw)
    view = sl.bot_view((ts, adjusted, raw), sessions)
    look = _look(view, small)
    yesterday = np.searchsorted(ts, small) - 1
    assert view["px"][look] == pytest.approx(handed[yesterday], abs=0.015)
    assert raw[yesterday] - view["px"][look] > 0.03, "repriced, not left at the unadjusted print"


@pytest.mark.parametrize("state", [
    {"position": "LONG"},                                        # no entry time at all
    {"position": "LONG", "entry_time": None},
    {"position": "LONG", "entry_time": ""},
    {"position": "LONG", "entry_time": 1795012800},              # seconds: pandas would read 1970
    {"position": "LONG", "entry_time": "0001-01-01T00:00:00+00:00"},
])
def test_a_held_position_with_no_entry_time_or_one_that_is_not_a_time_stops_the_report(tmp_path, state):
    (tmp_path / "state_stock_zz_paper.json").write_text(json.dumps(state))
    with pytest.raises(SystemExit) as stop:
        sl.real_open(str(tmp_path))
    assert "state_stock_zz_paper.json" in str(stop.value) and "nothing was run" in str(stop.value)


def test_a_state_file_that_is_not_a_state_is_passed_over_and_a_flat_bot_needs_no_entry_time(tmp_path):
    (tmp_path / "state_stock_xx_paper.json").write_text("[]")
    (tmp_path / "state_stock_yy_paper.json").write_text(json.dumps({"position": "NONE", "entry_time": None}))
    (tmp_path / "state_stock_zz_paper.json").write_text(
        json.dumps({"position": "LONG", "entry_time": "2026-11-20"}))   # a date alone is read: midnight UTC
    assert sl.real_open(str(tmp_path)) == {"ZZ": "2026-11-20"}


def test_main_stops_on_an_entry_time_it_cannot_read_before_it_fetches_anything(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sl, "fetch", lambda reg: pytest.fail("fetched before refusing the state file"))
    (tmp_path / "state_stock_slv_paper.json").write_text(
        json.dumps({"position": "LONG", "entry_time": "yesterday-ish"}))
    with pytest.raises(SystemExit) as stop:
        sl.main(["--root", str(tmp_path), "--snapshot", str(tmp_path / "none.pkl")])
    assert "entry time cannot be read" in str(stop.value) and "nothing was run" in str(stop.value)
    assert "Shadow ledger:" not in capsys.readouterr().out
    assert [p.name for p in tmp_path.iterdir()] == ["state_stock_slv_paper.json"]


def test_with_no_entry_while_the_gate_was_shut_none_is_called_the_bots_own():
    reg, minutes, sessions, closes = _world(market_last=110.0)
    closes += [(date.fromisoformat(s[0]), 110.0) for s in sessions]
    out = sl.build(reg, minutes, sessions, closes, {}, {})       # gate open throughout, no log read
    entries = out["no_gate"] + out["no_gate_open"]
    assert entries and not any(x["gate_blocked"] for x in entries)
    text = sl.render(out)
    assert "No bot logs were read" in text
    assert "are the bots' own logged signals" not in text
    assert "No entry above was made while the gate was shut" in text
