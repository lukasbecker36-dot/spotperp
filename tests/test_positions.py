"""/pos: leg building from venue data, funding/fee signs, close-now P&L, and the bot's hand-entered legs."""
from __future__ import annotations

import pytest

import config
import control_bot
import positions as pos

T0 = 1_796_684_515_002


def _hl_state():
    return {"assetPositions": [{"position": {"coin": "AERO", "szi": "-1580.0", "entryPx": "0.311558",
                                             "positionValue": "493.0", "unrealizedPnl": "-3.10",
                                             "cumFunding": {"sinceOpen": "-0.122498"}}}]}


def _fills():
    return [  # newest first, as HL returns them
        {"coin": "AERO", "time": T0, "fee": "0.041498", "startPosition": "-1284.0", "dir": "Open Short"},
        {"coin": "AERO", "time": T0, "fee": "0.180019", "startPosition": "0.0", "dir": "Open Short"},
        {"coin": "AERO", "time": T0 - 10**8, "fee": "0.5", "startPosition": "0.0", "dir": "Open Short"},
        {"coin": "xyz:SOXS", "time": T0 - 1, "fee": "0.03", "startPosition": "-6.8", "dir": "Close Short"},
    ]


def test_hl_leg_open_time_fees_and_funding_signs():
    leg = pos.hl_legs([_hl_state(), {"assetPositions": []}], _fills())["AERO"]
    assert leg.size == -1580 and leg.opened_ms == T0
    assert leg.fees == pytest.approx(-(0.041498 + 0.180019))      # only fills since this position opened
    assert leg.funding == pytest.approx(0.122498)                 # HL cumFunding: negative = received
    assert leg.mark == pytest.approx(493.0 / 1580)


def test_manual_aster_leg_funding_estimate():
    rec = {"symbol": "AEROUSDT", "size": 1580, "entry": 0.3113, "opened_ms": T0}
    prints = [(T0 - 1, -0.001), (T0 + 1, -0.0002), (T0 + 2, -0.0002)]    # first print predates the open
    leg = pos.aster_leg_manual(rec, 0.312, prints, "coin")
    assert leg.funding == pytest.approx(2 * 1580 * 0.312 * 0.0002)        # long receives negative funding
    assert leg.fees == pytest.approx(-1580 * 0.3113 * config.ASTER_TAKER_FEE)
    assert leg.upnl == pytest.approx(1580 * (0.312 - 0.3113))


def test_close_now_and_entry_edge():
    a = pos.Leg("Aster", "AEROUSDT", 1000, 0.3113, 0.312, 0.7, 0.1, -0.11, T0)
    h = pos.Leg("HL", "AERO", -1000, 0.31133, 0.312, -0.67, 0.05, -0.14, T0)
    assert pos.entry_edge(a, h) == pytest.approx(0.96, abs=0.01)       # bought Aster ~1bp under the HL sale
    books = {"aster": {"bids": [(0.3118, 1)], "asks": [(0.3121, 1)]},
             "hl": {"bids": [(0.3119, 1)], "asks": [(0.3120, 1)]}}
    c = pos.close_now(a, h, books, "coin")
    booked = 0.1 + 0.05 - 0.11 - 0.14
    a_pnl = 1000 * (0.3118 - 0.3113) - 1000 * 0.3118 * config.ASTER_TAKER_FEE
    assert c["tt"] == pytest.approx(booked + a_pnl - 1000 * (0.3120 - 0.31133) - 1000 * 0.3120 * config.HL_TAKER_FEE)
    assert c["mk"] == pytest.approx(booked + a_pnl - 1000 * (0.3119 - 0.31133) - 1000 * 0.3119 * config.HL_MAKER_FEE)
    lines = "\n".join(pos.format_pair("AERO", a, h, None, books, "coin"))
    assert "long Aster / short HL" in lines and "P&L" in lines and "close now" in lines


def test_unhedged_leg_is_flagged():
    h = pos.Leg("HL", "AERO", -1000, 0.31133, 0.312, -0.67, 0.05, -0.14, T0)
    out = "\n".join(pos.format_pair("AERO", None, h, None, None, "coin"))
    assert "no Aster leg found" in out and "/pos set" in out


def test_pos_set_and_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MANUAL_POSITIONS_FILE", tmp_path / "m.json")
    bot = control_bot.ControlBot.__new__(control_bot.ControlBot)
    rows = [{"key": "AERO", "aster_symbol": "AEROUSDT"}]
    assert "saved" in bot._pos_set(["aero", "long", "1580", "0.3113"], rows)
    assert pos.load_manual()["AERO"]["size"] == 1580
    assert "usage" in bot._pos_set(["AERO", "up", "1", "2"], rows)


def test_pos_shows_usd_size_and_distance_to_liquidation():
    st = _hl_state()
    st["assetPositions"][0]["position"]["liquidationPx"] = "0.4056"      # short: liq above the mark
    h = pos.hl_legs([st], _fills())["AERO"]
    assert h.liq_pct == pytest.approx((0.4056 - 493.0 / 1580) / (493.0 / 1580) * 100)
    a = pos.aster_leg_live({"symbol": "AEROUSDT", "positionAmt": "1580", "entryPrice": "0.3113",
                            "markPrice": "0.312", "unRealizedProfit": "1.1", "updateTime": T0,
                            "liquidationPrice": "0.2964"}, [])              # long: liq below, 5% away
    assert a.liq_pct == pytest.approx(5.0)
    lines = "\n".join(pos.format_pair("AERO", a, h, None, None, "coin"))
    assert "$size" in lines and "liq" in lines
    assert "$493" in lines                                               # each leg's USD size at the mark
    assert "5%⚠" in lines                                                # under LIQ_WARN_PCT (20%)
    assert "nearest liquidation: Aster leg, 5.0% away" in lines
    # No liquidation price reported (well margined / hand-entered): shown as '-'
    assert pos.Leg("Aster", "X", 1, 1, 1, 0, 0, 0, 0).liq_pct is None
