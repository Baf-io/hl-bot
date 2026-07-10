#!/usr/bin/env python3
"""
exec_watchdog — guards the LIVE Variational copy bot. Polls the gaming-pc executor /health;
if it goes unhealthy WHILE a live copy position is open (-> bot fails safe to DRY -> position
UNMANAGED), fires an urgent ntfy alert. Also alerts on plain executor-down (no open pos) and
on recovery (reminding to restart copy-trade, since GpExecutor freezes dry_run at startup).
READ-ONLY: never places/cancels orders. Token read from copy.env (kept out of this file).
"""
import json, time, sqlite3, urllib.request

ENV = "/root/hl-bot/state/copy.env"
HEALTH = None; TOK = ""
for l in open(ENV):
    if l.startswith("GP_EXEC_URL="): HEALTH = l.strip().split("=", 1)[1].rstrip("/") + "/health"
    if l.startswith("GP_EXEC_TOKEN="): TOK = l.strip().split("=", 1)[1]
HEALTH = HEALTH or "http://100.123.223.76:8791/health"
DB = "/root/hl-bot/state/copy_bot.db"
NTFY = "https://ntfy.sh/bafscraper-1"
POLL = 20
REALERT = 600   # re-nag every 10 min while still down

def health():
    try:
        req = urllib.request.Request(HEALTH, headers={"Authorization": "Bearer %s" % TOK})
        return json.load(urllib.request.urlopen(req, timeout=18))
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:60])}

def open_positions():
    try:
        c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
        rows = c.execute("SELECT coin,var,side,notional FROM copies WHERE status='open'").fetchall()
        c.close(); return rows
    except Exception:
        return []

def push(title, msg, prio="default", tags=""):
    try:
        req = urllib.request.Request(NTFY, data=msg.encode(),
            headers={"Title": title.encode("ascii", "ignore"), "Priority": prio, "Tags": tags})
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass

print("exec_watchdog up: %s every %ds" % (HEALTH, POLL), flush=True)
alerted = False; last = 0.0
while True:
    h = health(); now = time.time()
    armed = bool(h.get("ok")) and bool(h.get("armed")) and not h.get("dry_run", True)
    pos = open_positions()
    if not armed:
        if not alerted or (now - last > REALERT):
            err = h.get("error") or ("dry_run" if h.get("dry_run") else "not-armed/page-lost")
            if pos:
                book = ", ".join("%s %s $%.0f" % (p["var"] or p["coin"], p["side"], p["notional"] or 0) for p in pos)
                push("EXEC DOWN + %d OPEN POS" % len(pos),
                     "Variational executor UNHEALTHY (%s) while %d copy position(s) OPEN -> bot is DRY, positions UNMANAGED.\nBook: %s\nFix: open omni.variational.io/perpetual/HYPE in Browser-2, then restart copy-trade.service." % (err, len(pos), book),
                     "urgent", "rotating_light")
            else:
                push("exec down (flat, safe)",
                     "Variational executor unhealthy (%s). No open positions so nothing at risk, but bot won't copy until fixed (navigate browser back + restart copy-trade)." % err,
                     "high", "warning")
            alerted = True; last = now
            print("[%s] DOWN armed=%s pos=%d err=%s" % (time.strftime("%H:%M:%S"), armed, len(pos), h.get("error")), flush=True)
    else:
        if alerted:
            push("exec recovered", "Variational executor ARMED again. NOTE: copy-trade is still DRY (froze at startup) — restart copy-trade.service to resume LIVE.", "high", "white_check_mark")
            print("[%s] recovered" % time.strftime("%H:%M:%S"), flush=True)
        alerted = False
    time.sleep(POLL)
