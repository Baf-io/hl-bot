import time, requests, datetime as dt
from collections import defaultdict
API="https://api.hyperliquid.xyz/info"
def fills(addr, days=14):
    out=[]; end=int(time.time()*1000); cur=end-days*86400*1000
    for _ in range(20):
        j=requests.post(API,json={"type":"userFillsByTime","user":addr,"startTime":cur,"endTime":end},timeout=20).json()
        if not isinstance(j,list) or not j: break
        out+=j
        if len(j)<2000: break
        cur=max(f["time"] for f in j)+1
    seen=set(); d=[]
    for f in out:
        k=(f["time"],f.get("oid"),f.get("tid"))
        if k in seen: continue
        seen.add(k); d.append(f)
    d.sort(key=lambda f:f["time"]); return d

for name,addr in [("0x1169a721",  "0x1169a721e2e2052ac3768ca3a6e120b745247097"),
                  ("0x5d9d19a3",  "0x5d9d19a3e5005225f13780fa10c198f87816670d")]:
    fl=fills(addr)
    run=defaultdict(float); eps=[]; cur=defaultdict(lambda:{"fills":0,"adds":0,"trims":0})
    for f in fl:
        c=f["coin"]; sz=float(f["sz"]); side=f.get("side"); d=sz if side=="B" else -sz
        prev=run[c]; new=round(prev+d,8)
        if abs(prev)<1e-9 and abs(new)>1e-9: cur[c]={"fills":0,"adds":0,"trims":0}  # episode open
        cur[c]["fills"]+=1
        if abs(new)>abs(prev)+1e-9 and abs(prev)>1e-9 and (prev>0)==(new>0): cur[c]["adds"]+=1
        if abs(new)<abs(prev)-1e-9 and abs(new)>1e-9: cur[c]["trims"]+=1
        if abs(prev)>1e-9 and abs(new)<1e-9: eps.append(dict(cur[c]))   # episode close
        run[c]=new
    if not eps:
        print(name,"no closed episodes in 14d"); continue
    n=len(eps); tf=sum(e["fills"] for e in eps)
    wadd=sum(1 for e in eps if e["adds"]>0); wtrim=sum(1 for e in eps if e["trims"]>0)
    print(f"{name}: {n} episodes/14d | avg {tf/n:.1f} fills/episode | "
          f"{100*wadd//n}% add into the position | {100*wtrim//n}% trim out | total fills {tf}")
