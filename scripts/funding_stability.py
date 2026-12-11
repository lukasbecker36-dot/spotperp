"""Funding-gap stability across every pair listed on both Aster and Hyperliquid.

Which names have a gap you can actually HOLD and collect, and which flash big numbers on /screen but flip
too fast to monetise? Fetches N days of funding prints on both venues (public endpoints, no keys), builds an
hourly gap series per pair, and scores it:

    gap_h(t) = Aster rate per hour (each settlement spread over its 4h/8h interval) - HL hourly rate
    + = short Aster / long HL is paid, - = long Aster / short HL is paid

    mean %/yr        the average gap, in the direction it favours (d)
    efficiency       |sum of gap| / sum of |gap|: 1 = never against you, 0 = pure noise
    days right       share of UTC days whose average gap is on d's side
    flips/30d        sign changes of the 24h rolling gap
    top5% share      share of the favourable carry earned in the best 5% of hours (spike-driven if high)
    capture %/yr     a simple, realistic strategy: in while the trailing 24h and 72h gaps agree in sign
                     (the bot's rule), out when they don't; pays ROUND_TRIP_BPS per round trip; earns the
                     NEXT hour's gap (no look-ahead)
    peak 24h %/yr    the largest trailing-24h gap seen: what /screen would have shown at its most tempting

    python scripts/funding_stability.py fetch --days 30      # -> output/funding_stability/raw.json.gz
    python scripts/funding_stability.py report              # -> report.md + pairs.csv
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

H = 3_600_000
OUT = Path(__file__).resolve().parent.parent / "output" / "funding_stability"
ROUND_TRIP_BPS = 40.0        # fees ~16bp + typical spreads/basis slippage on these names
HELD = ["UMA", "FET", "APE", "INIT", "XAI", "CC", "ACE", "AERO"]


# ── fetch ──

async def fetch(days: float) -> dict:
    import aiohttp
    import config
    import funding_arb as fa
    from venues import Aster, Hyperliquid, VenueError

    start = int(time.time() * 1000) - int(days * 86_400_000)
    async with aiohttp.ClientSession() as s:
        aster, hl = Aster(s), Hyperliquid(s)
        syms = await aster.symbols()
        intervals = await aster.funding_intervals()
        universe, hl_vol = {}, {}
        for dex in config.HL_DEXES:
            mk = await hl.markets(dex)
            universe[dex] = [m["name"] for m in mk]
            hl_vol.update({m["name"]: m["vol"] for m in mk})
        pairs = fa.match_pairs(syms, universe)
        a_vol = await aster.volumes()
        out = {"start_ms": start, "fetched_ms": int(time.time() * 1000), "pairs": []}
        print(f"{len(pairs)} pairs", flush=True)
        for i, p in enumerate(pairs):
            try:
                ah = await aster.funding_history(p.aster_symbol, start)
                hh = await hl.funding_history(p.hl_coin, start)
            except VenueError as e:
                print(f"  {p.key}: {e}", flush=True)
                continue
            out["pairs"].append({"key": p.key, "aster_symbol": p.aster_symbol, "kind": p.kind,
                                 "interval_h": intervals.get(p.aster_symbol, 8.0), "aster": ah, "hl": hh,
                                 "aster_vol": a_vol.get(p.aster_symbol, 0.0), "hl_vol": hl_vol.get(p.hl_coin, 0.0)})
            if i % 10 == 0:
                print(f"  {i + 1}/{len(pairs)} {p.key}", flush=True)
            await asyncio.sleep(1.5)                     # HL /info weight: keep well under the per-minute limit
    return out


# ── analysis (pure) ──

def hourly_gap(aster: list, hl: list, interval_h: float, start_ms: int, end_ms: int) -> list[float | None]:
    """Gap per hour on an hourly grid [start, end): Aster's settlement at T covers (T - interval, T]."""
    n = max(0, (end_ms - start_ms) // H)
    a = [None] * n
    pts = sorted(aster)
    for k, (t, r) in enumerate(pts):
        iv = interval_h
        if k > 0:                                        # the actual spacing, if the interval changed
            iv = max(1.0, min(8.0, round((t - pts[k - 1][0]) / H)))
        per_h = r / iv
        for j in range(int(iv)):
            idx = (t - (j + 1) * H - start_ms) // H
            if 0 <= idx < n:
                a[idx] = per_h
    h = [None] * n
    for t, r in hl:
        idx = (t - H - start_ms) // H                    # HL's print at t pays the hour before it
        if 0 <= idx < n:
            h[idx] = r
    return [x - y if x is not None and y is not None else None for x, y in zip(a, h)]


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def analyse(g: list[float | None], round_trip_bps: float = ROUND_TRIP_BPS) -> dict | None:
    v = [x for x in g if x is not None]
    if len(v) < 24 * 5:
        return None
    m = sum(v) / len(v)
    d = 1 if m >= 0 else -1
    yr = 8760 * 100                                      # per-hour rate -> %/yr
    eff = abs(sum(v)) / sum(abs(x) for x in v) if any(v) else 0.0
    hours_right = sum(1 for x in v if x * d > 0) / len(v)
    days = [_mean(g[i:i + 24]) for i in range(0, len(g) - 23, 24)]
    days = [x for x in days if x is not None]
    days_right = sum(1 for x in days if x * d > 0) / len(days) if days else 0.0
    roll = [(_mean(g[i - 24:i]) if i >= 24 else None) for i in range(len(g) + 1)]
    roll72 = [(_mean(g[i - 72:i]) if i >= 72 else None) for i in range(len(g) + 1)]
    signs = [1 if x > 0 else -1 for x in roll if x is not None and x != 0]
    flips = sum(1 for a, b in zip(signs, signs[1:]) if a != b)
    span_days = len(g) / 24
    good = sorted((x * d for x in v if x * d > 0), reverse=True)
    top5 = sum(good[:max(1, len(v) // 20)]) / sum(good) if good else 0.0
    peak = max((abs(x) for x in roll if x is not None), default=0.0)
    # Capture: in (direction s) while the trailing 24h and 72h gaps agree; earn the next hour's gap.
    pos, pnl, trips = 0, 0.0, 0
    for i in range(len(g)):
        r24, r72 = roll[i], roll72[i]
        want = 0
        if r24 is not None and r72 is not None and r24 * r72 > 0:
            want = 1 if r24 > 0 else -1
        if want != pos:
            if pos != 0:
                trips += 1
            pos = want
        if pos and g[i] is not None:
            pnl += g[i] * pos
    if pos:
        trips += 1
    capture_bps = pnl * 1e4 - trips * round_trip_bps
    return {"dir": d, "mean_apr": abs(m) * yr, "eff": eff, "hours_right": hours_right, "days_right": days_right,
            "flips_30d": flips * 30 / span_days, "top5": top5, "peak24_apr": peak * yr,
            "capture_apr": capture_bps / 1e4 / span_days * 365 * 100, "trips": trips,
            "worst_day_apr": min((x * d for x in days), default=0.0) * yr, "days": span_days}


def classify(a: dict, aster_vol: float) -> str:
    if (a["mean_apr"] >= 20 and a["eff"] >= 0.6 and a["days_right"] >= 0.75 and a["capture_apr"] >= 10
            and aster_vol >= 100_000):
        return "STABLE"
    if a["peak24_apr"] >= 80 and (a["eff"] < 0.35 or a["capture_apr"] <= 0 or a["top5"] >= 0.5
                                  or aster_vol < 50_000):
        return "AVOID"
    return ""


def _why_avoid(a: dict, aster_vol: float) -> str:
    w = []
    if a["eff"] < 0.35:
        w.append(f"flips (eff {a['eff']:.2f}, {a['flips_30d']:.0f} flips/30d)")
    if a["capture_apr"] <= 0:
        w.append(f"rule-based capture {a['capture_apr']:+.0f}%/yr")
    if a["top5"] >= 0.5:
        w.append(f"spike-driven ({a['top5']:.0%} of carry in 5% of hours)")
    if aster_vol < 50_000:
        w.append(f"Aster volume ${aster_vol / 1e3:.0f}k")
    return "; ".join(w)


def report(raw: dict, round_trip_bps: float = ROUND_TRIP_BPS) -> tuple[str, list[dict]]:
    end = raw["fetched_ms"] - raw["fetched_ms"] % H
    start = raw["start_ms"] - raw["start_ms"] % H + H
    rows = []
    for p in raw["pairs"]:
        g = hourly_gap(p["aster"], p["hl"], p["interval_h"], start, end)
        a = analyse(g, round_trip_bps)
        if a is None:
            continue
        last24 = _mean(g[-24:])
        rows.append({"key": p["key"], "kind": p["kind"], "interval_h": p["interval_h"], **a,
                     "now24_apr": (last24 or 0) * 876000, "aster_vol": p["aster_vol"], "hl_vol": p["hl_vol"],
                     "class": classify(a, p["aster_vol"])})
    days = (end - start) / 86_400_000
    side = {1: "S.Ast/L.HL", -1: "L.Ast/S.HL"}

    def line(r):
        return (f"| {r['key']} | {side[r['dir']]} | {r['mean_apr']:.0f} | {r['capture_apr']:+.0f} | {r['eff']:.2f} | "
                f"{r['days_right']:.0%} | {r['flips_30d']:.0f} | {r['top5']:.0%} | {r['peak24_apr']:.0f} | "
                f"{r['now24_apr']:+.0f} | {r['interval_h']:g}h | ${r['aster_vol'] / 1e3:,.0f}k |")
    hdr = ("| pair | side | mean %/yr | capture %/yr | eff | days right | flips/30d | top5% | peak 24h %/yr | "
           "last 24h %/yr | Aster int | Aster vol |\n|---|---|---|---|---|---|---|---|---|---|---|---|")
    stable = sorted((r for r in rows if r["class"] == "STABLE"), key=lambda r: -r["capture_apr"])
    avoid = sorted((r for r in rows if r["class"] == "AVOID"), key=lambda r: -r["peak24_apr"])
    best = sorted(rows, key=lambda r: -r["capture_apr"])[:25]
    held = [r for r in rows if r["key"] in HELD]
    md = [f"# Funding-gap stability, Aster vs Hyperliquid — {days:.0f} days to "
          f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(end / 1000))}",
          "",
          f"{len(rows)} pairs with enough history. Gap = Aster − HL funding per hour, annualised; side = the "
          f"side the {days:.0f}-day average favours. capture = a rule-based strategy (in while the trailing "
          f"24h and 72h gaps agree, out when they don't, {round_trip_bps:g}bp per round trip, earning the next "
          f"hour) — what holding it would actually have made. eff = |net| / gross: 1 never against you. "
          f"top5% = share of the favourable carry earned in the best 5% of hours.",
          "",
          f"## Stable — hold-able carry ({len(stable)})",
          "mean ≥20%/yr, eff ≥0.6, ≥75% of days on the right side, capture ≥10%/yr, Aster volume ≥$100k.",
          "", hdr] + [line(r) for r in stable] + [
          "", f"## Looks attractive — avoid ({len(avoid)})",
          "peak trailing-24h gap ≥80%/yr (it will top /screen at times) but flips, spikes or can't be traded.",
          "", "| pair | why | peak 24h %/yr | capture %/yr |\n|---|---|---|---|"] + [
          f"| {r['key']} | {_why_avoid(r, r['aster_vol'])} | {r['peak24_apr']:.0f} | {r['capture_apr']:+.0f} |"
          for r in avoid] + [
          "", "## Best 25 by rule-based capture", "", hdr] + [line(r) for r in best] + [
          "", "## Names you've traded", "", hdr] + [line(r) for r in held]
    return "\n".join(md) + "\n", rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch", "report", "all"])
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--round-trip-bps", type=float, default=ROUND_TRIP_BPS)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    raw_path = OUT / "raw.json.gz"
    if a.cmd in ("fetch", "all"):
        raw = asyncio.run(fetch(a.days))
        with gzip.open(raw_path, "wt") as f:
            json.dump(raw, f)
    if a.cmd in ("report", "all"):
        with gzip.open(raw_path, "rt") as f:
            raw = json.load(f)
        md, rows = report(raw, a.round_trip_bps)
        (OUT / "report.md").write_text(md)
        with open(OUT / "pairs.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["key"])
            w.writeheader()
            for r in rows:
                w.writerow({k: (round(v, 4) if isinstance(v, float) and math.isfinite(v) else v) for k, v in r.items()})
        print(md)


if __name__ == "__main__":
    main()
