# Funding-arb screener — Aster vs Hyperliquid perps

Watches every coin and stock listed as a perp on both **Aster** and **Hyperliquid** (main crypto dex +
trade.xyz stocks), ranks the funding gap between the two venues net of trading costs, and **alerts on
Telegram** when one is worth trading by hand: short the perp where longs pay more, long it where they pay
less. The screener never places orders; the trader (below) does, on command.

It also keeps running the hourly **scam-candidate screen** (`scam_screen.py`); its
`output/scam_log_*.csv` files feed the wake watch in the hyperdata repo.

This repo used to be the Aster/KuCoin spot-perp basis bot (`spotperp`). That was replaced on 2026-12-07;
its code is on branch `claude/pensive-goldberg-q8221t`.

## How the screener scores a pair

- Funding is converted to a rate **per hour** on both venues (HL pays hourly; Aster every 1/4/8h).
  `gap = Aster - HL`: positive means short Aster / long HL earns it.
- Gaps are shown **now** (predicted), and realised over **24h / 3d / 7d** (settled history, refreshed
  hourly for pairs with $10k+ 24h volume on both venues).
- **Estimated gap** = the smallest of now / 24h / 3d, and only if all three point the same way.
- **Net** = estimated gap held for 7 days, less a round trip: taker fees on four fills plus both
  venues' spreads (HL impact prices). Shown annualised.
- **/screen ranks by a score** in bp for entering now and holding 24h (`SCREEN_SCORE_HOLD_HOURS`): entry
  basis edge now + the exit edge's 24h p90 (where a patient exit has reached) − round-trip fees + the
  estimated gap's carry over the hold. Edges are the HL-maker series (+ = in your favour). Without basis
  history the exit edge now stands in and the row is marked `?`.
- **Alert** when net clears `/alert` (default 25%/yr) with $500k+ 24h volume on both venues and venue
  prices within 2%, held for 15 minutes. One alert per episode, then a note when it fades or flips.

Backtest (30 days to 7 Dec 2026, 51 liquid pairs): most gaps are small (median 4%/yr); holding while a gap
lasts made about -6% to +10%/yr on capital at 15-25bp round trips, carried by a few names (ASTER, SOPH,
XMR, WLFI). Hence alerts, not auto-trading.

## Trader (`trader.py`, service `basis-trade-trader`)

Live perp-perp execution on the two arb sub-accounts, ported from the old perp-spot executor:

- **/enter SYMBOL NOTIONAL [min_edge] [maker=hl|aster] [lev=N] [mins=N] [long|short]**: rest a post-only order
  on the maker venue (default: the thinner book) joined to its touch, only while the basis edge against the
  other venue's touch clears the floor and only as much as the other book can hedge at the floor (clips of
  ENTRY_MAX_CLIP_USD). Each fill is hedged at once with an IOC capped at floor - ENTRY_HEDGE_SLIP_BPS; what the
  cap can't hedge is unwound; a clip that can't be hedged at all stops the entry. On a pair already held
  (OPEN) /enter **adds** NOTIONAL to that position (same direction; the total stays under MAX_POSITION_USD).
- **Margin**: a new entry first sets both legs to `ENTRY_MARGIN_MODE` (default **isolated**) at lev=N, or
  `ENTRY_DEFAULT_LEVERAGE` (3x) when none is given — isolated liquidation sits about 1/leverage away. A
  venue refusal is reported and the entry goes on at that leg's current setting. Adds keep the position's
  mode and leverage (venues refuse a switch with a position open).
- **/orders**: per position, the exit target (or the 24h-p90 level the exit alert watches), the exit edge
  now (T/T and HL maker) with the distance to the target, and the exit edge's 24h p10/50/90.
- **/exit ID now [qty]**: IOC both legs (reduce-only). **/exit ID passive [target] [qty]**: maker on the maker
  venue, hedged per fill, resting only while the exit edge >= target.
- **Guard** (every 30s): venue sizes vs the store; one leg gone (stop / liquidation) -> close the other;
  liquidation distance alerts; reduce-only stops STOP_BEFORE_LIQ_PCT short of each leg's liq price; exit
  alerts (exit edge at its 24h p90, funding turned against you); /auto starts a passive exit on that alert.
- **Recovery** on start: cancels leftover maker orders on both sub-accounts (stops stay), resolves
  interrupted entries/exits, checks integrity. The sub-accounts are assumed to be the arb's alone.
- State: `data/arb_trades.db` (positions, fills, command queue). Credentials: `ASTER_SUB_API_KEY/SECRET`
  (the Aster sub-account's own API wallet), `HL_PRIVATE_KEY/HL_WALLET_ADDRESS` (master API wallet, acting for
  `HL_SUBACCOUNT_ADDRESS` via vaultAddress). `TRADING_ENABLED=0` blocks new entries/exits.

## Telegram (`control_bot.py`)

`/screen [n] | all` · `/pair SYMBOL` (live books, basis now + 24h/7d p10/50/90 for taker-taker and HL-maker fills, funding by venue now/24h/3d/7d) · `/alert on|off|30|vol 1000000` · `/balance` (the two arb
sub-accounts) · `/scam` · `/status` · `/log` · `/start` `/stop YES` `/restart` · `/update`

Account and bookkeeping (ported from the spot-perp bot):

- `/alert score LEVEL|auto|off` — alert when a pair's `/screen` score (entry edge held 2 min) holds at/above
  LEVEL for 2 min; once per pair, re-armed after 60 min below. `/scores [days]` replays the recorded scores
  (`data/arb_scores.db`, every scan, 14 days): alerts/day per level, and the `auto` level (≤3/day).
- `/equity [days]` — value of both sub-accounts (HL perp+spot, Aster wallet + uPnL), daily closing marks,
  chart. The control bot records a snapshot every 15 min (`equity` table in the trade DB).
- `/pnl` — realised P&L of closed arbs today / 7d / all time, funding vs basis+fees.
- `/recon` — the bot's legs (from its fills) against the venues' positions, plus untracked venue positions.
- `/recompute ID|SYMBOL` — re-derive the entry edge from the fills; `/remove ID|SYMBOL YES` — stop tracking a
  position closed by hand (no orders).

## Layout

| File | Purpose |
|---|---|
| `live_monitor.py` | engine: funding scan (60s), funding history (hourly), scam screen (hourly) |
| `funding_arb.py` | pairing, per-hour gaps, net edge, alert planner, message formats (pure, tested) |
| `venues.py` | read-only Aster + Hyperliquid fetchers |
| `control_bot.py` | Telegram bot |
| `scam_screen.py` | scam-candidate screen + its CSV log |
| `auth.py` / `notify.py` / `config.py` | signing, Telegram/Discord alerts, settings |

## Sub-accounts

The arb's money sits in sub-accounts: `HL_SUBACCOUNT_ADDRESS` and `ASTER_SUBACCOUNT_ADDRESS` in `.env`
(read-only use today, for `/balance`). For trading later:

- **Hyperliquid**: the main account's API wallet can trade a sub-account by sending the sub-account
  address as `vaultAddress` on each order. No new key needed.
- **Aster**: the main account's API wallet can NOT act for a sub-account: Aster ignores `user` and serves
  the signer's own account (tested 2026-12-07). The sub-account needs its own API wallet, created while
  logged into the sub-account. The main wallet's `getSubAccountList` does show sub-account balances.

## Development

```bash
python3.11 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```
