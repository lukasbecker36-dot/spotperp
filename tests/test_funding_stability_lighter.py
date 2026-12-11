import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "fsl", Path(__file__).resolve().parent.parent / "scripts" / "funding_stability_lighter.py")
fsl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fsl)
H = fsl.fse.H


def test_match_pairs_kinds_and_name_clash():
    aster = {"BTCUSDT": {"stock": False}, "NVDAUSDT": {"stock": True}, "XAUUSDT": {"stock": False},
             "BBUSDT": {"stock": False}}
    books = [
        {"symbol": "BTC", "market_id": 1, "market_type": "perp", "status": "active", "funding_premium_multiplier": 100,
         "daily_quote_token_volume": 5e6},
        {"symbol": "NVDA", "market_id": 2, "market_type": "perp", "status": "active", "funding_premium_multiplier": 50},
        {"symbol": "XAU", "market_id": 3, "market_type": "perp", "status": "active", "funding_premium_multiplier": 50},
        {"symbol": "BB", "market_id": 4, "market_type": "perp", "status": "active", "funding_premium_multiplier": 50},
        {"symbol": "BTC", "market_id": 5, "market_type": "perp", "status": "inactive", "funding_premium_multiplier": 100},
    ]
    got = {p["key"]: p for p in fsl.match_pairs(aster, books)}
    assert set(got) == {"BTC", "NVDA", "XAU"}
    assert got["BTC"]["market_id"] == 1 and got["BTC"]["lighter_vol"] == 5e6
    assert got["NVDA"]["kind"] == "stock" and got["XAU"]["kind"] == "coin"


def test_parse_fundings_sign_and_units():
    rows = [{"timestamp": 1796734800, "rate": "0.0012", "direction": "long"},
            {"timestamp": 1796738400, "rate": "0.0050", "direction": "short"}]
    got = fsl.parse_fundings(rows)
    assert got[0][0] == 1796734800000 and abs(got[0][1] - 0.000012) < 1e-12
    assert abs(got[1][1] + 0.00005) < 1e-12 and got[1][2] == 1.0


def test_report_labels():
    start = 1_700_000_000_000 - 1_700_000_000_000 % H
    days = 30
    aster = [(start + k * 8 * H, 0.0008) for k in range(1, days * 3 + 1)]              # Aster longs pay 1bp/h
    lighter = [(start + k * H, 0.0, 1.0) for k in range(1, days * 24 + 1)]
    raw = {"start_ms": start - H, "fetched_ms": start + days * 24 * H + 1,
           "pairs": [{"key": "X", "kind": "coin", "interval_h": 8, "lighter_interval_h": 1, "aster": aster,
                      "lighter": lighter, "aster_vol": 1e6, "lighter_vol": 1e6}]}
    md, rows = fsl.report(raw)
    assert rows[0]["dir"] == 1 and rows[0]["class"] == "STABLE"
    assert "Aster vs Lighter" in md and "S.Ast/L.Lighter" in md
