import sys, time, calendar
sys.path.insert(0, "/root/hl-bot"); sys.path.insert(0, "/root/hl-bot/venues")
from venues.pacifica import PacificaAdapter, SKIP_CAUSES
ADDR="Dcp4796CJevBFxir57pQqD9zwtQ81qjpDkmC2kG7u7Ah"; ALLOW={"HYPE","SOL","AAVE"}
a=PacificaAdapter(); raw=a._history(ADDR)
now_ms=int(time.time()*1000); cut48=now_ms-48*3600*1000
today0=time.strftime("%Y-%m-%d",time.gmtime(now_ms/1000.0))
today_start=calendar.timegm(time.strptime(today0+" 00:00:00","%Y-%m-%d %H:%M:%S"))*1000

# order-level events in 48h
ev=a._agg_by_order([r for r in raw if r.get("cause") not in SKIP_CAUSES])
ev48=[e for e in ev if e["t"]>=cut48]
opens48=[e for e in ev48 if e["side"].startswith("open")]
closes48=[e for e in ev48 if e["side"].startswith("close")]
opens_today=[e for e in ev if e["side"].startswith("open") and e["t"]>=today_start]
print("48h order-events:", len(ev48), "opens:", len(opens48), "closes:", len(closes48))
print("opens per coin 48h:", {})
from collections import Counter
print("OPENS_48H_BYCOIN", dict(Counter(e["sym"].upper() for e in opens48)))
print("CLOSES_48H_BYCOIN", dict(Counter(e["sym"].upper() for e in closes48)))
print("OPENS_TODAY_UTC", len(opens_today), dict(Counter(e["sym"].upper() for e in opens_today)))
# off-allow: opens on non-allow coins in 48h
off=[e for e in opens48 if e["sym"].upper() not in ALLOW]
print("OFF_ALLOW_OPENS_48H", len(off), dict(Counter(e["sym"].upper() for e in off)))
# round-trips in 48h = closes in 48h (each close = a completed round trip)
print("ROUND_TRIPS_48H(closes)", len(closes48))
print("LAST_FILL_HOURS_AGO", round((now_ms-max(int(r.get('created_at') or 0) for r in raw))/3600000.0,2))
