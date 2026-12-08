"""Cross-venue basis for /pair: Aster price vs Hyperliquid price, in bps, for the four ways the two legs
can be filled, with a rolling per-minute history (24h / 7d percentiles).

basis = Aster price / HL price - 1 (bps). The four series, by which side of each book a leg fills at:

    aa_hb  Aster ask / HL bid     long Aster entry, taker both   | short Aster exit, taker both
    aa_hm  Aster ask / HL mid     long Aster entry, HL maker     | short Aster exit, HL maker
    ab_ha  Aster bid / HL ask     long Aster exit, taker both    | short Aster entry, taker both
    ab_hm  Aster bid / HL mid     long Aster exit, HL maker      | short Aster entry, HL maker

Aster is always the taker (touch). HL taker = HL's impact price (fill price for its impact size); HL maker
= HL mid, a conservative stand-in for resting at the touch (the touch is half HL's spread better).
Long Aster / short HL wants a LOW entry basis and a HIGH exit basis; short Aster the reverse.
"""
from __future__ import annotations

import csv
import gzip
import time
from array import array
from pathlib import Path

SERIES = ("aa_hb", "aa_hm", "ab_ha", "ab_hm")
WINDOWS = (("24h", 24), ("7d", 168))
LOG_FIELDS = ("ts_ms", "key", "a_bid", "a_ask", "h_bid", "h_ask", "h_mid")


def quad(a_bid: float, a_ask: float, h_bid: float, h_ask: float, h_mid: float) -> dict[str, float] | None:
    if min(a_bid, a_ask, h_bid, h_ask, h_mid) <= 0:
        return None
    return {"aa_hb": (a_ask / h_bid - 1) * 1e4, "aa_hm": (a_ask / h_mid - 1) * 1e4,
            "ab_ha": (a_bid / h_ask - 1) * 1e4, "ab_hm": (a_bid / h_mid - 1) * 1e4}


def legs(direction: int) -> dict[str, str]:
    """Which series is entry/exit for a direction (+1 short Aster / long HL, -1 long Aster / short HL)."""
    if direction > 0:
        return {"enter_tt": "ab_ha", "enter_mk": "ab_hm", "exit_tt": "aa_hb", "exit_mk": "aa_hm"}
    return {"enter_tt": "aa_hb", "enter_mk": "aa_hm", "exit_tt": "ab_ha", "exit_mk": "ab_hm"}


def edge(basis_bps: float, leg: str, direction: int) -> float:
    """Basis -> edge, + = in your favour. Short Aster (+1) wants a high basis on entry and low on exit;
    long Aster (-1) the reverse. leg: "enter_*" | "exit_*"."""
    sign = direction if leg.startswith("enter") else -direction
    return sign * basis_bps


def edge_pcts(p10_50_90: list | None, leg: str, direction: int) -> list[float] | None:
    """Basis p10/p50/p90 -> edge p10/p50/p90 (a sign flip also swaps the tails)."""
    if not p10_50_90:
        return None
    e = [edge(x, leg, direction) for x in p10_50_90]
    return sorted(e)


def live_maker_edges(books: dict | None, direction: int) -> dict[str, float]:
    """HL-maker edges from live books: rest on HL at its touch (sell at HL ask / buy at HL bid), take Aster.
    {} if either book is missing."""
    a, h = (books or {}).get("aster"), (books or {}).get("hl")
    if not a or not h or not a.get("bids") or not a.get("asks") or not h.get("bids") or not h.get("asks"):
        return {}
    a_bid, a_ask, h_bid, h_ask = a["bids"][0][0], a["asks"][0][0], h["bids"][0][0], h["asks"][0][0]
    if direction < 0:      # long Aster: buy Aster ask + sell HL at its ask; exit sell Aster bid + buy HL at its bid
        enter, leave = a_ask / h_ask - 1, a_bid / h_bid - 1
    else:                  # short Aster: sell Aster bid + buy HL at its bid; exit buy Aster ask + sell HL at its ask
        enter, leave = a_bid / h_bid - 1, a_ask / h_ask - 1
    return {"enter_mk": edge(enter * 1e4, "enter", direction), "exit_mk": edge(leave * 1e4, "exit", direction)}


def pct(sorted_vals, q: float) -> float:
    i = q * (len(sorted_vals) - 1)
    lo = int(i)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (i - lo)


class BasisHistory:
    """Per-pair minute samples of the four series, kept for `keep_hours`."""

    def __init__(self, keep_hours: float = 170):
        self.keep_ms = int(keep_hours * 3_600_000)
        self.ts: dict[str, array] = {}
        self.vals: dict[str, dict[str, array]] = {}

    def add(self, key: str, ts_ms: int, q: dict[str, float]) -> None:
        if key not in self.ts:
            self.ts[key] = array("q")
            self.vals[key] = {s: array("f") for s in SERIES}
        self.ts[key].append(ts_ms)
        for s in SERIES:
            self.vals[key][s].append(q[s])

    def trim(self, now_ms: int) -> None:
        cut = now_ms - self.keep_ms
        for key, ts in self.ts.items():
            k = 0
            while k < len(ts) and ts[k] < cut:
                k += 1
            if k:
                del ts[:k]
                for s in SERIES:
                    del self.vals[key][s][:k]

    def stats(self, now_ms: int) -> dict[str, dict]:
        """{key: {"hours": h covered, series: {"24h": [p10, p50, p90], "7d": [...]}}}"""
        out = {}
        for key, ts in self.ts.items():
            if not ts:
                continue
            d: dict = {"hours": round((now_ms - ts[0]) / 3_600_000, 1)}
            for s in SERIES:
                d[s] = {}
                v = self.vals[key][s]
                for name, hours in WINDOWS:
                    start = _first_at_or_after(ts, now_ms - hours * 3_600_000)
                    xs = sorted(v[start:])
                    d[s][name] = [round(pct(xs, q), 2) for q in (0.1, 0.5, 0.9)] if xs else None
            out[key] = d
        return out


def _first_at_or_after(ts: array, t: int) -> int:
    lo, hi = 0, len(ts)
    while lo < hi:
        mid = (lo + hi) // 2
        if ts[mid] < t:
            lo = mid + 1
        else:
            hi = mid
    return lo


# ── per-minute CSV log (output/arb_book_log_YYYYMMDD.csv[.gz]); reloaded on restart ──

def log_path(out_dir: Path, ts_ms: int) -> Path:
    return out_dir / f"arb_book_log_{time.strftime('%Y%m%d', time.gmtime(ts_ms / 1000))}.csv"


def append_log(out_dir: Path, ts_ms: int, rows: list[tuple]) -> None:
    """rows: (key, a_bid, a_ask, h_bid, h_ask, h_mid)."""
    p = log_path(out_dir, ts_ms)
    new = not p.exists()
    with p.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LOG_FIELDS)
        for key, *px in rows:
            w.writerow([ts_ms, key, *(f"{x:.8g}" for x in px)])


def load_logs(out_dir: Path, now_ms: int, hours: float = 170) -> BasisHistory:
    h = BasisHistory(hours)
    start = now_ms - int(hours * 3_600_000)
    days = sorted({time.strftime("%Y%m%d", time.gmtime(t / 1000))
                   for t in range(start, now_ms + 86_400_000, 86_400_000)})
    for day in days:
        for p in (out_dir / f"arb_book_log_{day}.csv.gz", out_dir / f"arb_book_log_{day}.csv"):
            if not p.exists():
                continue
            opener = gzip.open if p.suffix == ".gz" else open
            try:
                with opener(p, "rt", newline="") as f:
                    for r in csv.DictReader(f):
                        ts = int(r["ts_ms"])
                        if ts < start:
                            continue
                        q = quad(float(r["a_bid"]), float(r["a_ask"]), float(r["h_bid"]), float(r["h_ask"]),
                                 float(r["h_mid"]))
                        if q:
                            h.add(r["key"], ts, q)
            except (OSError, EOFError, ValueError, KeyError, csv.Error):
                continue                         # a truncated/partial file: use what loaded
            break                                # .gz found: the plain file for that day is gone
    return h
