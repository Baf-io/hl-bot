import sqlite3, time
c = sqlite3.connect("/root/hl-bot/state/copy_bot.db"); c.row_factory = sqlite3.Row
print("seeded traders:", c.execute("select count(*) from seeded").fetchone()[0])
print("positions tracked:", c.execute("select count(*) from pos").fetchone()[0])
rows = list(c.execute("select * from copies order by id"))
print("copies:", len(rows))
for r in rows:
    age = int(time.time()) - r["ts"]
    print(f'#{r["id"]} {r["status"].upper()} {r["var"]} {r["side"]} | {r["venue"]}:{r["addr"][:10]} '
          f'risk{r["risk_pct"]*100:.2f}% ${r["notional"]:.0f} '
          f'SL{r["sl_pct"]*100:.1f}%/TP{r["tp_pct"]*100:.1f}% live={r["live"]} {age}s ago')
    print("   result:", r["result"])
