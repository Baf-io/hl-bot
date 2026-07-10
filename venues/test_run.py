"""Dry test: for every CURRENT open position across the vetted roster, compute the exact order
the bot WOULD place (var-map, side, sizing at the real bankroll, per-trader SL/TP, min-notional).
Surfaces what fires vs what silently skips and WHY — the 'what breaks' pass."""
import sys, json
sys.path.insert(0, "/root/hl-bot/venues")
import copy_bot as cb
from ostium import OstiumAdapter

cands = {}
for l in open("/root/hl-bot/research/copyable_db.jsonl"):
    if l.strip():
        r = json.loads(l); cands[r["addr"].lower()] = r
ost = OstiumAdapter()
# CONCENTRATE: only the top COPY_LEADS by cscore are copied (mirror them fully)
leads = sorted(cands.values(), key=lambda x: -(x.get("cscore") or 0))
leads = [x for x in leads if (x.get("cscore") or 0) >= cb.CS_FLOOR][:cb.COPY_LEADS]
lead_addrs = {x["addr"].lower() for x in leads}
addrs = [x["addr"] for x in leads if x.get("venue") == "ostium"]
pos = ost.get_positions_many(addrs)

print(f"bankroll ${cb.BANKROLL} | LEADS {cb.COPY_LEADS} ({[a[:8] for a in lead_addrs]}) "
      f"| max_pos {cb.MAX_POS} | min ${cb.MIN_NOTIONAL}\n")
fire = skip = 0
for a, cs in pos.items():
    cand = cands.get(a)
    if not cand or a not in lead_addrs:
        continue
    for ap in cs["assetPositions"]:
        coin = ap["position"]["coin"]; szi = ap["position"]["szi"]
        d = "long" if szi > 0 else "short"
        cscore = cand.get("cscore", 0)
        var = ost.to_variational(coin)
        if cscore < cb.CS_FLOOR:
            print(f"  SKIP {a[:10]} {coin}: cs {cscore} < floor {cb.CS_FLOOR}"); skip += 1; continue
        if not var:
            print(f"  SKIP {a[:10]} {coin}: no Variational mapping"); skip += 1; continue
        sl = cand.get("sl_pct") or cb.SL_PCT
        risk, notional = cb.size(cand, sl)
        rr = min(max(cand.get("payoff") or 2.0, 1.0), 3.0)   # match copy_bot: R:R clamp [1,3]
        tp = round(sl * rr, 4)
        if notional < cb.MIN_NOTIONAL:
            print(f"  SKIP {a[:10]} {var} {d}: notional ${notional:.0f} < min ${cb.MIN_NOTIONAL} "
                  f"(wide SL {sl*100:.1f}%)"); skip += 1; continue
        notional = min(notional, cb.MAX_NOTIONAL)
        side = "buy" if d == "long" else "sell"
        print(f"  FIRE {a[:10]} cs{cscore} -> {var} {side} | risk {risk*100:.2f}% ${notional:.0f} "
              f"| SL {sl*100:.1f}% / TP {tp*100:.1f}%")
        fire += 1
print(f"\n=> would FIRE {fire} | SKIP {skip}  (max {cb.MAX_POS} concurrent enforced live)")
