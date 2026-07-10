#!/usr/bin/env python3
"""
Fast post-process: regenerate research/roster_additions_drift.jsonl from the already-vetted
research/scan_drift_survivors.jsonl (no re-harvest / no re-vet). Applies the SAME hard gates +
0-liq filter + clip_mult as scan_drift_survivors.py, and re-fetches fills ONLY for the handful
of passers to compute p75_loss/sl_pct (and falls back cleanly when geometry is None).
"""
import sys, json
sys.path.insert(0, "/root/hl-bot/scripts")
sys.path.insert(0, "/root/hl-bot")
sys.path.insert(0, "/root/hl-bot/venues")
from drift import DriftAdapter
from forensic_core import trade_geometry
from scan_drift_survivors import hard_gates, clip_mult, tier

RESEARCH = "/root/hl-bot/research"
ad = DriftAdapter()

rows = [json.loads(l) for l in open(f"{RESEARCH}/scan_drift_survivors.jsonl") if l.strip()]
passers = {}
for r in rows:
    m = r.get("metrics")
    if not m:
        continue
    if r.get("verdict") not in ("CLEAN", "WATCH"):
        # HONOR the framework verdict. The vet's REJECT fires on MARTINGALE (averages into
        # losers), STALE (>14d inactive), one-trade-dependent (>50% from 1 trip) and deep DD —
        # all of which WILL bleed us (we stop out where they martingale back). Do NOT override.
        continue
    liq = r.get("liq_count")
    if liq is None:
        continue
    var = r.get("variational") or []
    if not var:
        continue
    gfails = hard_gates(m, liq)
    if gfails:
        continue
    addr = r["addr"]
    geo = None
    try:
        geo = trade_geometry(ad.get_fills(addr))
    except Exception:
        geo = None
    p75 = (geo or {}).get("p75_loss_pct", 0.0) or 0.0
    # fallback: geometry None on heavy traders (page-cap truncates its pairing) -> derive a
    # conservative stop from median_loss if available, else default 4% (mid of the 0.5-10 clamp).
    if p75 <= 0:
        p75 = (geo or {}).get("median_loss_pct", 0.0) or 0.04
    sl = min(max(p75, 0.005), 0.10)
    passers[addr] = {
        "addr": addr, "venue": "drift", "verdict": r.get("verdict"),
        "cscore": r.get("cscore"),
        "tier": tier(m["median_hold_h"]),
        "variational": var, "top_coin": r.get("top_coin"),
        "median_hold_h": m["median_hold_h"], "maxdd_ratio": m["maxdd_ratio"],
        "wr": m["wr"], "n_closed": m["n_closed"], "payoff": m["payoff"],
        "realized": m["realized"], "p75_loss_pct": round(p75, 5),
        "sl_pct": round(sl, 5), "clip_mult": clip_mult(m, liq),
        "liq_count": liq, "taker_frac": m["taker_frac"],
    }

out = sorted(passers.values(),
             key=lambda p: (0 if p["verdict"] == "CLEAN" else 1, -(p["cscore"] or 0)))
with open(f"{RESEARCH}/roster_additions_drift.jsonl", "w") as f:
    for p in out:
        f.write(json.dumps(p) + "\n")

print(f"{len(out)} passers -> {RESEARCH}/roster_additions_drift.jsonl\n")
hdr = (f"{'addr':<13}{'v':<7}{'tier':<10}{'hold_h':>8}{'wr':>4}{'po':>6}{'dd':>6}"
       f"{'liq':>4}{'clip':>5}{'sl%':>7}{'real':>9}  variational")
print(hdr)
for p in out:
    print(f"{p['addr'][:11]:<13}{p['verdict']:<7}{p['tier']:<10}{p['median_hold_h']:>8}"
          f"{p['wr']:>4}{p['payoff']:>6}{p['maxdd_ratio']:>6}{p['liq_count']:>4}"
          f"{p['clip_mult']:>5}{p['sl_pct']*100:>6.1f}{p['realized']:>9}  "
          f"{','.join(p['variational'][:6])}")
