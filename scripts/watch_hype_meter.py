#!/usr/bin/env python3
"""
HYPE CONVICTION METER — twin 0..100 LONG/SHORT signal meters from live HL data.

Each poll (default 15s) recomputes six components, each scored in [-1, +1]
(bullish positive). The LONG meter is the weighted sum of POSITIVE component
values clamped to 0..100; the SHORT meter mirrors with NEGATIVE values.

  COMPONENTS (default weights — env-tunable)
  ------------------------------------------------------------
   30%  CVD-15m     real signed taker flow from WS trades:HYPE (B=+ taker buy,
                    A=- taker sell). Falls back to candle-volume × sign(close-open)
                    if the WS feed has been silent for METER_WS_STALE_S.
   20%  OI/Px regime  +OI +Px=LONG_PRESSURE +1 ; -OI +Px=SHORT_SQUEEZE +0.7
                      -OI -Px=LONG_CAPITULATION -0.7 ; +OI -Px=SHORT_PRESSURE -1
   15%  Funding heat   tanh(funding%/hr / scale); positive funding = longs paying
   15%  Book imbalance  top-N depth bid/(bid+ask), centered around 0.5
   10%  Roster flux    Σ Δ(szi × mark) for HYPE across roster over 30m
   10%  Perp/spot basis  (perp_mid - spot_@107_mid)/spot_mid, in bps

  ALERTS
  ------------------------------------------------------------
   LONG_SURGE     LONG ≥ TRIGGER for STREAK polls AND CVD bullish in latest
   SHORT_SURGE    SHORT ≥ TRIGGER for STREAK polls AND CVD bearish in latest
   FLIP           dominant rail switches (LONG↔SHORT) by ≥ FLIP_MARGIN gap
   DIVERGENCE     price moved ≥ DIV_PX% in 15m but meter moved opposite by ≥ DIV_SCORE pts

State persisted to data/hype_meter_state.json (poll trail, ntfy latches, roster baseline).
Read-only — no trading. Roster pulled live from config/traders.json each roster-rescan.
"""
import os, json, time, math, threading, requests
import websocket
from collections import deque
from dotenv import load_dotenv
load_dotenv("/root/hl-bot/.env")

API   = "https://api.hyperliquid.xyz/info"
TOPIC = os.getenv("NTFY_TOPIC", "")

# poll cadences
POLL_S         = float(os.getenv("METER_POLL_S", "15"))
ROSTER_EVERY_S = float(os.getenv("METER_ROSTER_EVERY_S", "60"))
CANDLES_EVERY_S= float(os.getenv("METER_CANDLES_EVERY_S", "30"))

# WS
WS_URL       = os.getenv("METER_WS_URL", "wss://api.hyperliquid.xyz/ws")
WS_STALE_S   = float(os.getenv("METER_WS_STALE_S", "60"))   # >this since last msg = fall back to candle proxy

# component windows
CVD_WIN_MIN     = float(os.getenv("METER_CVD_WIN_MIN", "15"))
REGIME_WIN_MIN  = float(os.getenv("METER_REGIME_WIN_MIN", "15"))
FLUX_WIN_MIN    = float(os.getenv("METER_FLUX_WIN_MIN", "30"))
BOOK_LEVELS     = int(os.getenv("METER_BOOK_LEVELS", "20"))

# component weights (must sum to 100)
W_CVD     = float(os.getenv("METER_W_CVD",     "30"))
W_REGIME  = float(os.getenv("METER_W_REGIME",  "20"))
W_FUNDING = float(os.getenv("METER_W_FUNDING", "15"))
W_BOOK    = float(os.getenv("METER_W_BOOK",    "15"))
W_FLUX    = float(os.getenv("METER_W_FLUX",    "10"))
W_BASIS   = float(os.getenv("METER_W_BASIS",   "10"))

# component scaling (where ±1 saturates)
CVD_SCALE_USD     = float(os.getenv("METER_CVD_SCALE_USD",  "1000000"))   # $1M/15m = full
REGIME_OI_PCT     = float(os.getenv("METER_REGIME_OI_PCT",  "1.5"))       # |dOI| over window to register
REGIME_PX_PCT     = float(os.getenv("METER_REGIME_PX_PCT",  "0.5"))
FUNDING_SCALE_BPS = float(os.getenv("METER_FUNDING_SCALE_BPS", "5"))     # 5bps/hr (0.005%) ≈ tanh(1)
FLUX_SCALE_USD    = float(os.getenv("METER_FLUX_SCALE_USD", "200000"))    # $200k flux = full
BASIS_SCALE_BPS   = float(os.getenv("METER_BASIS_SCALE_BPS", "20"))       # 20bps = full

# alert thresholds
TRIGGER     = float(os.getenv("METER_TRIGGER", "65"))
STREAK      = int(os.getenv("METER_STREAK", "3"))
FLIP_MARGIN = float(os.getenv("METER_FLIP_MARGIN", "20"))
DIV_PX_PCT  = float(os.getenv("METER_DIV_PX_PCT", "0.7"))
DIV_SCORE   = float(os.getenv("METER_DIV_SCORE", "20"))
QUIET_S     = float(os.getenv("METER_QUIET_S", "900"))   # min seconds between same-key ntfy

ROSTER = "/root/hl-bot/config/traders.json"
STATE  = "/root/hl-bot/data/hype_meter_state.json"
PERP_COIN = "HYPE"
SPOT_COIN = "@107"

# ---------- api helpers ----------
def post(t, **k):
    try: return requests.post(API, json={"type": t, **k}, timeout=15).json()
    except Exception as e: print(f"  api fail {t}: {e}", flush=True); return None

def push(title, msg, tags="bar_chart", prio="default"):
    if not TOPIC:
        print(f"  [no NTFY] {title}: {msg[:160]}", flush=True); return
    try:
        ascii_title = title.encode("ascii","ignore").decode("ascii").strip() or "Meter"
        requests.post(f"https://ntfy.sh/{TOPIC}", data=msg.encode(),
                      headers={"Title": ascii_title, "Priority": prio, "Tags": tags}, timeout=10)
        print(f"  PUSHED: {ascii_title}", flush=True)
    except Exception as e:
        print(f"  push fail: {e}", flush=True)

def market_ctx():
    r = post("metaAndAssetCtxs")
    if not r: return None
    meta, ctxs = r
    for i, a in enumerate(meta["universe"]):
        if a["name"] == PERP_COIN:
            c = ctxs[i]
            return {
                "mark": float(c["markPx"]),
                "oracle": float(c["oraclePx"]),
                "oi": float(c["openInterest"]),
                "funding_hr": float(c["funding"]),
                "premium": float(c.get("premium", 0) or 0),
                "day_vol": float(c.get("dayNtlVlm", 0) or 0),
                "prev_day": float(c.get("prevDayPx", 0) or 0),
            }
    return None

def book_mid_and_imbalance(coin, levels=BOOK_LEVELS):
    r = post("l2Book", coin=coin)
    if not r or "levels" not in r: return None, None
    bids, asks = r["levels"][0][:levels], r["levels"][1][:levels]
    if not bids or not asks: return None, None
    mid = (float(bids[0]["px"]) + float(asks[0]["px"])) / 2
    bn = sum(float(l["sz"]) * float(l["px"]) for l in bids)
    an = sum(float(l["sz"]) * float(l["px"]) for l in asks)
    ratio = bn / (bn + an) if (bn + an) else 0.5
    return mid, ratio

def pull_1m_candles(minutes):
    end = int(time.time() * 1000)
    start = end - (minutes + 2) * 60 * 1000
    r = post("candleSnapshot", req={"coin": PERP_COIN, "interval": "1m",
                                     "startTime": start, "endTime": end})
    return r or []

def hype_size(addr):
    ch = post("clearinghouseState", user=addr)
    if not ch: return 0.0
    for p in ch.get("assetPositions", []):
        pp = p["position"]
        if pp.get("coin") == PERP_COIN:
            return float(pp.get("szi", 0) or 0)
    return 0.0

# ---------- WS taker-flow feeder (real CVD) ----------
# Trail entries: (t_seconds, side, sz_coins, px). side='B' = aggressive buy (+), 'A' = aggressive sell (-).
_trades = deque(maxlen=200000)
_trades_lock = threading.Lock()
_ws_last_msg_ts = 0.0
_ws_connected = False

def _ws_on_message(ws, msg):
    global _ws_last_msg_ts
    try:
        d = json.loads(msg)
        ch = d.get("channel")
        if ch == "subscriptionResponse":
            return
        if ch != "trades":
            return
        rows = d.get("data") or []
        if not rows: return
        with _trades_lock:
            for t in rows:
                # HL trades push: {coin, side, px, sz, time, hash, tid, ...}
                try:
                    ts = float(t["time"]) / 1000.0
                    _trades.append((ts, t["side"], float(t["sz"]), float(t["px"])))
                except Exception:
                    continue
            # prune anything older than CVD window + slack
            cutoff = time.time() - (CVD_WIN_MIN * 60 + 60)
            while _trades and _trades[0][0] < cutoff:
                _trades.popleft()
        _ws_last_msg_ts = time.time()
    except Exception as e:
        print(f"  ws parse err: {e}", flush=True)

def _ws_on_open(ws):
    global _ws_connected
    _ws_connected = True
    print(f"  ws connected -> subscribe trades:{PERP_COIN}", flush=True)
    ws.send(json.dumps({"method": "subscribe",
                        "subscription": {"type": "trades", "coin": PERP_COIN}}))

def _ws_on_close(ws, code, msg):
    global _ws_connected
    _ws_connected = False
    print(f"  ws closed code={code} msg={msg}", flush=True)

def _ws_on_error(ws, err):
    print(f"  ws error: {err}", flush=True)

def _ws_thread():
    backoff = 2
    while True:
        try:
            ws = websocket.WebSocketApp(WS_URL,
                on_open=_ws_on_open, on_message=_ws_on_message,
                on_close=_ws_on_close, on_error=_ws_on_error)
            ws.run_forever(ping_interval=30, ping_timeout=10)
        except Exception as e:
            print(f"  ws loop: {e}", flush=True)
        # exponential backoff capped at 30s
        time.sleep(backoff)
        backoff = min(30, backoff * 2)
        # reset backoff after a successful run > 60s — heuristic skipped, restart-safe

def start_ws():
    threading.Thread(target=_ws_thread, daemon=True, name="ws-trades").start()

def ws_cvd_usd(window_min):
    """Sum signed taker-flow notional over the last window. Returns (usd, count, age_of_oldest_s)."""
    now = time.time()
    cutoff = now - window_min * 60
    total = 0.0
    n = 0
    oldest = None
    with _trades_lock:
        for ts, side, sz, px in _trades:
            if ts < cutoff: continue
            n += 1
            if oldest is None or ts < oldest: oldest = ts
            sign = 1 if side == "B" else (-1 if side == "A" else 0)
            total += sign * sz * px
    age = (now - oldest) if oldest else 0.0
    return total, n, age

def ws_is_fresh():
    return _ws_last_msg_ts > 0 and (time.time() - _ws_last_msg_ts) < WS_STALE_S

# ---------- component scorers (return value in [-1, +1], bullish positive) ----------
def score_cvd_candle(candles, mark):
    """Fallback: signed candle-volume proxy over last CVD_WIN_MIN."""
    if not candles or len(candles) < 2: return 0.0, 0.0
    cutoff = int((time.time() - CVD_WIN_MIN * 60) * 1000)
    flow = 0.0
    for c in candles:
        if c["t"] < cutoff: continue
        o, cl, v = float(c["o"]), float(c["c"]), float(c["v"])
        sign = 1 if cl > o else (-1 if cl < o else 0)
        flow += sign * v * mark
    return max(-1.0, min(1.0, flow / CVD_SCALE_USD)), flow

def score_cvd(candles, mark):
    """Prefer WS taker-flow; fall back to candle proxy if WS is stale.
    Returns (score in [-1,+1], usd_flow, source 'ws'|'candle')."""
    if ws_is_fresh():
        usd, n, age = ws_cvd_usd(CVD_WIN_MIN)
        score = max(-1.0, min(1.0, usd / CVD_SCALE_USD))
        return score, usd, "ws"
    s, usd = score_cvd_candle(candles, mark)
    return s, usd, "candle"

def score_regime(hist, mark, oi_now):
    """OI delta vs price delta over REGIME_WIN_MIN. Returns (score, label, dOI%, dPx%)."""
    cutoff = time.time() - REGIME_WIN_MIN * 60
    base = None
    for t, oi, px in hist:
        if t >= cutoff:
            base = (t, oi, px); break
    if base is None: return 0.0, "NEUTRAL", 0.0, 0.0
    t0, oi0, px0 = base
    if (time.time() - t0) < REGIME_WIN_MIN * 60 * 0.6 or oi0 <= 0 or px0 <= 0:
        return 0.0, "WARMUP", 0.0, 0.0
    dOI = 100 * (oi_now - oi0) / oi0
    dPx = 100 * (mark - px0) / px0
    big_oi = abs(dOI) >= REGIME_OI_PCT
    big_px = abs(dPx) >= REGIME_PX_PCT
    if big_oi and big_px and dOI > 0 and dPx > 0: return +1.0, "LONG_PRESSURE",     dOI, dPx
    if big_oi and big_px and dOI > 0 and dPx < 0: return -1.0, "SHORT_PRESSURE",    dOI, dPx
    if big_oi and big_px and dOI < 0 and dPx > 0: return +0.7, "SHORT_SQUEEZE",     dOI, dPx
    if big_oi and big_px and dOI < 0 and dPx < 0: return -0.7, "LONG_CAPITULATION", dOI, dPx
    return 0.0, "NEUTRAL", dOI, dPx

def score_funding(funding_hr):
    bps_hr = funding_hr * 10000
    return max(-1.0, min(1.0, math.tanh(bps_hr / FUNDING_SCALE_BPS)))

def score_book(bid_ratio):
    return max(-1.0, min(1.0, (bid_ratio - 0.5) * 2))

def score_flux(flux_hist, mark):
    """sum of Δ(szi × mark) over FLUX_WIN_MIN window across roster."""
    cutoff = time.time() - FLUX_WIN_MIN * 60
    total = 0.0
    for t, addr, dsz in flux_hist:
        if t >= cutoff:
            total += dsz * mark
    return max(-1.0, min(1.0, total / FLUX_SCALE_USD)), total

def score_basis(perp_mid, spot_mid):
    if not perp_mid or not spot_mid: return 0.0, 0.0
    bps = (perp_mid - spot_mid) / spot_mid * 10000
    return max(-1.0, min(1.0, bps / BASIS_SCALE_BPS)), bps

# ---------- meter assembly ----------
WEIGHTS = [("cvd", W_CVD), ("regime", W_REGIME), ("funding", W_FUNDING),
           ("book", W_BOOK), ("flux", W_FLUX), ("basis", W_BASIS)]

def meters(comp):
    """comp: dict name->[-1..+1]. Returns (long_score, short_score) in [0..100]."""
    L = sum(w * max(0.0, comp.get(n, 0.0)) for n, w in WEIGHTS)
    S = sum(w * max(0.0, -comp.get(n, 0.0)) for n, w in WEIGHTS)
    return round(L, 1), round(S, 1)

# ---------- state ----------
def load_state():
    try: return json.load(open(STATE))
    except Exception: return {}

def save_state(s):
    json.dump(s, open(STATE, "w"))

def fmt_k(x): return f"${x/1000:,.0f}k"
def fmt_m(x): return f"${x/1e6:,.1f}M"

# ---------- main loop ----------
def main():
    assert abs(W_CVD+W_REGIME+W_FUNDING+W_BOOK+W_FLUX+W_BASIS - 100.0) < 0.01, \
        "component weights must sum to 100"
    print(f"[hype-meter] start | poll {POLL_S:.0f}s | roster {ROSTER_EVERY_S:.0f}s | "
          f"trigger {TRIGGER:.0f} streak {STREAK} | topic={TOPIC or 'unset'}", flush=True)
    print(f"  weights: CVD={W_CVD} regime={W_REGIME} funding={W_FUNDING} "
          f"book={W_BOOK} flux={W_FLUX} basis={W_BASIS}", flush=True)
    start_ws()
    print(f"  ws feeder started ({WS_URL}, stale={WS_STALE_S:.0f}s)", flush=True)

    st = load_state()
    regime_hist = deque(st.get("regime_hist", []), maxlen=4000)   # [t, oi, px]
    flux_hist   = deque(st.get("flux_hist",   []), maxlen=4000)   # [t, addr, dsz]
    roster_snap = st.get("roster_snap", {})                       # addr -> last szi
    score_trail = deque(st.get("score_trail", []), maxlen=200)    # [t, L, S, mark]
    last_ntfy   = st.get("last_ntfy", {})                         # key -> ts
    last_dom    = st.get("last_dom", None)                        # "LONG" / "SHORT" / None

    last_roster_t = 0.0
    last_candles_t = 0.0
    candles_cache = []

    while True:
        try:
            now = time.time()
            m = market_ctx()
            if not m:
                time.sleep(POLL_S); continue
            mark = m["mark"]

            # --- l2 books (perp + spot) ---
            perp_mid, bid_ratio = book_mid_and_imbalance(PERP_COIN)
            spot_mid, _         = book_mid_and_imbalance(SPOT_COIN, levels=10)

            # --- candles (cached) ---
            if now - last_candles_t >= CANDLES_EVERY_S:
                candles_cache = pull_1m_candles(int(max(CVD_WIN_MIN, REGIME_WIN_MIN) + 5))
                last_candles_t = now

            # --- regime history (every poll) ---
            regime_hist.append([now, m["oi"], mark])
            cutoff = now - max(REGIME_WIN_MIN, 60) * 60
            while regime_hist and regime_hist[0][0] < cutoff:
                regime_hist.popleft()

            # --- roster pos-flux (cached) ---
            if now - last_roster_t >= ROSTER_EVERY_S:
                try:
                    roster = json.load(open(ROSTER))
                except Exception as e:
                    roster = []; print(f"  roster load fail: {e}", flush=True)
                new_snap = {}
                for t in roster:
                    a = t["address"]
                    sz = hype_size(a); time.sleep(0.10)
                    new_snap[a] = sz
                    prev = roster_snap.get(a)
                    if prev is not None and abs(sz - prev) > 0:
                        flux_hist.append([now, a, sz - prev])
                roster_snap = new_snap
                # trim flux_hist by window
                cutoff_f = now - max(FLUX_WIN_MIN, 60) * 60
                while flux_hist and flux_hist[0][0] < cutoff_f:
                    flux_hist.popleft()
                last_roster_t = now

            # --- score each component ---
            cvd_s, cvd_usd, cvd_src = score_cvd(candles_cache, mark)
            reg_s, reg_label, dOI, dPx = score_regime(list(regime_hist), mark, m["oi"])
            fund_s = score_funding(m["funding_hr"])
            book_s = score_book(bid_ratio) if bid_ratio is not None else 0.0
            flux_s, flux_usd = score_flux(list(flux_hist), mark)
            basis_s, basis_bps = score_basis(perp_mid, spot_mid)

            comp = {"cvd": cvd_s, "regime": reg_s, "funding": fund_s,
                    "book": book_s, "flux": flux_s, "basis": basis_s}
            L, S = meters(comp)

            score_trail.append([now, L, S, mark])
            cutoff_t = now - 30 * 60
            while score_trail and score_trail[0][0] < cutoff_t:
                score_trail.popleft()

            # --- log line ---
            print(f"  HYPE ${mark:.2f} L={L:5.1f} S={S:5.1f}  | "
                  f"cvd {cvd_s:+.2f}({fmt_k(cvd_usd)}/15m {cvd_src}) "
                  f"reg {reg_s:+.2f}({reg_label} dOI{dOI:+.1f}% dPx{dPx:+.1f}%) "
                  f"fund {fund_s:+.2f}({m['funding_hr']*100:+.4f}%/h) "
                  f"book {book_s:+.2f}({(bid_ratio or 0)*100:.0f}%bid) "
                  f"flux {flux_s:+.2f}({fmt_k(flux_usd)}/30m) "
                  f"basis {basis_s:+.2f}({basis_bps:+.1f}bp)",
                  flush=True)

            # --- alerts (rate-limited per key) ---
            def can_fire(key):
                return (now - last_ntfy.get(key, 0)) >= QUIET_S

            # streak detection
            recent = list(score_trail)[-STREAK:]
            long_streak  = len(recent) >= STREAK and all(r[1] >= TRIGGER for r in recent)
            short_streak = len(recent) >= STREAK and all(r[2] >= TRIGGER for r in recent)
            bd = (f"HYPE ${mark:.2f} | OI {fmt_m(m['oi']*mark)} | "
                  f"fund {m['funding_hr']*100:+.4f}%/h | dayVol {fmt_m(m['day_vol'])}")
            breakdown = (f"cvd {cvd_s:+.2f} | regime {reg_s:+.2f} ({reg_label}) | "
                         f"fund {fund_s:+.2f} | book {book_s:+.2f} | "
                         f"flux {flux_s:+.2f} | basis {basis_s:+.2f}")

            if long_streak and cvd_s > 0 and can_fire("long_surge"):
                push(f"HYPE LONG meter {L:.0f}",
                     f"LONG conviction surge: {STREAK} polls >= {TRIGGER:.0f}, CVD bullish.\n"
                     f"{bd}\n{breakdown}", "chart_with_upwards_trend", "high")
                last_ntfy["long_surge"] = now
            if short_streak and cvd_s < 0 and can_fire("short_surge"):
                push(f"HYPE SHORT meter {S:.0f}",
                     f"SHORT conviction surge: {STREAK} polls >= {TRIGGER:.0f}, CVD bearish.\n"
                     f"{bd}\n{breakdown}", "chart_with_downwards_trend", "high")
                last_ntfy["short_surge"] = now

            # flip detection
            cur_dom = "LONG" if (L - S) >= FLIP_MARGIN else ("SHORT" if (S - L) >= FLIP_MARGIN else None)
            if cur_dom and last_dom and cur_dom != last_dom and can_fire("flip"):
                push(f"HYPE meter FLIP -> {cur_dom}",
                     f"Dominant rail flipped {last_dom} -> {cur_dom} (gap >= {FLIP_MARGIN:.0f}).\n"
                     f"L={L:.0f} S={S:.0f}\n{bd}\n{breakdown}", "arrows_counterclockwise", "high")
                last_ntfy["flip"] = now
            if cur_dom is not None:
                last_dom = cur_dom

            # divergence detection (15m price move vs meter move)
            cut15 = now - 15 * 60
            old = next((r for r in score_trail if r[0] >= cut15), None)
            if old:
                dpx_pct = (mark / old[3] - 1) * 100
                dL = L - old[1]; dS = S - old[2]
                if dpx_pct >= DIV_PX_PCT and (dL <= -DIV_SCORE or dS >= DIV_SCORE) and can_fire("div_up"):
                    push(f"HYPE divergence: price +{dpx_pct:.1f}% but meter bearish",
                         f"15m: px {dpx_pct:+.2f}% | dLong {dL:+.0f} dShort {dS:+.0f}\n"
                         f"{bd}\n{breakdown}", "warning", "high")
                    last_ntfy["div_up"] = now
                elif dpx_pct <= -DIV_PX_PCT and (dS <= -DIV_SCORE or dL >= DIV_SCORE) and can_fire("div_dn"):
                    push(f"HYPE divergence: price {dpx_pct:.1f}% but meter bullish",
                         f"15m: px {dpx_pct:+.2f}% | dLong {dL:+.0f} dShort {dS:+.0f}\n"
                         f"{bd}\n{breakdown}", "warning", "high")
                    last_ntfy["div_dn"] = now

            # persist
            st = {
                "regime_hist": list(regime_hist),
                "flux_hist":   list(flux_hist),
                "roster_snap": roster_snap,
                "score_trail": list(score_trail),
                "last_ntfy":   last_ntfy,
                "last_dom":    last_dom,
                "last_components": comp,
                "last_meters": {"L": L, "S": S, "mark": mark, "t": now},
            }
            save_state(st)

        except Exception as e:
            print(f"  loop error: {e}", flush=True)
        time.sleep(POLL_S)

if __name__ == "__main__":
    main()
