# BTC trend + vol targeting: robustness grid (information only)

Sharpe / return / max DD per window. Config 1 = SMA 200 / vol 30.

| variant | IS Sharpe | IS return | IS max DD | IS round trips | OOS Sharpe | OOS return | OOS max DD | OOS round trips |
|---|---|---|---|---|---|---|---|---|
| SMA 150 / vol 20 | 1.19 | +280% | 32% | 16 | 0.73 | +65% | 24% | 15 |
| SMA 150 / vol 30 | 1.20 | +283% | 31% | 16 | 0.70 | +61% | 25% | 15 |
| SMA 150 / vol 60 | 1.38 | +386% | 28% | 16 | 0.64 | +53% | 26% | 15 |
| SMA 200 / vol 20 | 1.02 | +204% | 45% | 14 | 0.67 | +59% | 25% | 15 |
| SMA 200 / vol 30 | 1.00 | +195% | 46% | 14 | 0.67 | +59% | 25% | 15 |
| SMA 200 / vol 60 | 1.18 | +269% | 42% | 14 | 0.59 | +48% | 27% | 15 |
| SMA 250 / vol 20 | 0.97 | +189% | 45% | 19 | 0.49 | +36% | 32% | 14 |
| SMA 250 / vol 30 | 0.96 | +184% | 44% | 19 | 0.52 | +39% | 29% | 14 |
| SMA 250 / vol 60 | 1.12 | +249% | 43% | 19 | 0.40 | +26% | 30% | 14 |
| ensemble SMA 150/200/250, vol 30 | 1.09 | +226% | 39% | 21 | 0.66 | +55% | 24% | 17 |
| BTC hold | 1.00 | +488% | 77% | - | 0.48 | +41% | 53% | - |
