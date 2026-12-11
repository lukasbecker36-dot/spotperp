"""Funding-gap stability across every pair listed on both Aster and Lighter.

Same study as scripts/funding_stability.py (Aster vs Hyperliquid), funding_stability_edgex.py and
funding_stability_grvt.py; scoring and report layout are shared, so the numbers are directly comparable.

    gap_h(t) = Aster rate per hour - Lighter rate per hour
    + = short Aster / long Lighter is paid, - = long Aster / short Lighter is paid

Lighter public REST (GET, no auth; unauthenticated IPs get ~60 requests/minute): https://mainnet.zklighter.elliot.ai
    /api/v1/orderBookDetails   order_book_details[]: symbol, market_id, market_type (perp), status,
                               funding_premium_multiplier (100 crypto, 50 RWA, 1 pre-IPO),
                               daily_quote_token_volume
    /api/v1/fundings           market_id, resolution=1h, start_timestamp / end_timestamp (s or ms), count_back;
                               <= 750 rows per call; rows {timestamp (s), rate, direction}: `rate` is UNSIGNED
                               percent per hour (baseline 0.0012 = 0.01%/8h), direction "long" = longs pay
                               (positive), "short" = shorts pay (negative). Funding settles hourly.

    python scripts/funding_stability_lighter.py all --days 30    # -> output/funding_stability_lighter/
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

_spec = importlib.util.spec_from_file_location("funding_stability_edgex", ROOT / "scripts" / "funding_stability_edgex.py")
fse = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fse)

OUT = ROOT / "output" / "funding_stability_lighter"
LIGHTER_BASE = "https://mainnet.zklighter.elliot.ai/api/v1"
ROUND_TRIP_BPS = fse.ROUND_TRIP_BPS
CRYPTO_MULT = 100
# RWA markets that Aster lists as coin (not stock/ETF) perps; any other RWA <-> Aster-coin match is a name clash
# (e.g. Lighter BB = BlackBerry, Aster BBUSDT = BounceBit).
COMMODITIES = {"XAU", "XAG", "XPT", "XPD", "XCU", "NATGAS", "WTI", "BRENTOIL", "WHEAT"}


def match_pairs(aster_symbols: dict[str, dict], books: list[dict]) -> list[dict]:
    out = []
    for b in books:
        if b.get("market_type") != "perp" or b.get("status") != "active":
            continue
        base = b.get("symbol") or ""
        sym = base + "USDT"
        info = aster_symbols.get(sym)
        if info is None:
            continue
        crypto = int(b.get("funding_premium_multiplier") or CRYPTO_MULT) == CRYPTO_MULT
        if crypto and info["stock"]:
            continue
        if not crypto and not info["stock"] and base not in COMMODITIES:
            continue
        out.append({"key": base, "aster_symbol": sym, "market_id": int(b["market_id"]),
                    "kind": "stock" if info["stock"] else "coin", "lighter_interval_h": 1.0,
                    "lighter_vol": float(b.get("daily_quote_token_volume") or 0)})
    return out


def parse_fundings(rows: list[dict]) -> list[tuple[int, float, float]]:
    """Lighter fundings -> [(settle_ms, signed decimal rate per hour, 1.0)]; + = longs pay."""
    out = []
    for r in rows:
        rate = float(r["rate"]) / 100
        if r.get("direction") == "short":
            rate = -rate
        t = int(r["timestamp"])
        out.append((t * 1000 if t < 10_000_000_000 else t, rate, 1.0))
    return out


async def _get(s, path: str, **params):
    from venues import VenueError, _get_json
    d = await _get_json(s, f"{LIGHTER_BASE}/{path}", params={k: str(v) for k, v in params.items()} or None, tries=4)
    if not isinstance(d, dict) or d.get("code") != 200:
        raise VenueError(f"Lighter {path}: {str(d)[:200]}")
    return d


async def lighter_history(s, market_id: int, start_ms: int, end_ms: int) -> list[tuple[int, float, float]]:
    out, end = [], end_ms // 1000
    for _ in range(10):                                  # 750 rows per call = ~31 days of hourly prints
        d = await _get(s, "fundings", market_id=market_id, resolution="1h", start_timestamp=start_ms // 1000,
                       end_timestamp=end, count_back=0)
        rows = parse_fundings(d.get("fundings") or [])
        new = [x for x in rows if x not in out]
        out += new
        if len(rows) < 750 or not new:
            break
        end = min(t for t, _, _ in rows) // 1000 - 1
        if end * 1000 <= start_ms:
            break
        await asyncio.sleep(1.1)
    return sorted({x for x in out if start_ms <= x[0] < end_ms})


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
        books = (await _get(s, "orderBookDetails")).get("order_book_details") or []
        pairs = match_pairs(syms, books)
        out = {"start_ms": start, "fetched_ms": now, "pairs": []}
        print(f"{len(pairs)} pairs ({sum(1 for b in books if b.get('market_type') == 'perp')} Lighter perps)", flush=True)
        for i, p in enumerate(pairs):
            try:
                ah = await aster.funding_history(p["aster_symbol"], start)
                lh = await lighter_history(s, p["market_id"], start, now)
            except VenueError as e:
                print(f"  {p['key']}: {e}", flush=True)
                continue
            out["pairs"].append({**p, "interval_h": intervals.get(p["aster_symbol"], 8.0), "aster": ah,
                                 "lighter": lh, "aster_vol": a_vol.get(p["aster_symbol"], 0.0)})
            if i % 10 == 0:
                print(f"  {i + 1}/{len(pairs)} {p['key']}", flush=True)
            await asyncio.sleep(1.1)                     # unauthenticated Lighter budget ~60 requests/minute
    return out


def report(raw: dict, round_trip_bps: float = ROUND_TRIP_BPS) -> tuple[str, list[dict]]:
    return fse.report(raw, round_trip_bps, venue="Lighter", key="lighter")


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
