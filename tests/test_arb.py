"""Executor state machines against fake venues: maker entry hedged per fill, partial hedge -> unwind, failed
hedge -> abort, exits now / passive; plus the pure maths and leg accounting."""
from __future__ import annotations

import itertools

import pytest

import arbmath as am
import config
import store
from arb import Executor, Venues
from feeds import Book
from trading import OrderState, Spec, TradeError


# ── pure maths ──

def test_sides_and_edges():
    # long Aster / short HL entry: buy Aster, sell HL; exit reverses
    assert am.side("aster", -1, "enter") == "BUY" and am.side("hl", -1, "enter") == "SELL"
    assert am.side("aster", -1, "exit") == "SELL" and am.side("hl", 1, "enter") == "BUY"
    # bought Aster at 100.0, sold HL at 100.02: 2bp in your favour
    assert am.edge_bps(100.0, 100.02, -1, "enter") == pytest.approx(2.0, abs=0.01)
    assert am.edge_bps(100.0, 100.02, -1, "exit") == pytest.approx(-2.0, abs=0.01)


def test_hedge_cap_keeps_the_floor():
    # maker HL sold at 100.02 (long-Aster entry); Aster buy cap for a 0bp floor = 100.02
    cap = am.hedge_cap("hl", 100.02, -1, "enter", 0.0)
    assert am.edge_bps(cap, 100.02, -1, "enter") == pytest.approx(0.0, abs=1e-9)
    # maker Aster bought at 100.0; HL sell cap for +3bp
    cap = am.hedge_cap("aster", 100.0, -1, "enter", 3.0)
    assert am.edge_bps(100.0, cap, -1, "enter") == pytest.approx(3.0, abs=1e-6)
    # short Aster entry, maker Aster sold at 100.05; HL buy cap for -5bp
    cap = am.hedge_cap("aster", 100.05, 1, "enter", -5.0)
    assert am.edge_bps(100.05, cap, 1, "enter") == pytest.approx(-5.0, abs=1e-6)
    assert am.clamp_cap(200.0, 100.0, "BUY", 50) == pytest.approx(100.5)


def test_exit_worth_needs_days_of_funding():
    # AERO-like: long Aster / short HL (d=-1), gap -55%/yr -> earning ~15bp/day
    gap_h = -0.55 / 8760
    gain, need, ok = am.exit_worth(4.4, -13.0, 5.0, gap_h, -1, 2.5)
    assert round(gain, 1) == -13.6 and round(need, 1) == 37.7 and not ok
    assert am.exit_worth(4.4, 40.0, 5.0, gap_h, -1, 2.5)[2]
    # funding against the position: any positive basis gain is enough
    g, n, ok = am.exit_worth(4.4, -3.0, 1.0, -gap_h, -1, 2.5)
    assert g == pytest.approx(0.4) and n == 0 and ok


def test_stop_trigger_and_liq_distance():
    assert am.stop_trigger(110.0, 100.0, 5) == pytest.approx(104.5)        # short: liq above
    assert am.stop_trigger(90.0, 100.0, 5) == pytest.approx(94.5)          # long: liq below
    assert am.stop_trigger(101.0, 100.0, 5) is None                         # trigger would be past the mark
    assert am.liq_distance_pct(90.0, 100.0) == pytest.approx(10.0)


def test_leg_accounting():
    lg = store.Leg()
    lg.apply(2.0, 100.0, 0.1)
    lg.apply(1.0, 103.0, 0.05)
    assert lg.qty == 3.0 and lg.avg == pytest.approx(101.0)
    lg.apply(-3.0, 102.0, 0.1)
    assert lg.qty == 0 and lg.realized == pytest.approx(3.0) and lg.fees == pytest.approx(0.25)
    sh = store.Leg()
    sh.apply(-2.0, 50.0, 0)
    sh.apply(1.0, 49.0, 0)
    assert sh.qty == -1.0 and sh.realized == pytest.approx(1.0)


# ── fake venues ──

class FakeBooks:
    def __init__(self):
        self.b = {}

    def set(self, venue, sym, bid, ask, depth=1000.0):
        self.b[(venue, sym)] = Book([(bid, depth)], [(ask, depth)])

    async def watch(self, *a):
        pass

    def get(self, venue, sym, refresh=True):
        return self.b.get((venue, sym))

    async def fresh(self, venue, sym):
        return self.b.get((venue, sym))


class FakeTrader:
    """Maker orders fill `fill_per_query` of their size on each query; takers fill `taker_ratio` of the qty
    at the touch (if the cap allows it)."""
    ids = itertools.count(1)

    def __init__(self, venue, books, step=0.01):
        self.venue, self.books = venue, books
        self.specs = {"XYZUSDT": Spec(0.01, step, step, 5.0), "XYZ": Spec(0, step, step, 10.0, 2, 1)}
        self.orders = {}
        self.taker_ratio = 1.0
        self.fill_per_query = 1.0
        self.takers = []
        self.vault = "0xsub"

    async def maker(self, sym, side, qty, px, reduce_only=False):
        oid = str(next(self.ids))
        self.orders[oid] = {"qty": qty, "px": px, "filled": 0.0, "open": True}
        return OrderState(oid, "open", 0.0, 0.0)

    async def query(self, sym, oid):
        o = self.orders[oid]
        if o["open"]:
            o["filled"] = min(o["qty"], round(o["filled"] + o["qty"] * self.fill_per_query, 12))
            if o["filled"] >= o["qty"]:
                o["open"] = False
        return OrderState(oid, "open" if o["open"] else "filled", o["filled"], o["px"])

    async def cancel(self, sym, oid):
        o = self.orders[oid]
        o["open"] = False
        return OrderState(oid, "cancelled", o["filled"], o["px"])

    async def taker(self, sym, side, qty, cap, reduce_only=False):
        b = self.books.get(self.venue, sym)
        touch = b.ask if side == "BUY" else b.bid
        ok = touch <= cap if side == "BUY" else touch >= cap
        q = round(qty * self.taker_ratio, 2) if ok else 0.0
        self.takers.append((side, qty, cap, q, reduce_only))
        return OrderState(str(next(self.ids)), "filled" if q else "cancelled", q, touch if q else 0.0)

    async def income(self, *a):
        return [{"income": "0.5"}]

    async def set_margin_type(self, sym, isolated):
        self.margin = ("isolated" if isolated else "cross", sym)

    async def set_leverage(self, sym, lev, cross=True):
        self.leverage = (lev, cross)

    async def info(self, body):
        return [{"delta": {"coin": "XYZ", "usdc": "0.25"}}]


class Note:
    def __init__(self):
        self.msgs = []

    async def alert(self, m):
        self.msgs.append(m)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(config, "REPRICE_MIN_SECONDS", 0.0)
    monkeypatch.setattr(config, "ENTRY_RESTING_POLL_SECONDS", 0.001)
    monkeypatch.setattr(config, "ENTRY_KEEP_BUFFER_BPS", 0.0)
    monkeypatch.setattr(config, "ENTRY_MAX_CLIP_USD", 100.0)
    conn = store.connect(tmp_path / "t.db")
    books = FakeBooks()
    books.set("hl", "XYZ", 100.0, 100.02)
    books.set("aster", "XYZUSDT", 99.98, 100.0)
    a, h = FakeTrader("aster", books), FakeTrader("hl", books)
    note = Note()
    ex = Executor(conn, Venues(a, h, books), note)
    return conn, ex, a, h, books, note


def _new(conn, direction=-1, maker="hl", notional=200.0, min_edge=0.0):
    return store.create(conn, key="XYZ", aster_symbol="XYZUSDT", hl_coin="XYZ", kind="coin", direction=direction,
                        maker=maker, state=store.PENDING, target_notional=notional, min_edge_bps=min_edge)


async def test_entry_fills_and_hedges_every_clip(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    p = store.get(conn, pid)
    lg = store.legs(conn, pid)
    assert p["state"] == store.OPEN
    # two $100 clips of 0.99; the last 0.01 ($1) is under the venue minimum, so the entry stops there
    assert lg["hl"].qty == pytest.approx(-1.98) and lg["aster"].qty == pytest.approx(1.98)
    assert p["entry_edge_bps"] == pytest.approx(2.0, abs=0.05)              # sold HL 100.02, bought Aster 100.00
    assert all(side == "BUY" and not ro for side, *_, ro in a.takers)       # hedges buy Aster, not reduce-only
    assert "OPEN" in note.msgs[-1]


async def test_entry_waits_while_edge_below_floor(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "ENTRY_TIMEOUT_MINUTES", 0.0005)
    pid = _new(conn, min_edge=5.0)                                          # edge is only +2bp
    await ex.run_entry(pid)
    assert not h.orders and store.get(conn, pid)["state"] == store.CANCELLED


async def test_partial_hedge_unwinds_the_rest(env):
    conn, ex, a, h, books, note = env
    a.taker_ratio = 0.5
    pid = _new(conn, notional=100.0)
    await ex.run_entry(pid)
    lg = store.legs(conn, pid)
    assert abs(lg["aster"].qty) == pytest.approx(abs(lg["hl"].qty), abs=0.011)   # hedged part kept, rest unwound
    unwinds = [t for t in h.takers if t[4]]
    assert unwinds and unwinds[0][0] == "BUY"                              # buy back the HL short, reduce-only
    assert any("unwinding" in m for m in note.msgs)


async def test_failed_hedge_aborts_and_ends_flat(env):
    conn, ex, a, h, books, note = env
    a.taker_ratio = 0.0
    pid = _new(conn)
    await ex.run_entry(pid)
    p = store.get(conn, pid)
    lg = store.legs(conn, pid)
    assert p["state"] == store.CANCELLED and lg["hl"].qty == pytest.approx(0) and lg["aster"].qty == 0
    assert len(h.orders) == 1                                              # stopped after the first clip
    assert p["realized_usd"] < 0


async def test_hl_at_oi_cap_cancels_before_trading(env):
    conn, ex, a, h, books, note = env

    async def capped():
        return {"XYZ"}
    h.at_oi_cap = capped
    pid = _new(conn, maker="aster")
    await ex.run_entry(pid)
    p = store.get(conn, pid)
    assert p["state"] == store.CANCELLED and "open interest" in p["note"]
    assert not a.orders and not h.orders and not h.takers


async def test_rejected_hedge_says_so_and_aborts(env):
    conn, ex, a, h, books, note = env

    async def reject(*a_, **k):
        raise TradeError("HL IOC XYZ: Cannot increase position when open interest is at cap")
    h.taker = reject
    pid = _new(conn, maker="aster")
    await ex.run_entry(pid)
    p = store.get(conn, pid)
    lg = store.legs(conn, pid)
    assert p["state"] == store.CANCELLED and "rejected the hedge" in p["note"] and "open interest" in p["note"]
    assert lg["aster"].qty == pytest.approx(0) and len(a.orders) == 1
    assert not any("moved past the floor" in m for m in note.msgs)


async def test_exit_now_closes_both_legs_and_books_funding(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    await ex.run_exit_now(pid, None)
    p = store.get(conn, pid)
    assert p["state"] == store.CLOSED and p["funding_usd"] == pytest.approx(0.75)
    lg = store.legs(conn, pid)
    assert lg["aster"].qty == 0 and lg["hl"].qty == 0
    assert all(t[4] for t in a.takers[-1:]) and all(t[4] for t in h.takers[-1:])   # exits are reduce-only


async def test_passive_exit_rests_on_maker_and_hedges(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    n_orders = len(h.orders)
    await ex.run_exit_passive(pid, None, None)
    p = store.get(conn, pid)
    assert p["state"] == store.CLOSED
    assert len(h.orders) > n_orders                                       # exit worked as maker on HL
    assert a.takers[-1][0] == "SELL" and a.takers[-1][4]                  # hedged by selling Aster, reduce-only


async def test_partial_exit_leaves_the_rest_open(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    await ex.run_exit_now(pid, 1.0)
    lg = store.legs(conn, pid)
    assert store.get(conn, pid)["state"] == store.OPEN
    assert lg["aster"].qty == pytest.approx(0.98) and lg["hl"].qty == pytest.approx(-0.98)



async def test_add_scales_up_the_open_position(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    before = store.legs(conn, pid)
    await ex.run_entry(pid, add_notional=100.0)
    p, lg = store.get(conn, pid), store.legs(conn, pid)
    assert p["state"] == store.OPEN
    assert lg["aster"].qty == pytest.approx(before["aster"].qty + 0.99)    # one more $100 clip, both legs
    assert lg["hl"].qty == pytest.approx(before["hl"].qty - 0.99)
    assert p["target_notional"] == pytest.approx(abs(lg["aster"].qty) * lg["aster"].avg)
    assert "add done" in note.msgs[-1] and "+0.99" in note.msgs[-1] and "blended" in note.msgs[-1]


async def test_add_that_fills_nothing_leaves_the_position_open(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    before = store.legs(conn, pid)["aster"].qty
    monkeypatch.setattr(config, "ENTRY_TIMEOUT_MINUTES", 0.0005)
    store.update(conn, pid, min_edge_bps=5.0)                                 # edge is only +2bp
    await ex.run_entry(pid, add_notional=100.0)
    assert store.get(conn, pid)["state"] == store.OPEN
    assert store.legs(conn, pid)["aster"].qty == pytest.approx(before)
    assert "nothing added" in note.msgs[-1]


async def test_unwound_clips_dont_count_towards_the_target(env):
    """INIT #8: two clips mostly unwound, yet the entry declared itself filled at ~$327 of $500 — the
    unwound coins had been counted. Only hedged coins count now."""
    conn, ex, a, h, books, note = env
    ratios = iter([0.1])                       # the first hedge mostly misses, the rest fill

    async def taker(sym, side, qty, cap, reduce_only=False, _orig=a.taker):
        a.taker_ratio = next(ratios, 1.0) if not reduce_only else 1.0
        return await _orig(sym, side, qty, cap, reduce_only)
    a.taker = taker
    pid = _new(conn, notional=300.0)                                     # 3.0 coins at ~100
    await ex.run_entry(pid)
    lg = store.legs(conn, pid)
    assert abs(lg["aster"].qty) == pytest.approx(abs(lg["hl"].qty), abs=0.011)
    assert abs(lg["aster"].qty) >= 2.9                                    # ~the full target hedged
    assert "unwound" in note.msgs[-1] and "cost $" in note.msgs[-1]


async def test_entry_stops_when_unwinding_keeps_eating_the_target(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "ENTRY_MAX_UNWIND_MULT", 0.5)
    a.taker_ratio = 0.5                                                   # every hedge half misses
    pid = _new(conn, notional=200.0)
    await ex.run_entry(pid)
    assert "keep arriving as the basis moves away" in note.msgs[-1]
    lg = store.legs(conn, pid)
    assert abs(lg["aster"].qty) == pytest.approx(abs(lg["hl"].qty), abs=0.011)


async def test_entry_edge_is_from_hedged_pairs(env):
    """The entry edge is the hedged pairs' own (each maker fill against its hedge); a partly unwound first
    clip and a 1% move between clips don't change it — and it agrees with the legs' averages."""
    conn, ex, a, h, books, note = env
    calls = {"n": 0}

    async def taker(sym, side, qty, cap, reduce_only=False, _orig=a.taker):
        if reduce_only:
            return await _orig(sym, side, qty, cap, reduce_only)
        calls["n"] += 1
        a.taker_ratio = 0.1 if calls["n"] == 1 else 1.0
        if calls["n"] == 2:                    # the market moves up 1% after the first clip
            books.set("hl", "XYZ", 101.0, 101.02)
            books.set("aster", "XYZUSDT", 100.98, 101.0)
        return await _orig(sym, side, qty, cap, reduce_only)
    a.taker = taker
    pid = _new(conn, notional=300.0)
    await ex.run_entry(pid)
    p, lg = store.get(conn, pid), store.legs(conn, pid)
    legs_edge = am.edge_bps(lg["aster"].avg, lg["hl"].avg, p["direction"], "enter")
    assert p["entry_edge_bps"] == pytest.approx(2.0, abs=0.1)            # what each hedged pair locked in
    assert legs_edge == pytest.approx(p["entry_edge_bps"], abs=0.2)      # the two agree
    assert "entry edge +2.0bp (hedged pairs)" in note.msgs[-1] and "averages say" not in note.msgs[-1]


INIT8 = [  # /fills 8, in order: (venue, phase, qty, price, fee)
    ("aster", "entry", -634, 0.15765, 0.0100), ("hl", "entry", 634, 0.15751, 0.0449),
    ("aster", "entry", -636, 0.15717, 0.0100), ("hl", "entry", 97, 0.15708, 0.0069),
    ("aster", "unwind", 539, 0.157669, 0.0297),
    ("aster", "entry", -639, 0.15647, 0.0100), ("hl", "entry", 91, 0.15631, 0.0064),
    ("aster", "unwind", 548, 0.15667, 0.0300),
    ("aster", "entry", -639, 0.15631, 0.0100), ("hl", "entry", 639, 0.15618, 0.0449),
    ("aster", "entry", -625, 0.15653, 0.0098), ("hl", "entry", 625, 0.15636, 0.0440),
]


def _init8(conn):
    pid = store.create(conn, key="INIT", aster_symbol="INITUSDT", hl_coin="INIT", kind="coin", direction=1,
                       maker="aster", state=store.OPEN, target_notional=327.0, entry_edge_bps=-3.1)
    for venue, phase, q, px, fee in INIT8:
        store.record_fill(conn, pid, venue, phase, q, px, fee, phase == "entry" and venue == "aster", None)
    return pid


def test_unwinds_close_against_the_clip_they_undid(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    pid = _init8(conn)
    lg = store.legs(conn, pid)
    assert lg["aster"].qty == pytest.approx(-2086)
    assert lg["aster"].avg == pytest.approx(0.156830, abs=2e-6)          # what the held coins were sold at
    assert lg["hl"].avg == pytest.approx(0.156686, abs=2e-6)
    assert am.edge_bps(lg["aster"].avg, lg["hl"].avg, 1, "enter") == pytest.approx(9.2, abs=0.1)
    # The two unwinds' real cost: 539 x (0.157669 - 0.15717) + 548 x (0.15667 - 0.15647)
    assert lg["aster"].realized == pytest.approx(-(539 * 0.000499 + 548 * 0.0002), abs=1e-6)


def test_exits_still_close_at_the_average():
    lg = store.Leg()
    lg.apply(-10, 100.0, 0)
    lg.apply(-10, 110.0, 0)
    lg.apply(5, 104.0, 0)                                  # an exit, not an unwind: at the average (105)
    assert lg.avg == pytest.approx(105.0) and lg.realized == pytest.approx(5.0)
    lg.apply(5, 112.0, 0, lifo=True)                       # an unwind: against the 110 lot
    # The exit left both lots 7.5 each (pro rata); the unwind takes 5 off the 110 lot.
    assert lg.avg == pytest.approx((7.5 * 100 + 2.5 * 110) / 10) and lg.realized == pytest.approx(5.0 - 10.0)


def test_trader_restart_corrects_a_stored_edge(tmp_path):
    import trader as trmod
    conn = store.connect(tmp_path / "t.db")
    pid = _init8(conn)
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn = conn
    notes = t.recompute_entry_edges()
    assert store.get(conn, pid)["entry_edge_bps"] == pytest.approx(9.2, abs=0.1)
    assert notes and "-3.1 -> +9.2bp" in notes[0]
    assert t.recompute_entry_edges() == []                 # idempotent


async def test_new_entry_sets_isolated_margin_and_a_default_leverage(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "ENTRY_MARGIN_MODE", "isolated")
    monkeypatch.setattr(config, "ENTRY_DEFAULT_LEVERAGE", 3)
    pid = _new(conn)
    await ex.run_entry(pid)
    assert a.margin == ("isolated", "XYZUSDT") and a.leverage == (3, True)   # Aster: leverage call has no mode
    assert h.leverage == (3, False)                                          # HL: isCross False = isolated
    assert store.get(conn, pid)["leverage"] == 3
    # An add keeps the position's margin mode and leverage: nothing is re-set.
    a.margin = h.leverage = None
    await ex.run_entry(pid, add_notional=100.0)
    assert a.margin is None and h.leverage is None


async def test_margin_refusal_is_reported_and_the_entry_goes_on(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "ENTRY_MARGIN_MODE", "isolated")

    async def refuse(sym, isolated):
        raise TradeError("Aster /fapi/v3/marginType: -4048 Margin type cannot be changed if there exists position.")
    a.set_margin_type = refuse
    pid = _new(conn)
    await ex.run_entry(pid)
    assert any("margin not fully set" in m and "-4048" in m for m in note.msgs)
    assert store.get(conn, pid)["state"] == store.OPEN


async def test_multi_assets_refusal_says_what_to_do(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "ENTRY_MARGIN_MODE", "isolated")

    async def refuse(sym, isolated):
        raise TradeError("Aster /fapi/v3/marginType: -4168 Unable to adjust to isolated-margin mode under the "
                         "Multi-Assets mode.")
    a.set_margin_type = refuse
    await ex.run_entry(_new(conn))
    assert any("Multi-Assets mode" in m and "/assetmode single" in m for m in note.msgs)


async def test_entry_runs_record_quoted_vs_achieved_by_maker(env):
    conn, ex, a, h, books, note = env
    a.taker_ratio = 0.5                                   # half of each hedge misses: unwinds
    pid = _new(conn, notional=200.0)
    await ex.run_entry(pid)
    r = conn.execute("SELECT * FROM entry_runs WHERE position_id=?", (pid,)).fetchone()
    assert r["maker"] == "hl" and r["quoted_bps"] == pytest.approx(2.0, abs=0.05)
    assert r["achieved_bps"] == pytest.approx(2.0, abs=0.05) and r["hedged_qty"] > 0
    assert r["unwound_qty"] > 0 and r["unwind_cost_usd"] > 0 and r["hedged_usd"] > 0
    import trade_cmds as tc
    out = tc.cmd_entrystats(conn, [])
    assert out.splitlines()[2].startswith("HL") and "last runs:" in out and "maker hl" in out


async def test_clip_alerts_on_entry_and_exit(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    clips = [m for m in note.msgs if "entry clip" in m]
    assert len(clips) == 2                                                   # two $100 clips
    assert "bought Aster / sold HL" in clips[0] and "entry edge +2.0bp locked" in clips[0]
    assert "this run 1.98 @ +2.0bp" in clips[1]
    await ex.run_exit_passive(pid, None, None)
    ex_clips = [m for m in note.msgs if "exit clip" in m]
    assert ex_clips and all("sold Aster / bought HL" in m and "exit edge" in m and "basis P&L" in m
                            and "entry +2.0bp" in m for m in ex_clips)
    monkeypatch.setattr(config, "CLIP_ALERTS", False)
    n = len(note.msgs)
    pid2 = _new(conn)
    await ex.run_entry(pid2)
    assert not any("clip" in m for m in note.msgs[n:])


async def test_exit_now_sends_one_clip_with_both_legs(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    await ex.run_exit_now(pid, None)
    clips = [m for m in note.msgs if "exit clip (taker both)" in m]
    assert len(clips) == 1 and "basis P&L" in clips[0]


async def test_resting_entry_pulled_at_once_when_edge_drops_under_floor(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "REPRICE_MIN_SECONDS", 1000.0)       # ordinary repricing can't fire
    h.fill_per_query = 0.0                                             # the HL bid never fills
    pid = _new(conn)                                                   # long Aster / short HL, edge +2bp
    store.update(conn, pid, timeout_min=0.002)
    real_query = h.query
    cancels, queries = [], []

    async def query(sym, oid):
        queries.append(oid)
        books.set("aster", "XYZUSDT", 100.02, 100.04)                 # Aster ask up: edge now -2bp
        return await real_query(sym, oid)

    real_cancel = h.cancel

    async def cancel(sym, oid):
        cancels.append(oid)
        return await real_cancel(sym, oid)
    h.query, h.cancel = query, cancel
    await ex.run_entry(pid)
    # pulled on the first look after the edge collapsed — not left resting (and queried) until the timeout
    assert len(h.orders) == 1 and cancels == list(h.orders) and len(queries) <= 2
    assert store.get(conn, pid)["state"] == store.CANCELLED          # nothing filled, nothing unwound


async def test_keep_buffer_stops_placing_at_the_floor(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "ENTRY_KEEP_BUFFER_BPS", 2.5)          # edge +2bp, floor 0: under floor+2.5
    pid = _new(conn)
    store.update(conn, pid, timeout_min=0.002)
    await ex.run_entry(pid)
    assert not h.orders and store.get(conn, pid)["state"] == store.CANCELLED


async def test_resting_exit_pulled_at_once_when_edge_drops_under_target(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn)                                     # long Aster / short HL
    await ex.run_entry(pid)
    monkeypatch.setattr(config, "REPRICE_MIN_SECONDS", 1000.0)       # ordinary repricing can't fire
    monkeypatch.setattr(config, "EXIT_PASSIVE_MAX_HOURS", 0.00005)    # ~0.2s, then give up
    h.fill_per_query = 0.0
    n0 = len(h.orders)
    real_query, queries, cancels = h.query, [], []

    async def query(sym, oid):
        queries.append(oid)
        books.set("aster", "XYZUSDT", 99.90, 99.92)                   # Aster bid drops: exit edge -10bp
        return await real_query(sym, oid)
    real_cancel = h.cancel

    async def cancel(sym, oid):
        cancels.append(oid)
        return await real_cancel(sym, oid)
    h.query, h.cancel = query, cancel
    # exit = sell Aster bid 99.98 / buy HL at its bid 100.00: -2bp; target -5 rests (≥ -5 + 0 buffer)
    await ex.run_exit_passive(pid, -5.0, None)
    assert len(h.orders) == n0 + 1 and len(cancels) == 1 and len(queries) <= 2
    assert store.get(conn, pid)["state"] == store.OPEN                 # nothing filled: still open


async def test_exit_buffer_stops_placing_at_the_target(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    await ex.run_entry(pid)
    monkeypatch.setattr(config, "ENTRY_KEEP_BUFFER_BPS", 2.0)
    monkeypatch.setattr(config, "EXIT_PASSIVE_MAX_HOURS", 0.00005)
    n0 = len(h.orders)
    await ex.run_exit_passive(pid, -3.0, None)        # edge -2 < -3 + 2: never placed
    assert len(h.orders) == n0


async def test_exit_pauses_after_a_clip_lands_well_under_the_target(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn)                                     # long Aster / short HL: exit sells Aster, buys HL
    await ex.run_entry(pid)
    monkeypatch.setattr(config, "EXIT_PAUSE_SECONDS", 1000.0)
    monkeypatch.setattr(config, "EXIT_PASSIVE_MAX_HOURS", 0.0001)     # ~0.36s
    n0 = len(h.orders)
    real_query, real_taker = h.query, a.taker

    async def query(sym, oid):                           # the HL bid fills as Aster's bid drops 20bp...
        books.set("aster", "XYZUSDT", 99.78, 99.80)
        return await real_query(sym, oid)

    async def taker(sym, side, qty, cap, reduce_only=False):
        st = await real_taker(sym, side, qty, cap, reduce_only)
        books.set("aster", "XYZUSDT", 99.98, 100.0)     # ...then recovers: the edge is fine again
        return st
    h.query, a.taker = query, taker
    await ex.run_exit_passive(pid, -3.0, None)
    clips = [m for m in note.msgs if "exit clip" in m]
    assert len(clips) == 1 and "pausing 1000s" in clips[0]
    assert len(h.orders) == n0 + 1                       # paused: no second order although the edge recovered
    assert store.get(conn, pid)["state"] == store.OPEN   # half closed, the rest still open


async def test_stop_guard_rearms_on_size_liq_move_and_missing_order(tmp_path, monkeypatch):
    import trader as trmod
    from trading import OrderState
    monkeypatch.setattr(config, "STOP_BEFORE_LIQ_PCT", 5)
    monkeypatch.setattr(config, "STOP_REARM_TOLERANCE_PCT", 0.25)
    monkeypatch.setattr(config, "STOP_VERIFY_SECONDS", 0)
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="XYZ", aster_symbol="XYZUSDT", hl_coin="XYZ", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0)
    p = store.get(conn, pid)
    placed, cancelled, status = [], [], {}

    class V:
        def __init__(self, venue):
            self.venue = venue

        async def stop(self, *a):
            oid = f"{self.venue}{len(placed)}"
            placed.append((self.venue, a))
            status[oid] = "open"
            return OrderState(oid, "open", 0, 0)

        async def cancel(self, sym, oid):
            cancelled.append(oid)
            status[oid] = "cancelled"

        async def query(self, sym, oid):
            return OrderState(oid, status.get(oid, "unknown"), 0, 0)
    va, vh = V("aster"), V("hl")

    class Vs:
        aster, hl = va, vh

        def t(self, v):
            return va if v == "aster" else vh
    alerts = []

    class N:
        async def alert(self, m):
            alerts.append(m)
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.v, t.n, t.flags = conn, Vs(), N(), {}
    # short Aster 1000 @ mark 1.0, liq 1.5 -> stop 1.425; long HL 1000, liq 0.5 -> stop 0.525
    ap = {"XYZUSDT": {"positionAmt": "-1000", "markPrice": "1.0", "liquidationPrice": "1.5"}}
    hp = {"XYZ": {"szi": "1000", "positionValue": "1000", "liquidationPx": "0.5"}}
    await t._ensure_stops(p, ap, hp)
    st = store.kv_get(conn, f"stops-{pid}")
    assert st["aster"]["trigger"] == pytest.approx(1.425) and st["hl"]["trigger"] == pytest.approx(0.525)
    assert len(placed) == 2 and not alerts                       # first arming: no alert
    await t._ensure_stops(p, ap, hp)
    assert len(placed) == 2                                      # unchanged and still on the venue
    hp["XYZ"]["liquidationPx"] = "0.45"                          # isolated margin topped up: liq further away
    await t._ensure_stops(p, ap, hp)
    assert len(placed) == 3 and store.kv_get(conn, f"stops-{pid}")["hl"]["trigger"] == pytest.approx(0.4725)
    assert "hl stop re-armed at 0.4725" in alerts[-1] and "liq moved" in alerts[-1]
    ap["XYZUSDT"]["positionAmt"] = "-1500"                       # an add
    hp["XYZ"].update(szi="1500", positionValue="1500")
    await t._ensure_stops(p, ap, hp)
    assert len(placed) == 5 and "size 1000 → 1500" in alerts[-1]
    status[store.kv_get(conn, f"stops-{pid}")["aster"]["oid"]] = "cancelled"   # cancelled by hand on Aster
    await t._ensure_stops(p, ap, hp)
    assert len(placed) == 6 and "gone from the venue" in alerts[-1]
    import trade_cmds as tc
    out = tc.stops_overview(conn)
    assert "XYZ aster: stop 1.425 for 1500 · liq 1.5" in out and "XYZ hl: stop 0.4725 for 1500" in out


async def test_trader_sends_the_funding_exit_window_once_per_settlement(tmp_path, monkeypatch):
    import json as _json
    import time as _time
    import trader as trmod
    now = int(_time.time() * 1000)
    row = {"key": "XYZ", "aster_now_h": -0.01222 / 4, "hl_now_h": -0.00264, "aster_interval_h": 4.0,
           "next_aster_ms": now + 40 * 60_000, "gap_now_h": 0.0, "gap_24h_h": None}
    snap = tmp_path / "snap.json"
    snap.write_text(_json.dumps({"rows": [row]}))
    monkeypatch.setattr(config, "FUNDING_SNAPSHOT_FILE", snap)
    monkeypatch.setattr(config, "BASIS_STATS_FILE", tmp_path / "none.json")
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="XYZ", aster_symbol="XYZUSDT", hl_coin="XYZ", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0, entry_edge_bps=5.0)
    books = FakeBooks()
    books.set("hl", "XYZ", 100.0, 100.02)
    books.set("aster", "XYZUSDT", 99.98, 100.0)
    alerts = []

    class N:
        async def alert(self, m):
            alerts.append(m)

    class Ex:
        def busy(self, pid):
            return False
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.books, t.n, t.flags, t.ex = conn, books, N(), {}, Ex()
    await t._exit_alerts(store.get(conn, pid))
    await t._exit_alerts(store.get(conn, pid))
    win = [a for a in alerts if "EXIT WINDOW OPEN" in a]
    assert len(win) == 1 and f"arb #{pid} XYZ" in win[0] and f"/exit {pid} passive TARGET" in win[0]
    assert "Exit edge now: maker" in win[0]


async def test_exit_stops_after_repeated_bad_clips_and_records_the_run(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn, notional=400.0)                     # 4 clips of 0.99
    await ex.run_entry(pid)
    monkeypatch.setattr(config, "EXIT_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(config, "EXIT_MAX_BAD_CLIPS", 2)
    real_query, real_taker = h.query, a.taker

    async def query(sym, oid):                           # every HL fill comes as Aster's bid drops 20bp
        books.set("aster", "XYZUSDT", 99.78, 99.80)
        return await real_query(sym, oid)

    async def taker(sym, side, qty, cap, reduce_only=False):
        st = await real_taker(sym, side, qty, cap, reduce_only)
        books.set("aster", "XYZUSDT", 99.98, 100.0)
        return st
    h.query, a.taker = query, taker
    await ex.run_exit_passive(pid, -3.0, None)
    clips = [m for m in note.msgs if "exit clip" in m]
    assert len(clips) == 2 and "⏸" in clips[0] and "⛔" in clips[1] and "stopped: 2 clips" in clips[1]
    p = store.get(conn, pid)
    assert p["state"] == store.OPEN and "stopped: 2 clips" in note.msgs[-1]   # the rest stays open
    r = conn.execute("SELECT * FROM exit_runs WHERE position_id=?", (pid,)).fetchone()
    assert r["maker"] == "hl" and r["bad_clips"] == 2 and r["quoted_bps"] == pytest.approx(-2.0, abs=0.1)
    assert r["achieved_bps"] == pytest.approx(-22.0, abs=0.5)
    import trade_cmds as tc
    out = tc.cmd_entrystats(conn, [])
    assert "passive exits by maker venue" in out and out.split("passive exits")[1].count("HL") >= 1


async def test_fast_market_prompt_hold_and_resume(env, monkeypatch):
    conn, ex, a, h, books, note = env
    monkeypatch.setattr(config, "FAST_MARKET_BPS", 30)
    monkeypatch.setattr(config, "FAST_MARKET_SECONDS", 1000)
    pid = _new(conn)
    p = store.get(conn, pid)
    assert await ex._fast_check(p, True) is False
    books.set("hl", "XYZ", 100.5, 100.52)                # HL +50bp
    assert await ex._fast_check(p, True) is False        # advisory: carries on
    assert any("FAST MARKET" in m and "/yes within 30s" in m for m in note.msgs)
    assert str(pid) in store.kv_get(conn, "fast-prompts")
    n = len(note.msgs)
    await ex._fast_check(p, True)
    assert len(note.msgs) == n                           # one prompt per cooldown
    ex.hold(pid)
    assert await ex._fast_check(p, True) is True         # held: the caller pulls / doesn't place
    monkeypatch.setattr(config, "FAST_MARKET_SECONDS", 0.0)
    ex._mids[pid] = []
    assert await ex._fast_check(p, True) is False and "resuming" in note.msgs[-1]


async def test_entry_carries_a_sub_step_partial_fill_and_cleans_dust(env, monkeypatch):
    conn, ex, a, h, books, note = env
    pid = _new(conn, notional=100.0)                     # one clip of 0.99 (step 0.01)
    h.fill_per_query = 0.995                             # HL maker fills 0.98505: 0.00505 under the step
    real = h.taker

    async def exact(sym, side, qty, cap, reduce_only=False):   # HL's own (finer) step: no 2dp rounding
        st = await real(sym, side, qty, cap, reduce_only)
        return OrderState(st.order_id, st.status, qty if st.filled else 0.0, st.avg_price)
    h.taker = exact
    await ex.run_entry(pid)
    lg = store.legs(conn, pid)
    assert lg["aster"].qty == pytest.approx(-lg["hl"].qty)                  # legs match: no dust left on HL
    assert any(f["phase"] == "unwind" for f in conn.execute("SELECT phase FROM fills WHERE position_id=?", (pid,)))


async def test_executor_reports_the_live_order_while_resting(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    h.fill_per_query = 0.0
    seen = []
    real = h.query

    async def query(sym, oid):
        if len(seen) < 3:
            seen.append(dict(ex.live.get(pid) or {}))
        else:
            ex.request_cancel(pid)
        return await real(sym, oid)
    h.query = query
    ex.spawn(pid, ex.run_entry(pid))
    await ex.tasks[pid]
    live = [s for s in seen if s.get("resting")]
    assert live and live[-1]["venue"] == "hl" and live[-1]["px"] == pytest.approx(100.02) and live[-1]["qty"] > 0
    assert pid not in ex.live                            # cleared when the run ends


async def test_entry_survives_a_book_missing_for_a_pass(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    real = books.fresh
    calls = {"n": 0}

    async def flaky(venue, sym):
        calls["n"] += 1
        if venue == "hl" and calls["n"] in (4, 5):       # the maker book drops out for a pass (#15)
            return None
        return await real(venue, sym)
    books.fresh = flaky
    await ex.run_entry(pid)
    assert store.get(conn, pid)["state"] == store.OPEN and not any("crashed" in m for m in note.msgs)


async def test_an_error_mid_run_cancels_the_order_and_hedges(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    h.fill_per_query = 0.5 / 0.99                       # half a clip: 0.50 exactly (the fake rounds to 2dp)
    real, n = h.query, {"q": 0}
    cancelled = []
    real_cancel = h.cancel

    async def query(sym, oid):
        n["q"] += 1
        if n["q"] == 2:
            raise RuntimeError("boom")
        return await real(sym, oid)

    async def cancel(sym, oid):
        cancelled.append(oid)
        return await real_cancel(sym, oid)
    h.query, h.cancel = query, cancel
    await ex.run_entry(pid)
    lg = store.legs(conn, pid)
    assert cancelled and lg["aster"].qty == pytest.approx(-lg["hl"].qty)       # nothing left naked
    assert any("entry stopped by an error" in m for m in note.msgs)
    assert "stopped by an error" in (store.get(conn, pid)["note"] or note.msgs[-1])


async def test_slow_mode_funding_flip_alert_waits_for_3d_and_7d(tmp_path, monkeypatch):
    import json as _json
    import time as _time
    import trader as trmod
    now = int(_time.time() * 1000)
    row = {"key": "XYZ", "aster_now_h": 0.0, "hl_now_h": 0.0, "aster_interval_h": 8.0, "next_aster_ms": now + 5 * 3_600_000,
           "gap_now_h": -0.0005, "gap_24h_h": -0.0004, "gap_3d_h": 0.0002, "gap_7d_h": 0.0003, "carry_mode": "slow"}
    snap = tmp_path / "snap.json"
    monkeypatch.setattr(config, "FUNDING_SNAPSHOT_FILE", snap)
    monkeypatch.setattr(config, "BASIS_STATS_FILE", tmp_path / "none.json")
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="XYZ", aster_symbol="XYZUSDT", hl_coin="XYZ", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0, entry_edge_bps=5.0)
    books = FakeBooks()
    books.set("hl", "XYZ", 100.0, 100.02)
    books.set("aster", "XYZUSDT", 99.98, 100.0)
    alerts = []

    class N:
        async def alert(self, m):
            alerts.append(m)

    class Ex:
        def busy(self, pid):
            return False
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.books, t.n, t.flags, t.ex = conn, books, N(), {}, Ex()
    snap.write_text(_json.dumps({"rows": [row]}))
    await t._exit_alerts(store.get(conn, pid))
    assert not any("turned against" in a for a in alerts)            # a daily flip: slow mode holds
    row.update(gap_3d_h=-0.0002, gap_7d_h=-0.0001)
    snap.write_text(_json.dumps({"rows": [row]}))
    await t._exit_alerts(store.get(conn, pid))
    assert any("turned against" in a and "gap 3d" in a and "slow carry mode" in a for a in alerts)


async def test_exitalerts_off_mutes_the_funding_flip_alert(tmp_path, monkeypatch):
    import json as _json
    import time as _time
    import trader as trmod
    now = int(_time.time() * 1000)
    row = {"key": "XYZ", "aster_now_h": 0.0, "hl_now_h": 0.0, "aster_interval_h": 8.0, "next_aster_ms": now + 5 * 3_600_000,
           "gap_now_h": -0.0005, "gap_24h_h": -0.0004, "gap_3d_h": -0.0002, "gap_7d_h": -0.0001}
    snap = tmp_path / "snap.json"
    snap.write_text(_json.dumps({"rows": [row]}))
    monkeypatch.setattr(config, "FUNDING_SNAPSHOT_FILE", snap)
    monkeypatch.setattr(config, "BASIS_STATS_FILE", tmp_path / "none.json")
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="XYZ", aster_symbol="XYZUSDT", hl_coin="XYZ", kind="coin", direction=1,
                       maker="hl", state=store.OPEN, target_notional=300.0, entry_edge_bps=5.0)
    books = FakeBooks()
    books.set("hl", "XYZ", 100.0, 100.02)
    books.set("aster", "XYZUSDT", 99.98, 100.0)
    alerts = []

    class N:
        async def alert(self, m):
            alerts.append(m)

    class Ex:
        def busy(self, pid):
            return False
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.books, t.n, t.flags, t.ex = conn, books, N(), {}, Ex()
    store.kv_set(conn, f"no-exit-alerts-{pid}", True)
    await t._exit_alerts(store.get(conn, pid))
    assert not any("turned against" in a for a in alerts)
    store.kv_set(conn, f"no-exit-alerts-{pid}", None)
    await t._exit_alerts(store.get(conn, pid))
    assert any("turned against" in a for a in alerts)


async def test_position_flat_on_both_venues_is_marked_closed(tmp_path, monkeypatch):
    import trader as trmod
    monkeypatch.setattr(config, "FLAT_CONFIRM_SECONDS", 0)
    conn = store.connect(tmp_path / "t.db")
    pid = store.create(conn, key="AERO", aster_symbol="AEROUSDT", hl_coin="AERO", kind="coin", direction=-1,
                       maker="hl", state=store.OPEN, target_notional=300.0)
    store.record_fill(conn, pid, "aster", "entry", 0.4, 0.31, 0.0, True, None)      # dust left in the books
    store.record_fill(conn, pid, "hl", "entry", -1.0, 0.31, 0.0, True, None)
    alerts = []

    class N:
        async def alert(self, m):
            alerts.append(m)

    class Ex:
        def busy(self, pid):
            return False

    class V:
        def step(self, p):
            return 1.0
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.n, t.flags, t.ex, t.v = conn, N(), {}, Ex(), V()

    async def flat():
        return {}, {}
    t._venue_positions = flat
    await t.guard_once()
    p = store.get(conn, pid)
    assert p["state"] == store.CLOSED and "closed outside the bot" in p["note"]
    assert any("both legs are flat on the venues — marked closed" in a for a in alerts)
    assert not any("differ from the bot's" in a for a in alerts)


async def test_an_unknown_order_status_is_not_dropped(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn)
    real = h.query
    n = {"q": 0}

    async def query(sym, oid):                           # the venue answers 'unknown' twice, then the truth
        n["q"] += 1
        st = await real(sym, oid)
        if n["q"] <= 2:
            return OrderState(oid, "unknown", 0.0, 0.0)
        return st
    h.query = query
    await ex.run_entry(pid)
    lg = store.legs(conn, pid)
    assert lg["hl"].qty == pytest.approx(-lg["aster"].qty) and lg["hl"].qty != 0
    filled_on_venue = sum(o["filled"] for o in h.orders.values())
    assert abs(lg["hl"].qty) == pytest.approx(filled_on_venue)       # every venue fill booked


async def test_a_fill_the_bot_never_booked_is_closed_after_the_run(env):
    conn, ex, a, h, books, note = env
    pid = _new(conn, notional=100.0)
    stray = {"hl": 0.0}
    closes = []

    def venue(v):
        async def positions():
            q = sum(store.legs(conn, x["id"])[v].qty for x in store.active(conn)) + stray[v if v == "hl" else "x"] \
                if v == "hl" else sum(store.legs(conn, x["id"])[v].qty for x in store.active(conn))
            key, f = ("XYZ", "szi") if v == "hl" else ("XYZUSDT", "positionAmt")
            return {key: {f: str(q)}} if q else {}
        return positions
    stray["x"] = 0.0
    a.positions, h.positions = venue("aster"), venue("hl")
    real_q = h.query

    async def query(sym, oid):                           # a lost order fills 0.5 on HL during the run
        stray["hl"] = -0.5
        return await real_q(sym, oid)
    h.query = query
    real_t = h.taker

    async def taker(sym, side, qty, cap, reduce_only=False):
        st = await real_t(sym, side, qty, cap, reduce_only)
        if reduce_only and side == "BUY" and qty == pytest.approx(0.5):
            closes.append(qty)
            stray["hl"] = 0.0
        return st
    h.taker = taker
    await ex.run_entry(pid)
    assert closes == [pytest.approx(0.5)]
    assert any("held -0.5 the bot never booked" in m and "closed it (BUY 0.5)" in m for m in note.msgs)


def test_naked_unmanaged_legs_are_flagged(tmp_path, monkeypatch):
    import json as _json
    import trader as trmod
    snap = tmp_path / "s.json"
    snap.write_text(_json.dumps({"rows": [{"key": "kLUNC", "aster_symbol": "1000LUNCUSDT"},
                                          {"key": "XYZ", "aster_symbol": "XYZUSDT"}]}))
    monkeypatch.setattr(config, "FUNDING_SNAPSHOT_FILE", snap)
    ap = {"XYZUSDT": {"positionAmt": "-10"}}
    hp = {"kLUNC": {"szi": "2000"}, "XYZ": {"szi": "10"}}
    msgs = trmod.Trader._naked_legs(ap, hp, {}, {})
    assert len(msgs) == 1 and msgs[0].startswith("🚨 NAKED: HL kLUNC +2000 has no matching Aster leg")
    assert trmod.Trader._naked_legs({}, {"kLUNC": {"szi": "2000"}}, {}, {"kLUNC": 2000}) == []   # managed
