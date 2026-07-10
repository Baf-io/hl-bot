#!/usr/bin/env python3
"""
Dedicated Pacifica scan -> survivor pool + roster-ready additions, in ONE pass.

Extends the hl-bot multi-venue framework for Pacifica (Solana perps). For each pre-screened
leaderboard trader it runs the SAME forensic (base.vet -> forensic_core + trust_forensic
gates), THEN layers Pacifica's killer advantage — a DIRECT on-tape liquidation count
(liq_stats via the `cause` field) — which the maxdd_ratio field misses. Applies the HARD
roster gates from HANDOFF_WIDEN_ROSTER.md and emits the copyable_db schema with clip_mult.

  python scan_pacifica.py [limit]      # default 250

Outputs (NEVER touches the live roster / services):
  research/scan_pacifica_survivors.jsonl   — every CLEAN/WATCH survivor (+liq + metrics)
  research/roster_additions_pacifica.jsonl — gate-passing, Omni-mapped, deduped additions
"""
import sys, json, time
sys.path.insert(0, "/root/hl-bot/venues"); sys.path.insert(0, "/root/hl-bot/scripts")
sys.path.insert(0, "/root/hl-bot")
from pacifica import PacificaAdapter
from base import vet
from forensic_core import trade_geometry

RESEARCH = "/root/hl-bot/research"
EXISTING = f"{RESEARCH}/copyable_db.jsonl"


def tier(mh):
    if mh is None: return "unknown"
    if mh >= 4: return "swing"
    if mh >= 0.5: return "intraday"
    if mh >= 0.083: return "scalp"            # >=5min
    if mh >= 0.0167: return "ultra-scalp"     # >=1min
    return "sub-min"


def clip_mult(wr, payoff, n_liq, liq_rate, maxdd_ratio, sl_share=None):
    """HANDOFF clip_mult rule, driven by Pacifica's direct liquidation count."""
    if wr < 50 or maxdd_ratio >= 0.12 or liq_rate > 0.15:
        return 0.0
    if n_liq == 0 and wr >= 70 and payoff >= 4:
        return 3.0
    if n_liq == 0:
        return 1.5
    if liq_rate <= 0.15 and wr >= 70:
        return 1.0
    return 0.5


def load_existing_addrs():
    addrs = set()
    try:
        for line in open(EXISTING):
            line = line.strip()
            if line:
                a = json.loads(line).get("addr")
                if a:
                    addrs.add(a.lower())
    except FileNotFoundError:
        pass
    return addrs


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 250
    ad = PacificaAdapter()
    addrs = ad.get_addresses(limit=limit)
    print(f"[pacifica] pre-screened {len(addrs)} addresses; vetting...", flush=True)
    existing = load_existing_addrs()
    print(f"[pacifica] {len(existing)} addrs already in copyable_db (dedup target)", flush=True)

    survivors, additions = [], []
    counts = {}
    gate_funnel = {"vetted": 0, "clean_watch": 0, "wr>=50": 0, "pf>=1.3": 0,
                   "realized>0": 0, "hold>=5min": 0, "taker>=0.5": 0, "maxdd<=0.15": 0,
                   "liq_ok": 0, "omni": 0, "PASS": 0}

    sf = open(f"{RESEARCH}/scan_pacifica_survivors.jsonl", "w")
    for i, a in enumerate(addrs):
        try:
            r = vet(ad, a)
        except Exception as e:
            r = {"verdict": "ERROR", "flags": [f"{type(e).__name__}: {e}"]}
        v = r.get("verdict"); counts[v] = counts.get(v, 0) + 1
        gate_funnel["vetted"] += 1
        if v not in ("CLEAN", "WATCH"):
            if (i + 1) % 20 == 0:
                print(f"  {i+1}/{len(addrs)} {counts}", flush=True)
            continue
        gate_funnel["clean_watch"] += 1
        m = r.get("metrics") or {}
        try:
            liq = ad.liq_stats(a)
        except Exception as e:
            liq = {"n_liq": -1, "n_close": 0, "liq_rate": 0.0}
        g = trade_geometry(ad.get_fills(a)) or {}
        mh = m.get("median_hold_h")
        rec = {
            "addr": a, "venue": "pacifica", "verdict": v, "cscore": r.get("cscore"),
            "tier": tier(mh), "flags": r.get("flags"),
            "variational": r.get("variational"), "top_coin": r.get("top_coin"),
            "median_hold_h": mh, "maxdd_ratio": m.get("maxdd_ratio"),
            "wr": m.get("wr"), "n_closed": m.get("n_closed"), "payoff": m.get("payoff"),
            "realized": m.get("realized"), "taker_frac": m.get("taker_frac"),
            "p75_loss_pct": g.get("p75_loss_pct"),
            "liq_count": liq["n_liq"], "liq_rate": liq["liq_rate"], "n_close_liqstat": liq["n_close"],
        }
        survivors.append(rec)
        sf.write(json.dumps(rec) + "\n"); sf.flush()

        # ---- HARD roster gates (HANDOFF_WIDEN_ROSTER.md) ----
        wr = m.get("wr") or 0
        payoff = m.get("payoff") or 0          # avg_win/avg_loss == profit_factor proxy
        realized = m.get("realized") or 0
        taker = m.get("taker_frac")
        taker = 1.0 if taker is None else taker
        maxdd = m.get("maxdd_ratio") or 0
        var = r.get("variational") or []
        reasons = []
        if wr >= 50: gate_funnel["wr>=50"] += 1
        else: reasons.append("wr<50")
        if payoff >= 1.3: gate_funnel["pf>=1.3"] += 1
        else: reasons.append(f"payoff<1.3 ({payoff})")
        if realized > 0: gate_funnel["realized>0"] += 1
        else: reasons.append("realized<=0")
        if mh is not None and mh >= 0.083: gate_funnel["hold>=5min"] += 1   # >=5min
        else: reasons.append(f"hold<5min ({mh})")
        if taker >= 0.5: gate_funnel["taker>=0.5"] += 1
        else: reasons.append(f"maker-heavy ({taker})")
        if maxdd <= 0.15: gate_funnel["maxdd<=0.15"] += 1
        else: reasons.append(f"maxdd>0.15 ({maxdd})")
        # #1 filter: liquidations. zero/low liq required.
        if liq["n_liq"] <= 0 or (liq["n_liq"] <= 2 and liq["liq_rate"] <= 0.05):
            gate_funnel["liq_ok"] += 1
        else:
            reasons.append(f"liquidations (n={liq['n_liq']}, rate={liq['liq_rate']})")
        if var: gate_funnel["omni"] += 1
        else: reasons.append("no Omni-listed market")

        if reasons:
            if (i + 1) % 20 == 0:
                print(f"  {i+1}/{len(addrs)} {counts}", flush=True)
            continue

        p75 = g.get("p75_loss_pct") or 0.0
        sl_pct = round(min(max(p75, 0.005), 0.10), 4)   # clamp 0.5%..10%
        cm = clip_mult(wr, payoff, liq["n_liq"], liq["liq_rate"], maxdd)
        add = {
            "addr": a, "venue": "pacifica", "verdict": v, "cscore": r.get("cscore"),
            "tier": tier(mh), "variational": var, "top_coin": r.get("top_coin"),
            "median_hold_h": mh, "maxdd_ratio": maxdd, "wr": wr, "n_closed": m.get("n_closed"),
            "payoff": payoff, "realized": realized,
            "p75_loss_pct": round(p75, 4), "sl_pct": sl_pct, "clip_mult": cm,
            "liq_count": liq["n_liq"],
        }
        additions.append(add)
        gate_funnel["PASS"] += 1
        print(f"  PASS {a[:8]} wr{wr} pf{payoff} hold{mh}h liq{liq['n_liq']} "
              f"dd{maxdd} var{var} clip{cm}", flush=True)
        if (i + 1) % 20 == 0:
            print(f"  {i+1}/{len(addrs)} {counts}", flush=True)
    sf.close()

    # dedup additions vs existing roster
    deduped = [x for x in additions if x["addr"].lower() not in existing]
    with open(f"{RESEARCH}/roster_additions_pacifica.jsonl", "w") as f:
        for x in deduped:
            f.write(json.dumps(x) + "\n")

    print("\n==== FUNNEL ====")
    for k, val in gate_funnel.items():
        print(f"  {k:14} {val}")
    print(f"verdicts: {counts}")
    print(f"survivors(CLEAN/WATCH): {len(survivors)}")
    print(f"additions(passed ALL gates): {len(additions)}  deduped-new: {len(deduped)}")
    print("\n==== PASSERS ====")
    print(f"{'addr':12} {'tier':10} {'wr':>3} {'pf':>5} {'hold_h':>8} {'liq':>3} {'dd':>5} {'clip':>4} var")
    for x in sorted(deduped, key=lambda z: -(z.get("cscore") or 0)):
        print(f"{x['addr'][:12]} {x['tier']:10} {x['wr']:>3} {x['payoff']:>5} "
              f"{str(x['median_hold_h']):>8} {x['liq_count']:>3} {x['maxdd_ratio']:>5} "
              f"{x['clip_mult']:>4} {x['variational']}")


if __name__ == "__main__":
    main()
