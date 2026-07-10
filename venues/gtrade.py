#!/usr/bin/env python3
"""
gTrade (Gains Network, Arbitrum) venue adapter — the NON-CRYPTO extension HL can't give us.
gTrade runs forex/commodity/index/stock perps on-chain (XAU/XAG/WTI/NATGAS/NAS100/SPX500/
NVDA/TSLA/SPCX/CRCL...), exactly Variational's non-crypto book.

STATUS:
  ✅ get_addresses  — /open-trades network feed (verified: ~337 live traders), real 0x addrs
  ✅ get_positions  — /open-trades/<addr> live positions (uPnL TODO: needs mark-price feed)
  ✅ to_variational — pairIndex/symbol -> instrument (majors pass through; aliases mapped)
  ✅ get_fills      — personal-trading-history REST decoder (verified 2026-06-23). gTrade's
                     global backend exposes every executed event with gross+NET pnl; we pair
                     opens<->closes by tradeId and emit forensic-schema open/close fills, so
                     the SAME forensic_core.metrics_from_fills + gates() run unchanged.
READ-ONLY.
"""
import json, urllib.request
from base import VenueAdapter

BACKEND = "https://backend-arbitrum.gains.trade"          # live positions + roster feed
HIST = "https://backend-global.gains.trade/api/personal-trading-history"   # closed history
HIST_CHAIN = 42161                                        # Arbitrum
HIST_PAGE = 100                                           # events per cursor page
HIST_MAX_PAGES = 3                                        # cap ~300 most-recent events/addr

CLOSE_ACTIONS = {"TradeClosedTP", "TradeClosedSL", "TradeClosedMarket", "TradeClosedLIQ"}
OPEN_ACTIONS = {"TradeOpenedMarket", "TradeOpenedLimit"}

# gTrade 'from' symbol -> Variational instrument. Stock feeds carry _N suffixes (TSLA_1,
# GME_1, NFLX_1) that _base() strips before lookup; majors pass through, index aliased.
_VAR = {"WTI": "CL", "NAS100": "QQQ", "SPX500": "US500", "SPX": "US500", "US100": "QQQ",
        "US500": "US500"}
_VAR_PASSTHROUGH = {"BTC", "ETH", "SOL", "XAU", "XAG", "XPT", "XPD", "NATGAS", "HG",
                    "NVDA", "TSLA", "META", "MSFT", "GOOGL", "AMZN", "AAPL", "NFLX",
                    "COIN", "HOOD", "PLTR", "MSTR", "SPY", "QQQ", "SPCX", "CRCL", "GME",
                    "SNAP", "PYPL", "LMT", "URA", "CRWD", "EUR", "LINK", "DOGE", "XRP",
                    "BNB", "AVAX", "LTC", "ARB", "SUI", "HYPE", "WLD", "PEPE", "ONDO"}


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "hl-bot/venues"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _base(sym):
    """gTrade feed symbol -> bare ticker. Strips versioned stock suffixes (TSLA_1 -> TSLA)."""
    if not sym:
        return None
    s = sym.split("/")[0]
    if "_" in s and s.rsplit("_", 1)[1].isdigit():
        s = s.rsplit("_", 1)[0]
    return s


class GTradeAdapter(VenueAdapter):
    name = "gtrade"
    history_ready = True         # REST history decoder live (was the stub)

    def __init__(self):
        self._pairs = None       # pairIndex -> 'from' symbol

    def _pair_symbol(self, idx):
        if self._pairs is None:
            try:
                tv = _get(f"{BACKEND}/trading-variables")
                self._pairs = [p.get("from") for p in tv.get("pairs", [])]
            except Exception:
                self._pairs = []
        try:
            return self._pairs[int(idx)]
        except (IndexError, ValueError, TypeError):
            return None

    def get_addresses(self, limit=2000):
        try:
            data = _get(f"{BACKEND}/open-trades")
        except Exception as e:
            print("gTrade /open-trades failed:", e); return []
        seen = []
        for row in data if isinstance(data, list) else []:
            tr = row.get("trade", row) if isinstance(row, dict) else {}
            u = tr.get("user")
            if u and u not in seen:
                seen.append(u)
        return seen[:limit]

    def get_positions(self, addr):
        """Live open positions -> clearinghouseState shape. uPnL=0 until a mark-price feed
        is wired (so paper_drag is currently neutral for gTrade — documented limitation)."""
        try:
            data = _get(f"{BACKEND}/open-trades/{addr}")
        except Exception:
            return {"assetPositions": []}
        aps = []
        for row in data if isinstance(data, list) else []:
            tr = row.get("trade", row) if isinstance(row, dict) else {}
            sym = _base(self._pair_symbol(tr.get("pairIndex")))
            if not sym:
                continue
            coll = float(tr.get("collateralAmount", 0) or 0) / 1e18
            lev = float(tr.get("leverage", 0) or 0) / 1000.0
            szi = coll * lev * (1 if tr.get("long") else -1)
            aps.append({"position": {"coin": sym, "szi": szi,
                                     "leverage": {"value": lev}, "unrealizedPnl": 0,
                                     "entryPx": tr.get("openPrice")}})
        return {"assetPositions": aps}

    def get_fills(self, addr):
        """personal-trading-history events -> round-trips -> synthetic open/close fills.
        Pair opens<->closes by tradeId: emit an open leg (closedPnl=0) and a close leg
        (closedPnl=pnl_net), SAME sz + opposite side, so each round-trip nets to zero for
        forensic_core's net-tracking. realized=pnl_net (net of fees); ret_pct=pnl_net/size
        (size is USD collateral). On a TradeClosedLIQ the full collateral is forfeit
        (mirrors ostium's LIQFIX): book closedPnl=-size, ret_pct=-1.0."""
        events, cursor = [], None
        for _ in range(HIST_MAX_PAGES):
            url = f"{HIST}/{addr}?chainId={HIST_CHAIN}&limit={HIST_PAGE}"
            if cursor:
                url += f"&cursor={cursor}"
            try:
                d = _get(url, timeout=20)
            except Exception:
                break
            page = d.get("data", []) or []
            events += page
            pg = d.get("pagination") or {}
            cursor = pg.get("nextCursor")
            if not pg.get("hasMore") or not cursor or not page:
                break

        # opens by tradeId: entry price + collateral size (for hold-time / entry)
        opens = {}
        for ev in events:
            if ev.get("action") in OPEN_ACTIONS:
                tid = ev.get("tradeId")
                if tid is not None and tid not in opens:
                    opens[tid] = ev

        fills = []
        for ev in events:
            act = ev.get("action")
            if act not in CLOSE_ACTIONS:
                continue
            coin = _base(ev.get("pair"))
            if not coin:
                continue
            try:
                size = float(ev.get("size") or 0)          # USD collateral / margin
                cpx = float(ev.get("price") or 0)
                ct = int(_iso_ms(ev.get("date")))
            except (ValueError, TypeError):
                continue
            if size <= 0 or cpx <= 0:
                continue
            is_long = int(ev.get("long") or 0) == 1
            is_liq = act == "TradeClosedLIQ"
            if is_liq:
                pnl = -size                                # full collateral forfeit
                ret = -1.0
            else:
                pnl = float(ev.get("pnl_net") or 0)        # net of all fees
                ret = pnl / size if size else 0.0
            tid = ev.get("tradeId")
            op = opens.get(tid)

            # open leg (closedPnl=0): use the matching open's entry px when we have it
            if op is not None:
                try:
                    opx = float(op.get("price") or 0) or cpx
                    ot = int(_iso_ms(op.get("date")))
                except (ValueError, TypeError):
                    opx, ot = cpx, ct - 1
            else:
                opx, ot = cpx, ct - 1                      # synth open just before close
            fills.append({"coin": coin, "side": "B" if is_long else "A", "sz": size,
                          "px": opx or 1.0, "time": ot, "closedPnl": 0.0, "fee": 0.0,
                          "crossed": True})
            # close leg (closedPnl=pnl_net): opposite side, market/LIQ closes are taker
            fills.append({"coin": coin, "side": "A" if is_long else "B", "sz": size,
                          "px": cpx or 1.0, "time": ct, "closedPnl": pnl, "fee": 0.0,
                          "crossed": True, "liq": is_liq, "ret_pct": ret})
        return fills

    def to_variational(self, coin):
        c = _base(coin)
        if c in _VAR_PASSTHROUGH:
            return c
        return _VAR.get(c)


def _iso_ms(s):
    """ISO date '2024-02-09T02:42:23.000Z' -> epoch ms."""
    import datetime as _dt
    if not s:
        return 0
    s = s.replace("Z", "+00:00")
    return int(_dt.datetime.fromisoformat(s).timestamp() * 1000)
