"""Ported from the spot-perp bot: score alerts + /scores, /equity, /pnl, /recon, /remove, /recompute."""
from __future__ import annotations

import pytest

import config
import control_bot
import equity
import live_monitor
import recon
import score_alerts as sa
import store
import trade_cmds as tc
from test_funding_arb import _row

MIN = 60_000


def test_alert_state_needs_the_score_to_hold_and_rearms_after_a_gap():
    st = sa.AlertState(rearm_ms=10 * MIN, sustain_ms=2 * MIN)
    assert not st.observe(0, "A", 50, 40)                 # first sample above: not held yet
    assert not st.observe(1 * MIN, "A", 50, 40)
    assert st.observe(2 * MIN, "A", 50, 40)               # held 2 minutes: alert
    assert not st.observe(3 * MIN, "A", 60, 40)           # same episode: quiet
    assert not st.observe(4 * MIN, "A", 30, 40)           # below
    assert not st.observe(5 * MIN, "A", 50, 40)           # back above within 10m of the last: same episode
    assert not st.observe(16 * MIN, "A", 30, 40)          # below again: the run breaks
    assert not st.observe(30 * MIN, "A", 50, 40)          # re-armed (>10m since last above), must hold again
    assert st.observe(32 * MIN, "A", 50, 40)
    st.observe(40 * MIN, "B", 50, 40)
    assert not st.observe(41 * MIN, "B", 39, 40) and not st.observe(43 * MIN, "B", 50, 40)   # a dip restarts


def test_ladder_and_auto_level_from_history(monkeypatch):
    monkeypatch.setattr(config, "SCORE_ALERT_SUSTAIN_SECONDS", 0)
    monkeypatch.setattr(config, "SCORE_ALERT_REARM_MINUTES", 0)
    # 2 days, one pair; it touches 50 once a day and sits at 10 otherwise
    hist = []
    for i in range(0, 2 * 1440, 60):
        hist.append((i * MIN, "A", 50.0 if i % 1440 == 0 else 10.0))
    lad = {r["level"]: r for r in sa.ladder(hist, [10, 50])}
    assert lad[50]["alerts"] == 2 and lad[50]["names"] == 1
    assert sa.auto_level(hist, per_day=1.5) == 50.0     # 50 fires 1/day; the next recorded level (10) every hour


def test_score_history_record_trim_and_bot_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SCORE_HISTORY_DB", tmp_path / "s.db")
    monkeypatch.setattr(config, "FUNDING_SETTINGS_FILE", tmp_path / "set.json")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SCORE_HISTORY_DAYS", 1)
    conn = sa.connect()
    now = 10 * 86_400_000
    sa.record(conn, now - 2 * 86_400_000, [("OLD", 1.0)])
    for i in range(30):
        sa.record(conn, now - (30 - i) * MIN, [("A", 20.0 + i), ("B", 5.0)])
    assert {k for _, k, _ in sa.history(conn, 5, now)} == {"A", "B"}   # 2-day-old row trimmed
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    assert "score alerts OFF" in bot._cmd_alert(["score"])
    assert "score alerts at 35" in bot._cmd_alert(["score", "35"])
    assert "score alerts at 35" in bot._cmd_alert([])
    assert "OFF" in bot._cmd_alert(["score", "off"])
    monkeypatch.setattr(sa.time if hasattr(sa, "time") else control_bot.time, "time", lambda: now / 1000)
    out = bot._cmd_scores(["1"])
    assert "alerts/day" in out and "level" in out


async def test_engine_records_scores_and_alerts_once_held(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SCORE_HISTORY_DB", tmp_path / "s.db")
    monkeypatch.setattr(config, "BASIS_STATS_FILE", tmp_path / "none.json")
    monkeypatch.setattr(config, "SCORE_ALERT_SUSTAIN_SECONDS", 120)
    e = live_monitor.Engine.__new__(live_monitor.Engine)
    e.score_db, e.score_state, e.score_level = sa.connect(), sa.AlertState(), None

    class N:
        msgs: list = []

        async def alert(self, m):
            self.msgs.append(m)
    e.notifier = N()
    r = _row()
    for t in range(0, 4):
        await e._score_alerts([r], t * MIN, {"score_level": -1e9})
    assert len(e.notifier.msgs) == 1 and "🔔 /screen XYZ" in e.notifier.msgs[0]
    assert len(sa.history(e.score_db, 1, 3 * MIN)) == 4
    await e._score_alerts([r], 5 * MIN, {"score_level": None})            # off: still recorded, no alert
    assert len(e.notifier.msgs) == 1 and len(sa.history(e.score_db, 1, 5 * MIN)) == 5


def _pos(conn, key="INIT", state=store.OPEN, **kw):
    return store.create(conn, key=key, aster_symbol=f"{key}USDT", hl_coin=key, kind="coin", direction=1,
                        maker="hl", state=state, target_notional=300.0, **kw)


def test_recon_flags_differences_and_untracked(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    pid = _pos(conn)
    store.record_fill(conn, pid, "aster", "entry", -1000.0, 0.155, 0.0, True, None)
    store.record_fill(conn, pid, "hl", "entry", 1000.0, 0.1549, 0.0, False, None)
    aster = [{"symbol": "INITUSDT", "positionAmt": "-1000", "entryPrice": "0.155"},
             {"symbol": "XAIUSDT", "positionAmt": "500", "entryPrice": "0.0045"}]
    hl = [{"assetPositions": [{"position": {"coin": "INIT", "szi": "1000", "entryPx": "0.1549"}}]}]
    out = recon.reconcile(conn, aster, hl)
    assert out.count("✅") == 2 and "Aster XAIUSDT +500" in out and "1 untracked" in out
    hl[0]["assetPositions"][0]["position"]["szi"] = "353"
    out = recon.reconcile(conn, aster, hl)
    assert "⚠️ off by -647" in out and "1 leg(s) differ" in out
    assert "venue not read" in recon.reconcile(conn, None, hl)


def test_pnl_remove_and_recompute(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    done = _pos(conn, "AERO", state=store.CLOSED, realized_usd=3.5, funding_usd=2.0)
    store.update(conn, done, closed_ms=store.now_ms())
    flat = _pos(conn, "APE", state=store.CANCELLED, realized_usd=-0.2)
    store.update(conn, flat, closed_ms=store.now_ms())
    out = tc.cmd_pnl(conn)
    assert "today     $+3.30 · funding $+2.00, basis+fees $+1.30 · 1 closed, 1 flat entries" in out
    pid = _pos(conn, entry_edge_bps=-3.1)
    store.record_fill(conn, pid, "aster", "entry", -636.0, 0.1568, 0.01, True, None)
    store.record_fill(conn, pid, "hl", "entry", 97.0, 0.1567, 0.007, False, None)
    store.record_fill(conn, pid, "aster", "unwind", 539.0, 0.1570, 0.03, False, None)
    out = tc.cmd_recompute(conn, [str(pid)])
    assert "-3.1 → +6.4bp from 97 hedged" in out and store.get(conn, pid)["entry_edge_bps"] == pytest.approx(6.38, abs=0.01)
    assert "already matches" in tc.cmd_recompute(conn, ["INIT"])
    assert "WITHOUT trading" in tc.cmd_remove(conn, [str(pid)])
    assert store.get(conn, pid)["state"] == store.OPEN
    assert "no longer tracked" in tc.cmd_remove(conn, [str(pid), "YES"])
    assert store.get(conn, pid)["state"] == store.CLOSED
    busy = _pos(conn, "XAI", state=store.ENTERING)
    assert "/cancel" in tc.cmd_remove(conn, [str(busy), "YES"])


def test_equity_marks_and_format(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    day = 86_400_000
    import time as _t
    base = (int(_t.time() * 1000) // day - 2) * day
    for i, v in enumerate((1000.0, 1010.0, 1005.0)):
        eq = equity.Equity(hl=v / 2, aster_wallet=v / 2)
        equity.record(conn, eq, base + i * day + 3600_000)
        equity.record(conn, equity.Equity(hl=v, errors=["Aster: down"]), base + i * day + 7200_000)  # partial: skipped
    marks = equity.daily_marks(conn, 5)
    assert [m["total"] for m in marks] == [1000.0, 1010.0, 1005.0]
    now = equity.Equity(hl=510.0, hl_parts={"perp": 510.0}, aster_wallet=500.0, aster_upnl=2.0)
    out = equity.format_equity(now, marks, equity.series(conn, 5), 5)
    assert "account value $1,012.00" in out and "+10.00" in out and "-5.00" in out
    assert "since " in out and "+12.00" in out and "deposited" in out
    assert "PARTIAL" in equity.format_equity(equity.Equity(errors=["HL: x"]), [], [], 5)


async def test_yes_confirms_only_a_fresh_fast_market_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TRADE_DB_FILE", tmp_path / "t.db")
    monkeypatch.setattr(config, "FAST_CONFIRM_SECONDS", 30)
    queued = []

    async def q(conn, cmd, wait_s=6.0, **a):
        queued.append((cmd, a))
        return f"#{a['pid']} holding"
    monkeypatch.setattr(tc, "_queue_and_wait", q)
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    conn = bot._tconn()
    store.kv_set(conn, "fast-prompts", {"7": store.now_ms() - 5_000, "8": store.now_ms() - 60_000})
    out = await bot._cmd_yes()
    assert queued == [("hold", {"pid": 7})] and "#7 holding" in out
    assert "nothing to confirm" in await bot._cmd_yes()                   # used up


async def test_trader_starts_a_due_scheduled_entry(tmp_path):
    import trader as trmod
    conn = store.connect(tmp_path / "t.db")
    ran, alerts = [], []

    class N:
        async def alert(self, m):
            alerts.append(m)
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.n = conn, N()

    async def run_command(cmd, a):
        ran.append((cmd, a))
        return "#5"
    t.run_command = run_command
    store.kv_set(conn, "sched-enter-UMA", {"cmd": "enter", "args": {"notional": 500.0, "key": "UMA"},
                                           "at": store.now_ms() + 60_000})
    await t._run_scheduled_entries()
    assert not ran
    store.kv_set(conn, "sched-enter-UMA", {"cmd": "enter", "args": {"notional": 500.0, "key": "UMA"},
                                           "at": store.now_ms() - 1})
    await t._run_scheduled_entries()
    assert ran == [("enter", {"notional": 500.0, "key": "UMA"})] and "scheduled entry of $500 a leg started (#5)" in alerts[0]
    assert store.kv_get(conn, "sched-enter-UMA") is None
