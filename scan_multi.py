#!/usr/bin/env python3
"""
Multi-venue copy-trader scan orchestrator. Harvest a venue's trader universe, vet each
through the SAME hl-bot forensic (via its venue adapter), ship CLEAN/WATCH survivors tagged
with Variational instruments + copy tier. One framework, many venues.

  python scan_multi.py hl [limit]        # crypto, ground-truth
  python scan_multi.py gtrade [limit]    # non-crypto (REST history decoder live)

Output: research/scan_<venue>_survivors.jsonl  (ship only CLEAN/WATCH, like the framework)
"""
import sys, json, time
sys.path.insert(0, "/root/hl-bot/venues")
from base import vet
from hl import HLAdapter
from gtrade import GTradeAdapter
from ostium import OstiumAdapter
from injective import InjectiveAdapter
from pacifica import PacificaAdapter

ADAPTERS = {"hl": HLAdapter, "gtrade": GTradeAdapter, "ostium": OstiumAdapter,
            "injective": InjectiveAdapter, "pacifica": PacificaAdapter}


def tier(mh):
    if mh is None: return "unknown"
    if mh >= 4: return "swing"
    if mh >= 0.5: return "intraday"
    if mh >= 0.083: return "scalp"
    if mh >= 0.0167: return "ultra-scalp"
    return "sub-min"


def main():
    venue = sys.argv[1] if len(sys.argv) > 1 else "hl"
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 500
    A = ADAPTERS.get(venue)
    if not A:
        print("unknown venue:", venue, "| have:", list(ADAPTERS)); return
    ad = A()
    addrs = ad.get_addresses(limit=limit)
    print(f"[{venue}] harvested {len(addrs)} addresses; vetting...", flush=True)
    if hasattr(ad, "history_ready") and not ad.history_ready:
        print(f"[{venue}] NOTE: closed-history decoder not built yet -> "
              f"vet returns INSUFFICIENT until it lands (harvest+positions work).", flush=True)
    out = f"/root/hl-bot/research/scan_{venue}_survivors.jsonl"
    survivors = 0; counts = {}
    with open(out, "w") as f:
        for i, a in enumerate(addrs):
            if i and venue == "hl":
                time.sleep(3)                       # HL rate-limit spacing
            try:
                r = vet(ad, a)
            except Exception as e:
                r = {"verdict": "ERROR", "flags": [f"{type(e).__name__}: {e}"]}
            v = r.get("verdict"); counts[v] = counts.get(v, 0) + 1
            if v in ("CLEAN", "WATCH"):
                m = r.get("metrics") or {}
                f.write(json.dumps({
                    "addr": a, "venue": venue, "verdict": v, "cscore": r.get("cscore"),
                    "tier": tier(m.get("median_hold_h")), "flags": r.get("flags"),
                    "variational": r.get("variational"), "top_coin": r.get("top_coin"),
                    "median_hold_h": m.get("median_hold_h"), "maxdd_ratio": m.get("maxdd_ratio"),
                    "wr": m.get("wr"), "n_closed": m.get("n_closed"),
                    "payoff": m.get("payoff"), "realized": m.get("realized"),
                    "taker_frac": m.get("taker_frac"),
                }) + "\n")
                f.flush()
                survivors += 1
            if (i + 1) % 25 == 0:
                print(f"  {i+1}/{len(addrs)} ... {counts}", flush=True)
    print(f"[{venue}] done. verdicts={counts}. survivors(CLEAN/WATCH)={survivors} -> {out}")


if __name__ == "__main__":
    main()
