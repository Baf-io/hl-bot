#!/usr/bin/env python3
"""
vet_addresses — the repeatable TRUTH-HISTORY runner. Feed ANY list of HL addresses (from
Hyperdash, the native leaderboard, manual, anywhere); it pulls each address's full fills from
the explorer (HL /info), runs the SAME forensic + gates as the framework, and ships
CLEAN/WATCH rows in scan_multi format -> research/scan_<tag>_survivors.jsonl. Then
rank_survivors enriches them (geometry + friction gate + per-trader SL) into copyable_db.

Rate-limit aware: trust_forensic.post already backs off on 429 + disk-caches fills, so
re-runs are instant and many addresses pace politely on ONE IP (parallel subagents would just
429-storm the shared IP — shard the address FILE and run paced workers instead).

  python vet_addresses.py <tag> <addrs_file>     # one addr per line (0x... ; '#' comments ok)
  python vet_addresses.py <tag> 0xaaa 0xbbb ...  # or inline
"""
import sys, json, time
sys.path.insert(0, "/root/hl-bot/venues")
from base import vet
from hl import HLAdapter

RESEARCH = "/root/hl-bot/research"


def load_addrs(args):
    out = []
    for a in args:
        if a.startswith("0x") and len(a) >= 42:
            out.append(a.lower())
        else:
            try:
                for line in open(a):
                    line = line.split("#")[0].strip()
                    if line.startswith("0x") and len(line) >= 42:
                        out.append(line.lower())
            except Exception:
                pass
    # dedup, preserve order
    seen = set(); uniq = []
    for a in out:
        if a not in seen:
            seen.add(a); uniq.append(a)
    return uniq


def main():
    if len(sys.argv) < 3:
        print("usage: vet_addresses.py <tag> <addrs_file|0x...>"); return
    tag = sys.argv[1]; addrs = load_addrs(sys.argv[2:])
    ad = HLAdapter()
    out = f"{RESEARCH}/scan_{tag}_survivors.jsonl"
    counts = {}; survivors = 0
    print(f"vetting {len(addrs)} addresses -> {out}", flush=True)
    with open(out, "w") as f:
        for i, a in enumerate(addrs):
            try:
                r = vet(ad, a)
            except Exception as e:
                r = {"verdict": "ERROR", "flags": [str(e)]}
            v = r.get("verdict"); counts[v] = counts.get(v, 0) + 1
            if v in ("CLEAN", "WATCH"):
                m = r.get("metrics") or {}
                mh = m.get("median_hold_h")
                tier = ("swing" if (mh or 0) >= 4 else "intraday" if (mh or 0) >= 0.5
                        else "scalp" if (mh or 0) >= 0.083 else "ultra-scalp"
                        if (mh or 0) >= 0.0167 else "sub-min")
                f.write(json.dumps({
                    "addr": a, "venue": "hl", "verdict": v, "cscore": r.get("cscore"),
                    "tier": tier, "flags": r.get("flags"), "variational": r.get("variational"),
                    "top_coin": r.get("top_coin"), "median_hold_h": mh,
                    "maxdd_ratio": m.get("maxdd_ratio"), "wr": m.get("wr"),
                    "n_closed": m.get("n_closed"), "payoff": m.get("payoff"),
                    "realized": m.get("realized"), "taker_frac": m.get("taker_frac"),
                }) + "\n"); f.flush(); survivors += 1
            if (i + 1) % 20 == 0:
                print(f"  {i+1}/{len(addrs)} ... {counts}", flush=True)
    print(f"done. verdicts={counts}. survivors(CLEAN/WATCH)={survivors} -> {out}")
    print("next: python3 rank_survivors.py  (folds these into copyable_db with SL+friction)")


if __name__ == "__main__":
    main()
