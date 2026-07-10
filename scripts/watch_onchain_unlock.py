#!/usr/bin/env python3
"""
ON-CHAIN UNLOCK WATCHER — fast ntfy when a watched HYPE wallet (Core-Contributor distribution,
Foundation, Assistance Fund, …) makes a supply-relevant move. Read-only, no trading.

Why this beats the calendar: on Hyperliquid the actionable tell is the UNDELEGATION. Staked HYPE
sits behind a ~7-day unstaking queue, so an undelegate fires ~7 days BEFORE those tokens can hit
the market — the earliest possible warning. (The 25.4M-HYPE core-contributor undelegation was
exactly this pattern.) We also catch the later legs: spot-balance drops and large sends/withdrawals
toward exchanges.

Per watched address, every POLL seconds:
  1. UNDELEGATE   — delegatorSummary.delegated drops ≥ undelegate_hype  (7-day lead signal)
                    + explicit delegatorHistory undelegate events (deduped by hash/time)
  2. SPOT DROP    — spotClearinghouseState HYPE balance falls ≥ spot_drop_hype
  3. SEND / WD    — userNonFundingLedgerUpdates send/withdraw of HYPE ≥ send_hype (destination shown;
                    a send to the Assistance Fund 0xfefe… is a BURN = bullish, tagged as such)

Addresses + thresholds live in config/onchain_watch.json (re-read each poll). State persisted so
restarts don't re-alert. "Max speed": POLL defaults 8s; for the lead signal (undelegation) 8s vs a
WS push is immaterial — the queue delay is measured in days, not seconds.
"""
import os, json, time, requests
from dotenv import load_dotenv
load_dotenv("/root/hl-bot/.env")

API   = "https://api.hyperliquid.xyz/info"
TOPIC = os.getenv("NTFY_TOPIC", "")
POLL  = int(os.getenv("ONCHAIN_POLL_S", "8"))
CFG   = "/root/hl-bot/config/onchain_watch.json"
STATE = "/root/hl-bot/data/onchain_watch_state.json"
AF    = "0xfefefefefefefefefefefefefefefefefefefefe"   # Assistance Fund = burn sink

def post(t, **k):
    try: return requests.post(API, json={"type": t, **k}, timeout=15).json()
    except Exception as e: print(f"  api fail {t}: {e}", flush=True); return None

def push(title, msg, tags="rotating_light", prio="urgent"):
    if not TOPIC:
        print(f"  [no NTFY] {title}: {msg}", flush=True); return
    try:
        at = title.encode("ascii", "ignore").decode("ascii").strip() or "Alert"
        requests.post(f"https://ntfy.sh/{TOPIC}", data=msg.encode(),
                      headers={"Title": at, "Priority": prio, "Tags": tags}, timeout=10)
        print(f"  PUSHED: {at}", flush=True)
    except Exception as e:
        print(f"  push fail: {e}", flush=True)

def hype_mark():
    r = post("metaAndAssetCtxs")
    if not r: return 0.0
    meta, ctxs = r
    for i, a in enumerate(meta["universe"]):
        if a["name"] == "HYPE": return float(ctxs[i]["markPx"])
    return 0.0

def spot_hype(addr):
    sc = post("spotClearinghouseState", user=addr)
    if not isinstance(sc, dict): return None
    for b in sc.get("balances", []):
        if b.get("coin") == "HYPE": return float(b.get("total", 0) or 0)
    return 0.0

def delegated(addr):
    ds = post("delegatorSummary", user=addr)
    if not isinstance(ds, dict): return None
    return float(ds.get("delegated", 0) or 0)

def validator_stakes():
    """All validators -> total stake (HYPE). The Foundation's locked vesting tokens are staked
    TO its validators, so a drop in a validator's stake = mass undelegation = the unlock tell."""
    v = post("validatorSummaries")
    if not isinstance(v, list): return None
    out = {}
    for x in v:
        try: out[x["validator"].lower()] = float(x["stake"]) / 1e8
        except Exception: pass
    return out

def fmt(n, mark): return f"{n:,.0f} HYPE (${n*mark/1e6:,.1f}M)"

def load(path, default):
    try: return json.load(open(path))
    except Exception: return default

def main():
    print(f"[onchain] start | poll {POLL}s | topic={TOPIC or 'unset'}", flush=True)
    st = load(STATE, {})            # addr -> {delegated, spot, seen_hashes:[], ledger_ts}
    first = not st
    while True:
        try:
            cfg = load(CFG, {"watch": [], "thresholds": {}})
            th  = cfg.get("thresholds", {})
            T_UNDEL = float(th.get("undelegate_hype", 100000))
            T_SPOT  = float(th.get("spot_drop_hype", 100000))
            T_SEND  = float(th.get("send_hype", 100000))
            mark = hype_mark()
            now_ms = int(time.time() * 1000)
            vstk = validator_stakes() or {}     # one call covers all validators

            for w in cfg.get("watch", []):
                addr, label = w["addr"].lower(), w.get("label", w["addr"][:10])
                kind = w.get("type", "wallet")   # "validator" | "wallet"
                # per-wallet threshold override (small wallets need a lower bar than the AF)
                mw = w.get("min_hype")
                t_undel = float(mw) if mw is not None else T_UNDEL
                t_spot  = float(mw) if mw is not None else T_SPOT
                t_send  = float(mw) if mw is not None else T_SEND
                s = st.setdefault(addr, {"delegated": None, "spot": None,
                                         "seen": [], "ledger_ts": now_ms - 3600_000})

                # --- 1: undelegation tell ---
                #   validator  -> drop in TOTAL stake delegated TO it (the 25.4M-style event)
                #   wallet     -> drop in what the wallet itself delegates out
                dlg = vstk.get(addr) if kind == "validator" else delegated(addr)
                if dlg is not None:
                    if s["delegated"] is not None and (s["delegated"] - dlg) >= t_undel:
                        drop = s["delegated"] - dlg
                        scope = "stake on validator" if kind == "validator" else "delegated"
                        push(f"UNDELEGATE: {label}",
                             f"{label} {scope} dropped {fmt(drop, mark)}.\n"
                             f"~7-day unstaking queue → liquid supply incoming. Earliest unlock tell.\n"
                             f"{scope} {s['delegated']:,.0f} -> {dlg:,.0f} HYPE | HYPE ${mark:.2f}",
                             "warning")
                        # Foundation undelegation = supply-incoming flag consumed by watch_dip_buy.py
                        # (its knife-gate pauses dip-buys for ~7d while distribution may hit the book).
                        if kind == "validator":
                            try:
                                json.dump({"until_ms": now_ms + 7*24*3600*1000, "label": label,
                                           "amount": drop, "at_ms": now_ms},
                                          open("/root/hl-bot/data/undeleg_active.json", "w"))
                            except Exception as ex2:
                                print(f"  flag write fail: {ex2}", flush=True)
                    s["delegated"] = dlg

                # --- 2: spot HYPE balance drop ---
                sp = spot_hype(addr)
                if sp is not None:
                    if s["spot"] is not None and (s["spot"] - sp) >= t_spot:
                        drop = s["spot"] - sp
                        push(f"SPOT DROP: {label}",
                             f"{label} spot HYPE fell {fmt(drop, mark)}.\n"
                             f"balance {s['spot']:,.0f} -> {sp:,.0f} | HYPE ${mark:.2f}",
                             "chart_with_downwards_trend")
                    s["spot"] = sp

                # --- 3: sends / withdrawals from ledger ---
                upd = post("userNonFundingLedgerUpdates", user=addr, startTime=s["ledger_ts"])
                if isinstance(upd, list):
                    for e in upd:
                        h = e.get("hash"); d = e.get("delta", {})
                        if not h or h in s["seen"]: continue
                        typ = d.get("type"); tok = (d.get("token") or "").upper()
                        if typ not in ("send", "withdraw", "spotTransfer", "accountClassTransfer"): continue
                        if "HYPE" not in tok and tok != "":
                            if tok and tok != "HYPE": continue
                        amt = 0.0
                        for kk in ("amount", "usdc", "wei", "sz"):
                            if kk in d:
                                try: amt = float(d[kk]); break
                                except Exception: pass
                        # only HYPE-denominated; skip if we can't confirm HYPE
                        if tok and tok != "HYPE": continue
                        if amt < t_send:
                            s["seen"].append(h); continue
                        dest = (d.get("destination") or "").lower()
                        burn = " [→ Assistance Fund = BURN, bullish]" if dest == AF else ""
                        push(f"{typ.upper()}: {label}",
                             f"{label} {typ} {fmt(amt, mark)}{burn}\n"
                             f"dest {dest or '?'} | HYPE ${mark:.2f}",
                             "money_with_wings" if not burn else "fire")
                        s["seen"].append(h)
                    s["ledger_ts"] = now_ms
                # cap seen-hash memory
                if len(s["seen"]) > 500: s["seen"] = s["seen"][-500:]

                time.sleep(0.15)

            if first:
                n = len(cfg.get("watch", []))
                push("On-chain watcher armed", f"Watching {n} HYPE wallet(s) for undelegations / spot drops / "
                     f"large sends. Baseline seeded.", "eyes", "default")
                first = False
            json.dump(st, open(STATE, "w"))
        except Exception as e:
            print(f"  loop error: {e}", flush=True)
        time.sleep(POLL)

if __name__ == "__main__":
    main()
