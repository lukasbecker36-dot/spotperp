"""All tunables: endpoints, fees, thresholds. Values can be overridden by environment variables of the
same name (set in .env).

The engine is a perp-perp funding-arb SCREENER between Aster and Hyperliquid (alerts only, never trades),
plus the hourly scam-candidate screen whose logs the wake watch reads. It replaced the Aster/KuCoin
spot-perp basis bot on 2026-12-08; that code is in git history (branch claude/pensive-goldberg-q8221t).
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
OUTPUT_DIR = PROJECT_ROOT / "output"
MODE_FILE = DATA_DIR / "mode.env"
SCAM_SNAPSHOT_FILE = DATA_DIR / "scam_snapshot.json"
FUNDING_HISTORY_FILE = DATA_DIR / "funding_history.json"   # settled prints, so a restart only tops up
BASIS_STATS_FILE = DATA_DIR / "arb_basis_stats.json"
MANUAL_POSITIONS_FILE = DATA_DIR / "manual_aster_legs.json"   # /pos set: Aster legs entered by hand     # /pair: 24h / 7d basis percentiles per pair
HEARTBEAT_FILE = DATA_DIR / "heartbeat.json"
FUNDING_SNAPSHOT_FILE = DATA_DIR / "funding_arb_snapshot.json"
FUNDING_ALERT_STATE_FILE = DATA_DIR / "funding_arb_alerts.json"
FUNDING_SETTINGS_FILE = DATA_DIR / "funding_arb_settings.json"     # written by /alert in the control bot

# ── Exchange endpoints ──
ASTER_BASE = os.environ.get("ASTER_BASE", "https://fapi.asterdex.com")
HL_INFO_URL = os.environ.get("HL_INFO_URL", "https://api.hyperliquid.xyz/info")
# HL dexes to pair with Aster: "" = the main crypto dex, "xyz" = trade.xyz stocks/ETFs (HIP-3).
HL_DEXES = [d.strip() for d in os.environ.get("HL_DEXES", ",xyz").split(",")]

# ── Sub-accounts the arb trades from (read-only here: /balance) ──
HL_SUBACCOUNT_ADDRESS = os.environ.get("HL_SUBACCOUNT_ADDRESS", "")
ASTER_SUBACCOUNT_ADDRESS = os.environ.get("ASTER_SUBACCOUNT_ADDRESS", "")

# ── Fees (taker, per fill) used for the round-trip cost: 4 fills (entry + exit on both venues) ──
ASTER_TAKER_FEE = float(os.environ.get("ASTER_TAKER_FEE", "0.00035"))
ASTER_TAKER_FEE_STOCK = float(os.environ.get("ASTER_TAKER_FEE_STOCK", "0.00035"))
HL_TAKER_FEE = float(os.environ.get("HL_TAKER_FEE", "0.00045"))
HL_TAKER_FEE_STOCK = float(os.environ.get("HL_TAKER_FEE_STOCK", "0.00025"))   # xyz growth mode, conservative
HL_MAKER_FEE = float(os.environ.get("HL_MAKER_FEE", "0.00015"))                # base tier
HL_MAKER_FEE_STOCK = float(os.environ.get("HL_MAKER_FEE_STOCK", "0.0001"))
ASTER_MAKER_FEE = float(os.environ.get("ASTER_MAKER_FEE", "0.0001"))


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, str(default)))


# ── Trader (trader.py: live perp-perp execution on the two arb sub-accounts) ──
TRADE_DB_FILE = DATA_DIR / "arb_trades.db"
SCORE_HISTORY_DB = DATA_DIR / "arb_scores.db"
EQUITY_SNAPSHOT_MINUTES = float(os.environ.get("EQUITY_SNAPSHOT_MINUTES", "15"))   # /equity history (control bot)                    # /screen scores per scan, for /scores
TRADER_HEARTBEAT_FILE = DATA_DIR / "trader_heartbeat.json"
TRADING_ENABLED = os.environ.get("TRADING_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off", "")
MAX_POSITION_USD = _f("MAX_POSITION_USD", 0)               # per-leg notional cap (entry + adds); 0 = no cap
ENTRY_DEFAULT_MIN_EDGE_BPS = _f("ENTRY_DEFAULT_MIN_EDGE_BPS", 0)   # basis edge floor when /enter gives none
ENTRY_TIMEOUT_MINUTES = _f("ENTRY_TIMEOUT_MINUTES", 60)
ENTRY_MAX_CLIP_USD = _f("ENTRY_MAX_CLIP_USD", 100)         # largest resting maker clip
ENTRY_HEDGE_SLIP_BPS = _f("ENTRY_HEDGE_SLIP_BPS", 10)      # hedge may land this far below the floor
# An entry keeps working until its notional is HEDGED (unwound clips don't count), but stops once the clips
# it has had to unwind add up to this multiple of the target: the maker side is being picked off.
ENTRY_MAX_UNWIND_MULT = _f("ENTRY_MAX_UNWIND_MULT", 1.0)
# New entries set both legs to this margin mode first: "isolated" (each leg backed only by its own margin,
# notional / leverage) or "cross" (backed by the whole sub-account). Adds keep the position's mode: the
# venues refuse a switch while a position is open.
ENTRY_MARGIN_MODE = os.environ.get("ENTRY_MARGIN_MODE", "isolated").strip().lower()
# Leverage for a new ISOLATED entry when /enter gives no lev=N. Isolated liquidation sits about 1/leverage
# away, so inheriting a venue's 10-20x default would leave each leg 5-10% from liquidation.
ENTRY_DEFAULT_LEVERAGE = int(_f("ENTRY_DEFAULT_LEVERAGE", 3))
# Venue to rest on when /enter (and adds, /adopt) don't say maker=. HL leads price, so a resting HL order
# fills when HL moves and is hedged against a still-stale Aster; resting on Aster gets picked off.
ENTRY_DEFAULT_MAKER = os.environ.get("ENTRY_DEFAULT_MAKER", "hl").lower()
MAX_HEDGE_SLIP_BPS = _f("MAX_HEDGE_SLIP_BPS", 50)          # never cap a hedge further than this past the touch
CLIP_ALERTS = os.environ.get("CLIP_ALERTS", "1") != "0"   # an alert per hedged clip on entry and exit
MIN_HEDGE_NOTIONAL_USD = _f("MIN_HEDGE_NOTIONAL_USD", 11)  # HL rejects orders under $10: batch small fills
UNWIND_SLIP_BPS = _f("UNWIND_SLIP_BPS", 50)
EXIT_SLIP_BPS = _f("EXIT_SLIP_BPS", 50)                    # /exit now and passive-exit hedges
EXIT_PASSIVE_MAX_HOURS = _f("EXIT_PASSIVE_MAX_HOURS", 48)
POLL_SECONDS = _f("TRADER_POLL_SECONDS", 1.0)
REPRICE_MIN_SECONDS = _f("REPRICE_MIN_SECONDS", 2.0)
# A resting entry order is only placed/kept while its edge against the other venue's touch clears the floor
# by this much; once it doesn't, it is cancelled AT ONCE (no REPRICE_MIN_SECONDS wait): a stale order
# resting below the floor is what gets picked off (INIT #8, 23:37: HL bid hit after Aster's bid dropped).
ENTRY_KEEP_BUFFER_BPS = _f("ENTRY_KEEP_BUFFER_BPS", 2.0)
# (Applies to passive exits with a target too: target + buffer.)
# A passive-exit clip that lands more than EXIT_BAD_CLIP_BPS under its target pauses the exit for
# EXIT_PAUSE_SECONDS (any resting order pulled): the market is running through it — don't chase.
EXIT_BAD_CLIP_BPS = _f("EXIT_BAD_CLIP_BPS", 5)
EXIT_PAUSE_SECONDS = _f("EXIT_PAUSE_SECONDS", 60)
# ...and after EXIT_MAX_BAD_CLIPS such clips the exit STOPS (the rest stays open; alert): UMA #12 paused and
# resumed 8 times, each clip -31 to -68bp against a +10 target, as UMA fell 15%.
EXIT_MAX_BAD_CLIPS = int(_f("EXIT_MAX_BAD_CLIPS", 2))
# Fast market (advisory): HL's mid moving more than FAST_MARKET_BPS within FAST_MARKET_SECONDS while a maker
# entry/exit is working sends an alert; /yes within FAST_CONFIRM_SECONDS pulls the order and holds the run
# until HL calms (half the threshold over the window) or FAST_HOLD_MAX_SECONDS. No /yes: it carries on.
FAST_MARKET_BPS = _f("FAST_MARKET_BPS", 30)
FAST_MARKET_SECONDS = _f("FAST_MARKET_SECONDS", 60)
FAST_CONFIRM_SECONDS = _f("FAST_CONFIRM_SECONDS", 30)
FAST_HOLD_MAX_SECONDS = _f("FAST_HOLD_MAX_SECONDS", 600)
FAST_PROMPT_COOLDOWN_SECONDS = _f("FAST_PROMPT_COOLDOWN_SECONDS", 600)
# Loop interval while an entry (or passive exit) order rests: spot fills and edge collapses fast. HL order state comes from
# the websocket (REST cross-check at most every 20s); Aster queries are weight 1.
ENTRY_RESTING_POLL_SECONDS = _f("ENTRY_RESTING_POLL_SECONDS", 0.25)
GUARD_INTERVAL_SECONDS = _f("GUARD_INTERVAL_SECONDS", 30)
FLAT_CONFIRM_SECONDS = _f("FLAT_CONFIRM_SECONDS", 90)        # both legs flat this long -> closed outside the bot
LIQ_WARN_PCT = _f("LIQ_WARN_PCT", 15)                      # alert when mark is within this % of liquidation
LIQ_DANGER_PCT = _f("LIQ_DANGER_PCT", 8)
STOP_BEFORE_LIQ_PCT = _f("STOP_BEFORE_LIQ_PCT", 5)         # protective stop this % short of the liq price
# The guard re-arms a leg's stop when its size changes or the trigger it should have moves more than this
# (margin top-up, add/reduce), and every STOP_VERIFY_SECONDS checks the stop order still exists on the venue
# (cancelled by hand, expired, rejected) and re-places it if not.
STOP_REARM_TOLERANCE_PCT = _f("STOP_REARM_TOLERANCE_PCT", 0.25)
STOP_VERIFY_SECONDS = _f("STOP_VERIFY_SECONDS", 300)
EXIT_ALERT_MIN_HISTORY_H = _f("EXIT_ALERT_MIN_HISTORY_H", 12)
# the exit-opportunity alert also needs the basis gain from closing (entry + exit edge - exit fees)
# to be worth at least this many days of the funding the position currently earns
EXIT_ALERT_FUNDING_DAYS = _f("EXIT_ALERT_FUNDING_DAYS", 2.5)
# The exit opportunity must hold on every guard pass for this long before it alerts (and before /auto acts
# on it), so a one-pass flicker in the book can't. Checked every GUARD_INTERVAL_SECONDS.
EXIT_ALERT_SUSTAIN_SECONDS = _f("EXIT_ALERT_SUSTAIN_SECONDS", 120)

# ── Funding-arb screener ──
FUNDING_SCAN_SECONDS = float(os.environ.get("FUNDING_SCAN_SECONDS", "60"))
# Stream HL's order book (websocket: no request weight) for open positions plus the best this-many pairs on
# the board, so the HL-maker basis history is priced at HL's actual best bid/ask. Capped in total: a coin
# once subscribed stays subscribed until restart.
HL_TOUCH_WATCH_TOP = int(os.environ.get("HL_TOUCH_WATCH_TOP", "30"))
HL_TOUCH_WATCH_MAX = int(os.environ.get("HL_TOUCH_WATCH_MAX", "120"))
FUNDING_HISTORY_REFRESH_SECONDS = float(os.environ.get("FUNDING_HISTORY_REFRESH_SECONDS", "3600"))
FUNDING_PAIRS_REFRESH_SECONDS = float(os.environ.get("FUNDING_PAIRS_REFRESH_SECONDS", "21600"))
# History (24h / 3d / 7d gaps) is fetched only for pairs with at least this 24h volume on BOTH venues.
FUNDING_HISTORY_MIN_VOLUME_USD = float(os.environ.get("FUNDING_HISTORY_MIN_VOLUME_USD", "10000"))
# Net edge is the conservative gap (smallest of now / 24h / 3d, only if all three agree) held this long,
# less the round trip. Backtest 8 Dec 2026 (51 liquid pairs, 30d): holding while the gap lasts made
# -6..+10%/yr on capital at 15-25bp round trips, carried by a handful of names (ASTER, SOPH, XMR, WLFI).
FUNDING_HOLD_HOURS = float(os.environ.get("FUNDING_HOLD_HOURS", "168"))
# /screen's score: bp from entering NOW and holding this long — the basis you lock in at entry plus the
# pair's typical good exit (24h p90 of its exit edge), less round-trip fees, plus the funding carry over
# the hold. The basis is a one-off, funding a stream: they only compare over a stated horizon.
# /screen scores the HL-maker entry edge HELD over this long (the worst of the scans in the window), not one
# scan's flicker: a level has to last before it ranks a pair.
# Warn in /screen, /pair, alerts and /enter when Aster's next funding settlement is this close: Aster
# settles a whole 4h/8h interval at once (to whoever holds at that moment) while HL pays hourly, so
# entering just before a settlement that CHARGES you front-loads hours of carry; one that PAYS you is
# collected for minutes of holding.
ASTER_FUNDING_SOON_MINUTES = _f("ASTER_FUNDING_SOON_MINUTES", 60)
# /enter ... at=window: start this long before Aster's next settlement (after HL's last hourly payment before
# it), to be in for a settlement that PAYS the position without paying HL's hours beforehand. The entry's
# timeout is capped at the settlement: what isn't filled by then isn't worth having for this window.
ENTRY_WINDOW_MINUTES = _f("ENTRY_WINDOW_MINUTES", 60)
# Funding-flip exit timing for held positions (trader guard, funding_arb.exit_timing): a heads-up this long
# before the exit window, and the "exit now" alert up to this long after an Aster settlement that paid you.
FUNDING_TIMING_HEADSUP_MINUTES = _f("FUNDING_TIMING_HEADSUP_MINUTES", 60)
FUNDING_TIMING_AFTER_MINUTES = _f("FUNDING_TIMING_AFTER_MINUTES", 20)
# ...only when the next interval nets at least this much against the position (bp): a fraction of a bp isn't
# worth paying an exit's spread for.
FUNDING_TIMING_MIN_BPS = _f("FUNDING_TIMING_MIN_BPS", 5)
# /screen dislocation flag: a pair whose HELD entry edge (either direction) is DISLOCATION_OVER_P90_BPS over
# its 24h p90 while HL has moved DISLOCATION_MOVE_BPS within DISLOCATION_MOVE_MINUTES in the direction that
# makes Aster the laggard (falling -> short Aster rich; rising -> long Aster cheap). UMA #12: +44bp in a 15%
# fall. A basis trade of hours: exit once the move stops (/exit ID passive lock=N).
DISLOCATION_OVER_P90_BPS = _f("DISLOCATION_OVER_P90_BPS", 15)
DISLOCATION_MOVE_BPS = _f("DISLOCATION_MOVE_BPS", 150)
DISLOCATION_MOVE_MINUTES = _f("DISLOCATION_MOVE_MINUTES", 30)
# Dislocation ALERT (/alert disloc on|off|N): a flagged pair that is also worth it — held entry edge + the 24h
# median exit edge − round-trip maker fees ≥ N bp (default below) — and that Aster trades ≥
# FUNDING_ALERT_MIN_ASTER_VOL a day. Once per pair until the dislocation clears.
DISLOCATION_ALERT_MIN_BPS = _f("DISLOCATION_ALERT_MIN_BPS", 20)
# A dislocation trade is held for hours: an Aster settlement within this long counts in its expected profit
# (CFX: +27bp of basis, but a -60bp settlement 23 minutes out — a -33bp trade).
DISLOCATION_HOLD_HOURS = _f("DISLOCATION_HOLD_HOURS", 4)
SCREEN_EDGE_HOLD_SECONDS = _f("SCREEN_EDGE_HOLD_SECONDS", 120)
# Score alerts (/alert score N): a pair's /screen score at/above N for SCORE_ALERT_SUSTAIN_SECONDS alerts
# once; it re-arms after SCORE_ALERT_REARM_MINUTES below. /scores replays the recorded scores.
SCORE_ALERT_SUSTAIN_SECONDS = _f("SCORE_ALERT_SUSTAIN_SECONDS", 120)
SCORE_ALERT_REARM_MINUTES = _f("SCORE_ALERT_REARM_MINUTES", 60)
SCORE_ALERT_AUTO_PER_DAY = _f("SCORE_ALERT_AUTO_PER_DAY", 3)          # /alert score auto: about this many a day
SCORE_HISTORY_DAYS = _f("SCORE_HISTORY_DAYS", 14)
SCREEN_SCORE_HOLD_HOURS = float(os.environ.get("SCREEN_SCORE_HOLD_HOURS", "24"))
FUNDING_ALERT_MIN_APR = float(os.environ.get("FUNDING_ALERT_MIN_APR", "0.25"))
FUNDING_ALERT_MIN_VOLUME_USD = float(os.environ.get("FUNDING_ALERT_MIN_VOLUME_USD", "500000"))
# 30-day gap stability (funding_arb.stability, from the engine's funding history): alerts need the gap to have
# held its side (efficiency = |net| / gross ≥ this) and Aster to trade at least FUNDING_ALERT_MIN_ASTER_VOL
# a day. The funding study (2026-12, 232 pairs): the big gaps sit on names Aster barely trades, or flip.
FUNDING_ALERT_MIN_EFF = float(os.environ.get("FUNDING_ALERT_MIN_EFF", "0.5"))
FUNDING_ALERT_MIN_ASTER_VOL = float(os.environ.get("FUNDING_ALERT_MIN_ASTER_VOL", "100000"))
STABILITY_DAYS = float(os.environ.get("STABILITY_DAYS", "30"))
FUNDING_ALERT_SUSTAIN_SECONDS = float(os.environ.get("FUNDING_ALERT_SUSTAIN_SECONDS", "900"))
# Venues this far apart in price usually mean a stale oracle / different contract: never alert.
FUNDING_MAX_PRICE_GAP_BPS = float(os.environ.get("FUNDING_MAX_PRICE_GAP_BPS", "200"))
FUNDING_ALERTS = os.environ.get("FUNDING_ALERTS", "1").strip().lower() not in ("0", "false", "no", "off", "")

# ── Scam-candidate screen (scam_screen.py; advisory, never trades) ──
# Scores every Aster coin perp on the insider-squeeze warning signs and alerts
# on Telegram when a name first reaches SCAM_ALERT_SCORE, or its funding falls
# to SCAM_NEG_FUNDING_APR (crowded shorts). Set SCAM_SCREEN=0 to switch off.
SCAM_SCREEN = os.environ.get("SCAM_SCREEN", "1").strip().lower() not in (
    "0", "false", "no", "off", ""
)
# Telegram alerts from the screen. Off by default (Dec 2026: not trading these coins); the sweep, the
# /scam board and the scam_log CSV (read by hyperdata's wake watch) keep running either way.
SCAM_ALERTS = os.environ.get("SCAM_ALERTS", "0").strip().lower() in ("1", "true", "yes", "on")
SCAM_SCREEN_INTERVAL_SECONDS = float(os.environ.get("SCAM_SCREEN_INTERVAL_SECONDS", "3600"))
# Market caps (CoinGecko) and daily candles: slow-moving, and CoinGecko's free
# tier rate-limits hard (~10 calls/min). Optional demo key: COINGECKO_API_KEY.
SCAM_SLOW_REFRESH_SECONDS = float(os.environ.get("SCAM_SLOW_REFRESH_SECONDS", "21600"))
COINGECKO_API_KEY = os.environ.get("COINGECKO_API_KEY", "")
SCAM_COINGECKO_PAGES = int(os.environ.get("SCAM_COINGECKO_PAGES", "8"))   # x250 = top 2000
SCAM_COINGECKO_PAGE_PAUSE_SECONDS = float(os.environ.get("SCAM_COINGECKO_PAGE_PAUSE_SECONDS", "8"))
# Alert at this score (max 15). On 2026-10-24 the live universe scored: 14 of
# 569 coin perps at >=5, 134 at >=4. Raised to 9 (operator: alert only on
# scores above 8) — the full list stays on /scam.
SCAM_ALERT_SCORE = int(os.environ.get("SCAM_ALERT_SCORE", "9"))
# Funding at or below this (annualised, 1.0 = 100%) marks crowded shorts that
# can squeeze (MYX ran -2%/4h before its squeeze). -2.0 = about -18bps per 8h;
# 11 names were there on 2026-10-24. It ALERTS only alongside a score at or
# above SCAM_ALERT_SCORE — or for a coin you hold, where a squeeze hits your
# own short.
SCAM_NEG_FUNDING_APR = float(os.environ.get("SCAM_NEG_FUNDING_APR", "-2.0"))
SCAM_ALERT_REARM_HOURS = float(os.environ.get("SCAM_ALERT_REARM_HOURS", "24"))
# Each sweep also appends output/scam_log_YYYYMMDD.csv: open interest, funding,
# volumes and order-book shape (USD within +-2/5/10% of mid on Aster and MEXC)
# for every coin perp — history neither venue serves later, logged so whether
# OI build-up or a thin ask side leads a spike can be tested in a few weeks.
SCAM_LOG_DEPTH = os.environ.get("SCAM_LOG_DEPTH", "1").strip().lower() not in (
    "0", "false", "no", "off", ""
)
SCAM_DEPTH_LEVELS = int(os.environ.get("SCAM_DEPTH_LEVELS", "100"))
SCAM_FETCH_CONCURRENCY = int(os.environ.get("SCAM_FETCH_CONCURRENCY", "3"))
SCAM_ALERT_MAX_LINES = int(os.environ.get("SCAM_ALERT_MAX_LINES", "20"))
# Thresholds (HackerNoon screening heuristics; float + recent-pump added here).
SCAM_OI_MCAP_WARN, SCAM_OI_MCAP_DANGER = 0.5, 1.0
SCAM_PERP_SPOT_WARN, SCAM_PERP_SPOT_DANGER = 15.0, 40.0
SCAM_FUNDING_APR_WARN, SCAM_FUNDING_APR_DANGER = 1.0, 3.0      # negative side
# Positive funding (longs paying) scores heavier: on the replay a 24h average
# above +10bp/8h (~+110%/yr) preceded a +50% week 4.7x as often as normal
# funding, against 2.8x for crowded shorts below -20bp/8h.
SCAM_FUNDING_POS_WARN, SCAM_FUNDING_POS_DANGER = 1.0, 3.0
# 'Already ran': price >= 3x its 45-day low and >= 30% below its 45-day high.
SCAM_RAN_OFF_LOW, SCAM_RAN_BELOW_HIGH = 3.0, 0.30
SCAM_AGE_WARN_DAYS, SCAM_AGE_DANGER_DAYS = 180.0, 60.0
SCAM_MCAP_WARN_USD, SCAM_MCAP_DANGER_USD = 100e6, 30e6
SCAM_FLOAT_WARN = 0.20
SCAM_PUMP_DAY_GAIN = 0.50


def paper_mode() -> bool:
    """Read paper/live flag. data/mode.env wins over the environment."""
    if MODE_FILE.exists():
        for line in MODE_FILE.read_text().splitlines():
            if line.startswith("TRADING_MODE="):
                return line.split("=", 1)[1].strip().lower() != "live"
    return os.environ.get("TRADING_MODE", "paper").lower() != "live"


def set_mode(live: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MODE_FILE.write_text(f"TRADING_MODE={'live' if live else 'paper'}\n")
