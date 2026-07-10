import json, os, time, collections

ROSTER = "/root/hl-bot/research/copyable_db.jsonl"
UNIV   = "/opt/bafscaper/equities_copy/variational_assets.txt"

# True Omni universe (uppercase set)
with open(UNIV) as f:
    OMNI = set(t.strip().upper() for t in f.read().split() if t.strip())

# Alias map: trader-symbol -> Omni symbol (same map the re-map agent used, for consistency)
ALIAS = {"WTI":"CL","BRENT":"CL","NDX":"QQQ","HG":"COPPER","UNG":"NATGAS"}

def norm(sym):
    s = sym.strip().upper()
    s = ALIAS.get(s, s)
    return s if s in OMNI else None

print(f"OMNI universe: {len(OMNI)} markets")
for a,b in ALIAS.items():
    print(f"  alias {a}->{b}: target in OMNI? {b in OMNI}")
print("="*70)

records=[]
with open(ROSTER) as f:
    for line in f:
        line=line.strip()
        if line: records.append(json.loads(line))

stripped_counter=collections.Counter()
changed=0
empties=[]
for r in records:
    orig=list(r.get("variational",[]))
    cleaned=[]
    seen=set()
    for s in orig:
        n=norm(s)
        if n is None:
            stripped_counter[s.upper()]+=1
        elif n not in seen:
            seen.add(n); cleaned.append(n)
    # normalize top_coin label too (don't drop, just alias if maps into OMNI)
    tc=r.get("top_coin")
    if tc:
        tcn=norm(tc)
        if tcn and tcn!=tc.upper():
            r["top_coin"]=tcn
    if cleaned!=orig:
        changed+=1
        strip=[s for s in orig if norm(s) is None]
        print(f"{r['addr']:14} {r.get('venue',''):9} strip={strip}  {orig} -> {cleaned}")
    r["variational"]=cleaned
    if not cleaned:
        empties.append(r['addr'])

print("="*70)
print(f"records: {len(records)} | changed: {changed}")
print("stripped symbol counts:", dict(stripped_counter))
print("EMPTY variational after fix (no copyable market!):", empties)

# backup + atomic write
bak=f"{ROSTER}.bak-omnifix-{int(time.time())}"
os.system(f"cp {ROSTER} {bak}")
tmp=ROSTER+".tmp"
with open(tmp,"w") as f:
    for r in records:
        f.write(json.dumps(r)+"\n")
os.replace(tmp, ROSTER)
print(f"backup -> {bak}")
print("written:", ROSTER)
