# Deploy (server: /opt/basis-trade)

```bash
cd /opt/basis-trade
git fetch origin && git checkout funding-arb && git pull --ff-only
.venv/bin/pip install -e .
# .env needs: ASTER_* (main API wallet, as before), TELEGRAM_*, and the arb sub-accounts:
#   HL_SUBACCOUNT_ADDRESS=0x...   ASTER_SUBACCOUNT_ADDRESS=0x...
cp deploy/basis-trade.service deploy/basis-trade-control.service /etc/systemd/system/
systemctl daemon-reload
systemctl restart basis-trade basis-trade-control
journalctl -u basis-trade -n 30            # "N pairs listed on both venues", then history refreshes
```

`basis-trade-logrotate.timer` (gzips old scam logs) is unchanged. After this, `/update` in Telegram
pulls the current branch and restarts both services.
