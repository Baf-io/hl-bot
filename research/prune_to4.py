import json, os, time
ROSTER="/root/hl-bot/research/copyable_db.jsonl"
KEEP=["0x5d9d19a3e5","0x1169a721e2","0xd1216b0eeb","0xe8a6be0d50"]
rows=[json.loads(l) for l in open(ROSTER) if l.strip()]
keep=[r for r in rows if any(r["addr"].lower().startswith(k.lower()) for k in KEEP)]
os.system(f"cp {ROSTER} {ROSTER}.bak-prune4-{int(time.time())}")
tmp=ROSTER+".ptmp"
open(tmp,"w").write("".join(json.dumps(r)+"\n" for r in keep))
os.replace(tmp,ROSTER)
print("pruned to",len(keep),"traders:")
for r in keep: print("  ",r["addr"][:14],r["venue"],r["tier"],"clip="+str(r.get("clip_mult")),r.get("variational"))
