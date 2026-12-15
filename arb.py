"""Perp-perp arb executor: maker entry hedged fill-by-fill, aggressive and passive exits.

Entry (the old perp-spot design, both legs perps now):
  1. Rest a post-only order on the MAKER venue joined to its touch (BUY at the bid / SELL at the ask), but
     only while the basis edge against the other venue's touch clears the floor, and only as much as the
     other venue's book can hedge at the floor, capped at ENTRY_MAX_CLIP_USD.
  2. Re-price (cancel/replace, rate-limited) when the touch moves, the edge drops below the floor, or the
     hedgeable size drifts.
  3. Every fill is hedged at once with an IOC on the TAKER venue, capped at the price that keeps the pair's
     edge >= floor - ENTRY_HEDGE_SLIP_BPS. Whatever the cap can't hedge is unwound on the maker venue (IOC,
     reduce-only) — and if none of a clip could be hedged, the entry stops (the basis collapsed).
Exit:
  now      IOC both legs together (reduce-only), a few rounds until flat.
  passive  mirror of entry with reduce-only orders; the gate is the exit edge >= target (if given); hedges
           always go through (widening to MAX_HEDGE_SLIP_BPS) — an exit never re-opens a leg.
Ambiguous orders (timeouts) stop the run and alert: nothing is retried blindly.
"""
from __future__ import annotations

import asyncio
import logging
import time

import arbmath as am
import config
import store
from feeds import Books
from trading import AmbiguousOrder, AsterTrader, HLTrader, OrderState, TradeError

log = logging.getLogger(__name__)


class Venues:
    def __init__(self, aster: AsterTrader, hl: HLTrader, books: Books):
        self.aster, self.hl, self.books = aster, hl, books

    def t(self, venue: str):
        return self.aster if venue == "aster" else self.hl

    @staticmethod
    def sym(p, venue: str) -> str:
        return p["aster_symbol"] if venue == "aster" else p["hl_coin"]

    def step(self, p) -> float:
        return am.common_step(self.aster.specs[p["aster_symbol"]].step, self.hl.specs[p["hl_coin"]].step)

    def min_notional(self, p) -> float:
        return max(self.aster.specs[p["aster_symbol"]].min_notional, 10.0)

    async def book(self, p, venue: str):
        return await self.books.fresh(venue, self.sym(p, venue))


class Executor:
    def __init__(self, conn, v: Venues, notifier):
        self.conn, self.v, self.n = conn, v, notifier
        self.tasks: dict[int, asyncio.Task] = {}
        self.cancel_req: set[int] = set()
        self.hold_until: dict[int, float] = {}          # fast-market hold confirmed with /yes (monotonic)
        self.live: dict[int, dict] = {}                 # what each working run is doing NOW (heartbeat → /orders)
        self._mids: dict[int, list[tuple[float, float]]] = {}
        self._prompted: dict[int, float] = {}

    async def _venue_excess(self, p) -> dict[str, float] | None:
        """Venue position minus what the bot holds on its books, per leg, for this pair's symbols (all active
        positions on them). None if the venues can't be read (or a test double has no positions())."""
        try:
            ap = await self.v.aster.positions()
            hp = await self.v.hl.positions()
        except Exception:
            return None
        out = {}
        for venue, rows, sym, field in (("aster", ap, p["aster_symbol"], "positionAmt"), ("hl", hp, p["hl_coin"], "szi")):
            vq = float((rows.get(sym) or {}).get(field) or 0)
            bq = sum(store.legs(self.conn, q["id"])[venue].qty for q in store.active(self.conn)
                     if (q["aster_symbol"] if venue == "aster" else q["hl_coin"]) == sym)
            out[venue] = vq - bq
        return out

    async def _reconcile_run(self, p, before: dict[str, float] | None, what: str) -> None:
        """After an entry/exit run: anything that filled on a venue during the run without the bot booking it
        (an order it lost track of — kLUNC: HL +2000 left naked, no alert) is closed at once and reported. Only
        the change DURING the run counts, so a position opened by hand on the same coin is never touched."""
        if before is None:
            return
        after = await self._venue_excess(p)
        if after is None:
            return
        step = self.v.step(p)
        for venue in ("aster", "hl"):
            stray = after[venue] - before[venue]
            if abs(stray) < step * 0.999:
                continue
            side = "SELL" if stray > 0 else "BUY"
            sym = Venues.sym(p, venue)
            b = await self.v.book(p, venue)
            got = 0.0
            if b and b.bid:
                cap = am.slip_px(b.touch(side), side, config.UNWIND_SLIP_BPS * 3)
                try:
                    st = await self.v.t(venue).taker(sym, side, abs(stray), cap, reduce_only=True)
                    got = st.filled
                except (TradeError, AmbiguousOrder) as e:
                    log.warning("reconcile close %s %s: %s", venue, sym, e)
            left = abs(stray) - got
            await self.say(f"🚨 arb #{p['id']} {p['key']}: after the {what}, {venue} held {stray:+g} the bot never "
                           f"booked (an order it lost track of filled) — "
                           + (f"closed it ({side} {got:g})." if left < step * 0.999 else
                              f"tried to close it, {left:g} still open: CLOSE IT BY HAND on {venue} ({sym})."))

    async def _salvage(self, p, m: str, m_sym: str, order, absorb, hedge) -> None:
        """After an unexpected error in a run: cancel its resting maker order and hedge what filled (best
        effort, each step on its own — one failing must not skip the other)."""
        if order is not None:
            try:
                absorb(await self.v.t(m).cancel(m_sym, order.order_id))
            except Exception:
                log.exception("salvage cancel #%s", p["id"])
        for _ in range(3):
            try:
                await hedge(force=True)
                break
            except Exception:
                log.exception("salvage hedge #%s", p["id"])
                await asyncio.sleep(2)

    def _set_live(self, pid: int, phase: str, venue: str, side: str, order, px: float, qty: float, placed_ms: int,
                  edge: float | None, need: float | None, why: str) -> None:
        """The run's state as of this pass, for /orders: the order actually resting on the venue (or why
        none is), so 'resting' there is the trader's word, not a guess from the engine's prices."""
        self.live[pid] = {"phase": phase, "venue": venue, "side": side, "resting": order is not None,
                          "px": px if order is not None else None, "qty": qty if order is not None else None,
                          "since_ms": placed_ms if order is not None else None,
                          "edge": edge, "need": need, "why": why, "ts_ms": store.now_ms()}

    # ── fast market (advisory) ──
    def hold(self, pid: int) -> None:
        self.hold_until[pid] = time.monotonic() + config.FAST_HOLD_MAX_SECONDS

    async def _fast_check(self, p, resting: bool) -> bool:
        """Track HL's mid for a working run; alert (once per cooldown) when it moves more than FAST_MARKET_BPS
        within FAST_MARKET_SECONDS while a maker order rests, offering /yes to hold. Returns True while a
        confirmed hold is on (the caller pulls / doesn't place); releases it once HL has calmed."""
        pid = p["id"]
        hb = await self.v.book(p, "hl")
        now = time.monotonic()
        if hb and hb.bid and hb.ask:
            h = self._mids.setdefault(pid, [])
            h.append((now, (hb.bid + hb.ask) / 2))
            h[:] = [x for x in h if now - x[0] <= config.FAST_MARKET_SECONDS]
        mids = [m for _, m in self._mids.get(pid, [])]
        move = (max(mids) / min(mids) - 1) * 1e4 if len(mids) > 1 and min(mids) > 0 else 0.0
        held = now < self.hold_until.get(pid, 0)
        if held:
            started = self.hold_until[pid] - config.FAST_HOLD_MAX_SECONDS
            if move < config.FAST_MARKET_BPS / 2 and now - started >= config.FAST_MARKET_SECONDS:
                self.hold_until.pop(pid, None)
                await self.say(f"▶️ arb #{pid} {p['key']}: HL has calmed ({move:.0f}bp over "
                               f"{config.FAST_MARKET_SECONDS:g}s): resuming the maker orders")
                return False
            return True
        if pid in self.hold_until:                       # expired at the max
            self.hold_until.pop(pid, None)
            await self.say(f"▶️ arb #{pid} {p['key']}: fast-market hold ended after "
                           f"{config.FAST_HOLD_MAX_SECONDS / 60:g} min: resuming")
        if (resting and move >= config.FAST_MARKET_BPS
                and now - self._prompted.get(pid, -1e9) >= config.FAST_PROMPT_COOLDOWN_SECONDS):
            self._prompted[pid] = now
            prompts = store.kv_get(self.conn, "fast-prompts", {}) or {}
            prompts[str(pid)] = store.now_ms()
            store.kv_set(self.conn, "fast-prompts", prompts)
            await self.say(f"⚡ arb #{pid} {p['key']}: FAST MARKET — HL moved {move:.0f}bp in the last "
                           f"{config.FAST_MARKET_SECONDS:g}s. A resting maker order now mostly fills when it is "
                           f"being picked off. Reply /yes within {config.FAST_CONFIRM_SECONDS:g}s to pull it and "
                           f"hold until HL calms (max {config.FAST_HOLD_MAX_SECONDS / 60:g} min); otherwise it "
                           f"carries on.")
        return False

    # ── task plumbing ──
    def busy(self, pid: int) -> bool:
        t = self.tasks.get(pid)
        return bool(t and not t.done())

    def spawn(self, pid: int, coro) -> None:
        t = asyncio.create_task(coro)
        self.tasks[pid] = t
        t.add_done_callback(lambda tt, pid=pid: self._done(pid, tt))

    def _done(self, pid: int, t: asyncio.Task) -> None:
        self.cancel_req.discard(pid)
        self.live.pop(pid, None)
        if not t.cancelled() and t.exception():
            log.error("position %s task crashed", pid, exc_info=t.exception())
            store.journal(self.conn, f"position {pid}: task crashed: {t.exception()!r}", "ERROR")
            asyncio.create_task(self.n.alert(f"🚨 arb #{pid}: trader task crashed ({t.exception()!r}). "
                                             f"Check /pos and /orders; working orders may need cancelling."))

    def request_cancel(self, pid: int) -> bool:
        if not self.busy(pid):
            return False
        self.cancel_req.add(pid)
        return True

    async def say(self, msg: str) -> None:
        log.info(msg)
        await self.n.alert(msg)

    def _fill(self, p, venue: str, phase: str, side: str, qty: float, price: float, maker: bool, oid) -> None:
        if qty <= 0:
            return
        fee = qty * price * am.fee_rate(venue, maker, p["kind"])
        store.record_fill(self.conn, p["id"], venue, phase, qty if side == "BUY" else -qty, price, fee, maker, oid)

    async def _clip_say(self, msg: str) -> None:
        if config.CLIP_ALERTS:
            await self.say(msg)

    @staticmethod
    def _sides(d: int, phase: str) -> str:
        """What a hedged clip did on each venue, e.g. 'sold Aster / bought HL'."""
        short_aster = (d > 0) == (phase == "enter")
        return "sold Aster / bought HL" if short_aster else "bought Aster / sold HL"

    # ── entry ──
    async def run_entry(self, pid: int, add_notional: float | None = None) -> None:
        """Enter a new position, or (add_notional) scale up an OPEN one: same maker/hedge loop, sized to the
        addition, fills folded into the same position. The guard leaves it alone while it is ENTERING."""
        p = store.get(self.conn, pid)
        adding = add_notional is not None
        start_fill = (self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM fills WHERE position_id=?",
                                        (pid,)).fetchone()[0] if adding else None)
        d, m = p["direction"], p["maker"]
        t = am.other(m)
        m_side, t_side = am.side(m, d, "enter"), am.side(t, d, "enter")
        m_sym, t_sym = Venues.sym(p, m), Venues.sym(p, t)
        step, min_usd = self.v.step(p), self.v.min_notional(p)
        floor = p["min_edge_bps"] if p["min_edge_bps"] is not None else config.ENTRY_DEFAULT_MIN_EDGE_BPS
        store.update(self.conn, pid, state=store.ENTERING)
        venue_before = await self._venue_excess(p)
        await self.v.books.watch(p["aster_symbol"], p["hl_coin"])
        if not adding:                                  # an add keeps the position's margin mode and leverage
            await self._set_margin(p)
        cap_check = getattr(self.v.hl, "at_oi_cap", None)
        if cap_check:
            try:
                capped = await cap_check()
            except Exception as e:                     # noqa: BLE001 - a hedge reject still aborts safely
                capped = set()
                log.warning("OI-cap check failed: %s", e)
            if p["hl_coin"] in capped:
                note = "HL open interest is at its cap (HL refuses new positions)"
                if adding:
                    store.update(self.conn, pid, state=store.OPEN)
                    await self.say(f"⛔ arb #{pid} {p['key']}: {note}. Add cancelled, position unchanged.")
                    return
                store.update(self.conn, pid, state=store.CANCELLED, note=note)
                await self.say(f"⛔ arb #{pid} {p['key']}: {note}. Entry cancelled, nothing traded.")
                return
        mb = await self.v.book(p, m)
        if not mb or not mb.bid or not mb.ask:
            if adding:
                store.update(self.conn, pid, state=store.OPEN)
                await self.say(f"arb #{pid} {p['key']}: no {m} book, add cancelled (position unchanged)")
                return
            store.update(self.conn, pid, state=store.CANCELLED, note="no book")
            await self.say(f"arb #{pid} {p['key']}: no {m} book, entry cancelled")
            return
        remaining = am.floor_qty((add_notional if adding else p["target_notional"]) / ((mb.bid + mb.ask) / 2), step)
        ref_bid = mb.bid
        deadline = time.monotonic() + (p["timeout_min"] or config.ENTRY_TIMEOUT_MINUTES) * 60
        target_qty = remaining
        order: OrderState | None = None
        order_px = order_qty = seen = 0.0
        placed_ms = 0
        last_reprice = 0.0
        unhedged = 0.0
        maker_px = 0.0                         # price of the maker fills awaiting a hedge
        aborted, why = False, ""
        mt = self.v.t(m)
        # This run's HEDGED pairs, priced clip by clip (maker fill vs its own hedge), and the clips it had to
        # unwind. The entry edge comes from these: the legs' averages also carry unwound clips' prices
        # (a reduction leaves an average unchanged), which can show a negative edge though every hedged pair
        # cleared the cap (INIT #8: -3.1bp reported).
        run = {"q": 0.0, "a_val": 0.0, "h_val": 0.0, "unwound": 0.0, "unwind_cost": 0.0,
               # quoted = the edge the resting order showed against the other venue's touch when placed,
               # weighted by what filled: what the route PROMISED, vs the hedged pairs' ACHIEVED edge.
               "quoted_val": 0.0, "maker_q": 0.0, "started": time.time(), "floor": floor}
        order_quote = 0.0

        def absorb(st: OrderState) -> None:
            nonlocal seen, remaining, unhedged, maker_px
            delta = round(st.filled - seen, 12)
            if delta <= 0:
                return
            seen = st.filled
            px = st.avg_price or order_px
            remaining = max(0.0, round(remaining - delta, 12))
            maker_px = (maker_px * unhedged + px * delta) / (unhedged + delta)
            unhedged = round(unhedged + delta, 12)
            run["quoted_val"] += delta * order_quote
            run["maker_q"] += delta
            self._fill(p, m, "entry", m_side, delta, px, True, st.order_id)

        async def hedge(force: bool = False) -> None:
            nonlocal unhedged, aborted, why, remaining
            if unhedged < step:
                return
            tb = await self.v.book(p, t)
            touch = tb.touch(t_side) if tb else 0.0
            if not force and touch and unhedged * touch < config.MIN_HEDGE_NOTIONAL_USD:
                return
            q = am.floor_qty(unhedged, step)
            cap = am.hedge_cap(m, maker_px, d, "enter", floor - config.ENTRY_HEDGE_SLIP_BPS)
            if touch:
                cap = am.clamp_cap(cap, touch, t_side, config.MAX_HEDGE_SLIP_BPS)
            try:
                st = await self.v.t(t).taker(t_sym, t_side, q, cap)
            except AmbiguousOrder as e:
                unhedged, aborted, why = 0.0, True, f"hedge order ambiguous ({e})"
                await self.say(f"🚨 arb #{pid} {p['key']}: {t} hedge AMBIGUOUS ({e}). {m} leg filled, {t} fill "
                               f"unknown: NOT unwinding or retrying. Check /pos and fix by hand.")
                return
            except TradeError as e:
                st = OrderState("", "rejected", 0.0, 0.0)
                log.warning("hedge rejected: %s", e)
                aborted, why = True, f"{t} rejected the hedge ({e})"
            hedged = min(st.filled, q)
            hedge_px = st.avg_price or cap
            self._fill(p, t, "entry", t_side, hedged, hedge_px, False, st.order_id)
            if hedged > 0:
                a_px, h_px = (maker_px, hedge_px) if m == "aster" else (hedge_px, maker_px)
                run["q"] += hedged
                run["a_val"] += hedged * a_px
                run["h_val"] += hedged * h_px
                clip_edge = am.edge_bps(a_px, h_px, d, "enter")
                run_edge = am.edge_bps(run["a_val"] / run["q"], run["h_val"] / run["q"], d, "enter")
                await self._clip_say(
                    f"🧩 #{pid} {p['key']} entry clip: {hedged:g} (~${hedged * a_px:,.0f}) {self._sides(d, 'enter')} "
                    f"@ Aster {a_px:g} / HL {h_px:g} → entry edge {clip_edge:+.1f}bp locked "
                    f"(floor {floor:+.1f}) · this run {run['q']:g} @ {run_edge:+.1f}bp · "
                    f"{remaining:g} to go")
            naked = am.floor_qty(unhedged - hedged, step)
            # A sub-step remainder (a partial maker fill finer than the other venue's step: UMA #12 HL +238.2
            # hedged 238) is carried into the next clip, not dropped; what's left at the end is cleaned up.
            unhedged = max(0.0, round(unhedged - hedged - naked, 12))
            if naked >= step:
                if hedged <= 0 and not aborted:
                    aborted, why = True, "the basis moved past the floor at hedge time"
                reason = why if st.status == "rejected" else "within the floor"
                await self.say(f"⚠️ arb #{pid} {p['key']}: hedged {hedged:g} of {q:g} on {t} ({reason}); "
                               f"unwinding {naked:g} on {m}")
                undone, cost = await self._unwind(p, m, m_side, naked, maker_px)
                run["unwound"] += undone
                run["unwind_cost"] += cost
                # Only hedged coins count towards the target: give the unwound ones back (INIT #8 stopped
                # at ~$327 of a $500 entry). Too much unwinding means the maker side is being picked off.
                remaining = round(remaining + undone, 12)
                if not aborted and run["unwound"] >= target_qty * config.ENTRY_MAX_UNWIND_MULT:
                    aborted = True
                    why = (f"unwound {run['unwound']:g} (≥ {config.ENTRY_MAX_UNWIND_MULT:g}x the target): "
                           f"{m} fills keep arriving as the basis moves away")

        try:
            while True:
                # Done once what's left can't make an order the venue accepts: a remainder between half the
                # minimum and the minimum (likelier now that unwound coins are given back) would otherwise
                # wait out the timeout with nothing to place.
                # (the last good bid: a book that went missing for a pass is None here — #15 crashed on it)
                done = remaining < step or remaining * (ref_bid or 1) < min_usd
                if pid in self.cancel_req or time.monotonic() > deadline or done or aborted:
                    if order is not None:
                        absorb(await mt.cancel(m_sym, order.order_id))
                        order = None
                    await hedge(force=True)
                    if not why:
                        why = ("cancelled" if pid in self.cancel_req else "timed out" if not done else "filled")
                    break
                mb, tb = await self.v.book(p, m), await self.v.book(p, t)
                if not mb or not tb or not mb.bid or not tb.bid:
                    await asyncio.sleep(config.POLL_SECONDS)
                    continue
                ref_bid = mb.bid
                px = mb.join(m_side)
                ref = tb.touch(t_side)
                a_px, h_px = (px, ref) if m == "aster" else (ref, px)
                edge_now = am.edge_bps(a_px, h_px, d, "enter")
                held = await self._fast_check(p, order is not None)
                edge_ok = edge_now >= floor + config.ENTRY_KEEP_BUFFER_BPS and not held
                depth = tb.depth_within(t_side, am.hedge_cap(m, px, d, "enter", floor))
                size = am.floor_qty(min(remaining, config.ENTRY_MAX_CLIP_USD / px, depth), step)
                size_ok = size >= step and size * px >= min_usd
                if order is None:
                    if edge_ok and size_ok:
                        try:
                            order = await mt.maker(m_sym, m_side, size, px)
                            order_px, order_qty, seen = px, size, 0.0
                            placed_ms = store.now_ms()
                            order_quote = edge_now
                            last_reprice = time.monotonic()
                            if order.filled:
                                absorb(order)
                                order = None if order.status != "open" else order
                        except AmbiguousOrder as e:
                            aborted, why = True, f"maker order ambiguous ({e})"
                            await self.say(f"🚨 arb #{pid} {p['key']}: {m} maker order AMBIGUOUS ({e}); stopping "
                                           f"the entry. Check {m} open orders.")
                        except TradeError as e:
                            log.info("maker rejected (will retry): %s", e)
                else:
                    st = await mt.query(m_sym, order.order_id)
                    absorb(st)
                    if st.status in ("filled", "cancelled", "rejected"):
                        order = None
                    elif not st.is_open:
                        pass                            # 'unknown' (venue lag): keep tracking it, never drop it
                    else:
                        open_qty = order_qty - seen
                        # The edge of the order AS IT RESTS (its price, not the touch it would rejoin at)
                        # against the other venue's touch now: under floor + buffer → pull it immediately.
                        oa, oh = (order_px, ref) if m == "aster" else (ref, order_px)
                        stale = am.edge_bps(oa, oh, d, "enter") < floor + config.ENTRY_KEEP_BUFFER_BPS or held
                        if stale or ((px != order_px or not edge_ok or abs(min(size, remaining) - open_qty) >= step)
                                     and time.monotonic() - last_reprice >= config.REPRICE_MIN_SECONDS):
                            absorb(await mt.cancel(m_sym, order.order_id))
                            order = None
                need = floor + config.ENTRY_KEEP_BUFFER_BPS
                self._set_live(pid, "entry", m, m_side, order, order_px, order_qty - seen, placed_ms, edge_now, need,
                               "resting" if order is not None else
                               "held (fast market, /yes)" if held else
                               f"edge {edge_now:+.1f} under {need:+.1f}" if edge_now < need else
                               "size under the venue minimum / no depth to hedge into" if not size_ok else
                               "placing")
                await hedge()
                await asyncio.sleep(config.ENTRY_RESTING_POLL_SECONDS if order is not None else config.POLL_SECONDS)
        except asyncio.CancelledError:
            raise                                       # shutdown: recovery cancels resting orders on restart
        except Exception as e:                          # a bug must not leave an order resting or a fill naked
            log.exception("entry #%s failed", pid)
            why = f"stopped by an error ({e!r})"
            await self._salvage(p, m, m_sym, order, absorb, hedge)
            await self.say(f"🚨 arb #{pid} {p['key']}: entry stopped by an error ({e!r}); resting order cancelled "
                           f"and fills hedged. /recon to check.")
        if unhedged > 1e-9:                             # dust under the step: close it on the maker venue
            got, _ = await self._close_leg_px(p, m, unhedged, config.UNWIND_SLIP_BPS, phase="unwind")
            if got + 1e-9 < unhedged:
                await self.say(f"⚠️ arb #{pid} {p['key']}: {unhedged - got:g} left over on {m} (under the "
                               f"{step:g} step) couldn't be closed — /recon, close it by hand")
        await self._reconcile_run(p, venue_before, "entry")
        self._record_run(p, run, why)
        await self._finish_entry(pid, why, start_fill, run)

    async def _set_margin(self, p) -> None:
        """Margin mode and leverage on both legs before a NEW entry. Isolated (ENTRY_MARGIN_MODE) gets a
        leverage even when /enter gave none (ENTRY_DEFAULT_LEVERAGE), and it is recorded on the position.
        A refusal is reported and the entry goes ahead at the venue's current setting."""
        isolated = config.ENTRY_MARGIN_MODE == "isolated"
        lev = int(p["leverage"]) if p["leverage"] else (config.ENTRY_DEFAULT_LEVERAGE if isolated else None)
        problems = []
        if isolated:
            try:
                await self.v.aster.set_margin_type(p["aster_symbol"], True)
            except TradeError as e:
                if "4168" in str(e):
                    problems.append("Aster isolated: the sub-account is in Multi-Assets mode, which only allows "
                                    "cross — /assetmode single to switch it")
                else:
                    problems.append(f"Aster isolated: {e}")
        if lev:
            try:
                await self.v.aster.set_leverage(p["aster_symbol"], lev)
            except TradeError as e:
                problems.append(f"Aster {lev}x: {e}")
            try:                                        # HL sets mode and leverage in one call
                await self.v.hl.set_leverage(p["hl_coin"], lev, cross=not isolated)
            except TradeError as e:
                problems.append(f"HL {'isolated ' if isolated else ''}{lev}x: {e}")
            store.update(self.conn, p["id"], leverage=lev)
        mode = "isolated" if isolated else "cross"
        if problems:
            await self.say(f"⚠️ arb #{p['id']} {p['key']}: margin not fully set ({'; '.join(problems)}); "
                           f"entering at the venue's current setting for that leg")
        else:
            store.journal(self.conn, f"#{p['id']} margin {mode}" + (f" {lev}x" if lev else ""))

    async def _unwind(self, p, venue: str, opened_side: str, qty: float,
                      opened_px: float = 0.0) -> tuple[float, float]:
        """Buy/sell back `qty` opened at `opened_px`. Returns (qty undone, cost in $: price lost on the round
        trip plus the taker fee; the maker fee is already in the opening fill)."""
        close_side = "SELL" if opened_side == "BUY" else "BUY"
        b = await self.v.book(p, venue)
        cap = am.slip_px(b.touch(close_side), close_side, config.UNWIND_SLIP_BPS) if b else 0
        try:
            st = await self.v.t(venue).taker(Venues.sym(p, venue), close_side, qty, cap, reduce_only=True)
            px = st.avg_price or cap
            self._fill(p, venue, "unwind", close_side, st.filled, px, False, st.order_id)
            if st.filled < qty * 0.999:
                await self.say(f"🚨 arb #{p['id']} {p['key']}: unwind on {venue} filled {st.filled:g} of {qty:g}: "
                               f"{qty - st.filled:g} is NAKED. Close it by hand or /exit {p['id']} now.")
            lost = ((px - opened_px) if opened_side == "SELL" else (opened_px - px)) * st.filled if opened_px else 0.0
            return st.filled, lost + st.filled * px * am.fee_rate(venue, False, p["kind"])
        except TradeError as e:
            await self.say(f"🚨 arb #{p['id']} {p['key']}: unwind on {venue} FAILED ({e}): {qty:g} is NAKED. "
                           f"Close it by hand or /exit {p['id']} now.")
            return 0.0, 0.0

    def _run_legs(self, pid: int, after_fill_id: int) -> dict[str, store.Leg]:
        """Legs built from this run's fills only (an add), for its own fill prices and edge."""
        out = {"aster": store.Leg(), "hl": store.Leg()}
        for f in self.conn.execute("SELECT venue, phase, qty, price, fee FROM fills WHERE position_id=? AND id>? "
                                   "ORDER BY id", (pid, after_fill_id)):
            out[f["venue"]].apply(f["qty"], f["price"], f["fee"], lifo=f["phase"] == "unwind")
        return out

    def _record_run(self, p, run: dict, why: str) -> None:
        """One row per entry/add run for /entrystats: quoted vs achieved edge, unwinds, time — by maker
        venue, so whether resting on the thinner book's wider spread survives being picked off can be read
        from real entries instead of argued."""
        edge, q, a_px, h_px = self._run_summary(run, p["direction"])
        quoted = run["quoted_val"] / run["maker_q"] if run["maker_q"] else None
        notional = q * a_px if q else 0.0
        self.conn.execute(
            "INSERT INTO entry_runs (position_id, key, maker, direction, floor_bps, quoted_bps, achieved_bps,"
            " hedged_qty, hedged_usd, unwound_qty, unwind_cost_usd, seconds, reason, ts)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["id"], p["key"], p["maker"], p["direction"], run["floor"], quoted, edge, q, notional,
             run["unwound"], run["unwind_cost"], time.time() - run["started"], why, store.now_ms()))

    @staticmethod
    def _run_summary(run: dict | None, d: int) -> tuple[float | None, float, float, float]:
        """(edge of this run's hedged pairs, hedged qty, Aster VWAP, HL VWAP) — edge None if nothing hedged."""
        if not run or run["q"] <= 0:
            return None, 0.0, 0.0, 0.0
        a, h = run["a_val"] / run["q"], run["h_val"] / run["q"]
        return am.edge_bps(a, h, d, "enter"), run["q"], a, h

    @staticmethod
    def _unwind_note(run: dict | None) -> str:
        if not run or run["unwound"] <= 0:
            return ""
        return f"; unwound {run['unwound']:g} (cost ${run['unwind_cost']:.2f})"

    async def _finish_entry(self, pid: int, why: str, add_after_fill: int | None = None,
                            run: dict | None = None) -> None:
        p = store.get(self.conn, pid)
        lg = store.legs(self.conn, pid)
        a, h = lg["aster"], lg["hl"]
        run_edge, run_q, run_a, run_h = self._run_summary(run, p["direction"])
        if add_after_fill is not None:
            # An add: the position stays OPEN whatever this run did. Report the add's own hedged pairs and
            # the blended entry edge, weighted by what each part hedged.
            legs_run = self._run_legs(pid, add_after_fill)
            ra, rh = legs_run["aster"], legs_run["hl"]
            prev_q = max(0.0, abs(a.qty) - run_q)
            prev_edge = p["entry_edge_bps"]
            if run_edge is None:
                blended = prev_edge
            elif prev_edge is None or prev_q <= 0:
                blended = run_edge
            else:
                blended = (prev_edge * prev_q + run_edge * run_q) / (prev_q + run_q)
            store.update(self.conn, pid, state=store.OPEN, entry_edge_bps=blended,
                         target_notional=abs(a.qty) * a.avg if a.qty else p["target_notional"])
            gap = "" if abs(abs(a.qty) - abs(h.qty)) < self.v.step(p) else \
                f"\n⚠️ legs differ: Aster {a.qty:+g} vs HL {h.qty:+g}"
            if run_edge is not None:
                await self.say(f"➕ arb #{pid} {p['key']} add done ({why}): +{run_q:g} hedged @ Aster {run_a:g} / "
                               f"HL {run_h:g}, this add's edge {run_edge:+.1f}bp; position now {abs(a.qty):g} "
                               f"(~${abs(a.qty) * a.avg:,.0f} a leg), blended entry edge {blended:+.1f}bp, "
                               f"add fees ${ra.fees + rh.fees:.2f}{self._unwind_note(run)}{gap}")
            else:
                await self.say(f"arb #{pid} {p['key']}: add ended with nothing added ({why})"
                               f"{self._unwind_note(run)}; position unchanged at {abs(a.qty):g}{gap}")
            return
        if a.qty and h.qty:
            # Edge of the pairs actually hedged (falls back to the legs if no run record, e.g. old callers).
            edge = run_edge if run_edge is not None else am.edge_bps(a.avg, h.avg, p["direction"], "enter")
            px_a, px_h = (run_a, run_h) if run_edge is not None else (a.avg, h.avg)
            store.update(self.conn, pid, state=store.OPEN, entry_edge_bps=edge, opened_ms=p["opened_ms"] or store.now_ms(),
                         target_notional=abs(a.qty) * a.avg)
            gap = "" if abs(abs(a.qty) - abs(h.qty)) < self.v.step(p) else \
                f"\n⚠️ legs differ: Aster {a.qty:+g} vs HL {h.qty:+g}"
            # The two should agree; a difference means a fill was booked at a price other than the one the
            # hedge was sized against — worth seeing (INIT #8 reported -3.1bp against a +5bp hedge cap).
            legs_edge = am.edge_bps(a.avg, h.avg, p["direction"], "enter")
            check = (f"\n⚠️ the legs' averages say {legs_edge:+.1f}bp: /fills {pid}"
                     if run_edge is not None and abs(legs_edge - run_edge) > 1.0 else "")
            await self.say(f"✅ arb #{pid} {p['key']} OPEN ({why}): {abs(a.qty):g} (~${abs(a.qty) * a.avg:,.0f} a leg) "
                           f"@ Aster {px_a:g} / HL {px_h:g}, entry edge {edge:+.1f}bp (hedged pairs), fees "
                           f"${a.fees + h.fees:.2f}{self._unwind_note(run)}{gap}{check}")
        elif a.fees or h.fees:
            realized = a.realized + h.realized - a.fees - h.fees
            store.update(self.conn, pid, state=store.CANCELLED, realized_usd=realized, closed_ms=store.now_ms(),
                         note=why)
            await self.say(f"arb #{pid} {p['key']}: entry ended flat ({why}); unwind cost ${realized:+.2f}")
        else:
            store.update(self.conn, pid, state=store.CANCELLED, closed_ms=store.now_ms(), note=why)
            await self.say(f"arb #{pid} {p['key']}: entry ended with no fills ({why})")

    # ── exits ──
    async def run_exit_now(self, pid: int, qty: float | None) -> None:
        p = store.get(self.conn, pid)
        store.update(self.conn, pid, state=store.EXITING, exit_mode="now")
        await self.v.books.watch(p["aster_symbol"], p["hl_coin"])
        step = self.v.step(p)
        lg = store.legs(self.conn, pid)
        amount = min(abs(lg["aster"].qty), abs(lg["hl"].qty))
        amount = am.floor_qty(min(qty, amount) if qty else amount, step)
        start = {v: lg[v].qty for v in ("aster", "hl")}
        for _ in range(5):
            lg = store.legs(self.conn, pid)
            venues = []
            for venue in ("aster", "hl"):
                left = am.floor_qty(amount - abs(start[venue] - lg[venue].qty), step)
                if left >= step and lg[venue].qty:
                    venues.append((venue, left))
            if not venues:
                break
            res = dict(zip([v for v, _ in venues],
                           await asyncio.gather(*(self._close_leg_px(p, v, q) for v, q in venues))))
            if len(res) == 2 and res["aster"][0] > 0 and res["hl"][0] > 0:
                await self._exit_clip_say(p, min(res["aster"][0], res["hl"][0]), res["aster"][1], res["hl"][1],
                                          "taker both")
            else:
                for v, (q, px) in res.items():
                    if q > 0:
                        await self._clip_say(f"🧩 #{pid} {p['key']} exit: closed {q:g} on {v} @ {px:g} "
                                             f"(other leg not in this round)")
            await asyncio.sleep(1)
        await self._finish_exit(pid, "exit now")

    async def _close_leg(self, p, venue: str, qty: float, slip: float | None = None) -> float:
        return (await self._close_leg_px(p, venue, qty, slip))[0]

    async def _close_leg_px(self, p, venue: str, qty: float, slip: float | None = None,
                            phase: str = "exit") -> tuple[float, float]:
        """Taker reduce-only close of `qty` on one leg: (qty filled, avg price)."""
        lg = store.legs(self.conn, p["id"])[venue]
        side = "SELL" if lg.qty > 0 else "BUY"
        b = await self.v.book(p, venue)
        if not b or not b.bid:
            return 0.0, 0.0
        cap = am.slip_px(b.touch(side), side, slip if slip is not None else config.EXIT_SLIP_BPS)
        try:
            st = await self.v.t(venue).taker(Venues.sym(p, venue), side, qty, cap, reduce_only=True)
        except AmbiguousOrder as e:
            await self.say(f"🚨 arb #{p['id']} {p['key']}: {venue} close AMBIGUOUS ({e}); check /pos")
            return 0.0, 0.0
        except TradeError as e:
            log.warning("close %s %s: %s", venue, p["key"], e)
            return 0.0, 0.0
        self._fill(p, venue, phase, side, st.filled, st.avg_price or cap, False, st.order_id)
        return st.filled, st.avg_price or cap

    async def _exit_clip_say(self, p, qty: float, a_px: float, h_px: float, how: str, extra: str = "") -> None:
        d = p["direction"]
        ex = am.edge_bps(a_px, h_px, d, "exit")
        ent = p["entry_edge_bps"]
        pnl = f" · entry {ent:+.1f}bp → basis P&L {ent + ex:+.1f}bp on this clip" if ent is not None else ""
        await self._clip_say(f"🧩 #{p['id']} {p['key']} exit clip ({how}): {qty:g} (~${qty * a_px:,.0f}) "
                             f"{self._sides(d, 'exit')} @ Aster {a_px:g} / HL {h_px:g} → exit edge {ex:+.1f}bp"
                             f"{pnl}{extra}")

    async def run_exit_passive(self, pid: int, target: float | None, qty: float | None) -> None:
        p = store.get(self.conn, pid)
        d, m = p["direction"], p["maker"]
        t = am.other(m)
        m_side, t_side = am.side(m, d, "exit"), am.side(t, d, "exit")
        m_sym, t_sym = Venues.sym(p, m), Venues.sym(p, t)
        step, min_usd = self.v.step(p), self.v.min_notional(p)
        store.update(self.conn, pid, state=store.EXITING, exit_mode="passive", exit_target_bps=target, exit_qty=qty)
        venue_before = await self._venue_excess(p)
        await self.v.books.watch(p["aster_symbol"], p["hl_coin"])
        lg = store.legs(self.conn, pid)
        amount = min(abs(lg["aster"].qty), abs(lg["hl"].qty))
        remaining = am.floor_qty(min(qty, amount) if qty else amount, step)
        deadline = time.monotonic() + config.EXIT_PASSIVE_MAX_HOURS * 3600
        mt = self.v.t(m)
        order: OrderState | None = None
        order_px = order_qty = seen = 0.0
        placed_ms = 0
        last_reprice = 0.0
        unhedged, fails = 0.0, 0
        maker_px = 0.0
        paused_until = 0.0                                  # after a clip lands well under the target
        bad_clips, stop_why = 0, ""
        order_quote = 0.0
        xr = {"q": 0.0, "a_val": 0.0, "h_val": 0.0, "quoted_val": 0.0, "maker_q": 0.0, "started": time.time()}
        why = ""

        def absorb(st: OrderState) -> None:
            nonlocal seen, remaining, unhedged, maker_px
            delta = round(st.filled - seen, 12)
            if delta <= 0:
                return
            seen = st.filled
            px = st.avg_price or order_px
            remaining = max(0.0, round(remaining - delta, 12))
            maker_px = (maker_px * unhedged + px * delta) / (unhedged + delta)
            unhedged = round(unhedged + delta, 12)
            xr["quoted_val"] += delta * order_quote
            xr["maker_q"] += delta
            self._fill(p, m, "exit", m_side, delta, px, True, st.order_id)

        async def hedge(force: bool = False) -> None:
            nonlocal unhedged, fails, paused_until, bad_clips, stop_why
            if unhedged < step:
                return
            tb = await self.v.book(p, t)
            if not tb or not tb.bid:
                return
            if not force and unhedged * tb.touch(t_side) < config.MIN_HEDGE_NOTIONAL_USD:
                return
            slip = min(config.EXIT_SLIP_BPS * (1 + fails), config.MAX_HEDGE_SLIP_BPS * 4)
            got, got_px = await self._close_leg_px(p, t, am.floor_qty(unhedged, step), slip)
            unhedged = round(unhedged - got, 12)
            if got > 0:
                a_px, h_px = (maker_px, got_px) if m == "aster" else (got_px, maker_px)
                tgt = f" (target {target:+.1f})" if target is not None else ""
                pause = ""
                clip_edge = am.edge_bps(a_px, h_px, d, "exit")
                xr["q"] += got
                xr["a_val"] += got * a_px
                xr["h_val"] += got * h_px
                # A clip well under the target means the market is running through the exit (INIT #8
                # 11:25-11:28: 8 clips, -28 to +11bp, as INIT fell 2%): stop chasing for a while — and after
                # EXIT_MAX_BAD_CLIPS of them, stop (UMA #12: 8 bad clips through the pauses).
                if target is not None and clip_edge < target - config.EXIT_BAD_CLIP_BPS:
                    bad_clips += 1
                    if bad_clips >= config.EXIT_MAX_BAD_CLIPS:
                        stop_why = (f"stopped: {bad_clips} clips landed more than {config.EXIT_BAD_CLIP_BPS:g}bp "
                                    f"under the {target:+g} target — the market is running through it")
                        pause = f" · ⛔ {target - clip_edge:.1f}bp under the target: {stop_why}"
                    else:
                        paused_until = time.monotonic() + config.EXIT_PAUSE_SECONDS
                        pause = (f" · ⏸ {target - clip_edge:.1f}bp under the target: pausing "
                                 f"{config.EXIT_PAUSE_SECONDS:g}s before resting again (exit stops after "
                                 f"{config.EXIT_MAX_BAD_CLIPS} such clips)")
                await self._exit_clip_say(p, got, a_px, h_px, f"{m} maker{tgt}",
                                          f" · {remaining + max(unhedged, 0.0):g} to go{pause}")
            if unhedged >= step:
                fails += 1
                if fails in (3, 10):
                    await self.say(f"🚨 arb #{pid} {p['key']}: exit hedge on {t} keeps failing; {unhedged:g} "
                                   f"is unhedged. Still retrying, widening the cap.")
            else:
                fails = 0

        try:
            while True:
                if pid in self.cancel_req or time.monotonic() > deadline or remaining < step or stop_why:
                    if order is not None:
                        absorb(await mt.cancel(m_sym, order.order_id))
                        order = None
                    while unhedged >= step:                    # an exit must never leave a leg naked
                        await hedge(force=True)
                        if unhedged >= step:
                            await asyncio.sleep(2)
                    why = (stop_why or ("cancelled" if pid in self.cancel_req else "done" if remaining < step
                                        else "timed out"))
                    break
                mb, tb = await self.v.book(p, m), await self.v.book(p, t)
                if not mb or not tb or not mb.bid or not tb.bid:
                    await asyncio.sleep(config.POLL_SECONDS)
                    continue
                px = mb.join(m_side)
                ref = tb.touch(t_side)
                a_px, h_px = (px, ref) if m == "aster" else (ref, px)
                # Same protection as entries: place/keep only while the edge clears target + buffer (XAI #9
                # 08:13: HL bid hit as Aster's bid fell 11bp; it closed at -11.1 against a 0 target).
                keep_at = None if target is None else target + config.ENTRY_KEEP_BUFFER_BPS
                edge_ok = keep_at is None or am.edge_bps(a_px, h_px, d, "exit") >= keep_at
                paused = time.monotonic() < paused_until or await self._fast_check(p, order is not None)
                size = am.floor_qty(min(remaining, config.ENTRY_MAX_CLIP_USD / px), step)
                if size * px < min_usd:                         # last bit under the venue minimum: take it
                    size = am.floor_qty(remaining, step)
                if order is None:
                    if edge_ok and size >= step and not paused:
                        try:
                            order = await mt.maker(m_sym, m_side, size, px, reduce_only=True)
                            order_px, order_qty, seen = px, size, 0.0
                            placed_ms = store.now_ms()
                            order_quote = am.edge_bps(a_px, h_px, d, "exit")
                            last_reprice = time.monotonic()
                            if order.filled:
                                absorb(order)
                                order = None if order.status != "open" else order
                        except AmbiguousOrder as e:
                            await self.say(f"🚨 arb #{pid} {p['key']}: exit maker order AMBIGUOUS ({e}); stopping. "
                                           f"Check {m} open orders.")
                            self.cancel_req.add(pid)
                        except TradeError as e:
                            log.info("exit maker rejected (will retry): %s", e)
                else:
                    st = await mt.query(m_sym, order.order_id)
                    absorb(st)
                    if st.status in ("filled", "cancelled", "rejected"):
                        order = None
                    elif not st.is_open:
                        pass                            # 'unknown' (venue lag): keep tracking it, never drop it
                    else:
                        # The order AS IT RESTS against the other venue's touch now: under target + buffer →
                        # pull it at once (no REPRICE_MIN_SECONDS wait).
                        oa, oh = (order_px, ref) if m == "aster" else (ref, order_px)
                        stale = (keep_at is not None and am.edge_bps(oa, oh, d, "exit") < keep_at) or paused
                        if stale or ((px != order_px or not edge_ok)
                                     and time.monotonic() - last_reprice >= config.REPRICE_MIN_SECONDS):
                            absorb(await mt.cancel(m_sym, order.order_id))
                            order = None
                ex_edge = am.edge_bps(a_px, h_px, d, "exit")
                self._set_live(pid, "exit", m, m_side, order, order_px, order_qty - seen, placed_ms, ex_edge, keep_at,
                               "resting" if order is not None else
                               "paused (bad clip / fast-market hold)" if paused else
                               f"edge {ex_edge:+.1f} under {keep_at:+.1f}" if not edge_ok else "placing")
                await hedge()
                await asyncio.sleep(config.ENTRY_RESTING_POLL_SECONDS if order is not None else config.POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as e:                          # a bug must not leave an order resting or a leg naked
            log.exception("exit #%s failed", pid)
            why = f"stopped by an error ({e!r})"
            await self._salvage(p, m, m_sym, order, absorb, hedge)
            await self.say(f"🚨 arb #{pid} {p['key']}: exit stopped by an error ({e!r}); resting order cancelled "
                           f"and fills hedged. /recon to check.")
        await self._reconcile_run(p, venue_before, "exit")
        self._record_exit_run(p, xr, target, bad_clips, why)
        await self._finish_exit(pid, f"passive exit {why}")

    def _record_exit_run(self, p, xr: dict, target: float | None, bad_clips: int, why: str) -> None:
        """One row per passive exit for /entrystats' exit table: the edge the resting order showed vs what the
        hedged clips achieved, by maker venue (UMA #12: Aster-maker quoted ~+60, achieved -50)."""
        if xr["q"] <= 0:
            return
        a, h = xr["a_val"] / xr["q"], xr["h_val"] / xr["q"]
        self.conn.execute(
            "INSERT INTO exit_runs (position_id, key, maker, direction, target_bps, quoted_bps, achieved_bps, qty,"
            " usd, bad_clips, seconds, reason, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["id"], p["key"], p["maker"], p["direction"], target,
             xr["quoted_val"] / xr["maker_q"] if xr["maker_q"] else None, am.edge_bps(a, h, p["direction"], "exit"),
             xr["q"], xr["q"] * a, bad_clips, time.time() - xr["started"], why, store.now_ms()))

    async def _finish_exit(self, pid: int, why: str) -> None:
        p = store.get(self.conn, pid)
        lg = store.legs(self.conn, pid)
        a, h = lg["aster"], lg["hl"]
        step = self.v.step(p)
        if abs(a.qty) < step and abs(h.qty) < step and (abs(a.qty) > 1e-9 or abs(h.qty) > 1e-9):
            # Dust under the common step (UMA #12 left HL +0.2): close it so nothing stays on the venue.
            left = []
            for venue, L in (("aster", a), ("hl", h)):
                if abs(L.qty) > 1e-9:
                    got, _ = await self._close_leg_px(p, venue, abs(L.qty), config.UNWIND_SLIP_BPS)
                    if got + 1e-9 < abs(L.qty):
                        left.append(f"{venue} {L.qty:+g}")
            if left:
                await self.say(f"⚠️ arb #{pid} {p['key']}: dust left after the exit ({', '.join(left)}): the venue "
                               f"refused a close that small — /recon, close it by hand")
            lg = store.legs(self.conn, pid)
            a, h = lg["aster"], lg["hl"]
        if abs(a.qty) < step and abs(h.qty) < step:
            funding = await self.funding_since(p)
            realized = a.realized + h.realized - a.fees - h.fees + funding
            store.update(self.conn, pid, state=store.CLOSED, closed_ms=store.now_ms(), funding_usd=funding,
                         realized_usd=realized, note=why)
            await self.say(f"🏁 arb #{pid} {p['key']} CLOSED ({why}): price {a.realized + h.realized:+.2f} · "
                           f"funding {funding:+.2f} · fees {-(a.fees + h.fees):+.2f} · P&L ${realized:+.2f}")
            return
        store.update(self.conn, pid, state=store.OPEN, exit_mode=None)
        gap = "" if abs(abs(a.qty) - abs(h.qty)) < step else f" ⚠️ legs differ: Aster {a.qty:+g} vs HL {h.qty:+g}"
        await self.say(f"arb #{pid} {p['key']}: {why}; still open Aster {a.qty:+g} / HL {h.qty:+g}{gap}")

    async def funding_since(self, p) -> float:
        start = int(p["opened_ms"] or p["created_ms"])
        total = 0.0
        try:
            for r in await self.v.aster.income(p["aster_symbol"], "FUNDING_FEE", start):
                total += float(r["income"])
        except TradeError as e:
            log.warning("Aster funding: %s", e)
        try:
            rows = await self.v.hl.info({"type": "userFunding", "user": self.v.hl.vault, "startTime": start})
            for r in rows or []:
                dl = r.get("delta") or {}
                if dl.get("coin") == p["hl_coin"]:
                    total += float(dl.get("usdc") or 0)
        except TradeError as e:
            log.warning("HL funding: %s", e)
        return total
