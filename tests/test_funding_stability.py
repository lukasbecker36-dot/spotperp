import importlib.util
import math
import random
from pathlib import Path

spec = importlib.util.spec_from_file_location("fs", Path(__file__).resolve().parent.parent / "scripts" / "funding_stability.py")
fs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs)
H = fs.H


def _raw(key, aster_rate_fn, hl_rate_fn, days=30, interval=8, vol=1e6):
    start = 1_700_000_000_000 - 1_700_000_000_000 % H
    end = start + days * 24 * H
    aster = [(start + k * interval * H, aster_rate_fn(k)) for k in range(1, days * 24 // interval + 1)]
    hl = [(start + k * H, hl_rate_fn(k)) for k in range(1, days * 24 + 1)]
    return {"key": key, "aster_symbol": key + "USDT", "kind": "coin", "interval_h": interval, "aster": aster,
            "hl": hl, "aster_vol": vol, "hl_vol": 1e7}, start, end


def test_hourly_gap_spreads_aster_settlements_over_the_interval():
    p, start, end = _raw("X", lambda k: 0.0008, lambda k: 0.00001, days=2)
    g = fs.hourly_gap(p["aster"], p["hl"], 8, start, end)
    assert len(g) == 48 and all(x is not None and math.isclose(x, 0.0001 - 0.00001) for x in g)


def test_stable_vs_flippy_classification():
    stable, s0, e0 = _raw("STB", lambda k: 0.0008, lambda k: -0.00002)          # ~ +88%/yr every hour
    rnd = random.Random(1)
    big = [rnd.choice([-1, 1]) * 0.004 for _ in range(200)]                       # +-350%/yr, 8h each
    flippy, _, _ = _raw("FLP", lambda k: big[k % 200], lambda k: 0.0)
    raw = {"start_ms": s0 - H, "fetched_ms": e0, "pairs": [stable, flippy]}
    md, rows = fs.report(raw)
    r = {x["key"]: x for x in rows}
    assert r["STB"]["class"] == "STABLE" and r["STB"]["dir"] == 1 and r["STB"]["eff"] > 0.99
    assert r["STB"]["capture_apr"] > 50
    assert r["FLP"]["class"] == "AVOID" and r["FLP"]["peak24_apr"] > 80 and r["FLP"]["eff"] < 0.35
    assert "## Stable" in md and "| STB |" in md and "| FLP |" in md
