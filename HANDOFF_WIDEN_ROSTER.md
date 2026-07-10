# HANDOFF — widen the copy-trader roster (for the scanner agent)

Your job: **find more copy-trader candidates** and add them to the live roster so the bot has a
deeper bench per market. The live bot reads the roster every cycle, so good additions trade
within minutes. Below is the **hard spec** a candidate must meet for OUR setup, learned the
expensive way. Stick to it — a trader that looks great on a leaderboard but violates these will
bleed us.

## How the bot uses a candidate (context)
- We mirror each trader's **fresh entries** (flat→position) on **omni.variational.io** via a
  browser executor (Variational has no API). One Omni account, **ONE position per market** — many
  traders can share a market; whoever's fastest claims each flat cycle (FREQ-RACE).
- We put **OUR OWN stop+TP bracket** on every copy (from the trader's `p75_loss`, clamped 0.5–10%).
  So we never ride anyone to liquidation — but that also means **we eat the stop on losers the
  trader rides back to breakeven.** => copying "lets-run" traders is net-negative for us.
- Execution has **lag** (browser, a few seconds) → we enter/exit slightly after the lead.

## HARD requirements (a candidate MUST pass ALL)
1. **Trades markets LISTED ON OMNI.** Pull the live list (market picker `/perpetual/<SYM>` hrefs:
   BTC ETH SOL HYPE BNB LINK XAU XAG CL US500 QQQ NVDA TSLA + niche equities BZ COIN MSTR MU INTC
   MRVL SOXL CRCL SPCX EWY EWJ XPD DRAM SNDK CBRS US30…). A trader whose book is mostly NOT on Omni
   is useless. (Confirmed NOT on Omni: MSFT AAPL AMZN META TON.)
2. **Cuts losses — low/zero LIQUIDATIONS.** THE #1 filter. Count on-chain `orderAction` exits:
   high `Liquidation` count or `StopLoss==0` = "lets-run" = REJECT, even at 97% win rate. The
   roster's `maxdd_ratio` field MISSES liquidations — you MUST count liquidations on-chain.
   Prefer traders that exit losers via `StopLoss`/`Close`, not `Liquidation`.
3. **wr ≥ 50%**, **profit_factor ≥ 1.3**, **realized PnL > 0** (net positive on RAW round-trips,
   not the displayed win-ratio).
4. **Lag-survivable tier:** median hold ≥ ~5 min. swing/intraday/scalp OK; **REJECT ultra-scalp
   (<5min) and sub-min** — browser lag eats their edge (we'd enter after they've flipped).
5. **TAKER, not maker:** `taker_frac ≥ 0.5`. Maker/limit strategies don't copy (we cross spread).
6. **maxDD ≤ ~0.15** AND (because the field misses liqs) **0 or very few liquidations**.

## Output — append to the live roster
File: **`/root/hl-bot/research/copyable_db.jsonl`** (the bot reads this every cycle).
One JSON object per line, this schema:
```json
{"addr":"0x..","venue":"ostium","verdict":"CLEAN","cscore":78.0,"tier":"intraday",
 "variational":["BTC","ETH","XAU"],"top_coin":"ETH","median_hold_h":3.9,"maxdd_ratio":0.0,
 "wr":85,"n_closed":120,"payoff":6.0,"realized":40000,"p75_loss_pct":0.04,"sl_pct":0.04,
 "clip_mult":1.0}
```
- `variational` = ONLY the trader's markets that exist on Omni.
- `sl_pct` = clamp(p75_loss, 0.5%, 10%) — our per-copy stop.
- `clip_mult` = per-trader size multiplier (see below). DON'T omit it.
- Dedup by `addr` (lowercase). Don't duplicate addresses already in the file.

## clip_mult (per-trader sizing — capital goes to the disciplined)
Set from on-chain discipline (see `clipmult_setup.py` for the exact rule):
- **3.0** — 0 liquidations + wr≥70 + payoff≥4  (proven loss-cutters → $150 clips)
- **1.5** — 0 liquidations, weaker
- **1.0** — mostly stops (StopLoss-share≥0.7, liq-rate≤0.15, wr≥70)
- **0.5** — some stops
- **0.0** — chronic liquidators / wr<50 / maxDD≥0.12  → **DROPPED** (in roster but not traded)

## Tooling already here (`/root/hl-bot/`)
- `scan_multi.py <venue> <limit>` — harvest+trust-gate a venue → `research/scan_<venue>_survivors.jsonl`
  (venues: hl, ostium, gtrade, injective). Run with bigger limits for more candidates.
- `venues/*.py` — adapters (Ostium subgraph = richest: per-order timestamps + orderAction for the
  liquidation/stop discipline count). `forensic_core.py` = metrics from raw round-trips.
- `build_roster.py` — rebuild copyable_db from survivor pools with the gates above (no fill refetch).
- `clipmult_setup.py` — tag clip_mult from on-chain exits. **Re-run it after adding traders.**
- Survivor pools already on disk: `research/scan_*_survivors.jsonl` (more than the live roster — the
  friction gate culled them; loosen for volume, but NEVER promote chronic-liquidators).

## After you add traders
`build_roster.py` (or hand-append) → `clipmult_setup.py` → tell the operator to
`ssh lxc 'systemctl restart copy-trade'` (restart needed only for code changes; roster/clip_mult
data is re-read live each cycle). Kill switch: `touch /root/hl-bot/state/copy_bot.STOP`.

## DON'T
- Don't add ultra-scalp/sub-min, maker, or non-Omni-market traders.
- Don't add a high-win-rate trader without checking liquidations — that's the trap.
- Don't size up (clip_mult>1) anyone you haven't confirmed has near-zero liquidations.
- Bankroll is **$268** — small. Per-position is leveraged (10–20×); keep total exposure sane.

## PnL tracker + daily ntfy (if you're also doing the P&L/reporting)
- **Scorecard (done, auto-renews):** `/root/hl-bot/scorecard.py` — per-trader board off the roster
  + `copy_bot.db` copies. Run: `python3 /root/hl-bot/scorecard.py`. Its `pnl$`/`ourWR` columns
  light up automatically once a **`pnl` column** exists on the `copies` table.
- **Realized-PnL capture (TODO — the missing piece):** the ONLY trustworthy source is Omni's
  realized-trade history. DON'T infer exit price from the bot's close event — every copy carries
  OUR OWN SL/TP bracket that closes the position on Omni *independently*, so the bot's "close"
  (lead exit) fires after our bracket already closed us → wrong exit. Build: add a **`/history`
  endpoint to `serve.py` on the gaming-pc** (it owns the wallet browser, so no CDP conflict) that
  scrapes Omni's portfolio history (tabs are URL-param'd, `…/portfolio?tab=<x>`; discover the
  closed-trade/realized rows) → `{market, side, qty, entry, exit, realized_pnl, time}`. A
  reconciler matches each to a `copies` row (market + side + nearest-prior open ts) and writes
  `pnl`. **CDP gotcha:** `connect_over_cdp` contends with the live serve.py — do DOM discovery on
  a SEPARATE tab (`context.new_page()`), and NEVER `Get-Process python | Stop-Process` (kills the
  armed serve.py). Activating new serve.py code needs ONE armed-server restart (operator-run).
- **Daily ntfy:** `copy_bot` already pushes to ntfy topic **`bafscraper-1`** (the `NTFY` const). A
  daily cron that posts `scorecard.py` output (+ new-trader count) to that topic = the digest.

Live system detail + the full architecture: laptop memory `omni-executor-build` (gaming-pc) and
`/root/hl-bot/HANDOFF.md` (the original Omni-execution pivot). The clip_mult / discipline logic is
`clipmult_setup.py`; roster build is `build_roster.py`.
