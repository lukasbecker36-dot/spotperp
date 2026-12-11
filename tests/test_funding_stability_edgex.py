import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "fse", Path(__file__).resolve().parent.parent / "scripts" / "funding_stability_edgex.py")
fse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fse)
H = fse.H


def test_match_pairs_kind_and_trading():
    aster = {"BTCUSDT": {"base": "BTC", "stock": False}, "NVDAUSDT": {"base": "NVDA", "stock": True},
             "BBUSDT": {"base": "BB", "stock": False}}
    contracts = [
        {"contractId": "1", "contractName": "BTCUSDC", "enableTrade": True, "isStock": False, "fundingRateIntervalMin": "240"},
        {"contractId": "2", "contractName": "NVDAUSDC", "enableTrade": True, "isStock": True},
        {"contractId": "3", "contractName": "BBUSDC", "enableTrade": True, "isStock": True},     # kind mismatch
        {"contractId": "4", "contractName": "ETHUSDC", "enableTrade": True, "isStock": False},   # not on Aster
        {"contractId": "5", "contractName": "BTCUSDC", "enableTrade": False, "isStock": False},
    ]
    got = {p["key"]: p for p in fse.match_pairs(aster, contracts)}
    assert set(got) == {"BTC", "NVDA"}
    assert got["BTC"]["contract_id"] == "1" and got["BTC"]["edgex_interval_h"] == 4
    assert got["NVDA"]["kind"] == "stock"


def test_hourly_prints_spread_over_interval():
    t = 1_700_000_000_000 - 1_700_000_000_000 % H
    p = fse.hourly_prints([(t, 0.0004, 4.0)])
    assert p == [(t - 3 * H, 0.0001), (t - 2 * H, 0.0001), (t - H, 0.0001), (t, 0.0001)]


def test_constant_gap_is_stable():
    start = 1_700_000_000_000 - 1_700_000_000_000 % H
    days = 30
    aster = [(start + k * 4 * H, 0.0004) for k in range(1, days * 6 + 1)]     # 1bp/h
    edgex = [(start + k * 4 * H, 0.0, 4.0) for k in range(1, days * 6 + 1)]
    raw = {"start_ms": start - H, "fetched_ms": start + days * 24 * H + 1,
           "pairs": [{"key": "X", "kind": "coin", "interval_h": 4, "edgex_interval_h": 4, "aster": aster,
                      "edgex": edgex, "aster_vol": 1e6, "edgex_vol": 1e6}]}
    md, rows = fse.report(raw)
    r = rows[0]
    assert r["dir"] == 1 and abs(r["mean_apr"] - 87.6) < 0.5 and r["eff"] == 1.0
    assert r["class"] == "STABLE" and "S.Ast/L.edgeX" in md
