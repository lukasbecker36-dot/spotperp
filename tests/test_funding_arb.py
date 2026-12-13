"""Funding-arb screener: pairing, funding windows, net edge, alerts, and the bot's read commands."""
from __future__ import annotations

import json
import time

import pytest

import config
import control_bot
import funding_arb as fa

H = 3_600_000
NOW = 1_800_000_000_000


def test_pairs_match_coins_to_coins_and_stocks_to_stocks():
    aster = {"BTCUSDT": {"base": "BTC", "stock": False}, "1000PEPEUSDT": {"base": "1000PEPE", "stock": False},
             "BBUSDT": {"base": "BB", "stock": False}, "BBXUSDT": {"base": "BBX", "stock": True},
             "TSLAUSDT": {"base": "TSLA", "stock": True}, "SAMSUNGUSDT": {"base": "SAMSUNG", "stock": True},
             "ONLYASTERUSDT": {"base": "X", "stock": False}}
    hl = {"": ["BTC", "kPEPE", "BB", "ETH"], "xyz": ["xyz:TSLA", "xyz:BB", "xyz:SMSN", "xyz:NVDA"]}
    got = {p.key: (p.aster_symbol, p.kind) for p in fa.match_pairs(aster, hl)}
    assert got == {"BTC": ("BTCUSDT", "coin"), "kPEPE": ("1000PEPEUSDT", "coin"), "BB": ("BBUSDT", "coin"),
                   "xyz:TSLA": ("TSLAUSDT", "stock"), "xyz:BB": ("BBXUSDT", "stock"),
                   "xyz:SMSN": ("SAMSUNGUSDT", "stock")}


def test_window_rate_is_per_hour_and_needs_coverage():
    hourly = [(NOW - i * H, 0.0001) for i in range(48)]
    assert fa.window_rate(hourly, NOW, 24) == pytest.approx(0.0001)
    eight = [(NOW - i * 8 * H, 0.0008) for i in range(10)]          # 8 bp per 8h = 1 bp/h
    assert fa.window_rate(eight, NOW, 24, 8) == pytest.approx(0.0001)
    assert fa.window_rate(hourly, NOW, 72) is None                   # only 48h of history


def _row(aster_rate=0.0016, hl_rate=0.00001, aster_hist_rate=0.0016, hl_hist_rate=0.00001, interval=8.0,
         vol=5e6, aster_px=(100.0, 100.02), hl_px=(100.0, 100.02), kind="coin"):
    pair = fa.Pair("XYZ", "XYZ", "XYZUSDT", kind)
    ah = [(NOW - i * int(interval) * H, aster_hist_rate) for i in range(int(200 / interval))]
    hh = [(NOW - i * H, hl_hist_rate) for i in range(200)]
    return fa.build_row(pair, aster_rate=aster_rate, aster_interval_h=interval, next_aster_ms=NOW + H,
                        hl_rate_h=hl_rate, aster_bid=aster_px[0], aster_ask=aster_px[1], hl_bid=hl_px[0],
                        hl_ask=hl_px[1], aster_vol=vol, hl_vol=vol, aster_hist=ah, hl_hist=hh, now_ms=NOW)


def test_row_direction_and_net_edge():
    r = _row()                       # Aster 16bp/8h = 2bp/h, HL 0.1bp/h -> gap 1.9bp/h, short Aster
    assert r.direction == 1 and r.est_gap_h == pytest.approx(0.00019)
    assert r.cost_bps == pytest.approx(2 * (3.5 + 4.5) + 2 + 2, abs=0.05)
    assert r.net_hold_bps == pytest.approx(1.9 * 168 - r.cost_bps, rel=1e-3)
    assert r.alertable and r.net_apr > 1.0
    flipped = _row(aster_rate=-0.0016, hl_rate=0.0001, aster_hist_rate=-0.0016, hl_hist_rate=0.0001)
    assert flipped.direction == -1 and flipped.alertable


def test_disagreeing_gaps_or_thin_volume_never_alert():
    r = _row(aster_hist_rate=-0.0016)            # predicted gap positive, history negative
    assert r.direction == 0 and not r.alertable and "disagree" in r.why_not
    thin = _row(vol=100_000)
    assert not thin.alertable and "volume" in thin.why_not
    apart = _row(aster_px=(103.0, 103.02))
    assert not apart.alertable and "apart" in apart.why_not
    small = _row(aster_rate=0.00012, aster_hist_rate=0.00012)    # ~1.5bp/h... no: 0.15bp/h gap -> below costs
    assert small.net_apr < config.FUNDING_ALERT_MIN_APR and not small.alertable


def test_alert_after_sustain_once_then_fade_and_rearm():
    st = fa.AlertState()
    kw = dict(min_apr=0.25, min_vol=500_000, sustain_s=900)
    good = _row()
    assert fa.plan_alerts([good], st, NOW, **kw) == []                       # just started clearing the bar
    assert fa.plan_alerts([good], st, NOW + 600_000, **kw) == []
    msgs = fa.plan_alerts([good], st, NOW + 900_000, **kw)
    assert len(msgs) == 1 and "short Aster / long HL" in msgs[0] and "XYZ" in msgs[0]
    assert fa.plan_alerts([good], st, NOW + 2_000_000, **kw) == []          # once per episode
    weak = _row(aster_rate=0.0002, aster_hist_rate=0.0002)
    faded = fa.plan_alerts([weak], st, NOW + 3_000_000, **kw)
    assert len(faded) == 1 and "faded" in faded[0] and "XYZ" not in st.alerted
    st2 = fa.AlertState.load(json.loads(json.dumps(st.dump())))             # survives a restart
    assert fa.plan_alerts([good], st2, NOW + 4_000_000, **kw) == []          # re-armed: sustain again
    assert len(fa.plan_alerts([good], st2, NOW + 4_900_000, **kw)) == 1


def test_direction_flip_closes_the_episode():
    st = fa.AlertState()
    kw = dict(min_apr=0.25, min_vol=500_000, sustain_s=0)
    assert len(fa.plan_alerts([_row()], st, NOW, **kw)) == 1
    flip = _row(aster_rate=-0.0016, hl_rate=0.0001, aster_hist_rate=-0.0016, hl_hist_rate=0.0001)
    msgs = fa.plan_alerts([flip], st, NOW + H, **kw)
    assert len(msgs) == 1 and "direction flipped" in msgs[0]


def test_settings_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FUNDING_SETTINGS_FILE", tmp_path / "s.json")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert fa.load_settings()["min_apr"] == config.FUNDING_ALERT_MIN_APR
    fa.save_settings(min_apr=0.4, alerts=False)
    s = fa.load_settings()
    assert s["min_apr"] == 0.4 and s["alerts"] is False


def _snap(tmp_path, monkeypatch, rows):
    p = tmp_path / "f.json"
    p.write_text(json.dumps({"ts_ms": int(time.time() * 1000), "rows": [r.to_dict() for r in rows],
                             "n_pairs": len(rows), "history_pairs": len(rows),
                             "settings": {"alerts": True, "min_apr": 0.25, "min_vol": 5e5}}))
    monkeypatch.setattr(config, "FUNDING_SNAPSHOT_FILE", p)
    monkeypatch.setattr(config, "BASIS_STATS_FILE", tmp_path / "nobasis.json")
    monkeypatch.setattr(config, "TRADE_DB_FILE", tmp_path / "trades.db")


async def test_bot_screen_and_pair(tmp_path, monkeypatch):
    good, none = _row(), _row(aster_hist_rate=-0.0016)
    none.key, none.aster_symbol = "xyz:TSLA", "TSLAUSDT"
    _snap(tmp_path, monkeypatch, [good, none])
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    board = bot._cmd_screen([])
    assert "XYZ" in board and "S.Ast L.HL" in board and "ALERT" in board and "TSLA" not in board
    assert "xyz:TSLA" in bot._cmd_screen(["all"])
    assert "short Aster / long HL" in (await bot._cmd_pair(["xyzusdt"]))
    assert "TSLAUSDT" in (await bot._cmd_pair(["TSLA"]))
    assert "isn't listed" in (await bot._cmd_pair(["NOPE"]))


def test_bot_alert_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FUNDING_SETTINGS_FILE", tmp_path / "s.json")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    assert "30%/yr" in bot._cmd_alert(["30"])
    assert "OFF" in bot._cmd_alert(["off"])
    assert "$1,000k" in bot._cmd_alert(["vol", "1000000"])


def test_unscored_pair_shows_todays_gap_not_a_costs_only_net():
    r = _row(aster_rate=-0.0002, hl_rate=0.0000125, interval=4.0)    # -0.5bp/h vs +0.125bp/h: long Aster
    r.aster_hist = None
    d = r.to_dict()
    d.update(direction=0, gap_24h_h=None, gap_3d_h=None, why_not="no funding history yet")
    out = fa.format_pair(d, 5)
    assert "not scored (no funding history yet)" in out and "long Aster / short HL" in out
    assert "net over" not in out
    held = abs(d["gap_now_h"]) * 168 * 1e4 - d["cost_bps"]
    assert f"{held:+.0f}bp" in out
    board = fa.format_board([d], 15, 5, 0.25, show_all=True)
    line = board.splitlines()[3]
    assert line.startswith("XYZ") and "no gap" in line and "+0%" in line      # no carry counted


def test_oi_capped_pair_is_hidden_and_never_alerts():
    r = _row(aster_rate=-0.0002, hl_rate=0.0000125, interval=4.0)
    r.hl_oi_capped = True
    assert fa.why_not(r) == "HL open interest at cap"
    d = r.to_dict()
    board = fa.format_board([d], 15, 5, 0.25, show_all=True)
    assert f"hidden, HL open interest at cap: {d['key']}" in board
    assert not any(l.startswith(d["key"][:11] + " ") for l in board.splitlines()[3:-1])


async def test_history_extends_incrementally_and_trims_to_the_window():
    import live_monitor
    calls = []

    async def fetch(since):
        calls.append(since)
        return [(since + 5, 0.1)]
    got = await live_monitor.Engine._extend([(100, 0.0), (200, 0.0)], 150, fetch)
    assert calls == [201] and got == [(200, 0.0), (206, 0.1)]
    assert await live_monitor.Engine._extend(None, 150, fetch) == [(155, 0.1)] and calls[-1] == 150


def test_basis_series_directions_and_percentiles():
    import basis
    q = basis.quad(a_bid=100.0, a_ask=100.1, h_bid=99.9, h_ask=100.0, h_mid=99.95)
    assert q["aa_hb"] > q["aa_hm"] > q["ab_hm"] > q["ab_ha"] - 1e-9
    assert basis.legs(-1)["enter_tt"] == "aa_hb" and basis.legs(1)["enter_tt"] == "ab_ha"
    h = basis.BasisHistory(keep_hours=200)
    for i in range(100):                              # one sample a minute, aa_hb = 0..99
        h.add("X", NOW - (99 - i) * 60_000, {"aa_hb": float(i), "aa_hm": 0.0, "ab_ha": 0.0, "ab_hm": 0.0})
    st = h.stats(NOW)["X"]
    assert st["aa_hb"]["24h"] == pytest.approx([9.9, 49.5, 89.1], abs=0.01)
    h.trim(NOW + 200 * 3_600_000 - 50 * 60_000)       # drops samples older than the keep window
    assert len(h.ts["X"]) == 51                       # samples at or after the cut stay


def test_basis_log_round_trip(tmp_path):
    import basis
    basis.append_log(tmp_path, NOW - 60_000, [("BTC", 100.0, 100.1, 99.9, 100.0, 99.95)])
    basis.append_log(tmp_path, NOW, [("BTC", 100.0, 100.2, 99.9, 100.0, 99.95)])
    h = basis.load_logs(tmp_path, NOW)
    assert len(h.ts["BTC"]) == 2


def test_pair_detail_shows_books_basis_and_funding_table():
    r = _row(interval=4.0).to_dict()
    books = {"aster": {"bids": [(100.0, 5.0)], "asks": [(100.02, 5.0)]}, "hl": None}
    st = {"hours": 30.0, "ab_ha": {"24h": [-3.0, -1.0, 2.5], "7d": None}}
    out = fa.format_pair(r, 3, books, st)
    assert "ASTER" in out and "HL: no book" in out and "ask       100.02" in out
    # short Aster entry = Aster bid / HL ask: a high basis is good, so the edge keeps the sign
    assert "enter T/T" in out and "-3.0/-1.0/+2.5" in out and "+ = in your favour" in out
    assert "funding %/yr" in out and "gap A-HL" in out and "covers 30h" in out


def test_edge_sign_is_positive_when_in_your_favour():
    import basis
    # the user's AERO fill: long Aster, rest-sell HL at 0.31133, take Aster ask 0.3113 -> bought 1bp cheaper
    books = {"aster": {"bids": [(0.3108, 1)], "asks": [(0.3113, 1)]},
             "hl": {"bids": [(0.3111, 1)], "asks": [(0.31133, 1)]}}
    e = basis.live_maker_edges(books, -1)
    assert e["enter_mk"] == pytest.approx(0.96, abs=0.01)
    assert e["exit_mk"] == pytest.approx((0.3108 / 0.3111 - 1) * 1e4, abs=0.01) and e["exit_mk"] < 0
    assert basis.edge(5.0, "enter_tt", -1) == -5.0 and basis.edge(5.0, "exit_tt", -1) == 5.0
    assert basis.edge(5.0, "enter_tt", 1) == 5.0 and basis.edge(5.0, "exit_tt", 1) == -5.0
    assert basis.edge_pcts([-3.0, 1.0, 4.0], "enter_tt", -1) == [-4.0, -1.0, 3.0]


def test_time_to_profit():
    # 30bp to win back (16 fees + 14 basis lost), gap 1bp/h in the trade's favour -> 30h
    assert fa.time_to_profit(-14.0, 16.0, -0.0001, -1) == "30h"
    assert fa.time_to_profit(-14.0, 16.0, 0.0001, -1) == "never"          # funding runs against the trade
    assert fa.time_to_profit(20.0, 16.0, 0.0001, 1) == "now"              # basis alone covers the fees
    assert fa.time_to_profit(0.0, 48.0, 0.00001, 1) == "20.0d"            # 48bp at 0.1bp/h = 480h



def _scored_row(entry_basis_bps: float, carry_apr: float):
    """A short-Aster row (d=+1) whose Aster bid sits `entry_basis_bps` over HL mid: entry edge = that."""
    r = _row().to_dict()
    r.update(direction=1, est_gap_h=carry_apr / 8760, hl_mid=100.0, hl_bid=99.99, hl_ask=100.01,
             aster_bid=100.0 * (1 + entry_basis_bps / 1e4), aster_ask=100.0 * (1 + entry_basis_bps / 1e4) + 0.01,
             alertable=True, why_not="")
    return r


def test_screen_score_counts_entry_basis_good_exit_fees_and_carry(monkeypatch):
    monkeypatch.setattr(config, "SCREEN_SCORE_HOLD_HOURS", 24.0)
    r = _scored_row(8.0, 0.876)                         # +8bp entry edge; 0.876/yr = 1bp/h carry
    # 24h basis history (aa_hm = the short-Aster EXIT series): exit edge = -basis
    st = {"ab_hm": {"24h": [-2.0, 1.0, 6.0]}, "aa_hm": {"24h": [-5.0, 0.0, 3.0]}}
    sc = fa.screen_score(r, st)
    assert sc["entry_now"] == pytest.approx(8.0, abs=0.01)
    assert (sc["entry_p10"], sc["entry_p90"]) == (-2.0, 6.0)
    assert sc["exit_p90"] == pytest.approx(5.0)          # exit edge = -basis: its p90 is -(-5)
    assert sc["carry"] == pytest.approx(24.0, abs=0.01)
    assert sc["score"] == pytest.approx(8.0 + 5.0 - sc["fees"] + 24.0, abs=0.05)
    # No history: the exit edge NOW stands in, and the board marks it.
    assert not fa.screen_score(r, None)["history"]


def test_screen_ranks_by_score_not_by_funding_alone():
    rich_basis = _scored_row(30.0, 0.2)                 # small carry, but a rich entry
    rich_basis["key"] = "RICH"
    carry_only = _scored_row(-10.0, 0.5)                # bigger carry, entering at a bad basis
    carry_only["key"] = "CARRY"
    # Both pairs' basis normally sits near 0: a +30bp entry is a dislocation worth capturing.
    normal = {"ab_hm": {"24h": [-3.0, 0.0, 3.0]}, "aa_hm": {"24h": [-3.0, 0.0, 3.0]}}
    board = fa.format_board([carry_only, rich_basis], 15, 5, 0.25,
                            bstats_all={"RICH": normal, "CARRY": normal})
    rows = [l.split()[0] for l in board.splitlines()[3:5]]
    assert rows == ["RICH", "CARRY"]
    # Without history the exit edge NOW stands in (~ minus the entry edge), so a rich entry gets no
    # credit until the pair's history says the basis normally sits elsewhere — and the row is marked.
    bare = fa.format_board([rich_basis], 15, 5, 0.25)
    assert "?" in bare.splitlines()[3]
    assert fa.screen_score(rich_basis, None)["score"] < fa.screen_score(rich_basis, normal)["score"]


def test_hl_touch_series_and_maker_edges():
    import basis
    q = basis.quad(100.0, 100.1, 99.8, 100.2, 100.0, h_tbid=99.95, h_task=100.05)
    assert q["ab_htb"] == pytest.approx((100.0 / 99.95 - 1) * 1e4)
    assert q["aa_hta"] == pytest.approx((100.1 / 100.05 - 1) * 1e4)
    # Long Aster / short HL exits sell Aster bid + buy back HL at its BEST BID (resting): touch, not mid.
    e, how = basis.maker_now(q, -1, "exit")
    assert how == "touch" and e == pytest.approx(basis.edge(q["ab_htb"], "exit", -1))
    bare = basis.quad(100.0, 100.1, 99.8, 100.2, 100.0)                  # HL touch not streamed
    assert bare["ab_htb"] != bare["ab_htb"]                              # NaN
    assert basis.maker_now(bare, -1, "exit")[1] == "mid"


def test_maker_percentiles_switch_to_the_touch_once_it_covers_the_window():
    import basis
    h = basis.BasisHistory(keep_hours=200)
    for i in range(100):                    # 100 samples; touch only on the last `k`
        touch = i >= 40
        h.add("X", NOW - (99 - i) * 60_000, basis.quad(100.0, 100.1, 99.8, 100.2, 100.0,
                                                    *((99.9, 100.1) if touch else (0, 0))))
    st = h.stats(NOW)["X"]
    assert st["ab_htb"]["n"]["24h"] == 60 and st["ab_hm"]["n"]["24h"] == 100
    pc, how = basis.maker_pcts(st, -1, "exit")
    assert how == "touch"                                                 # 60% >= 50% coverage
    assert pc[1] == pytest.approx(basis.edge((100.0 / 99.9 - 1) * 1e4, "exit", -1), abs=0.01)
    h2 = basis.BasisHistory(keep_hours=200)
    for i in range(100):
        touch = i >= 80                                                   # only 20%: still mid
        h2.add("X", NOW - (99 - i) * 60_000, basis.quad(100.0, 100.1, 99.8, 100.2, 100.0,
                                                     *((99.9, 100.1) if touch else (0, 0))))
    assert basis.maker_pcts(h2.stats(NOW)["X"], -1, "exit")[1] == "mid"


def test_basis_log_keeps_touch_columns_and_old_files_still_load(tmp_path):
    import basis
    old = basis.log_path(tmp_path, NOW)
    old.write_text("ts_ms,key,a_bid,a_ask,h_bid,h_ask,h_mid\n")          # a day file from before
    basis.append_log(tmp_path, NOW, [("X", 100.0, 100.1, 99.8, 100.2, 100.0, 99.9, 100.1)])
    assert old.read_text().splitlines()[1].count(",") == 6              # kept the narrow header's width
    new_day = NOW + 86_400_000
    basis.append_log(tmp_path, new_day, [("X", 100.0, 100.1, 99.8, 100.2, 100.0, 99.9, 100.1)])
    h = basis.load_logs(tmp_path, new_day + 60_000, hours=48)
    st = h.stats(new_day + 60_000)["X"]
    assert st["ab_htb"]["n"]["24h"] == 1 and st["ab_hm"]["n"]["7d"] == 2


def test_screen_marks_an_exit_p90_still_priced_at_mid():
    r = _scored_row(8.0, 0.876)
    mid_only = {"ab_hm": {"24h": [-2.0, 1.0, 6.0], "n": {"24h": 100}},
                "aa_hm": {"24h": [-5.0, 0.0, 3.0], "n": {"24h": 100}}}
    board = fa.format_board([r], 15, 5, 0.25, bstats_all={"XYZ": mid_only})
    assert "+5.0*" in board.splitlines()[3]
    touch = dict(mid_only, aa_hta={"24h": [-4.0, -1.0, 2.0], "n": {"24h": 90}})
    sc = fa.screen_score(r, touch)
    assert sc["priced"] == "touch" and sc["exit_p90"] == pytest.approx(4.0)


async def test_engine_streams_hl_touch_for_positions_and_the_top_of_the_board(tmp_path, monkeypatch):
    import live_monitor
    import store
    monkeypatch.setattr(config, "TRADE_DB_FILE", tmp_path / "t.db")
    monkeypatch.setattr(config, "HL_TOUCH_WATCH_TOP", 2)
    monkeypatch.setattr(config, "HL_TOUCH_WATCH_MAX", 3)
    conn = store.connect()
    store.create(conn, key="HELD", aster_symbol="HELDUSDT", hl_coin="HELD", kind="coin", direction=1,
                 maker="hl", state=store.OPEN, target_notional=100.0)

    class B:
        hl_coins: set = set()

        async def watch_hl(self, c):
            self.hl_coins.add(c)
    e = live_monitor.Engine.__new__(live_monitor.Engine)
    e.books = B()
    rows = []
    for k, apr_ in (("A", 0.5), ("B", 0.9), ("C", 0.7), ("D", 0.1)):
        r = _row()
        r.key, r.net_apr = k, apr_
        rows.append(r)
    await e._watch_touch(rows)
    assert e.books.hl_coins == {"HELD", "B", "C"}                     # the position + the best 2 by net


def test_screen_scores_the_entry_edge_held_for_two_minutes(monkeypatch):
    monkeypatch.setattr(config, "SCREEN_EDGE_HOLD_SECONDS", 120)
    from types import SimpleNamespace as NS
    hold = fa.EdgeHold()

    def row(hl_mid):                                   # Aster 100/100.02; HL maker edge moves with HL mid
        return NS(key="XYZ", aster_bid=100.0, aster_ask=100.02, hl_bid=hl_mid - 0.01, hl_ask=hl_mid + 0.01,
                  hl_mid=hl_mid, hl_tbid=0.0, hl_task=0.0, held={})
    # short Aster entry edge = Aster bid / HL mid - 1: +10bp, then a one-scan spike to +30bp
    r0 = row(99.90)
    hold.update([r0], 0)
    assert r0.held["secs"] == 0                        # just seen: not held yet
    r1 = row(99.90)
    hold.update([r1], 60_000)
    r2 = row(99.70)                                    # the spike
    hold.update([r2], 120_000)
    assert r2.held["secs"] >= 120
    assert r2.held["enter1"] == pytest.approx(10.0, abs=0.05)      # the spike didn't hold: +10 scores
    r3 = row(99.70)
    hold.update([r3], 180_000)
    assert r3.held["enter1"] == pytest.approx(10.0, abs=0.05)      # the -120s scan is still +10
    r4 = row(99.70)
    hold.update([r4], 240_000)
    assert r4.held["enter1"] == pytest.approx(30.1, abs=0.1)       # +30 held for 2 minutes: now it counts
    d = {**vars(r4), "direction": 1, "gap_now_h": 0.0001, "est_gap_h": 0.0, "kind": "coin"}
    sc = fa.screen_score(d, None)
    assert sc["held"] and sc["entry_now"] == pytest.approx(30.1, abs=0.1)
    d0 = {**vars(r0), "direction": 1, "gap_now_h": 0.0001, "est_gap_h": 0.0, "kind": "coin"}
    assert not fa.screen_score(d0, None)["held"]


def test_aster_settlement_warning_when_it_charges_or_pays(monkeypatch):
    monkeypatch.setattr(config, "ASTER_FUNDING_SOON_MINUTES", 60)
    now = int(time.time() * 1000)
    # Short Aster / long HL: Aster -0.04%/8h CHARGES the short; HL -0.05%/h pays the long 5bp an hour.
    r = _row(aster_rate=-0.0004, hl_rate=-0.0005, aster_hist_rate=-0.0004, hl_hist_rate=-0.0005)
    assert r.direction == 1
    r.next_aster_ms = now + 23 * 60_000
    s = fa.aster_settlement(r, 1, now)
    assert s["soon"] and s["bp"] == pytest.approx(-4.0) and s["hl_h"] == pytest.approx(5.0)
    line = fa.settlement_line(s)
    assert line.startswith("⚠️ ASTER FUNDING CHARGES YOU -4.0bp (8h worth") and "in 23m" in line
    assert "0.8h of HL's hourly funding to earn back" in line and "wait until just after it" in line
    d = r.to_dict()
    board = fa.format_board([d], 15, 5, 0.25)
    assert "⚠Ast-4bp 23m" in board and "Aster settles within 60m" in board and "XYZ: ⚠️ ASTER FUNDING CHARGES" in board
    pair = fa.format_pair(d, 5)
    assert pair.splitlines()[1].startswith("⚠️ ASTER FUNDING CHARGES YOU")
    assert "CHARGES YOU" in fa.format_alert(r)
    # Paying side: Aster +0.16%/8h pays the short 16bp at settlement.
    p = _row()
    p.next_aster_ms = now + 10 * 60_000
    lp = fa.settlement_line(fa.aster_settlement(p, 1, now))
    assert lp.startswith("💰 ASTER FUNDING PAYS YOU +16.0bp") and "entering before it collects it" in lp
    assert "💰Ast+16bp 10m" in fa.format_board([p.to_dict()], 15, 5, 0.25)
    # Not near: nothing in alerts / screen, a plain line in /pair.
    p.next_aster_ms = now + 3 * 3_600_000
    assert fa.settlement_line(fa.aster_settlement(p, 1, now)) == ""
    assert "next Aster settlement pays you +16.0bp" in fa.format_pair(p.to_dict(), 5)
    assert "Aster settles within" not in fa.format_board([p.to_dict()], 15, 5, 0.25)


async def test_enter_reply_warns_about_a_near_aster_charge(tmp_path, monkeypatch):
    import trade_cmds as tc
    import store

    async def fake_queue(conn, cmd, wait_s=6.0, **a):
        return "queued"
    monkeypatch.setattr(tc, "_queue_and_wait", fake_queue)
    r = _row(aster_rate=-0.0004, hl_rate=-0.0005, aster_hist_rate=-0.0004, hl_hist_rate=-0.0005)
    r.next_aster_ms = int(time.time() * 1000) + 5 * 60_000
    d = r.to_dict()
    conn = store.connect(tmp_path / "t.db")
    out = await tc.cmd_enter(conn, ["XYZ", "300"], lambda rows, q: d, [d])
    assert out.startswith("NOT started: ⚠️ ASTER FUNDING CHARGES YOU -4.0bp") and "at=after" in out
    out = await tc.cmd_enter(conn, ["XYZ", "300", "force"], lambda rows, q: d, [d])
    assert "entering XYZ short Aster / long HL" in out and "⚠️ ASTER FUNDING CHARGES YOU -4.0bp" in out
    out = await tc.cmd_enter(conn, ["XYZ", "300", "at=after"], lambda rows, q: d, [d])
    assert "entry of $300 a leg (short Aster / long HL, floor +0bp (default)) scheduled for" in out
    s = store.kv_get(conn, "sched-enter-XYZ")
    assert s["cmd"] == "enter" and s["at"] == r.next_aster_ms + 120_000 and s["args"]["direction"] == 1
    assert "⏰ scheduled entry XYZ $300 a leg" in tc.cmd_orders(conn, [d], {})
    assert "scheduled entry for XYZ dropped" in await tc.cmd_simple(conn, "cancel", ["XYZ"])
    assert store.kv_get(conn, "sched-enter-XYZ") is None
    # A settlement that PAYS: no hold-off.
    p = _row()
    p.next_aster_ms = int(time.time() * 1000) + 5 * 60_000
    dp = p.to_dict()
    out = await tc.cmd_enter(conn, ["XYZ", "300"], lambda rows, q: dp, [dp])
    assert "entering XYZ" in out and "💰 ASTER FUNDING PAYS YOU" in out


def test_exit_timing_after_funding_flips(monkeypatch):
    monkeypatch.setattr(config, "FUNDING_TIMING_HEADSUP_MINUTES", 60)
    monkeypatch.setattr(config, "FUNDING_TIMING_AFTER_MINUTES", 20)
    now = int(time.time() * 1000)
    # Held short Aster / long HL (UMA): Aster -0.1222%/4h CHARGES the short 122bp, HL -0.264%/h... per hour
    # 26.4bp paid to the long -> next 4h nets -122 + 105.6 = -16.6bp: get out after HL's last hour.
    r = _row(interval=4.0)
    r.aster_now_h, r.hl_now_h, r.aster_interval_h = -0.01222 / 4, -0.00264, 4.0
    d = r.to_dict()
    d["next_aster_ms"] = now + 150 * 60_000
    assert fa.exit_timing(d, 1, now) is None                       # 2.5h out: too early to say anything
    d["next_aster_ms"] = now + 100 * 60_000
    t = fa.exit_timing(d, 1, now)
    assert t["case"] == "A" and t["phase"] == "headsup" and "the next 4h nets -16.6bp" in t["text"]
    assert "get out between" in t["text"]
    d["next_aster_ms"] = now + 40 * 60_000
    t = fa.exit_timing(d, 1, now)
    assert t["phase"] == "window" and "EXIT WINDOW OPEN" in t["text"] and "dodges the -122.2bp charge" in t["text"]
    # HL paying more than Aster charges: funding still nets positive -> no alert.
    d["hl_now_h"] = -0.004
    assert fa.exit_timing(d, 1, now) is None
    # Mirror (case B): Aster PAYS the held side at settlement, HL charges hourly, nets negative.
    d.update(hl_now_h=0.004, aster_now_h=0.0008 / 4)              # +8bp at settlement, -40bp/h on HL
    d["next_aster_ms"] = now + 30 * 60_000
    t = fa.exit_timing(d, 1, now)
    assert t["case"] == "B" and t["phase"] == "headsup" and "Hold through" in t["text"]
    d["next_aster_ms"] = now + (4 * 60 - 5) * 60_000             # settled 5 minutes ago
    t = fa.exit_timing(d, 1, now)
    assert t["phase"] == "now" and "EXIT NOW" in t["text"]
    d.update(aster_now_h=-0.0008 / 4)                              # both against
    assert fa.exit_timing(d, 1, now)["case"] == "C"


def test_dislocation_flag_when_aster_lags_a_sharp_hl_move(monkeypatch):
    monkeypatch.setattr(config, "SCREEN_EDGE_HOLD_SECONDS", 120)
    monkeypatch.setattr(config, "DISLOCATION_OVER_P90_BPS", 15)
    monkeypatch.setattr(config, "DISLOCATION_MOVE_BPS", 150)
    monkeypatch.setattr(config, "DISLOCATION_MOVE_MINUTES", 30)
    hold = fa.EdgeHold()
    st = {"ab_hm": {"24h": [-10.0, 0.0, 10.0], "n": {"24h": 100}}}    # short-Aster entry (HL mid) p90 +10
    rows = []
    for i, hl in enumerate([100.0] * 5 + [98.0, 97.0, 96.6, 96.6, 96.6]):  # HL falls 3.4% over ~10 min
        r = _row()
        aster_bid = 96.6 * 1.004 if i >= 7 else hl                  # Aster lags: 40bp over HL once it settles
        r.aster_bid, r.aster_ask, r.hl_bid, r.hl_ask, r.hl_mid = aster_bid, aster_bid + 0.02, hl - 0.01, hl + 0.01, hl
        hold.update([r], i * 60_000)
        rows.append(r)
    d = rows[-1].to_dict()
    x = fa.dislocation(d, st)
    assert x and x["direction"] == 1 and x["entry"] == pytest.approx(40.0, abs=1) and x["over"] > 25
    assert x["move_bps"] == pytest.approx(-340, abs=2)
    board = fa.format_board([d], 15, 5, 0.25, show_all=True, bstats_all={"XYZ": st})
    assert "DISLOC" in board and "DISLOCATIONS" in board and "Aster is lagging" in board and "lock=10" in board
    assert "DISLOCATION — XYZ" in fa.format_pair(d, 5, None, st)
    quiet = _row().to_dict()                                          # no move history: never flagged
    assert fa.dislocation(quiet, st) is None


async def test_window_entry_for_a_settlement_that_pays(tmp_path, monkeypatch):
    import trade_cmds as tc
    import store
    monkeypatch.setattr(config, "ENTRY_WINDOW_MINUTES", 60)
    monkeypatch.setattr(config, "ENTRY_TIMEOUT_MINUTES", 60)
    queued = []

    async def fake_queue(conn, cmd, wait_s=6.0, **a):
        queued.append((cmd, a))
        return "#7"
    monkeypatch.setattr(tc, "_queue_and_wait", fake_queue)
    conn = store.connect(tmp_path / "t.db")
    now = int(time.time() * 1000)
    # Long Aster on a negative Aster rate: the settlement PAYS the long 16bp.
    r = _row(aster_rate=-0.0016, hl_rate=0.0001, aster_hist_rate=-0.0016, hl_hist_rate=0.0001)
    assert r.direction == -1
    r.next_aster_ms = now + 150 * 60_000
    d = r.to_dict()
    out = await tc.cmd_enter(conn, ["XYZ", "500", "-20", "at=window"], lambda rows, q: d, [d])
    s = store.kv_get(conn, "sched-enter-XYZ")
    assert "floor -20bp" in out and s["args"]["min_edge"] == -20.0
    assert "scheduled for" in out and "the hour before Aster settles" in out and "pays long Aster / short HL +16.0bp" in out
    assert s["window"] and s["at"] == pytest.approx(r.next_aster_ms - 3_600_000, abs=1000)
    assert s["args"]["minutes"] == pytest.approx(59, abs=0.2) and not queued
    # Inside the window already: goes now, timeout capped at the settlement.
    store.kv_set(conn, "sched-enter-XYZ", None)
    d["next_aster_ms"] = now + 20 * 60_000
    out = await tc.cmd_enter(conn, ["XYZ", "500", "at=window"], lambda rows, q: d, [d])
    assert "in the window now" in out and queued[0][1]["minutes"] == pytest.approx(19, abs=0.2)
    # A settlement that CHARGES the side: refused, at=after suggested.
    c = _row(aster_rate=0.0016, hl_rate=0.0003, aster_hist_rate=0.0016, hl_hist_rate=0.0003).to_dict()
    c["next_aster_ms"] = now + 150 * 60_000
    out = await tc.cmd_enter(conn, ["XYZ", "500", "long", "at=window"], lambda rows, q: c, [c])
    assert "is for a settlement that PAYS your side" in out and "at=after" in out


async def test_trader_skips_a_window_entry_whose_settlement_no_longer_pays(tmp_path, monkeypatch):
    import json as _json
    import store
    import trader as trmod
    now = int(time.time() * 1000)
    settle = now + 30 * 60_000
    row = {"key": "XYZ", "aster_now_h": 0.0002, "hl_now_h": 0.0, "aster_interval_h": 8.0, "next_aster_ms": settle}
    snap = tmp_path / "snap.json"
    snap.write_text(_json.dumps({"rows": [row]}))
    monkeypatch.setattr(config, "FUNDING_SNAPSHOT_FILE", snap)
    conn = store.connect(tmp_path / "t.db")
    ran, alerts = [], []

    class N:
        async def alert(self, m):
            alerts.append(m)
    t = trmod.Trader.__new__(trmod.Trader)
    t.conn, t.n = conn, N()

    async def run_command(cmd, a):
        ran.append(cmd)
        return "#1"
    t.run_command = run_command
    sched = {"cmd": "enter", "args": {"notional": 500.0}, "at": now - 1, "window": True, "direction": -1,
             "settle_ms": settle}
    store.kv_set(conn, "sched-enter-XYZ", sched)
    await t._run_scheduled_entries()                     # rate turned positive: now CHARGES the long
    assert not ran and "window entry NOT started" in alerts[-1] and "charges" in alerts[-1]
    row["aster_now_h"] = -0.0002
    snap.write_text(_json.dumps({"rows": [row]}))
    store.kv_set(conn, "sched-enter-XYZ", sched)
    await t._run_scheduled_entries()
    assert ran == ["enter"]


def _hist(rate_fn, days=30, every_h=8):
    end = NOW - NOW % H
    return [(end - k * every_h * H, rate_fn(k)) for k in range(int(days * 24 / every_h), -1, -1)]


def test_stability_steady_vs_flipping():
    steady = fa.stability(_hist(lambda k: 0.0008), _hist(lambda k: 0.00001, every_h=1), 8, NOW)
    assert steady["eff"] > 0.99 and steady["dir"] == 1 and steady["days_right"] == 1.0 and steady["days"] > 29
    flip = fa.stability(_hist(lambda k: 0.004 if (k // 3) % 2 else -0.004), _hist(lambda k: 0.0, every_h=1), 8, NOW)
    assert flip["eff"] < 0.2 and 0.3 < flip["days_right"] < 0.7
    assert fa.stability(_hist(lambda k: 0.0008, days=3), _hist(lambda k: 0.0, days=3, every_h=1), 8, NOW) is None


def test_slow_carry_mode_uses_3d_and_7d():
    assert fa.estimate_slow(0.0001, 0.0002) == (1, 0.0001)
    assert fa.estimate_slow(0.0001, -0.0002) == (0, 0.0)
    # today's gap flipped against a steady week: fast says no consistent gap, slow keeps the week's side
    p = fa.Pair("XYZ", "XYZ", "XYZUSDT", "coin")
    ah = [(NOW - i * 8 * H, 0.0016) for i in range(25)]
    hh = [(NOW - i * H, 0.00001) for i in range(200)]
    kw = dict(aster_rate=-0.0016, aster_interval_h=8.0, next_aster_ms=NOW + H, hl_rate_h=0.00001,
              aster_bid=100.0, aster_ask=100.02, hl_bid=100.0, hl_ask=100.02, aster_vol=5e6, hl_vol=5e6,
              aster_hist=ah, hl_hist=hh, now_ms=NOW)
    assert fa.build_row(p, **kw).direction == 0
    slow = fa.build_row(p, **kw, carry_mode="slow")
    assert slow.direction == 1 and slow.carry_mode == "slow"


def test_alert_bar_and_screen_use_stability_and_aster_volume():
    good = _row()
    stab = {"eff": 0.9, "dir": 1, "mean_h": 0.0001, "days_right": 0.9, "days": 30}
    r = fa.build_row(fa.Pair("XYZ", "XYZ", "XYZUSDT", "coin"), aster_rate=0.0016, aster_interval_h=8.0,
                     next_aster_ms=NOW + H, hl_rate_h=0.00001, aster_bid=100.0, aster_ask=100.02, hl_bid=100.0,
                     hl_ask=100.02, aster_vol=5e6, hl_vol=5e6, aster_hist=None, hl_hist=None, now_ms=NOW, stab=stab)
    good.stab_eff, good.stab_dir, good.stab_days_right, good.stab_days, good.stab_mean_h = 0.9, 1, 0.9, 30, 0.0001
    assert fa.why_not(good) == "" and r.stab_eff == 0.9
    good.stab_eff = 0.2
    assert fa.why_not(good).startswith("unsteady 30d gap (eff 0.20)")
    good.stab_eff, good.stab_dir = 0.9, -1
    assert fa.why_not(good) == "against its 30d side"
    good.stab_dir, good.aster_vol = 1, 20_000
    assert "volume" in fa.why_not(good)
    # /screen: carry scaled by eff, steady column, illiquid listed last
    a, b = _row().to_dict(), _row().to_dict()
    a.update(key="STEADY", stab_eff=0.9, stab_dir=1, stab_days_right=0.93)
    b.update(key="FLIPPY", stab_eff=0.1, stab_dir=1, stab_days_right=0.5, aster_vol=6e6)
    sa, sb = fa.screen_score(a, None), fa.screen_score(b, None)
    assert sa["steady"] == 0.9 and sb["steady"] == 0.1 and sa["score"] > sb["score"]
    thin = _row().to_dict()
    thin.update(key="THIN", aster_vol=10_000, stab_eff=1.0, stab_dir=1, stab_days_right=1.0, est_gap_h=0.01)
    board = fa.format_board([thin, b, a], 15, 5, 0.25)
    order = [ln.split()[0] for ln in board.splitlines()[3:6]]
    assert order == ["STEADY", "FLIPPY", "THIN"] and "0.90/93" in board and "steady =" in board
    pair = fa.format_pair(a | {"stab_mean_h": 0.0001, "stab_days": 30}, 5)
    assert "30d gap: +88% for short Aster / long HL, eff 0.90, 93% of days on that side — steady" in pair


def test_alert_carry_mode_setting(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FUNDING_SETTINGS_FILE", tmp_path / "s.json")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    assert "carry mode FAST" in bot._cmd_alert([])
    assert "carry mode SLOW" in bot._cmd_alert(["carry", "slow"]) and fa.load_settings()["carry_mode"] == "slow"
    assert "usage" in bot._cmd_alert(["carry", "medium"])
    assert "eff ≥ 0.5" in bot._cmd_alert([])


async def test_dislocation_alert_fires_once_and_rearms(tmp_path, monkeypatch):
    import json as _json
    monkeypatch.setattr(config, "SCREEN_EDGE_HOLD_SECONDS", 120)
    monkeypatch.setattr(config, "DISLOCATION_OVER_P90_BPS", 15)
    monkeypatch.setattr(config, "DISLOCATION_MOVE_BPS", 150)
    monkeypatch.setattr(config, "DISLOCATION_MOVE_MINUTES", 30)
    monkeypatch.setattr(config, "FUNDING_ALERT_MIN_ASTER_VOL", 100_000)
    st = {"ab_hm": {"24h": [-10.0, 0.0, 10.0], "n": {"24h": 100}},       # short-Aster entry p90 +10
          "aa_hm": {"24h": [-5.0, 2.0, 8.0], "n": {"24h": 100}}}         # short-Aster exit = -basis: median -2
    bf = tmp_path / "b.json"
    bf.write_text(_json.dumps({"pairs": {"XYZ": st}}))
    monkeypatch.setattr(config, "BASIS_STATS_FILE", bf)
    import live_monitor
    hold = fa.EdgeHold()
    e = live_monitor.Engine.__new__(live_monitor.Engine)

    class N:
        msgs: list = []

        async def alert(self, m):
            self.msgs.append(m)
    e.notifier = N()

    def scan(i, hl, aster_bid):
        r = _row()
        r.aster_bid, r.aster_ask, r.hl_bid, r.hl_ask, r.hl_mid = aster_bid, aster_bid + 0.02, hl - 0.01, hl + 0.01, hl
        hold.update([r], i * 60_000)
        return r
    for i, hl in enumerate([100.0] * 5 + [98.0, 97.0, 96.6, 96.6, 96.6]):
        r = scan(i, hl, 96.6 * 1.004 if i >= 7 else hl)
        await e._dislocation_alerts([r], {})
    assert len(e.notifier.msgs) == 1                                     # once, not every scan
    m = e.notifier.msgs[0]
    assert m.startswith("🌀 DISLOCATION XYZ — short Aster / long HL: HL -3.4% in") and "Aster lagging" in m
    assert "/enter XYZ 500 30 short" in m and "lock=10" in m and "after 10bp fees" in m
    r = scan(10, 96.6, 96.6)                                             # lag closed: re-arms
    await e._dislocation_alerts([r], {})
    assert "XYZ" not in e._disloc_alerted
    await e._dislocation_alerts([r], {"disloc_alerts": False})
    assert len(e.notifier.msgs) == 1


def test_alert_disloc_setting(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FUNDING_SETTINGS_FILE", tmp_path / "s.json")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    assert "dislocation alerts ON" in bot._cmd_alert([])
    assert "dislocation alerts OFF" in bot._cmd_alert(["disloc", "off"])
    out = bot._cmd_alert(["disloc", "30"])
    assert "dislocation alerts ON" in out and "≥30bp expected after fees" in out
    assert "usage" in bot._cmd_alert(["disloc", "lots"])


def test_exit_timing_ignores_a_trivial_net(monkeypatch):
    monkeypatch.setattr(config, "FUNDING_TIMING_MIN_BPS", 5)
    now = int(time.time() * 1000)
    # ASTER #17: Aster ~0 at settlement, HL -0.1bp/h against the long-HL... nets -0.5bp: not worth an alert
    d = {"aster_now_h": 0.0, "hl_now_h": 0.00001, "aster_interval_h": 4.0, "next_aster_ms": now + 30 * 60_000}
    assert fa.exit_timing(d, 1, now) is None


async def test_dislocation_alert_counts_a_settlement_inside_the_hold(tmp_path, monkeypatch):
    import json as _json
    import live_monitor
    for k, v in (("SCREEN_EDGE_HOLD_SECONDS", 120), ("DISLOCATION_OVER_P90_BPS", 15), ("DISLOCATION_MOVE_BPS", 150),
                 ("DISLOCATION_MOVE_MINUTES", 30), ("FUNDING_ALERT_MIN_ASTER_VOL", 100_000),
                 ("DISLOCATION_HOLD_HOURS", 4), ("ASTER_FUNDING_SOON_MINUTES", 60)):
        monkeypatch.setattr(config, k, v)
    st = {"ab_hm": {"24h": [-10.0, 0.0, 10.0], "n": {"24h": 100}}, "aa_hm": {"24h": [-5.0, 2.0, 8.0], "n": {"24h": 100}}}
    bf = tmp_path / "b.json"
    bf.write_text(_json.dumps({"pairs": {"XYZ": st}}))
    monkeypatch.setattr(config, "BASIS_STATS_FILE", bf)
    now = int(time.time() * 1000)

    def flagged(aster_rate_8h):
        hold = fa.EdgeHold()
        r = None
        for i, hl in enumerate([100.0] * 5 + [98.0, 97.0, 96.6, 96.6, 96.6]):
            r = _row()
            ab = 96.6 * 1.004 if i >= 7 else hl
            r.aster_bid, r.aster_ask, r.hl_bid, r.hl_ask, r.hl_mid = ab, ab + 0.02, hl - 0.01, hl + 0.01, hl
            hold.update([r], i * 60_000)
        r.aster_now_h, r.hl_now_h, r.aster_interval_h = aster_rate_8h / 8, 0.0, 8.0
        r.next_aster_ms = now + 23 * 60_000
        return r
    # CFX: the short is charged -60bp at the settlement 23 minutes out: ~+28 basis becomes ~-32 -> no alert
    r = flagged(-0.0060)
    t = fa.dislocation_trade(r.to_dict(), st)
    assert t["funding"] == pytest.approx(-60.0) and t["expected"] == pytest.approx(t["basis"] - 60.0)
    e = live_monitor.Engine.__new__(live_monitor.Engine)

    class N:
        msgs: list = []

        async def alert(self, m):
            self.msgs.append(m)
    e.notifier = N()
    await e._dislocation_alerts([r], {})
    assert not e.notifier.msgs
    # The same settlement PAYING the short +20bp: counted in, and the alert says so (no hold-off: it pays)
    r = flagged(0.0020)
    await e._dislocation_alerts([r], {})
    m = e.notifier.msgs[-1]
    assert "funding: Aster's" in m and "pays +20bp" in m and "all in" in m and " force" not in m
    # A small charge that still clears the bar: counted, and the suggested /enter carries force
    r = flagged(-0.0003)
    e._disloc_alerted = set()
    await e._dislocation_alerts([r], {})
    m = e.notifier.msgs[-1]
    assert "charges -3bp" in m and "short force" in m
