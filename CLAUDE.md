# Funding-arb screener (Aster vs Hyperliquid perps) + scam screen

See README.md for what it does. Conventions for working here:

- **Alerts only.** Nothing in this repo places orders. Adding execution is a deliberate future step:
  maker on one venue hedged by IOC on the other, both legs margined, with liquidation monitoring on each.
- **Sign convention**: positive funding = longs pay, on both venues. Every rate in `funding_arb.py` is
  per hour; `gap = Aster - HL`, so `gap > 0` -> short Aster / long HL.
- **Keep the scam screen running**: hyperdata's wake watch reads `output/scam_log_*.csv`
  (`SCAM_LOG_DIR=/opt/basis-trade/output`). Don't rename the output dir or the CSV columns.
- **Deploy**: server checkout `/opt/basis-trade` (services `basis-trade`, `basis-trade-control`), branch
  `funding-arb`. The server cannot push; `/update` in Telegram pulls origin/<branch> and restarts.
- **Aster V3 auth** (verified): EIP-712 domain `AsterSignTransaction` v1, chainId 1666, message
  `{msg: urlencode(params + nonce + signer)}`, microsecond nonce within 10s of server time. The same
  Aster API wallet is shared with hyperaster and hyperdata's wake trader: keep signed calls few.
- **Aster sub-accounts**: a signer acts only for its own account (`user` is ignored); see README.
- Python 3.11, asyncio + aiohttp, pytest (`asyncio_mode = auto`).
