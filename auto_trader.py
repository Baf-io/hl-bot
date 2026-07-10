#!/usr/bin/env python3
"""
auto_trader.py — Autonomous cascade-driven trade executor.

Academic grounding:
  Wyckoff (1930)         — phase-based market structure analysis
  Kelly (1956)           — optimal geometric growth sizing: f* = (p*b - q) / b
  Breiman / Latané       — geometric mean: g = μ - σ²/2 (volatility drag)
  Thorp (1969)           — fractional Kelly (½-Kelly) for small accounts under uncertainty
  Wilder (1978)          — ATR for volatility-scaled position sizing
  Soros (1987)           — reflexivity: funding rate as sentiment feedback loop
  Bailey-López de Prado  — edge is PROCESS, not signal (0 survivors at deflated-Sharpe)

Pipeline per cycle:
  1. Fetch all cascade endpoints
  2. Run 5-layer gate: REGIME → ROTATION → POSITIONING → STRUCTURE → SIZE
  3. Compute bracket from /api/v1/method (Wyckoff invalidation + measured-move target)
  4. Refine SL/TP with parallel_channel + structure_levels from chart_ta.py
  5. Kelly sizing formula keyed to cascade score × layer multipliers × ATR vol multiplier
  6. Circuit breaker check (3-tier: -10%/-15%/-20% from HWM)
  7. Submit bracket (Variational via var_exec OR Hyperliquid via SDK)
  8. Log pre-trade fields to SQLite, push ntfy alert

Safety:
  DRY_RUN by default. Arm: AUTO_LIVE=1 + credentials via secure-transport.
  STOP file:  /root/hl-bot/state/auto_trader.STOP  — kills loop immediately.
  Circuit breaker -20% → full halt, requires manual resume.

Usage:
  python3 auto_trader.py --once              # one cycle then exit
  python3 auto_trader.py                     # continuous loop (AUTO_POLL_S, default 900s)
  python3 auto_trader.py --coin ETH --once   # override coin

Cron (*/15):
  */15 * * * * /root/hl-bot/.venv/bin/python3 /root/hl-bot/auto_trader.py --once >> /root/hl-bot/logs/auto_trader.log 2>&1
"""
import sys, os, json, time, sqlite3, math, urllib.request, urllib.error, argparse

sys.path.insert(0, "/opt/bafscaper")       # chart_ta, align helpers
sys.path.insert(0, "/root/hl-bot/venues")  # var_exec

# ─── configuration ────────────────────────────────────────────────────────────
BASE        = os.environ.get("BAFSCAPER_BASE", "http://localhost:8765")
DB_PATH     = os.environ.get("AUTO_DB",        "/root/hl-bot/state/auto_trader.db")
STOP_FILE   = "/root/hl-bot/state/auto_trader.STOP"
NTFY_TOPIC  = os.environ.get("NTFY_TOPIC",     "bafdesk-v2")
NTFY_URL    = f"https://ntfy.sh/{NTFY_TOPIC}"
POLL_S      = int(os.environ.get("AUTO_POLL_S", "900"))   # 15 min
VENUE       = os.environ.get("AUTO_VENUE", "variational").lower()  # "variational" | "hl"

# ─── cascade gate thresholds (from curriculum Kelly analysis) ─────────────────
SCORE_FLOOR       = 40      # cascade score minimum to consider any trade
MIN_RR            = 1.5     # RR minimum — structural, never manufactured
MAX_EQUITY_RISK   = 0.02    # hard 2% equity risk cap per trade
KELLY_MAX_PCT     = 0.20    # f* ceiling: 20% of equity as max notional fraction
LEVERAGE_FLOOR    = 5
LEVERAGE_CAP      = 20

# Funding rate gates (% APR — compared directly against funding_apr field)
FUNDING_SOFT_REDUCE   = 15.0   # >15% APR on a long → positioning_mult = 0.80
FUNDING_CROWDED_BLOCK = 30.0   # >30% APR + ETF outflow → positioning_mult = 0.50
FUNDING_BEARISH_BOOST = -5.0   # < -5% APR + ETF inflow → contrarian 1.30×

# ─── circuit breaker tiers (HWM-relative drawdown) ───────────────────────────
CB_TIER1 = 0.10   # -10%: size × 0.50
CB_TIER2 = 0.15   # -15%: size × 0.25
CB_TIER3 = 0.20   # -20%: full halt

# ─── Wyckoff phase → allowed direction ───────────────────────────────────────
# Only Phase B/C/D produce valid entry signals; Phase E = reduce/exit, not entry
PHASE_DIRECTION = {
    "accumulation": "long",   # Phase B (range-fade) and Phase C (Spring)
    "markup":       "long",   # Phase D: LPS / BUEC
    "distribution": "short",  # Phase C UTAD / Phase D SOW
    "markdown":     "short",  # Phase D LPSY
}

# ─── ATR volatility multipliers (Wilder ATR regime detection) ────────────────
ATR_HIGH      = 1.5   # current ATR > 1.5× 20-bar mean → size × 0.67
ATR_VERY_HIGH = 2.0   # current ATR > 2.0× 20-bar mean → size × 0.50


# ═══════════════════════════════════════════════════════════════════════════════
#  DATABASE
# ═══════════════════════════════════════════════════════════════════════════════

def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.executescript("""
      CREATE TABLE IF NOT EXISTS state (
        id           INTEGER PRIMARY KEY CHECK(id=1),
        equity       REAL    DEFAULT 10000,
        hwm          REAL    DEFAULT 10000,
        halt         INTEGER DEFAULT 0,
        cons_losses  INTEGER DEFAULT 0,
        daily_loss   REAL    DEFAULT 0,
        day_epoch    INTEGER DEFAULT 0,
        updated_ts   INTEGER DEFAULT 0
      );
      INSERT OR IGNORE INTO state(id) VALUES(1);

      CREATE TABLE IF NOT EXISTS trades (
        id             INTEGER PRIMARY KEY,
        ts             INTEGER,
        coin           TEXT,
        direction      TEXT,
        entry          REAL,
        sl             REAL,
        tp             REAL,
        rr             REAL,
        sl_pct         REAL,
        cascade_score  INTEGER,
        wyckoff_phase  TEXT,
        regime_label   TEXT,
        funding_8h     REAL,
        notional       REAL,
        leverage       INTEGER,
        risk_usd       REAL,
        risk_pct       REAL,
        kelly_fraction REAL,
        layer_mult     REAL,
        rsi            REAL,
        dry_run        INTEGER DEFAULT 1,
        status         TEXT    DEFAULT 'open',
        process_grade  INTEGER,
        actual_rr      REAL,
        exit_reason    TEXT,
        pnl_usd        REAL,
        closed_ts      INTEGER
      );
    """)
    c.commit()
    return c


def get_state(c):
    row = dict(c.execute("SELECT * FROM state WHERE id=1").fetchone())
    equity = row["equity"]
    hwm    = max(row["hwm"], equity)
    dd     = (hwm - equity) / hwm if hwm > 0 else 0.0
    today  = int(time.time()) // 86400
    daily_loss = row["daily_loss"] if row["day_epoch"] == today else 0.0
    return {**row, "hwm": hwm, "dd": dd, "daily_loss": daily_loss}


def update_equity(c, new_equity):
    row = c.execute("SELECT hwm FROM state WHERE id=1").fetchone()
    new_hwm = max(row["hwm"], new_equity)
    c.execute("UPDATE state SET equity=?, hwm=?, updated_ts=? WHERE id=1",
              (new_equity, new_hwm, int(time.time())))
    c.commit()


def set_halt(c, val: bool, reason: str = ""):
    c.execute("UPDATE state SET halt=? WHERE id=1", (int(val),))
    c.commit()
    _push(f"AUTO_TRADER {'HALT' if val else 'RESUME'}", reason)


def log_trade(c, **kw):
    cols = [k for k in kw]
    vals = [kw[k] for k in cols]
    q = f"INSERT INTO trades ({','.join(cols)}) VALUES ({','.join(['?']*len(vals))})"
    c.execute(q, vals)
    c.commit()
    return c.execute("SELECT last_insert_rowid()").fetchone()[0]


# ═══════════════════════════════════════════════════════════════════════════════
#  CASCADE DATA FETCH
# ═══════════════════════════════════════════════════════════════════════════════

def _get(path, timeout=15):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:
        return None


def fetch_cascade(coin):
    """Pull all 6 cascade endpoints. None on failure (gates treat None as neutral)."""
    return {
        "align":         _get(f"/api/v1/align?token={coin}"),
        "method":        _get("/api/v1/method"),
        "macro":         _get("/api/v1/macro"),
        "etf_flow":      _get("/api/v1/etf_flow"),
        "crypto_meter":  _get("/api/v1/crypto_meter"),
        "institutional": _get("/api/v1/institutional"),
    }


# ═══════════════════════════════════════════════════════════════════════════════
#  5-LAYER GATE + SIZING MULTIPLIERS
# ═══════════════════════════════════════════════════════════════════════════════

def run_gates(cascade, coin="BTC"):
    """
    Run all 5 cascade gates. Returns (go: bool, layer_mult: float, meta: dict).
    A hard gate fires with mult=0.0 and go=False immediately.
    """
    mults  = {}
    labels = {}

    # ── LAYER 1: REGIME (/api/v1/macro → regime_state.confirmed) ─────────────
    macro         = cascade.get("macro") or {}
    regime_state  = macro.get("regime_state") or {}
    regime_label  = str(regime_state.get("confirmed") or "").upper()
    regime_norm   = float(regime_state.get("norm") or 0)

    if any(x in regime_label for x in ("CRISIS", "RISK-OFF", "CORR-BREAK")):
        mults["regime"] = 0.0
        labels["regime"] = f"HARD BLOCK: {regime_label}"
    elif regime_label in ("RISK-ON", "GOLDILOCKS", "REFLATION") or regime_norm > 0.4:
        mults["regime"] = 1.2
        labels["regime"] = f"strong: {regime_label} norm={regime_norm:.2f}"
    elif regime_label in ("MIXED", "NEUTRAL", "") or abs(regime_norm) <= 0.2:
        mults["regime"] = 0.6
        labels["regime"] = f"mixed: {regime_label} norm={regime_norm:.2f}"
    else:
        mults["regime"] = 0.9
        labels["regime"] = f"{regime_label} norm={regime_norm:.2f}"

    # ── LAYER 2: ROTATION (/api/v1/macro rotation + /api/v1/institutional) ───
    inst       = cascade.get("institutional") or {}
    # institutional.markets is a dict keyed by market name
    mkts       = inst.get("markets") or {}
    btc_mkt    = mkts.get("Bitcoin" if coin == "BTC" else coin) or {}
    cot_signal = float(btc_mkt.get("bias") or 0)       # -1→+1 COT bias
    cross_rot  = float((macro.get("rotation") or {}).get("norm") or 0)
    rot_score  = 0.5 * cot_signal + 0.5 * cross_rot

    if rot_score > 0.25:
        mults["rotation"] = 1.3
        labels["rotation"] = f"confirming: rot={cross_rot:.2f} COT_bias={cot_signal:.2f}"
    elif rot_score < -0.25:
        mults["rotation"] = 0.7
        labels["rotation"] = f"against: rot={cross_rot:.2f} COT_bias={cot_signal:.2f}"
    else:
        mults["rotation"] = 1.0
        labels["rotation"] = f"neutral: rot={cross_rot:.2f} COT_bias={cot_signal:.2f}"

    # ── LAYER 3: POSITIONING (etf_flow + crypto_meter funding) ───────────────
    etf = cascade.get("etf_flow") or {}
    cm  = cascade.get("crypto_meter") or {}

    # funding_apr → convert to %/8h (APR / 365 / 3 intervals-per-day)
    btc_cm      = (cm.get("coins") or {}).get(coin) or {}
    funding_apr = float(btc_cm.get("funding_apr") or 0)
    funding_8h  = funding_apr / (365 * 3)   # %/8h

    # ETF flow: etf_flow.assets.BTC.total_musd in $M (always live endpoint)
    etf_net_musd = 0.0
    try:
        etf_net_musd = float(
            ((etf.get("assets") or {}).get(coin) or {}).get("total_musd") or 0
        )
    except Exception:
        pass
    etf_net = etf_net_musd * 1e6   # convert to USD for comparisons

    if funding_apr > FUNDING_CROWDED_BLOCK and etf_net_musd < 0:
        mults["positioning"] = 0.5
        labels["positioning"] = (f"CROWDED LONG: fund_apr={funding_apr:.1f}% "
                                  f"ETF=${etf_net_musd:.0f}M")
    elif funding_apr > FUNDING_SOFT_REDUCE:
        mults["positioning"] = 0.8
        labels["positioning"] = f"elevated funding: {funding_apr:.1f}% APR"
    elif funding_apr < FUNDING_BEARISH_BOOST and etf_net_musd > 0:
        mults["positioning"] = 1.3
        labels["positioning"] = (f"contrarian bullish: fund_apr={funding_apr:.1f}% "
                                  f"ETF=${etf_net_musd:.0f}M inflow")
    else:
        mults["positioning"] = 1.0
        labels["positioning"] = (f"neutral: fund_apr={funding_apr:.1f}% "
                                  f"ETF=${etf_net_musd:.0f}M")

    # ── LAYER 4: STRUCTURE (/api/v1/method Wyckoff) ───────────────────────────
    method     = cascade.get("method") or {}
    phase_key  = (method.get("phase") or {}).get("key", "")
    phase_conf = (method.get("phase") or {}).get("confidence", "low")
    tell_live  = (method.get("tell") or {}).get("live", False)
    tell_dir   = (method.get("tell") or {}).get("dir", "")   # "bullish" | "bearish"

    # Proposed trade direction from Wyckoff phase
    proposed_dir = PHASE_DIRECTION.get(phase_key, "")
    tell_aligns = (
        (tell_dir == "bullish" and proposed_dir == "long") or
        (tell_dir == "bearish" and proposed_dir == "short")
    )
    tell_contradicts = tell_live and tell_dir and not tell_aligns

    if phase_key in PHASE_DIRECTION and phase_conf in ("high", "med"):
        if tell_live and tell_aligns:
            mults["structure"] = 1.2   # live tell confirms direction
            labels["structure"] = f"Wyckoff {phase_key} conf={phase_conf} tell CONFIRMS {proposed_dir}"
        elif tell_contradicts:
            mults["structure"] = 0.7   # live tell contradicts — penalty not bonus
            labels["structure"] = f"Wyckoff {phase_key} conf={phase_conf} tell CONTRADICTS ({tell_dir} vs {proposed_dir})"
        else:
            mults["structure"] = 1.0
            labels["structure"] = f"Wyckoff {phase_key} conf={phase_conf} no tell"
    elif phase_key in PHASE_DIRECTION:
        mults["structure"] = 0.8
        labels["structure"] = f"Wyckoff {phase_key} low confidence"
    else:
        mults["structure"] = 0.0   # hard block: no valid Wyckoff phase
        labels["structure"] = f"HARD BLOCK: ambiguous phase={phase_key!r}"

    # ── COMBINED MULTIPLIER ───────────────────────────────────────────────────
    layer_mult = 1.0
    for v in mults.values():
        layer_mult *= v

    go = layer_mult > 0.0
    return go, round(layer_mult, 4), {
        "mults":        mults,
        "labels":       labels,
        "funding_8h":   funding_8h,
        "funding_apr":  funding_apr,
        "etf_net":      etf_net,
        "etf_net_musd": etf_net_musd,
        "regime_label": regime_label,
    }


# ═══════════════════════════════════════════════════════════════════════════════
#  BRACKET COMPUTATION (Wyckoff + chart_ta TA)
# ═══════════════════════════════════════════════════════════════════════════════

def compute_bracket(cascade, coin="BTC"):
    """
    Derive entry/SL/TP from Wyckoff engine + chart_ta TA layer.

    Academic basis:
      - Wyckoff: bias.invalidation = structural SL (below Spring low for longs)
      - Wyckoff: bias.target = measured cause-and-effect target (range projection)
      - chart_ta.parallel_channel: refine TP to channel upper rail (measured move)
      - chart_ta.structure_levels: S/R context for SL snap to nearest confirmed level
      - RSI: confirmation filter (Wilder 1978) — don't long overbought, don't short oversold
      - ATR: computed from 4h candles for volatility regime multiplier

    Returns dict or None if no valid setup.
    """
    try:
        from chart_ta import swing_pivots, parallel_channel, structure_levels, _atr, _norm
    except ImportError:
        swing_pivots = parallel_channel = structure_levels = _atr = _norm = None

    method     = cascade.get("method") or {}
    bias       = method.get("bias") or {}
    phase_obj  = method.get("phase") or {}
    swings_obj = method.get("swings") or {}

    direction  = bias.get("dir")
    sl_price   = bias.get("invalidation")
    tp_price   = bias.get("target")
    entry      = method.get("px")
    phase_key  = phase_obj.get("key", "")
    rsi        = method.get("rsi")
    tell       = method.get("tell") or {}
    tell_live  = tell.get("live", False)
    tell_dir   = tell.get("dir", "")

    if not all([direction, sl_price, tp_price, entry, phase_key]):
        return None
    if direction not in ("long", "short"):
        return None

    # Phase must be in our allowed set AND direction must match
    allowed_dir = PHASE_DIRECTION.get(phase_key)
    if allowed_dir is None or allowed_dir != direction:
        return None

    # Live tell veto: if the Wyckoff tell explicitly contradicts the bias direction,
    # the engine itself is flagging a trap. "bearish" tell on a long = distribution signal.
    if tell_live and tell_dir:
        if (tell_dir == "bearish" and direction == "long") or \
           (tell_dir == "bullish" and direction == "short"):
            return None  # live tell vetoes bias

    # RSI filter (Wilder): don't long overbought momentum
    rsi_ok = True
    if rsi is not None:
        if direction == "long" and rsi > 70:
            rsi_ok = False  # overbought — poor Wyckoff Phase D timing
        if direction == "short" and rsi < 30:
            rsi_ok = False  # oversold — poor UTAD timing

    # Validate structural bracket direction
    if direction == "long":
        if sl_price >= entry or tp_price <= entry:
            return None
        rr = (tp_price - entry) / max(entry - sl_price, 1e-8)
    else:
        if sl_price <= entry or tp_price >= entry:
            return None
        rr = (entry - tp_price) / max(sl_price - entry, 1e-8)

    if rr < MIN_RR:
        return None

    # ── chart_ta layer (additive — does not block on failure) ──────────────
    atr_ratio  = 1.0   # for volatility multiplier
    channel    = None
    sr_levels  = []

    try:
        chart_resp = _get(f"/api/v1/chart?coin={coin}&tf=1h")
        candles_raw = (chart_resp or {}).get("candles") or []
        if candles_raw and _norm and _atr and parallel_channel:
            cs = [{"t": int(c.get("time", 0)), "o": float(c.get("open", 0)),
                   "h": float(c.get("high", 0)), "l": float(c.get("low", 0)),
                   "c": float(c.get("close", 0))} for c in candles_raw]
            cs = sorted([x for x in cs if x["t"] > 0], key=lambda x: x["t"])

            if len(cs) >= 20:
                # ATR regime check (Wilder): compare current ATR to 20-bar mean
                atrs = _atr(cs, 14)
                if len(atrs) >= 20:
                    current_atr = atrs[-1]
                    mean_atr    = sum(atrs[-20:]) / 20
                    atr_ratio   = current_atr / mean_atr if mean_atr > 0 else 1.0

                # Parallel channel (measured move target)
                now_ts = cs[-1]["t"]
                ch = parallel_channel(cs, cs[0]["t"], now_ts + 7200, tf="1H")
                if ch:
                    channel = ch
                    # Snap TP to channel rail if within 2% of Wyckoff target
                    if direction == "long":
                        rail = ch.get("upper_now")
                        if rail and abs(rail - tp_price) / tp_price < 0.03:
                            tp_price = rail
                    else:
                        rail = ch.get("lower_now")
                        if rail and abs(rail - tp_price) / tp_price < 0.03:
                            tp_price = rail

                # Structure levels (S/R snap for SL)
                if structure_levels:
                    last_close = cs[-1]["c"]
                    # Use daily candles for S/R if we have enough 1h
                    sr = structure_levels(cs[-60:], last_close, max_each_side=3)
                    sr_levels = sr

                    # Snap SL to nearest confirmed S/R level (±0.5% of current level)
                    for lvl in sr:
                        if direction == "long" and lvl["title"].startswith("S"):
                            if abs(lvl["price"] - sl_price) / sl_price < 0.005:
                                sl_price = lvl["price"]  # snap to confirmed support
                                break
                        if direction == "short" and lvl["title"].startswith("R"):
                            if abs(lvl["price"] - sl_price) / sl_price < 0.005:
                                sl_price = lvl["price"]
                                break

            # Recompute RR with any TP/SL snaps
            if direction == "long":
                rr = (tp_price - entry) / max(entry - sl_price, 1e-8)
            else:
                rr = (entry - tp_price) / max(sl_price - entry, 1e-8)

    except Exception as e:
        pass  # chart_ta is additive; failure does not block execution

    if rr < MIN_RR:
        return None   # RR gate after TA adjustments

    return {
        "entry":     round(entry, 6),
        "sl":        round(sl_price, 6),
        "tp":        round(tp_price, 6),
        "rr":        round(rr, 3),
        "direction": direction,
        "phase":     phase_key,
        "rsi":       rsi,
        "rsi_ok":    rsi_ok,
        "atr_ratio": round(atr_ratio, 3),
        "channel":   {"dir": channel.get("dir"), "method": channel.get("method"),
                      "upper": channel.get("upper_now"), "lower": channel.get("lower_now")} if channel else None,
        "sr_count":  len(sr_levels),
    }


# ═══════════════════════════════════════════════════════════════════════════════
#  KELLY SIZING FORMULA (from curriculum)
# ═══════════════════════════════════════════════════════════════════════════════

def compute_size(cascade, bracket, equity, state, layer_mult):
    """
    Fractional Kelly sizing formula from curriculum:
      raw_kelly = (cascade_score / 100) × 0.20   [maps 40→0.08, 100→0.20]
      score_mult = 0.5 | 1.0 | 1.5 (tiers 40-59 | 60-79 | 80-100)
      atr_mult   = 1.0 | 0.67 | 0.50 (normal | high | very high vol)
      cb_mult    = 1.0 | 0.50 | 0.25 (no DD | tier1 | tier2)
      notional   = equity × raw_kelly × score_mult × atr_mult × cb_mult × layer_mult
      leverage   = max(5, min(max_risk_usd / (notional × sl_pct), 20))

    All multipliers capped so actual_risk_usd ≤ 2% of equity.
    Returns dict or None if blocked.
    """
    align = cascade.get("align") or {}
    score = float(align.get("conviction") or 0)

    if score < SCORE_FLOOR:
        return None

    # Fractional Kelly: maps score 0-100 → 0-20% of equity
    # At score=40: 8%; score=60: 12%; score=80: 16%; score=100: 20%
    raw_kelly = (score / 100.0) * KELLY_MAX_PCT

    # Score tier multiplier (curriculum: 0.5× / 1.0× / 1.5×)
    if score < 60:
        score_mult = 0.5
    elif score < 80:
        score_mult = 1.0
    else:
        score_mult = 1.5

    # ATR volatility multiplier (Wilder: size inversely to regime vol)
    atr_ratio = bracket.get("atr_ratio", 1.0)
    if atr_ratio >= ATR_VERY_HIGH:
        atr_mult = 0.50
    elif atr_ratio >= ATR_HIGH:
        atr_mult = 0.67
    else:
        atr_mult = 1.0

    # Circuit breaker multiplier
    dd = state.get("dd", 0.0)
    if dd >= CB_TIER3:
        return None   # full halt
    elif dd >= CB_TIER2:
        cb_mult = 0.25
    elif dd >= CB_TIER1:
        cb_mult = 0.50
    else:
        cb_mult = 1.0

    # RSI penalty (if overbought/oversold, reduce 20%)
    rsi_mult = 0.8 if not bracket.get("rsi_ok", True) else 1.0

    # Final notional fraction
    adjusted_frac = raw_kelly * score_mult * atr_mult * cb_mult * layer_mult * rsi_mult
    adjusted_frac = min(adjusted_frac, 0.30)   # hard ceiling: 30% of equity as notional

    notional = equity * adjusted_frac

    # Leverage from SL distance + hard risk cap
    sl_pct   = abs(bracket["entry"] - bracket["sl"]) / bracket["entry"]
    sl_pct   = max(sl_pct, 0.001)
    max_risk = equity * MAX_EQUITY_RISK

    # Back out leverage so actual_risk ≤ 2% equity
    # actual_risk = notional × sl_pct  (risk in $ = notional × stop %)
    if notional * sl_pct > max_risk:
        notional = max_risk / sl_pct   # scale notional down to meet cap

    # Leverage: what leverage to apply so the margin = notional
    # For perps margin = notional / leverage → leverage implied by max_risk
    implied_lev = notional / (notional * sl_pct / max_risk) if notional * sl_pct > 0 else LEVERAGE_FLOOR
    leverage    = max(LEVERAGE_FLOOR, min(int(implied_lev), LEVERAGE_CAP))

    # Verify liquidation price is safe (Hyperliquid formula: liq = entry × (1 − 1/lev + 0.005))
    if bracket["direction"] == "long":
        liq_price = bracket["entry"] * (1 - 1 / leverage + 0.005)
        if bracket["sl"] <= liq_price:
            # Reduce leverage until SL is safely above liquidation price
            for lev in range(LEVERAGE_FLOOR, leverage):
                liq = bracket["entry"] * (1 - 1 / lev + 0.005)
                if bracket["sl"] > liq:
                    leverage = lev
                    break

    actual_risk = notional * sl_pct

    return {
        "notional":       round(max(notional, 10.0), 2),
        "leverage":       leverage,
        "risk_usd":       round(actual_risk, 2),
        "risk_pct":       round(actual_risk / equity * 100, 3),
        "kelly_fraction": round(adjusted_frac, 5),
        "score":          int(score),
        "score_mult":     score_mult,
        "atr_mult":       atr_mult,
        "cb_mult":        cb_mult,
        "rsi_mult":       rsi_mult,
    }


# ═══════════════════════════════════════════════════════════════════════════════
#  ORDER EXECUTION
# ═══════════════════════════════════════════════════════════════════════════════

def get_equity(dry_run):
    """Try to fetch live account equity from venue. Falls back to env var."""
    equity_env = float(os.environ.get("AUTO_EQUITY", "0"))
    if VENUE == "variational" and not dry_run:
        try:
            from var_exec import VarExecutor
            port = VarExecutor(dry_run=False).get_portfolio()
            eq = float((port or {}).get("margin_summary", {}).get("account_value") or 0)
            if eq > 0:
                return eq
        except Exception:
            pass
    if VENUE == "hl" and not dry_run:
        try:
            from hyperliquid.info import Info
            from hyperliquid.utils import constants
            import eth_account
            pk  = os.environ.get("HL_PRIVATE_KEY", "")
            acc = eth_account.Account.from_key(pk)
            info = Info(constants.MAINNET_API_URL, skip_ws=True)
            state = info.user_state(acc.address)
            eq = float((state.get("marginSummary") or {}).get("accountValue") or 0)
            if eq > 0:
                return eq
        except Exception:
            pass
    return equity_env or 10000.0   # fallback: must be set via AUTO_EQUITY in env


def submit_trade(bracket, size, coin, dry_run):
    """Route to venue executor. Returns raw result dict."""
    sl_pct = abs(bracket["entry"] - bracket["sl"]) / bracket["entry"]
    tp_pct = abs(bracket["tp"]  - bracket["entry"]) / bracket["entry"]
    side   = "buy" if bracket["direction"] == "long" else "sell"

    if VENUE == "variational":
        return _submit_variational(coin, side, size, sl_pct, tp_pct, dry_run)
    elif VENUE == "hl":
        return _submit_hl(coin, side, size, bracket, dry_run)
    else:
        return {"error": f"unknown venue: {VENUE}"}


def _submit_variational(coin, side, size, sl_pct, tp_pct, dry_run):
    try:
        from var_exec import VarExecutor
    except ImportError:
        return {"error": "var_exec not found — check /root/hl-bot/venues/"}
    ex = VarExecutor(dry_run=dry_run, max_notional=size["notional"] * 1.1)
    return ex.open_copy(coin, side, size["notional"], sl_pct, tp_pct)


def _submit_hl(coin, side, size, bracket, dry_run):
    """
    Hyperliquid bracket execution via SDK.
    Uses isolated margin + market open + conditional SL + limit TP.
    """
    if dry_run:
        return {
            "dry_run": True, "coin": coin, "side": side,
            "notional": size["notional"], "leverage": size["leverage"],
            "entry": bracket["entry"], "sl": bracket["sl"], "tp": bracket["tp"],
        }
    try:
        import eth_account
        from hyperliquid.exchange import Exchange
        from hyperliquid.info    import Info
        from hyperliquid.utils   import constants
    except ImportError:
        return {"error": "pip install hyperliquid-python-sdk eth-account in hl-bot venv"}

    pk = os.environ.get("HL_PRIVATE_KEY", "")
    if not pk:
        return {"error": "HL_PRIVATE_KEY not set — use secure-transport to inject"}

    wallet   = eth_account.Account.from_key(pk)
    exchange = Exchange(wallet, constants.MAINNET_API_URL)
    info     = Info(constants.MAINNET_API_URL, skip_ws=True)

    # get asset index (required for SDK)
    meta      = info.meta()
    asset_map = {u["name"]: i for i, u in enumerate(meta.get("universe", []))}
    if coin not in asset_map:
        return {"error": f"{coin} not in HL universe — check coin name"}

    # set isolated leverage
    lev_result = exchange.update_leverage(size["leverage"], coin, is_cross=False)

    # quantity from notional / mark price
    mark   = bracket["entry"]
    qty    = round(size["notional"] / mark, 4)
    is_buy = side == "buy"

    # open at market
    open_r = exchange.market_open(coin, is_buy, qty)
    if (open_r or {}).get("status") != "ok":
        return {"error": "market open failed", "detail": open_r}

    # SL as stop-market (reduce-only, opposite side)
    sl_r = exchange.order(
        coin, not is_buy, qty, bracket["sl"],
        {"trigger": {"triggerPx": str(bracket["sl"]), "isMarket": True, "tpsl": "sl"}},
        reduce_only=True,
    )

    # TP as limit GTC (reduce-only, opposite side)
    tp_r = exchange.order(
        coin, not is_buy, qty, bracket["tp"],
        {"limit": {"tif": "Gtc"}},
        reduce_only=True,
    )

    return {"open": open_r, "sl": sl_r, "tp": tp_r, "leverage_set": lev_result}


# ═══════════════════════════════════════════════════════════════════════════════
#  NTFY
# ═══════════════════════════════════════════════════════════════════════════════

def _push(title, msg, priority="high"):
    try:
        req = urllib.request.Request(
            NTFY_URL, data=msg.encode(),
            headers={"Title": title[:200].encode("ascii", "ignore"),
                     "Priority": priority})
        urllib.request.urlopen(req, timeout=8)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════════
#  MAIN CYCLE
# ═══════════════════════════════════════════════════════════════════════════════

def _cycle(db, coin, dry_run):
    ts  = int(time.time())
    tag = "[DRY]" if dry_run else "[LIVE]"
    print(f"\n[{time.strftime('%H:%M:%S')}] {tag} cycle coin={coin} venue={VENUE}", flush=True)

    # ── 0. circuit state ────────────────────────────────────────────────────
    state = get_state(db)
    if state["halt"] and not dry_run:
        print(f"  HALTED (DD={state['dd']:.1%}) — write post-mortem then set halt=0 in DB", flush=True)
        return

    # ── 1. live equity ──────────────────────────────────────────────────────
    equity = get_equity(dry_run)
    update_equity(db, equity)
    state  = get_state(db)   # refresh after update
    print(f"  equity=${equity:.0f} HWM=${state['hwm']:.0f} DD={state['dd']:.1%} "
          f"cons_losses={state['cons_losses']}", flush=True)

    # ── 2. circuit breaker pre-check ────────────────────────────────────────
    if state["dd"] >= CB_TIER3:
        if not state["halt"]:
            set_halt(db, True,
                     f"DD={state['dd']:.1%} hit tier-3 threshold ({CB_TIER3:.0%})\n"
                     f"equity=${equity:.0f} | review cascade + write post-mortem to resume.\n"
                     f"Resume: UPDATE state SET halt=0 WHERE id=1; in {DB_PATH}")
        print(f"  CB HALT: DD={state['dd']:.1%}", flush=True)
        return

    # ── 3. cascade fetch ────────────────────────────────────────────────────
    cascade = fetch_cascade(coin)
    align   = cascade.get("align") or {}
    score   = float(align.get("conviction") or 0)
    direction_cascade = align.get("direction", "")
    aligned = align.get("aligned", False)

    print(f"  cascade: score={score:.0f} direction={direction_cascade} "
          f"aligned={aligned}", flush=True)

    if score < SCORE_FLOOR:
        print(f"  SKIP: score {score:.0f} < floor {SCORE_FLOOR}", flush=True)
        return

    # ── 4. 5-layer gate ─────────────────────────────────────────────────────
    go, layer_mult, gate_meta = run_gates(cascade, coin)

    for k in gate_meta["mults"]:
        m = gate_meta["mults"][k]
        l = gate_meta["labels"][k]
        print(f"  {k}: {m:.2f}× — {l}", flush=True)

    if not go:
        blocked = [k for k, v in gate_meta["mults"].items() if v == 0.0]
        print(f"  GATE BLOCK: {blocked}", flush=True)
        return

    print(f"  layer_mult={layer_mult:.3f}", flush=True)

    # ── 5. Wyckoff bracket ─────────────────────────────────────────────────
    bracket = compute_bracket(cascade, coin)

    if not bracket:
        method    = cascade.get("method") or {}
        phase_key = (method.get("phase") or {}).get("key", "?")
        bias_dir  = (method.get("bias") or {}).get("dir", "?")
        bias_rr   = ""
        if method.get("bias"):
            b = method["bias"]
            px = method.get("px", 0)
            if b.get("invalidation") and b.get("target") and px:
                if bias_dir == "long":
                    raw_rr = (b["target"] - px) / max(px - b["invalidation"], 1e-8)
                else:
                    raw_rr = (px - b["target"]) / max(b["invalidation"] - px, 1e-8)
                bias_rr = f" raw_RR={raw_rr:.2f}"
        print(f"  NO SETUP: phase={phase_key} bias={bias_dir}{bias_rr} "
              f"(need RR≥{MIN_RR} + valid phase)", flush=True)
        return

    print(f"  bracket: {bracket['direction'].upper()} entry={bracket['entry']} "
          f"SL={bracket['sl']} TP={bracket['tp']} RR={bracket['rr']:.2f} "
          f"phase={bracket['phase']} RSI={bracket['rsi']} ATR×={bracket['atr_ratio']:.2f}", flush=True)

    if bracket.get("channel"):
        ch = bracket["channel"]
        print(f"  channel: dir={ch['dir']} upper={ch['upper']} lower={ch['lower']} "
              f"method={ch['method']}", flush=True)

    # ── 6. Direction consistency ────────────────────────────────────────────
    if direction_cascade and bracket["direction"] != direction_cascade:
        print(f"  SKIP: cascade={direction_cascade} ≠ Wyckoff={bracket['direction']} "
              f"— conflicted read, stand down", flush=True)
        return

    # ── 7. Check existing open position (don't stack) ──────────────────────
    open_pos = db.execute(
        "SELECT id FROM trades WHERE coin=? AND status='open' LIMIT 1", (coin,)
    ).fetchone()
    if open_pos:
        print(f"  SKIP: open position in {coin} already (id={open_pos[0]}) — no stack", flush=True)
        return

    # ── 8. Kelly sizing ────────────────────────────────────────────────────
    size = compute_size(cascade, bracket, equity, state, layer_mult)

    if not size:
        print(f"  NO SIZE: circuit breaker or score blocked (DD={state['dd']:.1%})", flush=True)
        return

    print(f"  size: notional=${size['notional']:.0f} lev={size['leverage']}× "
          f"risk=${size['risk_usd']:.1f} ({size['risk_pct']:.2f}%) "
          f"kelly={size['kelly_fraction']:.4f} "
          f"[score×{size['score_mult']} atr×{size['atr_mult']} cb×{size['cb_mult']}]",
          flush=True)

    # ── 9. Log pre-trade ───────────────────────────────────────────────────
    trade_id = log_trade(
        db,
        ts=ts, coin=coin, direction=bracket["direction"],
        entry=bracket["entry"], sl=bracket["sl"], tp=bracket["tp"],
        rr=bracket["rr"],
        sl_pct=abs(bracket["entry"] - bracket["sl"]) / bracket["entry"],
        cascade_score=size["score"],
        wyckoff_phase=bracket["phase"],
        regime_label=gate_meta.get("regime_label", ""),
        funding_8h=gate_meta.get("funding_8h", 0.0),
        notional=size["notional"], leverage=size["leverage"],
        risk_usd=size["risk_usd"], risk_pct=size["risk_pct"],
        kelly_fraction=size["kelly_fraction"], layer_mult=layer_mult,
        rsi=bracket.get("rsi"), dry_run=int(dry_run), status="pending",
    )

    # ── 10. Execute bracket ────────────────────────────────────────────────
    result = submit_trade(bracket, size, coin, dry_run)
    ok     = "error" not in result

    print(f"  EXECUTE id={trade_id} ok={ok} result={json.dumps(result)[:200]}", flush=True)

    final_status = "open" if ok else "failed"
    db.execute("UPDATE trades SET status=? WHERE id=?", (final_status, trade_id))
    db.commit()

    # ── 11. ntfy alert ─────────────────────────────────────────────────────
    mults_str = " | ".join(
        f"{k}={gate_meta['mults'][k]:.2f}×" for k in gate_meta["mults"]
    )
    carry_cost = gate_meta["funding_apr"] / 365  # daily carry %
    _push(
        f"{tag} {bracket['direction'].upper()} {coin} {'✓' if ok else '✗'}",
        f"Entry={bracket['entry']:.2f} SL={bracket['sl']:.2f} TP={bracket['tp']:.2f}\n"
        f"RR={bracket['rr']:.2f} | Score={score:.0f} | Phase={bracket['phase']}\n"
        f"$={size['notional']:.0f} @{size['leverage']}× | Risk=${size['risk_usd']:.1f} "
        f"({size['risk_pct']:.2f}%)\n"
        f"24h carry cost: {carry_cost:.2f}%\n"
        f"Layers: {mults_str}",
    )

    if not ok:
        print(f"  WARN: execution failed — {result.get('error')}", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Autonomous cascade trade executor")
    ap.add_argument("--once", action="store_true", help="Run one cycle then exit (for cron)")
    ap.add_argument("--coin", default=os.environ.get("AUTO_COIN", "BTC"), help="Token to trade")
    args = ap.parse_args()

    coin    = args.coin.upper()
    dry_run = os.environ.get("AUTO_LIVE", "") != "1"
    db      = init_db()

    print(f"auto_trader | coin={coin} venue={VENUE} dry_run={dry_run} poll={POLL_S}s", flush=True)
    if dry_run:
        print("  DRY_RUN mode — set AUTO_LIVE=1 + credentials to arm live orders", flush=True)
    print(f"  DB: {DB_PATH}", flush=True)
    print(f"  STOP file: {STOP_FILE}", flush=True)

    while True:
        if os.path.exists(STOP_FILE):
            print("STOP file exists — exiting", flush=True)
            break
        try:
            _cycle(db, coin, dry_run)
        except Exception as exc:
            import traceback
            print(f"cycle error: {exc}", flush=True)
            traceback.print_exc()

        if args.once:
            break
        print(f"  sleeping {POLL_S}s…", flush=True)
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
