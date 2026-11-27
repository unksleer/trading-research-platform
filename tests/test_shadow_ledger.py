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
import os
import pickle
import sys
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


# ── the rule is the sealed one ──────────────────────────────────────────────

def test_the_replay_runs_the_sealed_rule():
    assert sl.rule_mismatches(sl.registration()) == []


@pytest.mark.parametrize("key, value", [
    ("stop_loss_pct", 4.0), ("oversold", 30), ("trailing_stop_pct", 2.0),
    ("cooldown_hours_after_loss", 0), ("take_profit_pct", 10.0),
])
def test_a_rule_that_differs_from_the_seal_is_named(key, value):
    reg = copy.deepcopy(sl.registration())
    reg["config"][key] = value
    wrong = sl.rule_mismatches(reg)
    assert len(wrong) == 1 and wrong[0].startswith(key)


def test_a_different_gate_is_named():
    reg = copy.deepcopy(sl.registration())
    reg["config"]["trend_gate"]["days"] = 200
    assert sl.rule_mismatches(reg)[0].startswith("trend_gate.days")


def test_main_stops_before_replaying_another_rule(tmp_path):
    reg = copy.deepcopy(sl.registration())
    reg["config"]["stop_loss_pct"] = 3.0
    path = tmp_path / "reg.json"
    path.write_text(__import__("json").dumps(reg))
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

def test_blocked_entries_are_read_from_a_bot_log_in_local_time(tmp_path):
    log = tmp_path / "stock_zz.log"
    log.write_text(
        "2026-11-17 12:06:19,101 [stock/ZZ] INFO - ⚠️  Entry blocked — RSI recovered through 35 "
        "(35.0 -> 38.4); SPY closed 740.04 on 2026-11-16: entries off\n"
        "2026-11-17 12:06:19,100 [stock/ZZ] INFO - Indicators | RSI=38.4 | Position: NONE\n"
        "Traceback (most recent call last):\n"
        "2026-11-10 12:00:00,000 [stock/ZZ] INFO - ⚠️  Entry blocked — before the start\n")
    local = datetime(2026, 11, 17, 12, 6, 19).astimezone(timezone.utc)
    want = int(local.timestamp()) * sl.NS_SEC
    got = sl.blocked_ticks(str(log), since_ns=want - HOUR)
    assert list(got) == [want]
    assert len(sl.blocked_ticks(str(log))) == 2


def test_a_missing_log_is_not_an_empty_one(tmp_path):
    assert sl.blocked_ticks(str(tmp_path / "absent.log")) is None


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


def test_no_trade_is_entered_before_the_start():
    reg, minutes, sessions, closes = _world()
    out = sl.build(reg, minutes, sessions, closes, {}, {})
    start = sl.start_ns(reg)
    assert all(x["entry_t"] >= start for x in out["no_gate"] + out["no_gate_open"])


def test_with_logs_a_shut_gate_takes_only_the_logged_entries(tmp_path):
    reg, minutes, sessions, closes = _world(market_last=90.0)
    logs = tmp_path / "logs"
    logs.mkdir()
    tick = sessions[2][1] + 100 * MIN + 30 * sl.NS_SEC          # mid-session, third day
    local = datetime.fromtimestamp(tick / sl.NS_SEC)
    (logs / "stock_zz.log").write_text(
        f"{local:%Y-%m-%d %H:%M:%S},000 [stock/ZZ] INFO - Entry blocked — RSI recovered through 35\n")
    out = sl.build(reg, minutes, sessions, closes, {}, {}, log_dir=str(logs))
    entries = out["no_gate"] + out["no_gate_open"]
    assert len(entries) == 1 and entries[0]["from_log"] and entries[0]["gate_blocked"]
    assert entries[0]["entry_t"] == sessions[2][1] + 99 * MIN   # the bar that had finished
    assert out["logs_read"] == 1 and out["blocked_ticks"] == 1
    assert len(out["own"]) >= 2                                  # the check run still finds its own


def test_real_trades_since_the_start_are_counted_beside_the_replay():
    reg, minutes, sessions, closes = _world()
    start = pd.Timestamp(sl.start_ns(reg), tz="UTC")
    ledgers = {"ZZ": [
        _row((start - timedelta(days=3)).isoformat(), (start - timedelta(days=2)).isoformat(), 1.0),
        _row((start + timedelta(days=1)).isoformat(), (start + timedelta(days=2)).isoformat(), 1.0)]}
    out = sl.build(reg, minutes, sessions, closes, ledgers,
                   {"ZZ": (start + timedelta(days=3)).isoformat()})
    assert out["real_closed"] == 1 and out["real_open"] == 1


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


def test_main_from_a_snapshot_prints_writes_shadow_rows_and_touches_nothing_else(tmp_path, capsys):
    reg, minutes, sessions, closes = _world()
    reg_path = tmp_path / "reg.json"
    reg_path.write_text(__import__("json").dumps(reg))
    before = hashlib.sha256(reg_path.read_bytes()).hexdigest()
    sealed = hashlib.sha256(open(sl.REGISTRATION, "rb").read()).hexdigest()
    snap = tmp_path / "snap.pkl"
    snap.write_bytes(pickle.dumps({"minutes": minutes, "sessions": sessions,
                                   "market_closes": closes, "fetched": "made up"}))
    out_csv = tmp_path / "out" / "shadow.csv"
    code = sl.main(["--registration", str(reg_path), "--snapshot", str(snap),
                    "--root", str(tmp_path), "--csv", str(out_csv)])
    assert code == 0
    assert "Shadow ledger:" in capsys.readouterr().out
    rows = list(csv.DictReader(open(out_csv)))
    assert rows and all(r["mode"] == "SHADOW" for r in rows)
    assert hashlib.sha256(reg_path.read_bytes()).hexdigest() == before
    assert hashlib.sha256(open(sl.REGISTRATION, "rb").read()).hexdigest() == sealed
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out", "reg.json", "snap.pkl"]


def test_the_report_cannot_place_an_order():
    src = open(os.path.join(DIR, "shadow_ledger.py")).read()
    for word in ("submit_order", "place_buy", "place_sell", "close_position", "import stock_bot"):
        assert word not in src
