#!/usr/bin/env python3
"""
Pacifica (Solana perps) venue adapter — VERIFIED, no-auth (needs a browser User-Agent).
Curl-verified 2026-06-21. Pacifica runs crypto perps on Solana; its public REST API
exposes a full per-account fill tape with entry+exit price, realized pnl, taker/maker flag,
and — its killer feature for OUR setup — an explicit `cause` field that names liquidations.

Data model (NOT a subgraph; a fill tape):
  /api/v1/leaderboard
      -> {success, data:[{address, pnl_30d, pnl_all_time, equity_current, volume_30d, ...}],
          has_more:false}  — returns ALL 7193 traders in ONE response, already pnl-ranked.
          Use as a cheap PRE-SCREEN (top-N by pnl/volume).
  /api/v1/positions/history?account=<ADDR>&limit=200[&cursor=<c>]
      -> {success, data:[{symbol, amount, price(EXIT/fill px), entry_price, fee, pnl,
          event_type:'fulfill_taker'|'fulfill_maker', side:'open_long'|'open_short'|
          'close_long'|'close_short', created_at(ms), cause}], next_cursor, has_more}
      This is the BOTH-LEGS tape (open AND close rows), per-account filtered (verified: two
      accounts return disjoint history_ids). We map it straight onto forensic_core's fill
      schema. cursor-paginate for full history.

CRITICAL CALIBRATION (learned from the raw tape, corrects the handoff's assumptions):
  * positions/history has OPEN rows too — not just round-trips. An open row's `pnl` is a tiny
    funding/fee artifact (e.g. -0.01), NOT a realized close. We FORCE closedPnl=0 on open legs
    and put the real pnl only on close legs, so forensic_core's FIFO geometry is correct.
  * `cause` in {normal, liquidation, backstop_liquidation, settlement}.
      - liquidation / backstop_liquidation  -> COUNT as a liquidation (the #1 reject filter).
      - settlement -> SKIP the row entirely: its `price` is a bogus settlement value
        (e.g. ETH px=100000) that would poison the %-move distribution.
  * `price` = the actual fill price; `entry_price` is informational. We pair open->close FIFO
    via forensic_core, so we feed open legs at `entry_price`(if present, else price) and close
    legs at `price` — matching the Ostium synthetic-fill approach.
  * Rate-limited (429). get_addresses needs no per-trader calls; get_fills paginates one
    account — scan_multi spaces accounts, and we add a small sleep between pages.
READ-ONLY.
"""
import json, time, urllib.request, urllib.error
from base import VenueAdapter

BASE = "https://api.pacifica.fi/api/v1"
HDRS = {"User-Agent": "Mozilla/5.0"}
LIQ_CAUSES = {"liquidation", "backstop_liquidation"}   # both = a forced exit
SKIP_CAUSES = {"settlement"}                            # bogus price -> drop from metrics

# Pacifica is crypto perps -> symbols are mostly DIRECT Omni tickers. Map the few aliases the
# same way research/fix_omni_tags.py does, and only EMIT a ticker that is actually on Omni
# (membership checked against variational_assets.txt — the single source of truth).
_ALIAS = {"WTI": "CL", "BRENT": "CL", "NDX": "QQQ", "HG": "COPPER", "UNG": "NATGAS",
          "SPX": "US500", "DJI": "US30"}
_OMNI_FILE = "/opt/bafscaper/equities_copy/variational_assets.txt"
try:
    with open(_OMNI_FILE) as _f:
        _OMNI = {t.strip().upper() for t in _f.read().split() if t.strip()}
except Exception:
    _OMNI = set()


def _get(url, timeout=30, retries=7):
    """GET with UA header + robust 429 backoff (honors Retry-After, exponential else)."""
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HDRS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                ra = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait = float(ra) if ra else min(2.0 * (2 ** i), 20.0)
                except (ValueError, TypeError):
                    wait = min(2.0 * (2 ** i), 20.0)
                time.sleep(wait)
                continue
            if e.code in (400, 404):     # bad/empty account
                return {"success": False, "data": []}
            time.sleep(0.5 * (i + 1))
        except Exception as e:
            last = e
            time.sleep(0.5 * (i + 1))
    if last:
        raise last
    return {"data": []}


class PacificaAdapter(VenueAdapter):
    name = "pacifica"

    def __init__(self):
        self._hist_cache = {}     # addr -> raw rows, so vet+liq_stats+geometry fetch ONCE

    def get_addresses(self, limit=2000):
        """Top-N of the (pnl-ranked) leaderboard, pre-screened to positive-pnl, real-volume
        traders so we don't waste per-account history calls on flat/empty accounts."""
        d = _get(f"{BASE}/leaderboard").get("data", []) or []
        rows = []
        for r in d:
            try:
                pnl30 = float(r.get("pnl_30d") or 0)
                pnlall = float(r.get("pnl_all_time") or 0)
                vol30 = float(r.get("volume_30d") or 0)
            except (ValueError, TypeError):
                continue
            # cheap pre-screen: must be net-positive somewhere and actually trade volume
            if (pnl30 > 0 or pnlall > 0) and vol30 > 0:
                rows.append((r["address"], pnl30, pnlall, vol30))
        # rank by 30d pnl then all-time (recent disciplined performers first)
        rows.sort(key=lambda x: (x[1], x[2]), reverse=True)
        return [a for a, *_ in rows[:limit]]

    def _history(self, addr, max_pages=15):
        """Cursor-paginate positions/history for one account. Returns raw rows (ALL legs).
        Cached per addr (vet/liq_stats/geometry all call this — fetch the tape only once)."""
        if addr in self._hist_cache:
            return self._hist_cache[addr]
        rows, cursor = [], None
        for _ in range(max_pages):
            url = f"{BASE}/positions/history?account={addr}&limit=200"
            if cursor:
                url += f"&cursor={cursor}"
            d = _get(url)
            page = d.get("data", []) or []
            rows += page
            cursor = d.get("next_cursor")
            if not d.get("has_more") or not cursor or not page:
                break
            time.sleep(0.35)            # be polite between pages (429 guard)
        self._hist_cache[addr] = rows
        return rows

    @staticmethod
    def _agg_by_order(rows):
        """Collapse the partial fill-rows of ONE order_id into a single execution event.
        Pacifica splits an open/close into many same-order_id partials (verified: 10 rows,
        one entry_price, fire within ~1ms). One order_id == one real entry or exit.
        Returns {sym, side, amt, px(qty-weighted fill px), entry(avg entry), pnl, taker, t}."""
        by = {}
        for r in rows:
            oid = r.get("order_id")
            by.setdefault(oid, []).append(r)
        out = []
        for oid, rs in by.items():
            try:
                amt = sum(abs(float(x.get("amount") or 0)) for x in rs)
                if amt <= 0:
                    continue
                px = sum(abs(float(x.get("amount") or 0)) * float(x.get("price") or 0)
                         for x in rs) / amt
                entry = float(rs[0].get("entry_price") or 0)
                pnl = sum(float(x.get("pnl") or 0) for x in rs)
                taker = any(x.get("event_type") == "fulfill_taker" for x in rs)
                t = min(int(x.get("created_at") or 0) for x in rs)
            except (ValueError, TypeError, ZeroDivisionError):
                continue
            if px <= 0 or t <= 0:
                continue
            out.append({"sym": rs[0]["symbol"], "side": rs[0]["side"], "amt": amt,
                        "px": px, "entry": entry, "pnl": pnl, "taker": taker, "t": t})
        out.sort(key=lambda e: e["t"])
        return out

    def get_fills(self, addr):
        """positions/history -> forensic_core fill schema, as clean ROUND-TRIPS.

        Aggregate partials -> one event per order_id (open-add / exit). Then walk events in
        TRUE chronological order tracking signed net position per symbol. We emit one clean
        round-trip (open fill + close fill) per CLOSE order_id, and stamp that trip's OPEN leg
        with `pos_open_t[sym]` — the time the symbol's position last crossed flat->nonzero.
        => realized/wr/payoff/geometry come from the close order_ids (validated to match the
           raw tape to <0.01%), AND hold time is the real entry->exit span (a continuously
           scaled swing keeps its original entry time until it fully flattens, instead of the
           naive-FIFO 0). settlement rows dropped (bogus px); taker flag preserved.

        open leg : px = avg entry on the close row, closedPnl 0, time = position entry time
        close leg: px = qty-weighted exit price,    closedPnl = summed pnl, time = exit time"""
        raw = self._history(addr)
        rows = [r for r in raw if r.get("cause") not in SKIP_CAUSES
                and r.get("symbol") and r.get("side")]
        opens = self._agg_by_order([r for r in rows if (r["side"]).startswith("open")])
        closes = self._agg_by_order([r for r in rows if (r["side"]).startswith("close")])

        # unified chronological event stream w/ signed deltas (long +, short -)
        evs = []
        for o in opens:
            sgn = 1 if o["side"].endswith("long") else -1
            evs.append((o["t"], "open", o, sgn * o["amt"]))
        for c in closes:
            # a close_long REDUCES a long (+pos) -> negative delta; close_short -> positive
            sgn = -1 if c["side"].endswith("long") else 1
            evs.append((c["t"], "close", c, sgn * c["amt"]))
        evs.sort(key=lambda e: (e[0], 0 if e[1] == "open" else 1))

        pos = {}            # sym -> signed net size
        pos_open_t = {}     # sym -> time position last went flat->nonzero
        out = []
        for t, kind, ev, delta in evs:
            sym = ev["sym"]
            prev = pos.get(sym, 0.0)
            new = prev + delta
            if abs(prev) < 1e-9 and abs(new) > 1e-9:
                pos_open_t[sym] = t           # opened from flat
            if kind == "close":
                is_long = ev["side"].endswith("long")
                entry = ev["entry"] if ev["entry"] > 0 else ev["px"]
                ot = pos_open_t.get(sym, t)   # original entry time of this position
                out.append({"coin": sym, "side": "B" if is_long else "A", "sz": ev["amt"],
                            "px": entry, "time": ot, "closedPnl": 0.0, "fee": 0.0,
                            "crossed": ev["taker"]})
                out.append({"coin": sym, "side": "A" if is_long else "B", "sz": ev["amt"],
                            "px": ev["px"], "time": t, "closedPnl": ev["pnl"], "fee": 0.0,
                            "crossed": ev["taker"]})
            pos[sym] = new if abs(new) > 1e-9 else 0.0
        out.sort(key=lambda f: (f["time"], 1 if f["closedPnl"] != 0 else 0))
        return out

    def liq_stats(self, addr):
        """Liquidation forensic — Pacifica's advantage. Counts forced exits DIRECTLY from
        `cause`, DEDUPED by order_id (a liquidation can span several partial rows).
        Returns {n_liq, n_close, liq_rate}. High liq count = 'lets-run' = REJECT even at high
        WR. n_close = distinct normal close order_ids (== round-trips get_fills produces)."""
        raw = self._history(addr)
        liq_oids = {r.get("order_id") for r in raw if r.get("cause") in LIQ_CAUSES}
        close_oids = {r.get("order_id") for r in raw
                      if (r.get("side") or "").startswith("close")
                      and r.get("cause") not in SKIP_CAUSES}
        n_liq, n_close = len(liq_oids), len(close_oids)
        denom = max(n_close + n_liq, 1)
        return {"n_liq": n_liq, "n_close": n_close, "liq_rate": round(n_liq / denom, 3)}

    def get_positions(self, addr):
        """Open positions as a clearinghouseState-shaped dict (open uPnL -> paper_drag)."""
        d = _get(f"{BASE}/positions?account={addr}").get("data", []) or []
        aps = []
        for p in d:
            try:
                sym = p.get("symbol")
                amt = float(p.get("amount") or 0)
                side = (p.get("side") or "").lower()
                upnl = float(p.get("unrealized_pnl") or p.get("pnl") or 0)
                entry = float(p.get("entry_price") or 0) or None
            except (ValueError, TypeError):
                continue
            if not sym or amt == 0:
                continue
            szi = amt if ("long" in side or "bid" in side or "buy" in side) else -amt
            aps.append({"position": {"coin": sym, "szi": szi,
                                     "leverage": {"value": 0}, "unrealizedPnl": upnl,
                                     "entryPx": entry}})
        return {"assetPositions": aps}

    def to_variational(self, coin):
        c = str(coin).strip().upper()
        c = _ALIAS.get(c, c)
        return c if c in _OMNI else None
