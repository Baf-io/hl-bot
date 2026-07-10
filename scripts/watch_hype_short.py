#!/usr/bin/env python3
"""
HYPE SHORT WATCHDOG — instant, state-based ntfy on short-side pressure in HYPE.
Read-only, no trading. Evaluates BOTH the tracked roster AND market-wide aggregate flow.

Every HYPE_SHORT_POLL_S the current state is re-evaluated (no rolling event window — fires the
moment a threshold is crossed, then latches so it won't spam):

  ROSTER LAYER (our list)
  1. BIG SINGLE SHORT — any roster trader holds a HYPE short ≥ HYPE_SHORT_NOTIONAL_USD notional.
     Per-address latch; re-arms when that trader drops below the threshold or flips long/flat.
  2. COHORT NET-SHORT — ≥ HYPE_COHORT_THRESHOLD distinct roster sources net-short at once.
     Latched; re-arms when the count falls back under the threshold.

  MARKET LAYER (whole book, not just our candidates)
  3. SHORT-PRESSURE — aggregate OI rising ≥ MKT_OI_DELTA_PCT while price falls ≥ MKT_PRICE_DELTA_PCT
     over a MKT_WINDOW_MIN window = the broad market is adding shorts (new bearish positioning).
  4. SHORT-SQUEEZE — OI falling while price rises = shorts covering (the inverse; warns the fade is
     getting run over). Both latch per-regime and re-arm on regime change.

Every alert body carries the market backdrop (price / OI / funding / day-volume) plus, for roster
alerts, entry/notional/uPnL so you can tell working shorts from bleeding ones.
Roster read live from config/traders.json each poll.
"""
import os, json, time, requests
from collections import deque
from dotenv import load_dotenv
load_dotenv("/root/hl-bot/.env")

API   = "https://api.hyperliquid.xyz/info"
TOPIC = os.getenv("NTFY_TOPIC", "")
POLL  = int(os.getenv("HYPE_SHORT_POLL_S", "60"))
BIG_USD     = float(os.getenv("HYPE_SHORT_NOTIONAL_USD", "150000"))
COHORT_N    = int(os.getenv("HYPE_COHORT_THRESHOLD", "3"))
MKT_WIN_MIN = float(os.getenv("MKT_WINDOW_MIN", "30"))        # rolling window for OI/price delta
MKT_OI_PCT  = float(os.getenv("MKT_OI_DELTA_PCT", "3.0"))     # min |OI change %| to call build/unwind
MKT_PX_PCT  = float(os.getenv("MKT_PRICE_DELTA_PCT", "0.6"))  # min |price change %| to call direction
ROSTER      = "/root/hl-bot/config/traders.json"
STATE       = "/root/hl-bot/data/hype_short_state.json"
COIN        = "HYPE"

def post(t, **k):
    try: return requests.post(API, json={"type": t, **k}, timeout=15).json()
    except Exception as e: print(f"  api fail {t}: {e}", flush=True); return None

def push(title, msg, tags="chart_with_downwards_trend", prio="high"):
    if not TOPIC:
        print(f"  [no NTFY] {title}: {msg}", flush=True); return
    try:
        ascii_title = title.encode("ascii", "ignore").decode("ascii").strip() or "Alert"
        requests.post(f"https://ntfy.sh/{TOPIC}", data=msg.encode(),
                      headers={"Title": ascii_title, "Priority": prio, "Tags": tags}, timeout=10)
        print(f"  PUSHED: {ascii_title}", flush=True)
    except Exception as e:
        print(f"  push fail: {e}", flush=True)

def market_ctx():
    """Whole-book HYPE context: mark, OI(coins), OI notional, funding/8h-ish, day notional vol."""
    r = post("metaAndAssetCtxs")
    if not r: return None
    meta, ctxs = r
    for i, a in enumerate(meta["universe"]):
        if a["name"] == COIN:
            c = ctxs[i]
            mark = float(c["markPx"])
            oi   = float(c["openInterest"])
            return {"mark": mark, "oi": oi, "oi_usd": oi * mark,
                    "funding_hr": float(c["funding"]),
                    "day_vol": float(c["dayNtlVlm"]),
                    "premium": float(c.get("premium", 0) or 0)}
    return None

def hype_pos(addr):
    ch = post("clearinghouseState", user=addr)
    if not ch: return None
    for p in ch.get("assetPositions", []):
        pp = p["position"]
        if pp.get("coin") != COIN: continue
        sz = float(pp.get("szi", 0))
        if abs(sz) < 1e-9: return None
        return {"szi": sz, "entry": float(pp.get("entryPx", 0) or 0),
                "upnl": float(pp.get("unrealizedPnl", 0) or 0)}
    return None

def load_state():
    try: return json.load(open(STATE))
    except Exception: return {}

def save_state(s): json.dump(s, open(STATE, "w"))

def fmt_k(x):  return f"${x/1000:,.0f}k"
def fmt_m(x):  return f"${x/1e6:,.1f}M"

def backdrop(m):
    return (f"HYPE ${m['mark']:.2f} | OI {fmt_m(m['oi_usd'])} | "
            f"funding {m['funding_hr']*100:+.4f}%/hr | dayVol {fmt_m(m['day_vol'])}")

def main():
    print(f"[hype-short] start | big>={fmt_k(BIG_USD)} | cohort>={COHORT_N} | "
          f"mkt: OI{MKT_OI_PCT:+.0f}%/px{MKT_PX_PCT:.1f}% over {MKT_WIN_MIN:.0f}m | "
          f"poll {POLL}s | topic={TOPIC or 'unset'}", flush=True)
    st = load_state()
    st.setdefault("single", {})
    st.setdefault("cohort", False)
    st.setdefault("mkt_regime", None)
    hist = deque(st.get("mkt_hist", []), maxlen=2000)   # [t, oi, px]

    while True:
        try:
            m = market_ctx()
            if not m:
                time.sleep(POLL); continue
            now = time.time()
            mark = m["mark"]
            roster = json.load(open(ROSTER))

            # ---- roster scan ----
            shorts, longs = [], []
            for t in roster:
                pos = hype_pos(t["address"]); time.sleep(0.12)
                if not pos: continue
                rec = (t.get("label", t["address"][:8]), t["address"][:10], pos, abs(pos["szi"]) * mark)
                (shorts if pos["szi"] < 0 else longs).append(rec)
            short_notl = sum(r[3] for r in shorts)
            long_notl  = sum(r[3] for r in longs)

            # ---- market OI/price regime ----
            hist.append([now, m["oi"], mark])
            cutoff = now - MKT_WIN_MIN * 60
            while len(hist) > 1 and hist[0][0] < cutoff:
                hist.popleft()
            regime = None; oi_d = px_d = 0.0; span_min = 0.0
            if len(hist) >= 2:
                t0, oi0, px0 = hist[0]
                span_min = (now - t0) / 60.0
                if span_min >= MKT_WIN_MIN * 0.6 and oi0 > 0 and px0 > 0:
                    oi_d = 100 * (m["oi"] - oi0) / oi0
                    px_d = 100 * (mark - px0) / px0
                    if oi_d >= MKT_OI_PCT and px_d <= -MKT_PX_PCT:
                        regime = "SHORT-PRESSURE"   # OI building as price drops = new shorts
                    elif oi_d <= -MKT_OI_PCT and px_d >= MKT_PX_PCT:
                        regime = "SHORT-SQUEEZE"     # OI shrinking as price pops = shorts covering

            bd = backdrop(m)
            print(f"  {bd} | roster {len(shorts)}S/{len(longs)}L "
                  f"({fmt_k(short_notl)} vs {fmt_k(long_notl)}) | "
                  f"mkt {span_min:.0f}m dOI {oi_d:+.1f}% dPx {px_d:+.1f}% regime={regime}", flush=True)

            # ---- 1: big single short ----
            big_now = set()
            for label, key, pos, notl in shorts:
                if notl < BIG_USD: continue
                big_now.add(key)
                if st["single"].get(key): continue
                tag = "working" if pos["upnl"] >= 0 else f"underwater ({fmt_k(pos['upnl'])})"
                push(f"Big HYPE short: {label}",
                     f"{label}\n{abs(pos['szi']):,.0f} HYPE  {fmt_k(notl)}  entry ${pos['entry']:.2f}\n"
                     f"uPnL ${pos['upnl']:,.0f} [{tag}]\nRoster {len(shorts)}S/{len(longs)}L\n{bd}",
                     "red_circle")
                st["single"][key] = True
            for key in list(st["single"]):
                if key not in big_now:
                    print(f"  re-arm single {key}", flush=True); del st["single"][key]

            # ---- 2: cohort net-short ----
            if len(shorts) >= COHORT_N and not st["cohort"]:
                lines = [f"{l} {fmt_k(n)} @${p['entry']:.2f} uPnL ${p['upnl']:,.0f}"
                         for l, k, p, n in sorted(shorts, key=lambda r: -r[3])]
                green = sum(1 for _, _, p, _ in shorts if p["upnl"] >= 0)
                push(f"{len(shorts)} roster sources net-SHORT HYPE",
                     f"{bd}\nroster net {fmt_k(short_notl)} short vs {fmt_k(long_notl)} long | "
                     f"{green}/{len(shorts)} shorts in profit\n\n" + "\n".join(lines), "red_circle")
                st["cohort"] = True
            elif len(shorts) < COHORT_N and st["cohort"]:
                print(f"  re-arm cohort ({len(shorts)}<{COHORT_N})", flush=True); st["cohort"] = False

            # ---- 3/4: market regime ----
            if regime and regime != st["mkt_regime"]:
                if regime == "SHORT-PRESSURE":
                    push("Market adding shorts on HYPE",
                         f"Whole-book signal ({span_min:.0f}m): OI {oi_d:+.1f}% while price {px_d:+.1f}%.\n"
                         f"Aggregate short positioning building.\n{bd}", "chart_with_downwards_trend")
                else:  # SHORT-SQUEEZE
                    push("HYPE short-squeeze: OI bleeding as price pops",
                         f"Whole-book signal ({span_min:.0f}m): OI {oi_d:+.1f}% while price {px_d:+.1f}%.\n"
                         f"Shorts covering — fade is getting run over.\n{bd}", "rotating_light")
                st["mkt_regime"] = regime
            elif regime is None and st["mkt_regime"] is not None:
                # only clear once the window no longer supports the latched regime
                if (st["mkt_regime"] == "SHORT-PRESSURE" and not (oi_d >= MKT_OI_PCT and px_d <= -MKT_PX_PCT)) or \
                   (st["mkt_regime"] == "SHORT-SQUEEZE"  and not (oi_d <= -MKT_OI_PCT and px_d >= MKT_PX_PCT)):
                    print(f"  re-arm mkt regime (was {st['mkt_regime']})", flush=True); st["mkt_regime"] = None

            st["mkt_hist"] = list(hist)
            save_state(st)
        except Exception as e:
            print(f"  loop error: {e}", flush=True)
        time.sleep(POLL)

if __name__ == "__main__":
    main()
