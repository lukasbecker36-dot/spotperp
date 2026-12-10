"""Read-only venue data for the funding-arb screener: Aster (public + one signed sub-account read) and
Hyperliquid (public /info). Nothing here places orders."""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
from typing import Any

import aiohttp

import config
from auth import AsterCredentials, aster_sign

log = logging.getLogger(__name__)
UA = {"User-Agent": "Mozilla/5.0"}


class VenueError(Exception):
    pass


async def _get_json(session: aiohttp.ClientSession, url: str, *, params: dict | None = None,
                    tries: int = 3, timeout: float = 20.0) -> Any:
    for k in range(tries):
        try:
            async with session.get(url, params=params, headers=UA,
                                   timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 429 or r.status >= 500:
                    raise VenueError(f"HTTP {r.status}")
                if r.status != 200:
                    raise VenueError(f"HTTP {r.status}: {(await r.text())[:200]}")
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, VenueError) as e:
            if k == tries - 1:
                raise VenueError(f"{url.split('?')[0]}: {e}") from e
            await asyncio.sleep(2 * (k + 1))


# ── Aster ──

class Aster:
    def __init__(self, session: aiohttp.ClientSession, creds: AsterCredentials | None = None):
        self.s, self.creds = session, creds

    async def _pub(self, path: str, **params) -> Any:
        return await _get_json(self.s, config.ASTER_BASE + path, params=params or None)

    async def symbols(self) -> dict[str, dict]:
        """TRADING USDT perps: {symbol: {"base", "stock"}} (stock = underlyingSubType has STOCK/ETF)."""
        info = await self._pub("/fapi/v1/exchangeInfo")
        out = {}
        for s in info.get("symbols", []):
            if s.get("status") != "TRADING" or s.get("quoteAsset") != "USDT" or s.get("contractType", "PERPETUAL") != "PERPETUAL":
                continue
            sub = s.get("underlyingSubType") or []
            out[s["symbol"]] = {"base": s.get("baseAsset", ""), "stock": any(x in ("STOCK", "ETF") for x in sub)}
        return out

    async def funding_intervals(self) -> dict[str, float]:
        """Symbols whose funding interval isn't the default 8h."""
        rows = await self._pub("/fapi/v1/fundingInfo")
        return {r["symbol"]: float(r.get("fundingIntervalHours") or 8) for r in rows if isinstance(r, dict)}

    async def premium(self) -> dict[str, dict]:
        rows = await self._pub("/fapi/v1/premiumIndex")
        return {r["symbol"]: {"mark": float(r.get("markPrice") or 0), "rate": float(r.get("lastFundingRate") or 0),
                              "next_ms": int(r.get("nextFundingTime") or 0)} for r in rows}

    async def books(self) -> dict[str, tuple[float, float]]:
        rows = await self._pub("/fapi/v1/ticker/bookTicker")
        return {r["symbol"]: (float(r.get("bidPrice") or 0), float(r.get("askPrice") or 0)) for r in rows}

    async def volumes(self) -> dict[str, float]:
        rows = await self._pub("/fapi/v1/ticker/24hr")
        return {r["symbol"]: float(r.get("quoteVolume") or 0) for r in rows}

    async def depth(self, symbol: str, limit: int = 10) -> dict:
        """{"bids": [(px, qty)], "asks": [...]}, best first."""
        d = await _get_json(self.s, config.ASTER_BASE + "/fapi/v1/depth", params={"symbol": symbol, "limit": limit},
                            tries=2, timeout=10)
        return {side: [(float(p), float(q)) for p, q in d.get(side, [])] for side in ("bids", "asks")}

    async def funding_history(self, symbol: str, start_ms: int) -> list[tuple[int, float]]:
        out, s = [], start_ms
        for _ in range(10):
            rows = await self._pub("/fapi/v1/fundingRate", symbol=symbol, startTime=s, limit=1000)
            if not rows:
                break
            out += [(int(r["fundingTime"]), float(r["fundingRate"])) for r in rows]
            if len(rows) < 1000:
                break
            s = int(rows[-1]["fundingTime"]) + 1
        return out

    async def _signed_get(self, path: str, **params) -> Any:
        if self.creds is None:
            raise VenueError("no Aster credentials")
        q = urllib.parse.urlencode(aster_sign({k: str(v) for k, v in params.items()}, self.creds))
        return await _get_json(self.s, f"{config.ASTER_BASE}{path}?{q}", tries=1)

    async def position_risk(self) -> list[dict]:
        """Open positions of the account the signer belongs to (non-zero only)."""
        rows = await self._signed_get("/fapi/v3/positionRisk")
        return [r for r in rows if float(r.get("positionAmt") or 0) != 0]

    async def balance(self) -> list[dict]:
        """Futures balances of the signer's account: [{asset, balance (wallet), crossUnPnl, ...}]."""
        return await self._signed_get("/fapi/v3/balance")

    async def income(self, symbol: str, income_type: str, start_ms: int) -> list[dict]:
        return await self._signed_get("/fapi/v3/income", symbol=symbol, incomeType=income_type,
                                      startTime=start_ms, limit=1000)

    async def subaccounts(self) -> list[dict]:
        """The main account's sub-account list (with futures balances). Signed with the MAIN account's API
        wallet; Aster ignores `user` for other reads, so a sub-account's own data needs its own API wallet."""
        if self.creds is None:
            raise VenueError("no Aster credentials")
        q = urllib.parse.urlencode(aster_sign({}, self.creds))
        return await _get_json(self.s, f"{config.ASTER_BASE}/fapi/v3/getSubAccountList?{q}", tries=1)


# ── Hyperliquid ──

class Hyperliquid:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session

    async def info(self, body: dict, tries: int = 4) -> Any:
        for k in range(tries):
            try:
                async with self.s.post(config.HL_INFO_URL, json=body,
                                       timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status == 429 or r.status >= 500:
                        raise VenueError(f"HTTP {r.status}")
                    if r.status != 200:
                        raise VenueError(f"HTTP {r.status}: {(await r.text())[:200]}")
                    return json.loads(await r.text())
            except (aiohttp.ClientError, asyncio.TimeoutError, VenueError) as e:
                if k == tries - 1:
                    raise VenueError(f"HL {body.get('type')}: {e}") from e
                await asyncio.sleep(3 * (k + 1))

    async def markets(self, dex: str = "") -> list[dict]:
        """Live perps on one dex: name, funding (hourly), mark, impact bid/ask, 24h volume."""
        meta, ctxs = await self.info({"type": "metaAndAssetCtxs", **({"dex": dex} if dex else {})})
        out = []
        for u, c in zip(meta["universe"], ctxs):
            if u.get("isDelisted"):
                continue
            imp = c.get("impactPxs") or [None, None]
            out.append({"name": u["name"], "funding": float(c.get("funding") or 0),
                        "mark": float(c.get("markPx") or 0),
                        "bid": float(imp[0] or 0), "ask": float(imp[1] or 0),
                        "mid": float(c.get("midPx") or 0),
                        "vol": float(c.get("dayNtlVlm") or 0)})
        return out

    async def l2book(self, coin: str) -> dict:
        """{"bids": [(px, size)], "asks": [...]}, best first (20 levels)."""
        b = await self.info({"type": "l2Book", "coin": coin}, tries=4)
        lv = b.get("levels") or [[], []]
        return {side: [(float(x["px"]), float(x["sz"])) for x in rows]
                for side, rows in (("bids", lv[0]), ("asks", lv[1]))}

    async def funding_history(self, coin: str, start_ms: int) -> list[tuple[int, float]]:
        out, s = [], start_ms
        for _ in range(10):
            rows = await self.info({"type": "fundingHistory", "coin": coin, "startTime": s})
            if not rows:
                break
            out += [(int(r["time"]), float(r["fundingRate"])) for r in rows]
            if len(rows) < 500:
                break
            s = int(rows[-1]["time"]) + 1
        return out

    async def clearinghouse(self, address: str, dex: str = "") -> dict:
        return await self.info({"type": "clearinghouseState", "user": address, **({"dex": dex} if dex else {})})

    async def user_fills(self, address: str) -> list[dict]:
        return await self.info({"type": "userFills", "user": address})

    async def balances(self, address: str) -> dict[str, float]:
        """Account value per dex (perp margin + uPnL) and spot USDC, for one address (e.g. a sub-account)."""
        out: dict[str, float] = {}
        for dex in config.HL_DEXES:
            cs = await self.info({"type": "clearinghouseState", "user": address, **({"dex": dex} if dex else {})})
            out[f"perp{':' + dex if dex else ''}"] = float(cs["marginSummary"]["accountValue"])
        sp = await self.info({"type": "spotClearinghouseState", "user": address})
        out["spot USDC"] = sum(float(b["total"]) for b in sp.get("balances", []) if b["coin"] == "USDC")
        return out
