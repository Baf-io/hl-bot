#!/usr/bin/env python3
"""Finalize roster_additions_proposed.jsonl:
 - Ostium adds: from remap.py run, but apply the STRICTER lets-run rule
   (reject when Liquidation count >= StopLoss count = rides losers past stops).
 - HL v2_2 adds: re-mapped against full universe, passing HANDOFF metric gates.
   No on-chain Ostium Liquidation action for HL -> discipline proxied by maxDD<=0.15 +
   payoff; conservative clip_mult (cap 1.0, never >1 without on-chain liq proof).
Dedup vs live copyable_db.jsonl (lowercase). Writes the final proposed file."""
import json, sys
sys.path.insert(0, "/root/hl-bot/venues")
from remap import to_omni, count_liquidations

RESEARCH = "/root/hl-bot/research"
existing = {json.loads(l)["addr"].lower() for l in open(f"{RESEARCH}/copyable_db.jsonl")}

final = []

# ---- OSTIUM candidates (from the remap.py output file) + stricter lets-run rule ----
ost_pre = [json.loads(l) for l in open(f"{RESEARCH}/roster_additions_proposed.jsonl")]
for p in ost_pre:
    li = count_liquidations(p["addr"])
    liq, sl = li["liq"], li["stoploss"]
    # STRICTER #1 filter: liquidations must NOT exceed stop-loss exits (else = lets-run)
    if liq > 0 and liq >= max(sl, 1):
        p["_REJECT"] = "lets-run: liq(%d) >= stoploss(%d)" % (liq, sl)
        continue
    out = {k: v for k, v in p.items() if not k.startswith("_")}
    final.append((out, {"liq": liq, "sl": sl, "pf": li["profit_factor"]}))

# ---- HL v2_2 candidates ----
def hl_tier(mh):
    if mh is None: return "unknown"
    if mh >= 4: return "swing"
    if mh >= 0.5: return "intraday"
    if mh >= 0.083: return "scalp"
    return "sub-min"

for r in (json.loads(l) for l in open(f"{RESEARCH}/scan_v2_2_survivors.jsonl")):
    addr = r["addr"].lower()
    mm = r.get("metrics") or {}
    coins = [c["coin"] for c in (r.get("top_coins") or [])]
    omni = sorted({x for x in (to_omni(c) for c in coins) if x})
    wr = mm.get("wr"); mh = mm.get("median_hold_h"); dd = mm.get("maxdd_ratio")
    payoff = mm.get("payoff"); realized = mm.get("realized")
    taker = (mm.get("taker_pct") or 100) / 100.0
    gate_ok = (bool(omni) and (wr or 0) >= 50 and (realized or 0) > 0 and mh is not None
               and mh >= 0.083 and taker >= 0.5 and (dd if dd is not None else 1) <= 0.15
               and (payoff or 0) >= 1.3)
    if not gate_ok:
        continue
    if addr in existing:
        continue
    # conservative clip (no on-chain liq proof for HL): cap at 1.0, scale by quality
    if wr >= 70 and payoff >= 4 and dd <= 0.05:
        cm = 1.0
    elif wr >= 60 and payoff >= 1.5:
        cm = 1.0
    else:
        cm = 0.5
    # sl_pct: v2_2 has no p75_loss; clamp a conservative default (avg_loss/avg_win unavailable
    # as %), use 4% default per HANDOFF bracket guidance.
    sl_pct = 0.04
    top = coins[0] if coins else None
    top_omni = to_omni(top) if top else (omni[0] if omni else None)
    out = {"addr": addr, "venue": "hl", "verdict": r.get("verdict") or "CLEAN",
           "cscore": round(mm.get("cscore") or 0, 1), "tier": hl_tier(mh),
           "variational": omni, "top_coin": top_omni, "median_hold_h": round(mh, 2),
           "maxdd_ratio": dd, "wr": wr, "n_closed": mm.get("n_closed"),
           "payoff": payoff, "realized": realized, "p75_loss_pct": sl_pct,
           "sl_pct": sl_pct, "clip_mult": cm}
    final.append((out, {"liq": "n/a(HL)", "sl": "n/a", "pf": round(payoff, 2)}))

# ---- write final ----
out_fp = f"{RESEARCH}/roster_additions_proposed.jsonl"
with open(out_fp, "w") as f:
    for out, _ in final:
        f.write(json.dumps(out) + "\n")

print("FINAL proposed additions: %d -> %s\n" % (len(final), out_fp))
print("| addr | venue | tier | hold_h | wr | payoff | liq | sl | clip | omni markets |")
print("|---|---|---|---|---|---|---|---|---|---|")
for out, meta in final:
    print("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
        out["addr"][:12], out["venue"], out["tier"], out["median_hold_h"], out["wr"],
        out["payoff"], meta["liq"], meta["sl"], out["clip_mult"], ",".join(out["variational"])))
