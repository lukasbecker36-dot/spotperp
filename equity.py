"""Total value of the two arb sub-accounts, and its history (/equity).

Realised trade P&L (/pnl, /trades) only counts arbs the bot closed. It can't see funding accruing on open
positions, unhedged drift, or margin sitting idle. Account value can: it is what the venues say the
sub-accounts are worth now, so its change over time captures everything —

    total = HL sub-account value (perp margin + uPnL, every dex, + spot USDC)
          + Aster sub-account futures wallet + unrealised P&L

A change in account value is P&L only if no money moved in or out: a deposit looks exactly like a profit.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

import config
from venues import Aster, Hyperliquid, VenueError

SCHEMA = """CREATE TABLE IF NOT EXISTS equity (ts INTEGER NOT NULL, total REAL NOT NULL, hl REAL NOT NULL,
            aster REAL NOT NULL, aster_upnl REAL NOT NULL, complete INTEGER NOT NULL);"""


@dataclass
class Equity:
    hl: float = 0.0
    hl_parts: dict = field(default_factory=dict)
    aster_wallet: float = 0.0
    aster_upnl: float = 0.0
    errors: list[str] = field(default_factory=list)

    @property
    def aster(self) -> float:
        return self.aster_wallet + self.aster_upnl

    @property
    def total(self) -> float:
        return self.hl + self.aster


async def snapshot(session, aster_sub_creds, aster_main_creds=None) -> Equity:
    """Value both sub-accounts now. Never raises: a venue that fails is in `errors` and counts 0, so a
    partial snapshot is visibly partial (and not stored as a daily mark)."""
    eq = Equity()
    hl_sub = os.environ.get("HL_SUBACCOUNT_ADDRESS") or config.HL_SUBACCOUNT_ADDRESS
    if hl_sub:
        try:
            eq.hl_parts = await Hyperliquid(session).balances(hl_sub)
            eq.hl = sum(eq.hl_parts.values())
        except VenueError as e:
            eq.errors.append(f"HL: {e}")
    else:
        eq.errors.append("HL: HL_SUBACCOUNT_ADDRESS not set")
    if aster_sub_creds:
        a = Aster(session, aster_sub_creds)
        try:
            eq.aster_wallet = sum(float(b.get("balance") or 0) for b in await a.balance()
                                  if b.get("asset") in ("USDT", "USDC", "USDF"))
            eq.aster_upnl = sum(float(p.get("unRealizedProfit") or 0) for p in await a.position_risk())
        except VenueError as e:
            eq.errors.append(f"Aster: {e}")
    else:
        eq.errors.append("Aster: the sub-account's API wallet isn't set (ASTER_SUB_API_KEY/SECRET)")
    return eq


def connect_table(conn) -> None:
    conn.executescript(SCHEMA)


def record(conn, eq: Equity, ts_ms: int | None = None) -> None:
    connect_table(conn)
    conn.execute("INSERT INTO equity (ts, total, hl, aster, aster_upnl, complete) VALUES (?,?,?,?,?,?)",
                 (ts_ms or int(time.time() * 1000), eq.total, eq.hl, eq.aster, eq.aster_upnl, int(not eq.errors)))


def daily_marks(conn, days: float) -> list[dict]:
    """The LAST complete snapshot of each UTC day (a daily table compares closing marks)."""
    connect_table(conn)
    since = int(time.time() * 1000) - int(days * 86_400_000)
    by_day: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM equity WHERE complete=1 AND ts>=? ORDER BY ts", (since,)):
        by_day[time.strftime("%Y-%m-%d", time.gmtime(r["ts"] / 1000))] = dict(r)
    return [dict(v, day=k) for k, v in sorted(by_day.items())]


def series(conn, days: float) -> list[float]:
    connect_table(conn)
    since = int(time.time() * 1000) - int(days * 86_400_000)
    return [r["total"] for r in conn.execute("SELECT total FROM equity WHERE complete=1 AND ts>=? ORDER BY ts",
                                             (since,))]


def sparkline(values: list[float], height: int = 6, width: int = 40) -> list[str]:
    """A small text chart (monospace, no plotting library on the server)."""
    if len(values) < 2:
        return []
    if len(values) > width:                              # average into `width` buckets
        step = len(values) / width
        values = [sum(c) / len(c) for c in (values[int(i * step):max(int((i + 1) * step), int(i * step) + 1)]
                                            for i in range(width))]
    lo, hi = min(values), max(values)
    span = hi - lo
    if span <= 0:
        span = abs(hi) or 1.0
        lo = hi - span / 2
    rows = []
    for r in range(height, 0, -1):
        top, bottom = lo + span * r / height, lo + span * (r - 1) / height
        rows.append(f"{top:>9,.0f} " + "".join("█" if v >= top else ("▄" if v >= bottom else " ") for v in values))
    return rows


def format_equity(eq: Equity, marks: list[dict], values: list[float], days: float) -> str:
    out = [f"account value ${eq.total:,.2f}"
           + (" (PARTIAL: " + "; ".join(eq.errors) + ")" if eq.errors else ""),
           f"  HL sub ${eq.hl:,.2f} (" + ", ".join(f"{k} ${v:,.2f}" for k, v in eq.hl_parts.items()) + ")",
           f"  Aster sub ${eq.aster:,.2f} (wallet ${eq.aster_wallet:,.2f} + uPnL ${eq.aster_upnl:+,.2f})"]
    if marks:
        out += ["", f"{'day (UTC close)':<16}{'total':>11}{'change':>10}{'HL':>10}{'Aster':>10}"]
        prev = None
        for m in marks:
            ch = f"{m['total'] - prev:+,.2f}" if prev is not None else ""
            out.append(f"{m['day']:<16}{m['total']:>11,.2f}{ch:>10}{m['hl']:>10,.0f}{m['aster']:>10,.0f}")
            prev = m["total"]
        out.append(f"since {marks[0]['day']} close: {eq.total - marks[0]['total']:+,.2f}"
                   if not eq.errors else "")
    chart = sparkline(values)
    if chart:
        out += ["", f"last {days:g}d:"] + chart
    if not marks:
        out.append(f"\nno history yet: recorded every {config.EQUITY_SNAPSHOT_MINUTES:g} min from now on")
    out.append("A change is P&L only if nothing was deposited or withdrawn. HL and Aster move opposite ways on "
               "a hedged book: watch the total.")
    return "\n".join(x for x in out if x is not None)
