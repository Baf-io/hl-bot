import os, time
f="/root/hl-bot/venues/gp_exec.py"
s=open(f).read()
old='''        self.dry_run = dry_run
        try:
            h = self._req("GET", "/health", timeout=5)
            if isinstance(h, dict) and "dry_run" in h:
                self.dry_run = bool(h["dry_run"])
            else:
                self.dry_run = True
        except Exception:
            self.dry_run = True'''
new='''        self.dry_run = dry_run
        ok = False
        for _attempt in range(3):
            h = self._req("GET", "/health", timeout=20)
            if isinstance(h, dict) and "dry_run" in h:
                self.dry_run = bool(h["dry_run"]); ok = True
                break
        if not ok:
            self.dry_run = True   # fail safe: couldn't confirm arm state -> stay dry'''
if new.split("\n")[1].strip() in s:
    print("already hardened")
elif old in s:
    os.system(f"cp {f} {f}.bak-health-{int(time.time())}")
    open(f,"w").write(s.replace(old,new)); print("health-read HARDENED (3x retry, 20s)")
else:
    print("ANCHOR NOT FOUND - aborting (no change)")
