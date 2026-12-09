"""Venue rounding rules and the bot's /enter parsing (queued command contents)."""
from __future__ import annotations

import json

import pytest

import config
import store
import trade_cmds as tc
from control_bot import find_row
from trading import hl_price, hl_size, round_step


def test_hl_price_rules():
    assert hl_price(0.3115583, 0, up=False) == "0.31155"        # 5 significant figures
    assert hl_price(0.3115583, 0, up=True) == "0.31156"
    assert hl_price(123456.7, 5, up=False) == "123456"          # integers always allowed
    assert hl_price(45.678912, 2, up=False) == "45.678"         # 5 sig figs (and <= 4 decimals for szDec 2)
    assert hl_price(1.234567, 4, up=False) == "1.23"            # max 6 - szDecimals = 2 decimals
    assert hl_price(100.0, 2, up=False) == "100"                # canonical wire form, no trailing zeros
    assert hl_size(1580.7, 0) == "1580" and hl_size(0.123456, 3) == "0.123"


def test_round_step():
    assert round_step(0.31157, 0.0001) == pytest.approx(0.3115)
    assert round_step(0.31151, 0.0001, up=True) == pytest.approx(0.3116)
    assert round_step(1580.79, 0.1) == pytest.approx(1580.7)


ROW = {"key": "AERO", "aster_symbol": "AEROUSDT", "kind": "coin", "direction": 0, "gap_now_h": -0.00005,
       "aster_vol": 10_000.0, "hl_vol": 1_000_000.0, "aster_bid": 0.31, "aster_ask": 0.3102}


async def test_enter_queues_with_defaults(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    monkeypatch.setattr(tc, "_queue_and_wait", _fake_queue)
    out = await tc.cmd_enter(conn, ["aero", "300", "-2", "lev=2"], find_row, [ROW])
    a = json.loads(out.split(" ", 1)[0].rstrip(":"))
    assert a["direction"] == -1                      # today's gap negative -> long Aster / short HL
    assert a["maker"] == "aster"                     # rest on the thinner book
    assert a["min_edge"] == -2.0 and a["leverage"] == 2 and a["notional"] == 300.0
    out = await tc.cmd_enter(conn, ["AERO", "300", "maker=hl", "short"], find_row, [ROW])
    a = json.loads(out.split(" ", 1)[0].rstrip(":"))
    assert a["maker"] == "hl" and a["direction"] == 1 and a["min_edge"] is None
    assert "cap" in await tc.cmd_enter(conn, ["AERO", str(config.MAX_POSITION_USD + 1)], find_row, [ROW])


async def _fake_queue(conn, cmd, wait_s=6.0, **args):
    return json.dumps(args).replace(" ", "")


async def test_hl_order_state_from_stream_only_when_stream_saw_it():
    import time
    from trading import HLTrader
    h = HLTrader.__new__(HLTrader)
    h._rest_checked = {}

    class Feed:
        hl_ws_since = time.time() - 60
        hl_orders = {"1": ("open", 0.0, time.time() - 5), "2": ("filled", 3.0, time.time() - 5),
                     "3": ("canceled", 1.0, time.time() - 120)}     # #3 predates this connection
    h.feed = Feed()
    assert h._from_feed("1").status == "open" and h._from_feed("2").filled == 3.0
    assert h._from_feed("3") is None and h._from_feed("9") is None
    Feed.hl_ws_since = 0.0                                            # stream down: never trust it
    assert h._from_feed("1") is None


async def test_enter_on_a_held_pair_adds_to_it(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    calls = []

    async def q(conn, cmd, wait_s=6.0, **args):
        calls.append((cmd, args))
        return "adding"
    monkeypatch.setattr(tc, "_queue_and_wait", q)
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=-1,
                       maker="aster", state=store.OPEN, target_notional=310.0)
    store.record_fill(conn, pid, "aster", "entry", 1000.0, 0.31, 0.0, True, None)
    store.record_fill(conn, pid, "hl", "entry", -1000.0, 0.31, 0.0, False, None)
    out = await tc.cmd_enter(conn, ["AERO", "200", "1.5"], find_row, [ROW])
    assert calls == [("add", {"pid": pid, "notional": 200.0, "min_edge": 1.5, "maker": "aster",
                              "leverage": None, "minutes": None})]
    assert f"#{pid} AERO: adding" in out and "~$310" in out
    # Not the other way: that would shrink it.
    assert "use /exit" in await tc.cmd_enter(conn, ["AERO", "200", "short"], find_row, [ROW])
    # Not past the per-position cap, counted on what's held plus the add.
    assert "over the cap" in await tc.cmd_enter(conn, ["AERO", str(config.MAX_POSITION_USD)], find_row, [ROW])
    # Not while it is still working.
    store.update(conn, pid, state=store.EXITING)
    assert "wait for it" in await tc.cmd_enter(conn, ["AERO", "100"], find_row, [ROW])
    assert len(calls) == 1


async def test_trader_add_runs_an_entry_sized_to_the_addition(tmp_path):
    import trader as trmod
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=-1,
                       maker="aster", state=store.OPEN, target_notional=300.0, min_edge_bps=2.0)
    spawned = []

    class Ex:
        def busy(self, p):
            return False

        def spawn(self, p, coro):
            spawned.append(p)
            coro.close()

        def run_entry(self, p, add_notional=None):
            spawned.append(add_notional)

            async def _noop():
                return None
            return _noop()
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.ex = conn, Ex()
    out = await t.run_command("add", {"pid": pid, "notional": 150.0, "min_edge": None, "maker": "hl",
                                      "leverage": None, "minutes": None})
    assert out == "adding" and spawned == [150.0, pid]
    row = store.get(conn, pid)
    assert row["maker"] == "hl" and row["min_edge_bps"] is None        # this add's floor (default)
    store.update(conn, pid, state=store.EXITING)
    assert "not OPEN" in await t.run_command("add", {"pid": pid, "notional": 1.0})
