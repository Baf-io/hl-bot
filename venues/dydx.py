#!/usr/bin/env python3
"""
dYdX v4 venue adapter — READ-ONLY copy-trading scanner.
Data source: dYdX v4 Indexer REST (https://indexer.dydx.trade/v4).
Discovery: Cosmos chain RPC tx_search for recent MsgPlaceOrder senders.

Key design notes:
- dYdX fills do NOT include per-fill closedPnl. It is reconstructed from
  entryPriceBefore + positionSizeBefore fields present on each fill.
- Liquidation detection: fill type LIQUIDATED (trader was force-closed) and
  OFFSETTING (auto-deleverage) flag liq=True. LIQUIDATION fills are also
  force-closes where the account was made the counterparty by the insurance fund
  against their own position — also flagged liq=True.
- Discovery: iterates across multiple block ranges of the Cosmos RPC tx_search
  to extract unique sender addresses from MsgPlaceOrder transactions, then
  validates each address has indexer fills. No public leaderboard API exists.
  Yields typically 50-200 unique active addresses per 100k-block window scan.

Fill schema (forensic_core compatible):
  {"coin": str, "side": "B"|"A", "sz": float, "px": float, "time": int_ms,
   "closedPnl": float, "fee": float, "crossed": bool}
  Close fills additionally carry "liq": True when forced.
"""
import json, time, urllib.request, urllib.parse
from base import VenueAdapter

INDEXER = "https://indexer.dydx.trade/v4"
# Cosmos RPC — kingnodes returns results in ~10-12s; publicnode is slower (~25s).
# Both require the query to be pre-encoded (double-quoted in the URL) and the
# User-Agent to be curl-like (plain urllib gets 500 from kingnodes).
COSMOS_RPC = "https://dydx-ops-rpc.kingnodes.com"

# fill types that represent a forced close of the ACCOUNT HOLDER's position
LIQ_TYPES = {"LIQUIDATED", "LIQUIDATION", "OFFSETTING"}

# dYdX v4 Indexer needs a User-Agent — raw urllib gets 403
_HEADERS = {"User-Agent": "curl/7.88.1", "Accept": "application/json"}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _indexer(path, params=None, timeout=20):
    url = INDEXER + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return _get(url, timeout=timeout)


# Pre-encoded Cosmos RPC query for MsgPlaceOrder senders.
# Cosmos tx_search requires the query value to be URL-encoded with the query
# string itself double-quoted in the URL (i.e. ?query="...").
# urllib.parse.urlencode double-encodes the single-quotes → 500.
# Build the URL manually with literal percent-encoding instead.
_RPC_QUERY_ENCODED = (
    "%22message.action%3D%27%2Fdydxprotocol.clob.MsgPlaceOrder%27%22"
)


def _rpc_tx_search(per_page=100, page=1, timeout=45):
    """Cosmos RPC tx_search for MsgPlaceOrder senders — returns result dict or {}.
    NOTE: order_by=desc causes HTTP 500 on kingnodes — omitted intentionally."""
    url = ("%s/tx_search?query=%s&per_page=%d&page=%d"
           % (COSMOS_RPC, _RPC_QUERY_ENCODED, per_page, page))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "curl/7.88.1",
                                                    "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
        return d.get("result", {})
    except Exception:
        return {}


def _extract_senders(txs):
    """Pull dydx1… sender addresses from MsgPlaceOrder tx events."""
    out = set()
    for t in txs:
        for ev in t.get("tx_result", {}).get("events", []):
            if ev.get("type") != "message":
                continue
            for attr in ev.get("attributes", []):
                if (attr.get("key") == "sender"
                        and str(attr.get("value", "")).startswith("dydx1")):
                    out.add(attr["value"])
    return out


# ---------------------------------------------------------------------------
# Variational asset universe — loaded once from the canonical file.
# ---------------------------------------------------------------------------
_VAR_ASSETS = None

def _var_assets():
    global _VAR_ASSETS
    if _VAR_ASSETS is None:
        try:
            with open("/opt/bafscaper/equities_copy/variational_assets.txt") as f:
                _VAR_ASSETS = set(f.read().split())
        except Exception:
            _VAR_ASSETS = set()
    return _VAR_ASSETS


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class DydxAdapter(VenueAdapter):
    name = "dydx"

    # -----------------------------------------------------------------------
    # DISCOVERY: scan recent MsgPlaceOrder txs via Cosmos RPC tx_search.
    # Strategy: sweep a window of recent block heights across multiple pages
    # to harvest unique active sender addresses, then thin to those with
    # actual fills on the indexer (active traders).
    # -----------------------------------------------------------------------
    def get_addresses(self, limit=2000):
        """
        Extract unique dYdX v4 trader addresses from recent on-chain orders.
        Uses Cosmos RPC tx_search on MsgPlaceOrder events — no auth required.
        Returns up to `limit` addresses that have at least 1 fill on the indexer.

        Note: the Cosmos RPC query is pre-encoded (kingnodes requires the query
        value to be double-quoted and curl-like UA; urllib.parse.urlencode
        double-encodes single-quotes → 500). Height filters are NOT applied
        because tx_search with AND + height filters also returns 500 on kingnodes
        (the simple action= query works fine). The RPC returns results ordered by
        height desc so recent addresses naturally come first.

        Typical yield: 30–100 unique active addresses per 3-page scan (100 txs/page).
        Each RPC page takes ~12s; 3 pages = ~40s total for discovery.
        """
        addrs = set()

        # Fetch pages of MsgPlaceOrder txs (newest first) — stop when we have
        # enough candidate addresses or exhaust pages (total ~250k txs on mainnet).
        max_pages = min(20, max(3, limit // 10))  # 3 pages → ~30+ unique addrs
        for page in range(1, max_pages + 1):
            res = _rpc_tx_search(per_page=100, page=page)
            txs = res.get("txs", [])
            if not txs:
                break
            addrs |= _extract_senders(txs)
            total = int(res.get("total_count") or 0)
            if page * 100 >= total:
                break
            if len(addrs) >= limit * 2:
                break  # enough candidates before validation pass

        # light validation: check each address has fills on the indexer
        # (filters out MM bots / one-off accounts with no fill history)
        validated = []
        for addr in list(addrs):
            if len(validated) >= limit:
                break
            try:
                d = _indexer("/fills", {"address": addr,
                                        "subaccountNumber": 0,
                                        "limit": 1})
                if d.get("fills"):
                    validated.append(addr)
            except Exception:
                pass
            # small delay to avoid hammering the indexer
            time.sleep(0.05)

        return validated[:limit]

    # -----------------------------------------------------------------------
    # FILLS: fetch all fills and reconstruct closedPnl from position context.
    # -----------------------------------------------------------------------
    def get_fills(self, addr):
        """
        Fetches full fill history for (addr, subaccountNumber=0) from the
        dYdX v4 indexer. Paginates via createdBeforeOrAtHeight cursor until
        all fills are returned.

        closedPnl reconstruction:
          - Fill is a CLOSE when the fill direction reduces the existing position
            (positionSideBefore=LONG and side=SELL, or SHORT+BUY).
          - For close fills: PnL = (exitPx - entryPx)*sz (long) or
            (entryPx - exitPx)*sz (short).
          - For open fills: closedPnl = 0.
          - fill.entryPriceBefore is the VWAP of the existing position before
            this fill — available on most fills; falls back to 0 if absent.

        Liquidation flag:
          - fill["liq"] = True when type in {LIQUIDATED, LIQUIDATION, OFFSETTING}.
        """
        all_fills = []
        cursor_height = None
        for _ in range(100):    # max 100 pages × 100 = 10 000 fills per subaccount
            params = {"address": addr, "subaccountNumber": 0, "limit": 100}
            if cursor_height is not None:
                params["createdBeforeOrAtHeight"] = cursor_height
            try:
                d = _indexer("/fills", params)
            except Exception:
                break
            page = d.get("fills", [])
            if not page:
                break
            all_fills.extend(page)
            if len(page) < 100:
                break
            # cursor = height of last fill in page (oldest in this batch)
            cursor_height = int(page[-1].get("createdAtHeight", 0))
            if cursor_height <= 0:
                break

        return [self._norm_fill(f) for f in all_fills if f.get("market")]

    @staticmethod
    def _norm_fill(f):
        """Normalize one raw dYdX indexer fill to the forensic fill schema."""
        market = f.get("market", "")
        # dYdX markets are "BTC-USD" — strip the "-USD" suffix for coin
        coin = market.split("-")[0] if "-" in market else market

        raw_side = f.get("side", "BUY")
        side = "B" if raw_side == "BUY" else "A"

        try:
            px = float(f.get("price") or 0)
        except (ValueError, TypeError):
            px = 0.0
        try:
            sz = float(f.get("size") or 0)
        except (ValueError, TypeError):
            sz = 0.0
        try:
            fee = float(f.get("fee") or 0)
        except (ValueError, TypeError):
            fee = 0.0

        # Parse timestamp — indexer provides ISO8601 createdAt
        created_at = f.get("createdAt", "")
        t_ms = _parse_iso_ms(created_at)

        fill_type = f.get("type", "LIMIT")
        is_liq = fill_type in LIQ_TYPES

        # Reconstruct closedPnl from position context fields
        ps_side = f.get("positionSideBefore", "")
        entry_px_str = f.get("entryPriceBefore", None)
        pos_sz_before = f.get("positionSizeBefore", None)

        # A fill closes (reduces) the existing position when:
        #   LONG + SELL or SHORT + BUY
        is_close = ((ps_side == "LONG" and raw_side == "SELL") or
                    (ps_side == "SHORT" and raw_side == "BUY"))

        closed_pnl = 0.0
        if is_close and entry_px_str and px > 0 and sz > 0:
            try:
                entry_px = float(entry_px_str)
                if entry_px > 0:
                    if ps_side == "LONG":
                        closed_pnl = (px - entry_px) * sz
                    else:  # SHORT
                        closed_pnl = (entry_px - px) * sz
            except (ValueError, TypeError):
                closed_pnl = 0.0

        # liquidity: TAKER fills cross the spread
        crossed = f.get("liquidity", "TAKER") == "TAKER"

        result = {
            "coin": coin,
            "side": side,
            "sz": sz,
            "px": px,
            "time": t_ms,
            "closedPnl": round(closed_pnl, 8),
            "fee": fee,
            "crossed": crossed,
        }
        if is_liq:
            result["liq"] = True
        return result

    # -----------------------------------------------------------------------
    # POSITIONS: open perpetual positions shaped like clearinghouseState.
    # -----------------------------------------------------------------------
    def get_positions(self, addr):
        """
        Returns open positions in clearinghouseState-compatible format:
        {"assetPositions": [{"position": {
            "coin": str, "szi": float (signed), "leverage": {"value": float},
            "unrealizedPnl": float, "entryPx": float}}]}
        """
        try:
            d = _indexer("/perpetualPositions",
                         {"address": addr, "subaccountNumber": 0, "status": "OPEN"})
        except Exception:
            return {"assetPositions": []}

        aps = []
        for pos in d.get("positions", []):
            market = pos.get("market", "")
            coin = market.split("-")[0] if "-" in market else market
            side = pos.get("side", "LONG")
            try:
                sz = float(pos.get("size") or 0)
            except (ValueError, TypeError):
                sz = 0.0
            szi = sz if side == "LONG" else -sz
            try:
                entry_px = float(pos.get("entryPrice") or 0)
            except (ValueError, TypeError):
                entry_px = 0.0
            try:
                upnl = float(pos.get("unrealizedPnl") or 0)
            except (ValueError, TypeError):
                upnl = 0.0
            # Derive leverage from maxSize and entryPrice if available,
            # otherwise leave as 0 (no margin data in this endpoint).
            # dYdX indexer perpetualPositions doesn't expose leverage directly.
            lev = 0.0

            aps.append({"position": {
                "coin": coin,
                "szi": szi,
                "leverage": {"value": lev},
                "unrealizedPnl": upnl,
                "entryPx": entry_px,
            }})
        return {"assetPositions": aps}

    # -----------------------------------------------------------------------
    # VARIATIONAL SYMBOL MAPPING
    # -----------------------------------------------------------------------
    def to_variational(self, coin):
        """
        Map a dYdX market base symbol (e.g. "BTC" from "BTC-USD") to a
        Variational ticker. Pass through if the base symbol is in the
        Variational asset universe; return None otherwise.
        """
        base = coin.split("-")[0] if "-" in coin else coin
        va = _var_assets()
        if base in va:
            return base
        return None


# ---------------------------------------------------------------------------
# ISO8601 → milliseconds helper (no dateutil dependency)
# ---------------------------------------------------------------------------
def _parse_iso_ms(s):
    """Parse "2026-06-22T21:30:33.149Z" -> int milliseconds since epoch."""
    if not s:
        return 0
    try:
        # strip trailing Z, split on dot for optional fractional seconds
        s = s.rstrip("Z")
        if "." in s:
            dt_part, frac = s.split(".", 1)
            ms_frac = int(frac[:3].ljust(3, "0"))  # always 3 digits
        else:
            dt_part = s
            ms_frac = 0
        # parse with time.strptime (no datetime import needed but we use it for clarity)
        import datetime
        dt = datetime.datetime.strptime(dt_part, "%Y-%m-%dT%H:%M:%S")
        epoch = datetime.datetime(1970, 1, 1)
        epoch_ms = int((dt - epoch).total_seconds() * 1000) + ms_frac
        return epoch_ms
    except Exception:
        return 0
