"""Funding-gap stability across every pair listed on both Aster and edgeX.

Same study as scripts/funding_stability.py (Aster vs Hyperliquid), with edgeX as the second leg. The scoring
(analyse / classify) is imported from that script unchanged, so the numbers are directly comparable.

    gap_h(t) = Aster rate per hour - edgeX rate per hour (each settlement spread over its 4h/8h interval)
    + = short Aster / long edgeX is paid, - = long Aster / short edgeX is paid

edgeX public REST (no keys): https://edgex-prod-v2.edgex.exchange
    /api/v2/public/meta/getMetaData                 contractList: contractId, contractName (BASE+USDC), isStock,
                                                    enableTrade, fundingRateIntervalMin
    /api/v2/public/funding/getFundingRatePage       contractId, size<=100, filterSettlementFundingRate=true,
                                                    filterBeginTimeInclusive / filterEndTimeExclusive (ms),
                                                    offsetData=<nextPageOffsetData>; newest first; fundingRate is
                                                    per settlement interval, positive = longs pay
    /api/v2/public/quote/getTicker?contractId=      value = 24h quote volume (USDC)

    python scripts/funding_stability_edgex.py all --days 30   # -> output/funding_stability_edgex/
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import importlib.util
import json
import math
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("funding_stability", ROOT / "scripts" / "funding_stability.py")
fs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fs)

H = fs.H
OUT = ROOT / "output" / "funding_stability_edgex"
EDGEX_BASE = "https://edgex-prod-v2.edgex.exchange"
ROUND_TRIP_BPS = fs.ROUND_TRIP_BPS
HELD = fs.HELD


# ── pure helpers ──

def match_pairs(aster_symbols: dict[str, dict], contracts: list[dict]) -> list[dict]:
    """Pair edgeX BASE+USDC contracts with Aster BASE+USDT perps of the same kind (coin vs stock/ETF)."""
    out = []
    for c in contracts:
        name = c.get("contractName") or ""
        if not c.get("enableTrade") or not name.endswith("USDC"):
            continue
        base = name[:-4]
        sym = base + "USDT"
        info = aster_symbols.get(sym)
        if info is None or bool(info["stock"]) != bool(c.get("isStock")):
            continue
        out.append({"key": base, "aster_symbol": sym, "contract_id": str(c["contractId"]),
                    "kind": "stock" if info["stock"] else "coin",
                    "edgex_interval_h": float(c.get("fundingRateIntervalMin") or 240) / 60})
    return out


def hourly_prints(settlements: list[tuple[int, float, float]]) -> list[tuple[int, float]]:
    """edgeX settlements [(time_ms, rate per interval, interval_h)] -> hourly prints [(t, rate per hour)] in
    the shape hourly_gap() expects for its second leg (a print at t pays the hour before t)."""
    out = []
    for t, r, iv in settlements:
        n = max(1, int(round(iv)))
        out += [(t - j * H, r / n) for j in range(n)]
    return sorted(out)


# ── fetch ──

async def _edgex(s, path: str, **params):
    from venues import VenueError, _get_json
    d = await _get_json(s, EDGEX_BASE + path, params={k: str(v) for k, v in params.items()} or None)
    if not isinstance(d, dict) or d.get("code") != "SUCCESS":
        raise VenueError(f"edgeX {path}: {str(d)[:200]}")
    return d["data"]


async def edgex_history(s, contract_id: str, start_ms: int, end_ms: int) -> list[tuple[int, float, float]]:
    out, offset = [], ""
    for _ in range(20):
        p = {"contractId": contract_id, "size": 100, "filterSettlementFundingRate": "true",
             "filterBeginTimeInclusive": start_ms, "filterEndTimeExclusive": end_ms}
        if offset:
            p["offsetData"] = offset
        d = await _edgex(s, "/api/v2/public/funding/getFundingRatePage", **p)
        rows = d.get("dataList") or []
        out += [(int(r["fundingTime"]), float(r["fundingRate"]), float(r.get("fundingRateIntervalMin") or 240) / 60)
                for r in rows if r.get("isSettlement", True)]
        offset = d.get("nextPageOffsetData") or ""
        if not offset or len(rows) < 100:
            break
        await asyncio.sleep(0.2)
    return sorted(set(out))


async def fetch(days: float) -> dict:
    import aiohttp
    from venues import Aster, VenueError

    now = int(time.time() * 1000)
    start = now - int(days * 86_400_000)
    async with aiohttp.ClientSession(trust_env=True) as s:     # honour HTTPS_PROXY where one is set
        aster = Aster(s)
        syms = await aster.symbols()
        intervals = await aster.funding_intervals()
        a_vol = await aster.volumes()
        meta = await _edgex(s, "/api/v2/public/meta/getMetaData")
        pairs = match_pairs(syms, meta.get("contractList") or [])
        out = {"start_ms": start, "fetched_ms": now, "pairs": []}
        print(f"{len(pairs)} pairs ({len(meta.get('contractList') or [])} edgeX contracts)", flush=True)
        for i, p in enumerate(pairs):
            try:
                ah = await aster.funding_history(p["aster_symbol"], start)
                eh = await edgex_history(s, p["contract_id"], start, now)
                tk = await _edgex(s, "/api/v2/public/quote/getTicker", contractId=p["contract_id"])
            except VenueError as e:
                print(f"  {p['key']}: {e}", flush=True)
                continue
            e_vol = float(tk[0].get("value") or 0) if tk else 0.0
            out["pairs"].append({**p, "interval_h": intervals.get(p["aster_symbol"], 8.0), "aster": ah,
                                 "edgex": eh, "aster_vol": a_vol.get(p["aster_symbol"], 0.0), "edgex_vol": e_vol})
            if i % 10 == 0:
                print(f"  {i + 1}/{len(pairs)} {p['key']}", flush=True)
            await asyncio.sleep(0.3)
    return out


# ── report ──

def classify(a: dict, aster_vol: float, other_vol: float) -> str:
    return fs.classify(a, min(aster_vol, other_vol))


def _why_avoid(a: dict, aster_vol: float, other_vol: float, venue: str = "edgeX") -> str:
    w = [x for x in fs._why_avoid(a, 1e18).split("; ") if x]
    if aster_vol < 50_000:
        w.append(f"Aster volume ${aster_vol / 1e3:.0f}k")
    if other_vol < 50_000:
        w.append(f"{venue} volume ${other_vol / 1e3:.0f}k")
    return "; ".join(w)


def report(raw: dict, round_trip_bps: float = ROUND_TRIP_BPS, venue: str = "edgeX",
           key: str = "edgex") -> tuple[str, list[dict]]:
    """Aster vs `venue`; each raw pair holds `key` = [(settle_ms, rate per interval, interval_h)] and `key`_vol.
    Shared with scripts/funding_stability_grvt.py."""
    end = raw["fetched_ms"] - raw["fetched_ms"] % H
    start = raw["start_ms"] - raw["start_ms"] % H + H
    rows = []
    for p in raw["pairs"]:
        g = fs.hourly_gap(p["aster"], hourly_prints(p[key]), p["interval_h"], start, end)
        a = fs.analyse(g, round_trip_bps)
        if a is None:
            continue
        last24 = fs._mean(g[-24:])
        rows.append({"key": p["key"], "kind": p["kind"], "interval_h": p["interval_h"],
                     f"{key}_interval_h": p[f"{key}_interval_h"], **a, "now24_apr": (last24 or 0) * 876000,
                     "aster_vol": p["aster_vol"], f"{key}_vol": p[f"{key}_vol"],
                     "class": classify(a, p["aster_vol"], p[f"{key}_vol"])})
    days = (end - start) / 86_400_000
    side = {1: f"S.Ast/L.{venue}", -1: f"L.Ast/S.{venue}"}

    def line(r):
        return (f"| {r['key']} | {side[r['dir']]} | {r['mean_apr']:.0f} | {r['capture_apr']:+.0f} | {r['eff']:.2f} | "
                f"{r['days_right']:.0%} | {r['flips_30d']:.0f} | {r['top5']:.0%} | {r['peak24_apr']:.0f} | "
                f"{r['now24_apr']:+.0f} | {r['interval_h']:g}h | ${r['aster_vol'] / 1e3:,.0f}k | "
                f"${r[key + '_vol'] / 1e3:,.0f}k |")
    hdr = ("| pair | side | mean %/yr | capture %/yr | eff | days right | flips/30d | top5% | peak 24h %/yr | "
           f"last 24h %/yr | Aster int | Aster vol | {venue} vol |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    stable = sorted((r for r in rows if r["class"] == "STABLE"), key=lambda r: -r["capture_apr"])
    avoid = sorted((r for r in rows if r["class"] == "AVOID"), key=lambda r: -r["peak24_apr"])
    best = sorted(rows, key=lambda r: -r["capture_apr"])[:25]
    held = [r for r in rows if r["key"] in HELD]
    md = [f"# Funding-gap stability, Aster vs {venue} — {days:.0f} days to "
          f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(end / 1000))}",
          "",
          f"{len(rows)} pairs with enough history. Gap = Aster − {venue} funding per hour, annualised (each "
          f"settlement is spread over its own interval); side = the side the {days:.0f}-day average "
          f"favours. capture = a rule-based strategy (in while the trailing 24h and 72h gaps agree, out when they "
          f"don't, {round_trip_bps:g}bp per round trip, earning the next hour) — what holding it would actually "
          f"have made. eff = |net| / gross: 1 never against you. top5% = share of the favourable carry earned in "
          f"the best 5% of hours. Volumes are 24h quote volume at fetch time.",
          "",
          f"## Stable — hold-able carry ({len(stable)})",
          "mean ≥20%/yr, eff ≥0.6, ≥75% of days on the right side, capture ≥10%/yr, volume ≥$100k on both venues.",
          "", hdr] + [line(r) for r in stable] + [
          "", f"## Looks attractive — avoid ({len(avoid)})",
          "peak trailing-24h gap ≥80%/yr but flips, spikes or can't be traded (either venue <$50k volume).",
          "", "| pair | why | peak 24h %/yr | capture %/yr |\n|---|---|---|---|"] + [
          f"| {r['key']} | {_why_avoid(r, r['aster_vol'], r[key + '_vol'], venue)} | {r['peak24_apr']:.0f} | "
          f"{r['capture_apr']:+.0f} |" for r in avoid] + [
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
