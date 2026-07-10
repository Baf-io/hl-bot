import sys, json, time
sys.path.insert(0, "/root/hl-bot/venues")
from ostium import OstiumAdapter
addrs = [json.loads(l)["addr"] for l in open("/root/hl-bot/research/copyable_db.jsonl")
         if json.loads(l).get("venue") == "ostium"]
g = OstiumAdapter()
t = time.time()
r = g.get_positions_many(addrs)               # ONE subgraph query for the whole roster
dt = time.time() - t
total = sum(len(v["assetPositions"]) for v in r.values())
print(f"batch: {len(addrs)} ostium traders in 1 query, {dt:.2f}s, {total} open positions")
for a, v in list(r.items())[:8]:
    if v["assetPositions"]:
        print(" ", a[:12], [p["position"]["coin"] for p in v["assetPositions"]])
