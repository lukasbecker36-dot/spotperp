"""Telegram control bot for the funding-arb screener: long-polls getUpdates, no bot framework.

Auth: only chat IDs in CONTROL_TELEGRAM_CHAT_IDS may issue commands. /stop needs the literal YES.
The bot never trades: it reads the engine's snapshot files, writes the alert settings file, reads the
sub-accounts' balances, and shells out to systemctl / git for service control.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import subprocess
import time

import aiohttp

import config
import funding_arb as fa
import positions as pos
import equity
import recon
import score_alerts
import store
import trade_cmds as tc
from auth import load_aster_credentials, load_aster_sub_credentials, load_env, load_telegram_credentials
from venues import Aster, Hyperliquid, VenueError

log = logging.getLogger("control_bot")

ENGINE_SERVICE = "basis-trade.service"
TRADER_SERVICE = "basis-trade-trader.service"
CONTROL_SERVICE = "basis-trade-control.service"

HELP = """Funding arb (Aster <-> Hyperliquid perps) — screener, alerts and a maker-entry trader
/screen [n] — pairs with a consistent funding gap, ranked by score: basis entry now + the pair's 24h-p90 exit - fees + 24h of carry
/screen all [n] — every pair, including ones whose now/24h/3d gaps disagree
/pair SYMBOL — one pair in detail (BTC, kPEPE, TSLA, xyz:TSLA, ASTERUSDT)
/alert — alert settings; /alert on|off; /alert 30 (min net %/yr); /alert vol 1000000 (min 24h volume)
/alert disloc on|off|N — ping tradeable basis dislocations (Aster lagging a sharp HL move, ≥N bp expected after fees)
/alert carry slow|fast — slow: pair direction (and the 'funding turned against you' alert) from the 3d/7d gaps
/alert score LEVEL|auto|off — alert when a pair's /screen score holds at/above LEVEL · /scores [days] — how often each level fires
/equity [days] — account value of both sub-accounts, daily change and chart · /recon — the bot's legs vs the venues
/pos — open arb positions: each leg's uPnL, funding, fees; total P&L; basis; close-now P&L
/balance — the arb sub-accounts on both venues (HL perp/spot, Aster futures USDT)
/scam [n] | /scam neg | /scam SYMBOL — scam-candidate screen (insider-squeeze setups; hourly)
/status — engine heartbeat
/log [n] — last engine journal lines
/start /stop YES /restart [trader] — service control
/update — git pull + restart engine, trader (if idle) and control bot
""" + "\n" + tc.help_text()

BOT_COMMANDS = [
    {"command": "screen", "description": "Arb board scored on basis + funding: [n] | all"},
    {"command": "pair", "description": "One pair in detail: SYMBOL"},
    {"command": "alert", "description": "Alert settings: on|off | min %/yr | vol USD | score LEVEL|auto|off"},
    {"command": "pos", "description": "Open arb positions: P&L, funding, fees, basis | set | clear"},
    {"command": "enter", "description": "Maker entry: SYMBOL NOTIONAL [min_edge] [maker=hl|aster]"},
    {"command": "exit", "description": "Close: ID|SYMBOL now|passive [target] [qty] | cancel"},
    {"command": "cancel", "description": "Stop a working entry/exit: ID|SYMBOL"},
    {"command": "orders", "description": "Positions, exit target vs exit edge now + 24h range"},
    {"command": "fills", "description": "One position's fills, legs and P&L: [ID|SYMBOL]"},
    {"command": "assetmode", "description": "Aster sub-account asset mode: [single|multi]"},
    {"command": "yes", "description": "Confirm a fast-market hold (within 30s of the prompt)"},
    {"command": "scores", "description": "Score history: alerts/day per /alert score level"},
    {"command": "equity", "description": "Account value of both sub-accounts, daily change + chart"},
    {"command": "pnl", "description": "Realised P&L: today, 7d, all time"},
    {"command": "recon", "description": "Bot's legs vs what the venues hold"},
    {"command": "recompute", "description": "Re-derive a position's entry edge from fills: ID|SYMBOL"},
    {"command": "remove", "description": "Stop tracking a position closed by hand: ID|SYMBOL YES"},
    {"command": "entrystats", "description": "Entries: quoted vs achieved edge by maker venue"},
    {"command": "trades", "description": "Closed arbs and P&L"},
    {"command": "adopt", "description": "Manage a pair already open: SYMBOL"},
    {"command": "stops", "description": "Protective stops: list | ID|SYMBOL on|off"},
    {"command": "auto", "description": "Auto passive exit on the exit alert: ID|SYMBOL [off]"},
    {"command": "exitalerts", "description": "Mute/unmute exit + funding-flip alerts: ID|SYMBOL off|on"},
    {"command": "flatten", "description": "Close everything now (YES)"},
    {"command": "balance", "description": "Arb sub-account balances on both venues"},
    {"command": "scam", "description": "Scam-candidate screen: [n] | neg | SYMBOL"},
    {"command": "status", "description": "Engine status and heartbeat"},
    {"command": "log", "description": "Recent engine log lines"},
    {"command": "start", "description": "Start the engine service"},
    {"command": "stop", "description": "Stop the engine service (YES)"},
    {"command": "restart", "description": "Restart the engine service"},
    {"command": "update", "description": "Git pull + restart (deploy latest code)"},
]


def _snapshot() -> tuple[dict | None, float]:
    try:
        snap = json.loads(config.FUNDING_SNAPSHOT_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None, 0.0
    return snap, (time.time() * 1000 - snap.get("ts_ms", 0)) / 1000


def _basis_stats() -> dict:
    """{pair key: basis percentiles} from the engine's BASIS_STATS_FILE ({} if not written yet)."""
    try:
        return json.loads(config.BASIS_STATS_FILE.read_text()).get("pairs") or {}
    except (FileNotFoundError, ValueError):
        return {}


def _isfloat(x: str) -> bool:
    try:
        float(x)
        return True
    except ValueError:
        return False


def find_row(rows: list[dict], query: str) -> dict | None:
    q = query.strip()
    qu = q.upper()
    for r in rows:
        if q == r["key"] or qu == r["key"].upper() or qu == r["aster_symbol"] or qu + "USDT" == r["aster_symbol"]:
            return r
    for r in rows:                                     # "TSLA" -> "xyz:TSLA"
        if r["key"].split(":")[-1].upper() == qu:
            return r
    return None


class ControlBot:
    def __init__(self, session: aiohttp.ClientSession):
        creds = load_telegram_credentials()
        if not creds.bot_token:
            raise RuntimeError("ALERT_TELEGRAM_BOT_TOKEN not set")
        if not creds.control_chat_ids:
            raise RuntimeError("CONTROL_TELEGRAM_CHAT_IDS not set")
        self._token = creds.bot_token
        self._allowed = set(creds.control_chat_ids)
        self._session = session
        self._offset = 0

    # ── telegram plumbing ──

    async def _register_commands(self) -> None:
        url = f"https://api.telegram.org/bot{self._token}/setMyCommands"
        async with self._session.post(url, json={"commands": BOT_COMMANDS}) as resp:
            if resp.status == 200:
                log.info("registered %d bot commands", len(BOT_COMMANDS))
            else:
                log.warning("setMyCommands failed: %s", await resp.text())

    async def run(self) -> None:
        log.info("control bot started, allowed chats: %s", self._allowed)
        await self._register_commands()
        asyncio.create_task(self._equity_loop())
        while True:
            try:
                for update in await self._get_updates():
                    await self._handle_update(update)
            except Exception:
                log.exception("update loop error")
                await asyncio.sleep(5)

    async def _get_updates(self) -> list[dict]:
        url = f"https://api.telegram.org/bot{self._token}/getUpdates"
        async with self._session.get(url, params={"timeout": 50, "offset": self._offset + 1},
                                     timeout=aiohttp.ClientTimeout(total=60)) as resp:
            payload = await resp.json()
        if not payload.get("ok"):
            log.warning("getUpdates failed: %s", payload)
            await asyncio.sleep(5)
            return []
        updates = payload.get("result", [])
        if updates:
            self._offset = max(u["update_id"] for u in updates)
        return updates

    async def _send(self, chat_id: str, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        for start in range(0, len(text), 3800):
            async with self._session.post(url, json={"chat_id": chat_id, "parse_mode": "HTML",
                                                     "text": f"<pre>{html.escape(text[start:start + 3800])}</pre>"},
                                          timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    log.warning("sendMessage failed: %s", await resp.text())

    async def _handle_update(self, update: dict) -> None:
        message = update.get("message")          # new messages only: an edited old "/stop YES" must not re-run
        if not message:
            return
        chat_id = str(message.get("chat", {}).get("id", ""))
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            return
        if chat_id not in self._allowed:
            log.warning("unauthorised chat %s: %s", chat_id, text)
            return
        parts = text.split()
        command = parts[0].lstrip("/").split("@")[0].lower()
        try:
            reply = await self._dispatch(command, parts[1:])
        except Exception as exc:
            log.exception("command %s failed", command)
            reply = f"error: {exc}"
        if reply:
            await self._send(chat_id, reply)

    # ── dispatch ──

    async def _dispatch(self, command: str, args: list[str]) -> str:
        confirmed = bool(args) and args[-1] == "YES"
        if command in ("help", "start_help"):
            return HELP
        if command == "screen":
            return self._cmd_screen(args)
        if command == "pair":
            return await self._cmd_pair(args)
        if command == "alert":
            return self._cmd_alert(args)
        if command == "scores":
            return self._cmd_scores(args)
        if command == "equity":
            return await self._cmd_equity(args)
        if command == "pnl":
            return tc.cmd_pnl(self._tconn())
        if command == "recon":
            return await self._cmd_recon()
        if command == "remove":
            return tc.cmd_remove(self._tconn(), args)
        if command == "recompute":
            return tc.cmd_recompute(self._tconn(), args)
        if command == "pos":
            return await self._cmd_pos(args)
        if command in ("enter", "exit", "adopt"):
            snap, _ = _snapshot()
            rows = (snap or {}).get("rows") or []
            fn = {"enter": tc.cmd_enter, "exit": tc.cmd_exit, "adopt": tc.cmd_adopt}[command]
            return await fn(self._tconn(), args, find_row, rows)
        if command == "yes":
            return await self._cmd_yes()
        if command == "assetmode":
            return await tc.cmd_assetmode(self._tconn(), args)
        if command == "exitalerts":
            return tc.cmd_exitalerts(self._tconn(), args)
        if command in ("cancel", "stops", "auto"):
            return await tc.cmd_simple(self._tconn(), command, args)
        if command == "flatten":
            return await tc.cmd_flatten(self._tconn(), args)
        if command == "orders":
            snap, _ = _snapshot()
            return tc.cmd_orders(self._tconn(), (snap or {}).get("rows") or [], _basis_stats())
        if command == "trades":
            return tc.cmd_trades(self._tconn(), args)
        if command == "fills":
            return tc.cmd_fills(self._tconn(), args)
        if command == "entrystats":
            return tc.cmd_entrystats(self._tconn(), args)
        if command == "balance":
            return await self._cmd_balance()
        if command == "scam":
            return self._cmd_scam(args)
        if command == "status":
            return await self._cmd_status()
        if command == "log":
            return await self._cmd_log(args)
        if command == "start":
            return await self._systemctl("start")
        if command == "stop":
            return await self._systemctl("stop") if confirmed else "this stops the engine — repeat as: /stop YES"
        if command == "restart":
            if args and args[0].lower() == "trader":
                return await self._systemctl("restart", TRADER_SERVICE)
            return await self._systemctl("restart")
        if command == "update":
            return await self._update()
        return f"unknown command /{command}\n\n{HELP}"

    # ── funding arb ──

    def _cmd_screen(self, args: list[str]) -> str:
        snap, age = _snapshot()
        if snap is None:
            return "no funding data yet — the engine's first scan runs within a minute of start"
        show_all = bool(args) and args[0].lower() == "all"
        nums = [a for a in args if a.isdigit()]
        n = int(nums[0]) if nums else 15
        s = snap.get("settings") or fa.load_settings()
        out = fa.format_board(snap["rows"], n, age, s["min_apr"], show_all, _basis_stats())
        if snap.get("history_pairs", 0) == 0:
            out += "\n(24h/3d/7d history still loading — the first pass takes a few minutes)"
        return out

    async def _cmd_pair(self, args: list[str]) -> str:
        if not args:
            return "usage: /pair SYMBOL (BTC, kPEPE, TSLA, xyz:TSLA or the Aster symbol)"
        snap, age = _snapshot()
        if snap is None:
            return "no funding data yet"
        r = find_row(snap["rows"], args[0])
        if r is None:
            return f"{args[0]} isn't listed on both venues (or has no live book on one of them)"
        bstats = _basis_stats().get(r["key"])
        out = fa.format_pair(r, age, await self._books(r), bstats)
        # A held position: its own funding timing (the board above is for today's gap direction).
        for p in store.active(self._tconn()):
            if p["key"] != r["key"]:
                continue
            lines = [f"\nyour #{p['id']} ({tc._dir(p['direction'])}): "
                     + (fa.settlement_line(fa.aster_settlement(r, p["direction"]), always=True) or "-")]
            t = fa.exit_timing(r, p["direction"])
            if t:
                lines.append(t["text"])
            out += "\n".join(lines)
        return out

    async def _books(self, r: dict) -> dict | None:
        """Live top-of-book depth on both venues; a venue that fails shows as 'no book'."""
        session = getattr(self, "_session", None)
        if session is None:
            return None
        a, h = await asyncio.gather(Aster(session).depth(r["aster_symbol"], 10),
                                    Hyperliquid(session).l2book(r["key"]), return_exceptions=True)
        return {"aster": None if isinstance(a, BaseException) else a,
                "hl": None if isinstance(h, BaseException) else h}

    def _cmd_alert(self, args: list[str]) -> str:
        if args and args[0].lower() == "score":
            return self._alert_score(args[1:])
        if args and args[0].lower() == "disloc":
            a2 = args[1].lower() if len(args) > 1 else ""
            if a2 in ("on", "off"):
                fa.save_settings(disloc_alerts=a2 == "on")
            elif a2 and _isfloat(a2):
                fa.save_settings(disloc_alerts=True, disloc_min_bps=float(a2))
            elif a2:
                return "usage: /alert disloc on|off|MIN_BPS (expected basis after fees, default 20)"
            args = []
        if args and args[0].lower() == "carry":
            if len(args) < 2 or args[1].lower() not in ("slow", "fast"):
                return ("usage: /alert carry slow|fast — slow: a pair's direction comes from the 3-day and 7-day "
                        "gaps (holds through daily flips); fast: now / 24h / 3d")
            fa.save_settings(carry_mode=args[1].lower())
            args = []                                    # done: just show the settings
        if args:
            a = args[0].lower()
            if a in ("on", "off"):
                fa.save_settings(alerts=a == "on")
            elif a in ("vol", "volume") and len(args) > 1:
                try:
                    fa.save_settings(min_vol=float(args[1].replace(",", "")))
                except ValueError:
                    return "usage: /alert vol 1000000"
            else:
                try:
                    v = float(a.rstrip("%"))
                except ValueError:
                    return "usage: /alert on|off | /alert 30 (min net %/yr) | /alert vol 1000000"
                fa.save_settings(min_apr=v / 100 if v > 2 else v)
        s = fa.load_settings()
        return (f"funding-arb alerts {'ON' if s['alerts'] else 'OFF'}: when a pair's estimated net clears "
                f"{s['min_apr']:.0%}/yr over a {config.FUNDING_HOLD_HOURS / 24:.0f}-day hold, with at least "
                f"${s['min_vol'] / 1e3:,.0f}k 24h volume on both venues, now/24h/3d gaps agreeing, held "
                f"{config.FUNDING_ALERT_SUSTAIN_SECONDS / 60:.0f} min. One alert per episode; a note when it fades.\n"
                f"Also needs: Aster volume ≥ ${config.FUNDING_ALERT_MIN_ASTER_VOL / 1e3:,.0f}k and a "
                f"{config.STABILITY_DAYS:g}-day gap that held its side (eff ≥ {config.FUNDING_ALERT_MIN_EFF:g}, same "
                f"side as today) — score alerts too.\n"
                f"carry mode {s.get('carry_mode', 'fast').upper()}: "
                + ("direction from the 3-day and 7-day gaps (/alert carry fast for now/24h/3d)"
                   if s.get("carry_mode") == "slow" else
                   "direction from the now/24h/3d gaps (/alert carry slow for 3d/7d: holds through daily flips)")
                + "\n" + self._score_alert_line(s) + "\n"
                + (f"dislocation alerts ON: Aster lagging an HL move (≥{config.DISLOCATION_MOVE_BPS / 100:g}% in "
                   f"{config.DISLOCATION_MOVE_MINUTES:g}m), entry ≥{config.DISLOCATION_OVER_P90_BPS:g}bp over its 24h "
                   f"p90, ≥{float(s.get('disloc_min_bps', config.DISLOCATION_ALERT_MIN_BPS)):g}bp expected after "
                   f"fees, Aster ≥${config.FUNDING_ALERT_MIN_ASTER_VOL / 1e3:,.0f}k/day (/alert disloc off|N)"
                   if s.get("disloc_alerts", True) else "dislocation alerts OFF (/alert disloc on)"))

    @staticmethod
    def _score_alert_line(s: dict) -> str:
        lv = s.get("score_level")
        if lv is None:
            return "score alerts OFF (/alert score LEVEL | auto; /scores shows how often each level fires)"
        return (f"score alerts at {lv:g}: when a pair's /screen score holds ≥ {lv:g} for "
                f"{config.SCORE_ALERT_SUSTAIN_SECONDS / 60:g} min; once per pair, re-armed after "
                f"{config.SCORE_ALERT_REARM_MINUTES:g} min below (/alert score off)")

    def _alert_score(self, args: list[str]) -> str:
        usage = "usage: /alert score LEVEL | auto | off"
        if not args:
            return self._score_alert_line(fa.load_settings())
        a = args[0].lower()
        if a == "off":
            fa.save_settings(score_level=None)
        elif a == "auto":
            now = int(time.time() * 1000)
            hist = score_alerts.history(self._sconn(), config.SCORE_HISTORY_DAYS, now)
            lv = score_alerts.auto_level(hist)
            if lv is None:
                return "no score history yet: the engine records scores every scan once deployed — try in a day"
            fa.save_settings(score_level=lv)
        else:
            try:
                fa.save_settings(score_level=float(a))
            except ValueError:
                return usage
        return self._score_alert_line(fa.load_settings())

    def _sconn(self):
        if getattr(self, "_score_conn", None) is None:
            self._score_conn = score_alerts.connect()
        return self._score_conn

    def _cmd_scores(self, args: list[str]) -> str:
        """How often each score level is reached, from recorded history — the data for an /alert level."""
        try:
            days = float(args[0]) if args else config.SCORE_HISTORY_DAYS
        except ValueError:
            return "usage: /scores [days]"
        hist = score_alerts.history(self._sconn(), days, int(time.time() * 1000))
        span = score_alerts.span_days(hist)
        if not hist or span <= 0:
            return "no score history yet (the engine records every pair's /screen score each scan once deployed)"
        scores = sorted(r[2] for r in hist)
        cur = fa.load_settings().get("score_level")
        lad = score_alerts.ladder(hist)
        if cur is not None and all(r["level"] != cur for r in lad):
            lad = score_alerts.ladder(hist, sorted({r["level"] for r in lad} | {cur}))
        out = [f"/screen scores: {span:.1f} days, {len(hist):,} rows, median {scores[len(scores) // 2]:+.0f}, "
               f"max {scores[-1]:+.0f}",
               f"{'level':>7}{'alerts/day':>12}{'pairs':>7}", "-" * 26]
        for r in lad:
            mark = "  ← current" if cur is not None and r["level"] == cur else ""
            out.append(f"{r['level']:>7.0f}{r['per_day']:>12.1f}{r['names']:>7}{mark}")
        auto = score_alerts.auto_level(hist)
        if auto is not None:
            out.append(f"auto (≤{config.SCORE_ALERT_AUTO_PER_DAY:g}/day): {auto:g}")
        out.append(f"alerts/day = what /alert score at that level would have sent: one per pair once it holds "
                   f"{config.SCORE_ALERT_SUSTAIN_SECONDS / 60:g} min, re-armed after "
                   f"{config.SCORE_ALERT_REARM_MINUTES:g} min below. A LOW level can look quiet too (pairs "
                   "sitting above it all day alert once): auto walks down from the top and stops where it "
                   "first gets noisy.")
        return "\n".join(out)

    async def _cmd_pos(self, args: list[str]) -> str:
        snap, _ = _snapshot()
        rows = (snap or {}).get("rows") or []
        if args and args[0].lower() == "set":
            return self._pos_set(args[1:], rows)
        if args and args[0].lower() in ("clear", "del"):
            recs = pos.load_manual()
            r = find_row(rows, args[1]) if len(args) > 1 else None
            key = r["key"] if r else (args[1] if len(args) > 1 else "")
            if recs.pop(key, None) is None:
                return f"no hand-entered Aster leg for {key or '?'}"
            pos.save_manual(recs)
            return f"dropped the hand-entered Aster leg for {key}"
        session = getattr(self, "_session", None)
        hl_sub = os.environ.get("HL_SUBACCOUNT_ADDRESS") or config.HL_SUBACCOUNT_ADDRESS
        if session is None or not hl_sub:
            return "HL_SUBACCOUNT_ADDRESS not set"
        hl = Hyperliquid(session)
        notes = []
        try:
            states = [await hl.clearinghouse(hl_sub, dex) for dex in config.HL_DEXES]
            fills = await hl.user_fills(hl_sub)
            hl_legs = pos.hl_legs(states, fills)
        except VenueError as e:
            hl_legs = {}
            notes.append(f"HL read failed: {e}")
        by_sym = {r["aster_symbol"]: r for r in rows}
        by_key = {r["key"]: r for r in rows}
        aster_legs: dict[str, pos.Leg] = {}
        sub_creds = load_aster_sub_credentials()
        opened = min((l.opened_ms for l in hl_legs.values() if l.opened_ms), default=0)
        if sub_creds:
            a = Aster(session, sub_creds)
            try:
                for p in await a.position_risk():
                    r = by_sym.get(p["symbol"])
                    key = r["key"] if r else p["symbol"]
                    since = (hl_legs[key].opened_ms if key in hl_legs else opened or int(time.time() * 1000) - 7 * 86_400_000) - 600_000
                    inc = (await a.income(p["symbol"], "FUNDING_FEE", since)) + (await a.income(p["symbol"], "COMMISSION", since))
                    aster_legs[key] = pos.aster_leg_live(p, inc)
            except VenueError as e:
                notes.append(f"Aster sub-account read failed: {e}")
        else:
            recs = pos.load_manual()
            if recs:
                notes.append("* Aster leg entered by hand: funding estimated from Aster's funding prints, fees at taker")
            for key, rec in recs.items():
                r = by_key.get(key)
                if key in hl_legs and hl_legs[key].opened_ms:      # legs go on together: use HL's exact open
                    rec = {**rec, "opened_ms": hl_legs[key].opened_ms}
                mark = (r["aster_bid"] + r["aster_ask"]) / 2 if r and r.get("aster_bid") else float(rec["entry"])
                try:
                    prints = await Aster(session).funding_history(rec["symbol"], int(rec["opened_ms"]))
                except VenueError:
                    prints = []
                aster_legs[key] = pos.aster_leg_manual(rec, mark, prints, (r or {}).get("kind", "coin"))
        keys = sorted(set(hl_legs) | set(aster_legs))
        if not keys:
            return "\n".join(["no open positions on the arb sub-accounts"] + notes)
        out = []
        for key in keys:
            r = by_key.get(key)
            books = await self._books(r) if r else None
            out += pos.format_pair(key, aster_legs.get(key), hl_legs.get(key), r, books,
                                   (r or {}).get("kind", "coin"))
            ml = tc.managed_line(self._tconn(), key)
            out.append(ml or f"not managed by the trader (/adopt {key} to manage it)")
            out.append("")
        if not sub_creds and not pos.load_manual():
            notes.append("Aster legs can't be read yet: the arb sub-account needs its own API wallet "
                         "(ASTER_SUB_API_KEY / ASTER_SUB_API_SECRET in .env), or enter them with /pos set")
        return "\n".join(out + notes).strip()

    def _pos_set(self, args: list[str], rows: list[dict]) -> str:
        usage = "usage: /pos set SYMBOL long|short SIZE ENTRY   e.g. /pos set AERO long 1580 0.3113"
        if len(args) < 4 or args[1].lower() not in ("long", "short"):
            return usage
        r = find_row(rows, args[0])
        if r is None:
            return f"{args[0]} isn't a pair listed on both venues"
        try:
            size, entry = float(args[2]), float(args[3])
        except ValueError:
            return usage
        size = abs(size) if args[1].lower() == "long" else -abs(size)
        # opened = the HL leg's open (legs go on together), else now; Aster funding counts from then
        recs = pos.load_manual()
        recs[r["key"]] = {"symbol": r["aster_symbol"], "size": size, "entry": entry,
                          "opened_ms": int(time.time() * 1000)}
        pos.save_manual(recs)
        return (f"Aster leg for {r['key']} saved: {args[1].lower()} {abs(size):g} {r['aster_symbol']} @ {entry:g}. "
                f"Funding counts from the HL leg's open time.")

    def _tconn(self):
        if getattr(self, "_trade_conn", None) is None:
            self._trade_conn = store.connect()
        return self._trade_conn

    async def _cmd_yes(self) -> str:
        """Confirm the latest fast-market prompt(s) from the trader, within FAST_CONFIRM_SECONDS."""
        conn = self._tconn()
        prompts = store.kv_get(conn, "fast-prompts", {}) or {}
        now = store.now_ms()
        live = [int(pid) for pid, ts in prompts.items() if now - ts <= config.FAST_CONFIRM_SECONDS * 1000]
        store.kv_set(conn, "fast-prompts", {})
        if not live:
            return (f"nothing to confirm: fast-market prompts expire after {config.FAST_CONFIRM_SECONDS:g}s "
                    "(the run carried on)")
        out = [await tc._queue_and_wait(conn, "hold", pid=pid) for pid in live]
        return "\n".join(out)

    # ── account value / reconciliation ──

    async def _equity_now(self) -> equity.Equity:
        return await equity.snapshot(self._session, load_aster_sub_credentials())

    async def _equity_loop(self) -> None:
        """Record the two sub-accounts' value every EQUITY_SNAPSHOT_MINUTES for /equity's history."""
        while True:
            try:
                equity.record(self._tconn(), await self._equity_now())
            except Exception:
                log.exception("equity snapshot failed")
            await asyncio.sleep(config.EQUITY_SNAPSHOT_MINUTES * 60)

    async def _cmd_equity(self, args: list[str]) -> str:
        try:
            days = float(args[0]) if args else 14.0
        except ValueError:
            return "usage: /equity [days]"
        eq = await self._equity_now()
        return equity.format_equity(eq, equity.daily_marks(self._tconn(), days),
                                    equity.series(self._tconn(), days), days)

    async def _cmd_recon(self) -> str:
        notes = []
        hl_states = None
        hl_sub = os.environ.get("HL_SUBACCOUNT_ADDRESS") or config.HL_SUBACCOUNT_ADDRESS
        if hl_sub:
            try:
                hl = Hyperliquid(self._session)
                hl_states = [await hl.clearinghouse(hl_sub, dex) for dex in config.HL_DEXES]
            except VenueError as e:
                notes.append(f"HL read failed: {e}")
        else:
            notes.append("HL: HL_SUBACCOUNT_ADDRESS not set")
        aster_rows = None
        creds = load_aster_sub_credentials()
        if creds:
            try:
                aster_rows = await Aster(self._session, creds).position_risk()
            except VenueError as e:
                notes.append(f"Aster read failed: {e}")
        else:
            notes.append("Aster: the sub-account's API wallet isn't set (ASTER_SUB_API_KEY/SECRET)")
        return "\n".join([recon.reconcile(self._tconn(), aster_rows, hl_states)] + notes)

    async def _cmd_balance(self) -> str:
        lines = []
        hl_sub = os.environ.get("HL_SUBACCOUNT_ADDRESS") or config.HL_SUBACCOUNT_ADDRESS
        aster_sub = os.environ.get("ASTER_SUBACCOUNT_ADDRESS") or config.ASTER_SUBACCOUNT_ADDRESS
        if hl_sub:
            try:
                b = await Hyperliquid(self._session).balances(hl_sub)
                a = hl_sub
                lines.append(f"HL sub-account {a[:6]}..{a[-4:]}: " + ", ".join(f"{k} ${v:,.2f}" for k, v in b.items()))
            except VenueError as e:
                lines.append(f"HL: {e}")
        else:
            lines.append("HL: HL_SUBACCOUNT_ADDRESS not set")
        if aster_sub:
            try:
                subs = await Aster(self._session, load_aster_credentials()).subaccounts()
                want = aster_sub.lower()
                sub = next((s for s in subs if (s.get("sourceAddr") or s.get("address") or "").lower() == want), None)
                if sub is None:
                    lines.append(f"Aster: {want[:6]}.. is not a sub-account of the main account")
                else:
                    bal = ", ".join(f"{x['asset']} {float(x['balance']):,.2f}" for x in sub.get("futureBalanceList") or [])
                    lines.append(f"Aster sub-account '{sub.get('subAccountName')}' {want[:6]}..{want[-4:]}: futures {bal or 'empty'}")
            except (VenueError, RuntimeError) as e:
                lines.append(f"Aster: {e}")
        else:
            lines.append("Aster: ASTER_SUBACCOUNT_ADDRESS not set")
        return "\n".join(lines)

    # ── scam screen ──

    def _cmd_scam(self, args: list[str]) -> str:
        """The scam-candidate board the engine writes hourly (scam_screen.py)."""
        try:
            snap = json.loads(config.SCAM_SNAPSHOT_FILE.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return ("no scam-screen data yet — the engine runs its first sweep"
                    " ~1min after start (a few minutes while it loads market caps)")
        age_m = (time.time() * 1000 - snap.get("ts_ms", 0)) / 60_000
        rows = snap.get("rows") or []
        arg = args[0] if args else ""
        if arg and not arg.isdigit() and arg.lower() not in ("neg", "negative"):
            sym = arg.upper() if arg.upper().endswith("USDT") else arg.upper() + "USDT"
            r = next((x for x in rows if x["symbol"] == sym), None)
            if r is None:
                return f"{sym} isn't on the scam screen (Aster coin perps only)"
            return (f"{sym}: score {r['score']} (alert at"
                    f" {config.SCAM_ALERT_SCORE}), {age_m:.0f}min old\n"
                    + ("\n".join(f"  • {w}" for w in r["reasons"]) or "  no warning signs"))

        def apr(r: dict) -> str:
            return "" if r.get("funding_apr") is None else f"{r['funding_apr']:+.0%}"

        if arg.lower() in ("neg", "negative"):
            neg = sorted((r for r in rows if r.get("funding_apr") is not None
                          and r["funding_apr"] <= config.SCAM_NEG_FUNDING_APR),
                         key=lambda r: r["funding_apr"])
            if not neg:
                return (f"no coin perps with funding ≤{config.SCAM_NEG_FUNDING_APR:.0%}"
                        f" APR ({age_m:.0f}min old)")
            lines = [f"strongly negative funding ≤{config.SCAM_NEG_FUNDING_APR:.0%} APR"
                     f" — crowded shorts, squeeze risk ({age_m:.0f}min old)",
                     f"{'symbol':<14}{'APR':>8}{'score':>6}"]
            lines += [f"{r['symbol']:<14}{apr(r):>8}{r['score']:>6}" for r in neg]
            return "\n".join(lines)
        n = int(arg) if arg.isdigit() else 15
        top = [r for r in rows if r["score"] >= 1][:n]
        if not top:
            return f"no coin perps show warning signs ({age_m:.0f}min old)"
        lines = [f"scam-candidate screen — top {len(top)} of {len(rows)} coin perps,"
                 f" alert at score ≥{config.SCAM_ALERT_SCORE} ({age_m:.0f}min old)"]
        for r in top:
            lines.append(f"{r['symbol']} [{r['score']}] {', '.join(r['reasons'])}")
        lines.append("/scam SYMBOL for one name, /scam neg for negative funding")
        return "\n".join(lines)

    # ── status / service ──

    async def _cmd_status(self) -> str:
        try:
            hb = json.loads(config.HEARTBEAT_FILE.read_text())
            age = (time.time() * 1000 - hb["ts_ms"]) / 1000
            engine = (f"engine: {'OK' if age < 180 else 'STALE'} (last scan {age:.0f}s ago), {hb.get('mode')}\n"
                      f"pairs on both venues: {hb.get('pairs')}, clearing the alert bar now: {hb.get('alertable')}")
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            engine = "engine: NO HEARTBEAT (not running?)"
        result = await self._run(["systemctl", "is-active", ENGINE_SERVICE])
        orders = tc.cmd_orders(self._tconn(), (_snapshot()[0] or {}).get("rows") or [], _basis_stats())
        return (f"{engine}\nservice: {result.stdout.strip() or 'unknown'}\n{orders}\n\n"
                f"{self._cmd_alert([])}")

    async def _cmd_log(self, args: list[str]) -> str:
        n = min(int(args[0]), 100) if args and args[0].isdigit() else 20
        r = await self._run(["journalctl", "-u", ENGINE_SERVICE, "-n", str(n), "--no-pager", "-o", "cat"])
        return r.stdout.strip() or r.stderr.strip() or "no log lines"

    @staticmethod
    async def _run(cmd: list[str]) -> subprocess.CompletedProcess:
        return await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True)

    async def _systemctl(self, action: str, service: str = ENGINE_SERVICE) -> str:
        result = await self._run(["sudo", "systemctl", action, service])
        if result.returncode != 0:
            return f"systemctl {action} failed: {result.stderr.strip()}"
        return f"systemctl {action} {service}: ok"

    async def _git_pull(self) -> tuple[bool, str]:
        """Fast-forward the deploy checkout to origin/<its current branch>."""
        repo = str(config.PROJECT_ROOT)
        head = await self._run(["git", "-C", repo, "rev-parse", "--abbrev-ref", "HEAD"])
        if head.returncode != 0:
            return False, f"git branch lookup failed: {head.stderr.strip()}"
        branch = head.stdout.strip()
        pull = await self._run(["git", "-C", repo, "pull", "--ff-only", "origin", branch])
        out = (pull.stdout + pull.stderr).strip()
        if pull.returncode != 0:
            return False, f"git pull failed ({branch}):\n{out}"
        return True, f"git pull {branch}: {out.splitlines()[-1] if out else 'ok'}"

    def _trader_restart_note(self) -> str:
        try:
            busy = json.loads(config.TRADER_HEARTBEAT_FILE.read_text()).get("tasks") or []
        except (FileNotFoundError, ValueError):
            busy = []
        if busy:
            return (" | trader NOT restarted: entries/exits working on #" + ", #".join(map(str, busy))
                    + ". /restart trader once they finish")
        return " | "

    async def _update(self) -> str:
        ok, pull_msg = await self._git_pull()
        if not ok:
            return f"❌ update aborted — {pull_msg}\n(no restart)"
        engine_msg = await self._systemctl("restart", ENGINE_SERVICE)
        engine_msg += self._trader_restart_note()
        if "NOT restarted" not in engine_msg:
            engine_msg += await self._systemctl("restart", TRADER_SERVICE)
        subprocess.Popen(["bash", "-c", f"sleep 3 && sudo systemctl restart {CONTROL_SERVICE}"],
                         start_new_session=True)
        return (f"🔄 {pull_msg}\n{engine_msg}\ncontrol bot restarting in ~3s — send /status in a few seconds")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    load_env()
    async with aiohttp.ClientSession() as session:
        await ControlBot(session).run()


if __name__ == "__main__":
    asyncio.run(main())
