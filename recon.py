"""/recon: the bot's books against what the venues actually hold.

For every position the bot tracks, its two legs (from its own fills) next to the venue's position size
and entry price; then any venue position the bot doesn't track. A mismatch means a fill the bot missed
or booked twice, a manual trade, or a liquidation — fix with /recompute, /adopt or /remove.
"""
from __future__ import annotations

import store


def _venue_sizes(aster_rows: list[dict], hl_states: list[dict]) -> tuple[dict, dict]:
    aster = {r["symbol"]: (float(r.get("positionAmt") or 0), float(r.get("entryPrice") or 0)) for r in aster_rows}
    hl = {}
    for cs in hl_states:
        for ap in cs.get("assetPositions", []):
            p = ap["position"]
            if float(p["szi"]):
                hl[p["coin"]] = (float(p["szi"]), float(p.get("entryPx") or 0))
    return aster, hl


def reconcile(conn, aster_rows: list[dict] | None, hl_states: list[dict] | None, step_tol: float = 1e-6) -> str:
    aster, hl = _venue_sizes(aster_rows or [], hl_states or [])
    out = ["bot vs venues — size @ entry (bot entry = its own fills' average)"]
    bad = 0
    seen_a, seen_h = set(), set()
    for p in store.active(conn):
        lg = store.legs(conn, p["id"])
        lines = []
        for venue, book, sym in (("Aster", aster, p["aster_symbol"]), ("HL", hl, p["hl_coin"])):
            mine = lg["aster" if venue == "Aster" else "hl"]
            (seen_a if venue == "Aster" else seen_h).add(sym)
            if (aster_rows is None and venue == "Aster") or (hl_states is None and venue == "HL"):
                lines.append(f"  {venue}: bot {mine.qty:+g} @ {mine.avg:g} · venue not read")
                continue
            vq, vpx = book.get(sym, (0.0, 0.0))
            tol = max(step_tol, abs(mine.qty) * 1e-6)
            ok = abs(vq - mine.qty) <= tol
            bad += not ok
            px = f" @ {vpx:g}" if vq else ""
            diff = "" if ok else f"  ⚠️ off by {vq - mine.qty:+g}"
            lines.append(f"  {venue}: bot {mine.qty:+g} @ {mine.avg:g} · venue {vq:+g}{px}{'  ✅' if ok else diff}")
        out.append(f"#{p['id']} {p['key']} {p['state']}")
        out += lines
    extra = [f"  Aster {s} {q:+g} @ {px:g}" for s, (q, px) in sorted(aster.items()) if s not in seen_a]
    extra += [f"  HL {c} {q:+g} @ {px:g}" for c, (q, px) in sorted(hl.items()) if c not in seen_h]
    if extra:
        out.append("on the venues but not tracked by the bot (/adopt SYMBOL to manage):")
        out += extra
    if len(out) == 1:
        out.append("nothing tracked and nothing open on the venues")
    out.append("all match ✅" if not bad and not extra else
               f"{bad} leg(s) differ, {len(extra)} untracked — /fills ID to see the bot's fills; "
               "/recompute ID, /adopt SYMBOL or /remove ID YES to fix")
    return "\n".join(out)
