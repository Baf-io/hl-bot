#!/usr/bin/env python3
"""
skill_rank.py — SKILL / DE-LUCK layer on top of the existing hl-bot forensic pipeline.

Reads:  all research/scan_*_survivors.jsonl + research/copyable_db.jsonl (dedup by addr+venue)
Resolves: fresh fills via HL adapter (hl venue) and Ostium adapter (ostium venue).
          drift/gmx/injective/pacifica skipped (adapters broken or no fill-level data).
Computes:
  1. deflated_sharpe  — Bailey/Lopez-de-Prado PSR haircut on daily Sharpe
  2. oos_thirds_stable— WR diff across thirds <=20pts (from trust_forensic logic)
  3. pre_pump_positive— net-PnL on trades opened BEFORE 2026-02-01 (pre-BTC-pump)
  4. maxdd_ratio, payoff, concentration  — from forensic_core
  5. skill_score 0-100  — combines all above; short lucky runs get crushed
Output: research/skill_ranked.jsonl (does NOT touch copyable_db.jsonl)
"""
import sys, os, json, time, math, statistics as st
sys.path.insert(0, "/root/hl-bot")
sys.path.insert(0, "/root/hl-bot/venues")
sys.path.insert(0, "/root/hl-bot/scripts")

import trust_forensic as tf
from forensic_core import metrics_from_fills

# PRE-PUMP CUTOFF: 2026-02-01 00:00 UTC
PRE_PUMP_CUTOFF_MS = int(1738368000 * 1000)

# OMNI / VARIATIONAL UNIVERSE
UNIV_FILE = "/opt/bafscaper/equities_copy/variational_assets.txt"
with open(UNIV_FILE) as f:
    OMNI = set(t.strip().upper() for t in f.read().split() if t.strip())
ALIAS = {"WTI": "CL", "NDX": "QQQ", "SPX": "US500", "DJI": "US30", "US100": "QQQ",
         "BRENT": "CL", "HG": "COPPER"}

def to_omni(sym):
    s = str(sym).strip().upper()
    s = ALIAS.get(s, s)
    return s if s in OMNI else None

# INPUT FILES
INPUT_FILES = [
    "/root/hl-bot/research/copyable_db.jsonl",
    "/root/hl-bot/research/scan_hl_survivors.jsonl",
    "/root/hl-bot/research/scan_v2_survivors.jsonl",
    "/root/hl-bot/research/scan_v2_2_survivors.jsonl",
    "/root/hl-bot/research/scan_ostium_survivors.jsonl",
    "/root/hl-bot/research/scan_hyperdash_survivors.jsonl",
]
# skip drift/gmx/pacifica/injective: no fill-level data or adapters under construction

OUTPUT = "/root/hl-bot/research/skill_ranked.jsonl"
LIVE_ROSTER = "/root/hl-bot/research/copyable_db.jsonl"

# LOAD UNIVERSE
universe = {}   # (addr_lower, venue) -> record
for fn in INPUT_FILES:
    if not os.path.exists(fn):
        print(f"  [skip] {fn} -- not found")
        continue
    for line in open(fn):
        line = line.strip()
        if not line:
            continue
        r = json.loads(line)
        addr = r.get("addr", "").lower()
        venue = r.get("venue", "hl")
        if not addr:
            continue
        # Only process hl and ostium (stable adapters)
        if venue not in ("hl", "ostium"):
            continue
        key = (addr, venue)
        if key not in universe:
            universe[key] = r

live_roster_addrs = set()
for line in open(LIVE_ROSTER):
    line = line.strip()
    if line:
        r = json.loads(line)
        live_roster_addrs.add(r.get("addr", "").lower())

print(f"[universe] {len(universe)} unique (addr, venue) pairs to process")
by_venue = {}
for a, v in universe:
    by_venue.setdefault(v, 0)
    by_venue[v] += 1
for v, n in sorted(by_venue.items()):
    print(f"  {v}: {n}")


def deflated_sharpe(sharpe, n_obs, skew, kurt):
    """
    Probabilistic Sharpe Ratio (Bailey/Lopez-de-Prado).
    P(SR* > 0) — probability the observed Sharpe is real, not luck.
    Returns PSR in [0, 1]. Below 0.5 = probably luck.
    """
    if n_obs < 5 or sharpe <= 0:
        return 0.0
    skew = max(-3.0, min(3.0, skew))
    kurt = max(1.0, min(10.0, kurt))   # excess kurtosis; normal=0
    var_adj = 1.0 - skew * sharpe + ((kurt - 1) / 4.0) * (sharpe ** 2)
    if var_adj <= 0:
        var_adj = 1.0
    z = math.sqrt(n_obs - 1) * sharpe / math.sqrt(var_adj)
    try:
        psr = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    except Exception:
        psr = 0.5
    return round(psr, 4)


def daily_stats(fills):
    """Compute daily PnL series: mean, std, skew, excess-kurtosis, n_days."""
    import datetime as dt
    from collections import defaultdict
    daily = defaultdict(float)
    for f in fills:
        t = int(f.get("time", 0))
        pnl = float(f.get("closedPnl", 0) or 0)
        if t > 0:
            d = dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).strftime("%Y-%m-%d")
            daily[d] += pnl
    vals = list(daily.values())
    if len(vals) < 5:
        return None
    mean = st.mean(vals)
    sd = st.pstdev(vals)
    if sd == 0:
        return None
    n = len(vals)
    z = [(v - mean) / sd for v in vals]
    skew = sum(x**3 for x in z) / n
    kurt = sum(x**4 for x in z) / n - 3   # excess kurtosis
    sharpe = mean / sd   # daily (not annualized)
    return {"daily_mean": mean, "daily_sd": sd, "sharpe": sharpe,
            "skew": skew, "kurt": kurt, "n_days": n}


def pre_pump_pnl(fills):
    """
    Net realized PnL on trades opened BEFORE PRE_PUMP_CUTOFF_MS (2026-02-01).
    FIFO open-stack: match close legs to their open legs by coin+order.
    Returns: (net_pnl, n_closed_pre, has_pre_pump_data)
    """
    from collections import defaultdict, deque
    opens = defaultdict(deque)
    total_pre = 0.0
    n_pre = 0
    has_pre = False
    for f in sorted(fills, key=lambda x: int(x.get("time", 0))):
        coin = f.get("coin", "?")
        t = int(f.get("time", 0))
        pnl = float(f.get("closedPnl", 0) or 0)
        if pnl == 0:
            # open leg
            opens[coin].append(t)
            if t < PRE_PUMP_CUTOFF_MS:
                has_pre = True
        else:
            # close leg: pop oldest open
            if opens[coin]:
                open_t = opens[coin].popleft()
                if open_t < PRE_PUMP_CUTOFF_MS:
                    total_pre += pnl
                    n_pre += 1
    return round(total_pre, 2), n_pre, has_pre


def compute_skill_score(m, psr, thirds_stable, pre_pump_positive, n_closed_pre):
    """
    Composite 0-100 skill score:
      30% deflated Sharpe (PSR)
      20% OOS thirds stability
      20% pre-pump survival
      15% risk-adj return (payoff * (1-maxdd))
      15% low concentration

    Multiplied by sample-size and recency multipliers.
    """
    if m is None:
        return 0.0

    fails = tf.gates(m)
    if fails:
        return 5.0   # gate-failed: crushed but not zero (for visibility)

    # 1. Deflated Sharpe contribution (0-30)
    # PSR <=0.5 maps to 0; PSR=1.0 maps to 30
    psr_norm = max(0.0, (psr - 0.5)) / 0.5   # [0, 1]
    c_psr = psr_norm * 30.0

    # 2. OOS thirds stability (0-20)
    if thirds_stable is True:
        c_thirds = 20.0
    elif thirds_stable is False:
        c_thirds = 5.0
    else:
        c_thirds = 12.0   # insufficient data: partial credit

    # 3. Pre-pump survival (0-20)
    if pre_pump_positive is True:
        c_prepump = 20.0 if n_closed_pre >= 5 else 15.0
    elif pre_pump_positive is False:
        c_prepump = 0.0
    else:
        c_prepump = 10.0   # no pre-pump data: neutral

    # 4. Risk-adj return (0-15)
    payoff = min(m.get("payoff", 0), 8.0)
    dd_penalty = max(0.0, 1.0 - m.get("maxdd_ratio", 0) / 0.4)
    c_risk = min((payoff / 3.0) * dd_penalty * 15.0, 15.0)

    # 5. Concentration penalty (0-15)
    conc = m.get("concentration", 1.0)
    c_conc = max(0.0, (1.0 - conc / 0.5)) * 15.0

    raw = c_psr + c_thirds + c_prepump + c_risk + c_conc

    # Sample size multiplier: penalize short tracks
    n = m.get("n_closed", 0)
    sample_mult = 1.0 if n >= 30 else (0.7 if n >= 15 else 0.4)

    # Recency multiplier: stale = less trustworthy
    recency_d = m.get("recency_d", 0)
    recency_mult = 1.0 if recency_d <= 7 else (0.8 if recency_d <= 14 else 0.5)

    final = raw * sample_mult * recency_mult
    return round(min(final, 100.0), 1)


# PROCESS EACH TRADER
from hl import HLAdapter
from ostium import OstiumAdapter

hl_adapter = HLAdapter()
ost_adapter = OstiumAdapter()

results = []
now_ms = int(time.time() * 1000)
n_skipped = 0

for (addr, venue), rec in sorted(universe.items()):
    print(f"  [{venue}] {addr[:16]}...", flush=True, end=" ")
    try:
        if venue == "hl":
            fills = hl_adapter.get_fills(addr)
            positions = hl_adapter.get_positions(addr)
        elif venue == "ostium":
            fills = ost_adapter.get_fills(addr)
            positions = ost_adapter.get_positions(addr)
        else:
            print(f"SKIP (venue {venue})")
            n_skipped += 1
            continue

        if not fills or len(fills) < 20:
            print(f"SKIP (<20 fills, got {len(fills) if fills else 0})")
            n_skipped += 1
            continue

        m = metrics_from_fills(fills, positions, now_ms)
        if m is None:
            print("SKIP (<8 round-trips)")
            n_skipped += 1
            continue

        ds = daily_stats(fills)
        if ds:
            psr = deflated_sharpe(ds["sharpe"], ds["n_days"], ds["skew"], ds["kurt"])
            sharpe = round(ds["sharpe"], 4)
        else:
            psr = 0.0
            sharpe = m.get("sharpe", 0.0)

        thirds = m.get("wr_thirds", [])
        if len(thirds) >= 2:
            max_swing = max(abs(thirds[i] - thirds[j]) for i in range(len(thirds)) for j in range(i+1, len(thirds)))
            thirds_stable = max_swing <= 20
        else:
            thirds_stable = None

        pp_pnl, n_pre, has_pre = pre_pump_pnl(fills)
        if has_pre:
            pre_pump_positive = pp_pnl > 0
        else:
            pre_pump_positive = None

        all_coins = sorted({f.get("coin", "") for f in fills if f.get("coin", "")})
        omni_markets = sorted({o for c in all_coins for o in ([to_omni(c)] if to_omni(c) else [])})

        ss = compute_skill_score(m, psr, thirds_stable, pre_pump_positive, n_pre)

        out = {
            "addr": addr,
            "venues": [venue],
            "n_closed": m["n_closed"],
            "total_realized": m["realized"],
            "sharpe": sharpe,
            "deflated_sharpe": psr,
            "oos_thirds_stable": thirds_stable,
            "pre_pump_positive": pre_pump_positive,
            "pre_pump_pnl": pp_pnl,
            "n_pre_pump_closed": n_pre,
            "maxdd_ratio": m["maxdd_ratio"],
            "concentration": m["concentration"],
            "payoff": m.get("payoff", 0),
            "wr": m["wr"],
            "wr_thirds": thirds,
            "span_days": m["span"],
            "recency_d": m["recency_d"],
            "skill_score": ss,
            "omni_markets": omni_markets,
            "in_live_roster": addr in live_roster_addrs,
            "cscore": tf.cscore(m),
            "verdict": "REJECT" if tf.gates(m) else ("WATCH" if tf.warns(m) else "CLEAN"),
        }
        results.append(out)
        pp_str = "pos" if pre_pump_positive is True else ("neg" if pre_pump_positive is False else "none")
        print(f"skill={ss:.1f} psr={psr:.3f} prepump={pp_str}({n_pre}) n={m['n_closed']}")

    except Exception as e:
        import traceback
        print(f"ERROR: {e}")
        traceback.print_exc()
        n_skipped += 1

# Sort by skill_score descending
results.sort(key=lambda x: -x["skill_score"])

# Write output
with open(OUTPUT, "w") as f:
    for r in results:
        f.write(json.dumps(r) + "\n")

print(f"\n[done] {len(results)} traders resolved, {n_skipped} skipped -> {OUTPUT}")

# SUMMARY REPORT
print("\n" + "="*70)
print(f"SKILL RANKING SUMMARY -- {len(results)} traders resolved")
print("="*70)

dsa = [r["deflated_sharpe"] for r in results]
if dsa:
    print(f"\nDeflated Sharpe (PSR) distribution:")
    print(f"  median={st.median(dsa):.3f}  mean={st.mean(dsa):.3f}  min={min(dsa):.3f}  max={max(dsa):.3f}")
    buckets = [(0.0, 0.5, "PSR<0.5  (likely luck)"),
               (0.5, 0.7, "0.5-0.7  (marginal)"),
               (0.7, 0.9, "0.7-0.9  (credible)"),
               (0.9, 1.01, "0.9+     (strong signal)")]
    for lo, hi, label in buckets:
        n = sum(1 for v in dsa if lo <= v < hi)
        print(f"  {label}: {n}")

print("\nTOP 15 by skill_score:")
hdr = f"{'#':<3} {'addr':18} {'venue':8} {'skill':6} {'psr':6} {'n':5} {'thirds':7} {'prepump':10} {'realized':>10} {'mxdd':5}"
print(hdr)
print("-"*len(hdr))
for i, r in enumerate(results[:15], 1):
    pp = "pos" if r["pre_pump_positive"] is True else ("neg" if r["pre_pump_positive"] is False else "none")
    th = "stable" if r["oos_thirds_stable"] is True else ("UNSTBL" if r["oos_thirds_stable"] is False else "??")
    print(f"{i:<3} {r['addr'][:18]} {r['venues'][0]:8} {r['skill_score']:6.1f} {r['deflated_sharpe']:6.3f} {r['n_closed']:5} {th:7} {pp:10} {r['total_realized']:>10,} {r['maxdd_ratio']:5.2f}")

print("\nLIVE ROSTER MEMBERS -- skill audit:")
roster_results = [r for r in results if r["in_live_roster"]]
not_resolved = [a for a in live_roster_addrs if not any(r["addr"] == a for r in results)]
if roster_results:
    for r in sorted(roster_results, key=lambda x: x["skill_score"]):
        pp = "pos" if r["pre_pump_positive"] is True else ("neg" if r["pre_pump_positive"] is False else "none")
        flag = ""
        if r["skill_score"] < 30:
            flag = "  *** LOW -- RECONSIDER ***"
        elif r["skill_score"] < 50:
            flag = "  ** MARGINAL **"
        print(f"  skill={r['skill_score']:5.1f}  psr={r['deflated_sharpe']:.3f}  prepump={pp:4}  n={r['n_closed']:4}  verdict={r['verdict']:7}  {r['addr'][:18]}  ({r['venues'][0]}){flag}")
if not_resolved:
    print(f"  (could not resolve {len(not_resolved)} live roster addr(s): {[a[:14] for a in not_resolved]})")
