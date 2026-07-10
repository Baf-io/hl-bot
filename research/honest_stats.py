#!/usr/bin/env python3
"""Honest per-trader stats for ranking. READ-ONLY. Computes 7d/14d/30d closed-trade
counts, honest copyable-only realized PnL (excluded + non-Omni-tradeable tickers stripped),
top-ticker %% of |PnL|, plus full forensic metrics. Reuses venue adapters + forensic_core."""
import sys, json, time
sys.path.insert(0, "/root/hl-bot/venues"); sys.path.insert(0, "/root/hl-bot/scripts")
from base import _excluded
from forensic_core import metrics_from_fills
from hl import HLAdapter
from ostium import OstiumAdapter
from pacifica import PacificaAdapter

ADAPTERS = {"hl": HLAdapter, "ostium": OstiumAdapter, "pacifica": PacificaAdapter}
_cache = {}
def _ad(v):
    if v not in _cache: _cache[v] = ADAPTERS[v]()
    return _cache[v]

def closed_legs(fills):
    """A closed round-trip leg = a fill carrying realized pnl or a liq or a ret_pct."""
    return [f for f in fills if (abs(f.get("closedPnl",0) or 0) > 1e-9
            or f.get("liq") or f.get("ret_pct") is not None)]

def copyable(coin, ad):
    """Is this ticker honestly copyable on Omni? excluded-namespace -> no; else venue map."""
    if coin is None or _excluded(coin): return False
    return ad.to_variational(coin) is not None

def stats(venue, addr, now_ms):
    ad = _ad(venue)
    fills = ad.get_fills(addr)
    if not fills: return None
    cs = ad.get_positions(addr)
    m = metrics_from_fills(fills, cs, now_ms)
    cl = closed_legs(fills)
    def cnt(days):
        cut = now_ms - days*86400*1000
        return sum(1 for f in cl if f.get("time",0) >= cut)
    last_t = max((f.get("time",0) for f in fills), default=0)
    recency_d = round((now_ms - last_t)/86400000, 2) if last_t else None
    # honest copyable-only realized PnL: sum closedPnl over copyable tickers only
    # (liqs already counted as -collateral in ostium closedPnl; pacifica closedPnl includes pnl)
    per_tkr = {}
    honest = 0.0
    for f in cl:
        c = f.get("coin"); p = float(f.get("closedPnl",0) or 0)
        if copyable(c, ad):
            honest += p
            per_tkr[c] = per_tkr.get(c,0.0) + p
    # top-ticker %% of |PnL| among copyable tickers
    tot_abs = sum(abs(v) for v in per_tkr.values()) or 1.0
    top_tkr, top_pnl = (max(per_tkr.items(), key=lambda kv: abs(kv[1])) if per_tkr else (None,0.0))
    top_pct = round(abs(top_pnl)/tot_abs*100, 1)
    # distinct Omni markets
    omni = sorted({ad.to_variational(c) for c in {f.get("coin") for f in fills}
                   if copyable(c, ad)})
    # liq stats
    liq_rate = None; n_liq = None
    if venue == "pacifica":
        ls = ad.liq_stats(addr); liq_rate = ls["liq_rate"]; n_liq = ls["n_liq"]
    elif venue == "ostium":
        nliq = sum(1 for f in cl if f.get("liq")); n_liq = nliq
        liq_rate = round(nliq/max(len(cl),1),3)
    else:  # hl - no liq flag
        liq_rate = None; n_liq = None
    return {
        "addr": addr, "venue": venue,
        "t7": cnt(7), "t14": cnt(14), "t30": cnt(30), "n_closed": (m or {}).get("n_closed"),
        "recency_d": recency_d,
        "honest_pnl": round(honest),
        "wr": (m or {}).get("wr"), "payoff": (m or {}).get("payoff"),
        "liq_rate": liq_rate, "n_liq": n_liq,
        "maxdd_ratio": (m or {}).get("maxdd_ratio"),
        "median_hold_h": (m or {}).get("median_hold_h"),
        "n_omni": len(omni), "omni": omni,
        "top_tkr": top_tkr, "top_pct": top_pct,
        "realized_all": (m or {}).get("realized"),
        "main_mkts": [k for k,_ in sorted(per_tkr.items(), key=lambda kv:-abs(kv[1]))[:6]],
    }

if __name__ == "__main__":
    now_ms = int(time.time()*1000)
    pairs = [ln.split() for ln in sys.stdin if ln.strip()]
    out = []
    for venue, addr in pairs:
        try:
            r = stats(venue, addr, now_ms)
        except Exception as e:
            r = {"addr": addr, "venue": venue, "error": f"{type(e).__name__}: {e}"}
        if r: out.append(r); print(json.dumps(r), flush=True)
