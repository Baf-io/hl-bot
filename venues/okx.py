#!/usr/bin/env python3
"""
OKX copy-trading venue adapter — VERIFIED off-chain, NO-AUTH (curl-tested 2026-06-21).
OKX exposes every public lead trader plus their CLOSED round-trips (sub-positions history)
with real entry/exit prices, open/close timestamps, leverage, margin, and realized pnl —
the forensic gold. We reconstruct round-trips into synthetic open/close fills so the SAME
forensic_core.metrics_from_fills + trust_forensic.gates() run unchanged.

Endpoints (instType=SWAP, public, no key):
  public-lead-traders          -> data[0].ranks[] (uniqueCode, traderInsts, ...)  [discovery]
  public-subpositions-history  -> closed round-trips (THE forensic truth)         [history]
  public-current-subpositions  -> open positions (open uPnL / paper-drag)         [positions]

TRAP GUARD: we NEVER trust OKX public-stats winRatio/profitDays (the lying-leaderboard).
Every metric is recomputed from raw public-subpositions-history rows via forensic_core.

LIQUIDATION INFER (OKX has no explicit liq flag): a closed sub-position whose
pnl <= -(LIQ_FRAC * margin) (near-full-margin loss) is flagged a likely no-stop/liquidation.
count_liquidations(uc) surfaces this for the #1 roster filter. READ-ONLY.

Symbol map: OKX SWAP instId BTC-USDT-SWAP -> strip suffix -> BTC; keep only coins on
the Omni (Variational) universe (variational_assets.txt).
"""
import json, urllib.request, urllib.error, time
from base import VenueAdapter

OKX = "https://www.okx.com/api/v5/copytrading"
LIQ_FRAC = 0.9            # pnl <= -(0.9*margin) => likely liquidation / no-stop blowout
LEAD_PAGES = 14          # totalPage at limit=20 (~280 leads per sort ordering)
HIST_LIMIT = 100
HIST_MAXPAGES = 30       # 100*30 = up to 3000 round-trips per trader


def _load_omni():
    try:
        toks = set()
        with open("/opt/bafscaper/equities_copy/variational_assets.txt") as fh:
            for line in fh:
                toks.update(line.split())
        return toks
    except Exception:
        return set()
_OMNI = _load_omni()


def _get(path, params, timeout=30, retries=3):
    qs = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"{OKX}/{path}?{qs}"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode())
            if str(d.get("code")) != "0":
                if attempt == retries - 1:
                    return None
                time.sleep(0.5 * (attempt + 1)); continue
            return d.get("data", []) or []
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError):
            if attempt == retries - 1:
                return None
            time.sleep(0.5 * (attempt + 1))
    return None


def _coin(inst_id):
    """BTC-USDT-SWAP -> BTC ; BTC-USD-SWAP -> BTC."""
    if not inst_id:
        return None
    return inst_id.split("-")[0]


class OKXAdapter(VenueAdapter):
    name = "okx"

    def __init__(self):
        self._lead_meta = {}     # uniqueCode -> rank dict (summary-vs-raw trap reporting)

    # ---- discovery -------------------------------------------------------
    def get_addresses(self, limit=2000):
        """Harvest uniqueCodes across multiple sort orderings -> a LARGE deduped pool."""
        seen, seen_set = [], set()
        for sort in ("overview", "pnl", "aum"):
            for page in range(1, LEAD_PAGES + 1):
                params = {"instType": "SWAP", "limit": 20, "page": page}
                if sort != "overview":
                    params["sortType"] = sort
                data = _get("public-lead-traders", params)
                if not data:
                    break
                ranks = (data[0] or {}).get("ranks", []) if data else []
                if not ranks:
                    break
                for r in ranks:
                    uc = r.get("uniqueCode")
                    if uc and uc not in seen_set:
                        seen_set.add(uc); seen.append(uc); self._lead_meta[uc] = r
                if len(seen) >= limit:
                    return seen[:limit]
        return seen[:limit]

    # ---- history ---------------------------------------------------------
    def _raw_history(self, uc):
        """All closed sub-positions (round-trips), paginated by after=<subPosId>."""
        rows, after = [], None
        for _ in range(HIST_MAXPAGES):
            params = {"instType": "SWAP", "uniqueCode": uc, "limit": HIST_LIMIT}
            if after:
                params["after"] = after
            page = _get("public-subpositions-history", params)
            if not page:
                break
            rows += page
            if len(page) < HIST_LIMIT:
                break
            after = page[-1].get("subPosId")
            if not after:
                break
        return rows

    def get_fills(self, uc):
        """Closed round-trips -> synthetic open/close fills (forensic_core schema).
        Each OKX history row is a complete trip: openAvgPx/openTime + closeAvgPx/closeTime
        + posSide + pnl. side 'B'=long open, 'A'=short open; close leg flips."""
        rows = self._raw_history(uc)
        fills = []
        for o in rows:
            coin = _coin(o.get("instId"))
            if not coin:
                continue
            try:
                opx = float(o.get("openAvgPx") or 0)
                cpx = float(o.get("closeAvgPx") or 0)
                ot = int(o.get("openTime"))
                ct = int(o.get("closeTime"))
                pnl = float(o.get("pnl") or 0)
                sz = abs(float(o.get("subPos") or 1) or 1)
            except (ValueError, TypeError):
                continue
            if opx <= 0 or cpx <= 0 or ot <= 0 or ct <= 0:
                continue
            is_long = str(o.get("posSide", "")).lower() == "long"
            fills.append({"coin": coin, "side": "B" if is_long else "A", "sz": sz,
                          "px": opx, "time": ot, "closedPnl": 0.0, "fee": 0.0,
                          "crossed": True})
            fills.append({"coin": coin, "side": "A" if is_long else "B", "sz": sz,
                          "px": cpx, "time": ct, "closedPnl": pnl, "fee": 0.0,
                          "crossed": True})
        return fills

    def count_liquidations(self, uc, rows=None):
        """#1 ROSTER FILTER: infer no-stop/liquidation events from raw rows.
        Returns dict(n_closed, n_liq, liq_rate). pnl <= -(LIQ_FRAC*margin) = likely liq."""
        if rows is None:
            rows = self._raw_history(uc)
        n = nliq = 0
        for o in rows:
            try:
                pnl = float(o.get("pnl") or 0)
                margin = float(o.get("margin") or 0)
            except (ValueError, TypeError):
                continue
            if margin <= 0:
                continue
            n += 1
            if pnl <= -(LIQ_FRAC * margin):
                nliq += 1
        return {"n_closed": n, "n_liq": nliq,
                "liq_rate": round(nliq / n, 3) if n else 0.0}

    # ---- positions -------------------------------------------------------
    def get_positions(self, uc):
        params = {"instType": "SWAP", "uniqueCode": uc, "limit": 50}
        data = _get("public-current-subpositions", params) or []
        aps = []
        for p in data:
            coin = _coin(p.get("instId"))
            if not coin:
                continue
            try:
                margin = float(p.get("margin") or 0)
                lev = float(p.get("lever") or 0)
                upl = float(p.get("upl") or 0)
                opx = float(p.get("openAvgPx") or 0)
            except (ValueError, TypeError):
                continue
            is_long = str(p.get("posSide", "")).lower() == "long"
            szi = margin * lev * (1 if is_long else -1)
            aps.append({"position": {"coin": coin, "szi": szi,
                                     "leverage": {"value": lev},
                                     "unrealizedPnl": upl, "entryPx": opx or None}})
        return {"assetPositions": aps}

    # ---- symbol map ------------------------------------------------------
    def to_variational(self, coin):
        return coin if coin in _OMNI else None
