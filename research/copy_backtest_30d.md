# Copy-Lag Backtest — 30d, realistic browser-exec copy

_Generated 2026-07-10 06:16 UTC. 4 roster traders, lags 30/60/120s (headline 60s), taker RT fee 0.09%, OUR fixed SL from roster (never-widen)._

**Method** — per trade: detect his OPEN `LAG`s late, enter at market THEN; exit at the FIRST of {his close +LAG at that price, OUR stop touched along the path}. One entry per episode (mirror direction, not his adds). Returns are unlevered directional price-move %, equal-weighted, capture = ours/his on the same trades.

**Price oracle** — HL traders: `candleSnapshot` 1m (exact lag) + 15m fallback (real prices). Ostium traders: the trader's OWN fill series, linearly interpolated (Ostium subgraph prices are on an internal scale that won't reconcile to Pyth/HL — using his own fills keeps the %-move scale-consistent). **Ostium rows are therefore APPROXIMATE** (`price_src=fill-interp`): the lagged price and the intra-trade stop-touch are interpolated/observed only at his fill points, so Ostium stop-out rates are a LOWER bound (we only see a stop if one of his own fills pierced it).

## Ranked table

| # | addr | venue | tier | n | cap@30s | cap@60s | cap@120s | WR60 | maxDD60 | stopout60 | verdict | note |
|---|------|-------|------|---|---------|---------|----------|------|---------|-----------|---------|------|
| 1 | `0x1169a721` | hl | swing | 75 | 0.587 | **0.524** | 0.306 | 55% | -15.13% | 0.108 | KEEP | real +28% cap 0.52 SO 11% |
| 2 | `0xd1216b0e` | ostium | intraday | 44 | n/a | **n/a** | n/a | 16% | -18.31% | 0.023 | DROP | trader net-negative over window (-2%) — no edge to copy |
| 3 | `0xe8a6be0d` | ostium | swing | 25 | n/a | **n/a** | n/a | 36% | -30.91% | 0.08 | DROP | trader net-negative over window (-38%) — no edge to copy |

### No-data / skipped
- `0x5d9d19a3e5` hl — no episodes in window

## REALISTIC BEST shortlist (KEEP — what we'd actually copy)

| addr | venue | tier | n | real@60s | cap@60s | stopout60 | hold_h |
|------|-------|------|---|----------|---------|-----------|--------|
| `0x1169a721` | hl | swing | 75 | 27.92% | 0.524 | 0.108 | 20.3 |

## DECAY-under-lag (re-arm EXCLUSIONS — copyable on paper, not for us)

| addr | venue | tier | n | real@60s | cap@60s | stopout60 | why dropped |
|------|-------|------|---|----------|---------|-----------|-------------|
| `0xd1216b0e` | ostium | intraday | 44 | -12.77% | n/a | 0.023 | trader net-negative over window (-2%) — no edge to copy |
| `0xe8a6be0d` | ostium | swing | 25 | -23.46% | n/a | 0.08 | trader net-negative over window (-38%) — no edge to copy |

## Lag-decay finding (capture by tier, 30->60->120s)

| tier | n_traders | median cap@30s | median cap@60s | median cap@120s | median stopout60 |
|------|-----------|----------------|----------------|-----------------|------------------|
| swing | 1 | 0.59 | 0.52 | 0.31 | 0.09 |
