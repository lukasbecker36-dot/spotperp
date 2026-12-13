"""Perp-perp funding arbitrage between Aster and Hyperliquid: the pure part.

The trade: on a coin listed on both venues, short the perp where longs pay more funding and long it where
they pay less. Prices cancel (both legs track the same underlying); what's left is the funding gap, less
fees and spreads on four fills (entry + exit on both venues) and the drift between the two venues' prices.

Conventions (both venues): a positive funding rate means longs pay shorts.
  HL      pays every hour; the ctx `funding` is the current hour's predicted rate.
  Aster   pays every 1/4/8h (per symbol); `lastFundingRate` is the predicted rate for the next print.
Everything here is converted to a rate PER HOUR, so `gap = aster/h - hl/h`:
  gap > 0  -> Aster longs pay more: SHORT Aster, LONG HL earns `gap` per hour per $1 a side
  gap < 0  -> LONG Aster, SHORT HL earns `-gap`

This module never trades and does no I/O: live_monitor.py feeds it venue data and sends what it returns.
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field

import basis
import config

HOURS_PER_YEAR = 8760.0
# Aster names a few stocks differently from HL's xyz dex.
HL_TO_ASTER_BASE = {"SMSN": "SAMSUNG", "SKHX": "SKHYNIX", "BB": "BBX"}


@dataclass(frozen=True)
class Pair:
    key: str              # display name: "BTC", "kPEPE", "xyz:TSLA"
    hl_coin: str          # HL coin as the API names it ("BTC", "kPEPE", "xyz:TSLA")
    aster_symbol: str     # "BTCUSDT", "1000PEPEUSDT", "TSLAUSDT"
    kind: str             # "coin" | "stock"
    scale: float = 1.0    # Aster price / HL price (1000 for 1000PEPE vs kPEPE: both are 1000 coins, so 1.0)


def match_pairs(aster_symbols: dict[str, dict], hl_universe: dict[str, list[str]]) -> list[Pair]:
    """Coins/stocks listed on both venues.

    aster_symbols: {symbol: {"base": str, "stock": bool}} for TRADING USDT perps.
    hl_universe:   {dex: [coin names as HL returns them]} ("" = the main crypto dex).
    Crypto perps on HL's main dex pair with Aster coin perps; HIP-3 (e.g. xyz) stocks/ETFs pair with Aster
    stock/ETF perps only (Aster's BBUSDT is a coin, BlackBerry is BBXUSDT)."""
    out: list[Pair] = []
    seen: set[str] = set()
    for dex, coins in hl_universe.items():
        for name in coins:
            base = name.split(":")[-1]
            stock = bool(dex)
            cands = [(HL_TO_ASTER_BASE.get(base, base) if stock else base) + "USDT"]
            if not stock and base.startswith("k") and base[1:].isupper():
                cands.append("1000" + base[1:] + "USDT")      # HL kPEPE = 1000 PEPE = Aster 1000PEPEUSDT
            for sym in cands:
                info = aster_symbols.get(sym)
                if info is None or info["stock"] != stock or sym in seen:
                    continue
                seen.add(sym)
                out.append(Pair(key=name, hl_coin=name, aster_symbol=sym, kind="stock" if stock else "coin"))
                break
    return out


def window_rate(prints: list[tuple[int, float]], now_ms: int, hours: float, interval_h: float = 1.0) -> float | None:
    """Mean funding per hour over the last `hours`, from settled prints [(time_ms, rate per print)].
    A print at time t pays for the `interval_h` hours before t. None if the window isn't covered."""
    start = now_ms - hours * 3_600_000
    inside = [r for t, r in prints if start < t <= now_ms]
    if not prints or min(t for t, _ in prints) > start + interval_h * 3_600_000:
        return None                                   # history doesn't reach back far enough
    return sum(inside) / hours


@dataclass
class Row:
    key: str
    aster_symbol: str
    kind: str
    aster_now_h: float          # predicted, per hour
    hl_now_h: float
    gap_now_h: float            # aster - hl, per hour
    gap_24h_h: float | None
    gap_3d_h: float | None
    gap_7d_h: float | None
    direction: int              # +1 short Aster / long HL, -1 long Aster / short HL, 0 = no consistent gap
    est_gap_h: float            # conservative per-hour gap expected over the hold (0 if signs disagree)
    cost_bps: float             # round trip: taker fees on 4 fills + both spreads
    net_hold_bps: float         # est gap over HOLD hours, minus costs
    net_apr: float              # that, annualised
    price_gap_bps: float        # Aster mid vs HL mid
    aster_spread_bps: float
    hl_spread_bps: float
    aster_vol: float
    hl_vol: float
    aster_interval_h: float
    next_aster_ms: int
    alertable: bool = False
    why_not: str = ""
    # per-venue realised funding per hour (24h / 3d / 7d) and the prices the basis is measured on
    aster_24h_h: float | None = None
    aster_3d_h: float | None = None
    aster_7d_h: float | None = None
    hl_24h_h: float | None = None
    hl_3d_h: float | None = None
    hl_7d_h: float | None = None
    aster_bid: float = 0.0
    aster_ask: float = 0.0
    hl_bid: float = 0.0           # HL impact prices: what a taker order of HL's impact size fills at
    hl_ask: float = 0.0
    hl_mid: float = 0.0           # HL touch mid: where an HL maker order rests (conservatively)
    hl_oi_capped: bool = False    # HL open interest at its cap: HL refuses new positions, so untradeable
    hl_tbid: float = 0.0          # HL's ACTUAL best bid/ask, where streamed (open positions + top of the
    hl_task: float = 0.0          # board); 0 otherwise — an HL maker order rests here, not at the mid
    # HL-maker edges held over SCREEN_EDGE_HOLD_SECONDS (EdgeHold): "enter1"/"enter-1"/"exit1"/"exit-1" by
    # direction, the worst of the scans in the window; "secs" = how far back the scans go.
    held: dict = field(default_factory=dict)
    # 30-day gap stability (stability()): efficiency |net|/gross, share of days on the side it favours, that
    # side, its mean per hour, and the days of history it rests on. None until the history is there.
    stab_eff: float | None = None
    stab_days_right: float | None = None
    stab_dir: int = 0
    stab_mean_h: float | None = None
    stab_days: float = 0.0
    carry_mode: str = "fast"                # which rule set direction/est: fast = now/24h/3d, slow = 3d/7d

    def to_dict(self) -> dict:
        return asdict(self)


def direction_label(direction: int) -> str:
    return {1: "short Aster / long HL", -1: "long Aster / short HL"}.get(direction, "no consistent gap")


def short_dir(direction: int) -> str:
    return {1: "S.Ast L.HL", -1: "L.Ast S.HL"}.get(direction, "-")


def taker_fee_hl(kind: str) -> float:
    return config.HL_TAKER_FEE_STOCK if kind == "stock" else config.HL_TAKER_FEE


def maker_fee_hl(kind: str) -> float:
    return config.HL_MAKER_FEE_STOCK if kind == "stock" else config.HL_MAKER_FEE


def _dur(hours: float) -> str:
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.1f}d"


def time_to_profit(basis_in_out_bps: float, fees_bps: float, gap_h: float, direction: int) -> str:
    """Hours of funding needed to pay back fees plus any basis lost on the round trip (gap held constant)."""
    need = fees_bps - basis_in_out_bps
    earn = gap_h * direction * 1e4                    # bp per hour in the trade's favour
    if need <= 0:
        return "now"
    if earn <= 0:
        return "never"
    return _dur(need / earn)


def taker_fee_aster(kind: str) -> float:
    return config.ASTER_TAKER_FEE_STOCK if kind == "stock" else config.ASTER_TAKER_FEE


def stability(aster_hist: list | None, hl_hist: list | None, interval_h: float, now_ms: int,
              days: float | None = None) -> dict | None:
    """How steadily the gap held one side over `days`: an hourly gap series (each Aster settlement spread over
    the hours it covers, HL's hourly prints), then eff = |net| / gross (1 = never against you, 0 = noise) and
    the share of UTC days whose mean gap is on the net side. None with under 5 days of overlap."""
    days = config.STABILITY_DAYS if days is None else days
    if not aster_hist or not hl_hist:
        return None
    H = 3_600_000
    end = now_ms - now_ms % H
    start = end - int(days * 24) * H
    n = (end - start) // H
    a, h = [None] * n, [None] * n
    pts = sorted(aster_hist)
    for k, (t, r) in enumerate(pts):
        iv = interval_h if k == 0 else max(1.0, min(8.0, round((t - pts[k - 1][0]) / H)))
        for j in range(int(iv)):
            i = (t - (j + 1) * H - start) // H
            if 0 <= i < n:
                a[i] = r / iv
    for t, r in hl_hist:
        i = (t - H - start) // H
        if 0 <= i < n:
            h[i] = r
    g = [x - y if x is not None and y is not None else None for x, y in zip(a, h)]
    v = [x for x in g if x is not None]
    if len(v) < 24 * 5:
        return None
    net = sum(v)
    d = 1 if net >= 0 else -1
    gross = sum(abs(x) for x in v)
    dm = []
    for i in range(0, n - 23, 24):
        xs = [x for x in g[i:i + 24] if x is not None]
        if len(xs) >= 12:
            dm.append(sum(xs) / len(xs))
    return {"eff": abs(net) / gross if gross else 0.0, "dir": d, "mean_h": net / len(v),
            "days_right": sum(1 for x in dm if x * d > 0) / len(dm) if dm else 0.0, "days": len(v) / 24}


def estimate_slow(g3d: float | None, g7d: float | None) -> tuple[int, float]:
    """Slow carry mode: a direction only when the 3-day and 7-day gaps agree, at the smaller of the two —
    the daily flips the fast rule chases cost more in round trips than they earn (funding study 2026-12)."""
    if g3d is None or g7d is None or g3d == 0 or (g3d > 0) != (g7d > 0):
        return 0, 0.0
    sign = 1 if g3d > 0 else -1
    return sign, sign * min(abs(g3d), abs(g7d))


def estimate(now_h: float, g24: float | None, g3d: float | None) -> tuple[int, float]:
    """(direction, conservative per-hour gap): the predicted gap counts only if the last 24h and 3 days
    paid the same way, and then only the smallest of the three in size."""
    vals = [v for v in (now_h, g24, g3d) if v is not None]
    if len(vals) < 3 or now_h == 0:
        return 0, 0.0
    sign = 1 if now_h > 0 else -1
    if any((v > 0) != (sign > 0) or v == 0 for v in vals):
        return 0, 0.0
    return sign, sign * min(abs(v) for v in vals)


def build_row(pair: Pair, *, aster_rate: float, aster_interval_h: float, next_aster_ms: int, hl_rate_h: float,
              aster_bid: float, aster_ask: float, hl_bid: float, hl_ask: float, aster_vol: float, hl_vol: float,
              aster_hist: list[tuple[int, float]] | None, hl_hist: list[tuple[int, float]] | None,
              now_ms: int, hl_mid: float | None = None, carry_mode: str = "fast", stab: dict | None = None) -> Row:
    a_h = aster_rate / aster_interval_h
    gap_now = a_h - hl_rate_h

    def venue(hist, hours: float, interval: float) -> float | None:
        return window_rate(hist, now_ms, hours, interval) if hist else None

    aw = {h: venue(aster_hist, h, aster_interval_h) for h in (24, 72, 168)}
    hw = {h: venue(hl_hist, h, 1.0) for h in (24, 72, 168)}

    def gap(hours: float) -> float | None:
        a, h = aw[hours], hw[hours]
        return None if a is None or h is None else a - h

    g24, g3d, g7d = gap(24), gap(72), gap(168)
    direction, est = estimate_slow(g3d, g7d) if carry_mode == "slow" else estimate(gap_now, g24, g3d)
    a_mid = (aster_bid + aster_ask) / 2 if aster_bid > 0 and aster_ask > 0 else 0.0
    h_mid = (hl_bid + hl_ask) / 2 if hl_bid > 0 and hl_ask > 0 else 0.0
    a_spread = (aster_ask - aster_bid) / a_mid * 1e4 if a_mid else math.inf
    h_spread = (hl_ask - hl_bid) / h_mid * 1e4 if h_mid else math.inf
    cost = 2 * (taker_fee_aster(pair.kind) + taker_fee_hl(pair.kind)) * 1e4 + a_spread + h_spread
    net = abs(est) * config.FUNDING_HOLD_HOURS * 1e4 - cost
    row = Row(key=pair.key, aster_symbol=pair.aster_symbol, kind=pair.kind, aster_now_h=a_h, hl_now_h=hl_rate_h,
              gap_now_h=gap_now, gap_24h_h=g24, gap_3d_h=g3d, gap_7d_h=g7d, direction=direction, est_gap_h=est,
              cost_bps=cost, net_hold_bps=net,
              net_apr=net / 1e4 / config.FUNDING_HOLD_HOURS * HOURS_PER_YEAR if math.isfinite(net) else -math.inf,
              price_gap_bps=(a_mid / h_mid - 1) * 1e4 if a_mid and h_mid else 0.0,
              aster_spread_bps=a_spread, hl_spread_bps=h_spread, aster_vol=aster_vol, hl_vol=hl_vol,
              aster_interval_h=aster_interval_h, next_aster_ms=next_aster_ms,
              aster_24h_h=aw[24], aster_3d_h=aw[72], aster_7d_h=aw[168],
              hl_24h_h=hw[24], hl_3d_h=hw[72], hl_7d_h=hw[168],
              aster_bid=aster_bid, aster_ask=aster_ask, hl_bid=hl_bid, hl_ask=hl_ask,
              hl_mid=hl_mid if hl_mid else h_mid)
    row.carry_mode = carry_mode
    if stab:
        row.stab_eff, row.stab_days_right, row.stab_dir = stab["eff"], stab["days_right"], stab["dir"]
        row.stab_mean_h, row.stab_days = stab["mean_h"], stab["days"]
    row.why_not = why_not(row)
    row.alertable = not row.why_not
    return row


def why_not(r: Row, min_apr: float | None = None, min_vol: float | None = None) -> str:
    """'' if the row clears the alert bar, else the first reason it doesn't."""
    min_apr = config.FUNDING_ALERT_MIN_APR if min_apr is None else min_apr
    min_vol = config.FUNDING_ALERT_MIN_VOLUME_USD if min_vol is None else min_vol
    if r.hl_oi_capped:
        return "HL open interest at cap"
    if r.gap_24h_h is None or r.gap_3d_h is None:
        return "no funding history yet"
    if r.direction == 0:
        return "gap 3d / 7d disagree" if r.carry_mode == "slow" else "gap now / 24h / 3d disagree"
    if min(r.aster_vol, r.hl_vol) < min_vol:
        return f"volume < ${min_vol / 1e3:.0f}k on one venue"
    if r.aster_vol < config.FUNDING_ALERT_MIN_ASTER_VOL:
        return f"Aster volume < ${config.FUNDING_ALERT_MIN_ASTER_VOL / 1e3:.0f}k"
    if r.stab_eff is not None and r.stab_eff < config.FUNDING_ALERT_MIN_EFF:
        return f"unsteady {r.stab_days:.0f}d gap (eff {r.stab_eff:.2f})"
    if r.stab_eff is not None and r.stab_dir != r.direction:
        return f"against its {r.stab_days:.0f}d side"
    if abs(r.price_gap_bps) > config.FUNDING_MAX_PRICE_GAP_BPS:
        return f"venues {r.price_gap_bps:+.0f}bp apart"
    if r.net_apr < min_apr:
        return f"net {r.net_apr:+.0%}/yr < {min_apr:.0%}"
    return ""


# ── settings (/alert in the control bot writes them; the engine re-reads every scan) ──

def load_settings() -> dict:
    import json
    d = {"alerts": config.FUNDING_ALERTS, "min_apr": config.FUNDING_ALERT_MIN_APR,
         "min_vol": config.FUNDING_ALERT_MIN_VOLUME_USD}
    try:
        d.update(json.loads(config.FUNDING_SETTINGS_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        pass
    return d


def save_settings(**changes) -> dict:
    import json
    d = load_settings()
    d.update(changes)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.FUNDING_SETTINGS_FILE.write_text(json.dumps(d))
    return d


# ── alerts ──

@dataclass
class AlertState:
    """Per pair: when it first cleared the bar this episode, and whether that was alerted."""
    since_ms: dict[str, int] = field(default_factory=dict)
    alerted: dict[str, dict] = field(default_factory=dict)     # key -> {"dir", "ms", "apr"}

    @classmethod
    def load(cls, d: dict | None) -> "AlertState":
        d = d or {}
        return cls(since_ms={k: int(v) for k, v in (d.get("since_ms") or {}).items()},
                   alerted=dict(d.get("alerted") or {}))

    def dump(self) -> dict:
        return {"since_ms": self.since_ms, "alerted": self.alerted}


def plan_alerts(rows: list[Row], state: AlertState, now_ms: int, *, min_apr: float, min_vol: float,
                sustain_s: float | None = None) -> list[str]:
    """Messages to send this pass (and update `state`):
    - NEW: a pair has cleared the bar (net APR, volume, consistent direction) for `sustain_s` in a row;
      alerted once per episode.
    - FADED: an alerted pair has dropped below half the bar, or its direction flipped -> one closing note,
      and the pair re-arms."""
    sustain_s = config.FUNDING_ALERT_SUSTAIN_SECONDS if sustain_s is None else sustain_s
    msgs: list[str] = []
    for r in rows:
        ok = not why_not(r, min_apr, min_vol)
        prev = state.alerted.get(r.key)
        if ok:
            state.since_ms.setdefault(r.key, now_ms)
        else:
            state.since_ms.pop(r.key, None)
        if prev is not None:
            flipped = r.direction != 0 and r.direction != prev["dir"]
            if flipped or (r.net_apr < min_apr / 2 and not ok) or r.gap_3d_h is None:
                msgs.append(format_faded(r, prev, now_ms))
                del state.alerted[r.key]
            continue
        if ok and now_ms - state.since_ms[r.key] >= sustain_s * 1000:
            state.alerted[r.key] = {"dir": r.direction, "ms": now_ms, "apr": r.net_apr}
            msgs.append(format_alert(r))
    live = {r.key for r in rows}
    for k in list(state.since_ms):
        if k not in live:
            del state.since_ms[k]
    return msgs


# ── formatting ──

def apr(rate_h: float | None) -> str:
    return "  -  " if rate_h is None else f"{rate_h * HOURS_PER_YEAR:+.0%}"


def _ago(ms: int, now_ms: int) -> str:
    h = (now_ms - ms) / 3_600_000
    return f"{h:.0f}h" if h >= 1 else f"{h * 60:.0f}m"


def aster_settlement(r, direction: int, now_ms: int | None = None) -> dict | None:
    """Aster's next funding settlement for a position in `direction`: minutes to it, the bp it pays (+) or
    charges (-) you — the whole interval at once, at today's predicted rate — and how many hours of HL's
    hourly funding (in your favour) that equals. None without a next time."""
    g = r.get if isinstance(r, dict) else (lambda k, d=None: getattr(r, k, d))
    nxt = g("next_aster_ms") or 0
    if not nxt or not direction:
        return None
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    interval = g("aster_interval_h") or 8.0
    bp = g("aster_now_h") * interval * direction * 1e4        # short Aster (+1) is paid a positive rate
    hl_h = -g("hl_now_h") * direction * 1e4                  # long HL (+1) is paid a negative rate, per hour
    return {"mins": max(0.0, (nxt - now_ms) / 60_000), "at": time.strftime("%H:%M UTC", time.gmtime(nxt / 1000)),
            "bp": bp, "interval": interval, "hl_h": hl_h,
            "soon": (nxt - now_ms) / 60_000 <= config.ASTER_FUNDING_SOON_MINUTES}


def settlement_line(s: dict | None, always: bool = False) -> str:
    """One clear line about the next Aster settlement: a warning when it's near and charges you, a nudge
    when it's near and pays you; with always=True also when it isn't near."""
    if not s or (not s["soon"] and not always):
        return ""
    when = f"in {s['mins']:.0f}m ({s['at']})" if s["mins"] < 120 else f"at {s['at']} (in {s['mins'] / 60:.1f}h)"
    hrs = (f" — {abs(s['bp']) / s['hl_h']:.1f}h of HL's hourly funding to earn back" if s["bp"] < 0 and s["hl_h"] > 0
           else " — HL's hourly funding is against you too" if s["bp"] < 0 else "")
    if s["bp"] < 0:
        head = "⚠️ ASTER FUNDING CHARGES YOU" if s["soon"] else "next Aster settlement charges you"
        tail = ": wait until just after it to enter" if s["soon"] else ""
        return f"{head} {s['bp']:.1f}bp ({s['interval']:g}h worth, at today's rate) {when}{hrs}{tail}"
    head = "💰 ASTER FUNDING PAYS YOU" if s["soon"] else "next Aster settlement pays you"
    tail = ": entering before it collects it (/enter ... at=window)" if s["soon"] else ""
    return f"{head} +{s['bp']:.1f}bp ({s['interval']:g}h worth, at today's rate) {when}{tail}"


def exit_timing(row, direction: int, now_ms: int | None = None) -> dict | None:
    """When funding has turned against a HELD position, the best moment to get out, given that Aster settles
    a whole interval at once and HL pays every hour (to whoever holds on the hour):

      A  Aster CHARGES you at its next settlement, HL PAYS you hourly, and the next interval nets negative:
         keep collecting HL's hours, exit after HL's last payment before the settlement (the hour before it).
      B  Aster PAYS you at its next settlement, HL CHARGES you hourly, next interval nets negative: hold
         through the settlement to collect it, then exit right after (before HL's next hourly charge).
      C  both charge you: no reason to wait.

    Returns {"case", "phase", "key", "text"} for an alert now, or None. phase: "headsup" | "window" | "now"."""
    s = aster_settlement(row, direction, now_ms)
    if s is None:
        return None
    net = s["bp"] + s["interval"] * s["hl_h"]            # the next Aster interval's funding, at today's rates
    if net > -config.FUNDING_TIMING_MIN_BPS:             # too small to be worth an exit (ASTER #17: -0.5bp)
        return None
    mins, at, nxt = s["mins"], s["at"], (row.get("next_aster_ms") if isinstance(row, dict) else row.next_aster_ms)
    since = s["interval"] * 60 - mins                    # minutes since the last Aster settlement
    head = (f"Aster {s['bp']:+.1f}bp at {at} ({s['interval']:g}h worth), HL {s['hl_h']:+.1f}bp/h → the next "
            f"{s['interval']:g}h nets {net:+.1f}bp at today's rates")
    if s["bp"] < 0 and s["hl_h"] > 0 and net < 0:
        if mins <= 60:
            return {"case": "A", "phase": "window", "key": f"A-win-{nxt}",
                    "text": f"⏰ EXIT WINDOW OPEN until {at} ({mins:.0f}m): HL has paid its last hour before Aster "
                            f"settles. {head}. Exiting before {at} dodges the {s['bp']:.1f}bp charge."}
        if mins <= 60 + config.FUNDING_TIMING_HEADSUP_MINUTES:
            open_at = time.strftime("%H:%M UTC", time.gmtime((nxt - 3_600_000) / 1000))
            return {"case": "A", "phase": "headsup", "key": f"A-hu-{nxt}",
                    "text": f"⏳ funding has turned against you: {head}. Keep collecting HL's hourly funding; the "
                            f"exit window opens at {open_at} (after HL's last payment before Aster's {at} "
                            f"settlement) — get out between {open_at} and {at}."}
        return None
    if s["bp"] > 0 and s["hl_h"] < 0 and net < 0:
        if since <= config.FUNDING_TIMING_AFTER_MINUTES:
            return {"case": "B", "phase": "now", "key": f"B-now-{nxt}",
                    "text": f"⏰ EXIT NOW: Aster's settlement just paid you; HL charges you {s['hl_h']:.1f}bp every "
                            f"hour from here. {head}. Exiting before the next hour avoids HL's charges."}
        if mins <= config.FUNDING_TIMING_HEADSUP_MINUTES:
            return {"case": "B", "phase": "headsup", "key": f"B-hu-{nxt}",
                    "text": f"⏳ funding has turned against you: {head}. Hold through Aster's {at} settlement to "
                            f"collect +{s['bp']:.1f}bp, then exit right after it."}
        return None
    if s["bp"] <= 0 and s["hl_h"] <= 0 and (s["bp"] < 0 or s["hl_h"] < 0):
        return {"case": "C", "phase": "now", "key": f"C-{nxt}",
                "text": f"⏰ EXIT: both venues' funding is against you ({head}) — no reason to wait."}
    return None


def settlement_flag(s: dict | None) -> str:
    """Short /screen marker for a settlement within ASTER_FUNDING_SOON_MINUTES."""
    if not s or not s["soon"]:
        return ""
    return f"{'⚠' if s['bp'] < 0 else '💰'}Ast{s['bp']:+.0f}bp {s['mins']:.0f}m"


def format_alert(r: Row) -> str:
    nxt = time.strftime("%H:%M UTC", time.gmtime(r.next_aster_ms / 1000)) if r.next_aster_ms else "?"
    return (f"💸 funding arb: {r.key} ({r.aster_symbol}) — {direction_label(r.direction)}\n"
            f"gap now {apr(r.gap_now_h)}/yr (Aster {apr(r.aster_now_h)}, HL {apr(r.hl_now_h)}); "
            f"24h {apr(r.gap_24h_h)}, 3d {apr(r.gap_3d_h)}, 7d {apr(r.gap_7d_h)}\n"
            f"est. net {r.net_hold_bps / 100:+.2f}% over {config.FUNDING_HOLD_HOURS / 24:.0f}d after "
            f"{r.cost_bps / 100:.2f}% round-trip costs ({r.net_apr:+.0%}/yr)\n"
            f"Aster pays every {r.aster_interval_h:g}h, next {nxt} · prices: Aster {r.price_gap_bps:+.0f}bp vs HL · "
            f"spreads {r.aster_spread_bps:.0f}/{r.hl_spread_bps:.0f}bp\n"
            f"24h volume: Aster ${r.aster_vol / 1e6:.1f}M · HL ${r.hl_vol / 1e6:.1f}M · /pair {r.key}"
            + ("\n" + settlement_line(aster_settlement(r, r.direction)) if settlement_line(aster_settlement(r, r.direction)) else ""))


def format_faded(r: Row, prev: dict, now_ms: int) -> str:
    why = ("direction flipped" if r.direction not in (0, prev["dir"])
           else "history unavailable" if r.gap_3d_h is None
           else f"net now {r.net_apr:+.0%}/yr")
    return (f"↘️ funding arb {r.key}: gap faded ({why}) — alerted {_ago(prev['ms'], now_ms)} ago at "
            f"{prev['apr']:+.0%}/yr, {direction_label(prev['dir'])}. Gap now {apr(r.gap_now_h)}, 24h {apr(r.gap_24h_h)}, "
            f"3d {apr(r.gap_3d_h)}.")


class EdgeHold:
    """Per pair, the HL-maker entry/exit edges of recent scans; held() = the worst of each over the last
    `hold_s` — the level that has lasted that long, so one scan's flicker can't move /screen."""

    def __init__(self, hold_s: float | None = None):
        self.hold_s = config.SCREEN_EDGE_HOLD_SECONDS if hold_s is None else hold_s
        self.hist: dict[str, list[tuple[int, dict]]] = {}
        self.mids: dict[str, list[tuple[int, float]]] = {}   # HL mid per scan, for the dislocation move

    def update(self, rows: list, now_ms: int) -> None:
        keep_ms = (self.hold_s + 90) * 1000             # slack: the scan just before the window's start
        seen = set()
        for r in rows:
            q = basis.quad(r.aster_bid, r.aster_ask, r.hl_bid, r.hl_ask, r.hl_mid, r.hl_tbid, r.hl_task)
            if q is None:
                continue
            e = {f"{ph}{d}": basis.maker_now(q, d, ph)[0] for d in (1, -1) for ph in ("enter", "exit")}
            h = self.hist.setdefault(r.key, [])
            h.append((now_ms, e))
            h[:] = [x for x in h if now_ms - x[0] <= keep_ms]
            seen.add(r.key)
            # The window: scans within hold_s, plus the newest one at/before its start, so the level is
            # known to have held across the whole window (with a 60s scan: now, -60s, -120s).
            inside = [x for x in h if now_ms - x[0] < self.hold_s * 1000]
            before = [x for x in h if now_ms - x[0] >= self.hold_s * 1000]
            win = before[-1:] + inside
            held = {k: min(x[1][k] for x in win) for k in e}
            held["secs"] = (now_ms - win[0][0]) / 1000
            if r.hl_mid:                                  # HL's move over DISLOCATION_MOVE_MINUTES (signed bp)
                mw = config.DISLOCATION_MOVE_MINUTES * 60_000
                mh = self.mids.setdefault(r.key, [])
                mh.append((now_ms, r.hl_mid))
                mh[:] = [x for x in mh if now_ms - x[0] <= mw + 90_000]
                base = next((x for x in mh if now_ms - x[0] <= mw), mh[0])
                held["move_bps"] = (r.hl_mid / base[1] - 1) * 1e4
                held["move_secs"] = (now_ms - base[0]) / 1000
            r.held = held
        for k in list(self.hist):
            if k not in seen:
                del self.hist[k]
                self.mids.pop(k, None)


def dislocation(r: dict, bstats: dict | None) -> dict | None:
    """A lag setup: the HELD HL-maker entry edge in a direction is DISLOCATION_OVER_P90_BPS over its 24h p90
    while HL has moved DISLOCATION_MOVE_BPS the way that leaves Aster behind (down -> short Aster, which
    stays rich; up -> long Aster, which stays cheap). None if not (or no history / not held yet)."""
    held = r.get("held") or {}
    move = held.get("move_bps")
    if move is None or held.get("secs", 0) < config.SCREEN_EDGE_HOLD_SECONDS or abs(move) < config.DISLOCATION_MOVE_BPS:
        return None
    d = 1 if move < 0 else -1                            # Aster lags the move: short it in a fall, long in a rise
    entry = held.get(f"enter{d}")
    pc = basis.maker_pcts(bstats, d, "enter")[0]
    if entry is None or not pc or entry < pc[2] + config.DISLOCATION_OVER_P90_BPS:
        return None
    return {"direction": d, "entry": entry, "p50": pc[1], "p90": pc[2], "over": entry - pc[2], "move_bps": move,
            "minutes": held.get("move_secs", 0) / 60}


def dislocation_trade(r: dict, bstats: dict | None) -> dict | None:
    """A dislocation (dislocation()) priced as a trade: expected basis kept = held entry edge + the 24h median
    exit edge (where a normal exit lands once the lag closes) − maker fees both ways. None if not flagged."""
    x = dislocation(r, bstats)
    if not x:
        return None
    d = x["direction"]
    ex = basis.maker_pcts(bstats, d, "exit")[0]
    exit_p50 = ex[1] if ex else None
    fees = 2 * (taker_fee_aster(r.get("kind", "coin")) + maker_fee_hl(r.get("kind", "coin"))) * 1e4
    basis_bp = x["entry"] + exit_p50 - fees if exit_p50 is not None else None
    # Funding over the hold: an Aster settlement inside DISLOCATION_HOLD_HOURS is paid/charged whole.
    s = aster_settlement(r, d)
    funding = s["bp"] if s and s["mins"] <= config.DISLOCATION_HOLD_HOURS * 60 else 0.0
    expected = basis_bp + funding if basis_bp is not None else None
    return {**x, "exit_p50": exit_p50, "fees": fees, "basis": basis_bp, "funding": funding, "settle": s,
            "expected": expected}


def format_dislocation_alert(r: dict, t: dict) -> str:
    d = t["direction"]
    side = "short" if d > 0 else "long"
    floor = math.floor(t["entry"] - 10)
    s = t.get("settle") or aster_settlement(r, d)
    fund = ""
    if t.get("funding"):
        fund = (f"\nfunding: Aster's {s['at']} settlement {'pays' if t['funding'] > 0 else 'charges'} "
                f"{t['funding']:+.0f}bp ({s['interval']:g}h worth, in {s['mins']:.0f}m) inside the hold → "
                f"~{t['expected']:+.0f}bp all in")
    # The command /enter will actually accept: a charging settlement within its hold-off needs at=after/force.
    blocked = s and s["soon"] and s["bp"] < 0
    cmd = f"/enter {r['key']} 500 {floor} {side}" + (" force" if blocked else "")
    return (f"🌀 DISLOCATION {r['key']} — {direction_label(d)}: HL {t['move_bps'] / 100:+.1f}% in {t['minutes']:.0f}m, "
            f"Aster lagging.\n"
            f"entry (HL maker, held {config.SCREEN_EDGE_HOLD_SECONDS / 60:g}m) {t['entry']:+.0f}bp vs 24h p90 "
            f"{t['p90']:+.0f} / median {t['p50']:+.0f}; exit median {_b(t['exit_p50'])} → ~{t['basis']:+.0f}bp "
            f"of basis after {t['fees']:.0f}bp fees{fund}. Aster vol ${r['aster_vol'] / 1e3:,.0f}k.\n"
            + f"A basis trade of hours: /pair {r['key']} · {cmd} · then /exit ID passive lock=10 once the move stops "
              f"(don't exit while HL is still moving)."
            + (" (force: the settlement's charge is already counted above; at=after would start once the lag "
               "has likely closed)" if blocked else ""))


def dislocation_line(r: dict, x: dict) -> str:
    return (f"{r['key']}: {short_dir(x['direction'])} entry {x['entry']:+.0f}bp held vs 24h p90 {x['p90']:+.0f} "
            f"({x['over']:+.0f} over, median {x['p50']:+.0f}) as HL moved {x['move_bps'] / 100:+.1f}% in "
            f"{x['minutes']:.0f}m — Aster is lagging. A basis trade of hours, not a carry: enter on HL maker, "
            f"then /exit ID passive lock=10 once the move stops")


def screen_score(r: dict, bstats: dict | None, hold_h: float | None = None) -> dict | None:
    """The /screen score for a snapshot row, in bp, for entering NOW and holding `hold_h`:

        entry edge now + exit edge 24h p90 - round-trip fees + carry x hold

    Edges are the HL-maker series (rest on HL, take Aster; + = in your favour), as /pair shows them. The
    24h p90 of the exit edge is the pair's good exit — where a patient exit has actually reached in the
    last day (the spot-perp board's lo24). Without basis history it falls back to the exit edge now and
    the row is marked. Carry is the conservative estimated gap (smallest of now/24h/3d, only if all agree).
    Rows with no consistent gap score on today's direction with zero carry. None if there are no prices."""
    hold_h = config.SCREEN_SCORE_HOLD_HOURS if hold_h is None else hold_h
    d = r["direction"] or (1 if r["gap_now_h"] >= 0 else -1)
    q = basis.quad(r.get("aster_bid", 0), r.get("aster_ask", 0), r.get("hl_bid", 0), r.get("hl_ask", 0),
                   r.get("hl_mid", 0), r.get("hl_tbid", 0), r.get("hl_task", 0))
    if q is None:
        return None
    entry_now, _ = basis.maker_now(q, d, "enter")
    exit_now, _ = basis.maker_now(q, d, "exit")
    # Score on the level that has HELD for SCREEN_EDGE_HOLD_SECONDS (worst of the window's scans); a pair
    # seen for less than that scores on what it has, marked.
    held = r.get("held") or {}
    held_ok = held.get("secs", 0) >= config.SCREEN_EDGE_HOLD_SECONDS
    if held.get(f"enter{d}") is not None:
        entry_now = held[f"enter{d}"]
        exit_now = held.get(f"exit{d}", exit_now)
    ent, _ = basis.maker_pcts(bstats, d, "enter")
    ext, ext_how = basis.maker_pcts(bstats, d, "exit")
    exit_ref = ext[2] if ext else exit_now
    kind = r.get("kind", "coin")
    fees = 2 * (taker_fee_aster(kind) + maker_fee_hl(kind)) * 1e4
    carry_h = r["est_gap_h"] * d if r["direction"] else 0.0
    # Carry counts in proportion to how steadily the gap has held its side over 30 days (eff), and not at all
    # when today's direction is against that side: an unsteady gap's carry mostly flips away before it's paid.
    eff = r.get("stab_eff")
    steady = 1.0 if eff is None else (max(0.0, min(1.0, eff)) if r.get("stab_dir") == d else 0.0)
    carry = carry_h * hold_h * 1e4 * steady
    return {"direction": d, "entry_now": entry_now, "entry_p10": ent[0] if ent else None,
            "entry_p90": ent[2] if ent else None, "exit_now": exit_now, "exit_p90": ext[2] if ext else None,
            "exit_ref": exit_ref, "fees": fees, "carry_h": carry_h, "carry": carry, "steady": steady,
            "score": entry_now + exit_ref - fees + carry, "history": bool(ext), "priced": ext_how,
            "held": held_ok}


def format_board(rows: list[dict], n: int, age_s: float, min_apr: float, show_all: bool = False,
                 bstats_all: dict | None = None) -> str:
    """rows: Row dicts from the snapshot. Ranked by screen_score (best first)."""
    capped = sorted(r["key"] for r in rows if r.get("hl_oi_capped"))
    rows = [r for r in rows if not r.get("hl_oi_capped")]           # HL won't take new positions: untradeable
    pick = rows if show_all else [r for r in rows if r["direction"] != 0]
    scored = []
    for r in pick:
        sc = screen_score(r, (bstats_all or {}).get(r["key"]))
        if sc is not None:
            scored.append((sc, r))
    # Names Aster barely trades go below the rest, whatever they score: their gaps last because they can't
    # be traded at size (funding study 2026-12: ACE, SAGA, FET, CC — $2-30k a day).
    scored.sort(key=lambda x: (x[1]["aster_vol"] < config.FUNDING_ALERT_MIN_ASTER_VOL, -x[0]["score"]))
    scored = scored[:n]
    hidden = [f"hidden, HL open interest at cap: {', '.join(capped)}"] if capped else []
    if not scored:
        disl0 = [dislocation_line(r, x) for r in rows if (x := dislocation(r, (bstats_all or {}).get(r["key"])))]
        return "\n".join([f"no pair with a consistent funding gap right now ({age_s:.0f}s old)"] + hidden
                         + (["", "DISLOCATIONS (Aster lagging an HL move):"] + disl0 if disl0 else []))
    hold = config.SCREEN_SCORE_HOLD_HOURS
    lines = [f"funding-arb screen ({age_s:.0f}s old) — score = bp from entering now and holding {hold:g}h",
             f"{'pair':<10}{'dir':<11}{'score':>6}{'entry':>6}{'24h ent':>10}{'exitP90':>8}{'carry':>6}"
             f"{'steady':>8}{'vol':>6}  flag",
             "-" * 78]
    soon: list[str] = []
    for sc, r in scored:
        rng = (f"{_b(sc['entry_p10'])}/{_b(sc['entry_p90'])}" if sc["entry_p10"] is not None else "-")
        ex = (f"{_b(sc['exit_p90'])}{'' if sc['priced'] == 'touch' else '*'}" if sc["history"]
              else f"{_b(sc['exit_now'])}?")
        flag = "ALERT" if r["alertable"] else ("no gap" if not r["direction"] else r["why_not"][:16])
        if dislocation(r, (bstats_all or {}).get(r["key"])):
            flag = f"DISLOC · {flag}"
        sf = settlement_flag(aster_settlement(r, sc["direction"]))
        if sf:
            flag = f"{sf} · {flag}"
            soon.append(f"{r['key']}: " + settlement_line(aster_settlement(r, sc["direction"])))
        lines.append(f"{r['key'][:9]:<10}{short_dir(sc['direction']):<11}{sc['score']:>+6.0f}{_b(sc['entry_now']) + ('' if sc['held'] else '~'):>6}"
                     f"{rng:>10}{ex:>8}{apr(sc['carry_h']):>6}{_steady(r, sc['direction']):>8}"
                     f"{_usd_short(min(r['aster_vol'], r['hl_vol'])):>6}  {flag}")
    lines += [
        "-" * 78,
        f"steady = the gap's {config.STABILITY_DAYS:g}-day efficiency / share of days on its side (eff 1 = never "
        "against you; '!' = today's direction is against its long-run side; '-' = history still building). "
        "Carry counts in the score x eff (0 if against). Names Aster trades under "
        f"${config.FUNDING_ALERT_MIN_ASTER_VOL / 1e3:.0f}k/day are listed last. "
        + ("Carry mode SLOW: direction from the 3d and 7d gaps." if any(r.get("carry_mode") == "slow" for _, r in scored)
           else "Carry mode fast: direction from the now/24h/3d gaps (/alert carry slow for 3d/7d)."),
        f"score = entry edge held {config.SCREEN_EDGE_HOLD_SECONDS / 60:g}m + exit edge 24h p90 - round-trip fees + carry x {hold:g}h, in bp. The basis "
        "is a ONE-OFF you capture once; funding is a STREAM.",
        "Edges are HL-maker (rest on HL, take Aster), + = in your favour. entry = the entry edge HELD over the "
        f"last {config.SCREEN_EDGE_HOLD_SECONDS / 60:g}m (the worst of those scans; '~' = pair seen for less, "
        "so far); "
        "24h ent = that edge's 24h p10/p90 — entry near its p90 is the rich end, a good moment; near p10 "
        "you are entering at the cheap end.",
        "exitP90 = the exit edge's 24h p90: where a patient exit has reached in the last day, at HL's actual "
        "best bid/ask ('*' = at HL mid until that history covers the day; '?' = no history, the exit edge now). carry = the conservative gap (smallest of now/24h/3d, only if "
        f"all agree), %/yr in your favour. vol = the thinner venue's 24h volume. flag = the funding alert "
        f"(net over {config.FUNDING_HOLD_HOURS / 24:.0f}d at {min_apr:.0%}/yr).",
        "/pair SYM for detail · /screen all for every pair",
    ]
    disl = [(r, x) for r in rows if (x := dislocation(r, (bstats_all or {}).get(r["key"])))]
    if disl:
        lines += ["", "DISLOCATIONS (entry far over its 24h p90 while HL moves; Aster lagging):"]
        lines += [dislocation_line(r, x) for r, x in sorted(disl, key=lambda t: -t[1]["over"])]
    if soon:
        lines += ["", f"Aster settles within {config.ASTER_FUNDING_SOON_MINUTES:g}m (⚠ charges / 💰 pays your direction, "
                  "a whole interval at once):"] + soon
    return "\n".join(lines + hidden)


def _steady(r: dict, d: int) -> str:
    eff = r.get("stab_eff")
    if eff is None:
        return "-"
    return f"{eff:.2f}/{(r.get('stab_days_right') or 0) * 100:.0f}" + ("!" if r.get("stab_dir") != d else "")


def _usd_short(x: float) -> str:
    return f"{x / 1e6:.1f}M" if x >= 1e6 else f"{x / 1e3:.0f}k" if x >= 1e3 else f"{x:.0f}"


def _net_line(r: dict) -> str:
    days = config.FUNDING_HOLD_HOURS / 24
    if r["direction"] != 0:
        return f"net over {days:.0f}d {r['net_hold_bps']:+.0f}bp = {r['net_apr']:+.0%}/yr\n"
    # No estimate (history missing, or the gaps disagree): a costs-only net reads like a losing trade, so show
    # what today's gap alone would make over the hold instead.
    held = abs(r["gap_now_h"]) * config.FUNDING_HOLD_HOURS * 1e4 - r["cost_bps"]
    way = (r["gap_now_h"] > 0) - (r["gap_now_h"] < 0)
    return (f"net: not scored ({r['why_not']}). If today's gap held {days:.0f}d: {held:+.0f}bp = "
            f"{held / 1e4 / config.FUNDING_HOLD_HOURS * HOURS_PER_YEAR:+.0%}/yr, {direction_label(way)}\n")


def _usd(x: float) -> str:
    return f"${x / 1e6:.1f}M" if x >= 1e6 else f"${x / 1e3:.1f}k" if x >= 1e3 else f"${x:.0f}"


def _book_lines(title: str, book: dict | None, levels: int) -> list[str]:
    if not book or not book.get("bids") or not book.get("asks"):
        return [f"{title}: no book"]
    out = [title]
    for px, q in reversed(book["asks"][:levels]):
        out.append(f"  ask {px:>12.6g} {_usd(px * q):>8}")
    out.append("      " + "·" * 12)
    for px, q in book["bids"][:levels]:
        out.append(f"  bid {px:>12.6g} {_usd(px * q):>8}")
    return out


def _b(x: float | None) -> str:
    if x is None:
        return "-"
    return f"{x:+.0f}" if abs(x) >= 10 else f"{x:+.1f}"


def _basis_lines(r: dict, d: int, bstats: dict | None, books: dict | None = None) -> list[str]:
    """Basis as EDGE for the trade direction: + = in your favour (you buy cheaper than you sell across the
    two venues), - = against you. Entering + then exiting + both add up."""
    q = basis.quad(r.get("aster_bid", 0), r.get("aster_ask", 0), r.get("hl_bid", 0), r.get("hl_ask", 0),
                   r.get("hl_mid", 0))
    if q is None:
        return ["basis: no prices"]
    lg = basis.legs(d)
    now = {k: basis.edge(q[s], k, d) for k, s in lg.items()}
    live = basis.live_maker_edges(books, d)
    now.update(live)
    out = [f"basis edge, bp: + = in your favour ({direction_label(d)})",
           f"{'':<11}{'now':>6}  {'24h p10/50/90':<15}{'7d p10/50/90'}"]
    priced: set[str] = set()
    for label, k in (("enter T/T", "enter_tt"), ("enter HLmk", "enter_mk"), ("enter Astmk", "enter_am"),
                     ("exit T/T", "exit_tt"), ("exit HLmk", "exit_mk"), ("exit Astmk", "exit_am")):
        st = (bstats or {}).get(lg[k]) or {}
        rng = []
        for w in ("24h", "7d"):
            if k.endswith("_mk"):                       # HL maker: at HL's actual touch once recorded
                pc, how = basis.maker_pcts(bstats, d, k[:-3], w)
                if how:
                    priced.add(f"{w} {how}")
            elif k.endswith("_am"):                     # Aster maker: touch history only
                pc = basis.aster_maker_pcts(bstats, d, k[:-3], w)
            else:
                pc = basis.edge_pcts(st.get(w), k, d)
            rng.append("/".join(_b(x) for x in pc) if pc else "-")
        nk = now.get(k) if (k.endswith("_tt") or k in live or k.endswith("_mk")) else None
        out.append(f"{label:<11}{_b(nk):>6}  {rng[0]:<15}{rng[1]}")
    io_tt, io_mk = now["enter_tt"] + now["exit_tt"], now["enter_mk"] + now["exit_mk"]
    io_am = (live["enter_am"] + live["exit_am"]) if "enter_am" in live else None
    out.append(f"in+out now: T/T {io_tt:+.1f}bp, HL maker both ways {io_mk:+.1f}bp"
               + (f", Aster maker both ways {io_am:+.1f}bp" if io_am is not None else "") + " (before fees)")
    kind = r.get("kind", "coin")
    fee_tt = 2 * (taker_fee_aster(kind) + taker_fee_hl(kind)) * 1e4
    fee_mk = 2 * (taker_fee_aster(kind) + maker_fee_hl(kind)) * 1e4
    gap, which = r["gap_now_h"], "today's gap"
    fee_am = 2 * (config.ASTER_MAKER_FEE + taker_fee_hl(kind)) * 1e4
    am_ttp = f", Aster maker {time_to_profit(io_am, fee_am, gap, d)}" if io_am is not None else ""
    out.append(f"time to profit: T/T {time_to_profit(io_tt, fee_tt, gap, d)}, HL maker "
               f"{time_to_profit(io_mk, fee_mk, gap, d)}{am_ttp} (at {which} {apr(gap)}/yr; fees {fee_tt:.1f} / "
               f"{fee_mk:.1f}" + (f" / {fee_am:.1f}" if am_ttp else "") + "bp)")
    hist = ("history at HL's best bid/ask" if priced and all(x.endswith("touch") for x in priced) else
            "history at HL mid, conservative (best bid/ask history still building)" if priced and
            not any(x.endswith("touch") for x in priced) else
            "history: " + ", ".join(sorted(priced)) if priced else "no history yet")
    out.append("T/T = take both (Aster touch, HL impact px). HLmk = rest on HL, take Aster: now at HL's live "
               + ("best bid/ask" if live else "mid (book unavailable)") + f"; {hist}. Astmk = rest on Aster, "
               "take HL's best bid/ask (history once HL's touch has been recorded for the window). A route's "
               "edge says nothing about how fast it fills: resting on the thinner book fills slower and gets "
               "picked off more — /entrystats shows what entries actually achieved by maker venue.")
    hours = (bstats or {}).get("hours")
    if hours is None:
        out.append("(no basis history yet: it builds from every 60s scan)")
    elif hours < 168:
        out.append(f"(basis history covers {hours:.0f}h so far)")
    return out


def format_pair(r: dict, age_s: float, books: dict | None = None, bstats: dict | None = None,
                levels: int = 5) -> str:
    """books: {"aster": {...}, "hl": {...}} live depth, or None. bstats: this pair's basis percentiles."""
    d = r["direction"] or (1 if r["gap_now_h"] >= 0 else -1)
    nxt = time.strftime("%H:%M UTC", time.gmtime(r["next_aster_ms"] / 1000)) if r["next_aster_ms"] else "?"
    lines = [f"{r['key']} (HL) / {r['aster_symbol']} (Aster) — {direction_label(r['direction'])} ({age_s:.0f}s old)"]
    warn = settlement_line(aster_settlement(r, d))
    if warn:
        lines.append(warn)                              # near: at the top, where it can't be missed
    x = dislocation(r, bstats)
    if x:
        lines.append("DISLOCATION — " + dislocation_line(r, x))
    if not r["direction"]:
        lines.append(f"(basis shown for today's gap: {direction_label(d)})")
    if books is not None:
        lines.append("")
        lines += _book_lines("ASTER", books.get("aster"), levels)
        lines += _book_lines("HL", books.get("hl"), levels)
    lines.append("")
    lines += _basis_lines(r, d, bstats, books)
    lines.append("")
    lines.append(f"{'funding %/yr':<13}{'now':>6}{'24h':>6}{'3d':>6}{'7d':>6}")
    for name, k in (("Aster", "aster"), ("HL", "hl")):
        lines.append(f"{name:<13}{apr(r[k + '_now_h']):>6}{apr(r.get(k + '_24h_h')):>6}"
                     f"{apr(r.get(k + '_3d_h')):>6}{apr(r.get(k + '_7d_h')):>6}")
    lines.append(f"{'gap A-HL':<13}{apr(r['gap_now_h']):>6}{apr(r['gap_24h_h']):>6}"
                 f"{apr(r['gap_3d_h']):>6}{apr(r['gap_7d_h']):>6}")
    lines.append(f"Aster pays every {r['aster_interval_h']:g}h (next {nxt}), HL hourly")
    if r.get("stab_eff") is not None:
        side = direction_label(r["stab_dir"])
        verdict = ("steady" if r["stab_eff"] >= config.FUNDING_ALERT_MIN_EFF and r["stab_days_right"] >= 0.7
                   else "UNSTEADY — flips more than it pays")
        lines.append(f"{r['stab_days']:.0f}d gap: {apr(r['stab_mean_h'] * r['stab_dir'])} for {side}, eff "
                     f"{r['stab_eff']:.2f}, {r['stab_days_right']:.0%} of days on that side — {verdict}"
                     + ("" if r["stab_dir"] == d else " · today's gap is AGAINST that side"))
    else:
        lines.append(f"{config.STABILITY_DAYS:g}d gap stability: history still building")
    lines.append(settlement_line(aster_settlement(r, d), always=True))
    lines.append("")
    fees = r["cost_bps"] - r["aster_spread_bps"] - r["hl_spread_bps"]
    lines.append(f"est. gap used {apr(r['est_gap_h'])} (smallest of now/24h/3d, only if all agree)")
    lines.append(f"round trip {r['cost_bps']:.1f}bp: taker fees x4 {fees:.1f} + spreads Aster "
                 f"{r['aster_spread_bps']:.1f} / HL {r['hl_spread_bps']:.1f}")
    lines.append(_net_line(r).rstrip())
    lines.append(f"24h volume Aster {_usd(r['aster_vol'])}, HL {_usd(r['hl_vol'])}")
    lines.append(f"alert: {'clears the bar' if r['alertable'] else r['why_not']}")
    return "\n".join(lines)
