#!/usr/bin/env python3
"""Full-universe re-map + hard-gate + on-chain liquidation count for survivor pools.
Writes research/roster_additions_proposed.jsonl. READ-ONLY against live roster."""
import sys, json, time
sys.path.insert(0, "/root/hl-bot/venues"); sys.path.insert(0, "/root/hl-bot/scripts"); sys.path.insert(0, "/root/hl-bot")
from collections import Counter
from forensic_core import metrics_from_fills, trade_geometry
from ostium import OstiumAdapter, _gql, CLOSE_ACTIONS
import trust_forensic as tf

RESEARCH = "/root/hl-bot/research"
OMNI = set(open("/opt/bafscaper/equities_copy/variational_assets.txt").read().split())

# Alias map: venue symbol -> Omni instrument (only where the literal symbol isn't on Omni).
ALIAS = {"BRENT": "CL", "WTI": "CL", "NDX": "QQQ", "US100": "QQQ", "NAS100": "QQQ",
         "HG": "COPPER", "UNG": "NATGAS", "GOOG": "GOOGL", "DJI": "US30"}

def to_omni(coin):
    """Map any venue symbol to its Omni instrument, or None. FULL universe, not hardcoded."""
    c = str(coin).upper()
    if ":" in c:
        return None
    if c in OMNI:
        return c
    a = ALIAS.get(c)
    if a and a in OMNI:
        return a
    return None

def gate(m, omni_markets, liq_info):
    """HANDOFF hard gates. Returns (ok, reasons)."""
    r = []
    if not omni_markets: r.append("no Omni-listed market")
    if m["wr"] < 50: r.append("wr<50")
    pf = liq_info.get("profit_factor")
    if pf is not None and pf < 1.3: r.append("pf<1.3")
    if m["realized"] <= 0: r.append("realized<=0")
    mh = m["median_hold_h"]
    if mh is None or mh < 0.083: r.append("median_hold<5min")
    if (m.get("taker_frac") or 1.0) < 0.5: r.append("maker-heavy")
    if m["maxdd_ratio"] > 0.15: r.append("maxDD>0.15")
    return (not r), r

def count_liquidations(addr):
    """Count on-chain Ostium exit orderActions for a trader."""
    actions = Counter(); last = 0; tot_wins = 0.0; tot_losses = 0.0
    for _ in range(25):
        q = ('{ orders(first:1000, where:{trader:"%s", isPending:false, isCancelled:false, '
             'executedAt_gt:%d}, orderBy:executedAt, orderDirection:asc){ orderAction '
             'collateral closePercent amountSentToTrader executedAt } }' % (addr.lower(), last))
        page = _gql(q).get("orders", [])
        if not page: break
        for o in page:
            act = o.get("orderAction")
            actions[act] += 1
            if act in CLOSE_ACTIONS:
                coll = float(o.get("collateral", 0) or 0)/1e6
                frac = float(o.get("closePercent", 10000) or 10000)/10000.0
                pnl = (float(o.get("amountSentToTrader", 0) or 0)/1e6) - coll*frac
                if pnl > 0: tot_wins += pnl
                elif pnl < 0: tot_losses += -pnl
        last = int(page[-1]["executedAt"])
        if len(page) < 1000: break
    n_close = sum(actions[a] for a in CLOSE_ACTIONS)
    liq = actions.get("Liquidation", 0)
    sl = actions.get("StopLoss", 0)
    pf = (tot_wins/tot_losses) if tot_losses > 0 else (10.0 if tot_wins > 0 else 0.0)
    return {"actions": dict(actions), "n_close": n_close, "liq": liq, "stoploss": sl,
            "liq_rate": round(liq/max(n_close,1), 3), "sl_share": round(sl/max(n_close,1), 3),
            "profit_factor": round(pf, 3)}

def clip_mult(liq, wr, payoff, liq_rate, sl_share):
    if liq == 0 and wr >= 70 and payoff >= 4: return 3.0
    if liq == 0: return 1.5
    if sl_share >= 0.7 and liq_rate <= 0.15 and wr >= 70: return 1.0
    if sl_share > 0: return 0.5
    return 0.0

def main():
    existing = set()
    for l in open(f"{RESEARCH}/copyable_db.jsonl"):
        existing.add(json.loads(l)["addr"].lower())

    ad = OstiumAdapter()
    proposed = []
    stats = {"ostium_seen":0,"ostium_unlocked_markets":0,"ostium_gate_pass":0,
             "ostium_liq_pass":0,"already_in_roster":0,"ostium_no_fills":0}

    ost_rows = {json.loads(l)["addr"]: json.loads(l) for l in open(f"{RESEARCH}/scan_ostium_survivors.jsonl")}
    ost_addrs = list(ost_rows.keys())
    print(f"=== OSTIUM: {len(ost_addrs)} survivors ===", flush=True)
    for addr in ost_addrs:
        stats["ostium_seen"] += 1
        old_var = ost_rows[addr].get("variational") or []
        try:
            fills = ad.get_fills(addr)
        except Exception as e:
            print(f"  ERR fills {addr[:10]}: {e}", flush=True); continue
        if not fills:
            stats["ostium_no_fills"] += 1
            continue
        coins = sorted({f["coin"] for f in fills if f.get("coin")})
        omni_markets = sorted({m for m in (to_omni(c) for c in coins) if m})
        unlocked = sorted(set(omni_markets) - set(old_var))
        if unlocked:
            stats["ostium_unlocked_markets"] += 1
        m = metrics_from_fills(fills, ad.get_positions(addr), int(time.time()*1000))
        if m is None: continue
        geo = trade_geometry(fills) or {}
        liq_info = count_liquidations(addr)
        ok, reasons = gate(m, omni_markets, liq_info)
        tag = "PASS" if ok else "fail:"+",".join(reasons)
        print(f"  {addr[:12]} omni={omni_markets} unlocked={unlocked} wr={m['wr']} "
              f"pf={liq_info['profit_factor']} mh={m['median_hold_h']}h dd={m['maxdd_ratio']} "
              f"liq={liq_info['liq']} sl={liq_info['stoploss']} [{tag}]", flush=True)
        if not ok: continue
        stats["ostium_gate_pass"] += 1
        cm = clip_mult(liq_info["liq"], m["wr"], m["payoff"], liq_info["liq_rate"], liq_info["sl_share"])
        if cm == 0.0:
            print(f"     -> DROP clip0 (liq={liq_info['liq']} sl_share={liq_info['sl_share']})", flush=True)
            continue
        stats["ostium_liq_pass"] += 1
        if addr.lower() in existing:
            stats["already_in_roster"] += 1
            print(f"     -> dedup (already in roster)", flush=True)
            continue
        p75 = geo.get("p75_loss_pct") or 0.04
        sl_pct = max(0.005, min(0.10, p75))
        tier = ("swing" if m["median_hold_h"] >= 4 else "intraday" if m["median_hold_h"] >= 0.5
                else "scalp")
        top = Counter(f["coin"] for f in fills if to_omni(f["coin"])).most_common(1)
        top_omni = to_omni(top[0][0]) if top else (omni_markets[0] if omni_markets else None)
        proposed.append({"addr": addr.lower(), "venue": "ostium", "verdict": "CLEAN",
            "cscore": round(tf.cscore(m),1), "tier": tier, "variational": omni_markets,
            "top_coin": top_omni, "median_hold_h": m["median_hold_h"], "maxdd_ratio": m["maxdd_ratio"],
            "wr": m["wr"], "n_closed": m["n_closed"], "payoff": m["payoff"], "realized": m["realized"],
            "p75_loss_pct": round(p75,4), "sl_pct": round(sl_pct,4), "clip_mult": cm,
            "_liq": liq_info["liq"], "_stoploss": liq_info["stoploss"], "_pf": liq_info["profit_factor"],
            "_unlocked": unlocked})

    out = f"{RESEARCH}/roster_additions_proposed.jsonl"
    with open(out, "w") as f:
        for p in proposed:
            f.write(json.dumps(p) + "\n")
    print("\n=== STATS ===")
    print(json.dumps(stats, indent=2))
    print(f"proposed additions: {len(proposed)} -> {out}")
    for p in proposed:
        print(f"  {p['addr'][:12]} {p['tier']:9} wr{p['wr']} pf{p['_pf']} payoff{p['payoff']} "
              f"liq{p['_liq']} sl{p['_stoploss']} clip{p['clip_mult']} unlocked={p['_unlocked']} "
              f"omni={p['variational']}")

if __name__ == "__main__":
    main()
