"""/pos: live funding-arb positions across the two sub-accounts.

Per pair: each leg's size, entry, mark, uPnL, funding collected and fees paid; the totals; the basis edge at
entry and what closing now would realise (taker both legs, or HL maker + Aster taker).

Sources
  HL leg    public reads of the HL sub-account: clearinghouseState (size, entry, uPnL, cumFunding.sinceOpen)
            and userFills (open time, fees since open). Exact.
  Aster leg with a sub-account API wallet (ASTER_SUB_API_KEY / ASTER_SUB_API_SECRET): positionRisk + income
            (FUNDING_FEE, COMMISSION). Exact. Without one, Aster won't serve the sub-account's data to the main
            account's signer, so the leg can be entered by hand (/pos set): funding is then estimated from
            Aster's public funding prints and fees from the taker rate.

Signs: + is money to you everywhere (funding collected +, fees -).
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass

import basis
import config


@dataclass
class Leg:
    venue: str              # "Aster" | "HL"
    symbol: str
    size: float             # + long, - short (coins)
    entry: float
    mark: float
    upnl: float
    funding: float          # collected, + = received
    fees: float             # paid, as a negative number
    opened_ms: int
    source: str = "live"    # "live" | "manual (est.)"
    liq: float = 0.0        # venue's liquidation price (0 = none reported / not known)

    @property
    def notional(self) -> float:
        return abs(self.size) * self.mark

    @property
    def liq_pct(self) -> float | None:
        """% the price must move against this leg to liquidate it (long: down to liq, short: up to it)."""
        if not self.liq or self.liq <= 0 or not self.mark:
            return None
        return abs(self.liq - self.mark) / self.mark * 100


# ── HL ──

def hl_legs(states: list[dict], fills: list[dict]) -> dict[str, Leg]:
    """states: clearinghouseState for each dex; fills: userFills (newest first, as HL returns them)."""
    out: dict[str, Leg] = {}
    for cs in states:
        for ap in cs.get("assetPositions", []):
            p = ap["position"]
            size = float(p["szi"])
            if size == 0:
                continue
            coin = p["coin"]
            opened = _hl_open_ms(coin, fills)
            fees = -sum(float(f.get("fee") or 0) for f in fills if f["coin"] == coin and f["time"] >= opened)
            mark = float(p["positionValue"]) / abs(size)
            out[coin] = Leg("HL", coin, size, float(p["entryPx"]), mark, float(p["unrealizedPnl"]),
                            -float((p.get("cumFunding") or {}).get("sinceOpen") or 0), fees, opened,
                            liq=float(p.get("liquidationPx") or 0))
    return out


def _hl_open_ms(coin: str, fills: list[dict]) -> int:
    """Time of the fill that opened the current position from flat (HL fills carry startPosition)."""
    opened = 0
    for f in sorted((f for f in fills if f["coin"] == coin), key=lambda f: f["time"]):
        if float(f.get("startPosition") or 0) == 0:
            opened = f["time"]
    return opened


# ── Aster ──

def aster_leg_live(pos: dict, income: list[dict]) -> Leg:
    """pos: a positionRisk row; income: FUNDING_FEE + COMMISSION rows for the symbol since the open."""
    funding = sum(float(i["income"]) for i in income if i.get("incomeType") == "FUNDING_FEE")
    fees = sum(float(i["income"]) for i in income if i.get("incomeType") == "COMMISSION")
    opened = int(pos.get("updateTime") or 0)
    return Leg("Aster", pos["symbol"], float(pos["positionAmt"]), float(pos["entryPrice"]),
               float(pos["markPrice"]), float(pos["unRealizedProfit"]), funding, fees, opened,
               liq=float(pos.get("liquidationPrice") or 0))


def aster_leg_manual(rec: dict, mark: float, prints: list[tuple[int, float]], kind: str) -> Leg:
    """rec: {"symbol", "size", "entry", "opened_ms"} from /pos set. prints: Aster funding [(time_ms, rate)].
    A long pays a positive rate: payment = -size * price * rate (price ~ mark, the prints carry none)."""
    size, entry = float(rec["size"]), float(rec["entry"])
    funding = sum(-size * mark * r for t, r in prints if t > rec["opened_ms"])
    fee_rate = config.ASTER_TAKER_FEE_STOCK if kind == "stock" else config.ASTER_TAKER_FEE
    return Leg("Aster", rec["symbol"], size, entry, mark, size * (mark - entry), funding,
               -abs(size) * entry * fee_rate, int(rec["opened_ms"]), "manual (est.)")


# ── manual Aster legs (until the sub-account has its own API wallet) ──

def load_manual() -> dict[str, dict]:
    try:
        return json.loads(config.MANUAL_POSITIONS_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_manual(recs: dict[str, dict]) -> None:
    config.MANUAL_POSITIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.MANUAL_POSITIONS_FILE.write_text(json.dumps(recs, indent=1))


# ── close-now maths ──

def _touch(book: dict | None) -> tuple[float, float] | None:
    if not book or not book.get("bids") or not book.get("asks"):
        return None
    return book["bids"][0][0], book["asks"][0][0]


def close_now(a: Leg, h: Leg, books: dict, kind: str) -> dict[str, float] | None:
    """P&L if both legs were closed now at the live touch, after exit fees: taker both ('tt'), and resting on
    HL at its touch while taking Aster ('mk'). Includes funding and entry fees already booked."""
    at, ht = _touch(books.get("aster")), _touch(books.get("hl"))
    if not at or not ht:
        return None
    a_exit = at[0] if a.size > 0 else at[1]                    # long sells the bid, short buys the ask
    h_take = ht[0] if h.size > 0 else ht[1]
    h_make = ht[1] if h.size > 0 else ht[0]                    # resting: long sells at ask, short buys at bid
    a_fee = config.ASTER_TAKER_FEE_STOCK if kind == "stock" else config.ASTER_TAKER_FEE
    h_tk = config.HL_TAKER_FEE_STOCK if kind == "stock" else config.HL_TAKER_FEE
    h_mk = config.HL_MAKER_FEE_STOCK if kind == "stock" else config.HL_MAKER_FEE
    booked = a.funding + h.funding + a.fees + h.fees
    a_pnl = a.size * (a_exit - a.entry) - abs(a.size) * a_exit * a_fee
    out = {}
    for k, h_px, h_fee in (("tt", h_take, h_tk), ("mk", h_make, h_mk)):
        out[k] = booked + a_pnl + h.size * (h_px - h.entry) - abs(h.size) * h_px * h_fee
    return out


def entry_edge(a: Leg, h: Leg) -> float:
    """Basis edge locked in at entry, bp (+ = bought cheaper than sold across the venues)."""
    d = 1 if a.size < 0 else -1                                # short Aster = +1, as in funding_arb
    return basis.edge((a.entry / h.entry - 1) * 1e4, "enter", d)


# ── formatting ──

def _ago(ms: int) -> str:
    if not ms:
        return "?"
    h = (time.time() * 1000 - ms) / 3_600_000
    return f"{h:.0f}h" if h < 48 else f"{h / 24:.1f}d"


def _px(x: float) -> str:
    return f"{x:.6g}"


def _usd(x: float) -> str:
    return f"${x / 1e3:.1f}k" if x >= 10_000 else f"${x:,.0f}"


def format_pair(key: str, a: Leg | None, h: Leg | None, row: dict | None, books: dict | None,
                kind: str) -> list[str]:
    legs = [x for x in (a, h) if x]
    d = (1 if a.size < 0 else -1) if a else (1 if h and h.size > 0 else -1)
    title = {1: "short Aster / long HL", -1: "long Aster / short HL"}[d]
    opened = min((x.opened_ms for x in legs if x.opened_ms), default=0)
    lines = [f"{key} — {title} · open {_ago(opened)}"]
    lines.append(f"{'':<6}{'size':>9}{'$size':>8}{'entry':>10}{'mark':>10}{'liq':>7}{'uPnL':>8}{'fund':>7}"
                 f"{'fees':>7}")
    for x in legs:
        tag = "" if x.source == "live" else " *"
        lp = x.liq_pct
        liq = "-" if lp is None else f"{lp:.0f}%" + ("⚠" if lp < config.LIQ_WARN_PCT else "")
        lines.append(f"{x.venue:<6}{x.size:>+9.6g}{_usd(x.notional):>8}{_px(x.entry):>10}{_px(x.mark):>10}"
                     f"{liq:>7}{x.upnl:>+8.2f}{x.funding:>+7.2f}{x.fees:>+7.2f}{tag}")
    if not a or not h:
        missing = "Aster" if not a else "HL"
        lines.append(f"⚠ no {missing} leg found: unhedged"
                     + (" (no Aster sub-account API wallet: add it by hand with /pos set)" if not a else ""))
    up, fu, fe = (sum(x.upnl for x in legs), sum(x.funding for x in legs), sum(x.fees for x in legs))
    lines.append(f"total: uPnL {up:+.2f} · funding {fu:+.2f} · fees {fe:+.2f} · P&L {up + fu + fe:+.2f}")
    near = min(((x.liq_pct, x.venue) for x in legs if x.liq_pct is not None), default=None)
    size = max(x.notional for x in legs)
    lines.append(f"size ~${size:,.0f} a leg"
                 + (f" · nearest liquidation: {near[1]} leg, {near[0]:.1f}% away" if near else ""))
    if a and h:
        if abs(abs(a.size) - abs(h.size)) > 1e-9 * max(abs(a.size), 1):
            lines.append(f"⚠ legs differ in size: Aster {a.size:+.6g} vs HL {h.size:+.6g}")
        parts = [f"entry {entry_edge(a, h):+.1f}bp"]
        if row:
            q = basis.quad(row["aster_bid"], row["aster_ask"], row["hl_bid"], row["hl_ask"], row["hl_mid"])
            ex = basis.live_maker_edges(books, d)
            if q:
                parts.append(f"exit now T/T {basis.edge(q[basis.legs(d)['exit_tt']], 'exit', d):+.1f}bp")
            if "exit_mk" in ex:
                parts.append(f"HL maker {ex['exit_mk']:+.1f}bp")
        lines.append("basis edge: " + " · ".join(parts))
        c = close_now(a, h, books or {}, kind)
        if c:
            lines.append(f"close now (after exit fees): T/T {c['tt']:+.2f}, HL maker {c['mk']:+.2f}")
    if row:
        notional = max(x.notional for x in legs)
        per_day = notional * row["gap_now_h"] * d * 24
        lines.append(f"funding now: gap {row['gap_now_h'] * 8760:+.0%}/yr on ${notional:,.0f} → {per_day:+.2f}/day")
    return lines


def legs_to_dict(leg: Leg | None) -> dict | None:
    return asdict(leg) if leg else None
