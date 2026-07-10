import sys, json, collections
sys.path.insert(0, "/root/hl-bot/venues"); sys.path.insert(0, "/root/hl-bot/scripts"); sys.path.insert(0, "/root/hl-bot")
from pacifica import PacificaAdapter
from base import vet
from forensic_core import metrics_from_fills, trade_geometry
import time

ad = PacificaAdapter()
addrs = ad.get_addresses(limit=6)
print("pre-screened top addrs:", [a[:8] for a in addrs])

# per-account filtering proof: fills of two accounts must be disjoint by coin/time signature
sig = {}
for a in addrs[:2]:
    fl = ad.get_fills(a)
    sig[a] = (len(fl), fl[0]["time"] if fl else None, fl[-1]["time"] if fl else None)
    time.sleep(0.5)
print("per-acct signatures (n, first_t, last_t):")
for a, s in sig.items():
    print("  ", a[:8], s)
print("  -> distinct?", len(set(sig.values())) == len(sig))

now = int(time.time()*1000)
for a in addrs[:3]:
    print("="*70)
    print("ADDR", a)
    raw = ad._history(a)
    closes = [r for r in raw if (r.get("side") or "").startswith("close") and r.get("cause") not in ("settlement",)]
    opens = [r for r in raw if (r.get("side") or "").startswith("open")]
    print(f"  raw rows={len(raw)} opens={len(opens)} closes={len(closes)}")
    print(f"  raw close pnl sum (excl settlement) = {sum(float(r['pnl']) for r in closes):,.0f}")
    ls = ad.liq_stats(a)
    print(f"  liq_stats: {ls}")
    fl = ad.get_fills(a)
    m = metrics_from_fills(fl, ad.get_positions(a), now)
    if m is None:
        print("  metrics: INSUFFICIENT (<30 fills or <8 round-trips)")
        continue
    print(f"  forensic: realized={m['realized']:,} n_closed={m['n_closed']} wr={m['wr']} "
          f"payoff={m['payoff']} maxdd_ratio={m['maxdd_ratio']} taker_frac={m['taker_frac']} "
          f"median_hold_h={m['median_hold_h']} conc={m['concentration']}")
    g = trade_geometry(fl)
    if g:
        print(f"  geometry: p75_loss_pct={g['p75_loss_pct']} median_win={g['median_win_pct']} "
              f"median_loss={g['median_loss_pct']} n_wins={g['n_wins']} n_losses={g['n_losses']}")
    v = vet(ad, a, now)
    print(f"  VET verdict={v['verdict']} cscore={v.get('cscore')} flags={v.get('flags')} "
          f"variational={v.get('variational')} top_coin={v.get('top_coin')}")
    time.sleep(0.5)
