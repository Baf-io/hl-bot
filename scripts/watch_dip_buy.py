#!/usr/bin/env python3
"""
DIP-BUY SLEEVE — laddered "DCA the crash" auto-buyer on a DEDICATED sub. Never touches MAIN.

Buys SPOT HYPE (you own the coin, no funding, stakeable) with USDC parked in the sub. When HYPE
flushes below its trailing high, the ladder market-buys (marketable IOC) tranches of that powder —
deeper drop, bigger tranche — so a market-wide capitulation gets averaged into instead of dumped
all at once. Buy-and-hold: each fill pings you and STOPS (no auto-take-profit).

KNIFE GATE: a Foundation-validator undelegation (data/undeleg_active.json from watch_onchain_unlock)
means real supply may hit the book for ~7 days — a distribution dip is a knife, not a gift. While
the flag is active the ladder PAUSES (no new tranches) until it expires.

Safety:
  • Orders route to DIP_SUB via vault_address (CLAUDE.md rule #2) — MAIN is never touched.
  • SPOT = no leverage, no liquidation, no funding (knife-catch can't get you wiped or bled).
  • Tranches fire ONCE each as price descends; powder is finite, no auto-reset → can't over-buy.
  • DIP_LIVE=false (default) = PAPER: logs/ntfy what it WOULD buy, places no orders. Set true to arm.

Config (env): DIP_SUB, DIP_SPOT_PAIR(=@107 HYPE/USDC), DIP_LADDER ("drop%:frac,..."), DIP_REF_HOURS,
              DIP_SLIPPAGE, DIP_LIVE, DIP_POLL_S, DIP_GATE.
"""
import sys, os, json, time, math
sys.path.insert(0, "/root/hl-bot"); sys.path.insert(0, "/root/hl-bot/src")
import requests, eth_account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants
from loguru import logger
from config import settings
from dotenv import load_dotenv
load_dotenv("/root/hl-bot/.env")

API   = "https://api.hyperliquid.xyz/info"
SUB   = os.getenv("DIP_SUB", "").lower()
PAIR  = os.getenv("DIP_SPOT_PAIR", "@107")          # HYPE/USDC spot pair (token idx 150)
LIVE  = os.getenv("DIP_LIVE", "false").lower() == "true"
GATE  = os.getenv("DIP_GATE", "true").lower() == "true"
REF_H = float(os.getenv("DIP_REF_HOURS", "168"))    # trailing-high lookback (7d default)
POLL  = int(os.getenv("DIP_POLL_S", "30"))
SLIP  = float(os.getenv("DIP_SLIPPAGE", "0.01"))    # marketable-IOC buffer over ask
SAFETY = 0.97                                       # leave a fee/slippage buffer in powder
TOPIC = os.getenv("NTFY_TOPIC", "")
STATE = "/root/hl-bot/data/dip_buy_state.json"
GATEF = "/root/hl-bot/data/undeleg_active.json"
SZDEC = int(os.getenv("DIP_SZDEC", "2"))            # HYPE spot szDecimals

# Ladder: "drop%:fraction_of_starting_powder, ..."  default deep: -20/-30/-45/-60 @ 25/30/25/20%
LADDER = []
for part in os.getenv("DIP_LADDER", "20:0.25,30:0.30,45:0.25,60:0.20").split(","):
    d, f = part.split(":"); LADDER.append((float(d) / 100.0, float(f)))
LADDER.sort()

def post(t, **k):
    try: return requests.post(API, json={"type": t, **k}, timeout=15).json()
    except Exception as e: logger.warning(f"api {t}: {e}"); return None

def push(title, msg, tags="moneybag", prio="high"):
    if not TOPIC: logger.info(f"[ntfy] {title}: {msg}"); return
    try:
        at = title.encode("ascii", "ignore").decode().strip() or "Alert"
        requests.post(f"https://ntfy.sh/{TOPIC}", data=msg.encode(),
                      headers={"Title": at, "Priority": prio, "Tags": tags}, timeout=10)
    except Exception as e: logger.warning(f"push: {e}")

def _round_sz(sz): return round(sz, SZDEC)
def _round_px(p):
    if p <= 0: return p
    digits = 5 - int(math.floor(math.log10(abs(p)))) - 1     # 5 significant figures
    return round(p, max(0, digits))

def best_ask_bid():
    b = post("l2Book", coin=PAIR)
    if not b: return None, None
    lv = b.get("levels", [[], []])
    bid = float(lv[0][0]["px"]) if lv[0] else None
    ask = float(lv[1][0]["px"]) if lv[1] else None
    return ask, bid

def trailing_high():
    end = int(time.time() * 1000); start = end - int(REF_H * 3600 * 1000)
    c = post("candleSnapshot", req={"coin": PAIR, "interval": "1h", "startTime": start, "endTime": end})
    if not isinstance(c, list) or not c: return None
    return max(float(x["h"]) for x in c)

def spot_usdc(info):
    for b in info.spot_user_state(SUB).get("balances", []):
        if b.get("coin") == "USDC": return float(b.get("total", 0) or 0)
    return 0.0

def gate_active():
    if not GATE: return None
    try:
        g = json.load(open(GATEF))
        if int(time.time() * 1000) < g.get("until_ms", 0): return g
    except Exception: pass
    return None

def load():
    try: return json.load(open(STATE))
    except Exception: return {}
def save(d): json.dump(d, open(STATE, "w"))

def main():
    if not SUB:
        logger.error("DIP_SUB unset"); sys.exit(1)
    wallet = eth_account.Account.from_key(settings.HL_PRIVATE_KEY)
    ex   = Exchange(wallet, constants.MAINNET_API_URL, vault_address=SUB)   # trade ON the sub
    info = Info(constants.MAINNET_API_URL, skip_ws=True, timeout=15)  # bound reads: a stalled poll must raise into retry, not hang the loop

    st = load()
    fired_key = "fired_live" if LIVE else "fired_paper"
    dep_key   = "deployed_live" if LIVE else "deployed_paper"   # USD already spent on fired rungs
    st.setdefault(fired_key, [])
    st.setdefault(dep_key, 0.0)
    save(st)

    # Powder auto-scales: base = current spot USDC + USD already deployed into fired rungs.
    # Deposit more USDC → base grows → every UNFIRED rung sizes up automatically. No restart needed.
    base0 = spot_usdc(info) + st[dep_key]
    mode = "LIVE" if LIVE else "PAPER"
    logger.info(f"[dip-buy {mode}] sub={SUB[:10]}… SPOT {PAIR} | base ${base0:.2f} (auto-scales w/ deposits) | "
                f"ladder {[(f'-{int(d*100)}%', f) for d, f in LADDER]} | ref {REF_H:.0f}h high | "
                f"gate={'on' if GATE else 'off'}")
    push(f"Dip-buyer armed ({mode})",
         f"SPOT HYPE ({PAIR}) on dedicated sub. Powder ${base0:.2f} USDC (auto-scales as you add liquidity).\n"
         f"Ladder vs {REF_H:.0f}h high: " + ", ".join(f"-{int(d*100)}%→{int(f*100)}%" for d, f in LADDER) +
         f"\nKnife-gate {'ON' if GATE else 'off'}. {'PAPER — no real orders.' if not LIVE else 'LIVE.'}",
         "eyes", "default")

    while True:
        try:
            hi = trailing_high(); ask, bid = best_ask_bid()
            px = bid or ask
            if not hi or not px:
                time.sleep(POLL); continue
            drop = (hi - px) / hi
            g = gate_active()
            usdc = spot_usdc(info)
            base = usdc + st[dep_key]                  # auto-scales as USDC is deposited
            fired = set(st[fired_key])
            due = [(d, f) for d, f in LADDER if drop >= d and d not in fired]
            logger.info(f"HYPE-spot ${px:.3f} | {REF_H:.0f}h high ${hi:.3f} | drop -{drop*100:.1f}% | "
                        f"fired {len(fired)}/{len(LADDER)} | base ${base:.0f} (usdc ${usdc:.0f})" +
                        (f" | GATE active ({g['label']})" if g else ""))

            for d, f in due:
                if g:   # knife-gate
                    logger.warning(f"  -{int(d*100)}% rung due but GATE active — holding fire ({g['label']})")
                    push(f"Dip rung -{int(d*100)}% HELD (knife-gate)",
                         f"HYPE -{drop*100:.1f}% would fire the -{int(d*100)}% tranche, but a Foundation "
                         f"undelegation is active ({g['label']}) — distribution supply may hit. Paused until expiry.",
                         "no_entry", "default")
                    break
                size_usd = min(base * f, usdc * 0.99)   # rung's share of powder, capped at cash on hand
                size = _round_sz(size_usd / px)
                if size <= 0 or size_usd < 10:
                    logger.warning(f"  -{int(d*100)}% tranche ${size_usd:.2f} < $10 min / no cash — skip"); st[fired_key].append(d); save(st); continue
                if not LIVE:
                    logger.success(f"  [PAPER] would BUY {size} HYPE (${size_usd:.2f}) spot at -{drop*100:.1f}% [rung -{int(d*100)}%]")
                    push(f"[PAPER] dip rung -{int(d*100)}%", f"Would spot-buy {size} HYPE ~${size_usd:.0f} @ ${px:.3f} (-{drop*100:.1f}% vs {REF_H:.0f}h high).", "test_tube")
                    st[fired_key].append(d); st[dep_key] += size_usd; usdc -= size_usd; save(st); continue
                # LIVE — marketable IOC limit buy on spot
                lim = _round_px((ask or px) * (1 + SLIP))
                try:
                    r = ex.order(PAIR, True, size, lim, {"limit": {"tif": "Ioc"}})
                    stt = r["response"]["data"]["statuses"][0]
                    if "filled" in stt:
                        fl = stt["filled"]; avg = float(fl["avgPx"]); tot = float(fl.get("totalSz", size))
                        spent = avg * tot
                        logger.success(f"  BOUGHT {tot} HYPE @ ${avg} (rung -{int(d*100)}%, spent ${spent:.2f})")
                        push(f"BOUGHT dip -{int(d*100)}%", f"Filled {tot} HYPE spot @ ${avg} (${spent:.0f}). "
                             f"HYPE -{drop*100:.1f}% vs {REF_H:.0f}h high. Holding — your call on exit.", "white_check_mark", "high")
                        st[fired_key].append(d); st[dep_key] += spent; usdc -= spent; save(st)
                    else:
                        logger.error(f"  spot IOC not filled: {stt}")
                except Exception as e:
                    logger.error(f"  spot order EXC: {e}")
            save(st)
        except Exception as e:
            logger.error(f"loop error: {e}")
        time.sleep(POLL)

if __name__ == "__main__":
    main()
