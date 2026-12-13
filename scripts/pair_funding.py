"""Funding history for one pair on both venues, as JSON (for a closer look than the 30-day study).

    python scripts/pair_funding.py ASTER --days 30   # -> output/pair_funding/ASTER.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main(key: str, days: float) -> None:
    import aiohttp
    import config
    import funding_arb as fa
    from venues import Aster, Hyperliquid

    start = int(time.time() * 1000) - int(days * 86_400_000)
    async with aiohttp.ClientSession() as s:
        aster, hl = Aster(s), Hyperliquid(s)
        syms = await aster.symbols()
        universe = {dex: [m["name"] for m in await hl.markets(dex)] for dex in config.HL_DEXES}
        p = next(x for x in fa.match_pairs(syms, universe) if x.key.upper() == key.upper())
        intervals = await aster.funding_intervals()
        prem = await aster.premium()
        mk = {m["name"]: m for m in await hl.markets("")}
        out = {"key": p.key, "aster_symbol": p.aster_symbol, "fetched_ms": int(time.time() * 1000),
               "interval_h": intervals.get(p.aster_symbol, 8.0),
               "aster_now": prem.get(p.aster_symbol), "hl_now": mk.get(p.hl_coin, {}).get("funding"),
               "aster": await aster.funding_history(p.aster_symbol, start),
               "hl": await hl.funding_history(p.hl_coin, start)}
    d = Path(__file__).resolve().parent.parent / "output" / "pair_funding"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{p.key}.json").write_text(json.dumps(out))
    print(f"{len(out['aster'])} Aster prints, {len(out['hl'])} HL prints -> {d / (p.key + '.json')}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("key")
    ap.add_argument("--days", type=float, default=30)
    a = ap.parse_args()
    asyncio.run(main(a.key, a.days))
