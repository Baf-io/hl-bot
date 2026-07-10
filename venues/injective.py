#!/usr/bin/env python3
"""
Injective / Helix venue adapter — EQUITY/RWA + pre-IPO, on-chain & fill-level. The public
indexer exposes per-trade data with REALIZED pnl, so it maps almost 1:1 to the forensic
fill schema (cleaner than Ostium's order-reconstruction). Curl-verified 2026-06-21.

Markets: NVDA/TSLA/AAPL/MSFT/AMZN/META/GOOGL/MSTR/COIN/HOOD (stocks) + XAU/XAG + crypto
majors (161 derivative markets). A "trader" = a subaccountId (0x{addr40}{nonce24}); trades
& positions are queryable by subaccountId with no auth.

Calibration (verified): executionPrice/entryPrice/markPrice ÷1e6 (USDC quote); pnl & fee are
already in USDC units; executedAt already ms. READ-ONLY.
"""
import json, urllib.request
from base import VenueAdapter

B = "https://sentry.exchange.grpc-web.injective.network"
DERIV = "/api/exchange/derivative/v1"
# equity/RWA + majors that overlap Variational — harvest addresses from these markets
WANT = {"NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "MSTR", "COIN", "HOOD",
        "XAU", "XAG", "BTC", "ETH", "SOL"}


def _get(path, timeout=30):
    req = urllib.request.Request(B + path, headers={"User-Agent": "hl-bot/venues"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class InjectiveAdapter(VenueAdapter):
    name = "injective"

    def __init__(self):
        self._mkt = None

    def _markets(self):
        if self._mkt is None:
            d = _get(f"{DERIV}/markets")
            self._mkt = {m["marketId"]: m["ticker"].split("/")[0] for m in d.get("markets", [])}
        return self._mkt

    def get_addresses(self, limit=2000):
        mkts = self._markets()
        mids = [mid for mid, t in mkts.items() if t in WANT]
        seen, seen_set = [], set()
        for mid in mids:
            skip = 0
            for _ in range(20):                 # deep: up to 2000 trades/market
                try:
                    d = _get(f"{DERIV}/trades?marketIds={mid}&limit=100&skip={skip}")
                except Exception:
                    break
                trs = d.get("trades", [])
                if not trs:
                    break
                for tr in trs:
                    sid = tr.get("subaccountId")
                    if sid and sid not in seen_set:
                        seen_set.add(sid); seen.append(sid)
                if len(trs) < 100 or len(seen) >= limit:
                    break
                skip += 100
            if len(seen) >= limit:
                break
        return seen[:limit]

    def get_fills(self, sid):
        mkts = self._markets()
        out, skip, seen_ids = [], 0, set()
        for _ in range(30):
            try:
                d = _get(f"{DERIV}/trades?subaccountId={sid}&limit=100&skip={skip}")
            except Exception:
                break
            trs = d.get("trades", [])
            if not trs:
                break
            new = 0
            for tr in trs:
                tid = tr.get("tradeId")
                if tid in seen_ids:
                    continue
                seen_ids.add(tid); new += 1
                pd = tr.get("positionDelta") or {}
                coin = mkts.get(tr.get("marketId"))
                if not coin or not pd:
                    continue
                try:
                    out.append({"coin": coin,
                                "side": "B" if pd["tradeDirection"] == "buy" else "A",
                                "sz": float(pd["executionQuantity"]),
                                "px": float(pd["executionPrice"]) / 1e6,
                                "time": int(tr["executedAt"]),
                                "closedPnl": float(tr.get("pnl", 0) or 0),
                                "fee": float(tr.get("fee", 0) or 0),
                                "crossed": tr.get("executionSide") == "taker",
                                "liq": bool(tr.get("isLiquidation"))})
                except (ValueError, TypeError, KeyError):
                    continue
            if len(trs) < 100 or new == 0:
                break
            skip += 100
        return out

    def get_positions(self, sid):
        try:
            d = _get(f"{DERIV}/positions?subaccountId={sid}")
        except Exception:
            return {"assetPositions": []}
        mkts = self._markets(); aps = []
        for p in d.get("positions", []):
            coin = mkts.get(p.get("marketId"))
            try:
                qty = float(p.get("quantity", 0) or 0)
                entry = float(p.get("entryPrice", 0) or 0) / 1e6
                mark = float(p.get("markPrice", 0) or 0) / 1e6
                long = p.get("direction") == "long"
                upnl = (mark - entry) * qty * (1 if long else -1)
            except (ValueError, TypeError):
                qty, upnl, long = 0, 0, True
            aps.append({"position": {"coin": coin, "szi": qty * (1 if long else -1),
                                     "leverage": {"value": None}, "unrealizedPnl": upnl,
                                     "entryPx": entry}})
        return {"assetPositions": aps}

    def to_variational(self, coin):
        passthrough = {"BTC", "ETH", "SOL", "NVDA", "TSLA", "AAPL", "MSFT", "AMZN",
                       "META", "GOOGL", "MSTR", "COIN", "HOOD", "XAU", "XAG"}
        return coin if coin in passthrough else None
