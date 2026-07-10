import json, os, time
f="/root/hl-bot/copy_bot.py"
s=open(f).read()
anchor='                         f"risk{risk*100:.2f}% ${notional:.0f} SL{sl_pct*100:.1f}%/TP{tp_pct*100:.1f}%")\n'
elifb=("                elif live:\n"
"                    flat = EXEC.close_copy(var, \"sell\" if side == \"buy\" else \"buy\")\n"
"                    c.execute(\"UPDATE copies SET status='flattened', result=? WHERE id=last_insert_rowid()\",\n"
"                              (json.dumps({\"open_fail\": res, \"flatten\": flat})[:300],))\n"
"                    push(\"COPY LIVE OPEN-FAIL FLATTEN \" + var, venue + \":\" + addr[:8] + \" \" + var + \" open failed; sent reduce-only flatten. CHECK OMNI.\")\n")
if "elif live:" in s:
    print("safety-net ALREADY present")
else:
    assert s.count(anchor)==1, "anchor count %d"%s.count(anchor)
    os.system("cp %s %s.bak-safetynet-%d"%(f,f,int(time.time())))
    open(f,"w").write(s.replace(anchor, anchor+elifb))
    print("safety-net PATCHED")
# enable 0xd1216b0e (backtest +35%) clip 0.0 -> 1.0
R="/root/hl-bot/research/copyable_db.jsonl"
rows=[json.loads(l) for l in open(R) if l.strip()]; ch=0
for r in rows:
    if r["addr"].lower().startswith("0xd1216b0e") and (r.get("clip_mult") or 0)==0.0:
        r["clip_mult"]=1.0; ch+=1
if ch:
    tmp=R+".ctmp"; open(tmp,"w").write("".join(json.dumps(r)+"\n" for r in rows)); os.replace(tmp,R)
print("clip-enabled rows:",ch,"| roster size:",len(rows))
