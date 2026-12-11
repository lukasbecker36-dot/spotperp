"""Engine: Aster <-> Hyperliquid perp-perp funding-arb screener (alerts only, never trades), plus the
hourly scam-candidate screen (its output/scam_log_*.csv feed the wake watch in hyperdata).

Loops
  funding  every FUNDING_SCAN_SECONDS: both venues' predicted funding, books and volumes -> one row per
           pair (funding_arb.build_row) -> data/funding_arb_snapshot.json (/screen, /pair) -> alerts
  history  hourly: 8 days of settled funding for the liquid pairs (24h / 3d / 7d gaps)
  scam     hourly: scam_screen sweep, /scam board, scam_log CSV
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import aiohttp

import basis
import config
import funding_arb as fa
import scam_screen
import score_alerts
import store
from auth import load_env
from feeds import Books
from notify import Notifier
from venues import Aster, Hyperliquid, VenueError

log = logging.getLogger("live_monitor")
VOLUME_REFRESH_SECONDS = 300
OI_CAP_REFRESH_SECONDS = 300                     # HL open-interest-cap list (weight 20 per dex)
HISTORY_DAYS = max(8, int(config.STABILITY_DAYS) + 1)   # enough for the 30-day gap stability
BASIS_STATS_SECONDS = 600
HL_HISTORY_PAUSE_S = 10.0         # ~6 HL calls/min: the per-IP budget is shared with ~15 other HL bots here


def _write_json(path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj))
    tmp.replace(path)


class Engine:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.notifier = Notifier(session)
        self.aster = Aster(session)
        self.hl = Hyperliquid(session)
        self.pairs: list[fa.Pair] = []
        self.intervals: dict[str, float] = {}
        self.pairs_ms = 0
        self.aster_vol: dict[str, float] = {}
        self.vol_ms = 0
        self.hl_mkts: dict[str, dict] = {}
        self.aster_hist: dict[str, list[tuple[int, float]]] = {}
        self.stab: dict[str, dict] = {}                  # pair key -> 30-day gap stability (hourly)
        self._backfilled: set[str] = set()               # pairs refetched whole once for the longer window
        self.hl_hist: dict[str, list[tuple[int, float]]] = {}
        self.rows: list[fa.Row] = []
        self.hl_capped: set[str] = set()                 # HL coins at their open-interest cap
        self.capped_ms = 0
        try:                                             # saved history: a restart only fetches what's new
            saved = json.loads(config.FUNDING_HISTORY_FILE.read_text())
            self.aster_hist = {k: [tuple(x) for x in v] for k, v in saved.get("aster", {}).items()}
            self.hl_hist = {k: [tuple(x) for x in v] for k, v in saved.get("hl", {}).items()}
        except (FileNotFoundError, ValueError, AttributeError):
            pass
        self.basis = basis.BasisHistory()
        self.basis_stats_ms = 0
        self.edge_hold = fa.EdgeHold()
        self.score_db = score_alerts.connect()
        self.score_state = score_alerts.AlertState()
        self.score_level: float | None = None             # the level the state's episodes belong to
        self.books = Books(session)                       # HL touch for the pairs that matter (websocket)
        try:
            self.alerts = fa.AlertState.load(json.loads(config.FUNDING_ALERT_STATE_FILE.read_text()))
        except (FileNotFoundError, ValueError):
            self.alerts = fa.AlertState()

    async def start(self) -> None:
        log.info("engine up: funding-arb screener (alerts only) + scam screen")
        try:                                             # the basis history survives restarts via the CSV log
            self.basis = await asyncio.to_thread(basis.load_logs, config.OUTPUT_DIR, int(time.time() * 1000))
            log.info("basis history reloaded for %d pairs", len(self.basis.ts))
        except Exception:
            log.exception("basis history reload failed; starting empty")
        await asyncio.gather(self._funding_loop(), self._history_loop(), self._scam_loop(),
                             self.books._hl_loop())

    # ── pairs ──
    async def _refresh_pairs(self) -> None:
        syms = await self.aster.symbols()
        self.intervals = await self.aster.funding_intervals()
        universe = {}
        for dex in config.HL_DEXES:
            universe[dex] = [m["name"] for m in await self.hl.markets(dex)]
        pairs = fa.match_pairs(syms, universe)
        if pairs:
            added = {p.key for p in pairs} - {p.key for p in self.pairs}
            if self.pairs and added:
                log.info("new pairs: %s", sorted(added))
            self.pairs, self.pairs_ms = pairs, int(time.time() * 1000)
            log.info("%d pairs listed on both venues (%d coins, %d stocks)", len(pairs),
                     sum(p.kind == "coin" for p in pairs), sum(p.kind == "stock" for p in pairs))

    # ── funding scan ──
    async def _funding_loop(self) -> None:
        while True:
            try:
                await self._scan()
            except Exception:
                log.exception("funding scan failed")
            await asyncio.sleep(config.FUNDING_SCAN_SECONDS)

    async def _scan(self) -> None:
        now = int(time.time() * 1000)
        if not self.pairs or now - self.pairs_ms > config.FUNDING_PAIRS_REFRESH_SECONDS * 1000:
            await self._refresh_pairs()
        if now - self.vol_ms > VOLUME_REFRESH_SECONDS * 1000:
            self.aster_vol, self.vol_ms = await self.aster.volumes(), now
        prem, books = await asyncio.gather(self.aster.premium(), self.aster.books())
        mkts = {}
        for dex in config.HL_DEXES:
            for m in await self.hl.markets(dex):
                mkts[m["name"]] = m
        self.hl_mkts = mkts
        if now - self.capped_ms > OI_CAP_REFRESH_SECONDS * 1000:
            try:
                capped: set[str] = set()
                for dex in config.HL_DEXES:
                    got = await self.hl.info({"type": "perpsAtOpenInterestCap", **({"dex": dex} if dex else {})})
                    capped.update(c for c in (got or []) if isinstance(c, str))
                if capped != self.hl_capped:
                    log.info("HL open interest at cap: %s", sorted(capped))
                self.hl_capped, self.capped_ms = capped, now
            except Exception as e:                       # keep the last list; retry next scan
                log.warning("HL OI-cap list failed: %s", e)
        if not self.stab and self.aster_hist and self.pairs:   # at start, from the saved history
            self._compute_stab()
        rows = []
        settings = fa.load_settings()
        carry_mode = settings.get("carry_mode", "fast")
        for p in self.pairs:
            pr, bk, m = prem.get(p.aster_symbol), books.get(p.aster_symbol), mkts.get(p.hl_coin)
            if not pr or not bk or not m:
                continue
            rows.append(fa.build_row(
                p, aster_rate=pr["rate"], aster_interval_h=self.intervals.get(p.aster_symbol, 8.0),
                next_aster_ms=pr["next_ms"], hl_rate_h=m["funding"], aster_bid=bk[0], aster_ask=bk[1],
                hl_bid=m["bid"], hl_ask=m["ask"], aster_vol=self.aster_vol.get(p.aster_symbol, 0.0),
                hl_vol=m["vol"], aster_hist=self.aster_hist.get(p.aster_symbol),
                hl_hist=self.hl_hist.get(p.hl_coin), now_ms=now, hl_mid=m.get("mid"), carry_mode=carry_mode,
                stab=self.stab.get(p.key)))
            rows[-1].hl_oi_capped = p.hl_coin in self.hl_capped
        for r in rows:                                   # HL's actual touch where it is streamed
            b = self.books.get("hl", r.key, refresh=False)
            if b and b.bid and b.ask:
                r.hl_tbid, r.hl_task = b.bid, b.ask
        for r in rows:                                   # judged with the operator's /alert settings
            r.why_not = fa.why_not(r, settings["min_apr"], settings["min_vol"])
            r.alertable = not r.why_not
        self.edge_hold.update(rows, now)                 # /screen scores levels that have held, not flickers
        rows.sort(key=lambda r: (r.direction == 0, -r.net_apr))
        self.rows = rows
        _write_json(config.FUNDING_SNAPSHOT_FILE, {
            "ts_ms": now, "rows": [r.to_dict() for r in rows], "n_pairs": len(self.pairs),
            "history_pairs": len(self.hl_hist), "settings": settings})
        _write_json(config.HEARTBEAT_FILE, {"ts_ms": now, "mode": "alerts only", "pairs": len(self.pairs),
                                            "alertable": sum(r.alertable for r in rows)})
        try:
            await self._record_basis(rows, now)
        except Exception:
            log.exception("basis record failed")
        try:
            await self._watch_touch(rows)
        except Exception:
            log.exception("HL touch watch failed")
        try:
            await self._score_alerts(rows, now, settings)
        except Exception:
            log.exception("score alerts failed")
        try:
            await self._dislocation_alerts(rows, settings)
        except Exception:
            log.exception("dislocation alerts failed")
        if settings["alerts"]:
            msgs = fa.plan_alerts(rows, self.alerts, now, min_apr=settings["min_apr"], min_vol=settings["min_vol"])
            for m in msgs:
                log.info("alert: %s", m.splitlines()[0])
                await self.notifier.alert(m)
            _write_json(config.FUNDING_ALERT_STATE_FILE, self.alerts.dump())

    async def _dislocation_alerts(self, rows: list[fa.Row], settings: dict) -> None:
        """Ping a tradeable dislocation once per pair, re-armed when it clears (fa.dislocation_trade)."""
        if not settings.get("disloc_alerts", True):
            return
        min_bps = float(settings.get("disloc_min_bps", config.DISLOCATION_ALERT_MIN_BPS))
        try:
            bstats = json.loads(config.BASIS_STATS_FILE.read_text()).get("pairs") or {}
        except (FileNotFoundError, ValueError):
            bstats = {}
        alerted = getattr(self, "_disloc_alerted", None)
        if alerted is None:
            alerted = self._disloc_alerted = set()
        for r in rows:
            if r.hl_oi_capped:
                continue
            d = r.to_dict()
            t = fa.dislocation_trade(d, bstats.get(r.key))
            if t is None:
                alerted.discard(r.key)                   # cleared: re-arm
                continue
            if (r.key in alerted or t["expected"] is None or t["expected"] < min_bps
                    or r.aster_vol < config.FUNDING_ALERT_MIN_ASTER_VOL):
                continue
            alerted.add(r.key)
            msg = fa.format_dislocation_alert(d, t)
            log.info("dislocation alert: %s", msg.splitlines()[0])
            await self.notifier.alert(msg)

    async def _score_alerts(self, rows: list[fa.Row], now: int, settings: dict) -> None:
        """Record every pair's /screen score (for /scores) and alert on a crossing of /alert score LEVEL."""
        try:
            bstats = json.loads(config.BASIS_STATS_FILE.read_text()).get("pairs") or {}
        except (FileNotFoundError, ValueError):
            bstats = {}
        scored = []
        for r in rows:
            if r.direction == 0 or r.hl_oi_capped:
                continue
            d = r.to_dict()
            unsteady = (r.aster_vol < config.FUNDING_ALERT_MIN_ASTER_VOL
                        or (r.stab_eff is not None and (r.stab_eff < config.FUNDING_ALERT_MIN_EFF
                                                        or r.stab_dir != r.direction)))
            sc = fa.screen_score(d, bstats.get(r.key))
            if sc is not None:
                scored.append((d, sc, unsteady))
        score_alerts.record(self.score_db, now, [(d["key"], round(sc["score"], 2)) for d, sc, _ in scored])
        level = settings.get("score_level")
        if level != self.score_level:                    # switched off or moved: start episodes afresh
            self.score_state.reset()
            self.score_level = level
        if level is None:
            return
        for d, sc, unsteady in scored:
            if unsteady:                                 # recorded for /scores, but never pinged
                continue
            if self.score_state.observe(now, d["key"], sc["score"], float(level)):
                msg = score_alerts.format_alert(d, sc, float(level))
                log.info("score alert: %s", msg.splitlines()[0])
                await self.notifier.alert(msg)

    async def _watch_touch(self, rows: list[fa.Row]) -> None:
        """Stream HL books for open arb positions (always) and the best HL_TOUCH_WATCH_TOP pairs on the
        board (while under HL_TOUCH_WATCH_MAX subscriptions)."""
        held: list[str] = []
        try:
            conn = store.connect()
            try:
                held = [p["hl_coin"] for p in store.active(conn)]
            finally:
                conn.close()
        except Exception as e:                           # the trader's DB may not exist yet
            log.debug("no trade DB for the touch watch: %s", e)
        best = sorted((r for r in rows if r.direction and not r.hl_oi_capped), key=lambda r: -r.net_apr)
        for coin in held:
            await self.books.watch_hl(coin)
        for r in best[:config.HL_TOUCH_WATCH_TOP]:
            if len(self.books.hl_coins) >= config.HL_TOUCH_WATCH_MAX:
                break
            await self.books.watch_hl(r.key)

    async def _record_basis(self, rows: list[fa.Row], now: int) -> None:
        logged = []
        for r in rows:
            q = basis.quad(r.aster_bid, r.aster_ask, r.hl_bid, r.hl_ask, r.hl_mid, r.hl_tbid, r.hl_task)
            if q:
                self.basis.add(r.key, now, q)
                logged.append((r.key, r.aster_bid, r.aster_ask, r.hl_bid, r.hl_ask, r.hl_mid,
                               r.hl_tbid, r.hl_task))
        basis.append_log(config.OUTPUT_DIR, now, logged)
        if now - self.basis_stats_ms >= BASIS_STATS_SECONDS * 1000:
            self.basis_stats_ms = now
            self.basis.trim(now)
            stats = await asyncio.to_thread(self.basis.stats, now)
            _write_json(config.BASIS_STATS_FILE, {"ts_ms": now, "pairs": stats})

    # ── funding history ──
    async def _history_loop(self) -> None:
        while not (self.hl_mkts and self.aster_vol):     # wait for a scan that filled markets + volumes
            await asyncio.sleep(10)
        while True:
            t0 = time.time()
            try:
                n = await self._refresh_history()
                log.info("funding history refreshed for %d pairs in %.0fs", n, time.time() - t0)
            except Exception:
                log.exception("funding history refresh failed")
            await asyncio.sleep(max(60.0, config.FUNDING_HISTORY_REFRESH_SECONDS - (time.time() - t0)))

    async def _refresh_history(self) -> int:
        start = int(time.time() * 1000) - HISTORY_DAYS * 86_400_000
        n = 0
        for p in list(self.pairs):
            m = self.hl_mkts.get(p.hl_coin)
            tracked = p.hl_coin in self.hl_hist           # keep a pair once its volume briefly dips
            if p.key not in self._backfilled:              # history shorter than the window: refetch it whole, once
                self._backfilled.add(p.key)
                for hist, k in ((self.aster_hist, p.aster_symbol), (self.hl_hist, p.hl_coin)):
                    if hist.get(k) and hist[k][0][0] > start + 2 * 86_400_000:
                        hist[k] = []
            if not m or (not tracked and min(m["vol"], self.aster_vol.get(p.aster_symbol, 0))
                         < config.FUNDING_HISTORY_MIN_VOLUME_USD):
                continue
            try:
                # After the first full 8-day pull, fetch only prints since the last one: HL's /info weight
                # budget is per IP and shared with the other bots on this box.
                self.aster_hist[p.aster_symbol] = await self._extend(
                    self.aster_hist.get(p.aster_symbol), start, lambda s: self.aster.funding_history(p.aster_symbol, s))
                await asyncio.sleep(0.3)
                self.hl_hist[p.hl_coin] = await self._extend(
                    self.hl_hist.get(p.hl_coin), start, lambda s: self.hl.funding_history(p.hl_coin, s))
                await asyncio.sleep(HL_HISTORY_PAUSE_S)
                n += 1
            except VenueError as e:
                log.warning("history %s: %s", p.key, e)
                await asyncio.sleep(30)                  # rate-limited: back off before the next pair
        if self.hl_hist:
            _write_json(config.FUNDING_HISTORY_FILE, {"aster": self.aster_hist, "hl": self.hl_hist})
        self._compute_stab()
        return n

    def _compute_stab(self) -> None:
        now = int(time.time() * 1000)
        for p in list(self.pairs):
            s = fa.stability(self.aster_hist.get(p.aster_symbol), self.hl_hist.get(p.hl_coin),
                             self.intervals.get(p.aster_symbol, 8.0), now)
            if s:
                self.stab[p.key] = s

    @staticmethod
    async def _extend(prev, start_ms, fetch):
        since = prev[-1][0] + 1 if prev else start_ms
        new = await fetch(since)
        return [x for x in (prev or []) + new if x[0] >= start_ms]

    # ── scam screen (as before; nothing is held now, so no open positions to flag) ──
    async def _scam_loop(self) -> None:
        """Hourly scam-candidate screen (scam_screen.py): write the /scam board
        and alert names that newly look like insider-squeeze setups. Public
        data only; it never trades, and a failure here only skips a sweep."""
        if not config.SCAM_SCREEN:
            return
        screen = scam_screen.ScamScreen(self.session)
        try:
            prev = json.loads(config.SCAM_SNAPSHOT_FILE.read_text())
            alerted = {k: int(v) for k, v in (prev.get("alerted") or {}).items()}
        except (FileNotFoundError, json.JSONDecodeError, AttributeError):
            alerted = {}
        await asyncio.sleep(60)            # let startup settle first
        while True:
            try:
                metrics = await screen.sweep()
                rows = [scam_screen.score(m, screen.have_mcap_data) for m in metrics]
                now = int(time.time() * 1000)
                message, alerted = scam_screen.plan_alert(rows, alerted, now, {})
                config.SCAM_SNAPSHOT_FILE.write_text(json.dumps(
                    scam_screen.snapshot(rows, alerted, now)
                ))
                if message and config.SCAM_ALERTS:
                    await self.notifier.alert(message)
                try:
                    scam_screen.log_sweep(metrics, rows, now)
                except Exception:
                    log.exception("scam log write failed")
                log.info("scam screen: %d coin perps, %d at score>=%d", len(rows),
                         sum(r.score >= config.SCAM_ALERT_SCORE for r in rows),
                         config.SCAM_ALERT_SCORE)
            except Exception:
                log.exception("scam screen sweep failed")
            await asyncio.sleep(config.SCAM_SCREEN_INTERVAL_SECONDS)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    load_env()
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession() as session:
        await Engine(session).start()


if __name__ == "__main__":
    asyncio.run(main())
