#!/usr/bin/env python3
"""Guarded merge: every candidate re-fetched LIVE through its adapter -> guard() ->
only PASS joins the roster. Atomic write (running bot never sees a partial file)."""
import json, os, sys, time, collections
sys.path.insert(0,"/root/hl-bot/venues"); sys.path.insert(0,"/root/hl-bot/scripts"); sys.path.insert(0,"/root/hl-bot")
import guard as G
from hl import HLAdapter
from ostium import OstiumAdapter
try:
    from pacifica import PacificaAdapter; PAC=PacificaAdapter()
except Exception as e:
    PAC=None; print("WARN pacifica load:",e)
HL=HLAdapter(); OST=OstiumAdapter()
ADAP={"hl":HL,"ostium":OST,"pacifica":PAC}
R="/root/hl-bot/research"; OPT="/opt/bafscaper/research"; ROSTER=f"{R}/copyable_db.jsonl"

def jl(p):
    o=[]
    if os.path.exists(p):
        for l in open(p):
            l=l.strip()
            if l:
                try: o.append(json.loads(l))
                except: pass
    return o

roster=jl(ROSTER); have={str(r.get("addr","")).lower() for r in roster}; orig=set(have)
cand={}
def addc(addr,venue,eq,src):
    if not addr: return
    a=addr.lower()
    if a in have: return
    c=cand.get(a)
    if c: c["sources"].add(src); c["eq"]=c["eq"] or eq
    else: cand[a]={"addr":addr,"venue":venue,"eq":eq,"sources":{src}}

for r in jl(f"{R}/roster_additions_proposed.jsonl"): addc(r.get("addr"), r.get("venue","hl"), False, "remap")
for r in jl(f"{R}/scan_ostium_survivors.jsonl"):     addc(r.get("addr"), "ostium", False, "ostium-pool")
for r in jl(f"{R}/scan_pacifica_survivors.jsonl"):   addc(r.get("addr"), "pacifica", False, "pacifica")
for r in jl(f"{OPT}/seed_web_smartmoney.jsonl"):
    t=" ".join(str(r.get(k,"")) for k in ("why","evidence","venue_hint","venue","handle")).lower()
    eq=any(x in t for x in ("equit","xyz","nvda","tsla","@23","@33","hip","micron","intel"," oil","mstr"))
    addc(r.get("addr"), "hl", eq, "web")
for r in jl(f"{R}/skill_ranked.jsonl"):
    if (r.get("skill_score") or 0) >= 75: addc(r.get("addr"), r.get("venue","hl"), False, "skill")

print(f"roster={len(roster)}  candidates(after roster-dedup)={len(cand)}", flush=True)

def gaddr(a,venue,eq):
    ad=ADAP.get(venue)
    if ad is None: return {"verdict":"SKIP","flags":[f"no adapter:{venue}"]}
    try: res=G.guard(ad,a,equity_mode=eq)
    except Exception as e: return {"verdict":"ERROR","flags":[f"{type(e).__name__}:{e}"]}
    if res.get("verdict")=="REJECT" and not eq:
        fl=" ".join(res.get("flags",[])).lower()
        if "exclude" in fl or "xyz" in fl:
            try:
                r2=G.guard(ad,a,equity_mode=True)
                if r2.get("verdict") in ("CLEAN","WATCH"): return r2
            except Exception: pass
    return res

passed=[]; rej=collections.Counter(); rejlog=[]
for i,(a,c) in enumerate(cand.items(),1):
    res=gaddr(c["addr"],c["venue"],c["eq"]); v=res.get("verdict")
    if v in ("CLEAN","WATCH"):
        res["sources"]=sorted(c["sources"]); passed.append(res)
        print(f"[{i}/{len(cand)}] PASS {c['addr'][:12]} {res.get('venue')} {res.get('tier')} clip={res.get('clip_mult')} {res.get('variational')}", flush=True)
    else:
        rej[v]+=1; rejlog.append({"addr":c["addr"],"venue":c["venue"],"verdict":v,"reason":(res.get("flags") or [v])[0],"sources":sorted(c["sources"])})

open(f"{R}/roster_additions_FINAL.jsonl","w").write("".join(json.dumps(r)+"\n" for r in passed))
json.dump(rejlog, open(f"{R}/merge_rejections.json","w"), indent=1)
print("="*60); print(f"PASS={len(passed)}  rejects={dict(rej)}", flush=True)

bak=f"{ROSTER}.bak-merge-{int(time.time())}"; os.system(f"cp {ROSTER} {bak}")
new=[r for r in passed if str(r.get("addr","")).lower() not in orig]
tmp=ROSTER+".mtmp"
open(tmp,"w").write("".join(json.dumps(r)+"\n" for r in (roster+new)))
os.replace(tmp, ROSTER)
final=jl(ROSTER); faddr={str(r.get("addr","")).lower() for r in final}
print(f"backup={bak}\nappended={len(new)}  roster now={len(final)} (was {len(roster)})")
print("INTEGRITY orig-present:", "OK" if not (orig-faddr) else f"MISSING {orig-faddr}", flush=True)
print("--- ADDITIONS (by clip) ---")
for r in sorted(new,key=lambda x:-(x.get("clip_mult") or 0)):
    print(f"{r['addr'][:14]} {str(r.get('venue')):8} {str(r.get('tier')):9} wr={r.get('wr')} payoff={r.get('payoff')} clip={r.get('clip_mult')} {','.join(r.get('variational') or [])} src={r.get('sources')}")
