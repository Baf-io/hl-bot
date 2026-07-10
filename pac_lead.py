import sys, time, json
sys.path.insert(0, "/root/hl-bot")
sys.path.insert(0, "/root/hl-bot/venues")
from venues.pacifica import PacificaAdapter, _get, BASE, SKIP_CAUSES

ADDR = "Dcp4796CJevBFxir57pQqD9zwtQ81qjpDkmC2kG7u7Ah"
ALLOW = {"HYPE","SOL","AAVE"}
a = PacificaAdapter()

now_ms = int(time.time()*1000)
now_s = now_ms/1000.0
cut48 = now_ms - 48*3600*1000

# raw tape
raw = a._history(ADDR)
print("RAW_ROWS", len(raw))
if not raw:
    print("NO_DATA")
    sys.exit(0)

# most recent fill (any row) across whole tape
all_t = [int(r.get("created_at") or 0) for r in raw if r.get("created_at")]
last_ms = max(all_t) if all_t else 0
print("LAST_FILL_MS", last_ms)
print("LAST_FILL_UTC", time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(last_ms/1000.0)) if last_ms else "NA")
print("NOW_UTC", time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now_s)))
print("HOURS_AGO", round((now_ms-last_ms)/3600000.0, 2) if last_ms else "NA")

# round-trip closes via get_fills
fills = a.get_fills(ADDR)
# close legs = closedPnl != 0 marks the exit event; each round-trip = 1 close leg
closes = [f for f in fills if f["closedPnl"] != 0.0]
# Also opens: closedPnl==0 legs are open legs of round trips. Distinct opens = count of open legs
opens = [f for f in fills if f["closedPnl"] == 0.0]

# 48h round trips: use exit time of close legs
rt_48 = [f for f in closes if f["time"] >= cut48]
# distinct opens in 48h (by open leg time)
opens_48 = [f for f in opens if f["time"] >= cut48]

# today UTC
today0 = time.strftime("%Y-%m-%d", time.gmtime(now_s))
today_start_ms = int(time.mktime(time.strptime(today0+" 00:00:00", "%Y-%m-%d %H:%M:%S")))*1000
# mktime is local; convert: compute utc midnight
import calendar
today_start_ms = calendar.timegm(time.strptime(today0+" 00:00:00", "%Y-%m-%d %H:%M:%S"))*1000
opens_today = [f for f in opens if f["time"] >= today_start_ms]

print("N_CLOSES_TOTAL", len(closes))
print("RT_48H(exit)", len(rt_48))
print("OPENS_48H", len(opens_48))
print("OPENS_TODAY_UTC", len(opens_today))

# recent coins in 48h — use raw rows within 48h (both legs), and also fills
coins_48 = sorted({ (r.get("symbol") or "").upper() for r in raw
                    if int(r.get("created_at") or 0) >= cut48
                    and r.get("cause") not in SKIP_CAUSES and r.get("symbol")})
print("COINS_48H", coins_48)

# off-allow trades in 48h: count distinct order-level opens on non-allow coins
# Use raw rows within 48h, group by order_id, coin
off = {}
onl = {}
for r in raw:
    if int(r.get("created_at") or 0) < cut48: continue
    if r.get("cause") in SKIP_CAUSES: continue
    sym = (r.get("symbol") or "").upper()
    if not sym: continue
    oid = r.get("order_id")
    if sym in ALLOW:
        onl.setdefault(sym, set()).add(oid)
    else:
        off.setdefault(sym, set()).add(oid)
off_count = sum(len(v) for v in off.values())
on_count = sum(len(v) for v in onl.values())
print("OFF_ALLOW_ORDERIDS_48H", off_count, {k:len(v) for k,v in off.items()})
print("ON_ALLOW_ORDERIDS_48H", on_count, {k:len(v) for k,v in onl.items()})

# open positions now
pos = a.get_positions(ADDR)
aps = pos.get("assetPositions", [])
print("OPEN_POSITIONS", len(aps))
for p in aps:
    pp = p["position"]
    print("  POS", pp["coin"], "szi", pp["szi"], "uPnL", pp.get("unrealizedPnl"), "entry", pp.get("entryPx"))

# last-20 raw events (order-level) for eyeballing recency
ordev = a._agg_by_order([r for r in raw if r.get("cause") not in SKIP_CAUSES])
ordev.sort(key=lambda e: e["t"], reverse=True)
print("LAST_10_ORDER_EVENTS:")
for e in ordev[:10]:
    print("  ", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(e["t"]/1000.0)), e["sym"], e["side"], "amt", round(e["amt"],4), "pnl", round(e["pnl"],3))
