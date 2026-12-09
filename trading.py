"""Live order clients for the perp-perp arb: Aster (the arb sub-account's own API wallet) and Hyperliquid
(the master account's API wallet acting for the HL arb sub-account via vaultAddress).

Every call returns plain data or raises TradeError; AmbiguousOrder means the venue may or may not have
accepted the order (timeout / unparseable reply) — callers must reconcile against positions, never retry
blindly. Prices/sizes are rounded to each venue's grid here, so callers work in floats.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
import urllib.parse
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

import aiohttp

import config
from auth import AsterCredentials, aster_sign

log = logging.getLogger(__name__)
HL_EXCHANGE_URL = "https://api.hyperliquid.xyz/exchange"


class TradeError(Exception):
    pass


class AmbiguousOrder(TradeError):
    """The order may have reached the venue; outcome unknown."""


@dataclass
class OrderState:
    order_id: str
    status: str            # "open" | "filled" | "cancelled" | "rejected" | "unknown"
    filled: float          # cumulative base qty
    avg_price: float       # of the filled part (0 if none)
    raw: Any = None

    @property
    def is_open(self) -> bool:
        return self.status == "open"


@dataclass
class Spec:
    tick: float            # price grid (Aster); for HL see hl_price()
    step: float            # qty step
    min_qty: float
    min_notional: float
    sz_decimals: int = 0   # HL only
    asset: int = -1        # HL asset index for actions


def _dec_str(x: float, places: int) -> str:
    s = f"{x:.{max(places, 0)}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _decimals(step: float) -> int:
    return max(0, -int(math.floor(math.log10(step) + 1e-9)))


def round_step(x: float, step: float, up: bool = False) -> float:
    d = Decimal(str(x)) / Decimal(str(step))
    n = d.to_integral_value(rounding=ROUND_UP if up else ROUND_DOWN)
    return float(n * Decimal(str(step)))


def hl_price(px: float, sz_decimals: int, up: bool) -> str:
    """HL perp price rules: at most 5 significant figures and at most 6 - szDecimals decimals (integers
    always allowed). Rounded toward `up`; returned in HL's canonical wire form (no trailing zeros)."""
    if px <= 0:
        return "0"
    max_dec = max(0, 6 - sz_decimals)
    sig_dec = 5 - int(math.floor(math.log10(px))) - 1
    places = min(max_dec, max(sig_dec, 0))
    q = Decimal(1).scaleb(-places)
    v = Decimal(str(px)).quantize(q, rounding=ROUND_UP if up else ROUND_DOWN)
    out = format(v.normalize(), "f")
    return out


def hl_size(qty: float, sz_decimals: int) -> str:
    v = Decimal(str(qty)).quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_DOWN)
    return format(v.normalize(), "f") if v != 0 else "0"


# ── Aster ──

class AsterTrader:
    def __init__(self, session: aiohttp.ClientSession, creds: AsterCredentials):
        self.s, self.creds = session, creds
        self.specs: dict[str, Spec] = {}

    async def load_specs(self) -> None:
        async with self.s.get(config.ASTER_BASE + "/fapi/v1/exchangeInfo",
                              timeout=aiohttp.ClientTimeout(total=20)) as r:
            info = await r.json(content_type=None)
        for x in info.get("symbols", []):
            f = {g["filterType"]: g for g in x.get("filters", [])}
            try:
                self.specs[x["symbol"]] = Spec(
                    tick=float(f["PRICE_FILTER"]["tickSize"]), step=float(f["LOT_SIZE"]["stepSize"]),
                    min_qty=float(f["LOT_SIZE"]["minQty"]),
                    min_notional=float((f.get("MIN_NOTIONAL") or {}).get("notional") or 5))
            except (KeyError, ValueError):
                continue

    def price_str(self, symbol: str, px: float, up: bool) -> str:
        sp = self.specs[symbol]
        return _dec_str(round_step(px, sp.tick, up), _decimals(sp.tick))

    def qty_str(self, symbol: str, qty: float) -> str:
        sp = self.specs[symbol]
        return _dec_str(round_step(qty, sp.step), _decimals(sp.step))

    async def _call(self, method: str, path: str, params: dict, *, order: bool = False) -> Any:
        signed = aster_sign({k: str(v) for k, v in params.items()}, self.creds)
        url = config.ASTER_BASE + path
        try:
            kw = {"data": signed} if method in ("POST", "DELETE") else {"params": signed}
            async with self.s.request(method, url, timeout=aiohttp.ClientTimeout(total=10), **kw) as r:
                text = await r.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if order:
                raise AmbiguousOrder(f"Aster {path}: {e}") from e
            raise TradeError(f"Aster {path}: {e}") from e
        import json
        try:
            data = json.loads(text)
        except ValueError:
            if order:
                raise AmbiguousOrder(f"Aster {path}: HTTP {r.status} {text[:200]}")
            raise TradeError(f"Aster {path}: HTTP {r.status} {text[:200]}")
        if isinstance(data, dict) and data.get("code") not in (None, 200) and "orderId" not in data:
            raise TradeError(f"Aster {path}: {data.get('code')} {data.get('msg')}")
        return data

    @staticmethod
    def _state(d: dict) -> OrderState:
        st = str(d.get("status", "")).upper()
        status = ("open" if st in ("NEW", "PARTIALLY_FILLED") else "filled" if st == "FILLED"
                  else "cancelled" if st in ("CANCELED", "CANCELLED", "EXPIRED") else
                  "rejected" if st == "REJECTED" else "unknown")
        return OrderState(str(d.get("orderId", "")), status, float(d.get("executedQty") or 0),
                          float(d.get("avgPrice") or 0), d)

    async def maker(self, symbol: str, side: str, qty: float, px: float, reduce_only: bool = False) -> OrderState:
        """GTX post-only limit. A price that would cross is rejected (TradeError)."""
        p = {"symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": "GTX",
             "price": self.price_str(symbol, px, up=side == "SELL"), "quantity": self.qty_str(symbol, qty)}
        if reduce_only:
            p["reduceOnly"] = "true"
        return self._state(await self._call("POST", "/fapi/v3/order", p, order=True))

    async def taker(self, symbol: str, side: str, qty: float, cap_px: float, reduce_only: bool = False) -> OrderState:
        """IOC limit capped at cap_px. Aster matches IOC asynchronously: poll until it settles."""
        p = {"symbol": symbol, "side": side, "type": "LIMIT", "timeInForce": "IOC",
             "price": self.price_str(symbol, cap_px, up=side == "BUY"), "quantity": self.qty_str(symbol, qty)}
        if reduce_only:
            p["reduceOnly"] = "true"
        st = self._state(await self._call("POST", "/fapi/v3/order", p, order=True))
        for _ in range(6):
            if st.status in ("filled", "cancelled", "rejected"):
                break
            await asyncio.sleep(0.4)
            try:
                st = await self.query(symbol, st.order_id)
            except TradeError:
                continue
        return st

    async def query(self, symbol: str, order_id: str) -> OrderState:
        return self._state(await self._call("GET", "/fapi/v3/order", {"symbol": symbol, "orderId": order_id}))

    async def cancel(self, symbol: str, order_id: str) -> OrderState:
        """Cancel and return the final state (fills that landed before the cancel are in it)."""
        try:
            d = await self._call("DELETE", "/fapi/v3/order", {"symbol": symbol, "orderId": order_id})
            st = self._state(d)
        except TradeError as e:
            log.info("Aster cancel %s: %s", order_id, e)      # already filled/cancelled: read the truth
            st = None
        try:
            return await self.query(symbol, order_id)
        except TradeError:
            return st or OrderState(order_id, "unknown", 0.0, 0.0)

    async def open_orders(self, symbol: str | None = None) -> list[dict]:
        return await self._call("GET", "/fapi/v3/openOrders", {"symbol": symbol} if symbol else {})

    async def positions(self) -> dict[str, dict]:
        rows = await self._call("GET", "/fapi/v3/positionRisk", {})
        return {r["symbol"]: r for r in rows if float(r.get("positionAmt") or 0) != 0}

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        await self._call("POST", "/fapi/v3/leverage", {"symbol": symbol, "leverage": leverage})

    async def multi_assets(self) -> bool:
        """True if the account is in Multi-Assets mode (cross margin only; isolated is refused, -4168)."""
        d = await self._call("GET", "/fapi/v3/multiAssetsMargin", {})
        v = (d or {}).get("multiAssetsMargin")
        return v is True or str(v).lower() == "true"

    async def set_multi_assets(self, enabled: bool) -> None:
        """Account-wide asset mode: Multi-Assets (True) or Single-Asset (False). Already in that mode counts
        as success; any other refusal (e.g. open positions or orders) raises with Aster's reason."""
        try:
            await self._call("POST", "/fapi/v3/multiAssetsMargin",
                             {"multiAssetsMargin": "true" if enabled else "false"})
        except TradeError as e:
            low = str(e).lower()
            if "no need to change" in low or "already" in low:
                return
            raise

    async def set_margin_type(self, symbol: str, isolated: bool) -> None:
        """ISOLATED or CROSSED for the symbol. Already in that mode (-4046 'No need to change margin type')
        counts as success; any other refusal — e.g. an open position or order on the symbol — raises."""
        try:
            await self._call("POST", "/fapi/v3/marginType",
                             {"symbol": symbol, "marginType": "ISOLATED" if isolated else "CROSSED"})
        except TradeError as e:
            if "4046" in str(e) or "no need to change margin type" in str(e).lower():
                return
            raise

    async def stop(self, symbol: str, side: str, trigger_px: float) -> OrderState:
        """Reduce-only STOP_MARKET closing the whole position when the MARK crosses trigger_px."""
        p = {"symbol": symbol, "side": side, "type": "STOP_MARKET", "closePosition": "true",
             "workingType": "MARK_PRICE", "stopPrice": self.price_str(symbol, trigger_px, up=side == "SELL")}
        return self._state(await self._call("POST", "/fapi/v3/order", p, order=True))

    async def income(self, symbol: str, income_type: str, start_ms: int) -> list[dict]:
        return await self._call("GET", "/fapi/v3/income", {"symbol": symbol, "incomeType": income_type,
                                                           "startTime": start_ms, "limit": 1000})


# ── Hyperliquid ──

class HLTrader:
    """Signs with the master account's API wallet; every action carries vaultAddress = the HL arb
    sub-account, and every read uses user = that sub-account."""

    def __init__(self, session: aiohttp.ClientSession, agent_key: str, agent_address: str, vault: str):
        from eth_account import Account
        self.s = session
        self.key, self.agent, self.vault = agent_key, agent_address, vault.lower()
        if Account.from_key(agent_key).address.lower() != agent_address.lower():
            raise TradeError("HL_PRIVATE_KEY does not match HL_WALLET_ADDRESS")
        self.specs: dict[str, Spec] = {}
        self._last_nonce = 0
        self.feed = None                 # feeds.Books with orderUpdates for the vault: fills without REST
        self._rest_checked: dict[str, float] = {}

    async def info(self, body: dict, tries: int = 7) -> Any:
        """REST /info with back-off: this box's IP is shared with other HL bots and often rate-limited."""
        for k in range(tries):
            try:
                async with self.s.post(config.HL_INFO_URL, json=body, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status == 429 or r.status >= 500:
                        raise TradeError(f"HTTP {r.status}")
                    return await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, TradeError) as e:
                if k == tries - 1:
                    raise TradeError(f"HL {body.get('type')}: {e}") from e
                await asyncio.sleep(min(1.0 * 2 ** k, 10.0))

    async def load_specs(self) -> None:
        dexs = await self.info({"type": "perpDexs"})
        offsets = {"": 0}
        for i, d in enumerate(dexs[1:]):
            if d and d.get("name"):
                offsets[d["name"]] = 110000 + i * 10000
        for dex in config.HL_DEXES:
            meta = await self.info({"type": "meta", **({"dex": dex} if dex else {})})
            for i, u in enumerate(meta.get("universe", [])):
                szd = int(u.get("szDecimals", 0))
                step = 10.0 ** -szd
                self.specs[u["name"]] = Spec(tick=0.0, step=step, min_qty=step, min_notional=10.0,
                                             sz_decimals=szd, asset=offsets.get(dex, 0) + i)

    async def at_oi_cap(self) -> set[str]:
        """Coins where HL refuses orders that increase a position (open interest at its cap)."""
        out: set[str] = set()
        for dex in config.HL_DEXES:
            got = await self.info({"type": "perpsAtOpenInterestCap", **({"dex": dex} if dex else {})})
            out.update(c for c in (got or []) if isinstance(c, str))
        return out

    def _nonce(self) -> int:
        n = max(int(time.time() * 1000), self._last_nonce + 1)
        self._last_nonce = n
        return n

    def _sign(self, action: dict, nonce: int) -> dict:
        import msgpack
        from eth_account import Account
        from eth_account.messages import encode_typed_data
        from eth_utils import keccak
        data = msgpack.packb(action) + nonce.to_bytes(8, "big") + b"\x01" + bytes.fromhex(self.vault[2:])
        typed = {
            "domain": {"chainId": 1337, "name": "Exchange", "verifyingContract": "0x" + "0" * 40, "version": "1"},
            "types": {"Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}],
                      "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                       {"name": "chainId", "type": "uint256"},
                                       {"name": "verifyingContract", "type": "address"}]},
            "primaryType": "Agent",
            "message": {"source": "a", "connectionId": keccak(primitive=data)},
        }
        msg = encode_typed_data(full_message=typed)
        sig = Account.sign_message(msg, private_key=self.key)
        v = sig.v + 27 if sig.v in (0, 1) else sig.v
        if Account.recover_message(msg, vrs=(v, sig.r, sig.s)).lower() != self.agent.lower():
            raise TradeError("HL signature self-check failed")
        return {"action": action, "nonce": nonce, "vaultAddress": self.vault,
                "signature": {"r": "0x" + format(sig.r, "064x"), "s": "0x" + format(sig.s, "064x"), "v": v}}

    async def _exchange(self, action: dict) -> dict:
        payload = self._sign(action, self._nonce())
        try:
            async with self.s.post(HL_EXCHANGE_URL, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                text = await r.text()
                status = r.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise AmbiguousOrder(f"HL {action['type']}: {e}") from e
        import json
        try:
            data = json.loads(text)
        except ValueError:
            raise AmbiguousOrder(f"HL {action['type']}: HTTP {status} {text[:200]}")
        if not isinstance(data, dict) or data.get("status") != "ok":
            raise TradeError(f"HL {action['type']}: {str(data)[:300]}")
        return data

    def _order_wire(self, coin: str, is_buy: bool, qty: float, px: float, tif: dict, reduce_only: bool) -> dict:
        sp = self.specs[coin]
        # buys round down, sells up: a maker never crosses by rounding, and an IOC cap stays inside its band
        return {"a": sp.asset, "b": is_buy, "p": hl_price(px, sp.sz_decimals, up=not is_buy),
                "s": hl_size(qty, sp.sz_decimals), "r": reduce_only, "t": tif}

    @staticmethod
    def _first_status(data: dict) -> dict:
        resp = data.get("response") or {}
        inner = (resp.get("data") or {}) if isinstance(resp, dict) else {}
        sts = inner.get("statuses") or []
        return (sts[0] or {}) if sts else {}

    async def maker(self, coin: str, side: str, qty: float, px: float, reduce_only: bool = False) -> OrderState:
        """ALO post-only. Would-cross -> TradeError."""
        is_buy = side == "BUY"
        o = self._order_wire(coin, is_buy, qty, px, {"limit": {"tif": "Alo"}}, reduce_only)
        s = self._first_status(await self._exchange({"type": "order", "orders": [o], "grouping": "na"}))
        if "resting" in s:
            return OrderState(str(s["resting"]["oid"]), "open", 0.0, 0.0, s)
        if "filled" in s:
            f = s["filled"]
            return OrderState(str(f["oid"]), "filled", float(f["totalSz"]), float(f["avgPx"]), s)
        raise TradeError(f"HL ALO {coin}: {s.get('error', s)}")

    async def taker(self, coin: str, side: str, qty: float, cap_px: float, reduce_only: bool = False) -> OrderState:
        is_buy = side == "BUY"
        o = self._order_wire(coin, is_buy, qty, cap_px, {"limit": {"tif": "Ioc"}}, reduce_only)
        s = self._first_status(await self._exchange({"type": "order", "orders": [o], "grouping": "na"}))
        if "filled" in s:
            f = s["filled"]
            return OrderState(str(f.get("oid", "")), "filled", float(f["totalSz"]), float(f["avgPx"]), s)
        err = str(s.get("error", s))
        if "could not immediately match" in err.lower():
            return OrderState("", "cancelled", 0.0, 0.0, s)
        raise TradeError(f"HL IOC {coin}: {err}")

    def _from_feed(self, order_id: str) -> OrderState | None:
        """The order's state from the websocket, if the stream has been up since the order first appeared."""
        f = self.feed
        rec = f.hl_orders.get(str(order_id)) if f else None
        if not rec or not f.hl_ws_since or f.hl_ws_since > rec[2]:
            return None
        st, filled, _ = rec
        status = ("open" if st == "open" else "filled" if st == "filled" else
                  "rejected" if st == "rejected" else "cancelled" if st.endswith("anceled") else "unknown")
        return OrderState(str(order_id), status, filled, 0.0, rec)

    async def query(self, coin: str, order_id: str) -> OrderState:
        st = self._from_feed(order_id)
        now = time.time()
        if st is not None and now - self._rest_checked.get(order_id, now) < 20:
            return st                                    # REST cross-check at most every 20s
        self._rest_checked[order_id] = now
        try:
            return await self._query_rest(order_id)
        except TradeError:
            if st is not None:
                return st
            raise

    async def _query_rest(self, order_id: str) -> OrderState:
        d = await self.info({"type": "orderStatus", "user": self.vault, "oid": int(order_id)})
        o = (d or {}).get("order") or {}
        st = o.get("status", "")
        orig = float((o.get("order") or {}).get("origSz") or 0)
        left = float((o.get("order") or {}).get("sz") or 0)
        status = ("open" if st == "open" else "filled" if st == "filled" else
                  "cancelled" if st in ("canceled", "marginCanceled", "reduceOnlyCanceled", "selfTradeCanceled",
                                        "siblingFilledCanceled", "openInterestCapCanceled", "liquidatedCanceled",
                                        "scheduledCancel", "vaultWithdrawalCanceled", "delistedCanceled")
                  else "rejected" if st == "rejected" else "unknown")
        filled = max(orig - left, 0.0) if orig else 0.0
        return OrderState(order_id, status, filled, 0.0, d)

    async def fills_for(self, order_id: str, since_ms: int) -> tuple[float, float]:
        """(qty, vwap) of an order's fills, from userFillsByTime (orderStatus carries no fill price)."""
        rows = await self.info({"type": "userFillsByTime", "user": self.vault, "startTime": since_ms})
        mine = [f for f in rows or [] if str(f.get("oid")) == str(order_id)]
        q = sum(float(f["sz"]) for f in mine)
        return (q, sum(float(f["sz"]) * float(f["px"]) for f in mine) / q) if q else (0.0, 0.0)

    async def cancel(self, coin: str, order_id: str) -> OrderState:
        try:
            await self._exchange({"type": "cancel", "cancels": [{"a": self.specs[coin].asset, "o": int(order_id)}]})
        except TradeError as e:
            log.info("HL cancel %s: %s", order_id, e)         # already filled/cancelled
        for _ in range(10):                                  # the stream confirms within a moment
            st = self._from_feed(order_id)
            if st is not None and st.status != "open":
                return st
            await asyncio.sleep(0.2)
        return await self._query_rest(order_id)

    async def open_orders(self) -> list[dict]:
        out = []
        for dex in config.HL_DEXES:
            out += await self.info({"type": "frontendOpenOrders", "user": self.vault, **({"dex": dex} if dex else {})})
        return out

    async def positions(self) -> dict[str, dict]:
        out = {}
        for dex in config.HL_DEXES:
            cs = await self.info({"type": "clearinghouseState", "user": self.vault, **({"dex": dex} if dex else {})})
            for ap in cs.get("assetPositions", []):
                p = ap["position"]
                if float(p.get("szi") or 0) != 0:
                    out[p["coin"]] = p
        return out

    async def set_leverage(self, coin: str, leverage: int, cross: bool = True) -> None:
        await self._exchange({"type": "updateLeverage", "asset": self.specs[coin].asset, "isCross": cross,
                              "leverage": leverage})

    async def stop(self, coin: str, side: str, qty: float, trigger_px: float) -> OrderState:
        """Reduce-only stop-market (tpsl 'sl') triggered on the mark at trigger_px."""
        is_buy = side == "BUY"
        sp = self.specs[coin]
        limit = trigger_px * (1.1 if is_buy else 0.9)           # market trigger: HL still wants a limit
        o = {"a": sp.asset, "b": is_buy, "p": hl_price(limit, sp.sz_decimals, up=is_buy),
             "s": hl_size(qty, sp.sz_decimals), "r": True,
             "t": {"trigger": {"isMarket": True, "triggerPx": hl_price(trigger_px, sp.sz_decimals, up=is_buy),
                               "tpsl": "sl"}}}
        s = self._first_status(await self._exchange({"type": "order", "orders": [o], "grouping": "na"}))
        if "resting" in s:
            return OrderState(str(s["resting"]["oid"]), "open", 0.0, 0.0, s)
        raise TradeError(f"HL stop {coin}: {s.get('error', s)}")
