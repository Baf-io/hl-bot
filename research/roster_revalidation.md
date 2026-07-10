# Roster re-validation through the unified guard (`venues/guard.py`)

_Source: `research/copyable_db.jsonl` (24 entries) re-run through `guard.guard_record()`.
Read-only — the roster file was NOT modified (md5 verified identical before/after)._

## Strict HANDOFF thresholds enforced (on top of `base.vet` CLEAN/WATCH)
| gate | threshold | source |
|---|---|---|
| win rate | `wr >= 50` | HANDOFF #3 |
| profit factor | `profit_factor >= 1.3` (payoff used as documented proxy when `profit_factor` absent) | HANDOFF #3 |
| max drawdown | `maxdd_ratio <= 0.15` (built-in `gates()` only rejects > 0.40) | HANDOFF #6 |
| median hold | `>= 5 min`; reject `ultra-scalp`(<5m) + `sub-min` tiers | HANDOFF #4 |
| taker | `taker_frac >= 0.5` (None => synthetic/unknown => treated as taker, matches `eligible()`) | HANDOFF #5 |
| recency | reject if last trade `> 14d` ago | trust-core stale gate, surfaced strict |
| WR stability | reject if `wr_thirds[0] - wr_thirds[2] >= 25` | HANDOFF (WR-thirds collapse) |
| liquidations | reject if `liq_rate > 0.20` or `n_liq >= 5` (only when venue exposes `count_liquidations`) | HANDOFF #1 |
| Omni | `variational[]` non-empty after `norm()` (ALIAS: WTI/BRENT→CL, NDX→QQQ, HG→COPPER, UNG→NATGAS) | HANDOFF #1 |

`clip_mult` rule (from `scan_okx.clip_mult`): 3.0 / 1.5 / 1.0 / 0.5 / 0.0 by liquidation discipline.
**Safety override:** when liquidation data is UNKNOWN (venue has no `count_liquidations`, e.g. HL,
or a roster row carries no `n_liq`), clip_mult is **capped at 1.0** — never size up without
on-chain liquidation proof (HANDOFF: "don't size up on hope").

## Result: 21 PASS / 3 FAIL

### FAIL (3) — all fail the NEW strict gates; all already `clip_mult: 0.0` (dropped) in the live roster
| addr | venue | verdict | wr | maxDD | payoff | hold | strict fail |
|---|---|---|---|---|---|---|---|
| `0xf35aad55c9` | ostium | CLEAN | 46 | 0.14 | 2.71 | 10.2h | **wr 46% < 50** |
| `0x6e97c25326` | ostium | CLEAN | 41 | 0.19 | 4.30 | 36.7h | **wr 41% < 50** + **maxdd 0.19 > 0.15** (the 0.15–0.40 band) |
| `0xf17de447fd` | hl | CLEAN | 44 | 0.09 | 6.37 | 82.7h | **wr 44% < 50** |

All three are low-WR / high-payoff "let winners run" books. The built-in `gates()` passed them
(no WR floor, DD cap at 0.40). The HANDOFF WR≥50 floor + DD≤0.15 cap correctly catches them — and
they were **already dropped** (clip_mult 0.0), so the operator already excluded them from trading;
guard now records the explicit machine-checkable reason. `0x6e97c25326` is the only member in the
flagged **maxDD 0.15–0.40 band** (0.19).

### PASS (21)
All 21 pass every strict gate. Because no roster row carries `taker_frac` (Ostium synthetic =>
treated as taker), `profit_factor` (payoff used as proxy; all ≥1.79 » 1.3), `recency_d`, or
`wr_thirds`, those gates are non-binding on the current roster — they will bind on future scans
that DO carry the fields. Every PASS lands at `clip_mult = 1.0` here because the roster rows carry
no `n_liq` (liquidation discipline unproven => safety-capped at 1.0). To restore the higher 1.5/3.0
clips the live roster shows, a re-scan must attach on-chain `n_liq`/`liq_rate` (Ostium subgraph
`orderAction`) so `count_liquidations` can prove zero-liq discipline.

## Operator decision needed
Cull vs grandfather the 3 FAILs. All three are already `clip_mult 0.0` (not traded), so culling
is cosmetic — but they now carry a hard strict-fail reason, so removing them from
`copyable_db.jsonl` keeps the roster honest. Recommend **cull** `0x6e97c25326` (fails two gates,
maxDD in the danger band) and `0xf35aad55c9` / `0xf17de447fd` (sub-50 WR with our own stop bracket
= net-negative per the HANDOFF execution note).

## Notes on derived/absent metrics (no fabrication)
- **`profit_factor`** is NOT in `forensic_core` output nor on the roster rows. Per HANDOFF it's
  `gross_profit/gross_loss`. guard does NOT invent it: when absent it uses `payoff` (avg-win/avg-loss,
  which IS in forensic_core) as a documented proxy and labels the flag "(pf proxy; no profit_factor
  in record)". Every roster payoff is ≥1.79, far above 1.3, so the proxy binds on none of them.
- **`taker_frac`/`recency_d`/`wr_thirds`** are absent on Ostium roster rows; guard treats absent
  taker as "taker" (matches `rank_survivors.eligible`) and skips recency/WR-thirds when null rather
  than guessing.
