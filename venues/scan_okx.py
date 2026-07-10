#!/usr/bin/env python3
"""
scan_okx — harvest OKX copy-trading lead traders, vet them on RAW round-trips through the
SAME hl-bot forensic (forensic_core + trust_forensic gates), apply the HANDOFF hard gates +
the #1 LIQUIDATION filter + the Omni-market filter, and stage passers for the roster.

Outputs (does NOT touch the live roster or any service):
  research/scan_okx_survivors.jsonl   — every trust-survivor (CLEAN/WATCH) + raw metrics
  research/roster_additions_okx.jsonl — FINAL passers in copyable_db.jsonl schema

Vetting (all from RAW public-subpositions-history; OKX summary stats NEVER trusted):
  wr>=50, profit_factor(payoff)>=1.3, realized>0, median_hold>=~5min (reject sub-min),
  taker_frac>=0.5 (OKX copytrade leads are takers), maxdd<=0.15, LIQUIDATIONS inferred
  (pnl<=-0.9*margin) — high count => "lets-run" => REJECT.
"""
import sys, json, time, statistics as st
sys.path.insert(0, "/root/hl-bot/venues"); sys.path.insert(0, "/root/hl-bot/scripts")
from okx import OKXAdapter
from forensic_core import metrics_from_fills, trade_geometry
import trust_forensic as tf

RESEARCH = "/root/hl-bot/research"
MIN_HOLD_MIN = 5.0          # reject sub-5min ultra-scalp (browser-lag eats edge)
MAXDD_CAP = 0.15
PF_MIN = 1.3
WR_MIN = 50
TAKER_MIN = 0.5
LIQ_RATE_REJECT = 0.20     # liq_rate above this => chronic liquidator => reject/drop
LIQ_N_REJECT = 5           # OR an absolute liq count this high on a small book


def tier(mh_h):
    if mh_h is None: return "unknown"
    if mh_h >= 4: return "swing"
    if mh_h >= 0.5: return "intraday"
    if mh_h >= 0.083: return "scalp"
    if mh_h >= 0.0167: return "ultra-scalp"
    return "sub-min"


def profit_factor(rows):
    """Gross profit / gross loss from raw closed round-trips (pnl rows)."""
    gp = sum(float(r["pnl"]) for r in rows if float(r["pnl"]) > 0)
    gl = sum(-float(r["pnl"]) for r in rows if float(r["pnl"]) < 0)
    if gl <= 0:
        return 99.0 if gp > 0 else 0.0
    return round(gp / gl, 2)


def clip_mult(wr, payoff, n_liq, liq_rate, maxdd_ratio):
    if wr < WR_MIN or maxdd_ratio >= 0.12 or liq_rate > LIQ_RATE_REJECT or n_liq >= LIQ_N_REJECT:
        return 0.0
    if n_liq == 0 and wr >= 70 and payoff >= 4:
        return 3.0
    if n_liq == 0:
        return 1.5
    if liq_rate <= 0.15 and wr >= 70:
        return 1.0
    return 0.5


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 400
    ad = OKXAdapter()
    addrs = ad.get_addresses(limit=limit)
    print("[okx] harvested %d unique lead uniqueCodes; vetting on raw round-trips..." % len(addrs),
          flush=True)

    survivors_fp = "%s/scan_okx_survivors.jsonl" % RESEARCH
    counts = {}
    gate_fails = {}
    survivors = []          # full records for survivors (CLEAN/WATCH that also pass hard gates)
    traps = []              # looked-good-on-summary, failed-on-raw

    sf = open(survivors_fp, "w")
    for i, uc in enumerate(addrs):
        try:
            raw = ad._raw_history(uc)
            rows = [r for r in raw if str(r.get("closeTime") or "").strip()
                    and str(r.get("openTime") or "").strip()]
            if len(rows) < 10:
                counts["INSUFFICIENT"] = counts.get("INSUFFICIENT", 0) + 1
                continue
            fills = ad.get_fills(uc)
            m = metrics_from_fills(fills, ad.get_positions(uc), int(time.time() * 1000))
            if m is None:
                counts["INSUFFICIENT"] = counts.get("INSUFFICIENT", 0) + 1
                continue

            # framework verdict (forensic gates)
            fails = tf.gates(m)
            yells = tf.warns(m)
            base_verdict = "REJECT" if (fails or m["realized"] <= 0) else ("WATCH" if yells else "CLEAN")

            # raw-row truths
            liq = ad.count_liquidations(uc, raw)       # uses all rows w/ margin
            pf = profit_factor(rows)
            geo = trade_geometry(fills) or {}
            p75_loss = geo.get("p75_loss_pct", 0.0)
            coins = sorted({(r["instId"].split("-")[0]) for r in rows})
            var = sorted({c for c in coins if ad.to_variational(c)})
            from collections import Counter
            top_coin = Counter(r["instId"].split("-")[0] for r in rows).most_common(1)[0][0]
            med_hold_min = m["median_hold_h"] * 60

            meta = ad._lead_meta.get(uc, {})
            okx_winratio = meta.get("winRatio")

            # ---- HARD GATES (HANDOFF) ----
            hard_fails = []
            if m["realized"] <= 0:
                hard_fails.append("net-losing (realized $%d)" % m["realized"])
            if m["wr"] < WR_MIN:
                hard_fails.append("wr %d%% < 50%%" % m["wr"])
            if pf < PF_MIN:
                hard_fails.append("profit_factor %.2f < 1.3" % pf)
            if med_hold_min < MIN_HOLD_MIN:
                hard_fails.append("median_hold %.1fmin < 5min (ultra-scalp)" % med_hold_min)
            if (m["taker_frac"] or 0) < TAKER_MIN:
                hard_fails.append("taker_frac %.2f < 0.5" % m["taker_frac"])
            if m["maxdd_ratio"] > MAXDD_CAP:
                hard_fails.append("maxdd_ratio %.2f > 0.15" % m["maxdd_ratio"])
            if liq["liq_rate"] > LIQ_RATE_REJECT or liq["n_liq"] >= LIQ_N_REJECT:
                hard_fails.append("LIQUIDATIONS n=%d rate=%.3f (lets-run)" % (liq["n_liq"], liq["liq_rate"]))
            if fails:
                hard_fails.append("forensic: " + "; ".join(fails))
            if not var:
                hard_fails.append("no Omni-tradeable coin")

            rec = {
                "addr": uc, "venue": "okx", "verdict": base_verdict,
                "cscore": tf.cscore(m), "tier": tier(m["median_hold_h"]),
                "variational": var, "top_coin": top_coin,
                "median_hold_h": m["median_hold_h"], "median_hold_min": round(med_hold_min, 1),
                "maxdd_ratio": m["maxdd_ratio"], "wr": m["wr"], "n_closed": m["n_closed"],
                "n_subpos": len(rows), "payoff": m["payoff"], "profit_factor": pf,
                "realized": m["realized"], "taker_frac": m["taker_frac"],
                "n_liq": liq["n_liq"], "liq_rate": liq["liq_rate"],
                "p75_loss_pct": p75_loss, "okx_winratio": okx_winratio,
                "coins": coins, "hard_fails": hard_fails,
            }

            v = base_verdict
            counts[v] = counts.get(v, 0) + 1
            if v in ("CLEAN", "WATCH"):
                sf.write(json.dumps(rec) + "\n"); sf.flush()

            if not hard_fails and v in ("CLEAN", "WATCH"):
                survivors.append(rec)
            else:
                # trap detection: OKX summary winRatio looked good (>=0.6) but raw fails
                try:
                    owr = float(okx_winratio) if okx_winratio is not None else 0
                except (ValueError, TypeError):
                    owr = 0
                if owr >= 0.6 and hard_fails:
                    traps.append({"addr": uc, "okx_winRatio": owr, "raw_wr": m["wr"],
                                  "realized": m["realized"], "n_liq": liq["n_liq"],
                                  "fails": hard_fails[:3]})
                for hf in hard_fails:
                    key = hf.split(" ")[0].split("(")[0]
                    gate_fails[key] = gate_fails.get(key, 0) + 1

        except Exception as e:
            counts["ERROR"] = counts.get("ERROR", 0) + 1
            print("  ERR %s: %s: %s" % (uc, type(e).__name__, e), flush=True)
        if (i + 1) % 25 == 0:
            print("  %d/%d ... verdicts=%s survivors=%d" % (i + 1, len(addrs), counts, len(survivors)),
                  flush=True)
    sf.close()

    # ---- final roster additions (copyable_db schema) ----
    # dedup existing roster addresses
    existing = set()
    try:
        for line in open("%s/copyable_db.jsonl" % RESEARCH):
            line = line.strip()
            if line:
                existing.add(json.loads(line).get("addr", "").lower())
    except FileNotFoundError:
        pass

    add_fp = "%s/roster_additions_okx.jsonl" % RESEARCH
    seen, additions = set(), []
    survivors.sort(key=lambda r: (0 if r["verdict"] == "CLEAN" else 1, -(r["cscore"] or 0)))
    with open(add_fp, "w") as af:
        for r in survivors:
            key = r["addr"].lower()
            if key in seen or key in existing:
                continue
            seen.add(key)
            sl = max(0.005, min(0.10, r["p75_loss_pct"] or 0.04))
            cm = clip_mult(r["wr"], r["payoff"], r["n_liq"], r["liq_rate"], r["maxdd_ratio"])
            out = {
                "addr": r["addr"], "venue": "okx", "verdict": ("CLEAN" if r["verdict"] == "CLEAN" else "WATCH"),
                "cscore": r["cscore"], "tier": r["tier"], "variational": r["variational"],
                "top_coin": r["top_coin"], "median_hold_h": r["median_hold_h"],
                "maxdd_ratio": r["maxdd_ratio"], "wr": r["wr"], "n_closed": r["n_closed"],
                "payoff": r["payoff"], "realized": r["realized"],
                "p75_loss_pct": round(r["p75_loss_pct"], 4), "sl_pct": round(sl, 4),
                "clip_mult": cm,
            }
            af.write(json.dumps(out) + "\n")
            additions.append(out)

    print("\n[okx] DONE.")
    print("verdicts:", counts)
    print("hard-gate fail tally:", gate_fails)
    print("trust-survivors (CLEAN/WATCH):", sum(1 for v in ('CLEAN', 'WATCH') for _ in [0]) and "")
    print("final passers (all hard gates + Omni):", len(additions))
    print("-> %s" % survivors_fp)
    print("-> %s" % add_fp)
    print("\nFINAL PASSERS:")
    for a in additions:
        print("  %-18s %-8s cs%5s wr%3d%% pf? payoff%6s hold%6.2fh DD%4d%% liq? clip%3s %s top=%s"
              % (a["addr"], a["verdict"], a["cscore"], a["wr"], a["payoff"],
                 a["median_hold_h"], int(a["maxdd_ratio"] * 100), a["clip_mult"],
                 ",".join(a["variational"][:5]), a["top_coin"]))
    if traps:
        print("\nTRAPS (OKX summary winRatio>=60%% but FAILED on raw rows):")
        for t in traps[:20]:
            print("  %-18s okxWR=%.0f%% rawWR=%d%% realized=$%d liq=%d :: %s"
                  % (t["addr"], t["okx_winRatio"] * 100, t["raw_wr"], t["realized"],
                     t["n_liq"], " | ".join(t["fails"])))


if __name__ == "__main__":
    main()
