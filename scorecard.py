#!/usr/bin/env python3
"""Per-trader copy scorecard. AUTO-RENEWS: any trader that has copies (or is in the roster)
appears automatically — no hardcoded list. Run anytime: ssh lxc 'python3 /root/hl-bot/scorecard.py'

Shows per trader: copies opened / still-open / closed, notional traded, and (once the realized-PnL
capture is wired -> a `pnl` column on copies) realized PnL + our-copy win-rate. Sorts by realized
PnL when available, else by activity. Cross-references the roster for cscore/tier/clip_mult."""
import json
import sqlite3
from collections import defaultdict

ROSTER = "/root/hl-bot/research/copyable_db.jsonl"
DB = "/root/hl-bot/state/copy_bot.db"

roster = {}
for ln in open(ROSTER):
    if ln.strip():
        d = json.loads(ln)
        roster[d["addr"].lower()] = d

c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
cols = [r[1] for r in c.execute("PRAGMA table_info(copies)")]
hp = "pnl" in cols
sel = "lower(addr), coin, status, notional" + (", pnl" if hp else "")
rows = c.execute(f"SELECT {sel} FROM copies").fetchall()

agg = defaultdict(lambda: {"n": 0, "open": 0, "closed": 0, "failed": 0, "notl": 0.0,
                           "pnl": 0.0, "wins": 0, "losses": 0, "coins": set()})
for r in rows:
    a = agg[r[0]]
    a["n"] += 1
    a["notl"] += (r[3] or 0)
    a["coins"].add(r[1])
    a[r[2]] = a.get(r[2], 0) + 1
    if hp and r[2] == "closed" and r[4] is not None:
        a["pnl"] += r[4]
        a["wins"] += 1 if r[4] > 0 else 0
        a["losses"] += 1 if r[4] < 0 else 0

# auto-renew: every trader with copies, plus roster traders that haven't fired yet
for addr in roster:
    agg.setdefault(addr, agg.default_factory())

order = sorted(agg.items(), key=lambda kv: (-kv[1]["pnl"] if hp else 0, -kv[1]["n"]))
print(f"{'addr':9} {'tier':9} {'cs':>3} {'mult':>4} {'copies':>6} {'open':>4} {'closed':>6} "
      f"{'notl$':>7} {'pnl$':>8} {'ourWR':>6}  markets")
tot_pnl = tot_n = 0
for addr, a in order:
    r = roster.get(addr, {})
    closed = a.get("closed", 0)
    wr = f"{100*a['wins']/closed:.0f}%" if (hp and closed) else "-"
    pnl = f"{a['pnl']:+.2f}" if hp else "-"
    tot_pnl += a["pnl"]
    tot_n += a["n"]
    if a["n"] == 0:
        continue
    print(f"{addr[:8]:9} {str(r.get('tier','?')):9} {r.get('cscore',0):3.0f} "
          f"{r.get('clip_mult',1):4.1f} {a['n']:6} {a.get('open',0):4} {closed:6} "
          f"{a['notl']:7.0f} {pnl:>8} {wr:>6}  {','.join(sorted(a['coins']))[:24]}")
print(f"\ntraders-with-copies: {sum(1 for _,a in agg.items() if a['n']>0)} | "
      f"total copies: {tot_n} | roster size: {len(roster)} | "
      f"realized PnL: {('$%.2f' % tot_pnl) if hp else 'PENDING capture (no pnl column yet)'}")
if not hp:
    print("NOTE: realized-PnL capture not wired yet -> add Omni-history reader next; this fills in"
          " automatically once the copies table has a `pnl` column.")
