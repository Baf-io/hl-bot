import json
recs=[json.loads(l) for l in open("/root/hl-bot/research/copy_backtest_30d.jsonl") if l.strip()]
def pl60(r):
    p=r.get("per_lag",{}); d=p.get("60") or p.get(60) or {}
    return d.get("our_realized_pct")
keep=[r for r in recs if str(r.get("verdict","")).startswith("KEEP")]
for r in keep: r["_real"]=pl60(r) or 0
keep.sort(key=lambda r:-r["_real"])
print("copyable (KEEP) traders:", len(keep))
sel=[]; covered=set(); skipped=[]
for r in keep:
    coins=set(r.get("variational") or [])
    ov=(len(coins & covered)/len(coins)) if coins else 1.0
    if sel and ov>0.6:
        skipped.append((r,ov)); continue
    sel.append((r, sorted(coins-covered))); covered|=coins
print("\n=== MOST-PROFITABLE NON-OVERLAPPING PORTFOLIO ===")
for r,new in sel:
    print("  %-12s %-7s %-8s real60=+%.1f%%  n=%s  NEW: %s" % (r["addr"][:12], r["venue"], r["tier"], r["_real"], r.get("n_trades_30d"), new))
print("\n=== dropped as REDUNDANT (>60%% coins already covered) ===")
for r,ov in skipped:
    print("  %-12s %-7s real60=+%.1f%%  %d%% covered  %s" % (r["addr"][:12], r["venue"], r["_real"], int(ov*100), sorted(set(r.get("variational") or []))))
