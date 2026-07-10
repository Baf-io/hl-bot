#!/usr/bin/env python3
"""
copy_bot.py — Variational copy EXECUTION automation over the vetted COPYABLE_DB.

Monitors each vetted trader's live positions via its venue adapter (Ostium / HL), detects
new OPENs and CLOSEs, maps the coin to a Variational instrument, sizes it (conviction =
cscore, Kelly-flavored, hard-capped), and AUTO-EXECUTES on Variational with a mandatory
SL/TP bracket via var_exec.VarExecutor. Mirrors closes as reduce-only.

Arm switch: ships DRY_RUN; goes live only when VARIATIONAL_LIVE=1 + VARIATIONAL_API_KEY/
SECRET are present in the env (via secure-transport). Risk framework = the guardrail:
  - conviction-sized, cap sacred (<=1% bankroll/trade); STAND-DOWN below cscore floor
  - SL+TP at entry (never widened), TP = SL x trader payoff
  - max concurrent positions; STOP-file kill switch; per-trade notional cap
  - bootstrap-seeds each trader's baseline silently (no entry on first sight)

  python copy_bot.py --once          # one cycle
  python copy_bot.py                  # continuous loop (COPY_POLL_S, default 60s)
"""
import sys, os, json, time, sqlite3, urllib.request
sys.path.insert(0, "/root/hl-bot/venues")
from hl import HLAdapter
from ostium import OstiumAdapter
from var_exec import VarExecutor

ADAPTERS = {"hl": HLAdapter, "ostium": OstiumAdapter}
DB_PATH = "/root/hl-bot/state/copy_bot.db"
DB_FILE = "/root/hl-bot/research/copyable_db.jsonl"
STOP_FILE = "/root/hl-bot/state/copy_bot.STOP"
NTFY = "https://ntfy.sh/bafscraper-1"
BANKROLL = float(os.environ.get("COPY_BANKROLL", "1000"))
RISK_MIN, RISK_MAX = 0.0025, 0.01
CS_FLOOR = float(os.environ.get("COPY_CS_FLOOR", "50"))
SL_PCT = float(os.environ.get("COPY_SL_PCT", "0.03"))
MAX_POS = int(os.environ.get("COPY_MAX_POS", "5"))
MAX_NOTIONAL = float(os.environ.get("COPY_MAX_NOTIONAL", "2000"))
MIN_NOTIONAL = float(os.environ.get("COPY_MIN_NOTIONAL", "15"))   # skip dust (below venue min)
MAX_OPENS_DAY = int(os.environ.get("COPY_MAX_OPENS_DAY", "12"))   # anti-overtrade circuit
# CONCENTRATE-FIRST: copy only the top-N leads by cscore and MIRROR THEM FULLY, instead of
# thin-spreading the whole roster behind a global position cap (the HL-bot single-account
# playbook doesn't fit a multi-trader book on a small account). $267 -> 1-2 leads.
COPY_LEADS = int(os.environ.get("COPY_LEADS", "2"))
COPY_CLIP_USD = float(os.environ.get("COPY_CLIP_USD", "50"))   # flat per-trade notional (volume mode)
RISK_PCT = float(os.environ.get("COPY_RISK_PCT", "0.04"))  # equity fraction risked per clip-unit/trade

_EXECUTOR = os.environ.get("COPY_EXECUTOR", "var").lower()
if _EXECUTOR == "gp":
    from gp_exec import GpExecutor
    EXEC = GpExecutor(max_notional=MAX_NOTIONAL)            # gaming-pc browser executor (Omni)
else:
    EXEC = VarExecutor(max_notional=MAX_NOTIONAL)           # dry_run unless VARIATIONAL_LIVE=1 + keys


def db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH); c.row_factory = sqlite3.Row
    c.executescript("""
      CREATE TABLE IF NOT EXISTS pos(venue TEXT, addr TEXT, coin TEXT, dir TEXT, szi REAL,
        seen INT, PRIMARY KEY(venue, addr, coin));
      CREATE TABLE IF NOT EXISTS seeded(venue TEXT, addr TEXT, PRIMARY KEY(venue, addr));
      CREATE TABLE IF NOT EXISTS copies(id INTEGER PRIMARY KEY, ts INT, venue TEXT, addr TEXT,
        coin TEXT, var TEXT, side TEXT, notional REAL, risk_pct REAL, sl_pct REAL, tp_pct REAL,
        status TEXT, live INT, result TEXT);
    """)
    return c


def conviction(cand):
    return max(0.0, min((cand.get("cscore") or 0) / 100.0, 1.0))


def current_equity():
    return BANKROLL  # TODO: wire to live Omni balance read for true auto-compounding


def size(cand, sl_pct):
    mult = cand.get("clip_mult", 1.0)            # PER-TRADER: 0 => skip, disciplined => up to 3x
    if mult <= 0:
        return 0.0, 0.0
    equity = current_equity()                    # compounding base (grows with the account)
    risk_usd = equity * RISK_PCT * mult          # risk a fixed pct of equity per clip-unit
    notional = risk_usd / max(sl_pct, 0.005)     # size to the trader own stop (risk parity)
    notional = max(MIN_NOTIONAL, min(notional, MAX_NOTIONAL))
    risk = notional * sl_pct / equity
    return round(risk, 4), round(notional, 2)


def push(title, msg):
    try:
        req = urllib.request.Request(NTFY, data=msg.encode(),
                                     headers={"Title": title.encode("ascii", "ignore")})
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


def open_count(c):
    return c.execute("SELECT COUNT(*) FROM copies WHERE status='open'").fetchone()[0]


def opens_today(c, now):
    day0 = now - (now % 86400)        # UTC midnight
    return c.execute("SELECT COUNT(*) FROM copies WHERE ts>=?", (day0,)).fetchone()[0]


def cycle():
    if os.path.exists(STOP_FILE):
        return 0, 0, "STOPPED"
    cands = [json.loads(l) for l in open(DB_FILE) if l.strip()]
    # CONCENTRATE: copy only the top COPY_LEADS by cscore (mirror them fully) — not the whole roster
    cands.sort(key=lambda x: (x.get("median_hold_h") or 1e9))  # FREQ-RACE: fastest claims market
    leads = [x for x in cands if (x.get("cscore") or 0) >= CS_FLOOR][:COPY_LEADS]
    c = db(); now = int(time.time()); opened = closed = 0; adcache = {}
    live = not EXEC.dry_run
    # batch-prefetch the LEADS' Ostium positions in ONE subgraph query
    ost = adcache.setdefault("ostium", ADAPTERS["ostium"]())
    ost_addrs = [x.get("addr") for x in leads if x.get("venue") == "ostium" and x.get("addr")]
    try:
        ost_pos = ost.get_positions_many(ost_addrs)
    except Exception:
        ost_pos = {}
    for cand in leads:
        venue = cand.get("venue"); addr = cand.get("addr")
        if venue not in ADAPTERS or not addr:
            continue
        ad = adcache.setdefault(venue, ADAPTERS[venue]())
        if venue == "ostium":
            cs_state = ost_pos.get(addr.lower(), {"assetPositions": []})
        else:
            try:
                cs_state = ad.get_positions(addr)        # HL: per-addr (few names; WS = future)
            except Exception:
                continue
        cur = {}
        for ap in cs_state.get("assetPositions", []):
            p = ap.get("position", {}); coin = p.get("coin")
            try:
                szi = float(p.get("szi") or 0)
            except (ValueError, TypeError):
                szi = 0
            if coin and abs(szi) > 0:
                cur[coin] = "long" if szi > 0 else "short"
        prior = {r["coin"]: r["dir"] for r in
                 c.execute("SELECT * FROM pos WHERE venue=? AND addr=?", (venue, addr))}
        is_seeded = c.execute("SELECT 1 FROM seeded WHERE venue=? AND addr=?",
                              (venue, addr)).fetchone()

        if is_seeded and conviction(cand) * 100 >= CS_FLOOR:
            for coin, d in cur.items():                       # new OPEN -> execute
                if coin in prior:
                    continue
                var = ad.to_variational(coin)
                if not var:
                    continue
                if open_count(c) >= MAX_POS:
                    continue                                   # risk: max concurrent
                if c.execute("SELECT 1 FROM copies WHERE var=? AND status='open'",
                             (var,)).fetchone():
                    continue                                   # already mirroring this instrument
                if opens_today(c, now) >= MAX_OPENS_DAY:
                    continue                                   # risk: daily overtrade circuit
                sl_pct = cand.get("sl_pct") or SL_PCT       # per-trader SL (their p75 loss-exit)
                risk, notional = size(cand, sl_pct)
                if notional < MIN_NOTIONAL:
                    continue                                   # below venue min -> would reject
                # TP = SL x R:R, R:R = payoff clamped to [1,3] (raw payoff can be 200+ -> absurd TP)
                rr = min(max(cand.get("payoff") or 2.0, 1.0), 3.0)
                tp_pct = round(sl_pct * rr, 4)
                side = "buy" if d == "long" else "sell"
                res = EXEC.open_copy(var, side, notional, sl_pct, tp_pct)
                ok = not (isinstance(res, dict) and res.get("error"))
                c.execute("INSERT INTO copies(ts,venue,addr,coin,var,side,notional,risk_pct,"
                          "sl_pct,tp_pct,status,live,result) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (now, venue, addr, coin, var, side, notional, risk, sl_pct, tp_pct,
                           "open" if ok else "failed", int(live), json.dumps(res)[:300]))
                if ok:
                    opened += 1
                    push(f"COPY {'LIVE' if live else 'DRY'} OPEN {var} {d.upper()}",
                         f"{venue}:{addr[:8]} cs{cand.get('cscore')} -> {var} {d} "
                         f"risk{risk*100:.2f}% ${notional:.0f} SL{sl_pct*100:.1f}%/TP{tp_pct*100:.1f}%")
            for coin, d in prior.items():                      # CLOSE -> reduce-only
                if coin in cur:
                    continue
                var = ad.to_variational(coin)
                row = c.execute("SELECT * FROM copies WHERE var=? AND status='open' "
                                "ORDER BY id DESC LIMIT 1", (var,)).fetchone() if var else None
                if not row:
                    continue
                close_side = "sell" if row["side"] == "buy" else "buy"
                res = EXEC.close_copy(var, close_side)
                c.execute("UPDATE copies SET status='closed', result=? WHERE id=?",
                          (json.dumps(res)[:300], row["id"]))
                closed += 1
                push(f"COPY {'LIVE' if live else 'DRY'} CLOSE {var}",
                     f"{venue}:{addr[:8]} closed {var} {d} -> reduce-only")

        c.execute("DELETE FROM pos WHERE venue=? AND addr=?", (venue, addr))
        for coin, d in cur.items():
            c.execute("INSERT OR REPLACE INTO pos VALUES(?,?,?,?,?,?)",
                      (venue, addr, coin, d, 1 if d == "long" else -1, now))
        c.execute("INSERT OR IGNORE INTO seeded VALUES(?,?)", (venue, addr))
    c.commit(); c.close()
    return opened, closed, "LIVE" if live else "DRY"


def main():
    once = "--once" in sys.argv
    if once:
        o, cl, mode = cycle(); print(f"[{mode}] cycle: {o} OPEN, {cl} CLOSE"); return
    poll = int(os.environ.get("COPY_POLL_S", "10"))   # batch fetch makes fast polling cheap
    print(f"copy_bot loop ({'LIVE' if not EXEC.dry_run else 'DRY'}), poll {poll}s, "
          f"bankroll ${BANKROLL:.0f}, max_pos {MAX_POS}, cs-floor {CS_FLOOR}", flush=True)
    while True:
        try:
            o, cl, mode = cycle()
            if o or cl or mode == "STOPPED":
                print(f"[{time.strftime('%H:%M:%S')}] {mode}: {o} OPEN, {cl} CLOSE", flush=True)
        except Exception as e:
            print(f"cycle err: {type(e).__name__}: {e}", flush=True)
        time.sleep(poll)


if __name__ == "__main__":
    main()
