#!/usr/bin/env python3
"""
Ostium (Arbitrum) venue adapter — the VERIFIED EQUITIES/RWA extension. Ostium runs
stock/index/commodity/forex perps on-chain; its Ormi subgraph exposes every order with
real prices, PnL payout, and execution timestamps. Curl-verified 2026-06-21.

Data model (NOT HL-style fills): positions are Trade rows; the truth is in `orders` —
each tradeID has an Open order and a closing order (Close/StopLoss/TakeProfit/Liquidation)
carrying executedAt + amountSentToTrader (actual payout). We reconstruct round-trips from
orders and emit synthetic open/close fills so the SAME forensic_core.metrics_from_fills +
trust_forensic.gates() run unchanged.

Calibration (verified vs real trades): collateral/notional ÷1e6 (USDC), leverage ÷100,
price ÷1e18, closePercent ÷10000. PnL = (amountSentToTrader - collateral·frac)/1e6 (net of
all fees, since amountSentToTrader is the real payout). READ-ONLY.
"""
import json, urllib.request
from base import VenueAdapter

OST = ("https://api.subgraph.ormilabs.com/api/public/"
       "67a599d5-c8d2-4cc4-9c4d-2975a97bc5d8/subgraphs/ost-prod/live/gn")
CLOSE_ACTIONS = {"Close", "StopLoss", "TakeProfit", "Liquidation"}
# forex-base legs / non-instrument junk Ostium reports as pair.from — not tradeable positions
SKIP_COINS = {"USD", "USDT", "USDC"}

# Ostium symbol -> Variational instrument (majors/stocks pass through; index/energy aliased).
_VAR = {"WTI": "CL", "NDX": "QQQ", "SPX": "US500", "DJI": "US30", "US100": "QQQ"}
_PASS = {"BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI", "LTC",
         "ARB", "WLD", "CL", "XAU", "XAG", "NATGAS", "US500", "QQQ", "US30",
         "NVDA", "TSLA", "AAPL", "META", "MSFT", "AMZN", "GOOGL"}
# forex (EUR/GBP/JPY) REMOVED — confirmed NOT tradeable on Omni (EUR redirects off the perp route)
# NOTE: validate against Omni's live Markets list before live — a symbol not actually on Omni
# maps here but the order fails at place-time.


def _gql(query, timeout=30):
    body = json.dumps({"query": query}).encode()
    req = urllib.request.Request(OST, data=body, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    return d.get("data", {}) or {}


class OstiumAdapter(VenueAdapter):
    name = "ostium"

    def get_addresses(self, limit=2000):
        out, skip = [], 0
        while len(out) < limit:
            q = ('{ users(first:1000, skip:%d, orderBy:totalClosedVolume, '
                 'orderDirection:desc, where:{totalTrades_gt:10}){ id } }' % skip)
            us = _gql(q).get("users", [])
            if not us:
                break
            out += [u["id"] for u in us]
            skip += 1000
            if len(us) < 1000:
                break
        return out[:limit]

    def get_fills(self, addr):
        """Executed orders -> round-trips -> synthetic open/close fills (forensic schema)."""
        orders, last = [], 9999999999
        for _ in range(25):
            q = ('{ orders(first:1000, where:{trader:"%s", isPending:false, '
                 'isCancelled:false, executedAt_lt:%d}, orderBy:executedAt, '
                 'orderDirection:desc){ orderAction tradeID pair{from} isBuy collateral '
                 'price totalProfitPercent amountSentToTrader closePercent executedAt } }'
                 % (addr.lower(), last))
            page = _gql(q).get("orders", [])
            if not page:
                break
            orders += page
            last = int(page[-1]["executedAt"])
            if len(page) < 1000:
                break
        orders.sort(key=lambda o: int(o["executedAt"]))   # newest-first pull -> back to chronological
        fills = []
        for o in orders:
            coin = (o.get("pair") or {}).get("from")
            if not coin or coin in SKIP_COINS:
                continue
            try:
                px = float(o["price"]) / 1e18 if o.get("price") else 1.0
                t = int(o["executedAt"]) * 1000
            except (ValueError, TypeError):
                continue
            is_long = bool(o["isBuy"])
            if o["orderAction"] == "Open":
                fills.append({"coin": coin, "side": "B" if is_long else "A", "sz": 1.0,
                              "px": px or 1.0, "time": t, "closedPnl": 0.0, "fee": 0.0,
                              "crossed": True})
            elif o["orderAction"] in CLOSE_ACTIONS:
                coll = float(o.get("collateral", 0) or 0) / 1e6
                is_liq = o["orderAction"] == "Liquidation"
                if is_liq:
                    # LIQFIX: on a Liquidation Ostium returns amountSentToTrader=0,
                    # closePercent=0, totalProfitPercent=-1.00 -> the generic formula would
                    # book $0 (silently erasing the loss). A liquidation forfeits the FULL
                    # position collateral, so the realized loss is -collateral. (Verified vs
                    # ground truth: 0xd1216b 12 liqs=-$3,912, 0xe8a6be 11 liqs=-$9,452.)
                    pnl = -coll
                else:
                    # Realized $PnL = actual payout - collateral in. closePercent is "0" for
                    # auto-closes (SL/TP) and "10000" for manual, BOTH full-position closes here
                    # (never a genuine partial). The old coll*frac collapsed frac->0 (the string
                    # "0" is truthy, so `or 10000` never fired) -> pnl = whole payout, so EVERY
                    # close booked positive, wr=100%, losers erased (corrupted coin_forensic:
                    # BTC n=120 read +$35,981/100% WR; real -$424/29% WR). amountSentToTrader-coll
                    # is the fee/funding-inclusive ground truth; == totalProfitPercent*coll to the
                    # penny (verified 175/175 closes, 0 divergence, no zero-collateral closes).
                    pnl = (float(o.get("amountSentToTrader", 0) or 0) / 1e6) - coll
                # ret_pct from the venue's authoritative realized-% (totalProfitPercent/1e8);
                # verified == $-PnL%, and reliable where pnl/collateral is not (close orders
                # report collateral inconsistently). 1.0 == +100%. On a liq tpp == -1.00,
                # so ret_pct is already -1.0 (full loss) — recency wr/EV book it correctly.
                fills.append({"coin": coin, "side": "A" if is_long else "B", "sz": 1.0,
                              "px": px or 1.0, "time": t, "closedPnl": pnl, "fee": 0.0,
                              "crossed": True, "liq": is_liq,
                              "ret_pct": float(o.get("totalProfitPercent") or 0) / 1e8})
        return fills

    def get_positions_many(self, addrs):
        """ALL given traders' open positions in ONE subgraph query (trader_in) -> {addr: cs}.
        Lets copy_bot sweep the whole roster per cycle in a single cheap call = fast polling."""
        out = {a.lower(): {"assetPositions": []} for a in addrs}
        if not addrs:
            return out
        lst = ",".join('"%s"' % a.lower() for a in addrs)
        q = ('{ trades(first:1000, where:{trader_in:[%s], isOpen:true}){ trader pair{from} '
             'isBuy collateral leverage } }' % lst)
        agg = {}                                    # (trader, coin) -> [net_szi, lev]
        for t in _gql(q).get("trades", []):
            sym = (t.get("pair") or {}).get("from")
            tr = (t.get("trader") or "").lower()
            if not sym or sym in SKIP_COINS or tr not in out:
                continue
            coll = float(t.get("collateral", 0) or 0) / 1e6
            lev = float(t.get("leverage", 0) or 0) / 100.0
            szi = coll * lev * (1 if t["isBuy"] else -1)
            k = (tr, sym)
            if k in agg:
                agg[k][0] += szi                    # net same-coin trades into one position
            else:
                agg[k] = [szi, lev]
        for (tr, sym), (szi, lev) in agg.items():
            if abs(szi) < 1e-9:
                continue                            # netted flat
            out[tr]["assetPositions"].append(
                {"position": {"coin": sym, "szi": szi, "leverage": {"value": lev},
                              "unrealizedPnl": 0, "entryPx": None}})
        return out

    def get_positions(self, addr):
        q = ('{ trades(first:200, where:{trader:"%s", isOpen:true}){ pair{from} isBuy '
             'collateral leverage } }' % addr.lower())
        aps = []
        for t in _gql(q).get("trades", []):
            sym = (t.get("pair") or {}).get("from")
            if not sym or sym in SKIP_COINS:
                continue
            coll = float(t.get("collateral", 0) or 0) / 1e6
            lev = float(t.get("leverage", 0) or 0) / 100.0
            aps.append({"position": {"coin": (t.get("pair") or {}).get("from"),
                                     "szi": coll * lev * (1 if t["isBuy"] else -1),
                                     "leverage": {"value": lev}, "unrealizedPnl": 0,
                                     "entryPx": None}})
        return {"assetPositions": aps}

    def to_variational(self, coin):
        if coin in _PASS:
            return coin
        return _VAR.get(coin)
