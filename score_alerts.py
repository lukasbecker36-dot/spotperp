"""Score alerts: a message when a pair's /screen score crosses an operator-set level (/alert score N),
once per pair per episode, and /scores — how often each level would have fired, from recorded history.

Ported from the spot-perp bot. The same crossing rule drives the live alert (AlertState) and the replay
of recorded scores (simulate), so "this level fires N times a day" in /scores is what /alert does.
The score itself already uses the entry edge HELD for SCREEN_EDGE_HOLD_SECONDS; on top of that a score
must stay at/above the level for SCORE_ALERT_SUSTAIN_SECONDS before it alerts.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable

import config

DAY_MS = 86_400_000

SCHEMA = "CREATE TABLE IF NOT EXISTS scores (ts INTEGER NOT NULL, key TEXT NOT NULL, score REAL NOT NULL);" \
         "CREATE INDEX IF NOT EXISTS scores_ts ON scores (ts);"


class AlertState:
    """One alert per pair per episode, and only for a score that HOLDS: alerts once it has stayed at/above
    the level for `sustain` without a break, then stays quiet while it remains there, and re-arms only
    after it has been below the level (or off the board) for `rearm`."""

    def __init__(self, rearm_ms: float | None = None, sustain_ms: float | None = None) -> None:
        self._rearm_ms = config.SCORE_ALERT_REARM_MINUTES * 60_000 if rearm_ms is None else rearm_ms
        self._sustain_ms = config.SCORE_ALERT_SUSTAIN_SECONDS * 1000 if sustain_ms is None else sustain_ms
        self._above_since: dict[str, int] = {}
        self._last_above: dict[str, int] = {}

    def observe(self, ts_ms: int, key: str, score: float, level: float) -> bool:
        """True when this sample should alert."""
        if score < level:
            self._above_since.pop(key, None)
            return False
        since = self._above_since.setdefault(key, ts_ms)
        prev = self._last_above.get(key)
        if prev is not None and ts_ms - prev <= self._rearm_ms:
            self._last_above[key] = ts_ms                # same episode: stay quiet
            return False
        if ts_ms - since < self._sustain_ms:
            return False                                 # not held long enough yet
        self._last_above[key] = ts_ms
        return True

    def reset(self) -> None:
        """Forget episodes (alert switched off or level changed): pairs already above a new level alert once
        they have held there."""
        self._above_since.clear()
        self._last_above.clear()


def simulate(history: Iterable, level: float, rearm_ms: float | None = None,
             sustain_ms: float | None = None) -> list[tuple[int, str, float]]:
    """Replay recorded (ts_ms, key, score) rows, oldest first: the alerts AlertState would have sent."""
    state = AlertState(rearm_ms, sustain_ms)
    return [(int(ts), k, float(s)) for ts, k, s in history if state.observe(int(ts), k, float(s), level)]


def span_days(history: list) -> float:
    if len(history) < 2:
        return 0.0
    return max((history[-1][0] - history[0][0]) / DAY_MS, 1 / 24)


def ladder(history: list, levels: Iterable[float] | None = None) -> list[dict]:
    """Alerts/day and distinct pairs at a range of levels — by default percentiles of every recorded score,
    so the ladder spans what the board actually shows."""
    days = span_days(history)
    if not history or days <= 0:
        return []
    if levels is None:
        scores = sorted(float(r[2]) for r in history)
        levels = sorted({round(scores[min(len(scores) - 1, int(len(scores) * p / 100))])
                         for p in (50, 75, 90, 95, 98, 99, 99.5)})
    out = []
    for lv in levels:
        hits = simulate(history, lv)
        out.append({"level": float(lv), "per_day": len(hits) / days, "names": len({h[1] for h in hits}),
                    "alerts": len(hits)})
    return out


def auto_level(history: list, per_day: float | None = None) -> float | None:
    """The lowest level reached walking DOWN from the top score while alerts/day stays ≤ `per_day`. Down,
    not up: alerts/day isn't monotonic — far enough down, pairs sit above the line all day and alert once,
    so a uselessly low level also looks quiet. The first level that gets too noisy marks the edge."""
    target = config.SCORE_ALERT_AUTO_PER_DAY if per_day is None else per_day
    days = span_days(history)
    if not history or days <= 0:
        return None
    best = None
    candidates = sorted({round(float(r[2])) for r in history}, reverse=True)
    for lv in candidates:
        if len(simulate(history, lv)) / days > target:
            break
        best = float(lv)
    return best if best is not None else float(candidates[0]) + 1


# ── recorded history ──

def connect(path=None) -> sqlite3.Connection:
    p = path or config.SCORE_HISTORY_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=10, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def record(conn, ts_ms: int, scores: list[tuple[str, float]]) -> None:
    conn.executemany("INSERT INTO scores (ts, key, score) VALUES (?,?,?)", [(ts_ms, k, s) for k, s in scores])
    conn.execute("DELETE FROM scores WHERE ts < ?", (ts_ms - int(config.SCORE_HISTORY_DAYS * DAY_MS),))


def history(conn, days: float, now_ms: int) -> list[tuple[int, str, float]]:
    return [tuple(r) for r in conn.execute("SELECT ts, key, score FROM scores WHERE ts >= ? ORDER BY ts, key",
                                           (now_ms - int(days * DAY_MS),))]


def format_alert(r: dict, sc: dict, level: float) -> str:
    from funding_arb import apr, short_dir, _b                     # noqa: PLC0415 (avoid an import cycle)
    vol = min(r.get("aster_vol", 0), r.get("hl_vol", 0))
    return (f"🔔 /screen {r['key']} {short_dir(sc['direction'])}: score {sc['score']:+.0f} ≥ {level:g}\n"
            f"entry (HL maker, held {config.SCREEN_EDGE_HOLD_SECONDS / 60:g}m) {_b(sc['entry_now'])}bp · 24h "
            f"entry p10/p90 {_b(sc['entry_p10'])}/{_b(sc['entry_p90'])} · exit 24h p90 {_b(sc['exit_ref'])}bp · "
            f"carry {apr(sc['carry_h'])} · fees {sc['fees']:.0f}bp · vol ${vol / 1e3:,.0f}k\n"
            f"/pair {r['key']} before entering"
            + ("\n" + _settle(r, sc["direction"]) if _settle(r, sc["direction"]) else ""))


def _settle(r: dict, d: int) -> str:
    from funding_arb import aster_settlement, settlement_line      # noqa: PLC0415
    return settlement_line(aster_settlement(r, d))
