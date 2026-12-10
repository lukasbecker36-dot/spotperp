"""SQLite store shared by the trader (writes positions/fills) and the Telegram bot (queues commands, reads).

positions   one perp-perp arb: direction +1 = short Aster / long HL, -1 = long Aster / short HL
fills       every fill on either venue, signed qty (+ buy / - sell); legs are rebuilt from these
commands    bot -> trader queue (the trader runs each one and writes back a result)
journal     what happened, for /log-style review
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field

import config

PENDING, ENTERING, OPEN, EXITING, CLOSED, CANCELLED = "PENDING", "ENTERING", "OPEN", "EXITING", "CLOSED", "CANCELLED"
ACTIVE = (PENDING, ENTERING, OPEN, EXITING)

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL, aster_symbol TEXT NOT NULL, hl_coin TEXT NOT NULL, kind TEXT NOT NULL,
    direction INTEGER NOT NULL, maker TEXT NOT NULL, state TEXT NOT NULL,
    target_notional REAL NOT NULL, min_edge_bps REAL, leverage INTEGER, timeout_min REAL,
    entry_edge_bps REAL, opened_ms INTEGER, closed_ms INTEGER,
    exit_mode TEXT, exit_target_bps REAL, exit_qty REAL,
    auto_exit INTEGER NOT NULL DEFAULT 0, stops INTEGER NOT NULL DEFAULT 1,
    funding_usd REAL NOT NULL DEFAULT 0, realized_usd REAL, note TEXT,
    created_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, venue TEXT NOT NULL,
    phase TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL, fee REAL NOT NULL, maker INTEGER NOT NULL,
    order_id TEXT, ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT, cmd TEXT NOT NULL, args TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued', result TEXT, created_ms INTEGER NOT NULL, done_ms INTEGER
);
CREATE TABLE IF NOT EXISTS journal (ts INTEGER NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exit_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, key TEXT NOT NULL,
    maker TEXT NOT NULL, direction INTEGER NOT NULL, target_bps REAL, quoted_bps REAL, achieved_bps REAL,
    qty REAL NOT NULL, usd REAL NOT NULL, bad_clips INTEGER NOT NULL, seconds REAL NOT NULL, reason TEXT,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, key TEXT NOT NULL,
    maker TEXT NOT NULL, direction INTEGER NOT NULL, floor_bps REAL, quoted_bps REAL, achieved_bps REAL,
    hedged_qty REAL NOT NULL, hedged_usd REAL NOT NULL, unwound_qty REAL NOT NULL,
    unwind_cost_usd REAL NOT NULL, seconds REAL NOT NULL, reason TEXT, ts INTEGER NOT NULL
);
"""


def now_ms() -> int:
    return int(time.time() * 1000)


def connect(path=None) -> sqlite3.Connection:
    p = path or config.TRADE_DB_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


@dataclass
class Leg:
    qty: float = 0.0          # signed
    avg: float = 0.0          # average entry of the open qty
    realized: float = 0.0     # price P&L of the closed part (fees excluded)
    fees: float = 0.0
    lots: list = field(default_factory=list)   # open lots [abs qty, price], oldest first

    def apply(self, qty: float, price: float, fee: float, lifo: bool = False) -> None:
        """A fill. Reductions close at the AVERAGE (exits) — or, with lifo, against the most recent lots:
        an unwind undoes the clip it was hedging, so it must close at that clip's price. At the average it
        smeared the unwound clips' prices into what's still held (INIT #8: held Aster shown at 0.156637
        against 0.156830 actually sold, so the entry edge read -3.1bp instead of +9.2bp)."""
        self.fees += fee
        sgn = 1 if self.qty > 0 else -1
        if self.qty == 0 or (self.qty > 0) == (qty > 0):          # opening / adding
            self.lots.append([abs(qty), price])
            self.qty += qty
            self._reavg()
            return
        close = min(abs(qty), abs(self.qty))                     # reducing (maybe flipping)
        if lifo:
            left = close
            while left > 1e-12 and self.lots:
                take = min(self.lots[-1][0], left)
                self.realized += take * (price - self.lots[-1][1]) * sgn
                self.lots[-1][0] -= take
                left -= take
                if self.lots[-1][0] <= 1e-12:
                    self.lots.pop()
        else:
            self.realized += close * (price - self.avg) * sgn
            keep = (abs(self.qty) - close) / abs(self.qty)
            for lot in self.lots:                                # pro rata: the average is unchanged
                lot[0] *= keep
        rest = abs(qty) - close
        self.qty += qty
        if abs(self.qty) < 1e-12:
            self.qty, self.avg, self.lots = 0.0, 0.0, []
        elif rest > 0:                                            # flipped through flat
            self.lots, self.avg = [[abs(self.qty), price]], price
        else:
            self._reavg()

    def _reavg(self) -> None:
        q = sum(l[0] for l in self.lots)
        self.avg = sum(l[0] * l[1] for l in self.lots) / q if q > 1e-12 else 0.0


def legs(conn: sqlite3.Connection, position_id: int) -> dict[str, Leg]:
    out = {"aster": Leg(), "hl": Leg()}
    for f in conn.execute("SELECT venue, phase, qty, price, fee FROM fills WHERE position_id=? ORDER BY id",
                          (position_id,)):
        out[f["venue"]].apply(f["qty"], f["price"], f["fee"], lifo=f["phase"] == "unwind")
    return out


def record_fill(conn, position_id: int, venue: str, phase: str, qty: float, price: float, fee: float,
                maker: bool, order_id: str | None) -> None:
    conn.execute("INSERT INTO fills (position_id, venue, phase, qty, price, fee, maker, order_id, ts)"
                 " VALUES (?,?,?,?,?,?,?,?,?)",
                 (position_id, venue, phase, qty, price, fee, int(maker), order_id, now_ms()))


def journal(conn, msg: str, level: str = "INFO") -> None:
    conn.execute("INSERT INTO journal (ts, level, msg) VALUES (?,?,?)", (now_ms(), level, msg))


def get(conn, position_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM positions WHERE id=?", (position_id,)).fetchone()


def active(conn) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM positions WHERE state IN ({','.join('?' * len(ACTIVE))}) ORDER BY id",
                        ACTIVE).fetchall()


def find(conn, ref: str) -> sqlite3.Row | None:
    """By id, or the newest active position whose key / Aster symbol matches."""
    ref = ref.strip()
    if ref.isdigit():
        return get(conn, int(ref))
    u = ref.upper()
    for r in reversed(active(conn)):
        if u in (r["key"].upper(), r["aster_symbol"], r["key"].split(":")[-1].upper()) or u + "USDT" == r["aster_symbol"]:
            return r
    return None


def update(conn, position_id: int, **fields) -> None:
    if fields:
        conn.execute(f"UPDATE positions SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
                     (*fields.values(), position_id))


def create(conn, **fields) -> int:
    fields.setdefault("created_ms", now_ms())
    cur = conn.execute(f"INSERT INTO positions ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                       tuple(fields.values()))
    return int(cur.lastrowid)


def queue(conn, cmd: str, **args) -> int:
    cur = conn.execute("INSERT INTO commands (cmd, args, created_ms) VALUES (?,?,?)",
                       (cmd, json.dumps(args), now_ms()))
    return int(cur.lastrowid)


def next_command(conn) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM commands WHERE status='queued' ORDER BY id LIMIT 1").fetchone()


def finish_command(conn, cmd_id: int, result: str, status: str = "done") -> None:
    conn.execute("UPDATE commands SET status=?, result=?, done_ms=? WHERE id=?", (status, result, now_ms(), cmd_id))


def kv_get(conn, k: str, default=None):
    r = conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r["v"]) if r else default


def kv_prefix(conn, prefix: str) -> dict:
    return {r["k"]: json.loads(r["v"]) for r in conn.execute("SELECT k, v FROM kv WHERE k LIKE ?", (prefix + "%",))}


def kv_set(conn, k: str, v) -> None:
    conn.execute("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))
