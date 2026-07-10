#!/usr/bin/env python3
"""
rank_survivors — turn trust-gated scan output into the PLAYABLE COPYABLE_DB.

Beyond the trust gates, this enriches each survivor with its real trade geometry (pull fills
-> win/loss-exit distribution) and applies:
  - FRICTION GATE: drop traders whose median win < FRICTION_FLOOR (lag+fees eat the edge) —
    culls tight grinders that look great on cscore but aren't profitably copyable.
  - PER-TRADER SL = clamp(p75 loss-exit) — mirrors how far THAT trader actually lets losers
    run, instead of a blunt flat 3%. (copy_bot sizes notional = risk/sl, so wide-SL traders
    auto-get smaller positions.)
  - COPYABILITY: lag-survivable tier + taker-not-maker + Variational-executable.
Ranks CLEAN>WATCH then cscore. Writes research/copyable_db.jsonl + COPYABLE_DB_multi.md.
"""
import sys, json, glob
from collections import Counter
sys.path.insert(0, "/root/hl-bot/venues")
from forensic_core import trade_geometry
from hl import HLAdapter
from ostium import OstiumAdapter
from injective import InjectiveAdapter

ADAPTERS = {"hl": HLAdapter, "ostium": OstiumAdapter, "injective": InjectiveAdapter}
RESEARCH = "/root/hl-bot/research"
# Tiered friction floor: faster trades -> copy-lag eats a bigger fraction -> need a bigger
# gross win to survive. Caught live: 0x9a98b271 fired a 2-min ETH scalp (win 0.73%) that lag
# would have destroyed. Swing/intraday only need to clear fees; scalp/ultra-scalp need much more.
FRICTION_FLOOR = {"swing": 0.004, "intraday": 0.004, "scalp": 0.008, "ultra-scalp": 0.018, "sub-min": 1.0}  # VOL: one notch looser
SL_MIN, SL_MAX = 0.005, 0.10  # clamp per-trader SL to sane execution bounds
LIQUID = {"BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "BNB", "AVAX", "LINK", "LTC",
          "NVDA", "TSLA", "AAPL", "MSFT", "US500", "QQQ", "XAU", "XAG", "CL"}


def copyable(r):
    reasons = []
    tier = r.get("tier"); payoff = r.get("payoff") or 0; top = r.get("top_coin")
    var = r.get("variational") or []
    taker = r.get("taker_frac"); taker = 1.0 if taker is None else taker
    if not var: reasons.append("no Variational coin")
    if taker < 0.5: reasons.append(f"maker {int(taker*100)}%")
    if tier == "sub-min": reasons.append("sub-minute")
    elif tier == "ultra-scalp" and not (payoff >= 1.0 and top in LIQUID): reasons.append("ultra-scalp weak")
    elif tier == "scalp" and not (payoff >= 0.5 and top in LIQUID): reasons.append("scalp weak")
    return (not reasons), reasons


def main():
    rows = []
    for fp in glob.glob(f"{RESEARCH}/scan_*_survivors.jsonl"):
        for line in open(fp):
            line = line.strip()
            if line:
                try: rows.append(json.loads(line))
                except Exception: pass
    print(f"loaded {len(rows)} trust-gated survivors; enriching with trade geometry...")

    adcache = {}; keep = []; drop = Counter()
    for r in rows:
        venue = r.get("venue"); addr = r.get("addr")
        A = ADAPTERS.get(venue)
        if not A or not addr:
            drop["no adapter"] += 1; continue
        ad = adcache.setdefault(venue, A())
        try:
            geo = trade_geometry(ad.get_fills(addr))
        except Exception:
            geo = None
        if not geo:
            drop["no geometry"] += 1; continue
        r["median_win_pct"] = geo["median_win_pct"]
        r["p75_loss_pct"] = geo["p75_loss_pct"]
        r["sl_pct"] = round(min(max(geo["p75_loss_pct"], SL_MIN), SL_MAX), 4)
        # TIERED FRICTION GATE
        floor = FRICTION_FLOOR.get(r.get("tier", "intraday"), 0.006)
        if geo["median_win_pct"] < floor:
            drop[f"friction-{r.get('tier')} (win<{floor*100:.1f}%)"] += 1; continue
        ok, reasons = copyable(r)
        if not ok:
            for x in reasons: drop[x.split(" ")[0]] += 1
            continue
        keep.append(r)
    keep.sort(key=lambda r: (0 if r.get("verdict") == "CLEAN" else 1, -(r.get("cscore") or 0)))

    with open(f"{RESEARCH}/copyable_db.jsonl", "w") as f:
        for r in keep:
            f.write(json.dumps(r) + "\n")

    L = ["# COPYABLE_DB — trust + friction + copyability, per-trader SL",
         f"_{len(rows)} survivors -> {len(keep)} playable. dropped: {dict(drop)}_", "",
         "| # | venue | addr | v | cs | tier | hold | medWin | **SL** | payoff | top | Variational |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(keep, 1):
        L.append(f"| {i} | {r.get('venue')} | `{(r.get('addr') or '')[:12]}` | {r.get('verdict')} | "
                 f"{r.get('cscore')} | {r.get('tier')} | {r.get('median_hold_h')}h | "
                 f"{r.get('median_win_pct',0)*100:.2f}% | **{r.get('sl_pct',0)*100:.1f}%** | "
                 f"{r.get('payoff')} | {r.get('top_coin')} | "
                 f"{','.join((r.get('variational') or [])[:6])} |")
    open(f"{RESEARCH}/COPYABLE_DB_multi.md", "w").write("\n".join(L) + "\n")

    print(f"-> {len(keep)} playable. by venue: {dict(Counter(r.get('venue') for r in keep))}")
    print(f"dropped: {dict(drop)}")
    for r in keep[:15]:
        print(f"  {r.get('verdict'):5} cs{(r.get('cscore') or 0):>5} {r.get('venue'):8} "
              f"{(r.get('addr') or '')[:12]} {str(r.get('tier')):10} SL{r.get('sl_pct',0)*100:.1f}% "
              f"win{r.get('median_win_pct',0)*100:.2f}% {r.get('variational')}")


if __name__ == "__main__":
    main()
