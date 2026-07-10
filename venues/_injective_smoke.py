import sys
sys.path.insert(0, "/root/hl-bot/venues")
from injective import InjectiveAdapter
from base import vet

g = InjectiveAdapter()
print("equity markets present:", sorted({t for t in g._markets().values()
      if t in {"NVDA","TSLA","AAPL","MSFT","AMZN","META","GOOGL","MSTR","COIN","HOOD","XAU","XAG"}}))
sids = g.get_addresses(limit=80)
print("Injective trader subaccounts harvested:", len(sids))
shown = 0
for s in sids:
    r = vet(g, s)
    m = r.get("metrics")
    if m is None and r["verdict"] == "INSUFFICIENT":
        continue
    print(f"\n{s[:12]} -> {r['verdict']}  cscore={r.get('cscore')}")
    if m:
        print(f"   n_closed={m['n_closed']} wr={m['wr']}% realized=${m['realized']:,} "
              f"conc={m['concentration']} maxdd={m['maxdd_ratio']} payoff={m['payoff']} "
              f"medhold={m['median_hold_h']}h recency={m['recency_d']}d taker={m['taker_frac']}")
        print(f"   coins={r.get('coins')[:8]} variational={r.get('variational')} flags={r.get('flags')}")
    shown += 1
    if shown >= 6:
        break
print(f"\nvetted {shown} Injective traders end-to-end via the same gates.")
