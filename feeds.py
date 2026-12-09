"""Live order books for the symbols the trader is working, over websockets (no REST weight: this box's IP is
shared with other Hyperliquid bots and often rate-limited), with a REST fallback when a stream is stale.

    books.watch(aster_symbol, hl_coin)   start streaming a pair
    books.get("aster"|"hl", symbol)      -> Book | None (None if older than STALE_S even after a REST refresh)
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

import aiohttp

import config

log = logging.getLogger(__name__)
HL_WS = "wss://api.hyperliquid.xyz/ws"
ASTER_WS = "wss://fstream.asterdex.com/stream?streams="
STALE_S = 5.0


@dataclass
class Book:
    bids: list[tuple[float, float]]          # best first
    asks: list[tuple[float, float]]
    ts: float = field(default_factory=time.time)

    @property
    def bid(self) -> float:
        return self.bids[0][0] if self.bids else 0.0

    @property
    def ask(self) -> float:
        return self.asks[0][0] if self.asks else 0.0

    def touch(self, side: str) -> float:
        """Price a taker of `side` hits (BUY -> ask), or a maker of `side` joins (BUY -> bid) via join()."""
        return self.ask if side == "BUY" else self.bid

    def join(self, side: str) -> float:
        return self.bid if side == "BUY" else self.ask

    def depth_within(self, side: str, cap_px: float) -> float:
        """Base qty a taker of `side` can take without going past cap_px."""
        levels = self.asks if side == "BUY" else self.bids
        ok = (lambda p: p <= cap_px) if side == "BUY" else (lambda p: p >= cap_px)
        return sum(q for p, q in levels if ok(p))


class Books:
    def __init__(self, session: aiohttp.ClientSession, hl_user: str | None = None):
        self.s = session
        self.hl_user = hl_user.lower() if hl_user else None
        self.books: dict[tuple[str, str], Book] = {}
        # HL order updates for hl_user (the arb sub-account): oid -> (status, filled, first_seen_s)
        self.hl_orders: dict[str, tuple[str, float, float]] = {}
        self.hl_ws_since = 0.0                      # when the current HL stream connected (0 = down)
        self.aster_syms: set[str] = set()
        self.hl_coins: set[str] = set()
        self._hl_ws = None
        self._aster_changed = asyncio.Event()

    async def start(self) -> None:
        await asyncio.gather(self._hl_loop(), self._aster_loop())

    async def watch(self, aster_symbol: str, hl_coin: str) -> None:
        if aster_symbol not in self.aster_syms:
            self.aster_syms.add(aster_symbol)
            self._aster_changed.set()
        if hl_coin not in self.hl_coins:
            self.hl_coins.add(hl_coin)
            if self._hl_ws is not None:
                try:
                    await self._hl_ws.send_json({"method": "subscribe",
                                                 "subscription": {"type": "l2Book", "coin": hl_coin}})
                except Exception:
                    pass
        for _ in range(30):                               # give the first frames a moment
            if self.get("aster", aster_symbol, refresh=False) and self.get("hl", hl_coin, refresh=False):
                return
            await asyncio.sleep(0.2)

    async def watch_hl(self, hl_coin: str) -> None:
        """Stream one HL coin's book only (no Aster stream, no waiting for the first frame)."""
        if hl_coin in self.hl_coins:
            return
        self.hl_coins.add(hl_coin)
        if self._hl_ws is not None:
            try:
                await self._hl_ws.send_json({"method": "subscribe",
                                             "subscription": {"type": "l2Book", "coin": hl_coin}})
            except Exception:
                pass

    def get(self, venue: str, sym: str, refresh: bool = True) -> Book | None:
        b = self.books.get((venue, sym))
        if b and time.time() - b.ts <= STALE_S:
            return b
        return None

    async def fresh(self, venue: str, sym: str) -> Book | None:
        """Streamed book if fresh, else one REST snapshot."""
        b = self.get(venue, sym)
        if b:
            return b
        try:
            if venue == "aster":
                async with self.s.get(config.ASTER_BASE + "/fapi/v1/depth", params={"symbol": sym, "limit": 20},
                                      timeout=aiohttp.ClientTimeout(total=5)) as r:
                    d = await r.json(content_type=None)
                b = Book([(float(p), float(q)) for p, q in d.get("bids", [])],
                         [(float(p), float(q)) for p, q in d.get("asks", [])])
            else:
                async with self.s.post(config.HL_INFO_URL, json={"type": "l2Book", "coin": sym},
                                       timeout=aiohttp.ClientTimeout(total=5)) as r:
                    d = await r.json(content_type=None)
                lv = d.get("levels") or [[], []]
                b = Book([(float(x["px"]), float(x["sz"])) for x in lv[0]],
                         [(float(x["px"]), float(x["sz"])) for x in lv[1]])
        except Exception as e:
            log.warning("REST book %s %s: %s", venue, sym, e)
            return None
        self.books[(venue, sym)] = b
        return b

    async def _hl_loop(self) -> None:
        while True:
            try:
                async with self.s.ws_connect(HL_WS, heartbeat=20) as ws:
                    self._hl_ws = ws
                    for c in list(self.hl_coins):
                        await ws.send_json({"method": "subscribe", "subscription": {"type": "l2Book", "coin": c}})
                    if self.hl_user:
                        await ws.send_json({"method": "subscribe",
                                            "subscription": {"type": "orderUpdates", "user": self.hl_user}})
                    self.hl_ws_since = time.time()
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        d = json.loads(msg.data)
                        if d.get("channel") == "orderUpdates":
                            for u in d.get("data") or []:
                                o = u.get("order") or {}
                                oid = str(o.get("oid"))
                                filled = max(float(o.get("origSz") or 0) - float(o.get("sz") or 0), 0.0)
                                first = self.hl_orders.get(oid, (None, 0, time.time()))[2]
                                self.hl_orders[oid] = (str(u.get("status", "")), filled, first)
                            continue
                        if d.get("channel") == "l2Book":
                            x = d["data"]
                            lv = x.get("levels") or [[], []]
                            self.books[("hl", x["coin"])] = Book(
                                [(float(l["px"]), float(l["sz"])) for l in lv[0]],
                                [(float(l["px"]), float(l["sz"])) for l in lv[1]])
            except Exception as e:
                log.warning("HL book stream: %s", e)
            self._hl_ws = None
            self.hl_ws_since = 0.0
            await asyncio.sleep(3)

    async def _aster_loop(self) -> None:
        while True:
            if not self.aster_syms:
                await self._aster_changed.wait()
            self._aster_changed.clear()
            url = ASTER_WS + "/".join(f"{s.lower()}@depth20@100ms" for s in sorted(self.aster_syms))
            try:
                async with self.s.ws_connect(url, heartbeat=20) as ws:
                    while True:
                        recv = asyncio.ensure_future(ws.receive())
                        chg = asyncio.ensure_future(self._aster_changed.wait())
                        done, _ = await asyncio.wait({recv, chg}, return_when=asyncio.FIRST_COMPLETED)
                        if chg in done:                   # symbol set changed: reconnect with the new streams
                            recv.cancel()
                            break
                        chg.cancel()
                        msg = recv.result()
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                            continue
                        d = json.loads(msg.data)
                        x = d.get("data") or {}
                        sym = (x.get("s") or d.get("stream", "").split("@")[0]).upper()
                        if not sym:
                            continue
                        self.books[("aster", sym)] = Book([(float(p), float(q)) for p, q in x.get("b", [])],
                                                          [(float(p), float(q)) for p, q in x.get("a", [])])
            except Exception as e:
                log.warning("Aster book stream: %s", e)
                await asyncio.sleep(3)
