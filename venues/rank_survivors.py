#!/usr/bin/env python3
"""
rank_survivors — auto-process multi-venue scan output into the final COPYABLE_DB.

The scans (scan_multi) ship CLEAN/WATCH = TRUST-gated. This applies the second-stage
COPYABILITY filter on top (HANDOVER_TO_SCANNER_AGENT §6) and ranks:
  - lag-survivable hold tier: swing/intraday always; scalp only if payoff>=0.7 + liquid
    major; ultra-scalp only if payoff>=1.0 + liquid major; sub-minute dropped.
  - taker (directional) not maker: taker_frac>=0.5 (makers are uncopyable). Ostium
    synthetic fills = taker by construction.
  - must have >=1 Variational-executable instrument (else we can't mirror it).
Ranks CLEAN above WATCH, then by cscore. Writes research/copyable_db.jsonl + .md.

  python rank_survivors.py            # process all scan_*_survivors.jsonl
"""
import json, glob
from collections import Counter

RESEARCH = "/root/hl-bot/research"
LIQUID = {"BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "BNB", "AVAX", "LINK", "LTC",
          "NVDA", "TSLA", "AAPL", "MSFT", "US500", "QQQ", "XAU", "XAG", "CL"}


def eligible(r):
    reasons = []
    tier = r.get("tier"); payoff = r.get("payoff") or 0; top = r.get("top_coin")
    var = r.get("variational") or []
    taker = r.get("taker_frac")
    taker = 1.0 if taker is None else taker          # synthetic/unknown -> assume taker
    if not var:
        reasons.append("no Variational-executable coin")
    if taker < 0.5:
        reasons.append(f"maker-heavy (taker {int(taker*100)}%)")
    if tier == "sub-min":
        reasons.append("sub-minute (uncopyable at any lag)")
    elif tier == "ultra-scalp" and not (payoff >= 1.0 and top in LIQUID):
        reasons.append("ultra-scalp w/o payoff>=1.0 + liquid major")
    elif tier == "scalp" and not (payoff >= 0.7 and top in LIQUID):
        reasons.append("scalp w/o payoff>=0.7 + liquid major")
    return (not reasons), reasons


def main():
    rows = []
    for fp in glob.glob(f"{RESEARCH}/scan_*_survivors.jsonl"):
        for line in open(fp):
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    print(f"loaded {len(rows)} trust-gated survivors")

    keep, drop_reasons = [], Counter()
    for r in rows:
        ok, reasons = eligible(r)
        if ok:
            keep.append(r)
        else:
            for x in reasons:
                drop_reasons[x.split(" (")[0]] += 1
    keep.sort(key=lambda r: (0 if r.get("verdict") == "CLEAN" else 1, -(r.get("cscore") or 0)))

    with open(f"{RESEARCH}/copyable_db.jsonl", "w") as f:
        for r in keep:
            f.write(json.dumps(r) + "\n")

    L = ["# COPYABLE_DB (multi-venue) — trust-gated + copyability-filtered",
         f"_{len(rows)} survivors -> {len(keep)} copyable. dropped: {dict(drop_reasons)}_", "",
         "| # | venue | addr | v | cs | tier | hold | DD | WR | payoff | top | Variational |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(keep, 1):
        L.append(f"| {i} | {r.get('venue')} | `{(r.get('addr') or '')[:12]}` | {r.get('verdict')} | "
                 f"{r.get('cscore')} | {r.get('tier')} | {r.get('median_hold_h')}h | "
                 f"{int((r.get('maxdd_ratio') or 0)*100)}% | {r.get('wr')}% | {r.get('payoff')} | "
                 f"{r.get('top_coin')} | {','.join((r.get('variational') or [])[:6])} |")
    open(f"{RESEARCH}/COPYABLE_DB_multi.md", "w").write("\n".join(L) + "\n")

    print(f"-> {len(keep)} copyable. by venue: {dict(Counter(r.get('venue') for r in keep))}")
    print(f"dropped by copyability filter: {dict(drop_reasons)}")
    for r in keep[:12]:
        print(f"  {r.get('verdict'):5} cs{(r.get('cscore') or 0):>5} {r.get('venue'):9} "
              f"{(r.get('addr') or '')[:12]} {str(r.get('tier')):10} hold {r.get('median_hold_h')}h "
              f"DD{int((r.get('maxdd_ratio') or 0)*100)}% {r.get('variational')}")


if __name__ == "__main__":
    main()
