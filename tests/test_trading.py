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
    monkeypatch.setattr(config, "MAX_POSITION_USD", 2000)
    conn = store.connect(tmp_path / "t.db")
    monkeypatch.setattr(tc, "_queue_and_wait", _fake_queue)
    out = await tc.cmd_enter(conn, ["aero", "300", "-2", "lev=2"], find_row, [ROW])
    a = json.loads(out.split(" ", 1)[0].rstrip(":"))
    assert a["direction"] == -1                      # today's gap negative -> long Aster / short HL
    assert a["maker"] == "hl"                        # HL by default, even with Aster the thinner book
    assert a["min_edge"] == -2.0 and a["leverage"] == 2 and a["notional"] == 300.0
    out = await tc.cmd_enter(conn, ["AERO", "300", "maker=aster", "short"], find_row, [ROW])
    a = json.loads(out.split(" ", 1)[0].rstrip(":"))
    assert a["maker"] == "aster" and a["direction"] == 1 and a["min_edge"] is None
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
    assert calls == [("add", {"pid": pid, "notional": 200.0, "min_edge": 1.5, "maker": "hl",
                              "leverage": None, "minutes": None})]
    assert f"#{pid} AERO: adding" in out and "~$310" in out
    # Not the other way: that would shrink it.
    assert "use /exit" in await tc.cmd_enter(conn, ["AERO", "200", "short"], find_row, [ROW])
    # Not past the per-position cap, counted on what's held plus the add.
    monkeypatch.setattr(config, "MAX_POSITION_USD", 2000)
    assert "over the cap" in await tc.cmd_enter(conn, ["AERO", "2000"], find_row, [ROW])
    monkeypatch.setattr(config, "MAX_POSITION_USD", 0)                  # 0 = no cap (the default)
    assert "over the cap" not in await tc.cmd_enter(conn, ["AERO", "50000"], find_row, [ROW])
    assert calls.pop()[1]["notional"] == 50000.0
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


def test_orders_shows_exit_target_edge_now_and_its_24h_range(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=1,
                       maker="hl", state=store.EXITING, target_notional=300.0, entry_edge_bps=6.0,
                       exit_mode="passive", exit_target_bps=-2.0)
    store.record_fill(conn, pid, "aster", "entry", -1000.0, 0.31, 0.0, False, None)
    store.record_fill(conn, pid, "hl", "entry", 1000.0, 0.31, 0.0, True, None)
    # short Aster exits buy Aster ask / sell HL: exit edge = -(Aster ask / HL px - 1); here -5bp at HL mid
    row = {"key": "AERO", "aster_bid": 0.31, "aster_ask": 0.31 * 1.0005, "hl_bid": 0.3099, "hl_ask": 0.3101,
           "hl_mid": 0.31}
    st = {"aa_hm": {"24h": [-4.0, 1.0, 6.0]}, "aa_hb": {"24h": [-2.0, 3.0, 8.0]}}
    out = tc.cmd_orders(conn, [row], {"AERO": st})
    assert "exit target -2.0bp on HLmk (passive exit resting on HL)" in out
    assert "HLmk -5.0bp · Astmk - — HLmk 5.0bp short of +0.0 (target + 2 buffer): waiting" in out
    assert "exit edge 24h p10/50/90: T/T -8.0/-3.0/+2.0 · HLmk -6.0/-1.0/+4.0 · Astmk -" in out
    # Resting on Aster while HL is already over the target (XAI #9): say so, and how to switch.
    store.update(conn, pid, maker="aster", exit_target_bps=-4.5)
    row_t = dict(row, hl_tbid=0.3099, hl_task=0.3101)
    out = tc.cmd_orders(conn, [row_t], {"AERO": st})
    assert "exit target -4.5bp on Astmk (passive exit resting on ASTER)" in out and "Astmk 0.7bp short" in out
    assert f"HLmk is -1.8, over target — /exit {pid} cancel, then /exit {pid} passive -4.5 maker=hl" in out
    store.update(conn, pid, maker="hl", exit_target_bps=-2.0)
    # No exit working: say what watches it instead.
    # Nothing working: not listed in /orders beyond its id.
    store.update(conn, pid, state=store.OPEN, exit_mode=None, exit_target_bps=None, auto_exit=1)
    out = tc.cmd_orders(conn, [row], {"AERO": st})
    assert "no entry or exit orders working" in out and f"open, nothing working: #{pid} AERO (/pos)" in out
    assert "exit edge" not in out
    assert "no exit target set — the exit alert and /auto watch for the HLmk exit edge at its 24h p90 (+4.0bp)" \
        in "\n".join(tc.exit_view(store.get(conn, pid), row, st))


def test_fills_lists_every_fill_legs_and_edges(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="INIT", aster_symbol="INITUSDT", hl_coin="INIT", kind="coin", direction=1,
                       maker="aster", state=store.OPEN, target_notional=500.0, entry_edge_bps=-3.1)
    store.record_fill(conn, pid, "aster", "entry", -636.0, 0.1568, 0.01, True, "a1")
    store.record_fill(conn, pid, "hl", "entry", 97.0, 0.1567, 0.007, False, "h1")
    store.record_fill(conn, pid, "aster", "unwind", 539.0, 0.1570, 0.03, False, "a2")
    out = tc.cmd_fills(conn, ["INIT"])
    assert "#1 INIT S.Ast/L.HL OPEN · maker aster · 3 fills" in out
    assert "aster unwind" in out and "+539" in out and " tk " in out
    assert "hedge: legs match" in out
    # hedged pair 97 @ Aster 0.1568 / HL 0.1567 = +6.4bp; unwind of 539 bought back 0.0002 higher
    assert "entry, hedged pairs: 97 (~$15 a leg) @ Aster 0.1568 / HL 0.1567 → +6.4bp locked" in out
    assert "unwinds: 539 unhedged coins bought/sold back, cost $0.14 (price $0.11 + taker fees $0.03)" in out
    assert "bp of the hedged $ → net entry -" in out and "recorded entry edge -3.1bp" in out
    assert "realised price" in out
    assert tc.cmd_fills(conn, []).startswith("#1 INIT")              # newest by default


async def test_aster_margin_type_already_set_counts_as_done():
    from trading import AsterTrader, TradeError as TE
    t = AsterTrader.__new__(AsterTrader)
    calls = []

    async def call(method, path, params, order=False):
        calls.append(params)
        raise TE("Aster /fapi/v3/marginType: -4046 No need to change margin type.")
    t._call = call
    await t.set_margin_type("INITUSDT", True)                 # no raise
    assert calls == [{"symbol": "INITUSDT", "marginType": "ISOLATED"}]


async def test_add_refuses_a_leverage_change(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    monkeypatch.setattr(tc, "_queue_and_wait", _fake_queue)
    store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=-1,
                 maker="aster", state=store.OPEN, target_notional=300.0)
    assert "can't change on an add" in await tc.cmd_enter(conn, ["AERO", "100", "lev=5"], find_row, [ROW])


async def test_assetmode_reads_switches_and_reports_a_refusal(tmp_path):
    import trader as trmod
    from trading import TradeError as TE

    class Aster:
        multi, refuse, calls = True, None, []

        async def multi_assets(self):
            return self.multi

        async def set_multi_assets(self, enabled):
            self.calls.append(enabled)
            if self.refuse:
                raise TE(self.refuse)
            self.multi = enabled

    class V:
        aster = Aster()
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.v = store.connect(tmp_path / "t.db"), V()
    assert "Multi-Assets (cross margin only)" in await t.asset_mode("status")
    V.aster.refuse = "Aster /fapi/v3/multiAssetsMargin: -4167 Unable to adjust under open positions."
    out = await t.asset_mode("single")
    assert "refused" in out and "-4167" in out and "once it's flat" in out and V.aster.multi
    V.aster.refuse = None
    assert "switched to Single-Asset" in await t.asset_mode("single")
    assert V.aster.calls[-1] is False and not V.aster.multi
    assert "already Single-Asset" in await t.asset_mode("single")


async def test_assetmode_command_usage_and_queue(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    monkeypatch.setattr(tc, "_queue_and_wait", _fake_queue)
    assert json.loads(await tc.cmd_assetmode(conn, ["SINGLE"])) == {"mode": "single"}
    assert json.loads(await tc.cmd_assetmode(conn, [])) == {"mode": "status"}
    assert "usage" in await tc.cmd_assetmode(conn, ["iso"])


def test_exit_alert_needs_the_opportunity_to_hold():
    import trader as trmod
    t = trmod.Trader.__new__(trmod.Trader)
    s = lambda now, ok=True: t._sustained("exit-8", ok, now, 120)   # noqa: E731
    assert not s(0) and not s(30) and not s(90)          # first seen at 0: not yet
    assert s(120) and s(150)                              # held 2 minutes: alert
    assert not s(180, ok=False)                           # gone for one pass: clock restarts
    assert not s(210) and not s(300) and s(330)


def test_orders_shows_working_entry_floor_and_edge_now(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=1,
                       maker="hl", state=store.ENTERING, target_notional=300.0, min_edge_bps=4.0)
    # short Aster entry: sell Aster bid, buy HL. HL maker at HL best bid 0.3099: (0.31/0.3099-1) = +3.2bp
    row = {"key": "AERO", "aster_bid": 0.31, "aster_ask": 0.3102, "hl_bid": 0.3099, "hl_ask": 0.3101,
           "hl_mid": 0.31, "hl_tbid": 0.3099, "hl_task": 0.3101}
    st = {"ab_hm": {"24h": [-4.0, 1.0, 6.0]}, "ab_ha": {"24h": [-9.0, -3.0, 2.0]}}
    out = tc.cmd_orders(conn, [row], {"AERO": st})
    assert "entry floor +4.0bp" in out
    assert "entry edge now: HLmk +3.2 · T/T -3.2bp — 2.8bp short of +6.0 (floor +4.0 + 2 buffer): not resting" in out
    assert "entry edge 24h p10/50/90: HLmk -4.0/+1.0/+6.0 · T/T -9.0/-3.0/+2.0 (HLmk at HL mid" in out
    store.update(conn, pid, maker="aster")
    out = tc.cmd_orders(conn, [row], {"AERO": st})
    # Aster maker: sell at Aster ask 0.3102, buy HL best ask 0.3101: +3.2bp; no Aster-maker history yet
    assert "entry edge now: Astmk +3.2 · T/T -3.2bp" in out and "Astmk - · T/T" in out


def test_fills_defaults_to_the_most_recently_traded_position(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    kw = dict(aster_symbol="INITUSDT", hl_coin="INIT", kind="coin", direction=1, maker="hl", target_notional=300.0)
    p8 = store.create(conn, key="INIT", state=store.OPEN, **kw)
    p9 = store.create(conn, key="XAI", state=store.OPEN, **dict(kw, aster_symbol="XAIUSDT", hl_coin="XAI"))
    store.record_fill(conn, p9, "aster", "entry", 100.0, 0.0045, 0.0, True, None)
    store.record_fill(conn, p8, "aster", "entry", -651.0, 0.1533, 0.0, True, None)   # a later add on #8
    assert tc.cmd_fills(conn, []).startswith(f"#{p8} INIT")
    store.update(conn, p8, state=store.CLOSED)
    assert tc.cmd_fills(conn, ["init"]).startswith(f"#{p8} INIT")                  # closed: still found by symbol


async def test_exit_passive_takes_a_maker_venue(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    monkeypatch.setattr(tc, "_queue_and_wait", _fake_queue)
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=1,
                       maker="aster", state=store.OPEN, target_notional=300.0)
    out = await tc.cmd_exit(conn, [str(pid), "passive", "0", "maker=hl"], find_row, [ROW])
    a = json.loads(out.split(": ", 1)[1])
    assert a["mode"] == "passive" and a["target"] == 0.0 and a["maker"] == "hl"
    assert "usage" in await tc.cmd_exit(conn, [str(pid), "passive", "maker=x"], find_row, [ROW])


async def test_scheduled_exit_resolve_store_show_and_cancel(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    calls = []

    async def q(conn, cmd, wait_s=6.0, **a):
        calls.append((cmd, a))
        return "ok"
    monkeypatch.setattr(tc, "_queue_and_wait", q)
    now = 1_800_000_000_000 - 1_800_000_000_000 % 86_400_000 + 14 * 3_600_000 + 20 * 60_000   # 14:20 UTC
    row = dict(ROW, next_aster_ms=now + 100 * 60_000)                                         # 16:00
    assert tc.resolve_at("window", row, 1, now) == now + 40 * 60_000                         # 15:00
    assert tc.resolve_at("15:00", row, 1, now) == now + 40 * 60_000
    assert tc.resolve_at("14:00", row, 1, now) == now + (24 * 60 - 20) * 60_000              # tomorrow
    assert tc.resolve_at("+90m", row, 1, now) == now + 90 * 60_000
    row_in = dict(row, next_aster_ms=now + 30 * 60_000)
    assert tc.resolve_at("window", row_in, 1, now) == now                                    # already inside
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0)
    out = await tc.cmd_exit(conn, [str(pid), "passive", "10", "maker=aster", "at=+2h"], find_row, [ROW])
    assert "passive exit target +10bp resting on ASTER scheduled for" in out and not calls
    s = tc.scheduled_exit(conn, pid)
    assert s["mode"] == "passive" and s["target"] == 10.0 and s["maker"] == "aster"
    orders = tc.cmd_orders(conn, [ROW], {})
    assert "⏰ scheduled: passive exit target +10bp on ASTER at" in orders
    out = await tc.cmd_exit(conn, [str(pid), "cancel"], find_row, [ROW])
    assert "scheduled exit for" in out and tc.scheduled_exit(conn, pid) is None
    assert "no target: it will rest at ANY edge" in await tc.cmd_exit(conn, [str(pid), "passive", "at=+1h"],
                                                                         find_row, [ROW])
    assert "usage" in await tc.cmd_exit(conn, [str(pid), "passive", "5", "at=soon"], find_row, [ROW])


async def test_trader_starts_a_due_scheduled_exit(tmp_path):
    import trader as trmod
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0)
    started, alerts = [], []

    class Ex:
        def busy(self, pid):
            return False

        def spawn(self, pid, coro):
            started.append(pid)
            coro.close()

        async def run_exit_passive(self, pid, target, qty):
            pass

    class N:
        async def alert(self, m):
            alerts.append(m)
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.ex, t.n = conn, Ex(), N()
    store.kv_set(conn, f"sched-exit-{pid}", {"mode": "passive", "target": 10.0, "qty": None, "maker": "aster",
                                             "at": store.now_ms() + 60_000})
    await t._run_scheduled_exit(store.get(conn, pid))
    assert not started                                           # not due yet
    store.kv_set(conn, f"sched-exit-{pid}", {"mode": "passive", "target": 10.0, "qty": None, "maker": "aster",
                                             "at": store.now_ms() - 1})
    await t._run_scheduled_exit(store.get(conn, pid))
    assert started == [pid] and store.get(conn, pid)["maker"] == "aster"
    assert "scheduled passive exit target +10bp resting on ASTER started" in alerts[0]
    assert tc.scheduled_exit(conn, pid) is None                  # one-shot


async def test_exit_lock_sets_the_target_from_the_entry_edge(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    monkeypatch.setattr(tc, "_queue_and_wait", _fake_queue)
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0, entry_edge_bps=44.0)
    out = await tc.cmd_exit(conn, [str(pid), "passive", "lock=10"], find_row, [ROW])
    fee = (config.HL_MAKER_FEE + config.ASTER_TAKER_FEE) * 1e4
    a = json.loads(out.split(": ", 1)[1].split(" (lock")[0])
    assert a["target"] == pytest.approx(round(10 + fee - 44.0, 1))
    assert f"exit edge ≥ {round(10 + fee - 44.0, 1):+.1f}" in out
    out = await tc.cmd_exit(conn, [str(pid), "passive", "lock=10", "maker=aster", "at=+1h"], find_row, [ROW])
    fee_a = (config.ASTER_MAKER_FEE + config.HL_TAKER_FEE) * 1e4
    assert tc.scheduled_exit(conn, pid)["target"] == pytest.approx(round(10 + fee_a - 44.0, 1)) and "lock +10bp" in out
    store.update(conn, pid, entry_edge_bps=None)
    assert "no recorded entry edge" in await tc.cmd_exit(conn, [str(pid), "passive", "lock=10"], find_row, [ROW])


def test_orders_shows_the_traders_live_order_report(tmp_path, monkeypatch):
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="ACE", aster_symbol="ACEUSDT", hl_coin="ACE", kind="coin", direction=1,
                       maker="hl", state=store.ENTERING, target_notional=300.0, min_edge_bps=4.0)
    hb = tmp_path / "hb.json"
    now = store.now_ms()
    hb.write_text(json.dumps({"ts_ms": now, "tasks": [pid], "live": {str(pid): {
        "phase": "entry", "venue": "hl", "side": "BUY", "resting": True, "px": 0.5123, "qty": 195.0,
        "since_ms": now - 12_000, "edge": 7.8, "need": 6.0, "why": "resting", "ts_ms": now}}}))
    monkeypatch.setattr(config, "TRADER_HEARTBEAT_FILE", hb)
    out = tc.cmd_orders(conn, [], {})
    assert "▶ LIVE entry order on HL: BUY 195 @ 0.5123, resting 12s · edge +7.8 (keeps it while ≥ +6.0)" in out
    hb.write_text(json.dumps({"ts_ms": now, "tasks": [pid], "live": {str(pid): {
        "phase": "entry", "venue": "hl", "side": "BUY", "resting": False, "px": None, "qty": None,
        "since_ms": None, "edge": 3.1, "need": 6.0, "why": "edge +3.1 under +6.0", "ts_ms": now}}}))
    assert "▷ no entry order resting: edge +3.1 under +6.0" in tc.cmd_orders(conn, [], {})


def test_exitalerts_toggle(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="ASTER", aster_symbol="ASTERUSDT", hl_coin="ASTER", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0)
    assert "OFF" in tc.cmd_exitalerts(conn, ["ASTER", "off"]) and store.kv_get(conn, f"no-exit-alerts-{pid}")
    assert f"#{pid} ASTER" in tc.cmd_exitalerts(conn, [])
    assert "back ON" in tc.cmd_exitalerts(conn, [str(pid), "on"]) and not store.kv_get(conn, f"no-exit-alerts-{pid}")
