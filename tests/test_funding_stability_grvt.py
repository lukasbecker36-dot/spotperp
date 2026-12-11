import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "fsg", Path(__file__).resolve().parent.parent / "scripts" / "funding_stability_grvt.py")
fsg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fsg)
H = fsg.fse.H


def test_match_pairs_kind_and_k_prefix():
    aster = {"BTCUSDT": {"stock": False}, "NVDAUSDT": {"stock": True}, "1000PEPEUSDT": {"stock": False},
             "XAUUSDT": {"stock": False}}
    inst = [
        {"instrument": "BTC_USDT_Perp", "base": "BTC", "kind": "PERPETUAL", "asset_class": "CRYPTO", "funding_interval_hours": 8},
        {"instrument": "NVDA_USDT_Perp", "base": "NVDA", "kind": "PERPETUAL", "asset_class": "EQUITY"},
        {"instrument": "KPEPE_USDT_Perp", "base": "KPEPE", "kind": "PERPETUAL", "asset_class": "CRYPTO", "funding_interval_hours": 4},
        {"instrument": "XAU_USDT_Perp", "base": "XAU", "kind": "PERPETUAL", "asset_class": "COMMODITY"},
        {"instrument": "ETH_USDT_Perp", "base": "ETH", "kind": "PERPETUAL", "asset_class": "CRYPTO"},   # not on Aster
    ]
    got = {p["key"]: p for p in fsg.match_pairs(aster, inst)}
    assert set(got) == {"BTC", "NVDA", "KPEPE", "XAU"}
    assert got["KPEPE"]["aster_symbol"] == "1000PEPEUSDT" and got["KPEPE"]["grvt_interval_h"] == 4
    assert got["NVDA"]["kind"] == "stock" and got["XAU"]["kind"] == "coin"


def test_parse_funding_percent_and_ns():
    rows = [{"funding_rate": "0.005", "funding_time": "1796976000000000000", "funding_interval_hours": 4}]
    assert fsg.parse_funding(rows, 8) == [(1796976000000, 0.00005, 4.0)]


def test_report_labels_and_constant_gap():
    start = 1_700_000_000_000 - 1_700_000_000_000 % H
    days = 30
    aster = [(start + k * 8 * H, 0.0) for k in range(1, days * 3 + 1)]
    grvt = [(start + k * 8 * H, 0.0008, 8.0) for k in range(1, days * 3 + 1)]          # GRVT longs pay 1bp/h
    raw = {"start_ms": start - H, "fetched_ms": start + days * 24 * H + 1,
           "pairs": [{"key": "X", "kind": "coin", "interval_h": 8, "grvt_interval_h": 8, "aster": aster,
                      "grvt": grvt, "aster_vol": 1e6, "grvt_vol": 1e6}]}
    md, rows = fsg.report(raw)
    r = rows[0]
    assert r["dir"] == -1 and abs(r["mean_apr"] - 87.6) < 0.5 and r["class"] == "STABLE"
    assert "Aster vs GRVT" in md and "L.Ast/S.GRVT" in md and "GRVT vol" in md
