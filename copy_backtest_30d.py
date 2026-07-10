#!/usr/bin/env python3
"""
COPY-LAG BACKTEST (30d) — "would WE actually make money copying these 39, entering LATE
through a browser, with OUR stop?"  Extends scripts/lag_backtest.py to:
  * multi-venue (hl + ostium adapters; pacifica supported but none in roster)
  * multi-lag sweep {30,60,120}s  (headline 60s)
  * OUR bracket: SL fixed at the LAGGED entry (never-widen), TP if roster has one
  * taker round-trip fee (~0.09%) deducted per trade
  * lag-induced STOP-OUT tracking: % of trades where OUR stop hit BEFORE the trader exited
Per trade we model the live sleeve EXACTLY: detect his fresh OPEN `LAG`s late, enter at the
market price THEN; detect his CLOSE `LAG`s late, exit at the market price THEN — UNLESS our
fixed SL is touched first along the path, in which case we exit at the stop. One entry per
episode (mirror direction, not his adds).

PRICE ORACLE (scale-consistency is the whole game — a lagged exit/entry ratio must use ONE
price scale):
  HL coins     -> HL candleSnapshot 1m (exact lag) + 15m fallback (true prices, exact).
  OSTIUM coins -> the trader's OWN fill-price series, piecewise-linear interpolated per coin.
                  Ostium subgraph prices are on an internal/notional scale (XAG~66, MSTR~116,
                  but BTC~63k) that will NOT reconcile to Pyth/HL — so mixing oracles would
                  corrupt the %-move. Using his own fills keeps the ratio scale-internal and
                  honest. These trades are FLAGGED price_src="fill-interp" (approximate): the
                  lagged price is the linear interpolation between his bracketing fills, and
                  intra-trade SL touch is approximated on the same path.
Returns are UNLEVERED price-move % (leverage scales both legs identically); equal-weighted
per trade; capture = our_cum / his_cum.  READ-ONLY, public/on-chain only.

Usage: python copy_backtest_30d.py   (runs the whole roster; writes the two outputs)
"""
import sys, os, time, json, datetime as dt
from collections import defaultdict
sys.path.insert(0, "/root/hl-bot")
sys.path.insert(0, "/root/hl-bot/src")
sys.path.insert(0, "/root/hl-bot/venues")
import requests

DAYS   = int(os.getenv("BT_DAYS", "30"))
LAGS   = [30, 60, 120]
HEADLINE_LAG = 60
FEE_RT = 0.0009          # ~0.09% taker round-trip (open+close)
ROSTER = "/root/hl-bot/research/copyable_db.jsonl"
OUT_JSONL = "/root/hl-bot/research/copy_backtest_30d.jsonl"
OUT_MD    = "/root/hl-bot/research/copy_backtest_30d.md"

HL_API = "https://api.hyperliquid.xyz/info"
_last = [0.0]


def hlpost(t, **k):
    for _ in range(6):
        try:
            d = time.time() - _last[0]
            if d < 0.35:
                time.sleep(0.35 - d)
            _last[0] = time.time()
            j = requests.post(HL_API, json={"type": t, **k}, timeout=30).json()
            if j is not None and not (isinstance(j, dict) and j.get("error")):
                return j
        except Exception:
            time.sleep(1.0)
    return None


# ---------------------------------------------------------------- round-trips
def episodes(fl, cutoff_ms):
    """Reconstruct CLOSED episodes (one entry per episode, mirror-direction). Same net-position
    crossing logic as scripts/lag_backtest.py. Keep those CLOSED within the window. We also
    carry px_open/px_close for the his-raw leg AND the full per-coin fill series for the oracle.
    Returns episodes plus, per coin, the sorted (t, px) fill points (for ostium interp)."""
    run = defaultdict(float); first_px = defaultdict(float); first_t = defaultdict(float)
    EPS = 1e-9; eps = []
    pts = defaultdict(list)                       # coin -> [(t_ms, px)] every fill (for interp)
    for f in fl:
        c = f["coin"]
        try:
            sz = float(f["sz"]); px = float(f["px"])
        except (ValueError, TypeError):
            continue
        if px <= 0:
            continue
        d = sz if f.get("side") == "B" else -sz
        t = int(f["time"])
        pts[c].append((t, px))
        prev = run[c]; new = round(prev + d, 8)
        if abs(prev) < EPS and abs(new) >= EPS:
            first_px[c] = px; first_t[c] = t
        if abs(prev) >= EPS and (abs(new) < EPS or (prev > 0) != (new > 0)):
            if t >= cutoff_ms:
                eps.append(dict(coin=c, dir=1 if prev > 0 else -1,
                                t_open=first_t[c], px_open=first_px[c],
                                t_close=t, px_close=px))
            if (prev > 0) != (new > 0) and abs(new) >= EPS:
                first_px[c] = px; first_t[c] = t
        run[c] = new
    for c in pts:
        pts[c].sort()
    return eps, pts


# ---------------------------------------------------------------- HL price oracle (exact)
def hl_candle_index(coin, start_ms, end_ms):
    idx1 = {}; idx15 = {}
    cur = start_ms
    while cur < end_ms:
        j = hlpost("candleSnapshot", req={"coin": coin, "interval": "15m",
                                          "startTime": cur, "endTime": end_ms})
        if not isinstance(j, list) or not j:
            break
        for cd in j:
            idx15[cd["t"] // 900000] = float(cd["c"])
        if len(j) < 2:
            break
        cur = max(cd["t"] for cd in j) + 900000
    j = hlpost("candleSnapshot", req={"coin": coin, "interval": "1m",
                                      "startTime": max(start_ms, end_ms - 3 * 86400 * 1000),
                                      "endTime": end_ms})
    if isinstance(j, list):
        for cd in j:
            idx1[cd["t"] // 60000] = float(cd["o"])
    return idx1, idx15


def hl_price_at(idxs, t_ms):
    idx1, idx15 = idxs
    m = t_ms // 60000
    for off in range(0, 6):
        if m + off in idx1:
            return idx1[m + off], "1m"
    b = t_ms // 900000
    for off in range(0, 3):
        if b + off in idx15:
            return idx15[b + off], "15m"
    for off in range(1, 3):
        if b - off in idx15:
            return idx15[b - off], "15m"
    return None, None


# ----------------------------------------------------- ostium oracle (fill interpolation)
def interp_price(points, t_ms, max_gap_ms=6 * 3600 * 1000):
    """Piecewise-linear price at t from the trader's own (sorted) fill points for that coin.
    Returns (px, src) where src='fill-interp' (between two fills), 'fill-exact' (on a fill),
    'fill-extrap' (just past the last fill, held flat within a small window), or (None,None)
    if no fill is within max_gap of t. Approximate by construction -> caller flags it."""
    if not points:
        return None, None
    # binary search bracketing
    lo, hi = 0, len(points) - 1
    if t_ms <= points[0][0]:
        # before first fill: only use if within gap (hold first px)
        if points[0][0] - t_ms <= max_gap_ms:
            return points[0][1], "fill-extrap"
        return None, None
    if t_ms >= points[-1][0]:
        if t_ms - points[-1][0] <= max_gap_ms:
            return points[-1][1], "fill-extrap"
        return None, None
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if points[mid][0] <= t_ms:
            lo = mid
        else:
            hi = mid
    t0, p0 = points[lo]; t1, p1 = points[hi]
    if t_ms == t0:
        return p0, "fill-exact"
    if t1 - t0 > max_gap_ms:
        # gap too wide to trust interpolation -> snap to nearest within half-gap, else fail
        if t_ms - t0 <= max_gap_ms:
            return p0, "fill-extrap"
        if t1 - t_ms <= max_gap_ms:
            return p1, "fill-extrap"
        return None, None
    frac = (t_ms - t0) / (t1 - t0)
    return p0 + (p1 - p0) * frac, "fill-interp"


# ----------------------------------------------------- intra-trade SL touch (path walk)
def stop_touched_hl(idxs, dir_, entry_px, sl_px, t0_ms, t1_ms):
    """Walk 1m/15m candles between lagged-entry and lagged-exit; return the timestamp the
    adverse SL is first touched, else None. dir_ +1 long (stop below), -1 short (stop above)."""
    idx1, idx15 = idxs
    # 1m granularity where available, else 15m
    m0 = t0_ms // 60000; m1 = t1_ms // 60000
    if (m1 - m0) <= 6000:                          # bounded scan on 1m
        for m in range(m0, m1 + 1):
            if m in idx1:
                px = idx1[m]
                if (dir_ > 0 and px <= sl_px) or (dir_ < 0 and px >= sl_px):
                    return m * 60000
    b0 = t0_ms // 900000; b1 = t1_ms // 900000
    for b in range(b0, b1 + 1):
        if b in idx15:
            px = idx15[b]
            if (dir_ > 0 and px <= sl_px) or (dir_ < 0 and px >= sl_px):
                return b * 900000
    return None


def stop_touched_fill(points, dir_, sl_px, t0_ms, t1_ms):
    """Same idea on the trader's own fill points (ostium). Approximate: we can only see the
    stop if one of HIS fills between our entry and his exit pierced the level."""
    for t, px in points:
        if t <= t0_ms or t >= t1_ms:
            continue
        if (dir_ > 0 and px <= sl_px) or (dir_ < 0 and px >= sl_px):
            return t
    return None


# ---------------------------------------------------------------- one trader
def backtest_trader(rec, get_fills):
    addr = rec["addr"]; venue = rec["venue"]; sl_pct = float(rec.get("sl_pct") or 0.04)
    tp_pct = rec.get("tp_pct")
    tp_pct = float(tp_pct) if tp_pct else None
    is_hl = (venue == "hl")
    fl = get_fills(addr)
    if not fl:
        return {"addr": addr, "venue": venue, "tier": rec.get("tier"),
                "error": "no fills", "n_trades_30d": 0}
    fl = sorted(fl, key=lambda f: int(f["time"]))
    cutoff = int((time.time() - DAYS * 86400) * 1000)
    eps, pts = episodes(fl, cutoff)
    if not eps:
        return {"addr": addr, "venue": venue, "tier": rec.get("tier"),
                "error": "no episodes in window", "n_trades_30d": 0}

    coins = sorted({e["coin"] for e in eps})
    span_lo = min(e["t_open"] for e in eps) - 120000
    span_hi = max(e["t_close"] for e in eps) + 360000
    hl_idx = {}
    if is_hl:
        for c in coins:
            hl_idx[c] = hl_candle_index(c, span_lo, span_hi)

    def price_at(coin, t_ms):
        if is_hl:
            return hl_price_at(hl_idx[coin], t_ms)
        return interp_price(pts[coin], t_ms)

    # trader RAW realized over the SAME episodes (directional %)
    raw_cum = 0.0; raw_w = 0; raw_n = 0
    for e in eps:
        if e["px_open"] <= 0:
            continue
        his = e["dir"] * (e["px_close"] - e["px_open"]) / e["px_open"] * 100
        raw_cum += his; raw_w += his > 0; raw_n += 1

    out = {"addr": addr, "venue": venue, "tier": rec.get("tier"),
           "median_hold_h": rec.get("median_hold_h"), "sl_pct": sl_pct, "tp_pct": tp_pct,
           "variational": rec.get("variational"), "n_trades_30d": len(eps),
           "trader_raw_realized_pct": round(raw_cum, 2),
           "trader_raw_wr": round(raw_w / raw_n * 100) if raw_n else None,
           "per_lag": {}}

    approx_src = 0; total_src = 0
    for LAG in LAGS:
        our_cum = 0.0; our_w = 0; n = 0; missing = 0
        stop_outs = 0; tp_hits = 0; rets = []
        for e in eps:
            oe, r1 = price_at(e["coin"], e["t_open"] + LAG * 1000)
            xe, r2 = price_at(e["coin"], e["t_close"] + LAG * 1000)
            if not oe or not xe or oe <= 0:
                missing += 1
                continue
            d = e["dir"]
            # OUR fixed bracket off the LAGGED entry (never-widen)
            sl_px = oe * (1 - sl_pct) if d > 0 else oe * (1 + sl_pct)
            tp_px = None
            if tp_pct:
                tp_px = oe * (1 + tp_pct) if d > 0 else oe * (1 - tp_pct)
            t0 = e["t_open"] + LAG * 1000
            t1 = e["t_close"] + LAG * 1000
            # did our stop touch before the lagged trader-exit?
            if is_hl:
                hit = stop_touched_hl(hl_idx[e["coin"]], d, oe, sl_px, t0, t1)
            else:
                hit = stop_touched_fill(pts[e["coin"]], d, sl_px, t0, t1)
            exit_px = xe; exit_kind = "lagged"
            if hit is not None:
                exit_px = sl_px; exit_kind = "stop"; stop_outs += 1
            elif tp_px is not None:
                # TP only fires if the lagged-exit price is beyond TP (conservative; no path peek)
                if (d > 0 and xe >= tp_px) or (d < 0 and xe <= tp_px):
                    exit_px = tp_px; exit_kind = "tp"; tp_hits += 1
            our = d * (exit_px - oe) / oe * 100 - FEE_RT * 100   # minus round-trip fee
            our_cum += our; our_w += our > 0; n += 1; rets.append(our)
            for r in (r1, r2):
                total_src += 1
                if r and r != "1m" and r != "15m":   # ostium fill-based = approximate
                    approx_src += 1
                elif r == "15m":
                    approx_src += 1                   # 15m fallback also coarse
        if n == 0:
            out["per_lag"][LAG] = {"n": 0}
            continue
        # max drawdown on the equal-weight cumulative curve
        cum = peak = mdd = 0.0
        for r in rets:
            cum += r; peak = max(peak, cum); mdd = min(mdd, cum - peak)
        # capture vs trader raw on the SAME trades. Only meaningful when the trader was
        # net-POSITIVE over the window (ratio to a negative/zero base is nonsense) -> None.
        cap = round(our_cum / raw_cum, 3) if raw_cum > 0 else None
        out["per_lag"][LAG] = {
            "n": n, "missing": missing,
            "our_realized_pct": round(our_cum, 2),
            "capture": cap,
            "wr": round(our_w / n * 100),
            "maxdd_pct": round(mdd, 2),
            "stop_out_rate": round(stop_outs / n, 3),
            "stop_outs": stop_outs, "tp_hits": tp_hits,
            "avg_per_trade": round(our_cum / n, 3),
        }
    out["approx_price_frac"] = round(approx_src / total_src, 2) if total_src else None
    out["price_src"] = "hl-candle" if is_hl else "fill-interp(approx)"
    return out


def verdict(o):
    """KEEP if 60s lagged realized positive AND capture>=0.5 AND not dominated by stop-outs."""
    pl = o.get("per_lag", {}).get(HEADLINE_LAG) or o.get("per_lag", {}).get(60)
    if not pl or pl.get("n", 0) < 5:
        return "DROP", f"thin ({pl.get('n',0) if pl else 0} trades in 30d window)"
    real = pl["our_realized_pct"]; cap = pl["capture"]; so = pl["stop_out_rate"]
    raw = o.get("trader_raw_realized_pct", 0)
    if raw is not None and raw <= 0:
        return "DROP", f"trader net-negative over window ({raw:+.0f}%) — no edge to copy"
    if real <= 0:
        return "DROP", "negative lagged-60s realized"
    if cap is None:
        return "DROP", "no positive base to capture"
    if cap < 0.5:
        return "DROP", f"capture {cap:.2f}<0.5 (lag eats it)"
    if so > 0.40:
        return "DROP", f"stop-out rate {so:.0%} (lag-induced stops dominate)"
    tag = "KEEP"
    if cap >= 0.8 and so <= 0.20:
        tag = "KEEP*"          # strong
    return tag, f"real {real:+.0f}% cap {cap:.2f} SO {so:.0%}"


def main():
    from hl import HLAdapter
    from ostium import OstiumAdapter
    try:
        from pacifica import PacificaAdapter
        pac = PacificaAdapter()
    except Exception:
        pac = None
    hl = HLAdapter(); ost = OstiumAdapter()
    adapters = {"hl": hl.get_fills, "ostium": ost.get_fills}
    if pac:
        adapters["pacifica"] = pac.get_fills

    roster = [json.loads(l) for l in open(ROSTER)]
    print(f"backtesting {len(roster)} traders, lags {LAGS}, {DAYS}d window\n", flush=True)
    results = []
    for i, rec in enumerate(roster, 1):
        v = rec["venue"]
        gf = adapters.get(v)
        print(f"[{i}/{len(roster)}] {v:7} {rec['addr'][:12]} tier={rec.get('tier')} ...",
              end="", flush=True)
        if not gf:
            print(" no adapter");
            results.append({"addr": rec["addr"], "venue": v, "error": "no adapter"})
            continue
        try:
            r = backtest_trader(rec, gf)
            vd, why = verdict(r)
            r["verdict"] = vd; r["verdict_why"] = why
            pl = r.get("per_lag", {}).get(60, {})
            print(f" n={r.get('n_trades_30d')} cap60={pl.get('capture')} "
                  f"real60={pl.get('our_realized_pct')} SO={pl.get('stop_out_rate')} -> {vd}")
            results.append(r)
        except Exception as ex:
            import traceback; traceback.print_exc()
            print(f" ERROR {ex}")
            results.append({"addr": rec["addr"], "venue": v, "error": str(ex)})
        time.sleep(0.2)

    with open(OUT_JSONL, "w") as f:
        for r in results:
            f.write(json.dumps(r) + "\n")
    write_md(results)
    print(f"\nwrote {OUT_JSONL} and {OUT_MD}")


def write_md(results):
    ok = [r for r in results if r.get("per_lag") and r["per_lag"].get(60, {}).get("n", 0) >= 1]
    def pl(r, lag, k, d="-"):
        v = r.get("per_lag", {}).get(lag, {}).get(k, d)
        return "n/a" if v is None else v
    # rank: KEEP first, then by 60s capture*realized signal
    def rankkey(r):
        p = r["per_lag"].get(60, {})
        keep = 0 if str(r.get("verdict","")).startswith("KEEP") else 1
        return (keep, -(p.get("our_realized_pct", -999)))
    ok.sort(key=rankkey)
    L = []
    L.append("# Copy-Lag Backtest — 30d, realistic browser-exec copy")
    L.append("")
    L.append(f"_Generated {dt.datetime.now(dt.UTC):%Y-%m-%d %H:%M UTC}. "
             f"{len(results)} roster traders, lags 30/60/120s (headline 60s), "
             f"taker RT fee {FEE_RT*100:.2f}%, OUR fixed SL from roster (never-widen)._")
    L.append("")
    L.append("**Method** — per trade: detect his OPEN `LAG`s late, enter at market THEN; "
             "exit at the FIRST of {his close +LAG at that price, OUR stop touched along the "
             "path}. One entry per episode (mirror direction, not his adds). Returns are "
             "unlevered directional price-move %, equal-weighted, capture = ours/his on the "
             "same trades.")
    L.append("")
    L.append("**Price oracle** — HL traders: `candleSnapshot` 1m (exact lag) + 15m fallback "
             "(real prices). Ostium traders: the trader's OWN fill series, linearly "
             "interpolated (Ostium subgraph prices are on an internal scale that won't "
             "reconcile to Pyth/HL — using his own fills keeps the %-move scale-consistent). "
             "**Ostium rows are therefore APPROXIMATE** (`price_src=fill-interp`): the lagged "
             "price and the intra-trade stop-touch are interpolated/observed only at his fill "
             "points, so Ostium stop-out rates are a LOWER bound (we only see a stop if one of "
             "his own fills pierced it).")
    L.append("")
    L.append("## Ranked table")
    L.append("")
    L.append("| # | addr | venue | tier | n | cap@30s | cap@60s | cap@120s | WR60 | maxDD60 | stopout60 | verdict | note |")
    L.append("|---|------|-------|------|---|---------|---------|----------|------|---------|-----------|---------|------|")
    for i, r in enumerate(ok, 1):
        L.append(f"| {i} | `{r['addr'][:10]}` | {r['venue']} | {r.get('tier','-')} | "
                 f"{r.get('n_trades_30d','-')} | {pl(r,30,'capture')} | "
                 f"**{pl(r,60,'capture')}** | {pl(r,120,'capture')} | {pl(r,60,'wr')}% | "
                 f"{pl(r,60,'maxdd_pct')}% | {pl(r,60,'stop_out_rate')} | "
                 f"{r.get('verdict','-')} | {r.get('verdict_why','')} |")
    errs = [r for r in results if not r.get("per_lag")]
    if errs:
        L.append("")
        L.append("### No-data / skipped")
        for r in errs:
            L.append(f"- `{r['addr'][:12]}` {r.get('venue')} — {r.get('error','no per-lag')}")
    # shortlist
    keep = [r for r in ok if str(r.get("verdict","")).startswith("KEEP")]
    L.append("")
    L.append("## REALISTIC BEST shortlist (KEEP — what we'd actually copy)")
    L.append("")
    if keep:
        L.append("| addr | venue | tier | n | real@60s | cap@60s | stopout60 | hold_h |")
        L.append("|------|-------|------|---|----------|---------|-----------|--------|")
        for r in keep:
            L.append(f"| `{r['addr'][:10]}` | {r['venue']} | {r.get('tier')} | "
                     f"{r.get('n_trades_30d')} | {pl(r,60,'our_realized_pct')}% | "
                     f"{pl(r,60,'capture')} | {pl(r,60,'stop_out_rate')} | "
                     f"{r.get('median_hold_h')} |")
    else:
        L.append("_No trader cleared KEEP at 60s lag._")
    # decay / exclusions
    drop = [r for r in ok if not str(r.get("verdict","")).startswith("KEEP")]
    L.append("")
    L.append("## DECAY-under-lag (re-arm EXCLUSIONS — copyable on paper, not for us)")
    L.append("")
    if drop:
        L.append("| addr | venue | tier | n | real@60s | cap@60s | stopout60 | why dropped |")
        L.append("|------|-------|------|---|----------|---------|-----------|-------------|")
        for r in drop:
            L.append(f"| `{r['addr'][:10]}` | {r['venue']} | {r.get('tier')} | "
                     f"{r.get('n_trades_30d')} | {pl(r,60,'our_realized_pct')}% | "
                     f"{pl(r,60,'capture')} | {pl(r,60,'stop_out_rate')} | "
                     f"{r.get('verdict_why','')} |")
    L.append("")
    L.append("## Lag-decay finding (capture by tier, 30->60->120s)")
    L.append("")
    by_tier = defaultdict(lambda: defaultdict(list))
    for r in ok:
        for lag in LAGS:
            c = r["per_lag"].get(lag, {}).get("capture")
            if c is not None:
                by_tier[r.get("tier", "?")][lag].append(c)
    L.append("| tier | n_traders | median cap@30s | median cap@60s | median cap@120s | median stopout60 |")
    L.append("|------|-----------|----------------|----------------|-----------------|------------------|")
    import statistics as stx
    for tier in ("swing", "intraday", "scalp"):
        d = by_tier.get(tier)
        if not d:
            continue
        nt = len(d[60])
        so = [r["per_lag"][60]["stop_out_rate"] for r in ok
              if r.get("tier") == tier and r["per_lag"].get(60, {}).get("stop_out_rate") is not None]
        L.append(f"| {tier} | {nt} | "
                 f"{round(stx.median(d[30]),2) if d[30] else '-'} | "
                 f"{round(stx.median(d[60]),2) if d[60] else '-'} | "
                 f"{round(stx.median(d[120]),2) if d[120] else '-'} | "
                 f"{round(stx.median(so),2) if so else '-'} |")
    with open(OUT_MD, "w") as f:
        f.write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
