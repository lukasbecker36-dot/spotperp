"""Funding-gap stability across every pair listed on both Aster and GRVT.

Same study as scripts/funding_stability.py (Aster vs Hyperliquid) and scripts/funding_stability_edgex.py, with
GRVT as the second leg; scoring and report layout are shared, so the numbers are directly comparable.

    gap_h(t) = Aster rate per hour - GRVT rate per hour (each settlement spread over its 4h/8h interval)
    + = short Aster / long GRVT is paid, - = long Aster / short GRVT is paid

GRVT public market data (POST, JSON body, no auth): https://market-data.grvt.io
    full/v1/all_instruments  {"is_active": true, "kinds": ["PERPETUAL"]} -> instrument (BASE_USDT_Perp), base,
                             asset_class (CRYPTO / EQUITY / COMMODITY), funding_interval_hours
    full/v1/funding          {"instrument", "start_time", "end_time" (unix ns), "limit" <= 1000, "cursor"};
                             newest first, `next` cursor; funding_rate is in PERCENT per settlement interval
                             (baseline 0.01 on 8h names, 0.005 on 4h names); positive = longs pay
    full/v1/ticker           {"instrument"} -> buy_volume_24h_q + sell_volume_24h_q = 24h quote volume

    python scripts/funding_stability_grvt.py all --days 30    # -> output/funding_stability_grvt/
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

OUT = ROOT / "output" / "funding_stability_grvt"
GRVT_BASE = "https://market-data.grvt.io/full/v1"
ROUND_TRIP_BPS = fse.ROUND_TRIP_BPS
GRVT_TO_ASTER_BASE = {"KPEPE": "1000PEPE", "KBONK": "1000BONK", "KSHIB": "1000SHIB"}


def match_pairs(aster_symbols: dict[str, dict], instruments: list[dict]) -> list[dict]:
    """Pair GRVT BASE_USDT_Perp with Aster BASE+USDT of the same kind (EQUITY <-> Aster stock/ETF perps)."""
    out = []
    for ins in instruments:
        if ins.get("kind") != "PERPETUAL" or ins.get("status", "ACTIVE") != "ACTIVE":
            continue
        base = ins.get("base") or ""
        sym = GRVT_TO_ASTER_BASE.get(base, base) + "USDT"
        info = aster_symbols.get(sym)
        stock = ins.get("asset_class") == "EQUITY"
        if info is None or bool(info["stock"]) != stock:
            continue
        out.append({"key": base, "aster_symbol": sym, "instrument": ins["instrument"],
                    "kind": "stock" if stock else "coin",
                    "grvt_interval_h": float(ins.get("funding_interval_hours") or 8)})
    return out


def parse_funding(rows: list[dict], default_iv: float) -> list[tuple[int, float, float]]:
    """GRVT funding rows -> [(settle_ms, decimal rate per interval, interval_h)]."""
    return [(int(r["funding_time"]) // 1_000_000, float(r["funding_rate"]) / 100,
             float(r.get("funding_interval_hours") or default_iv)) for r in rows]


async def _post(s, path: str, body: dict):
    from venues import VenueError
    import aiohttp
    for k in range(4):
        try:
            async with s.post(f"{GRVT_BASE}/{path}", json=body, timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 429 or r.status >= 500:
                    raise VenueError(f"HTTP {r.status}")
                if r.status != 200:
                    raise VenueError(f"HTTP {r.status}: {(await r.text())[:200]}")
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, VenueError) as e:
            if k == 3:
                raise VenueError(f"GRVT {path}: {e}") from e
            await asyncio.sleep(2 * (k + 1))


async def grvt_history(s, instrument: str, start_ms: int, end_ms: int, iv: float) -> list[tuple[int, float, float]]:
    out, cursor = [], ""
    for _ in range(20):
        d = await _post(s, "funding", {"instrument": instrument, "start_time": str(start_ms * 1_000_000),
                                       "end_time": str(end_ms * 1_000_000), "limit": 1000, "cursor": cursor})
        rows = d.get("result") or []
        out += parse_funding(rows, iv)
        cursor = d.get("next") or ""
        if not cursor or not rows or min(t for t, _, _ in out) <= start_ms:
            break
        await asyncio.sleep(0.2)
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
        inst = (await _post(s, "all_instruments", {"is_active": True, "kinds": ["PERPETUAL"]})).get("result") or []
        pairs = match_pairs(syms, inst)
        out = {"start_ms": start, "fetched_ms": now, "pairs": []}
        print(f"{len(pairs)} pairs ({len(inst)} GRVT perps)", flush=True)
        for i, p in enumerate(pairs):
            try:
                ah = await aster.funding_history(p["aster_symbol"], start)
                gh = await grvt_history(s, p["instrument"], start, now, p["grvt_interval_h"])
                tk = (await _post(s, "ticker", {"instrument": p["instrument"]})).get("result") or {}
            except VenueError as e:
                print(f"  {p['key']}: {e}", flush=True)
                continue
            g_vol = float(tk.get("buy_volume_24h_q") or 0) + float(tk.get("sell_volume_24h_q") or 0)
            out["pairs"].append({**p, "interval_h": intervals.get(p["aster_symbol"], 8.0), "aster": ah,
                                 "grvt": gh, "aster_vol": a_vol.get(p["aster_symbol"], 0.0), "grvt_vol": g_vol})
            if i % 10 == 0:
                print(f"  {i + 1}/{len(pairs)} {p['key']}", flush=True)
            await asyncio.sleep(0.3)
    return out


def report(raw: dict, round_trip_bps: float = ROUND_TRIP_BPS) -> tuple[str, list[dict]]:
    return fse.report(raw, round_trip_bps, venue="GRVT", key="grvt")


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
