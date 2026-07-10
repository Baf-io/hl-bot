#!/usr/bin/env python3
"""
Venue-adapter base. Generalizes hl-bot's forensic beyond HL: each venue implements
get_addresses / get_fills / get_positions, then the SAME pipeline runs —
forensic_core.metrics_from_fills -> the LIVE trust_forensic.gates()/warns()/cscore().

vet() reproduces the framework verdict (CLEAN/WATCH/REJECT) on ANY venue's normalized
data. The exclude-universe pre-filter (illiquid/equity-perp namespaces) is applied first,
matching HANDOVER_TO_SCANNER_AGENT §2.
"""
import sys, time, abc
sys.path.insert(0, "/root/hl-bot/scripts"); sys.path.insert(0, "/root/hl-bot")
from forensic_core import metrics_from_fills
import trust_forensic as tf   # LIVE gates/warns/cscore — do not duplicate the gate logic

# §2 exclude-universe: builder-namespaced / illiquid equity+commodity perps. Anything with a
# ':' namespace (xyz:CL, hyna:, etc.) or in these prefixes is uncopyable on our execution side.
EXCLUDE_PREFIXES = ("xyz:", "hyna:", "cash:", "km:", "flx:", "vntl:")


def _excluded(coin):
    c = str(coin)
    return ":" in c or any(c.startswith(p) for p in EXCLUDE_PREFIXES)


def top_coin(fills):
    from collections import Counter
    cc = Counter(f.get("coin") for f in fills if f.get("coin"))
    return cc.most_common(1)[0][0] if cc else None


class VenueAdapter(abc.ABC):
    name = "base"

    @abc.abstractmethod
    def get_addresses(self, limit=2000):
        """Harvest a universe of trader addresses (discovery). [] if venue isn't enumerable."""
    @abc.abstractmethod
    def get_fills(self, addr):
        """Full trade history normalized to forensic_core's HL fill schema."""
    @abc.abstractmethod
    def get_positions(self, addr):
        """Open positions as a clearinghouseState-shaped dict (for paper_drag/open uPnL)."""

    def to_variational(self, coin):
        """Override per venue: map the venue's symbol -> Variational instrument or None."""
        return coin

    def count_liquidations(self, addr):
        """OPTIONAL liquidation-discipline hook (HANDOFF #1 filter). Override per venue to
        return {"n_closed": int, "n_liq": int, "liq_rate": float} from the on-chain
        orderAction/margin record. Default None => venue exposes no liquidation proof
        (e.g. HL) -> guard CAPS clip_mult at 1.0 and leans on maxDD<=0.15 + payoff instead."""
        return None


def recency_health(fills, now_ms, days=30):
    """Recent-window health from close-fills (generic). closedPnl in $, 'liq' flag if the
    venue tags liquidations (Ostium does; HL doesn't -> liq_rate 0)."""
    cut = now_ms - days * 86400 * 1000
    cl = [f for f in fills if f.get("time", 0) >= cut
          and (abs(f.get("closedPnl", 0) or 0) > 1e-9 or f.get("liq") or f.get("ret_pct") is not None)]
    n = len(cl)
    if not n:
        return None
    liq = sum(1 for f in cl if f.get("liq"))
    if any(f.get("ret_pct") is not None for f in cl):   # %-mode: same-weight (models flat-clip copy)
        rets = [float(f.get("ret_pct") or 0.0) for f in cl]
        wr = sum(1 for r in rets if r > 0) / n
        mean = sum(rets) / n
        return {"n": n, "mode": "pct", "mean_pct": round(mean * 100, 2),
                "net_pct": round(sum(rets) * 100, 1), "wr": round(wr, 3),
                "liq_rate": round(liq / n, 3)}
    net = sum(f.get("closedPnl", 0) or 0 for f in cl)    # $-mode fallback (HL has no ret_pct)
    wr = sum(1 for f in cl if (f.get("closedPnl", 0) or 0) > 0) / n
    return {"n": n, "mode": "usd", "net": round(net, 2), "wr": round(wr, 3),
            "liq_rate": round(liq / n, 3)}


def vet(adapter, addr, now_ms=None):
    """Run the full framework verdict on one address via a venue adapter."""
    now_ms = now_ms or int(time.time() * 1000)
    fills = adapter.get_fills(addr)
    if not fills:
        return {"addr": addr, "venue": adapter.name, "verdict": "INSUFFICIENT",
                "flags": ["no fills"], "metrics": None}
    tc = top_coin(fills)
    if tc and _excluded(tc):
        return {"addr": addr, "venue": adapter.name, "verdict": "REJECT",
                "flags": [f"exclude-universe top coin ({tc})"], "metrics": None}
    m = metrics_from_fills(fills, adapter.get_positions(addr), now_ms)
    if m is None:
        return {"addr": addr, "venue": adapter.name, "verdict": "INSUFFICIENT",
                "flags": ["<30 fills or <8 round-trips"], "metrics": None}
    if m["realized"] <= 0:        # net-losing -> reject cleanly (avoids garbage DD% on neg realized)
        return {"addr": addr, "venue": adapter.name, "verdict": "REJECT",
                "flags": [f"net-losing (realized ${m['realized']:,})"], "metrics": m,
                "top_coin": tc}
    fails, yells = list(tf.gates(m)), list(tf.warns(m))
    # RECENCY GATE — canon gates() are LIFETIME; reject traders blowing up in the LAST 30d
    # (verified via copy-sim: lifetime-elite books were getting liquidated this month).
    rec = recency_health(fills, now_ms, days=30)
    if rec and rec["n"] >= 8:
        rfail = []
        ev = rec["mean_pct"] if rec.get("mode") == "pct" else rec.get("net", 0)
        if ev <= 0: rfail.append(("meanEV%+.1f%%" % rec["mean_pct"]) if rec.get("mode") == "pct" else ("net%+.0f$" % rec.get("net", 0)))
        if rec["wr"] < 0.55: rfail.append("wr%.0f%%" % (rec["wr"] * 100))
        if rec["liq_rate"] > 0.05: rfail.append("liq%.0f%%" % (rec["liq_rate"] * 100))
        if rfail:
            fails.append("RECENCY-30d(" + ",".join(rfail) + ",n=%d)" % rec["n"])
    verdict = "REJECT" if fails else ("WATCH" if yells else "CLEAN")
    coins = sorted({f.get("coin") for f in fills if f.get("coin")})
    return {"addr": addr, "venue": adapter.name, "verdict": verdict,
            "flags": fails or yells, "cscore": tf.cscore(m), "metrics": m, "recency": rec,
            "top_coin": tc, "coins": coins,
            "variational": sorted({v for v in (adapter.to_variational(c) for c in coins) if v})}
