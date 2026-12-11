"""Telegram trading commands. The bot validates and queues; trader.py executes and reports on Telegram.

/enter SYMBOL NOTIONAL [MIN_EDGE_BPS] [maker=hl|aster] [lev=N] [mins=N] [long|short]
/exit ID|SYMBOL now [QTY]  |  passive [TARGET_BPS] [QTY]  |  cancel        (QTY: coins, or $500)
/cancel ID|SYMBOL    /adopt SYMBOL [maker=hl|aster]    /stops ID|SYMBOL on|off    /auto ID|SYMBOL [off]
/orders    /trades [n]    /flatten YES
"""
from __future__ import annotations

import asyncio
import json
import time

import arbmath as am
import basis
import config
import funding_arb as fa
import store

TRADE_HELP = """— trading (live, the two arb sub-accounts) —
/enter SYMBOL NOTIONAL [min_edge] [maker=hl|aster] [lev=N] [mins=N] [long|short] — maker entry: rest on the maker venue, hedge every fill with an IOC on the other. min_edge = basis edge floor in bp (+ = in your favour; default {floor:g}). maker defaults to hl (ENTRY_DEFAULT_MAKER), adds too; maker=aster to rest on Aster. Direction defaults to the funding gap's (long/short = the Aster side). New entries are ISOLATED margin on both legs at lev=N (default {lev}x). On a pair already held (OPEN) it ADDS NOTIONAL to that position, same direction, keeping its margin and leverage.
/exit ID|SYMBOL now [qty] — taker close both legs (qty: coins or $500; omit = all)
/exit ID|SYMBOL passive [target_bp] [qty] [maker=hl|aster] — maker close on the maker venue, hedged per fill; rests only while the exit edge ≥ target + 2bp
  lock=N instead of a target: exit edge ≥ N + exit fees − the entry edge, i.e. lock N bp of basis (UMA +44 entry, lock=10 → −29)
  add at=window (the hour before Aster's next settlement), at=15:00 (UTC) or at=+90m to SCHEDULE an exit (now or passive): the trader starts it then and alerts you
/cancel ID|SYMBOL — stop a working entry or exit
/adopt SYMBOL [maker=hl|aster] — manage a pair already open on the sub-accounts
/stops — every position's stops (trigger, size, liq, last verified) · /stops ID|SYMBOL on|off — protective stops {stop:g}% short of liquidation on both legs (on by default), kept right by the trader: re-armed on adds/reduces and margin top-ups, re-placed if gone from the venue
/auto ID|SYMBOL [off] — one-shot passive exit when the exit-opportunity alert fires
/orders — managed positions and working entries/exits · /trades [n] — closed arbs · /fills [ID|SYMBOL] — one position's fills · /entrystats [days] — quoted vs achieved entry edge by maker venue
/yes — within 30s of a ⚡ FAST MARKET prompt: pull the working maker order and hold until HL calms (advisory: no reply = it carries on)
/enter ... at=window — start the hour before Aster's next settlement when it PAYS your side (collect the lump, skip HL's hours before it; finishes by the settlement) · at=after — start just after it (an entry is NOT started within 60m of a settlement that charges its direction unless at= or force) · /cancel SYMBOL drops a scheduled entry
/exitalerts ID|SYMBOL off|on — mute the 🎯 exit-opportunity, ↘️ funding-turned-against and ⏳/⏰ exit-timing alerts for a position you're holding long (liquidation and stop alerts stay on)
/pnl — realised P&L (today, 7d, all time) · /recompute ID|SYMBOL — re-derive the entry edge from the fills · /remove ID|SYMBOL YES — stop tracking a position closed by hand
/assetmode [single|multi] — the Aster sub-account's asset mode (no arg: show it). Isolated entries need single
/flatten YES — close everything now (taker)"""


def help_text() -> str:
    return TRADE_HELP.format(floor=config.ENTRY_DEFAULT_MIN_EDGE_BPS, stop=config.STOP_BEFORE_LIQ_PCT,
                             lev=config.ENTRY_DEFAULT_LEVERAGE)


async def _queue_and_wait(conn, cmd: str, wait_s: float = 6.0, **args) -> str:
    cid = store.queue(conn, cmd, **args)
    t0 = time.time()
    while time.time() - t0 < wait_s:
        r = conn.execute("SELECT status, result FROM commands WHERE id=?", (cid,)).fetchone()
        if r and r["status"] in ("done", "failed"):
            return r["result"] or r["status"]
        await asyncio.sleep(0.4)
    return f"queued (#{cid}); the trader hasn't picked it up yet — is basis-trade-trader running? (/status)"


def _kv_args(args: list[str]) -> tuple[list[str], dict[str, str]]:
    pos, kv = [], {}
    for a in args:
        if "=" in a:
            k, v = a.split("=", 1)
            kv[k.lower()] = v
        else:
            pos.append(a)
    return pos, kv


def _qty(tok: str | None, row: dict | None) -> float | None:
    if not tok:
        return None
    if tok.startswith("$"):
        mid = ((row or {}).get("aster_bid", 0) + (row or {}).get("aster_ask", 0)) / 2
        if not mid:
            raise ValueError("no price to convert $ to coins")
        return float(tok[1:]) / mid
    return float(tok)


def _pair_args(row: dict) -> dict:
    return {"key": row["key"], "aster_symbol": row["aster_symbol"], "hl_coin": row["key"], "kind": row["kind"]}


SCHED_ENTER_KEY = "sched-enter-{}"


def _floor_txt(a: dict) -> str:
    f = a.get("min_edge")
    return f"{f:+g}bp" if f is not None else f"{config.ENTRY_DEFAULT_MIN_EDGE_BPS:+g}bp (default)"


async def _gated(conn, cmd: str, a: dict, row: dict, direction: int, kv: dict, force: bool) -> tuple[str | None, str | None]:
    """Queue an entry/add — unless Aster's next settlement CHARGES this direction within
    ASTER_FUNDING_SOON_MINUTES (UMA #12 entered 9 minutes before one), or at= schedules it.
    Returns (queued result, None) or (None, the reply to send instead)."""
    s = fa.aster_settlement(row, direction)
    if kv.get("at", "").lower() == "window":
        # In for the settlement that PAYS you, out of HL's hours before it (e.g. long Aster on a negative
        # Aster rate): start ENTRY_WINDOW_MINUTES before it, finish by it.
        if not s:
            return None, "no Aster settlement time for this pair yet"
        if s["bp"] <= 0:
            return None, (f"at=window is for a settlement that PAYS your side; Aster's next one ({s['at']}) "
                          f"charges {_dir(direction)} {s['bp']:.1f}bp. at=after starts just after it instead.")
        settle = int(row["next_aster_ms"])
        at = max(store.now_ms(), settle - int(config.ENTRY_WINDOW_MINUTES * 60_000))
        a = dict(a, minutes=round(min(a.get("minutes") or config.ENTRY_TIMEOUT_MINUTES,
                                      (settle - at) / 60_000 - 1), 1))
        if a["minutes"] < 2:
            return None, f"too close to Aster's {s['at']} settlement to enter in time; try the next window"
        note = (f" Aster's {s['at']} settlement pays {_dir(direction)} +{s['bp']:.1f}bp ({s['interval']:g}h "
                f"worth, at today's rate); the entry runs until {a['minutes']:.0f}m later at most, finishing "
                f"before it.")
        if at <= store.now_ms() + 30_000:               # already inside the window: go now
            return f"{await _queue_and_wait(conn, cmd, **a)} — in the window now.{note}", None
        store.kv_set(conn, SCHED_ENTER_KEY.format(row["key"]),
                     {"cmd": cmd, "args": a, "at": at, "made": store.now_ms(), "window": True,
                      "direction": direction, "settle_ms": settle})
        return None, (f"{row['key']}: {'add' if cmd == 'add' else 'entry'} of ${a['notional']:,.0f} a leg "
                      f"({_dir(direction)}, floor {_floor_txt(a)}) scheduled for {_when(at)}, the hour before "
                      f"Aster settles.{note} "
                      f"If the rate no longer pays you by then it won't start. /orders shows it, "
                      f"/cancel {row['key']} drops it.")
    if "at" in kv:
        if kv["at"].lower() == "after":
            if not row.get("next_aster_ms"):
                return None, "no Aster settlement time for this pair yet"
            at = int(row["next_aster_ms"]) + 120_000
        else:
            try:
                at = resolve_at(kv["at"], row, direction)
            except ValueError as e:
                return None, f"at=: {e} (window | after | HH:MM UTC | +90m)"
        store.kv_set(conn, SCHED_ENTER_KEY.format(row["key"]), {"cmd": cmd, "args": a, "at": at,
                                                                  "made": store.now_ms()})
        return None, (f"{row['key']}: {'add' if cmd == 'add' else 'entry'} of ${a['notional']:,.0f} a leg "
                      f"({_dir(direction)}, floor {_floor_txt(a)}) scheduled for {_when(at)}. The trader starts it "
                      f"then and alerts you; "
                      f"/orders shows it, /cancel {row['key']} drops it.")
    if s and s["soon"] and s["bp"] < 0 and not force:
        after = time.strftime("%H:%M UTC", time.gmtime((int(row["next_aster_ms"]) + 120_000) / 1000))
        return None, (f"NOT started: {fa.settlement_line(s)}.\n"
                      f"Re-send with at=after to start at {after}, just after it — or add force to enter anyway.")
    return await _queue_and_wait(conn, cmd, **a), None


async def cmd_enter(conn, args: list[str], find_row, rows) -> str:
    pos, kv = _kv_args(args)
    usage = ("usage: /enter SYMBOL NOTIONAL [min_edge_bp] [maker=hl|aster] [lev=N] [mins=N] [long|short] "
             "[at=window|after|HH:MM|+90m] [force]")
    if len(pos) < 2:
        return usage
    row = find_row(rows, pos[0])
    if row is None:
        return f"{pos[0]} isn't a pair listed on both venues"
    try:
        notional = float(pos[1].lstrip("$"))
    except ValueError:
        return usage
    words = [p.lower() for p in pos[2:]]
    nums = [w for w in words if _isnum(w)]
    min_edge = float(nums[0]) if nums else None
    if "long" in words or "short" in words:
        direction = -1 if "long" in words else 1
    else:
        direction = row["direction"] or (1 if row["gap_now_h"] >= 0 else -1)
    maker = kv.get("maker", "").lower() or config.ENTRY_DEFAULT_MAKER
    if maker not in ("hl", "aster"):
        return "maker must be hl or aster"
    floor = min_edge if min_edge is not None else config.ENTRY_DEFAULT_MIN_EDGE_BPS
    lev = int(kv["lev"]) if "lev" in kv else None
    mins = float(kv["mins"]) if "mins" in kv else None
    held = next((q for q in store.active(conn) if q["aster_symbol"] == row["aster_symbol"]), None)
    if held is not None:
        # Scale up the managed position: one position per pair, because the guard checks each against the
        # venue totals for its coin — a second position on the same coin would read as a size mismatch.
        if held["state"] != store.OPEN:
            return (f"{row['key']} is managed as #{held['id']}, which is {held['state']}: wait for it to "
                    f"finish (or /cancel {held['id']}) before adding")
        if ("long" in words or "short" in words) and direction != held["direction"]:
            return (f"#{held['id']} {row['key']} is {_dir(held['direction'])}; adding the other way would "
                    f"shrink it — use /exit {held['id']} instead")
        lg = store.legs(conn, held["id"])
        cur = abs(lg["aster"].qty) * (lg["aster"].avg or 0)
        if config.MAX_POSITION_USD and cur + notional > config.MAX_POSITION_USD:
            return (f"adding ${notional:,.0f} would take #{held['id']} to ~${cur + notional:,.0f} a leg, over the "
                    f"cap ${config.MAX_POSITION_USD:,.0f} (MAX_POSITION_USD)")
        add_maker = kv.get("maker", "").lower() or config.ENTRY_DEFAULT_MAKER
        if lev is not None:
            return (f"lev= can't change on an add: #{held['id']} keeps its margin mode and leverage (venues "
                    f"refuse a switch with a position open). Send it without lev=")
        res, reply = await _gated(conn, "add", {"pid": held["id"], "notional": notional, "min_edge": min_edge,
                                                "maker": add_maker, "leverage": lev, "minutes": mins},
                                  row, held["direction"], kv, "force" in words)
        if reply:
            return reply
        return (f"#{held['id']} {row['key']}: {res} — adding ${notional:,.0f} a leg to ~${cur:,.0f}, "
                f"{_dir(held['direction'])}, maker on {add_maker.upper()}, edge floor {floor:+g}bp. "
                f"Fills arrive as alerts; /cancel {held['id']} stops the add (what's held stays).") + (
            "\n" + w if (w := fa.settlement_line(fa.aster_settlement(row, held["direction"]))) else "")
    if config.MAX_POSITION_USD and notional > config.MAX_POSITION_USD:
        return f"${notional:,.0f} is over the per-entry cap ${config.MAX_POSITION_USD:,.0f} (MAX_POSITION_USD)"
    a = dict(_pair_args(row), direction=direction, maker=maker, notional=notional, min_edge=min_edge,
             leverage=lev, minutes=mins)
    res, gate = await _gated(conn, "enter", a, row, direction, kv, "force" in words)
    if gate:
        return gate
    reply = (f"{res}: entering {row['key']} {_dir(direction)}, ${notional:,.0f} a leg, maker on {maker.upper()}, "
            f"edge floor {floor:+g}bp. Fills and the result arrive as alerts; /cancel to stop.")
    warn = fa.settlement_line(fa.aster_settlement(row, direction))
    return reply + ("\n" + warn if warn else "")


def _dir(direction: int) -> str:
    return "short Aster / long HL" if direction > 0 else "long Aster / short HL"


def _isnum(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


SCHED_KEY = "sched-exit-{}"


def resolve_at(tok: str, row: dict | None, direction: int, now_ms: int | None = None) -> int:
    """at= for a scheduled exit, as epoch ms: 'window' = the hour before Aster's next settlement (after HL's
    last hourly payment before it; now if already inside), 'HH:MM' = next time that UTC clock time comes
    round, '+90m' / '+2h' = from now. ValueError if it can't be read."""
    now_ms = store.now_ms() if now_ms is None else now_ms
    t = tok.strip().lower()
    if t == "window":
        if not row or not row.get("next_aster_ms"):
            raise ValueError("no Aster settlement time for this pair yet")
        return max(now_ms, int(row["next_aster_ms"]) - 3_600_000)
    if t.startswith("+") and t[-1] in "mh" and _isnum(t[1:-1]):
        return now_ms + int(float(t[1:-1]) * (60_000 if t[-1] == "m" else 3_600_000))
    if ":" in t:
        hh, mm = t.removesuffix("utc").split(":")
        h, m = int(hh), int(mm)
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError(f"bad time {tok}")
        day = now_ms - now_ms % 86_400_000
        at = day + (h * 60 + m) * 60_000
        return at if at > now_ms else at + 86_400_000
    raise ValueError(f"at= takes window, HH:MM (UTC) or +90m/+2h, not {tok}")


def scheduled_exit(conn, pid: int) -> dict | None:
    return store.kv_get(conn, SCHED_KEY.format(pid)) or None


def _when(ms: int) -> str:
    mins = (ms - store.now_ms()) / 60_000
    return (time.strftime("%H:%M UTC", time.gmtime(ms / 1000))
            + (f" (in {mins:.0f}m)" if mins < 120 else f" (in {mins / 60:.1f}h)"))


async def cmd_exit(conn, args: list[str], find_row, rows) -> str:
    usage = ("usage: /exit ID|SYMBOL now [qty] | passive [target_bp | lock=N] [qty] [maker=hl|aster] "
             "[at=window|HH:MM|+90m] | cancel")
    args, kv = _kv_args(args)
    maker = kv.get("maker", "").lower() or None
    if maker not in (None, "hl", "aster"):
        return usage
    if len(args) < 2:
        return usage
    p = store.find(conn, args[0])
    if p is None or p["state"] not in store.ACTIVE:
        return f"no active managed position {args[0]} (/orders)"
    mode = args[1].lower()
    if mode == "cancel":
        sched = scheduled_exit(conn, p["id"])
        store.kv_set(conn, SCHED_KEY.format(p["id"]), None)
        res = await _queue_and_wait(conn, "cancel", pid=p["id"])
        return res + (f" · scheduled exit for {_when(sched['at'])} dropped" if sched else "")
    row = find_row(rows, p["key"])
    try:
        if mode == "now":
            a = {"mode": "now", "qty": _qty(args[2] if len(args) > 2 else None, row)}
        elif mode == "passive":
            rest = args[2:]
            target = float(rest[0]) if rest and _isnum(rest[0]) and not rest[0].startswith("$") else None
            qty = _qty(rest[1] if target is not None and len(rest) > 1 else
                       (rest[0] if rest and target is None else None), row)
            lock_note = ""
            if "lock" in kv:
                # Target from the entry: lock N bp of basis after the exit fees of the route it rests on.
                if not _isnum(kv["lock"]):
                    return usage
                if p["entry_edge_bps"] is None:
                    return f"#{p['id']} has no recorded entry edge (/recompute {p['id']}) — give a target instead"
                mk = maker or p["maker"]
                fee = (am.fee_rate(mk, True, p["kind"]) + am.fee_rate(am.other(mk), False, p["kind"])) * 1e4
                target = round(float(kv["lock"]) + fee - p["entry_edge_bps"], 1)
                lock_note = (f" (lock {float(kv['lock']):+g}bp: {float(kv['lock']):+g} + {fee:.1f} exit fees − "
                             f"{p['entry_edge_bps']:+.1f} entry = exit edge ≥ {target:+.1f})")
            a = {"mode": "passive", "target": target, "qty": qty, "maker": maker}
        else:
            return usage
        if "at" in kv:
            at = resolve_at(kv["at"], row, p["direction"])
            if at > store.now_ms() + 30_000:
                store.kv_set(conn, SCHED_KEY.format(p["id"]), {**a, "at": at, "made": store.now_ms()})
                what = ("taker exit (now)" if a["mode"] == "now" else
                        "passive exit" + (f" target {a['target']:+g}bp" if a["target"] is not None else " (any edge)")
                        + (f" resting on {maker.upper()}" if maker else ""))
                warn = ("" if a["mode"] == "now" or a["target"] is not None else
                        " — no target: it will rest at ANY edge; give one to keep the protections")
                return (f"#{p['id']} {p['key']}: {what}{lock_note if a['mode'] == 'passive' else ''} scheduled for "
                        f"{_when(at)}. The trader starts it then and "
                        f"alerts you; /orders shows it, /exit {p['id']} cancel drops it.{warn}")
        return (f"#{p['id']} {p['key']}: " + await _queue_and_wait(conn, "exit", pid=p["id"], **a)
                + (lock_note if a["mode"] == "passive" else ""))
    except ValueError as e:
        return f"{usage} ({e})"


def stops_overview(conn) -> str:
    """/stops with no args: each OPEN position's protective stops as the guard last armed/verified them."""
    out = [f"protective stops ({config.STOP_BEFORE_LIQ_PCT:g}% short of liquidation; the trader re-arms on a size "
           f"change or a liq move > {config.STOP_REARM_TOLERANCE_PCT:g}% and checks they exist every "
           f"{config.STOP_VERIFY_SECONDS / 60:g} min)"]
    now = time.time()
    for p in store.active(conn):
        if not p["stops"]:
            out.append(f"#{p['id']} {p['key']}: stops OFF (/stops {p['id']} on)")
            continue
        st = store.kv_get(conn, f"stops-{p['id']}", {}) or {}
        if not st:
            out.append(f"#{p['id']} {p['key']}: no stop armed yet (armed within "
                       f"{config.GUARD_INTERVAL_SECONDS:g}s of OPEN, when the venue reports a liq price)")
            continue
        for venue in ("aster", "hl"):
            r = st.get(venue)
            if not r:
                out.append(f"#{p['id']} {p['key']} {venue}: none (no liquidation price reported)")
                continue
            ver = f", verified {(now - r['verified']) / 60:.0f}m ago" if r.get("verified") else ""
            liq = f" · liq {r['liq']:g}" if r.get("liq") else ""
            out.append(f"#{p['id']} {p['key']} {venue}: stop {r['trigger']:g} for {r['qty']:g}{liq}{ver}")
    if len(out) == 1:
        out.append("no active positions")
    return "\n".join(out)


async def cmd_simple(conn, cmd: str, args: list[str]) -> str:
    if not args and cmd == "stops":
        return stops_overview(conn)
    if not args:
        return f"usage: /{cmd} ID|SYMBOL" + (" on|off" if cmd == "stops" else " [off]" if cmd == "auto" else "")
    if cmd == "cancel":                                  # a scheduled entry/add for that symbol goes too
        dropped = [k for k in store.kv_prefix(conn, "sched-enter-")
                   if k.split("sched-enter-", 1)[1].upper() in (args[0].upper(), args[0].upper().removesuffix("USDT"))
                   and store.kv_get(conn, k)]
        for k in dropped:
            store.kv_set(conn, k, None)
        if dropped and store.find(conn, args[0]) is None:
            return f"scheduled entry for {args[0].upper()} dropped"
    p = store.find(conn, args[0])
    if p is None:
        return f"no managed position {args[0]} (/orders)"
    if cmd == "cancel":
        return f"#{p['id']}: " + await _queue_and_wait(conn, "cancel", pid=p["id"])
    on = not (len(args) > 1 and args[1].lower() == "off")
    return f"#{p['id']} {p['key']} {cmd}: " + await _queue_and_wait(conn, cmd, pid=p["id"], on=on)


async def cmd_adopt(conn, args: list[str], find_row, rows) -> str:
    pos, kv = _kv_args(args)
    if not pos:
        return "usage: /adopt SYMBOL [maker=hl|aster]"
    row = find_row(rows, pos[0])
    if row is None:
        return f"{pos[0]} isn't a pair listed on both venues"
    maker = kv.get("maker", "").lower() or config.ENTRY_DEFAULT_MAKER
    res = await _queue_and_wait(conn, "adopt", **_pair_args(row), maker=maker, wait_s=15)
    return f"adopt {row['key']}: {res}"


async def cmd_assetmode(conn, args: list[str]) -> str:
    mode = args[0].lower() if args else "status"
    if mode not in ("single", "multi", "status"):
        return "usage: /assetmode [single|multi] — the Aster sub-account's asset mode (no argument: show it)"
    return await _queue_and_wait(conn, "assetmode", wait_s=12, mode=mode)


async def cmd_flatten(conn, args: list[str]) -> str:
    if not args or args[-1] != "YES":
        return "this closes EVERY managed position at market on both venues. Send /flatten YES"
    return await _queue_and_wait(conn, "flatten", wait_s=10)


def _b(x: float | None) -> str:
    return "-" if x is None else f"{x:+.1f}"


def _quad(row: dict | None):
    if not row:
        return None
    g = lambda k: row.get(k, 0)                         # noqa: E731
    return basis.quad(g("aster_bid"), g("aster_ask"), g("hl_bid"), g("hl_ask"), g("hl_mid"), g("hl_tbid"),
                      g("hl_task"))


def entry_view(p, row: dict | None, bstats: dict | None) -> list[str]:
    """A working entry: its floor (the edge every hedged clip must clear), the entry edge now on the route
    it rests on and taking both ways, and that route's 24h p10/p50/p90 — how far off the floor is now and
    whether the pair gets there."""
    d = p["direction"]
    lg = basis.legs(d)
    floor = p["min_edge_bps"] if p["min_edge_bps"] is not None else config.ENTRY_DEFAULT_MIN_EDGE_BPS
    q = _quad(row)
    if p["maker"] == "aster":
        name = "Astmk"
        v = q.get(lg["enter_am"], basis.NAN) if q else basis.NAN
        mk_now = basis.edge(v, "enter", d) if v == v else None
        mk_pc, mk_how = basis.aster_maker_pcts(bstats, d, "enter"), "touch"
    else:
        name = "HLmk"
        mk_now = basis.maker_now(q, d, "enter")[0]
        mk_pc, mk_how = basis.maker_pcts(bstats, d, "enter")
    tt_now = basis.edge(q[lg["enter_tt"]], "enter", d) if q else None
    tt_pc = basis.edge_pcts(((bstats or {}).get(lg["enter_tt"]) or {}).get("24h"), "enter_tt", d)
    out = [f"  entry floor {_b(floor)}bp (each hedged clip must clear it; resting on {p['maker'].upper()})"]
    if q:
        rest_at = floor + config.ENTRY_KEEP_BUFFER_BPS
        gap = ((f" — at/over {_b(rest_at)} (floor {_b(floor)} + {config.ENTRY_KEEP_BUFFER_BPS:g} buffer): would rest"
                if mk_now >= rest_at else
                f" — {rest_at - mk_now:.1f}bp short of {_b(rest_at)} (floor {_b(floor)} + "
                f"{config.ENTRY_KEEP_BUFFER_BPS:g} buffer): not resting, waiting")
               if mk_now is not None else "")
        out.append(f"  entry edge now: {name} {_b(mk_now)} · T/T {_b(tt_now)}bp{gap}")
    else:
        out.append("  entry edge now: no prices (engine snapshot missing)")
    rng = [f"{name} " + ("/".join(_b(x) for x in mk_pc) if mk_pc else "-"),
           "T/T " + ("/".join(_b(x) for x in tt_pc) if tt_pc else "-")]
    out.append(f"  entry edge 24h p10/50/90: {' · '.join(rng)}"
               + (" (HLmk at HL mid: best bid/ask history still building)" if mk_how == "mid" else ""))
    return out


def live_line(lv: dict) -> str:
    """The trader's own report of a working run: the order actually resting on the venue, or why none is."""
    ago = max(0.0, (store.now_ms() - lv["ts_ms"]) / 1000)
    if lv["resting"]:
        rested = (store.now_ms() - lv["since_ms"]) / 1000 if lv.get("since_ms") else 0
        need = f" ≥ {lv['need']:+.1f}" if lv.get("need") is not None else ""
        return (f"▶ LIVE {lv['phase']} order on {lv['venue'].upper()}: {lv['side']} {lv['qty']:g} @ {lv['px']:g}, "
                f"resting {rested:.0f}s · edge {_b(lv['edge'])} (keeps it while{need}) · trader {ago:.0f}s ago")
    return (f"▷ no {lv['phase']} order resting: {lv['why']} · edge {_b(lv['edge'])} · trader {ago:.0f}s ago")


def exit_view(p, row: dict | None, bstats: dict | None, sched: dict | None = None) -> list[str]:
    """Where a position's exit stands, as EDGE (+ = in your favour, same as /exit passive's target): the
    target, the exit edge now on every route — the one this position's passive exit rests on first, which
    is what the target is checked against — and the 24h p10/p50/p90, so you can see how far off the
    target is and whether it is a level the pair reaches."""
    d = p["direction"]
    lg = basis.legs(d)
    q = _quad(row)
    now = {}
    if q:
        am_v = q.get(lg["exit_am"], basis.NAN)
        now = {"T/T": basis.edge(q[lg["exit_tt"]], "exit", d), "HLmk": basis.maker_now(q, d, "exit")[0],
               "Astmk": basis.edge(am_v, "exit", d) if am_v == am_v else None}
    mk_pc, mk_how = basis.maker_pcts(bstats, d, "exit")
    pcs = {"T/T": basis.edge_pcts(((bstats or {}).get(lg["exit_tt"]) or {}).get("24h"), "exit_tt", d),
           "HLmk": mk_pc, "Astmk": basis.aster_maker_pcts(bstats, d, "exit")}
    # The route this position's passive exit rests on (its maker venue): the target is checked against it.
    maker = (sched or {}).get("maker") or p["maker"] if not p["exit_mode"] else p["maker"]
    k = "Astmk" if maker == "aster" else "HLmk"
    other = "HLmk" if k == "Astmk" else "Astmk"
    if not p["exit_mode"] and sched and sched.get("mode") == "passive":
        tgt = sched.get("target")
        target_line = (f"scheduled exit target {_b(tgt)}bp on {k} (not working yet: no order until it starts)"
                       if tgt is not None else "scheduled passive exit at any edge (not working yet)")
    elif p["exit_mode"] == "passive":
        tgt = p["exit_target_bps"]
        target_line = (f"exit target {_b(tgt)}bp on {k} (passive exit resting on {p['maker'].upper()})"
                       if tgt is not None else f"passive exit working at any edge, resting on {p['maker'].upper()}")
    elif p["exit_mode"] == "now":
        tgt, target_line = None, "closing now (taker)"
    else:
        p90 = (pcs["HLmk"] or [None] * 3)[2]
        tgt = None
        target_line = ("no exit target set — the exit alert" + (" and /auto" if p["auto_exit"] else "")
                       + f" watch for the HLmk exit edge at its 24h p90 ({_b(p90)}bp)")
    out = [f"  {target_line}"]
    if now:
        gap = ""
        if tgt is not None and now.get(k) is not None:
            rest_at = tgt + config.ENTRY_KEEP_BUFFER_BPS       # the exit rests only from target + buffer
            short = rest_at - now[k]
            gap = (f" — {k} {short:.1f}bp short of {_b(rest_at)} (target + {config.ENTRY_KEEP_BUFFER_BPS:g} "
                   f"buffer): waiting" if short > 0 else f" — {k} at/over target + buffer: would rest")
            if short > 0 and now.get(other) is not None and now[other] >= rest_at:
                gap += (f"; {other} is {now[other]:+.1f}, over target — /exit {p['id']} cancel, then "
                        f"/exit {p['id']} passive {_b(tgt)} maker={'hl' if other == 'HLmk' else 'aster'}")
        out.append("  exit edge now: " + " · ".join(f"{n} {_b(v)}" + ("bp" if v is not None else "")
                                                     for n, v in now.items()) + gap)
    else:
        out.append("  exit edge now: no prices (engine snapshot missing)")
    rng = [f"{n} " + ("/".join(_b(x) for x in pcs[n]) if pcs[n] else "-") for n in ("T/T", "HLmk", "Astmk")]
    out.append(f"  exit edge 24h p10/50/90: {' · '.join(rng)}"
               + (" (HLmk at HL mid: best bid/ask history still building)" if mk_how == "mid" else ""))
    return out


def cmd_orders(conn, rows: list[dict] | None = None, bstats_all: dict | None = None) -> str:
    """rows: the engine's snapshot rows (prices); bstats_all: basis percentiles per pair."""
    snap_rows = {r["key"]: r for r in (rows or [])}
    rows = store.active(conn)
    try:
        hb = json.loads(config.TRADER_HEARTBEAT_FILE.read_text())
        busy, age = set(hb.get("tasks") or []), time.time() - hb["ts_ms"] / 1000
        live = hb.get("live") or {}
    except (FileNotFoundError, ValueError, KeyError):
        busy, age, live = set(), None, {}
    head = (f"trader: {'OK' if age is not None and age < 30 else 'NOT RUNNING?'}"
            + (f" (heartbeat {age:.0f}s ago)" if age is not None else ""))
    # Only what has an order working: entries (pending/entering) and exits. Positions just sitting OPEN
    # with nothing working are listed by id at the end — /pos shows them.
    working = [p for p in rows if p["state"] in (store.PENDING, store.ENTERING, store.EXITING)
               or p["exit_mode"] or p["id"] in busy or scheduled_exit(conn, p["id"])]
    idle = [p for p in rows if p not in working]
    out = [head]
    for k, s in sorted(store.kv_prefix(conn, "sched-enter-").items()):
        if s:
            a = s["args"]
            out.append(f"⏰ scheduled {'add to #' + str(a['pid']) if s['cmd'] == 'add' else 'entry'} "
                       f"{k.split('sched-enter-', 1)[1]} ${a['notional']:,.0f} a leg at {_when(s['at'])}"
                       + (f" ({_dir(a['direction'])}, maker {a['maker']})" if s["cmd"] == "enter" else ""))
    if not working and len(out) == 1:
        out.append("no entry or exit orders working")
    for p in working:
        lg = store.legs(conn, p["id"])
        d = "S.Ast/L.HL" if p["direction"] > 0 else "L.Ast/S.HL"
        flags = [f"maker {p['maker']}", "stops" if p["stops"] else "no stops"] + (["auto-exit"] if p["auto_exit"] else [])
        work = " ⏳working" if p["id"] in busy else ""
        edge = f" edge {p['entry_edge_bps']:+.1f}bp" if p["entry_edge_bps"] is not None else ""
        out.append(f"#{p['id']} {p['key']} {d} {p['state']}{work}: Aster {lg['aster'].qty:+g} / HL {lg['hl'].qty:+g}"
                   f"{edge} · {', '.join(flags)}")
        sched = scheduled_exit(conn, p["id"])
        if sched:
            tg = sched.get("target")
            out.append(f"  ⏰ scheduled: {'taker exit' if sched['mode'] == 'now' else 'passive exit'}"
                       + (f" target {tg:+g}bp" if tg is not None else "")
                       + (f" on {sched['maker'].upper()}" if sched.get("maker") else "")
                       + f" at {_when(sched['at'])}")
        lv = live.get(str(p["id"]))
        if lv:
            out.append("  " + live_line(lv))
        elif p["id"] in busy:
            out.append("  trader: working (no order report yet)")
        if p["state"] == store.EXITING or p["exit_mode"] or sched:
            out += exit_view(p, snap_rows.get(p["key"]), (bstats_all or {}).get(p["key"]), sched)
        elif p["state"] in (store.PENDING, store.ENTERING):
            out += entry_view(p, snap_rows.get(p["key"]), (bstats_all or {}).get(p["key"]))
    if idle:
        names = ", ".join(f"#{p['id']} {p['key']}" for p in idle)
        out.append(f"open, nothing working: {names} (/pos)")
    if not working:
        return "\n".join(out)
    out.append("▶ LIVE / ▷ = the trader's own report of the order on the venue; 'would rest' lines are from the "
               "engine's last scan (up to a minute old).")
    out.append("edges in bp, + = in your favour (the units /exit passive's target uses). T/T = taker both ways; "
               "HLmk = rest on HL at its best bid/ask, take Aster; Astmk = rest on Aster, take HL's best bid/ask. "
               "Entry + exit edge = the basis P&L.")
    return "\n".join(out)


def hedged_entry(fills, direction: int) -> dict | None:
    """The entry as hedged pairs: replay only entry + unwind fills, each unwind closing the clip it undid
    (LIFO), so coins bought/sold back don't count towards the edge — plus what the unwinds cost."""
    ent = {"aster": store.Leg(), "hl": store.Leg()}
    unw_q = unw_fee = 0.0
    for f in fills:
        if f["phase"] in ("entry", "unwind"):
            ent[f["venue"]].apply(f["qty"], f["price"], f["fee"], lifo=f["phase"] == "unwind")
        if f["phase"] == "unwind":
            unw_q += abs(f["qty"])
            unw_fee += f["fee"]
    ea, eh = ent["aster"], ent["hl"]
    hq = min(abs(ea.qty), abs(eh.qty))
    if not (hq and ea.avg and eh.avg):
        return None
    usd = hq * ea.avg
    price = -(ea.realized + eh.realized)
    cost = price + unw_fee
    return {"qty": hq, "usd": usd, "aster": ea.avg, "hl": eh.avg,
            "edge": am.edge_bps(ea.avg, eh.avg, direction, "enter"), "unwound": unw_q, "unwind_price": price,
            "unwind_fees": unw_fee, "unwind_cost": cost, "unwind_bps": cost / usd * 1e4}


def cmd_fills(conn, args: list[str]) -> str:
    """/fills ID|SYMBOL — every fill of one position on both venues, in order, then the legs, the hedged-pair
    entry edge and where the P&L came from. Default: the position with the most recent fill."""
    if args:
        p = store.find(conn, args[0])
        if p is None and not args[0].isdigit():         # a closed position: the newest one for that symbol
            u = args[0].upper()
            p = conn.execute("SELECT * FROM positions WHERE UPPER(key)=? OR aster_symbol=? OR aster_symbol=? "
                             "ORDER BY id DESC LIMIT 1", (u, u, u + "USDT")).fetchone()
    else:                                               # the position traded most recently (adds included)
        p = conn.execute("SELECT p.* FROM positions p JOIN fills f ON f.position_id=p.id "
                         "ORDER BY f.id DESC LIMIT 1").fetchone() \
            or conn.execute("SELECT * FROM positions ORDER BY id DESC LIMIT 1").fetchone()
    if p is None:
        return f"no position {args[0] if args else ''} (/orders, /trades)".replace("  ", " ")
    fills = conn.execute("SELECT * FROM fills WHERE position_id=? ORDER BY id", (p["id"],)).fetchall()
    d = "S.Ast/L.HL" if p["direction"] > 0 else "L.Ast/S.HL"
    out = [f"#{p['id']} {p['key']} {d} {p['state']} · maker {p['maker']} · {len(fills)} fills"]
    for f in fills:
        t = time.strftime("%d %H:%M:%S", time.gmtime(f["ts"] / 1000))
        mk = "mk" if f["maker"] else "tk"
        out.append(f"{t} {f['venue']:<5} {f['phase']:<6} {f['qty']:>+12g} @ {f['price']:<10g} {mk} fee {f['fee']:.4f}")
    lg = store.legs(conn, p["id"])
    out.append("")
    for v in ("aster", "hl"):
        L = lg[v]
        out.append(f"{v:<5} open {L.qty:+g} @ {L.avg:g} · realised {L.realized:+.2f} · fees {L.fees:.2f}")
    h = hedged_entry(fills, p["direction"])
    if h:
        out.append(f"entry, hedged pairs: {h['qty']:g} (~${h['usd']:,.0f} a leg) @ Aster {h['aster']:g} / "
                   f"HL {h['hl']:g} → {h['edge']:+.1f}bp locked")
        if h["unwound"]:
            out.append(f"unwinds: {h['unwound']:g} unhedged coins bought/sold back, cost ${h['unwind_cost']:.2f} "
                       f"(price ${h['unwind_price']:.2f} + taker fees ${h['unwind_fees']:.2f}) = "
                       f"{h['unwind_bps']:.1f}bp of the hedged $ → net entry {h['edge'] - h['unwind_bps']:+.1f}bp")
    if p["entry_edge_bps"] is not None:
        out.append(f"recorded entry edge {p['entry_edge_bps']:+.1f}bp")
    bal = lg["aster"].qty + lg["hl"].qty
    out.append("hedge: legs match" if abs(bal) < 1e-9 else f"hedge: ⚠️ legs differ by {bal:+g}")
    price = lg["aster"].realized + lg["hl"].realized
    fees = lg["aster"].fees + lg["hl"].fees
    tail = (f"P&L ${p['realized_usd']:+.2f} (price {price:+.2f}, funding {p['funding_usd'] or 0:+.2f}, fees {-fees:+.2f})"
            if p["realized_usd"] is not None else
            f"so far: realised price {price:+.2f} (unwinds and partial closes), fees {-fees:+.2f}; "
            f"open legs and funding: /pos")
    out.append(tail)
    return "\n".join(out)


def cmd_entrystats(conn, args: list[str]) -> str:
    """/entrystats [days] — what entries promised vs achieved, by maker venue: is resting on the thinner,
    wider book worth its bigger quoted edge once fills that get picked off (unwinds) are paid for?"""
    days = float(args[0]) if args and _isnum(args[0]) else 30.0
    since = store.now_ms() - int(days * 86_400_000)
    rows = conn.execute("SELECT * FROM entry_runs WHERE ts >= ? ORDER BY id", (since,)).fetchall()
    if not rows and not conn.execute("SELECT 1 FROM exit_runs WHERE ts >= ? LIMIT 1", (since,)).fetchone():
        return (f"no entry runs recorded in the last {days:g} days (recording started with this version: "
                "every /enter and add from now on is counted)")
    out = [f"entry runs by maker venue, last {days:g}d — bp, + = in your favour; weighted by $ hedged",
           f"{'maker':<6}{'runs':>5}{'hedged':>9}{'quoted':>8}{'achvd':>7}{'unwind':>8}{'net':>7}{'time':>7}"]
    for maker in ("hl", "aster"):
        rs = [r for r in rows if r["maker"] == maker]
        if not rs:
            continue
        usd = sum(r["hedged_usd"] for r in rs)
        qw = [(r["quoted_bps"], r["hedged_usd"]) for r in rs if r["quoted_bps"] is not None and r["hedged_usd"]]
        aw = [(r["achieved_bps"], r["hedged_usd"]) for r in rs if r["achieved_bps"] is not None]
        quoted = sum(x * w for x, w in qw) / sum(w for _, w in qw) if qw else None
        achieved = sum(x * w for x, w in aw) / sum(w for _, w in aw) if aw else None
        unwind_bp = sum(r["unwind_cost_usd"] for r in rs) / usd * 1e4 if usd else 0.0
        net = achieved - unwind_bp if achieved is not None else None
        secs = sorted(r["seconds"] for r in rs)
        med = secs[len(secs) // 2] / 60
        out.append(f"{maker.upper():<6}{len(rs):>5}{'$' + format(usd, ',.0f'):>9}{_b(quoted):>8}{_b(achieved):>7}"
                   f"{_b(-unwind_bp):>8}{_b(net):>7}{med:>6.1f}m")
    out.append("quoted = the edge the resting order showed when placed, over what filled · achvd = the hedged "
               "pairs' edge · unwind = buy-back cost of clips that couldn't be hedged, in bp of $ hedged · "
               "net = achvd + unwind: what the route really delivered · time = median minutes per run.")
    xs = conn.execute("SELECT * FROM exit_runs WHERE ts >= ? ORDER BY id", (since,)).fetchall()
    if xs:
        out += ["", "passive exits by maker venue — quoted = the resting order's edge when placed, achvd = the "
                    "hedged clips' exit edge",
                f"{'maker':<6}{'runs':>5}{'closed':>9}{'quoted':>8}{'achvd':>7}{'bad':>5}{'time':>7}"]
        for maker in ("hl", "aster"):
            rs = [r for r in xs if r["maker"] == maker]
            if not rs:
                continue
            usd = sum(r["usd"] for r in rs)
            qw = [(r["quoted_bps"], r["usd"]) for r in rs if r["quoted_bps"] is not None]
            quoted = sum(x * w for x, w in qw) / sum(w for _, w in qw) if qw else None
            achieved = sum(r["achieved_bps"] * r["usd"] for r in rs) / usd if usd else None
            secs = sorted(r["seconds"] for r in rs)
            out.append(f"{maker.upper():<6}{len(rs):>5}{'$' + format(usd, ',.0f'):>9}{_b(quoted):>8}"
                       f"{_b(achieved):>7}{sum(r['bad_clips'] for r in rs):>5}{secs[len(secs) // 2] / 60:>6.1f}m")
    out.append("")
    out.append("last runs:")
    for r in rows[-8:]:
        t = time.strftime("%d %H:%M", time.gmtime(r["ts"] / 1000))
        out.append(f"{t} #{r['position_id']} {r['key']} maker {r['maker']}: ${r['hedged_usd']:,.0f} hedged, "
                   f"quoted {_b(r['quoted_bps'])} → {_b(r['achieved_bps'])}bp, unwound {r['unwound_qty']:g} "
                   f"(${r['unwind_cost_usd']:.2f}), {r['seconds'] / 60:.1f}m · {r['reason']}")
    return "\n".join(out)


def cmd_trades(conn, args: list[str]) -> str:
    n = int(args[0]) if args and args[0].isdigit() else 10
    rows = conn.execute("SELECT * FROM positions WHERE state IN ('CLOSED','CANCELLED') ORDER BY id DESC LIMIT ?",
                        (n,)).fetchall()
    if not rows:
        return "no closed arbs yet"
    out, tot = [], 0.0
    for p in rows:
        pnl = p["realized_usd"] or 0.0
        tot += pnl
        held = ((p["closed_ms"] or 0) - (p["opened_ms"] or p["created_ms"])) / 3.6e6
        out.append(f"#{p['id']} {p['key']} {p['state']} {held:.0f}h: P&L ${pnl:+.2f} (funding ${p['funding_usd'] or 0:+.2f})"
                   + (f" · {p['note']}" if p["note"] else ""))
    return "\n".join(out + [f"total ${tot:+.2f}"])


def cmd_exitalerts(conn, args: list[str]) -> str:
    """/exitalerts ID|SYMBOL off|on — the 🎯 exit-opportunity, ↘️ funding-turned-against and ⏳/⏰ exit-timing
    alerts for one position (off to hold it). Liquidation and stop alerts stay on."""
    if not args:
        off = [f"#{p['id']} {p['key']}" for p in store.active(conn) if store.kv_get(conn, f"no-exit-alerts-{p['id']}")]
        return "exit-opportunity alerts off for: " + (", ".join(off) if off else "none") + \
            " (/exitalerts ID off|on)"
    p = store.find(conn, args[0])
    if p is None:
        return f"no active position {args[0]} (/orders)"
    on = len(args) > 1 and args[1].lower() == "on"
    store.kv_set(conn, f"no-exit-alerts-{p['id']}", None if on else True)
    if on:
        return f"#{p['id']} {p['key']}: exit-opportunity alerts back ON"
    return (f"#{p['id']} {p['key']}: exit-opportunity (🎯), funding-turned-against (↘️) and exit-timing (⏳/⏰) "
            f"alerts OFF" + (" — and /auto won't fire" if p["auto_exit"] else "")
            + ". Still on: liquidation and stop alerts. "
              f"/exitalerts {p['id']} on to undo.")


def cmd_pnl(conn) -> str:
    """Realised P&L of the arbs the bot closed (and entries that ended flat after unwinds): today, 7 days,
    all time, split into price, funding and fees where known. /equity is the whole account."""
    rows = conn.execute("SELECT * FROM positions WHERE state IN ('CLOSED','CANCELLED') AND realized_usd IS NOT NULL"
                        ).fetchall()
    now = store.now_ms()
    day0 = now - now % 86_400_000
    out = ["realised P&L, closed arbs (UTC days)"]
    for label, since in (("today", day0), ("7 days", now - 7 * 86_400_000), ("all time", 0)):
        rs = [r for r in rows if (r["closed_ms"] or r["created_ms"]) >= since]
        tot = sum(r["realized_usd"] for r in rs)
        fund = sum(r["funding_usd"] or 0 for r in rs)
        closed = sum(r["state"] == "CLOSED" for r in rs)
        out.append(f"{label:<9} ${tot:+,.2f} · funding ${fund:+,.2f}, basis+fees ${tot - fund:+,.2f} · "
                   f"{closed} closed" + (f", {len(rs) - closed} flat entries" if len(rs) > closed else ""))
    open_n = len([p for p in store.active(conn) if p["state"] == store.OPEN])
    out.append(f"{open_n} open (not counted: /pos for their P&L) — /equity for the whole account, /trades per arb")
    return "\n".join(out)


def cmd_remove(conn, args: list[str]) -> str:
    """/remove ID|SYMBOL YES — stop tracking a position closed by hand on the venues. No orders are sent."""
    if not args:
        return "usage: /remove ID|SYMBOL YES — stop tracking a position you closed by hand (no orders sent)"
    p = store.find(conn, args[0])
    if p is None:
        return f"no active position {args[0]} (/orders)"
    if p["state"] in (store.PENDING, store.ENTERING, store.EXITING):
        return f"#{p['id']} {p['key']} is {p['state']}: /cancel {p['id']} first"
    if not (len(args) > 1 and args[-1] == "YES"):
        lg = store.legs(conn, p["id"])
        return (f"#{p['id']} {p['key']}: the bot holds Aster {lg['aster'].qty:+g} / HL {lg['hl'].qty:+g}. "
                f"/remove {p['id']} YES marks it closed WITHOUT trading — only if you closed it on the venues "
                f"yourself (/recon shows what the venues hold)")
    store.update(conn, p["id"], state=store.CLOSED, closed_ms=store.now_ms(), note="removed by hand (/remove)")
    store.journal(conn, f"#{p['id']} {p['key']} removed by hand")
    return f"#{p['id']} {p['key']} no longer tracked (marked closed; no P&L booked — the venues have the truth)"


def cmd_recompute(conn, args: list[str]) -> str:
    """/recompute ID|SYMBOL — re-derive the stored entry edge from the fills (hedged pairs, unwinds LIFO)."""
    if not args:
        return "usage: /recompute ID|SYMBOL"
    p = store.find(conn, args[0])
    if p is None:
        return f"no active position {args[0]} (/orders)"
    fills = conn.execute("SELECT * FROM fills WHERE position_id=? ORDER BY id", (p["id"],)).fetchall()
    h = hedged_entry(fills, p["direction"])
    if h is None:
        return f"#{p['id']} {p['key']}: no hedged entry fills to derive an edge from"
    old = p["entry_edge_bps"]
    lg = store.legs(conn, p["id"])
    note = "" if abs(abs(lg["aster"].qty) - abs(lg["hl"].qty)) < 1e-9 else \
        f"\n⚠️ legs differ: Aster {lg['aster'].qty:+g} / HL {lg['hl'].qty:+g}"
    if old is not None and abs(h["edge"] - old) < 0.05:
        return f"#{p['id']} {p['key']}: entry edge {old:+.1f}bp already matches the fills ({h['qty']:g} hedged){note}"
    store.update(conn, p["id"], entry_edge_bps=h["edge"])
    store.journal(conn, f"#{p['id']} entry edge recomputed {old} -> {h['edge']:.2f}bp (/recompute)")
    return (f"#{p['id']} {p['key']}: entry edge {'?' if old is None else f'{old:+.1f}'} → {h['edge']:+.1f}bp "
            f"from {h['qty']:g} hedged (net of unwinds {h['edge'] - h['unwind_bps']:+.1f}bp){note}")


def managed_line(conn, key: str) -> str | None:
    for p in store.active(conn):
        if p["key"] == key:
            return (f"managed: #{p['id']} {p['state']} · maker {p['maker']} · stops {'on' if p['stops'] else 'off'}"
                    + (" · auto-exit armed" if p["auto_exit"] else ""))
    return None
