#!/usr/bin/env python3
"""
Dune-Analytics venue adapter (GMX / dYdX) for the hl-bot copy-trader framework.

STATUS (probed live 2026-06-21, Dune Plus key): **NOT a live-roster source as-is.**
This adapter is the correct, reusable scaffold + the documented forensic of WHY Dune
can't currently feed the roster, so the next agent doesn't re-burn credits discovering it.

What was verified on Dune (real queries, real rows):
  GMX
  ----
  * `gmx_arbitrum.perpetual_trades` IS the only curated GMX *perp* table. Columns:
      blockchain, project, version, frontend, block_time, virtual_asset, underlying_asset,
      market, market_address, volume_usd, fee_usd, margin_usd, trade, trader,
      volume_raw, tx_hash, tx_to, tx_from, evt_index.
    `trade` vocabulary: open-long, open-short, close-long, close-short,
                        liquidate-long, liquidate-short  (<- explicit liquidation flag, good).
    TWO HARD BLOCKERS:
      (a) STALE / DEAD VENUE. This is GMX **v1**. Activity collapsed after 2025-07:
          opens stop 2025-07-09; only a handful of straggler closes reach 2026-03-01.
          Monthly counts 2025: Apr 9399, May 5125, Jun 3970, Jul 1673, Aug 17, then ~1/mo.
          Every trader's recency_d is >300d -> fails trust_forensic.gates() staleness (>14d).
          (GMX **v2** / GMX-Synthetics is the live market and has NO decoded perp-PnL table
           on Dune — only `gmx.trades`, a spot-swap table with token_bought/sold, no
           margin / PnL / long-short, so it CANNOT reconstruct perp round-trips.)
      (b) NO PRICE, NO REALIZED-PnL COLUMN. perpetual_trades has volume_usd/margin_usd/
          fee_usd only — no execution price and no closedPnl. forensic_core REQUIRES per-fill
          px + closedPnl to compute wr / payoff / realized / trade-geometry SL. So even the
          historical rows can't be vetted from this table directly. The PnL truth lives in the
          raw Vault events (`vault_evt_closeposition`, `vault_evt_updatepnl`,
          `vault_evt_increaseposition`/`decreaseposition` carry price+size+account+pnl) — a
          large decode job, and only for a DEAD v1 venue, so not worth it now.

  dYdX
  ----
  * Dune `dydx_perpetual_ethereum.perpetualv1_evt_logtrade` is the StarkEx v3 era — DEAD
    since 2021-04-20 (last row). Useless.
  * dYdX **v4** (the live chain) has NO Dune decoded table. Per the handoff, fall back to the
    public indexer https://indexer.dydx.trade/v4 (no auth). BUT the indexer has NO trader
    enumeration: the public trade tape (`/v4/trades/perpetualMarket/<MKT>`) is ANONYMIZED
    (no taker/maker address) and `/v4/fills` requires an address you already have. So the
    indexer gives per-trader history IF you have an address list, but cannot DISCOVER traders.
    A dYdX-v4 adapter therefore needs an external address source (on-chain Cosmos tx indexer
    or a trusted leaderboard) — out of scope for a Dune-backed harvest. Left as a stub.

=> Conclusion reported to the operator: build is correct & ready, but produced ZERO roster
   additions because both target venues are unservable via Dune today. Do NOT fabricate rows.

When a usable table appears (a GMX-v2 decoded perp table with price+pnl, or a dYdX-v4 Dune
table), wire its column mapping into `_RANK_SQL` / `get_fills` below and this adapter runs
through the SAME forensic_core + trust_forensic gates as every other venue. READ-ONLY.
"""
import os, json, time, urllib.request, urllib.error
from base import VenueAdapter

DUNE_API = "https://api.dune.com/api/v1"
# loaded from /opt/bafscaper/config/.env (set -a; . .env; set +a) — Plus tier, verified.
DUNE_KEY = os.environ.get("DUNE_API_KEY", "")

# --- GMX v1 Arbitrum perp table (the only curated GMX perp table on Dune) ---
GMX_TABLE = "gmx_arbitrum.perpetual_trades"
LIQUIDATE_TRADES = ("liquidate-long", "liquidate-short")
OPEN_TRADES = ("open-long", "open-short")
CLOSE_TRADES = ("close-long", "close-short")

# GMX underlying -> Omni/Variational instrument. Loaded from the live universe file, aliased
# where the literal symbol differs. (Mirrors research/remap.py:to_omni / ALIAS.)
_UNIV_FILE = "/opt/bafscaper/equities_copy/variational_assets.txt"
try:
    OMNI = set(open(_UNIV_FILE).read().split())
except OSError:
    OMNI = set()
ALIAS = {"WETH": "ETH", "WBTC": "BTC", "WBTC.B": "BTC", "BTC.B": "BTC", "WAVAX": "AVAX",
         "WSOL": "SOL", "WTI": "CL", "BRENT": "CL", "NDX": "QQQ", "DJI": "US30"}


def _to_omni(coin):
    c = str(coin).upper()
    if ":" in c:
        return None
    if c in OMNI:
        return c
    a = ALIAS.get(c)
    return a if (a and a in OMNI) else None


# ---------------------------------------------------------------------------
# Dune REST helpers. Frugal: ONE reusable private-query slot (the Plus tier caps
# private-query COUNT, not executions), PATCH'd per call instead of creating N queries.
# ---------------------------------------------------------------------------
def _req(method, path, body=None):
    url = f"{DUNE_API}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"X-Dune-API-Key": DUNE_KEY,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def _run_sql(sql, query_id=None, perf="medium", limit=1000, poll=60):
    """Execute SQL on Dune. Reuses query_id (PATCH) if given, else creates one.
    Returns (rows, query_id). Polls to completion."""
    if query_id is None:
        query_id = _req("POST", "/query",
                        {"name": "hlbot_dune_adapter", "query_sql": sql,
                         "is_private": True})["query_id"]
    else:
        _req("PATCH", f"/query/{query_id}", {"query_sql": sql})
    eid = _req("POST", f"/query/{query_id}/execute", {"performance": perf})["execution_id"]
    for _ in range(poll):
        res = _req("GET", f"/execution/{eid}/results?limit={limit}")
        st = res.get("state")
        if st == "QUERY_STATE_COMPLETED":
            return res["result"]["rows"], query_id
        if st == "QUERY_STATE_FAILED":
            raise RuntimeError(f"Dune query failed: {res.get('error')}")
        time.sleep(3)
    raise TimeoutError("Dune execution did not complete in time")


# Strategy step 1 — cheap ranking aggregation. GROUP BY trader over a recent window;
# count trades, sum volume/fees, FLAG liquidations up-front (handoff #1 filter).
_RANK_SQL = """
SELECT trader,
       count(*)                                          AS n_trades,
       sum(volume_usd)                                   AS vol,
       sum(fee_usd)                                      AS fees,
       count(*) FILTER (WHERE trade LIKE 'liquidate%')   AS liqs,
       max(block_time)                                   AS last_t
FROM {table}
WHERE block_time > timestamp '{since}'
GROUP BY 1
HAVING count(*) >= {min_trades}
ORDER BY vol DESC
LIMIT {limit}
"""


class DuneGMXAdapter(VenueAdapter):
    """GMX-on-Dune adapter. Functional against the table, but the table is a DEAD v1 venue
    with no price/PnL column (see module docstring) -> get_fills can't produce forensic-
    gradeable fills, so vet() returns INSUFFICIENT. Kept as the correct scaffold."""
    name = "gmx"
    history_ready = False   # scan_multi prints the "history decoder pending" note

    def __init__(self, since="2025-04-01", min_trades=20, query_id=None):
        self.since = since
        self.min_trades = min_trades
        # reuse ONE Dune query slot across calls (Plus tier caps private-query COUNT, not
        # executions). Pass an existing query_id to avoid creating a new one when at the cap.
        self._qid = query_id or os.environ.get("DUNE_QUERY_SLOT")
        if self._qid:
            self._qid = int(self._qid)
        self.rank_cache = {}        # trader -> {n_trades, vol, fees, liqs, last_t}

    def get_addresses(self, limit=200):
        sql = _RANK_SQL.format(table=GMX_TABLE, since=self.since,
                               min_trades=self.min_trades, limit=limit)
        rows, self._qid = _run_sql(sql, self._qid, limit=limit)
        out = []
        for r in rows:
            tr = (r.get("trader") or "").lower()
            if not tr:
                continue
            self.rank_cache[tr] = r
            out.append(tr)
        return out

    def get_fills(self, addr):
        """Pull this trader's raw rows and map to the forensic fill schema.

        BLOCKER: gmx_arbitrum.perpetual_trades has NO price and NO realized-PnL column, so
        closedPnl can only be left 0 and px is absent. forensic_core then yields no valid
        round-trip economics (wr/payoff/realized all degenerate) -> the trader is correctly
        rejected as INSUFFICIENT rather than vetted on fabricated numbers. The liquidation
        flag IS recoverable (trade type) and is surfaced via liq_count() for the #1 filter.
        Returns [] to make the unservable state explicit to vet()/scan_multi.
        """
        return []

    def liq_count(self, addr):
        """On-chain liquidation/exit tally for the #1 'lets-run' filter — the ONE forensic
        signal this table DOES support. Returns {liq, n_close, liq_rate}."""
        r = self.rank_cache.get(addr.lower())
        if r is None:
            return {"liq": 0, "n_close": 0, "liq_rate": 0.0}
        liq = int(r.get("liqs") or 0)
        # n_close not separately ranked; liq_rate vs n_trades is a conservative proxy.
        n = int(r.get("n_trades") or 1)
        return {"liq": liq, "n_close": n, "liq_rate": round(liq / max(n, 1), 3)}

    def get_positions(self, addr):
        return {"assetPositions": []}

    def to_variational(self, coin):
        return _to_omni(coin)


class DuneDydxAdapter(VenueAdapter):
    """dYdX adapter STUB. Dune's only dydx table is the dead 2021 StarkEx v1 era; dYdX v4
    (live) has no Dune table and the public indexer can't enumerate traders (anonymized tape,
    address-keyed fills). Needs an external address source before it can run — not Dune-backed.
    """
    name = "dydx"
    history_ready = False
    INDEXER = "https://indexer.dydx.trade/v4"

    def get_addresses(self, limit=200):
        # No public trader-enumeration endpoint on the v4 indexer. Cannot harvest from Dune
        # (dead v1 table) either. Return [] honestly rather than guess.
        return []

    def get_fills(self, addr):
        return []

    def get_positions(self, addr):
        return {"assetPositions": []}

    def to_variational(self, coin):
        # dYdX markets are 'BTC-USD' style; strip the quote.
        return _to_omni(str(coin).split("-")[0])
