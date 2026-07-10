#!/usr/bin/env python3
"""
guard.py — THE single unified forensic guard every copy-scan must pass through.

This is COMPOSITION, not new forensics. It chains the pieces that already exist and
layers the STRICTER HANDOFF_WIDEN_ROSTER hard spec on top of the (looser) built-in
trust_forensic.gates():

  base.vet()                  -> trust core: forensic_core.metrics_from_fills ->
                                 trust_forensic.gates/warns/cscore + exclude-universe
                                 + net-losing reject + variational mapping
  STRICT HANDOFF thresholds   -> maxDD<=0.15, wr>=50, profit_factor>=1.3 (payoff proxy
                                 when pf absent), median-hold>=5min (no ultra-scalp/sub-min),
                                 taker_frac>=0.5, stale>14d
  adapter.count_liquidations  -> HANDOFF #1 filter: reject lets-run; if None (e.g. HL),
                                 CAP clip_mult at 1.0 (never size up without liq proof)
  rank_survivors.eligible()   -> friction/tier + taker + Variational-executable
  fix_omni_tags.norm()        -> Omni-universe validate (variational[] must be non-empty)
  clip_mult                   -> the scan_okx.clip_mult discipline rule (3/1.5/1/0.5/0)

TWO entry points:
  guard(adapter, addr, omni, now_ms=None, equity_mode=False)
      Full pipeline from a live venue adapter. Returns a copyable_db.jsonl record dict
      (incl clip_mult) OR {"verdict":"REJECT"/"INSUFFICIENT", "flags":[...]}.
      equity_mode=True turns the exclude-universe OFF and maps HL `xyz:NVDA`-style
      tickers to their Omni equity (for the equities-specialist seeds).

  guard_record(rec, omni)
      Apply the copyability + liquidation(if a liq field is present) + Omni-validate +
      clip_mult + STRICT-threshold layers to an ALREADY-HARVESTED survivor/seed dict that
      already carries metrics (wr/payoff/maxdd_ratio/median_hold_h/tier/realized/...).
      This is what a MERGE calls on every scan_*_survivors.jsonl / roster_additions_*.jsonl
      / seed_*.jsonl line. Returns the cleaned roster record or REJECT w/ reasons.

Gate math is DELEGATED — guard.py never re-derives a metric the existing modules already
produce. Where a metric is missing (e.g. Ostium rows carry no profit_factor), the rule is
documented inline and a degraded proxy is used, never silently fabricated.
"""
import sys, time, math

sys.path.insert(0, "/root/hl-bot/scripts")
sys.path.insert(0, "/root/hl-bot/venues")
sys.path.insert(0, "/root/hl-bot/research")
sys.path.insert(0, "/root/hl-bot")

import importlib.util

import base                                   # base.vet + (now) base.VenueAdapter.count_liquidations

# Omni-universe validate — REPLICATES fix_omni_tags.norm() (same universe file + same ALIAS map)
# WITHOUT importing that script: fix_omni_tags has module-level code that REWRITES
# copyable_db.jsonl on import. A guard must never mutate the roster as a side-effect, so we
# read the universe directly. If the universe file is missing we fall back to import (rare).
_OMNI_UNIV_FILE = "/opt/bafscaper/equities_copy/variational_assets.txt"
_OMNI_ALIAS = {"WTI": "CL", "BRENT": "CL", "NDX": "QQQ", "HG": "COPPER", "UNG": "NATGAS"}
try:
    with open(_OMNI_UNIV_FILE) as _f:
        _OMNI = set(t.strip().upper() for t in _f.read().split() if t.strip())
except FileNotFoundError:
    _OMNI = set()


def _omni_norm(sym):
    """trader-symbol -> Omni symbol or None. Identical rule to fix_omni_tags.norm()."""
    if not sym:
        return None
    s = str(sym).strip().upper()
    s = _OMNI_ALIAS.get(s, s)
    return s if s in _OMNI else None


def _load_by_path(name, path):
    """Import a module by absolute path to dodge the root-vs-venues rank_survivors shadow
    (a same-named rank_survivors.py at the repo root has no eligible())."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# friction/tier/taker/variational copyability filter — the venues/ copy, not the root shim
eligible = _load_by_path("_venues_rank_survivors",
                         "/root/hl-bot/venues/rank_survivors.py").eligible

# ── STRICT HANDOFF thresholds (the hard spec; lifted from scan_okx.py so we share one source) ──
WR_MIN          = 50          # wr >= 50%
PF_MIN          = 1.3         # profit_factor >= 1.3
MAXDD_CAP       = 0.15        # maxDD <= 0.15  (gates() only rejects > 0.40)
MIN_HOLD_MIN    = 5.0         # median hold >= ~5min -> rejects ultra-scalp(<5m) + sub-min
TAKER_MIN       = 0.5         # taker_frac >= 0.5
RECENCY_MAX_D   = 14          # stale if last trade > 14d ago
WR_THIRDS_DROP  = 25          # WR collapse: first-third minus last-third >= this -> reject
# liquidation-discipline rejects (HANDOFF #1 filter), mirrored from scan_okx
LIQ_RATE_REJECT = 0.20
LIQ_N_REJECT    = 5

# tiers that survive browser lag (HANDOFF #4): swing/intraday/scalp OK, the two below REJECTED
LAGGY_TIERS     = {"ultra-scalp", "sub-min"}

# HL `xyz:NVDA`-style builder-perp -> Omni equity, only consulted in equity_mode
EQUITY_DEMASK_PREFIXES = ("xyz:", "hyna:", "cash:", "km:", "flx:", "vntl:")


def _tier(mh_h):
    """Same tiering as scan_multi.tier() (kept local so guard has no scan_* import cycle)."""
    if mh_h is None:
        return "unknown"
    if mh_h >= 4:
        return "swing"
    if mh_h >= 0.5:
        return "intraday"
    if mh_h >= 0.083:
        return "scalp"
    if mh_h >= 0.0167:
        return "ultra-scalp"
    return "sub-min"


def _omni_validate(coins):
    """Run each coin through fix_omni_tags.norm() (ALIAS map + Omni-universe membership).
    Returns the de-duped list of Omni-executable symbols (possibly empty)."""
    out, seen = [], set()
    for c in coins or []:
        n = _omni_norm(c)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return sorted(out)


def _equity_demask(coin):
    """Strip a builder-perp namespace (xyz:NVDA -> NVDA) for equity_mode Omni mapping."""
    c = str(coin)
    if ":" in c:
        c = c.split(":", 1)[1]
    return c


def _clip_mult(wr, payoff, n_liq, liq_rate, maxdd_ratio, liq_known):
    """The scan_okx.clip_mult discipline rule, with the HANDOFF safety override:
    when liquidation data is UNKNOWN (liq_known=False, e.g. HL exposes no on-chain liq
    count) we CAP at 1.0 and never grant 1.5/3.0 — 'never size up without liq proof'."""
    if wr < WR_MIN or maxdd_ratio >= 0.12:
        return 0.0
    if liq_known:
        if liq_rate > LIQ_RATE_REJECT or n_liq >= LIQ_N_REJECT:
            return 0.0
        if n_liq == 0 and wr >= 70 and payoff >= 4:
            return 3.0
        if n_liq == 0:
            return 1.5
        if liq_rate <= 0.15 and wr >= 70:
            return 1.0
        return 0.5
    # liquidation discipline UNPROVEN -> hard cap at 1.0 (HANDOFF: don't size up on hope)
    if maxdd_ratio <= MAXDD_CAP:
        return 1.0
    return 0.5


def _strict_fails(m, liq, liq_known):
    """The STRICT HANDOFF threshold checks on top of base.vet's CLEAN/WATCH verdict.
    `m` is the metric dict (forensic_core keys OR a harvested record's same-named keys).
    Returns a list of human-readable fail reasons (empty => passes strict)."""
    fails = []

    def g(*keys, default=None):
        for k in keys:
            v = m.get(k)
            if v is not None:
                return v
        return default

    wr        = g("wr")
    payoff    = g("payoff")
    pf        = g("profit_factor")          # often absent on Ostium/HL roster rows
    maxdd     = g("maxdd_ratio")
    mh_h      = g("median_hold_h")
    taker     = g("taker_frac")
    recency   = g("recency_d")              # absent on most roster rows
    wr3       = g("wr_thirds")
    realized  = g("realized")

    if realized is not None and realized <= 0:
        fails.append("net-losing (realized $%s)" % realized)
    if wr is not None and wr < WR_MIN:
        fails.append("wr %d%% < %d" % (wr, WR_MIN))
    # profit_factor >= 1.3 — use payoff as a DOCUMENTED proxy when pf is absent (never fabricate
    # a fake pf number into the record; payoff<PF_MIN is a strong negative signal regardless).
    if pf is not None:
        if pf < PF_MIN:
            fails.append("profit_factor %.2f < %.1f" % (pf, PF_MIN))
    elif payoff is not None and payoff < PF_MIN:
        fails.append("payoff %.2f < %.1f (pf proxy; no profit_factor in record)" % (payoff, PF_MIN))
    if maxdd is not None and maxdd > MAXDD_CAP:
        fails.append("maxdd_ratio %.2f > %.2f" % (maxdd, MAXDD_CAP))
    if mh_h is not None:
        med_min = mh_h * 60.0
        tier = _tier(mh_h)
        if med_min < MIN_HOLD_MIN or tier in LAGGY_TIERS:
            fails.append("median_hold %.1fmin < %.0fmin (%s; browser-lag eats edge)"
                         % (med_min, MIN_HOLD_MIN, tier))
    # taker_frac: None => synthetic/unknown -> treated as taker (matches eligible()); only a
    # KNOWN value below the floor fails.
    if taker is not None and taker < TAKER_MIN:
        fails.append("taker_frac %.2f < %.1f (maker-heavy, uncopyable)" % (taker, TAKER_MIN))
    if recency is not None and recency > RECENCY_MAX_D:
        fails.append("stale (last trade %dd ago)" % int(recency))
    if isinstance(wr3, (list, tuple)) and len(wr3) == 3 and (wr3[0] - wr3[2]) >= WR_THIRDS_DROP:
        fails.append("WR-thirds collapse %s (first-last >= %d)" % (list(wr3), WR_THIRDS_DROP))
    # liquidation #1 filter (only when the venue actually exposes it)
    if liq_known and liq is not None:
        if liq.get("liq_rate", 0) > LIQ_RATE_REJECT or liq.get("n_liq", 0) >= LIQ_N_REJECT:
            fails.append("LIQUIDATIONS n=%d rate=%.3f (lets-run)"
                         % (liq.get("n_liq", 0), liq.get("liq_rate", 0)))
    return fails


def _finalize(addr, venue, base_verdict, cscore, m, var, top_coin, liq, liq_known):
    """Build the copyable_db record after a candidate passes every layer."""
    wr      = m.get("wr")
    payoff  = m.get("payoff") or 0
    maxdd   = m.get("maxdd_ratio") or 0
    mh_h    = m.get("median_hold_h")
    n_liq   = (liq or {}).get("n_liq", 0)
    liqrate = (liq or {}).get("liq_rate", 0)
    p75     = m.get("p75_loss_pct")
    if p75 is None:
        p75 = (m.get("trade_geometry") or {}).get("p75_loss_pct")
    sl = max(0.005, min(0.10, p75 if p75 else 0.04))
    cm = _clip_mult(wr or 0, payoff, n_liq, liqrate, maxdd, liq_known)
    rec = {
        "addr": addr, "venue": venue,
        "verdict": "CLEAN" if base_verdict == "CLEAN" else "WATCH",
        "cscore": cscore, "tier": _tier(mh_h),
        "variational": var, "top_coin": top_coin,
        "median_hold_h": mh_h, "maxdd_ratio": maxdd,
        "wr": wr, "n_closed": m.get("n_closed"),
        "payoff": payoff, "realized": m.get("realized"),
        "p75_loss_pct": round(p75, 4) if p75 else None,
        "sl_pct": round(sl, 4), "clip_mult": cm,
    }
    # carry liquidation evidence when we have it (so the roster records WHY clip_mult is what it is)
    if liq_known and liq is not None:
        rec["n_liq"] = liq.get("n_liq")
        rec["liq_rate"] = liq.get("liq_rate")
    if m.get("profit_factor") is not None:
        rec["profit_factor"] = m.get("profit_factor")
    return rec


# ───────────────────────────── entry point 1: live adapter ─────────────────────────────

def guard(adapter, addr, omni=None, now_ms=None, equity_mode=False):
    """Full unified guard from a live venue adapter. omni kept for signature symmetry with
    guard_record (the Omni universe is read from fix_omni_tags); pass None."""
    now_ms = now_ms or int(time.time() * 1000)

    # equity_mode: turn the exclude-universe OFF so xyz:NVDA-style equity perps survive vet,
    # then de-mask them for Omni mapping. Done by temporarily neutering base._excluded.
    saved_excluded = None
    if equity_mode:
        saved_excluded = base._excluded
        base._excluded = lambda coin: False
    try:
        r = base.vet(adapter, addr, now_ms=now_ms)
    finally:
        if saved_excluded is not None:
            base._excluded = saved_excluded

    v = r.get("verdict")
    if v not in ("CLEAN", "WATCH"):
        # INSUFFICIENT or REJECT from the trust core — propagate as-is.
        return {"addr": addr, "venue": adapter.name, "verdict": v if v in ("INSUFFICIENT",) else "REJECT",
                "flags": r.get("flags") or [v]}

    m = dict(r.get("metrics") or {})

    # liquidation hook (HANDOFF #1). None => venue exposes no proof (HL) -> liq_known=False.
    liq = None
    liq_known = False
    try:
        liq = adapter.count_liquidations(addr)
        liq_known = liq is not None
    except Exception:
        liq, liq_known = None, False

    # Omni-validate the coins. In equity_mode, de-mask builder-perp namespaces first.
    raw_coins = r.get("coins") or []
    if equity_mode:
        raw_coins = [_equity_demask(c) for c in raw_coins]
    var = _omni_validate(raw_coins)
    top_coin = r.get("top_coin")
    if equity_mode and top_coin:
        top_coin = _equity_demask(top_coin)

    # STRICT thresholds
    fails = _strict_fails(m, liq, liq_known)
    if not var:
        fails.append("no Omni-tradeable coin (nothing to copy)")

    if fails:
        return {"addr": addr, "venue": adapter.name, "verdict": "REJECT", "flags": fails}

    # friction/tier/taker/variational copyability (rank_survivors.eligible)
    elig_rec = {"tier": _tier(m.get("median_hold_h")), "payoff": m.get("payoff"),
                "top_coin": top_coin, "variational": var, "taker_frac": m.get("taker_frac")}
    ok, reasons = eligible(elig_rec)
    if not ok:
        return {"addr": addr, "venue": adapter.name, "verdict": "REJECT", "flags": reasons}

    return _finalize(addr, adapter.name, v, r.get("cscore"), m, var, top_coin, liq, liq_known)


# ─────────────────────── entry point 2: already-harvested record ───────────────────────

def guard_record(rec, omni=None):
    """Apply copyability + liquidation(if a liq field present) + Omni-validate + clip_mult +
    STRICT thresholds to an ALREADY-HARVESTED survivor/seed dict that carries its own metrics.
    Returns the cleaned roster record, or {"verdict":"REJECT", "flags":[...]} with reasons.

    The record is treated as the metric source directly (its keys are the forensic_core keys:
    wr/payoff/maxdd_ratio/median_hold_h/taker_frac/realized/n_closed/profit_factor/recency_d/
    wr_thirds/p75_loss_pct). No fills are refetched."""
    addr = (rec.get("addr") or "").lower() or rec.get("addr")
    venue = rec.get("venue", "unknown")
    base_verdict = rec.get("verdict") or "CLEAN"
    if base_verdict not in ("CLEAN", "WATCH"):
        return {"addr": addr, "venue": venue, "verdict": "REJECT",
                "flags": ["base verdict %s (not CLEAN/WATCH)" % base_verdict]}

    # liquidation info: present ONLY if the harvested record carries it (okx-style n_liq/liq_rate)
    liq = None
    liq_known = "n_liq" in rec and rec.get("n_liq") is not None
    if liq_known:
        liq = {"n_liq": rec.get("n_liq", 0), "liq_rate": rec.get("liq_rate", 0)}

    # Omni-validate: re-run the record's variational list (or coins) through norm().
    raw = rec.get("variational") or rec.get("coins") or []
    var = _omni_validate(raw)
    top_coin = rec.get("top_coin")
    if top_coin:
        tcn = _omni_norm(top_coin)
        if tcn:
            top_coin = tcn

    fails = _strict_fails(rec, liq, liq_known)
    if not var:
        fails.append("no Omni-tradeable coin after norm() (nothing to copy)")

    if fails:
        return {"addr": addr, "venue": venue, "verdict": "REJECT", "flags": fails,
                "_orig": {"wr": rec.get("wr"), "maxdd_ratio": rec.get("maxdd_ratio"),
                          "median_hold_h": rec.get("median_hold_h"), "tier": rec.get("tier")}}

    elig_rec = {"tier": _tier(rec.get("median_hold_h")) if rec.get("median_hold_h") is not None
                else rec.get("tier"),
                "payoff": rec.get("payoff"), "top_coin": top_coin,
                "variational": var, "taker_frac": rec.get("taker_frac")}
    ok, reasons = eligible(elig_rec)
    if not ok:
        return {"addr": addr, "venue": venue, "verdict": "REJECT", "flags": reasons}

    return _finalize(addr, venue, base_verdict, rec.get("cscore"), rec, var, top_coin, liq, liq_known)


if __name__ == "__main__":
    # smoke: re-validate the live roster through guard_record and print PASS/FAIL.
    import json, glob
    rp = "/root/hl-bot/research/copyable_db.jsonl"
    npass = nfail = 0
    for line in open(rp):
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        out = guard_record(rec)
        if out.get("verdict") == "REJECT":
            nfail += 1
            print("FAIL %s %-9s %s" % (rec["addr"][:12], rec.get("venue"), "; ".join(out["flags"])))
        else:
            npass += 1
            print("PASS %s %-9s clip=%s tier=%s" % (rec["addr"][:12], rec.get("venue"),
                                                    out["clip_mult"], out["tier"]))
    print("\n%d PASS / %d FAIL of %d" % (npass, nfail, npass + nfail))
