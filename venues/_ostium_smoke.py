import sys
sys.path.insert(0, "/root/hl-bot/venues")
from ostium import OstiumAdapter
from base import vet

g = OstiumAdapter()
addrs = g.get_addresses(limit=60)
print("Ostium trader addrs harvested:", len(addrs))
# vet the top-volume traders until we find ones with enough history; show real verdicts
shown = 0
for a in addrs:
    r = vet(g, a)
    m = r.get("metrics")
    if m is None and r["verdict"] == "INSUFFICIENT":
        continue          # too few round-trips; keep looking for vettable ones
    print(f"\n{a[:10]} -> {r['verdict']}  cscore={r.get('cscore')}")
    if m:
        print(f"   n_closed={m['n_closed']} wr={m['wr']}% realized=${m['realized']:,} "
              f"conc={m['concentration']} maxdd={m['maxdd_ratio']} payoff={m['payoff']} "
              f"medhold={m['median_hold_h']}h recency={m['recency_d']}d")
        print(f"   top_coin={r.get('top_coin')} coins={r.get('coins')[:8]}")
        print(f"   variational={r.get('variational')}  flags={r.get('flags')}")
    shown += 1
    if shown >= 6:
        break
print(f"\nvetted {shown} Ostium traders with sufficient history (end-to-end via the same gates).")
