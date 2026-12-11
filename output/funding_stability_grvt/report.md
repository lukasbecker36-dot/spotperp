# Funding-gap stability, Aster vs GRVT — 30 days to 2026-12-11 12:00 UTC

171 pairs with enough history. Gap = Aster − GRVT funding per hour, annualised (each settlement is spread over its own interval); side = the side the 30-day average favours. capture = a rule-based strategy (in while the trailing 24h and 72h gaps agree, out when they don't, 40bp per round trip, earning the next hour) — what holding it would actually have made. eff = |net| / gross: 1 never against you. top5% = share of the favourable carry earned in the best 5% of hours. Volumes are 24h quote volume at fetch time.

## Stable — hold-able carry (0)
mean ≥20%/yr, eff ≥0.6, ≥75% of days on the right side, capture ≥10%/yr, volume ≥$100k on both venues.

| pair | side | mean %/yr | capture %/yr | eff | days right | flips/30d | top5% | peak 24h %/yr | last 24h %/yr | Aster int | Aster vol | GRVT vol |
|---|---|---|---|---|---|---|---|---|---|---|---|---|

## Looks attractive — avoid (16)
peak trailing-24h gap ≥80%/yr but flips, spikes or can't be traded (either venue <$50k volume).

| pair | why | peak 24h %/yr | capture %/yr |
|---|---|---|---|
| SKHY | rule-based capture -22%/yr; spike-driven (94% of carry in 5% of hours) | 296 | -22 |
| ASTER | rule-based capture -2%/yr | 244 | -2 |
| UVXY | rule-based capture -21%/yr; Aster volume $28k | 187 | -21 |
| BARD | flips (eff 0.27, 14 flips/30d); rule-based capture -38%/yr | 153 | -38 |
| BMNR | flips (eff 0.32, 6 flips/30d); rule-based capture -39%/yr; Aster volume $7k | 145 | -39 |
| SQQQ | rule-based capture -36%/yr; spike-driven (79% of carry in 5% of hours) | 130 | -36 |
| URNM | rule-based capture -26%/yr; Aster volume $6k | 118 | -26 |
| MINIMAX | flips (eff 0.14, 26 flips/30d); rule-based capture -82%/yr | 115 | -82 |
| LIT | flips (eff 0.07, 3 flips/30d); rule-based capture -12%/yr | 87 | -12 |
| CC | rule-based capture -6%/yr; Aster volume $13k | 86 | -6 |
| MSTR | rule-based capture -24%/yr | 85 | -24 |
| LINEA | rule-based capture -5%/yr; Aster volume $2k | 85 | -5 |
| IREN | rule-based capture -20%/yr; Aster volume $22k | 85 | -20 |
| BERA | flips (eff 0.10, 15 flips/30d); rule-based capture -38%/yr; Aster volume $21k | 85 | -38 |
| EWT | rule-based capture -46%/yr; spike-driven (69% of carry in 5% of hours); Aster volume $3k | 81 | -46 |
| HD | flips (eff 0.26, 8 flips/30d); rule-based capture -33%/yr; Aster volume $3k | 81 | -33 |

## Best 25 by rule-based capture

| pair | side | mean %/yr | capture %/yr | eff | days right | flips/30d | top5% | peak 24h %/yr | last 24h %/yr | Aster int | Aster vol | GRVT vol |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BCH | L.Ast/S.GRVT | 13 | +8 | 1.00 | 90% | 0 | 12% | 28 | -20 | 8h | $59k | $0k |
| PROVE | L.Ast/S.GRVT | 25 | +8 | 1.00 | 100% | 0 | 20% | 69 | -18 | 4h | $15k | $457k |
| JUP | L.Ast/S.GRVT | 18 | +7 | 0.93 | 100% | 2 | 15% | 53 | -53 | 4h | $32k | $3,445k |
| DOGE | L.Ast/S.GRVT | 9 | +3 | 1.00 | 100% | 0 | 10% | 17 | -8 | 8h | $14,178k | $2,946k |
| KAITO | L.Ast/S.GRVT | 15 | +1 | 0.97 | 83% | 4 | 21% | 61 | -10 | 4h | $1k | $2,034k |
| MEGA | S.Ast/L.GRVT | 0 | +0 | 0.00 | 0% | 0 | 0% | 0 | +0 | 4h | $2k | $445k |
| OPENAI | S.Ast/L.GRVT | 0 | +0 | 0.00 | 0% | 0 | 0% | 0 | +0 | 8h | $7k | $119k |
| ASTER | S.Ast/L.GRVT | 28 | -2 | 0.86 | 79% | 5 | 44% | 244 | -3 | 4h | $8,377k | $3,482k |
| ONDO | S.Ast/L.GRVT | 7 | -3 | 0.94 | 97% | 2 | 16% | 21 | +21 | 4h | $91k | $963k |
| SOXL | L.Ast/S.GRVT | 16 | -4 | 0.99 | 93% | 2 | 25% | 71 | +0 | 8h | $11,425k | $165k |
| POL | S.Ast/L.GRVT | 6 | -4 | 0.52 | 83% | 3 | 19% | 31 | +15 | 4h | $16k | $2,656k |
| IWM | S.Ast/L.GRVT | 1 | -4 | 1.00 | 7% | 0 | 100% | 17 | +0 | 8h | $1k | $103k |
| LINEA | L.Ast/S.GRVT | 19 | -5 | 0.98 | 76% | 2 | 23% | 85 | -50 | 4h | $2k | $465k |
| CRV | S.Ast/L.GRVT | 9 | -5 | 1.00 | 86% | 0 | 15% | 27 | +0 | 8h | $0k | $391k |
| CC | L.Ast/S.GRVT | 27 | -6 | 0.73 | 69% | 10 | 15% | 86 | -80 | 4h | $13k | $451k |
| VIRTUAL | S.Ast/L.GRVT | 0 | -6 | 0.05 | 66% | 5 | 24% | 27 | -12 | 4h | $1k | $701k |
| CSCO | S.Ast/L.GRVT | 1 | -9 | 1.00 | 3% | 0 | 100% | 19 | +19 | 8h | $0k | $147k |
| LLY | S.Ast/L.GRVT | 0 | -9 | 1.00 | 14% | 0 | 100% | 6 | +0 | 8h | $0k | $102k |
| FARTCOIN | S.Ast/L.GRVT | 0 | -10 | 0.96 | 7% | 2 | 100% | 7 | +7 | 4h | $7k | $2,697k |
| LTC | L.Ast/S.GRVT | 10 | -10 | 0.98 | 100% | 2 | 18% | 32 | -8 | 8h | $337k | $2,136k |
| AAPL | L.Ast/S.GRVT | 0 | -10 | 0.08 | 7% | 1 | 100% | 2 | +0 | 8h | $39k | $342k |
| OP | S.Ast/L.GRVT | 7 | -11 | 0.59 | 90% | 3 | 17% | 30 | -27 | 8h | $37k | $4,799k |
| NATGAS | S.Ast/L.GRVT | 1 | -12 | 0.32 | 24% | 3 | 68% | 31 | +5 | 4h | $1,275k | $235k |
| KSHIB | L.Ast/S.GRVT | 3 | -12 | 0.38 | 59% | 3 | 28% | 31 | +1 | 8h | $29k | $842k |
| LIT | S.Ast/L.GRVT | 1 | -12 | 0.07 | 66% | 3 | 34% | 87 | +0 | 4h | $1,139k | $1,571k |

## Names you've traded

| pair | side | mean %/yr | capture %/yr | eff | days right | flips/30d | top5% | peak 24h %/yr | last 24h %/yr | Aster int | Aster vol | GRVT vol |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| CC | L.Ast/S.GRVT | 27 | -6 | 0.73 | 69% | 10 | 15% | 86 | -80 | 4h | $13k | $451k |
