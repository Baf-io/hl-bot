import sys
sys.path.insert(0, "/root/hl-bot/venues")
from gtrade import GTradeAdapter

g = GTradeAdapter()
addrs = g.get_addresses(limit=500)
print("gTrade live trader addrs harvested:", len(addrs))
print("sample:", addrs[:3])
if addrs:
    pos = g.get_positions(addrs[0])
    coins = sorted({a["position"]["coin"] for a in pos["assetPositions"]})
    print("sample trader", addrs[0][:10], "open coins:", coins)
    print("-> variational:", sorted({v for v in (g.to_variational(c) for c in coins) if v}))
print("pair[0,1]:", g._pair_symbol(0), g._pair_symbol(1),
      "| XAU present:", "XAU" in (g._pairs or []), "| WTI:", "WTI" in (g._pairs or []),
      "| total pairs:", len(g._pairs or []))
# count how many distinct Variational-executable non-crypto instruments gTrade lists
nc = sorted({g.to_variational(s) for s in (g._pairs or []) if g.to_variational(s)
             and s not in ("BTC", "ETH", "SOL")})
print("non-BTC/ETH/SOL Variational-executable symbols on gTrade:", nc)
