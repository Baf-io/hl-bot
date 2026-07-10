#!/usr/bin/env python3
"""
Drift (Solana perps) venue adapter — VERIFIED, no-auth (needs `User-Agent: Mozilla/5.0`,
else Forbidden). Curl-verified 2026-06-21.

Data model: Drift's data-API serves a global per-market tape and per-USER (subaccount PDA)
fill history. The copyable unit is the **subaccount PDA** (the `taker`/`maker` on each fill),
NOT the authority wallet. We:
  - get_addresses(): paginate the -PERP market tapes (BTC/ETH/SOL/...), collect distinct
    `taker` PDAs (takers are the directional/copyable side), pre-screened by activity.
  - get_fills(): paginate /user/<pda>/trades, locate the user's side on each partial fill
    (user==taker -> takerOrderDirection + taker; user==maker -> makerOrderDirection + maker),
    FIFO-pair increases/decreases per market -> realized PnL + synthetic open/close fills in
    forensic_core's HL schema, so metrics_from_fills + trust_forensic.gates() run unchanged.
  - liq_count(): TYPED liquidations from /user/<pda>/liquidations (the #1 filter — cleanest
    of any venue: liquidatePerp events, counted DIRECTLY).

Calibration (verified vs real fills): all numeric fields are already human-readable decimal
strings (base in coin units, quote in USDC, oraclePrice in USD). Execution price =
quoteAssetAmountFilled / baseAssetAmountFilled (the actual fill px). Fees: takerFee/makerFee
(maker negative = rebate). Pagination = opaque `nextPage` cursor passed back as `?page=<tok>`;
EACH page returns ~20 rows regardless of pageSize. READ-ONLY.
"""
import json, time, urllib.request, urllib.error
from collections import defaultdict, deque, Counter
from base import VenueAdapter

BASE = "https://data.api.drift.trade"
UA = {"User-Agent": "Mozilla/5.0"}
# Drift's data-API WAF bans bursts (observed: ~270 rapid reqs -> multi-minute 403). Pace every
# request. Tune via env DRIFT_THROTTLE (seconds); default 0.8s keeps us under the limiter.
import os as _os
_THROTTLE = float(_os.environ.get("DRIFT_THROTTLE", "0.8"))
_last_req = [0.0]
# -PERP markets we sweep for trader discovery (liquid majors that are also on Omni).
DISCOVER_MARKETS = ["SOL-PERP", "BTC-PERP", "ETH-PERP", "HYPE-PERP", "DRIFT-PERP",
                    "BNB-PERP", "LINK-PERP", "DOGE-PERP", "SUI-PERP"]

# Drift perp symbol (sans -PERP) -> Variational/Omni instrument. Most pass through; a few
# alias. Final Omni membership is enforced in to_variational() against the live universe file.
_VAR_ALIAS = {"1KWEN": None, "WBTC": "BTC"}
_PASS_HINT = {"BTC", "ETH", "SOL", "HYPE", "DRIFT", "BNB", "LINK", "DOGE", "SUI", "AVAX",
              "XRP", "LTC", "BCH", "APT", "ARB", "OP", "MATIC", "POL", "JUP", "WIF", "JTO",
              "PYTH", "TIA", "SEI", "INJ", "RENDER", "FARTCOIN", "PENGU", "POPCAT", "BONK",
              "1000BONK", "1000PEPE", "1000FLOKI", "TRUMP", "MELANIA", "ENA", "W", "TAO"}

# Lazy-loaded Omni universe (the SAME file research/fix_omni_tags.py uses).
_OMNI_PATH = "/opt/bafscaper/equities_copy/variational_assets.txt"
_OMNI = None
_OMNI_ALIAS = {"WTI": "CL", "BRENT": "CL", "NDX": "QQQ", "HG": "COPPER", "UNG": "NATGAS"}


def _omni():
    global _OMNI
    if _OMNI is None:
        try:
            with open(_OMNI_PATH) as f:
                _OMNI = set(t.strip().upper() for t in f.read().split() if t.strip())
        except OSError:
            _OMNI = set()
    return _OMNI


def _throttle():
    dt = time.time() - _last_req[0]
    if dt < _THROTTLE:
        time.sleep(_THROTTLE - dt)
    _last_req[0] = time.time()


def _get(path, tries=5):
    """GET with UA header + global pacing + retry/backoff. Drift's WAF 403/429s on bursts,
    so we throttle every call and back off hard (incl. 403) before retrying."""
    url = BASE + path
    for i in range(tries):
        _throttle()
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(3.0 * (i + 1)); continue   # WAF cooloff
            return None
        except Exception:
            if i < tries - 1:
                time.sleep(2.0 * (i + 1)); continue
            return None
    return None


def _coin(symbol):
    """'SOL-PERP' -> 'SOL'."""
    if not symbol:
        return None
    s = symbol.split("-")[0].upper()
    return _VAR_ALIAS.get(s, s)


class DriftAdapter(VenueAdapter):
    name = "drift"

    # ---- discovery ----------------------------------------------------------
    def get_addresses(self, limit=2000, pages_per_market=40, min_seen=2):
        """Distinct subaccount PDAs from the -PERP tapes, pre-screened by activity.

        We page each market tape (each page ~20 fills) and tally how often a PDA appears as
        `taker` (directional). PDAs seen >= min_seen times across the swept tape are returned
        (most-active first) — a cheap liveness pre-screen before the expensive per-trader vet.
        """
        seen = Counter()
        for mkt in DISCOVER_MARKETS:
            tok = None
            for _ in range(pages_per_market):
                path = f"/market/{mkt}/trades?pageSize=1000"
                if tok:
                    path += f"&page={tok}"
                d = _get(path)
                if not d or not d.get("records"):
                    break
                for r in d["records"]:
                    tk = r.get("taker")
                    if tk:
                        seen[tk] += 1
                tok = (d.get("meta") or {}).get("nextPage")
                if not tok:
                    break
            if len(seen) >= limit * 3:
                break
        ranked = [a for a, c in seen.most_common() if c >= min_seen]
        return ranked[:limit]

    # ---- per-trader history -------------------------------------------------
    def _user_trades(self, pda, max_pages=60):
        """All of a PDA's fill rows (paginated, oldest discovery order; we sort in get_fills)."""
        out, tok = [], None
        for _ in range(max_pages):
            path = f"/user/{pda}/trades?pageSize=1000"
            if tok:
                path += f"&page={tok}"
            d = _get(path)
            if not d or not d.get("records"):
                break
            out += d["records"]
            tok = (d.get("meta") or {}).get("nextPage")
            if not tok:
                break
        return out

    def get_fills(self, pda):
        """Raw fills -> FIFO round-trips per market -> synthetic open/close fills (HL schema).

        For each fill we find the USER'S side: if user==taker, dir=takerOrderDirection and it's
        a TAKER fill; if user==maker, dir=makerOrderDirection and it's a MAKER fill. We FIFO-pair
        opposing-direction size per coin to realize PnL on the reducing leg. Open legs emit
        closedPnl=0; close legs carry realized PnL net of the user's own fee on that leg.
        """
        rows = self._user_trades(pda)
        if not rows:
            return []
        close_fills = []                            # close legs, for liquidation tagging
        norm = []
        for r in rows:
            try:
                t = int(r["ts"]) * 1000
                base = abs(float(r.get("baseAssetAmountFilled") or 0))
                quote = abs(float(r.get("quoteAssetAmountFilled") or 0))
            except (ValueError, TypeError, KeyError):
                continue
            if base <= 0 or quote <= 0:
                continue
            px = quote / base
            is_taker = r.get("taker") == pda
            is_maker = r.get("maker") == pda
            if is_taker:
                direction = r.get("takerOrderDirection")
                fee = float(r.get("takerFee") or 0)
            elif is_maker:
                direction = r.get("makerOrderDirection")
                fee = float(r.get("makerFee") or 0)   # negative for maker = rebate
            else:
                continue
            if direction not in ("long", "short"):
                continue
            coin = _coin(r.get("symbol"))
            if not coin:
                continue
            norm.append({"t": t, "coin": coin, "dir": direction, "base": base, "px": px,
                         "fee": fee, "taker": is_taker})
        norm.sort(key=lambda x: x["t"])

        # FIFO inventory per coin: deque of [remaining_base, px, dir]
        inv = defaultdict(deque)
        fills = []
        for f in norm:
            coin, d, base, px, t = f["coin"], f["dir"], f["base"], f["px"], f["t"]
            side = "B" if d == "long" else "A"     # HL: B=buy/long-entry, A=sell/short-entry
            q = inv[coin]
            # net direction of current inventory
            cur_dir = q[0][2] if q else None
            if cur_dir is None or cur_dir == d:
                # opening / adding in same direction -> OPEN leg
                inv[coin].append([base, px, d])
                fills.append({"coin": coin, "side": side, "sz": base, "px": px, "time": t,
                              "closedPnl": -abs(f["fee"]), "fee": abs(f["fee"]),
                              "crossed": f["taker"]})
                # NOTE: opening fee carried as tiny closedPnl keeps fee in realized w/o a
                # separate trip; forensic pairs trips by net-size crossing zero anyway.
            else:
                # reducing/closing opposite inventory -> CLOSE leg(s), FIFO
                remaining = base
                pnl = 0.0
                while remaining > 1e-12 and q:
                    lot_base, lot_px, lot_dir = q[0]
                    take = min(remaining, lot_base)
                    # lot_dir is the OPEN direction; pnl per unit:
                    if lot_dir == "long":
                        pnl += (px - lot_px) * take
                    else:
                        pnl += (lot_px - px) * take
                    lot_base -= take
                    remaining -= take
                    if lot_base <= 1e-12:
                        q.popleft()
                    else:
                        q[0][0] = lot_base
                pnl -= abs(f["fee"])
                # if reduced more than open inventory, the surplus flips into a new open lot
                if remaining > 1e-12:
                    inv[coin].append([remaining, px, d])
                cf = {"coin": coin, "side": side, "sz": base, "px": px, "time": t,
                      "closedPnl": pnl, "fee": abs(f["fee"]), "crossed": f["taker"]}
                fills.append(cf); close_fills.append(cf)

        # ---- liquidation flagging: stamp liq=True on the close leg nearest each forced-close
        # event (within 5 min). recency_health()/the liq-rate gate read this flag (HL-schema),
        # mirroring how ostium.py marks Liquidation closes. Drift reports typed liquidatePerp
        # events out-of-band on /user/<pda>/liquidations, so we join them by timestamp.
        for lts in self._liq_events(pda):
            best, bestdt = None, 300_000           # 5-min match window (ms)
            for cf in close_fills:
                dd = abs(cf["time"] - lts)
                if dd < bestdt:
                    best, bestdt = cf, dd
            if best is not None:
                best["liq"] = True
        return fills

    # ---- open positions (FIFO residual; cs-shaped for paper_drag) ------------------------
    def get_positions(self, addr):
        """Open positions as the residual of the SAME FIFO inventory get_fills() builds, in
        clearinghouseState shape ({assetPositions:[{position:{coin,szi,...}}]}). No live
        oracle uPnL from the data API, so unrealizedPnl=0 (paper_drag stays a no-op for Drift,
        as before) — but the residual size/side is correct for downstream copy/sizing."""
        rows = self._user_trades(addr)
        if not rows:
            return {"assetPositions": []}
        norm = []
        for r in rows:
            try:
                t = int(r["ts"]) * 1000
                base = abs(float(r.get("baseAssetAmountFilled") or 0))
                quote = abs(float(r.get("quoteAssetAmountFilled") or 0))
            except (ValueError, TypeError, KeyError):
                continue
            if base <= 0 or quote <= 0:
                continue
            if r.get("taker") == addr:
                direction = r.get("takerOrderDirection")
            elif r.get("maker") == addr:
                direction = r.get("makerOrderDirection")
            else:
                continue
            if direction not in ("long", "short"):
                continue
            coin = _coin(r.get("symbol"))
            if not coin:
                continue
            norm.append({"t": t, "coin": coin, "dir": direction, "base": base,
                         "px": quote / base})
        norm.sort(key=lambda x: x["t"])
        net = defaultdict(float); ent = defaultdict(float)   # signed base, notional
        for f in norm:
            signed = f["base"] if f["dir"] == "long" else -f["base"]
            prev = net[f["coin"]]; new = prev + signed
            if abs(new) > abs(prev):                  # opening/adding -> weight entry px
                ent[f["coin"]] += f["base"] * f["px"] * (1 if f["dir"] == "long" else -1)
            elif (prev > 0) != (new > 0) and abs(prev) > 1e-12:
                ent[f["coin"]] = (new / abs(new)) * abs(new) * f["px"] if abs(new) > 1e-12 else 0.0
            net[f["coin"]] = new
        aps = []
        for coin, szi in net.items():
            if abs(szi) < 1e-9:
                continue
            aps.append({"position": {"coin": coin, "szi": round(szi, 8),
                                     "leverage": {"value": 0}, "unrealizedPnl": 0,
                                     "entryPx": None}})
        return {"assetPositions": aps}

    # ---- the #1 filter: typed liquidations ----------------------------------
    def _liq_events(self, pda, max_pages=10):
        """Timestamps (ms) of liquidatePerp events from /user/<pda>/liquidations. Joined to
        close fills in get_fills() to set the HL-schema `liq` flag the recency gate reads."""
        out, tok = [], None
        for _ in range(max_pages):
            path = f"/user/{pda}/liquidations?pageSize=100"
            if tok:
                path += f"&page={tok}"
            d = _get(path)
            if not d:
                break
            recs = d.get("records") or []
            for r in recs:
                if (r.get("liquidationType") or "").startswith("liquidatePerp"):
                    try:
                        out.append(int(r["ts"]) * 1000)
                    except (ValueError, TypeError, KeyError):
                        continue
            tok = (d.get("meta") or {}).get("nextPage")
            if not tok or not recs:
                break
        return out

    def liq_count(self, pda, max_pages=10):
        """Count liquidatePerp events (DIRECT count). Kept for callers that just want a tally."""
        return len(self._liq_events(pda, max_pages=max_pages))

    # ---- Omni mapping -------------------------------------------------------
    def to_variational(self, coin):
        if not coin:
            return None
        s = _VAR_ALIAS.get(coin.upper(), coin.upper())
        if s is None:
            return None
        s = _OMNI_ALIAS.get(s, s)
        return s if s in _omni() else None
