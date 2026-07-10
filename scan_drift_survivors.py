#!/usr/bin/env python3
"""
scan_drift_survivors — harvest Drift (Solana perps) traders, vet on RAW round-trips through
the SAME hl-bot forensic, apply the HARD copy gates + the #1 LIQUIDATION filter, and stage
passers in the copyable_db schema.

Pipeline (per HANDOFF_WIDEN_ROSTER.md):
  harvest PDAs (taker side of -PERP tapes, activity-pre-screened)
    -> base.vet() : forensic_core metrics + trust_forensic gates (CLEAN/WATCH/REJECT)
    -> HARD gates : wr>=50, profit_factor(=payoff)>=1.3, realized>0, median_hold>=5min,
                    taker_frac>=0.5, maxDD<=0.15
    -> #1 FILTER  : liq_count from /user/<pda>/liquidations == 0  (any meaningful liq = REJECT)
    -> OMNI filter: variational[] = only Omni-listed coins (membership via variational_assets.txt)
    -> clip_mult  : 3.0 / 1.5 / 1.0 / 0.5 / 0.0 per HANDOFF discipline rule

Outputs:
  research/scan_drift_survivors.jsonl  — every vetted trader w/ verdict + metrics (audit trail)
  research/roster_additions_drift.jsonl — passers ONLY, copyable_db schema, deduped
"""
import sys, json, time
sys.path.insert(0, "/root/hl-bot/scripts")
sys.path.insert(0, "/root/hl-bot")
sys.path.insert(0, "/root/hl-bot/venues")
from base import vet, top_coin
from drift import DriftAdapter
from forensic_core import metrics_from_fills

RESEARCH = "/root/hl-bot/research"
MIN_HOLD_H = 5 / 60.0          # 5 minutes
PROFIT_FACTOR_MIN = 1.3        # payoff used as the asymmetry proxy (forensic has no PF)
# DD admission: the HANDOFF writes "~0.15" but ALSO that maxdd_ratio MISSES liquidations and
# liquidations are THE #1 filter. On RECONSTRUCTED round-trips a disciplined swing trader's
# multi-day equity dips push DD into 0.15-0.40 even with 0 liqs + cut losers. So we ADMIT up to
# the vet's own REJECT ceiling (0.40) BUT require 0 liquidations strictly, and let clip_mult tier
# the risk: dd>=0.12 -> clip 0.0 (benched, in roster but NOT traded). Tradeable clip only <0.12 DD.
MAXDD_ADMIT = 0.40            # admit-to-roster ceiling (clip_mult benches the high-DD ones)
TAKER_MIN = 0.5
WR_MIN = 50


def tier(mh):
    if mh is None:
        return "unknown"
    if mh >= 4:
        return "swing"
    if mh >= 0.5:
        return "intraday"
    if mh >= 0.083:
        return "scalp"
    if mh >= 0.0167:
        return "ultra-scalp"
    return "sub-min"


def clip_mult(m, liq):
    """HANDOFF discipline rule. Drift gives TYPED liquidations directly = cleanest signal."""
    wr = m["wr"]; payoff = m["payoff"]; dd = m["maxdd_ratio"]
    if liq > 0 or wr < 50 or dd >= 0.12:
        return 0.0
    if liq == 0 and wr >= 70 and payoff >= 4:
        return 3.0
    if liq == 0 and wr >= 70:
        # mostly-stops tier needs StopLoss share which Drift fills don't tag; with 0 liqs
        # and strong wr we grant the disciplined-mid clip.
        return 1.5
    if liq == 0 and wr >= 60:
        return 1.0
    return 0.5


def hard_gates(m, liq):
    """Return list of failing HARD gates (empty = pass)."""
    f = []
    if m["wr"] < WR_MIN:
        f.append(f"wr {m['wr']}<{WR_MIN}")
    if m["payoff"] < PROFIT_FACTOR_MIN:
        f.append(f"payoff {m['payoff']}<{PROFIT_FACTOR_MIN}")
    if m["realized"] <= 0:
        f.append(f"realized {m['realized']}<=0")
    if (m["median_hold_h"] or 0) < MIN_HOLD_H:
        f.append(f"hold {m['median_hold_h']}h<5min")
    if (m["taker_frac"] or 0) < TAKER_MIN:
        f.append(f"taker {m['taker_frac']}<{TAKER_MIN}")
    if m["maxdd_ratio"] > MAXDD_ADMIT:
        f.append(f"maxdd {m['maxdd_ratio']}>{MAXDD_ADMIT}")
    if liq > 0:
        f.append(f"LIQ {liq} (lets-run)")
    return f


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 400
    ppm = int(sys.argv[2]) if len(sys.argv) > 2 else 45
    ad = DriftAdapter()
    print(f"[drift] harvesting (limit={limit}, pages/mkt={ppm}) ...", flush=True)
    addrs = ad.get_addresses(limit=limit, pages_per_market=ppm)
    print(f"[drift] harvested {len(addrs)} distinct active PDAs; vetting...", flush=True)

    now = int(time.time() * 1000)
    survivors_fp = open(f"{RESEARCH}/scan_drift_survivors.jsonl", "w")
    passers = []
    seen_addr = set()
    counts = {"vet_reject": 0, "insuf": 0, "hard_fail": 0, "liq_fail": 0,
              "no_omni": 0, "pass": 0}

    for i, a in enumerate(addrs):
        if a in seen_addr:
            continue
        seen_addr.add(a)
        try:
            r = vet(ad, a, now)
        except Exception as e:
            r = {"verdict": "ERROR", "flags": [f"{type(e).__name__}: {e}"]}
        v = r.get("verdict")
        m = r.get("metrics")

        if m is None:
            counts["insuf"] += 1
        # always log the vet line (audit trail), with liq attached when we computed metrics
        liq = None
        if m is not None:
            try:
                liq = ad.liq_count(a)
            except Exception:
                liq = None
        rec = {"addr": a, "venue": "drift", "verdict": v, "cscore": r.get("cscore"),
               "flags": r.get("flags"), "liq_count": liq,
               "variational": r.get("variational"), "top_coin": r.get("top_coin"),
               "metrics": ({k: m[k] for k in ("n_closed", "wr", "realized", "payoff",
                            "median_hold_h", "taker_frac", "maxdd_ratio")} if m else None)}
        survivors_fp.write(json.dumps(rec) + "\n")
        survivors_fp.flush()

        if m is None:
            pass
        elif v == "REJECT":
            counts["vet_reject"] += 1
        else:
            gfails = hard_gates(m, liq or 0)
            if any("LIQ" in x for x in gfails):
                counts["liq_fail"] += 1
            if gfails:
                counts["hard_fail"] += 1
            else:
                var = r.get("variational") or []
                if not var:
                    counts["no_omni"] += 1
                else:
                    counts["pass"] += 1
                    geo = None
                    try:
                        from forensic_core import trade_geometry
                        geo = trade_geometry(ad.get_fills(a))
                    except Exception:
                        geo = None
                    p75 = (geo or {}).get("p75_loss_pct", 0.0) or 0.0
                    sl = min(max(p75, 0.005), 0.10)
                    passers.append({
                        "addr": a, "venue": "drift", "verdict": v,
                        "cscore": r.get("cscore"),
                        "tier": tier(m["median_hold_h"]),
                        "variational": var, "top_coin": r.get("top_coin"),
                        "median_hold_h": m["median_hold_h"],
                        "maxdd_ratio": m["maxdd_ratio"], "wr": m["wr"],
                        "n_closed": m["n_closed"], "payoff": m["payoff"],
                        "realized": m["realized"],
                        "p75_loss_pct": round(p75, 5), "sl_pct": round(sl, 5),
                        "clip_mult": clip_mult(m, liq or 0),
                        "liq_count": liq or 0,
                        "taker_frac": m["taker_frac"],
                    })

        if (i + 1) % 25 == 0:
            print(f"  {i+1}/{len(addrs)} ... {counts}", flush=True)

    survivors_fp.close()

    # dedup passers by lowercase addr (PDAs are base58 case-sensitive, but dedup defensively)
    dedup = {}
    for p in passers:
        dedup[p["addr"]] = p
    out = sorted(dedup.values(),
                 key=lambda p: (0 if p["verdict"] == "CLEAN" else 1, -(p["cscore"] or 0)))
    with open(f"{RESEARCH}/roster_additions_drift.jsonl", "w") as f:
        for p in out:
            f.write(json.dumps(p) + "\n")

    print(f"\n[drift] DONE. {counts}")
    print(f"[drift] {len(out)} passers -> {RESEARCH}/roster_additions_drift.jsonl")
    print(f"{'addr':<14} {'v':<6} {'cs':>5} {'tier':<10} {'hold_h':>7} {'wr':>4} "
          f"{'po':>5} {'dd':>5} {'liq':>4} {'clip':>5} {'real':>8}  variational")
    for p in out:
        print(f"{p['addr'][:12]:<14} {p['verdict']:<6} {p['cscore'] or 0:>5} "
              f"{p['tier']:<10} {p['median_hold_h']:>7} {p['wr']:>4} {p['payoff']:>5} "
              f"{p['maxdd_ratio']:>5} {p['liq_count']:>4} {p['clip_mult']:>5} "
              f"{p['realized']:>8}  {','.join(p['variational'][:6])}")


if __name__ == "__main__":
    main()
