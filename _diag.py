import sqlite3, time, json, sys
sys.path.insert(0, "/root/hl-bot/venues")
from ostium import OstiumAdapter
from hl import HLAdapter
c = sqlite3.connect("/root/hl-bot/state/copy_bot.db"); c.row_factory = sqlite3.Row
now = int(time.time())
print("seeded:", c.execute("select count(*) from seeded").fetchone()[0],
      "| copies:", c.execute("select count(*) from copies").fetchone()[0])
pos = list(c.execute("select * from pos order by seen desc"))
print("positions tracked:", len(pos))
if pos:
    fresh = now - max(p["seen"] for p in pos)
    print("last poll (max seen):", fresh, "s ago  (if >120s, loop may be stuck)")
# map tracked coins -> variational, see how many are even mappable
ads = {"ostium": OstiumAdapter(), "hl": HLAdapter()}
mappable = unmappable = 0
coins = {}
for p in pos:
    v = p["venue"]
    var = ads[v].to_variational(p["coin"]) if v in ads else None
    coins[p["coin"]] = coins.get(p["coin"], 0) + 1
    if var: mappable += 1
    else: unmappable += 1
print("tracked positions -> Variational-mappable:", mappable, "| unmappable:", unmappable)
print("coins held across roster:", dict(sorted(coins.items(), key=lambda x: -x[1])))
