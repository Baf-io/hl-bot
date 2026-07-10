#!/usr/bin/env python3
"""Re-map the HL survivor pools (v2, v2_2, hl) against the FULL Omni universe.
HL pools store top_coins (raw HL coins) + metrics, so no re-fetch needed.
No on-chain Liquidation orderAction exists for HL, so the #1 liq filter is N/A here;
HL pools are evaluated on the HANDOFF metric gates only (median_hold>=5min is the killer
for HL bots, which are overwhelmingly ultra-scalp/sub-min)."""
import json, sys
sys.path.insert(0, "/root/hl-bot/venues")
from remap import to_omni

RESEARCH = "/root/hl-bot/research"
pools = {"scan_v2_survivors.jsonl": "v2", "scan_v2_2_survivors.jsonl": "v2_2",
         "scan_hl_survivors.jsonl": "hl"}
existing = {json.loads(l)["addr"].lower() for l in open(f"{RESEARCH}/copyable_db.jsonl")}

for fn, tag in pools.items():
    rows = [json.loads(l) for l in open(f"{RESEARCH}/{fn}")]
    npass = 0
    print("=== %s: %d ===" % (tag, len(rows)))
    for r in rows:
        addr = r["addr"]
        if tag == "hl":
            coins = [r.get("top_coin")]
            m = {"wr": r.get("wr"), "median_hold_h": r.get("median_hold_h"),
                 "maxdd_ratio": r.get("maxdd_ratio"), "payoff": r.get("payoff"),
                 "realized": r.get("realized"), "taker_frac": r.get("taker_frac")}
        else:
            coins = [c["coin"] for c in (r.get("top_coins") or [])]
            mm = r.get("metrics") or {}
            m = {"wr": mm.get("wr") or mm.get("wr_closed"),
                 "median_hold_h": mm.get("median_hold_h"),
                 "maxdd_ratio": mm.get("maxdd_ratio"), "payoff": mm.get("payoff"),
                 "realized": mm.get("realized") or mm.get("realized_pnl"),
                 "taker_frac": (mm.get("total_taker_pct") or mm.get("taker_pct") or 100) / 100.0}
        omni = sorted({x for x in (to_omni(c) for c in coins) if x})
        mh = m["median_hold_h"]
        taker = m["taker_frac"] if m["taker_frac"] is not None else 1.0
        gate_ok = (bool(omni) and (m["wr"] or 0) >= 50 and (m["realized"] or 0) > 0
                   and mh is not None and mh >= 0.083 and taker >= 0.5
                   and (m["maxdd_ratio"] if m["maxdd_ratio"] is not None else 1) <= 0.15
                   and (m["payoff"] or 0) >= 1.3)
        if gate_ok:
            npass += 1
        dd = "DEDUP" if addr.lower() in existing else ""
        verdict = "PASS" if gate_ok else "fail"
        mhs = "None" if mh is None else mh
        print("  %s omni=%s wr=%s mh=%s dd=%s payoff=%s taker=%.2f [%s] %s" %
              (addr[:12], omni, m["wr"], mhs, m["maxdd_ratio"], m["payoff"], taker, verdict, dd))
    print("  -> %d pass HANDOFF gates" % npass)
