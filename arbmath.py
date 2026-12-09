"""Pure maths for the perp-perp arb executor (no I/O; tested in tests/test_arbmath.py).

direction d: +1 = short Aster / long HL, -1 = long Aster / short HL.
phase: "enter" | "exit". Edge (bp) is + when the two fills are in your favour (bought cheaper than sold,
across the venues); same sign convention as /pair.
"""
from __future__ import annotations

import config


def other(venue: str) -> str:
    return "hl" if venue == "aster" else "aster"


def side(venue: str, direction: int, phase: str) -> str:
    """Order side on `venue` for this phase."""
    short_aster = direction > 0
    if phase == "exit":
        short_aster = not short_aster
    if venue == "aster":
        return "SELL" if short_aster else "BUY"
    return "BUY" if short_aster else "SELL"


def sign(direction: int, phase: str) -> int:
    return direction if phase == "enter" else -direction


def edge_bps(aster_px: float, hl_px: float, direction: int, phase: str) -> float:
    return sign(direction, phase) * (aster_px / hl_px - 1) * 1e4


def hedge_cap(maker_venue: str, maker_px: float, direction: int, phase: str, min_edge_bps: float) -> float:
    """Worst price the taker leg may pay so the pair still makes at least min_edge_bps.
    Taker Aster: Aster price bound given the HL fill; taker HL: HL price bound given the Aster fill."""
    s = sign(direction, phase)
    if maker_venue == "hl":                                  # taker is Aster; maker_px is the HL fill
        return maker_px * (1 + s * min_edge_bps / 1e4)
    return maker_px / (1 + s * min_edge_bps / 1e4)          # taker is HL; maker_px is the Aster fill


def clamp_cap(cap: float, touch: float, taker_side: str, max_slip_bps: float) -> float:
    """Keep a taker cap within max_slip_bps of the touch (and never better than the touch for a BUY... it
    may be: a cap inside the touch just means the IOC won't fill, which the caller handles)."""
    if taker_side == "BUY":
        return min(cap, touch * (1 + max_slip_bps / 1e4))
    return max(cap, touch * (1 - max_slip_bps / 1e4))


def slip_px(touch: float, taker_side: str, slip_bps: float) -> float:
    return touch * (1 + slip_bps / 1e4) if taker_side == "BUY" else touch * (1 - slip_bps / 1e4)


def fee_rate(venue: str, maker: bool, kind: str) -> float:
    if venue == "aster":
        return config.ASTER_MAKER_FEE if maker else (config.ASTER_TAKER_FEE_STOCK if kind == "stock"
                                                      else config.ASTER_TAKER_FEE)
    if maker:
        return config.HL_MAKER_FEE_STOCK if kind == "stock" else config.HL_MAKER_FEE
    return config.HL_TAKER_FEE_STOCK if kind == "stock" else config.HL_TAKER_FEE


def exit_worth(entry_bp: float, exit_bp: float, fee_bp: float, gap_h: float, d: int, days: float
               ) -> tuple[float, float, bool]:
    """Is closing now worth more than holding? gain = basis P&L locked in by closing (entry + exit edge,
    less exit fees); need = `days` of the funding the position currently earns (gap_h is the hourly
    Aster-HL gap, earned at gap_h * d; funding against us means need 0). Returns (gain, need, ok)."""
    gain = entry_bp + exit_bp - fee_bp
    need = max(0.0, gap_h * d) * 24 * days * 1e4
    return gain, need, gain >= need


def common_step(a_step: float, h_step: float) -> float:
    """Both legs trade the same coin count: use the coarser grid (steps are powers of ten)."""
    return max(a_step, h_step)


def floor_qty(qty: float, step: float) -> float:
    n = int(qty / step + 1e-9)
    return round(n * step, 12)


def stop_trigger(liq_px: float, mark_px: float, before_liq_pct: float) -> float | None:
    """Mark price at which to stop out, before_liq_pct short of the liquidation price (None if no liq or
    the mark is already past it)."""
    if not liq_px or liq_px <= 0 or not mark_px:
        return None
    if liq_px > mark_px:                                      # short: liquidates on the way up
        t = liq_px * (1 - before_liq_pct / 100)
        return t if t > mark_px else None
    t = liq_px * (1 + before_liq_pct / 100)                  # long: liquidates on the way down
    return t if t < mark_px else None


def liq_distance_pct(liq_px: float | None, mark_px: float) -> float | None:
    if not liq_px or liq_px <= 0 or not mark_px:
        return None
    return abs(mark_px - liq_px) / mark_px * 100
