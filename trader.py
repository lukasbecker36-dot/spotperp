"""Trader process (basis-trade-trader.service): live perp-perp execution on the two arb sub-accounts.

    commands  the Telegram bot queues /enter /exit /cancel /adopt /stops /auto /flatten in the store; this
              process runs them (Executor in arb.py) and reports on Telegram.
    guard     every GUARD_INTERVAL_SECONDS, for each OPEN position:
                hedge integrity  venue sizes vs the store; a leg gone while the other is open (its protective
                                 stop fired / liquidated) -> close the other leg at once
                liquidation      distance to liq on both legs: alert at LIQ_WARN_PCT and LIQ_DANGER_PCT
                stops            reduce-only stop on each leg STOP_BEFORE_LIQ_PCT short of its liq price,
                                 re-armed when size or liq moves
                exit alerts      exit edge at/above its 24h p90, or the funding gap turned against the
                                 position; an /auto-armed position starts a passive exit when one fires
    recovery  at start: cancel leftover maker orders on the sub-accounts (stops stay), ENTERING -> OPEN or
              CANCELLED, EXITING -> OPEN (re-issue /exit), then a full integrity check.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import aiohttp

import arbmath as am
import basis
import config
import funding_arb as fa
import positions as posmod
import store
from arb import Executor, Venues
from auth import load_aster_sub_credentials, load_env
from feeds import Books
from notify import Notifier
from trading import AmbiguousOrder, AsterTrader, HLTrader, TradeError

log = logging.getLogger("trader")


class Trader:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session
        self.n = Notifier(session)
        creds = load_aster_sub_credentials()
        if creds is None:
            raise RuntimeError("ASTER_SUB_API_KEY / ASTER_SUB_API_SECRET not set")
        hl_sub = os.environ.get("HL_SUBACCOUNT_ADDRESS", "")
        if not hl_sub or not os.environ.get("HL_PRIVATE_KEY") or not os.environ.get("HL_WALLET_ADDRESS"):
            raise RuntimeError("HL_SUBACCOUNT_ADDRESS / HL_PRIVATE_KEY / HL_WALLET_ADDRESS not set")
        self.books = Books(session, hl_user=hl_sub)
        self.v = Venues(AsterTrader(session, creds),
                        HLTrader(session, os.environ["HL_PRIVATE_KEY"], os.environ["HL_WALLET_ADDRESS"], hl_sub),
                        self.books)
        self.v.hl.feed = self.books
        self.conn = store.connect()
        self.ex = Executor(self.conn, self.v, self.n)
        self.flags: dict[str, float] = store.kv_get(self.conn, "alert_flags", {}) or {}

    async def start(self) -> None:
        await self.v.aster.load_specs()
        await self.v.hl.load_specs()
        log.info("trader up: %d Aster / %d HL specs", len(self.v.aster.specs), len(self.v.hl.specs))
        await asyncio.gather(self.books.start(), self._main())

    async def _main(self) -> None:
        await self.recover()
        await asyncio.gather(self._command_loop(), self._guard_loop())

    # ── recovery ──
    async def recover(self) -> None:
        notes = []
        try:
            for o in await self.v.aster.open_orders():
                if o.get("type") == "LIMIT":
                    await self.v.aster.cancel(o["symbol"], str(o["orderId"]))
                    notes.append(f"cancelled Aster {o['side']} {o['origQty']} {o['symbol']} @ {o['price']}")
        except TradeError as e:
            notes.append(f"Aster open orders unreadable: {e}")
        try:
            for o in await self.v.hl.open_orders():
                if not o.get("isTrigger"):
                    await self.v.hl.cancel(o["coin"], str(o["oid"]))
                    notes.append(f"cancelled HL {o['side']} {o['sz']} {o['coin']} @ {o['limitPx']}")
        except TradeError as e:
            notes.append(f"HL open orders unreadable: {e}")
        for p in store.active(self.conn):
            lg = store.legs(self.conn, p["id"])
            if p["state"] in (store.ENTERING, store.PENDING):
                if lg["aster"].qty or lg["hl"].qty:
                    store.update(self.conn, p["id"], state=store.OPEN, opened_ms=p["opened_ms"] or store.now_ms())
                    notes.append(f"#{p['id']} {p['key']}: entry interrupted -> OPEN with what filled")
                else:
                    store.update(self.conn, p["id"], state=store.CANCELLED, note="restart before fills")
            elif p["state"] == store.EXITING:
                store.update(self.conn, p["id"], state=store.OPEN, exit_mode=None)
                notes.append(f"#{p['id']} {p['key']}: exit interrupted -> OPEN (re-issue /exit)")
            await self.books.watch(p["aster_symbol"], p["hl_coin"])
        notes += self.recompute_entry_edges()
        if notes:
            await self.n.alert("♻️ trader restarted:\n" + "\n".join(notes))
        await self.guard_once(startup=True)

    def recompute_entry_edges(self) -> list[str]:
        """Re-derive the stored entry edge of active positions that had unwinds, from legs that now close an
        unwind against the clip it undid (store.Leg lifo). Before that, unwinds closed at the average and
        smeared their prices into the held legs: INIT #8 was stored at -3.1bp for about +9.2bp. Idempotent:
        a position already right is left alone."""
        notes = []
        for p in store.active(self.conn):
            if p["state"] != store.OPEN or not self.conn.execute(
                    "SELECT 1 FROM fills WHERE position_id=? AND phase='unwind' LIMIT 1", (p["id"],)).fetchone():
                continue
            lg = store.legs(self.conn, p["id"])
            if not lg["aster"].qty or not lg["hl"].qty:
                continue
            edge = am.edge_bps(lg["aster"].avg, lg["hl"].avg, p["direction"], "enter")
            old = p["entry_edge_bps"]
            if old is None or abs(edge - old) > 0.5:
                store.update(self.conn, p["id"], entry_edge_bps=edge)
                store.journal(self.conn, f"#{p['id']} entry edge recomputed {old} -> {edge:.2f}bp")
                notes.append(f"#{p['id']} {p['key']}: entry edge corrected "
                             f"{'?' if old is None else f'{old:+.1f}'} -> {edge:+.1f}bp (unwinds now close "
                             f"against the clip they undid)")
        return notes

    # ── commands ──
    async def _command_loop(self) -> None:
        while True:
            c = store.next_command(self.conn)
            if c is None:
                self._heartbeat()
                await asyncio.sleep(1)
                continue
            args = json.loads(c["args"])
            store.finish_command(self.conn, c["id"], "", "running")
            try:
                res = await self.run_command(c["cmd"], args)
                store.finish_command(self.conn, c["id"], res)
            except Exception as e:
                log.exception("command %s failed", c["cmd"])
                store.finish_command(self.conn, c["id"], f"failed: {e!r}", "failed")

    def _heartbeat(self) -> None:
        tmp = config.TRADER_HEARTBEAT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts_ms": store.now_ms(), "tasks": [k for k in self.ex.tasks if self.ex.busy(k)],
                                   "live": {str(k): v for k, v in self.ex.live.items() if self.ex.busy(k)}}))
        tmp.replace(config.TRADER_HEARTBEAT_FILE)

    async def run_command(self, cmd: str, a: dict) -> str:
        if not config.TRADING_ENABLED and cmd in ("enter", "add", "exit", "adopt"):
            return "trading is disabled (TRADING_ENABLED=0)"
        if cmd == "enter":
            pid = store.create(self.conn, key=a["key"], aster_symbol=a["aster_symbol"], hl_coin=a["hl_coin"],
                               kind=a["kind"], direction=a["direction"], maker=a["maker"], state=store.PENDING,
                               target_notional=a["notional"], min_edge_bps=a.get("min_edge"),
                               leverage=a.get("leverage"), timeout_min=a.get("minutes"))
            store.journal(self.conn, f"#{pid} enter {a}")
            self.ex.spawn(pid, self.ex.run_entry(pid))
            return f"#{pid}"
        p = store.get(self.conn, int(a["pid"])) if a.get("pid") else None
        if cmd == "add":
            if p is None or p["state"] != store.OPEN:
                return f"can't add: #{a['pid']} is {p['state'] if p else 'gone'}, not OPEN"
            if self.ex.busy(p["id"]):
                return "busy: /cancel the working entry/exit first"
            # The run reads its floor, maker, leverage and timeout from the position row.
            store.update(self.conn, p["id"], min_edge_bps=a.get("min_edge"), maker=a.get("maker") or p["maker"],
                         timeout_min=a.get("minutes"),
                         **({"leverage": a["leverage"]} if a.get("leverage") else {}))
            store.journal(self.conn, f"#{p['id']} add {a}")
            self.ex.spawn(p["id"], self.ex.run_entry(p["id"], add_notional=float(a["notional"])))
            return "adding"
        if cmd == "cancel":
            return "cancelling" if p and self.ex.request_cancel(p["id"]) else "nothing working"
        if cmd == "hold":                               # /yes to a fast-market prompt
            if p is None or not self.ex.busy(p["id"]):
                return f"#{a['pid']}: nothing working to hold"
            self.ex.hold(p["id"])
            return (f"#{p['id']} {p['key']}: holding — maker order pulled, resumes once HL calms (max "
                    f"{config.FAST_HOLD_MAX_SECONDS / 60:g} min)")
        if cmd == "exit":
            if self.ex.busy(p["id"]):
                return "busy: /cancel the working entry/exit first"
            if a["mode"] == "now":
                self.ex.spawn(p["id"], self.ex.run_exit_now(p["id"], a.get("qty")))
            else:
                if a.get("maker"):                      # rest the exit on this venue (and later ones)
                    store.update(self.conn, p["id"], maker=a["maker"])
                self.ex.spawn(p["id"], self.ex.run_exit_passive(p["id"], a.get("target"), a.get("qty")))
            return "started" + (f", resting on {a['maker'].upper()}" if a.get("maker") and a["mode"] != "now" else "")
        if cmd == "auto":
            store.update(self.conn, p["id"], auto_exit=int(a["on"]))
            return "armed" if a["on"] else "disarmed"
        if cmd == "stops":
            store.update(self.conn, p["id"], stops=int(a["on"]))
            if not a["on"]:
                await self._cancel_stops(p)
            else:
                await self._ensure_stops(p, *(await self._venue_positions()))
            return "on" if a["on"] else "off"
        if cmd == "assetmode":
            return await self.asset_mode(a.get("mode", "status"))
        if cmd == "adopt":
            return await self.adopt(a)
        if cmd == "flatten":
            n = 0
            for q in store.active(self.conn):
                self.ex.request_cancel(q["id"])
            await asyncio.sleep(3)
            for q in store.active(self.conn):
                if not self.ex.busy(q["id"]):
                    self.ex.spawn(q["id"], self.ex.run_exit_now(q["id"], None))
                    n += 1
            return f"closing {n} position(s)"
        return f"unknown command {cmd}"

    async def asset_mode(self, mode: str) -> str:
        """/assetmode: the Aster arb sub-account's asset mode. Multi-Assets only allows cross margin, so
        isolated entries need Single-Asset (margin in USDT only)."""
        try:
            multi = await self.v.aster.multi_assets()
        except TradeError as e:
            return f"couldn't read the Aster asset mode ({e})"
        now = "Multi-Assets (cross margin only)" if multi else "Single-Asset (isolated allowed; USDT margin only)"
        if mode == "status":
            return f"Aster sub-account: {now}"
        want_multi = mode == "multi"
        if want_multi == multi:
            return f"Aster sub-account is already {now}"
        try:
            await self.v.aster.set_multi_assets(want_multi)
        except TradeError as e:
            return (f"Aster refused the switch ({e}). It is still {now}. These venues usually refuse while the "
                    f"account has open positions or orders: try again once it's flat.")
        store.journal(self.conn, f"Aster asset mode -> {'multi' if want_multi else 'single'}")
        return ("Aster sub-account switched to "
                + ("Multi-Assets: cross margin only from now on" if want_multi else
                   "Single-Asset: new entries can be isolated. Only USDT counts as margin there now."))

    async def adopt(self, a: dict) -> str:
        ap, hp = await self._venue_positions()
        ar, hr = ap.get(a["aster_symbol"]), hp.get(a["hl_coin"])
        if not ar or not hr:
            return f"{a['key']}: need a position on both venues (Aster {'yes' if ar else 'no'}, HL {'yes' if hr else 'no'})"
        aq, hq = float(ar["positionAmt"]), float(hr["szi"])
        if (aq > 0) == (hq > 0):
            return f"{a['key']}: legs aren't opposite (Aster {aq:+g}, HL {hq:+g})"
        for q in store.active(self.conn):
            if q["aster_symbol"] == a["aster_symbol"]:
                return f"{a['key']} is already managed as #{q['id']}"
        try:
            fills = await self.v.hl.info({"type": "userFills", "user": self.v.hl.vault})
            opened = posmod._hl_open_ms(a["hl_coin"], fills) or store.now_ms()
        except TradeError:
            opened = store.now_ms()
        d = -1 if aq > 0 else 1
        a_px, h_px = float(ar["entryPrice"]), float(hr["entryPx"])
        pid = store.create(self.conn, key=a["key"], aster_symbol=a["aster_symbol"], hl_coin=a["hl_coin"],
                           kind=a["kind"], direction=d, maker=a["maker"], state=store.OPEN,
                           target_notional=abs(aq) * a_px, opened_ms=opened,
                           entry_edge_bps=am.edge_bps(a_px, h_px, d, "enter"), note="adopted")
        # Entry fills at the venues' average entry; the fees already paid aren't known here (shown on /pos).
        store.record_fill(self.conn, pid, "aster", "adopt", aq, a_px, 0.0, False, None)
        store.record_fill(self.conn, pid, "hl", "adopt", hq, h_px, 0.0, False, None)
        await self.books.watch(a["aster_symbol"], a["hl_coin"])
        await self._ensure_stops(store.get(self.conn, pid), ap, hp)
        return f"#{pid}"

    # ── guard ──
    async def _guard_loop(self) -> None:
        while True:
            await asyncio.sleep(config.GUARD_INTERVAL_SECONDS)
            try:
                await self.guard_once()
            except Exception:
                log.exception("guard pass failed")

    async def _venue_positions(self) -> tuple[dict, dict]:
        return await self.v.aster.positions(), await self.v.hl.positions()

    def _once(self, key: str, every_s: float) -> bool:
        """True at most once per every_s for this key (persisted across restarts)."""
        now = time.time()
        if now - self.flags.get(key, 0) < every_s:
            return False
        self.flags[key] = now
        store.kv_set(self.conn, "alert_flags", self.flags)
        return True

    def _sustained(self, key: str, ok: bool, now: float, hold_s: float) -> bool:
        """True once `ok` has held on every check for `hold_s` seconds; one miss restarts the clock. In
        memory only: after a restart a condition must hold the full time again."""
        since = getattr(self, "_since", None)
        if since is None:
            since = self._since = {}
        if not ok:
            since.pop(key, None)
            return False
        start = since.setdefault(key, now)
        return now - start >= hold_s

    async def _run_scheduled_entries(self) -> None:
        """Start an /enter ... at=... (entry or add) once its time has come."""
        now = store.now_ms()
        for k, s in store.kv_prefix(self.conn, "sched-enter-").items():
            if not s or now < s["at"]:
                continue
            store.kv_set(self.conn, k, None)
            key = k.split("sched-enter-", 1)[1]
            if s.get("window"):                          # still a settlement that pays this side?
                row = _snapshot_row(key)
                st = fa.aster_settlement(row, s["direction"]) if row else None
                if not st or st["bp"] <= 0 or int(row["next_aster_ms"]) != s["settle_ms"]:
                    why = ("no live funding data" if not st else
                           f"Aster's settlement now {'charges' if st['bp'] < 0 else 'pays'} {st['bp']:+.1f}bp"
                           if int(row["next_aster_ms"]) == s["settle_ms"] else "the settlement time moved")
                    await self.n.alert(f"⏰ {key}: window entry NOT started — {why}. /pair {key}")
                    continue
            try:
                res = await self.run_command(s["cmd"], s["args"])
            except Exception as e:                       # keep the guard going whatever the command does
                log.exception("scheduled %s failed", s["cmd"])
                res = f"failed: {e!r}"
            await self.n.alert(f"⏰ {key}: scheduled {'add' if s['cmd'] == 'add' else 'entry'} of "
                               f"${s['args']['notional']:,.0f} a leg started ({res}). /orders to follow it.")

    async def guard_once(self, startup: bool = False) -> None:
        try:
            await self._run_scheduled_entries()
        except Exception:
            log.exception("scheduled entries failed")
        try:
            ap, hp = await self._venue_positions()
        except TradeError as e:
            if self._once("venue-read", 1800):
                await self.n.alert(f"⚠️ trader: can't read venue positions ({e})")
            return
        managed_a, managed_h = {}, {}
        for p in store.active(self.conn):
            lg = store.legs(self.conn, p["id"])
            managed_a[p["aster_symbol"]] = managed_a.get(p["aster_symbol"], 0) + lg["aster"].qty
            managed_h[p["hl_coin"]] = managed_h.get(p["hl_coin"], 0) + lg["hl"].qty
            if p["state"] == store.OPEN:
                await self._run_scheduled_exit(p)
            if p["state"] != store.OPEN or self.ex.busy(p["id"]):
                continue
            step = self.v.step(p)
            va = float((ap.get(p["aster_symbol"]) or {}).get("positionAmt") or 0)
            vh = float((hp.get(p["hl_coin"]) or {}).get("szi") or 0)
            if await self._one_leg_gone(p, lg, va, vh, step):
                continue
            # Both legs flat on the venues while the bot still holds something: closed outside the bot (by hand,
            # or only dust left in its books — AERO #1 alerted every 30 min). After it has read flat for
            # FLAT_CONFIRM_SECONDS (not one odd empty read), stop tracking it.
            flat = abs(va) < step and abs(vh) < step
            if self._sustained(f"flat-{p['id']}", flat, time.time(), config.FLAT_CONFIRM_SECONDS):
                await self._cancel_stops(p)
                store.update(self.conn, p["id"], state=store.CLOSED, closed_ms=store.now_ms(),
                             note="closed outside the bot (both legs flat on the venues)")
                store.journal(self.conn, f"#{p['id']} {p['key']} closed outside the bot")
                await self.n.alert(f"ℹ️ arb #{p['id']} {p['key']}: both legs are flat on the venues — marked closed "
                                   f"(closed outside the bot; its P&L isn't booked — the venues have the fills). "
                                   f"The bot had Aster {lg['aster'].qty:+g} / HL {lg['hl'].qty:+g} on its books.")
                continue
            if flat:
                continue                                 # flat, confirming: no mismatch alert meanwhile
            if abs(va - lg["aster"].qty) >= step or abs(vh - lg["hl"].qty) >= step:
                if self._once(f"integrity-{p['id']}-{va}-{vh}", 1800):
                    await self.n.alert(f"⚠️ arb #{p['id']} {p['key']}: venue sizes Aster {va:+g} / HL {vh:+g} differ "
                                       f"from the bot's Aster {lg['aster'].qty:+g} / HL {lg['hl'].qty:+g}. Not trading "
                                       f"to fix it: check by hand.")
            await self._check_liq(p, ap.get(p["aster_symbol"]), hp.get(p["hl_coin"]))
            if p["stops"]:
                await self._ensure_stops(p, ap, hp)
            await self._exit_alerts(p)
        unmanaged = [s for s in ap if s not in managed_a] + [c for c in hp if c not in managed_h]
        # A leg with no opposite leg on the other venue is NAKED, not just unmanaged: say so loudly, every
        # 30 min, until it's closed or adopted (kLUNC: HL +2000 sat unhedged with only a once-a-day ℹ️).
        for msg in self._naked_legs(ap, hp, managed_a, managed_h):
            if self._once("naked-" + msg, 1800):
                await self.n.alert(msg)
        if unmanaged and self._once("unmanaged-" + ",".join(sorted(unmanaged)), 86400):
            await self.n.alert("ℹ️ positions on the arb sub-accounts the trader doesn't manage: "
                               + ", ".join(sorted(unmanaged)) + ". /adopt SYMBOL to bring a pair under management.")

    async def _run_scheduled_exit(self, p) -> None:
        """Start an /exit ... at=... once its time has come (checked every guard pass)."""
        key = f"sched-exit-{p['id']}"
        s = store.kv_get(self.conn, key)
        if not s or time.time() * 1000 < s["at"]:
            return
        store.kv_set(self.conn, key, None)
        if self.ex.busy(p["id"]):
            await self.n.alert(f"⚠️ arb #{p['id']} {p['key']}: the scheduled exit is due but an entry/exit is still "
                               f"working — not started. /exit {p['id']} cancel, then /exit again.")
            return
        if s["mode"] == "now":
            self.ex.spawn(p["id"], self.ex.run_exit_now(p["id"], s.get("qty")))
            what = "taker exit"
        else:
            if s.get("maker"):
                store.update(self.conn, p["id"], maker=s["maker"])
            self.ex.spawn(p["id"], self.ex.run_exit_passive(p["id"], s.get("target"), s.get("qty")))
            what = ("passive exit" + (f" target {s['target']:+g}bp" if s.get("target") is not None else "")
                    + (f" resting on {s['maker'].upper()}" if s.get("maker") else ""))
        store.journal(self.conn, f"#{p['id']} scheduled {what} started")
        await self.n.alert(f"⏰ arb #{p['id']} {p['key']}: scheduled {what} started. /orders to follow it, "
                           f"/exit {p['id']} cancel to stop.")

    @staticmethod
    def _naked_legs(ap: dict, hp: dict, managed_a: dict, managed_h: dict) -> list[str]:
        try:
            rows = json.loads(config.FUNDING_SNAPSHOT_FILE.read_text()).get("rows") or []
        except (FileNotFoundError, ValueError):
            rows = []
        a_of = {r["key"]: r["aster_symbol"] for r in rows}
        h_of = {v: k for k, v in a_of.items()}
        out = []
        for coin, row in hp.items():
            if coin in managed_h:
                continue
            q = float(row.get("szi") or 0)
            sym = a_of.get(coin)
            aq = float((ap.get(sym) or {}).get("positionAmt") or 0) if sym else 0.0
            if not aq or aq * q > 0 or abs(abs(aq) - abs(q)) > 0.1 * abs(q):
                out.append(f"🚨 NAKED: HL {coin} {q:+g} has no matching Aster leg"
                           + (f" ({sym} {aq:+g})" if aq else "") + " and the trader doesn't manage it. "
                           f"Close it on HL by hand, or /adopt {coin} once both legs match.")
        for sym, row in ap.items():
            if sym in managed_a:
                continue
            q = float(row.get("positionAmt") or 0)
            coin = h_of.get(sym)
            hq = float((hp.get(coin) or {}).get("szi") or 0) if coin else 0.0
            if not hq:
                out.append(f"🚨 NAKED: Aster {sym} {q:+g} has no HL leg and the trader doesn't manage it. "
                           f"Close it on Aster by hand.")
        return out

    async def _one_leg_gone(self, p, lg, va: float, vh: float, step: float) -> bool:
        """One leg flat on its venue while the bot holds it and the other leg is still open: the stop fired or
        the leg was liquidated. Close the naked leg now (only when stops are on; otherwise just alert)."""
        gone = [v for v, venue_q, db_q in (("aster", va, lg["aster"].qty), ("hl", vh, lg["hl"].qty))
                if abs(venue_q) < step <= abs(db_q)]
        if len(gone) != 1:
            return False
        g = gone[0]
        o = am.other(g)
        still = va if o == "aster" else vh
        if abs(still) < step:
            return False
        b = await self.v.books.fresh(g, Venues.sym(p, g))
        px = ((b.bid + b.ask) / 2) if b and b.bid else lg[g].avg
        if not p["stops"]:
            if self._once(f"leggone-{p['id']}", 900):
                await self.n.alert(f"🚨 arb #{p['id']} {p['key']}: the {g} leg is gone (stopped / liquidated / closed "
                                   f"by hand) and {o} {still:+g} is NAKED. Stops are off, so not auto-closing: "
                                   f"/exit {p['id']} now.")
            return True
        # Book the vanished leg at the mid (estimate: the stop/liquidation price isn't returned to us).
        store.record_fill(self.conn, p["id"], g, "stop", -lg[g].qty, px, 0.0, False, None)
        await self.n.alert(f"🚨 arb #{p['id']} {p['key']}: the {g} leg is gone (protective stop / liquidation); "
                           f"closing the {o} leg ({still:+g}) now.")
        self.ex.spawn(p["id"], self.ex.run_exit_now(p["id"], None))
        return True

    async def _check_liq(self, p, ar: dict | None, hr: dict | None) -> None:
        for venue, row, liq_key, mark in (
                ("Aster", ar, "liquidationPrice", float((ar or {}).get("markPrice") or 0)),
                ("HL", hr, "liquidationPx", (float((hr or {}).get("positionValue") or 0) / abs(float((hr or {}).get("szi") or 1))))):
            if not row:
                continue
            dist = am.liq_distance_pct(float(row.get(liq_key) or 0), mark)
            if dist is None:
                continue
            level = "danger" if dist < config.LIQ_DANGER_PCT else "warn" if dist < config.LIQ_WARN_PCT else None
            if level and self._once(f"liq-{p['id']}-{venue}-{level}", 3600):
                await self.n.alert(f"{'🚨' if level == 'danger' else '⚠️'} arb #{p['id']} {p['key']}: {venue} leg is "
                                   f"{dist:.1f}% from liquidation (liq {float(row.get(liq_key)):g}, mark {mark:g}). "
                                   f"Add margin or reduce.")

    async def _cancel_stops(self, p) -> None:
        st = store.kv_get(self.conn, f"stops-{p['id']}", {}) or {}
        for venue, rec in st.items():
            try:
                await self.v.t(venue).cancel(Venues.sym(p, venue), rec["oid"])
            except TradeError:
                pass
        store.kv_set(self.conn, f"stops-{p['id']}", {})

    async def _stop_alive(self, p, venue: str, oid: str) -> bool | None:
        """Is the stop order still resting on the venue? None if it can't be told (read failed / status the
        venue doesn't spell out, e.g. an HL trigger mid-flight): then leave it be."""
        try:
            st = await self.v.t(venue).query(Venues.sym(p, venue), oid)
        except TradeError:
            return None
        if st.status == "open":
            return True
        if st.status in ("cancelled", "rejected", "filled"):
            return False
        raw = st.raw if isinstance(st.raw, dict) else {}
        return False if raw.get("status") == "unknownOid" else None

    async def _ensure_stops(self, p, ap: dict, hp: dict) -> None:
        """Each leg's reduce-only stop STOP_BEFORE_LIQ_PCT short of its liquidation price, kept right as the
        position changes: re-armed when the size changes (add / reduce) or the liq price moves the trigger
        more than STOP_REARM_TOLERANCE_PCT (margin top-up, funding, isolated margin drift), and re-placed
        when the order has gone from the venue (checked every STOP_VERIFY_SECONDS)."""
        st = store.kv_get(self.conn, f"stops-{p['id']}", {}) or {}
        changed = False
        now = time.time()
        for venue, row, liq_key in (("aster", ap.get(p["aster_symbol"]), "liquidationPrice"),
                                    ("hl", hp.get(p["hl_coin"]), "liquidationPx")):
            if not row:
                continue
            qty = float(row.get("positionAmt") if venue == "aster" else row.get("szi") or 0)
            mark = (float(row.get("markPrice") or 0) if venue == "aster"
                    else float(row.get("positionValue") or 0) / abs(qty or 1))
            liq = float(row.get(liq_key) or 0)
            trig = am.stop_trigger(liq, mark, config.STOP_BEFORE_LIQ_PCT)
            cur = st.get(venue)
            if trig is None:
                continue                                  # no liquidation price (well margined): nothing to arm
            why = None
            if not cur:
                why = "armed"
            elif abs(cur["qty"] - abs(qty)) >= 1e-9:
                why = f"size {cur['qty']:g} → {abs(qty):g}"
            elif abs(cur["trigger"] / trig - 1) * 100 > config.STOP_REARM_TOLERANCE_PCT:
                why = f"liq moved: trigger {cur['trigger']:g} → {trig:g}"
            elif now - cur.get("verified", 0) >= config.STOP_VERIFY_SECONDS:
                alive = await self._stop_alive(p, venue, cur["oid"])
                if alive is False:
                    why = "the stop order was gone from the venue"
                elif alive:
                    cur["verified"] = now
                    changed = True
            if why is None:
                continue
            side = "SELL" if qty > 0 else "BUY"
            try:
                if cur:
                    await self.v.t(venue).cancel(Venues.sym(p, venue), cur["oid"])
                o = (await self.v.aster.stop(p["aster_symbol"], side, trig) if venue == "aster"
                     else await self.v.hl.stop(p["hl_coin"], side, abs(qty), trig))
                st[venue] = {"oid": o.order_id, "trigger": trig, "qty": abs(qty), "liq": liq, "verified": now}
                changed = True
                store.journal(self.conn, f"#{p['id']} {venue} stop {trig:g} (liq {liq:g}): {why}")
                if cur:                                   # first arming is routine; a re-arm is worth a line
                    await self.n.alert(f"🛡 arb #{p['id']} {p['key']}: {venue} stop re-armed at {trig:g}, "
                                       f"{config.STOP_BEFORE_LIQ_PCT:g}% short of liq {liq:g} ({why})")
            except (TradeError, AmbiguousOrder) as e:
                if self._once(f"stopfail-{p['id']}-{venue}", 3600):
                    await self.n.alert(f"⚠️ arb #{p['id']} {p['key']}: couldn't place the {venue} protective stop ({e})")
        if changed:
            store.kv_set(self.conn, f"stops-{p['id']}", st)

    async def _exit_alerts(self, p) -> None:
        d, m = p["direction"], p["maker"]
        ab, hb = await self.books.fresh("aster", p["aster_symbol"]), await self.books.fresh("hl", p["hl_coin"])
        if not ab or not hb or not ab.bid or not hb.bid:
            return
        a_s, h_s = am.side("aster", d, "exit"), am.side("hl", d, "exit")
        tt = am.edge_bps(ab.touch(a_s), hb.touch(h_s), d, "exit")
        mk_a, mk_h = (ab.join(a_s), hb.touch(h_s)) if m == "aster" else (ab.touch(a_s), hb.join(h_s))
        mk = am.edge_bps(mk_a, mk_h, d, "exit")
        try:
            stats = (json.loads(config.BASIS_STATS_FILE.read_text()).get("pairs") or {}).get(p["key"]) or {}
        except (FileNotFoundError, ValueError):
            stats = {}
        lg_series = basis.legs(d)
        row = _snapshot_row(p["key"])
        gap_h = (row or {}).get("gap_now_h") or 0.0
        entry = p["entry_edge_bps"] or 0.0
        k = p["kind"]
        fee_tt = (am.fee_rate("aster", False, k) + am.fee_rate("hl", False, k)) * 1e4
        fee_mk = (am.fee_rate("aster", m == "aster", k) + am.fee_rate("hl", m == "hl", k)) * 1e4
        fired = []
        if (stats.get("hours") or 0) >= config.EXIT_ALERT_MIN_HISTORY_H:
            p90_tt = (basis.edge_pcts((stats.get(lg_series["exit_tt"]) or {}).get("24h"), "exit_tt", d) or [None] * 3)[2]
            p90_mk = (basis.maker_pcts(stats, d, "exit")[0] or [None] * 3)[2]     # HL's touch once recorded
            for name, edge, p90, fee in (("T/T", tt, p90_tt, fee_tt), ("maker", mk, p90_mk, fee_mk)):
                if p90 is None or edge < p90:
                    continue
                gain, need, ok = am.exit_worth(entry, edge, fee, gap_h, d, config.EXIT_ALERT_FUNDING_DAYS)
                if ok:
                    fired.append(f"{name} exit edge {edge:+.1f}bp is at its 24h p90 ({p90:+.1f}); closing locks "
                                 f"{gain:+.1f}bp of basis after fees vs {need:.1f}bp = "
                                 f"{config.EXIT_ALERT_FUNDING_DAYS:g}d of funding at the current gap")
        if row and not store.kv_get(self.conn, f"no-exit-alerts-{p['id']}"):      # /exitalerts ID off mutes it
            timing = fa.exit_timing(row, d)
            if timing and self._once(f"ftiming-{p['id']}-{timing['key']}", 6 * 3600):
                p50 = (basis.maker_pcts(stats, d, "exit")[0] or [None] * 3)[1]
                cost = (f" Exit edge now: maker {mk:+.1f}bp, T/T {tt:+.1f}bp"
                        + (f" (maker 24h median {p50:+.1f}): leaving now costs {p50 - mk:.1f}bp more than a "
                           f"typical exit — worth it only if that's less than what the timing saves"
                           if p50 is not None and mk < p50 else ""))
                how = (f"/exit {p['id']} passive TARGET (it must finish in the window; an unfilled rest is cheaper "
                       f"to hold through than a taker exit far below the median), or /exit {p['id']} now"
                       if timing["phase"] != "headsup" else f"/orders for the exit edge; /pair {p['key']}")
                await self.n.alert(f"arb #{p['id']} {p['key']}: {timing['text']}{cost}. {how}.")
        # Funding turned against the position: on the now and 24h gaps (fast mode), or — slow carry mode,
        # which holds through daily flips — only once the 3-day and 7-day gaps are both against it.
        slow = (row or {}).get("carry_mode") == "slow"
        k1, k2, n1, n2 = ("gap_3d_h", "gap_7d_h", "3d", "7d") if slow else ("gap_now_h", "gap_24h_h", "now", "24h")
        muted = store.kv_get(self.conn, f"no-exit-alerts-{p['id']}")      # /exitalerts ID off
        if (not muted and row and row.get(k1) is not None and row.get(k2) is not None and row[k1] * d < 0
                and row[k2] * d < 0):
            if self._once(f"fundflip-{p['id']}", 6 * 3600):
                await self.n.alert(f"↘️ arb #{p['id']} {p['key']}: funding has turned against the position "
                                   f"(gap {n1} {row[k1] * 8760:+.0%}/yr, {n2} {row[k2] * 8760:+.0%}/yr"
                                   f"{', slow carry mode' if slow else ''}). /pos for P&L; /exit {p['id']} "
                                   f"now|passive to close.")
        if not self._sustained(f"exit-{p['id']}", bool(fired), time.time(), config.EXIT_ALERT_SUSTAIN_SECONDS):
            fired = []
        if fired and store.kv_get(self.conn, f"no-exit-alerts-{p['id']}"):
            fired = []                                   # /exitalerts ID off: holding for the long run
        if fired and self._once(f"exitedge-{p['id']}", 2 * 3600):
            msg = f"🎯 arb #{p['id']} {p['key']}: exit opportunity — " + "; ".join(fired)
            if p["auto_exit"] and not self.ex.busy(p["id"]):
                target = mk - 2.0
                store.update(self.conn, p["id"], auto_exit=0)
                self.ex.spawn(p["id"], self.ex.run_exit_passive(p["id"], target, None))
                msg += f". /auto was armed: passive exit started (target {target:+.1f}bp)."
            else:
                msg += f". /exit {p['id']} passive to work it, or /auto {p['id']} to do this automatically next time."
            await self.n.alert(msg)


def _snapshot_row(key: str) -> dict | None:
    try:
        rows = json.loads(config.FUNDING_SNAPSHOT_FILE.read_text()).get("rows") or []
    except (FileNotFoundError, ValueError):
        return None
    return next((r for r in rows if r["key"] == key), None)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    load_env()
    async with aiohttp.ClientSession() as session:
        await Trader(session).start()


if __name__ == "__main__":
    asyncio.run(main())
