#!/usr/bin/env python3
"""HL venue adapter — wraps the existing trust_forensic HL fetchers. Reference adapter:
its fills are already in the canonical schema, so it pins the forensic_core port against
the live framework (see accept_test.py)."""
import sys, os, json, urllib.request
sys.path.insert(0, "/root/hl-bot/scripts"); sys.path.insert(0, "/root/hl-bot")
import trust_forensic as tf
from base import VenueAdapter

LB = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"

# --- Variational instrument mapping (replaces the old crypto-majors-only stub that dropped EVERY
# RWA perp + every alt). Strips the HIP-3 builder prefix (xyz:/hyna:), aliases metals/indices, and
# accepts any symbol Variational lists (var_universe.json, 393 instruments). Fallback = majors. ---
_VAR_PATHS = ["/root/copyscan/out/var_universe.json", "/opt/bafscaper/equities_copy/variational_assets.txt"]
_MAJORS = {"BTC","ETH","SOL","HYPE","XRP","DOGE","SUI","BNB","AVAX","LINK","LTC","ARB","OP","TON","WLD"}
_VALIAS = {"GOLD":"XAU","PLATINUM":"XPT","SILVER":"XAG","SP500":"US500","XYZ100":"QQQ","NDX":"QQQ",
           "US100":"QQQ","WTI":"CL","OIL":"CL","BRENT":"CL","US30":"US30","DJI":"US30",
           "WETH":"ETH","WBTC":"BTC","WSOL":"SOL"}
def _load_var_syms():
    for _p in _VAR_PATHS:
        if os.path.exists(_p):
            try:
                if _p.endswith(".json"):
                    import json as _j; _d=_j.load(open(_p))
                    return {str(x).upper() for x in (_d.keys() if isinstance(_d,dict) else _d)}
                return {x.strip().upper() for x in open(_p) if x.strip()}
            except Exception: pass
    return set()
_VAR_SYMS = _load_var_syms()
def _to_variational(coin):
    if not coin: return None
    c=str(coin).upper()
    if ":" in c: c=c.split(":",1)[1]
    c=_VALIAS.get(c,c)
    uni=_VAR_SYMS | _MAJORS
    return c if c in uni else None


class HLAdapter(VenueAdapter):
    name = "hl"

    def get_addresses(self, limit=2000):
        try:
            req = urllib.request.Request(LB, headers={"User-Agent": "hl-bot/venues"})
            with urllib.request.urlopen(req, timeout=40) as r:
                d = json.loads(r.read().decode())
        except Exception as e:
            print("HL leaderboard fetch failed:", e); return []
        rows = d.get("leaderboardRows", d) if isinstance(d, dict) else d
        return [r["ethAddress"] for r in rows[:limit] if r.get("ethAddress")]

    def get_fills(self, addr):
        import time
        for attempt in range(3):                 # empty usually = transient 429; recover
            fl = tf.full_fills(addr) or []
            if fl:
                return fl
            time.sleep(12 * (attempt + 1))
        return []

    def get_positions(self, addr):
        return tf.post("clearinghouseState", user=addr) or {}

    def to_variational(self, coin):
        return _to_variational(coin)
