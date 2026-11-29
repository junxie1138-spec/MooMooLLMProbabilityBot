# S19 horizon measurement — 2-bar vs 4-bar (PRD §6.1, plan S3)

Generated: 2026-11-25T10:45:48.711703Z

History cap: 370 bars. Base-rate gates: min 60 independent windows / 16 distinct days.

| Horizon | Tickers | Accepted (cost floor) | Independent windows | Days |
| --- | --- | --- | --- | --- |
| 2 bars (30m) | 72 | 72 | 21294 | 34 |
| 4 bars (60m) | 72 | 72 | 10647 | 34 |

**Recommendation:** horizon 2 bars (30m) has the most independent windows (21294) over 34 days and clears the base-rate gates (min 60 windows / 16 days).

## 2-bar detail

| Ticker | Status | Valid windows | Independent | Days | Stop / target (bp) | Excluded |
| --- | --- | --- | --- | --- | --- | --- |
| AAPL | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| ABBV | measured | 340 | 170 | 15 | 100.0 / 150.0 | cross_close:30, overlap:170 |
| ADI | measured | 388 | 194 | 17 | 168.6 / 252.9 | cross_close:34, overlap:194 |
| AMAT | measured | 776 | 388 | 34 | 178.3 / 267.4 | cross_close:68, overlap:388 |
| AMD | measured | 776 | 388 | 34 | 258.0 / 387.0 | cross_close:68, overlap:388 |
| AMZN | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| ANT | measured | 96 | 48 | 4 | 300.0 / 450.0 | cross_close:8, overlap:48 |
| ARM | measured | 340 | 170 | 15 | 227.6 / 341.4 | cross_close:30, overlap:170 |
| ASML | measured | 776 | 388 | 34 | 112.1 / 168.1 | cross_close:68, overlap:388 |
| AVGO | measured | 776 | 388 | 34 | 160.5 / 240.7 | cross_close:68, overlap:388 |
| BRK.B | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| CAT | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| COIN | measured | 340 | 170 | 15 | 178.1 / 267.1 | cross_close:30, overlap:170 |
| COST | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| CRWD | measured | 388 | 194 | 17 | 178.7 / 268.1 | cross_close:34, overlap:194 |
| CSCO | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| CVX | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| DDOG | measured | 340 | 170 | 15 | 160.0 / 239.9 | cross_close:30, overlap:170 |
| DELL | measured | 776 | 388 | 34 | 235.4 / 353.1 | cross_close:68, overlap:388 |
| DIA | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| GEV | measured | 776 | 388 | 34 | 142.1 / 213.2 | cross_close:68, overlap:388 |
| GOOG | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| GOOGL | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| GS | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| HD | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| INTC | measured | 776 | 388 | 34 | 190.1 / 285.1 | cross_close:68, overlap:388 |
| IWM | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| JNJ | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| JPM | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| KLAC | measured | 388 | 194 | 17 | 180.1 / 270.1 | cross_close:34, overlap:194 |
| KO | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| LLY | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| LRCX | measured | 776 | 388 | 34 | 178.4 / 267.6 | cross_close:68, overlap:388 |
| MA | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| MCD | measured | 340 | 170 | 15 | 100.0 / 150.0 | cross_close:30, overlap:170 |
| META | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| MRK | measured | 340 | 170 | 15 | 100.0 / 150.0 | cross_close:30, overlap:170 |
| MRVL | measured | 776 | 388 | 34 | 233.6 / 350.5 | cross_close:68, overlap:388 |
| MSFT | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| MU | measured | 776 | 388 | 34 | 215.8 / 323.6 | cross_close:68, overlap:388 |
| NEE | measured | 340 | 170 | 15 | 100.0 / 150.0 | cross_close:30, overlap:170 |
| NET | measured | 340 | 170 | 15 | 181.0 / 271.5 | cross_close:30, overlap:170 |
| NFLX | measured | 388 | 194 | 17 | 100.0 / 150.0 | cross_close:34, overlap:194 |
| NVDA | measured | 776 | 388 | 34 | 166.2 / 249.2 | cross_close:68, overlap:388 |
| ORCL | measured | 776 | 388 | 34 | 147.0 / 220.5 | cross_close:68, overlap:388 |
| PANW | measured | 776 | 388 | 34 | 141.9 / 212.8 | cross_close:68, overlap:388 |
| PEP | measured | 340 | 170 | 15 | 100.0 / 150.0 | cross_close:30, overlap:170 |
| PG | measured | 340 | 170 | 15 | 100.0 / 150.0 | cross_close:30, overlap:170 |
| PLTR | measured | 776 | 388 | 34 | 123.7 / 185.5 | cross_close:68, overlap:388 |
| QCOM | measured | 388 | 194 | 17 | 145.4 / 218.1 | cross_close:34, overlap:194 |
| QQQ | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| SHOP | measured | 340 | 170 | 15 | 134.0 / 201.0 | cross_close:30, overlap:170 |
| SKHY | measured | 388 | 194 | 17 | 184.0 / 275.9 | cross_close:34, overlap:194 |
| SMCI | measured | 340 | 170 | 15 | 230.1 / 345.2 | cross_close:30, overlap:170 |
| SNDK | measured | 776 | 388 | 34 | 300.0 / 450.0 | cross_close:68, overlap:388 |
| SOXL | measured | 776 | 388 | 34 | 300.0 / 450.0 | cross_close:68, overlap:388 |
| SPCX | measured | 776 | 388 | 34 | 155.1 / 232.6 | cross_close:68, overlap:388 |
| SPY | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| STX | measured | 388 | 194 | 17 | 211.3 / 316.9 | cross_close:34, overlap:194 |
| TECL | measured | 388 | 194 | 17 | 300.0 / 450.0 | cross_close:34, overlap:194 |
| TNA | measured | 388 | 194 | 17 | 145.7 / 218.5 | cross_close:34, overlap:194 |
| TQQQ | measured | 776 | 388 | 34 | 243.8 / 365.7 | cross_close:68, overlap:388 |
| TSLA | measured | 776 | 388 | 34 | 108.1 / 162.1 | cross_close:68, overlap:388 |
| TSM | measured | 776 | 388 | 34 | 125.8 / 188.8 | cross_close:68, overlap:388 |
| TXN | measured | 388 | 194 | 17 | 142.6 / 213.9 | cross_close:34, overlap:194 |
| UNH | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| UPRO | measured | 776 | 388 | 34 | 150.5 / 225.7 | cross_close:68, overlap:388 |
| V | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| VTI | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| WDC | measured | 388 | 194 | 17 | 198.1 / 297.2 | cross_close:34, overlap:194 |
| WMT | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |
| XOM | measured | 776 | 388 | 34 | 100.0 / 150.0 | cross_close:68, overlap:388 |

## 4-bar detail

| Ticker | Status | Valid windows | Independent | Days | Stop / target (bp) | Excluded |
| --- | --- | --- | --- | --- | --- | --- |
| AAPL | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| ABBV | measured | 310 | 85 | 15 | 100.0 / 150.0 | cross_close:60, overlap:225 |
| ADI | measured | 354 | 97 | 17 | 168.6 / 252.9 | cross_close:68, overlap:257 |
| AMAT | measured | 708 | 194 | 34 | 178.3 / 267.4 | cross_close:136, overlap:514 |
| AMD | measured | 708 | 194 | 34 | 258.0 / 387.0 | cross_close:136, overlap:514 |
| AMZN | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| ANT | measured | 88 | 24 | 4 | 300.0 / 450.0 | cross_close:16, overlap:64 |
| ARM | measured | 310 | 85 | 15 | 227.6 / 341.4 | cross_close:60, overlap:225 |
| ASML | measured | 708 | 194 | 34 | 112.1 / 168.1 | cross_close:136, overlap:514 |
| AVGO | measured | 708 | 194 | 34 | 160.5 / 240.7 | cross_close:136, overlap:514 |
| BRK.B | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| CAT | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| COIN | measured | 310 | 85 | 15 | 178.1 / 267.1 | cross_close:60, overlap:225 |
| COST | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| CRWD | measured | 354 | 97 | 17 | 178.7 / 268.1 | cross_close:68, overlap:257 |
| CSCO | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| CVX | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| DDOG | measured | 310 | 85 | 15 | 160.0 / 239.9 | cross_close:60, overlap:225 |
| DELL | measured | 708 | 194 | 34 | 235.4 / 353.1 | cross_close:136, overlap:514 |
| DIA | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| GEV | measured | 708 | 194 | 34 | 142.1 / 213.2 | cross_close:136, overlap:514 |
| GOOG | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| GOOGL | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| GS | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| HD | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| INTC | measured | 708 | 194 | 34 | 190.1 / 285.1 | cross_close:136, overlap:514 |
| IWM | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| JNJ | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| JPM | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| KLAC | measured | 354 | 97 | 17 | 180.1 / 270.1 | cross_close:68, overlap:257 |
| KO | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| LLY | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| LRCX | measured | 708 | 194 | 34 | 178.4 / 267.6 | cross_close:136, overlap:514 |
| MA | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| MCD | measured | 310 | 85 | 15 | 100.0 / 150.0 | cross_close:60, overlap:225 |
| META | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| MRK | measured | 310 | 85 | 15 | 100.0 / 150.0 | cross_close:60, overlap:225 |
| MRVL | measured | 708 | 194 | 34 | 233.6 / 350.5 | cross_close:136, overlap:514 |
| MSFT | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| MU | measured | 708 | 194 | 34 | 215.8 / 323.6 | cross_close:136, overlap:514 |
| NEE | measured | 310 | 85 | 15 | 100.0 / 150.0 | cross_close:60, overlap:225 |
| NET | measured | 310 | 85 | 15 | 181.0 / 271.5 | cross_close:60, overlap:225 |
| NFLX | measured | 354 | 97 | 17 | 100.0 / 150.0 | cross_close:68, overlap:257 |
| NVDA | measured | 708 | 194 | 34 | 166.2 / 249.2 | cross_close:136, overlap:514 |
| ORCL | measured | 708 | 194 | 34 | 147.0 / 220.5 | cross_close:136, overlap:514 |
| PANW | measured | 708 | 194 | 34 | 141.9 / 212.8 | cross_close:136, overlap:514 |
| PEP | measured | 310 | 85 | 15 | 100.0 / 150.0 | cross_close:60, overlap:225 |
| PG | measured | 310 | 85 | 15 | 100.0 / 150.0 | cross_close:60, overlap:225 |
| PLTR | measured | 708 | 194 | 34 | 123.7 / 185.5 | cross_close:136, overlap:514 |
| QCOM | measured | 354 | 97 | 17 | 145.4 / 218.1 | cross_close:68, overlap:257 |
| QQQ | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| SHOP | measured | 310 | 85 | 15 | 134.0 / 201.0 | cross_close:60, overlap:225 |
| SKHY | measured | 354 | 97 | 17 | 184.0 / 275.9 | cross_close:68, overlap:257 |
| SMCI | measured | 310 | 85 | 15 | 230.1 / 345.2 | cross_close:60, overlap:225 |
| SNDK | measured | 708 | 194 | 34 | 300.0 / 450.0 | cross_close:136, overlap:514 |
| SOXL | measured | 708 | 194 | 34 | 300.0 / 450.0 | cross_close:136, overlap:514 |
| SPCX | measured | 708 | 194 | 34 | 155.1 / 232.6 | cross_close:136, overlap:514 |
| SPY | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| STX | measured | 354 | 97 | 17 | 211.3 / 316.9 | cross_close:68, overlap:257 |
| TECL | measured | 354 | 97 | 17 | 300.0 / 450.0 | cross_close:68, overlap:257 |
| TNA | measured | 354 | 97 | 17 | 145.7 / 218.5 | cross_close:68, overlap:257 |
| TQQQ | measured | 708 | 194 | 34 | 243.8 / 365.7 | cross_close:136, overlap:514 |
| TSLA | measured | 708 | 194 | 34 | 108.1 / 162.1 | cross_close:136, overlap:514 |
| TSM | measured | 708 | 194 | 34 | 125.8 / 188.8 | cross_close:136, overlap:514 |
| TXN | measured | 354 | 97 | 17 | 142.6 / 213.9 | cross_close:68, overlap:257 |
| UNH | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| UPRO | measured | 708 | 194 | 34 | 150.5 / 225.7 | cross_close:136, overlap:514 |
| V | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| VTI | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| WDC | measured | 354 | 97 | 17 | 198.1 / 297.2 | cross_close:68, overlap:257 |
| WMT | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
| XOM | measured | 708 | 194 | 34 | 100.0 / 150.0 | cross_close:136, overlap:514 |
