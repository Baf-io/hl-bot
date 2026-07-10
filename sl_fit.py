#!/usr/bin/env python3
"""
sl_fit — is a flat 3% SL playable for our vetted traders? Pull each CLEAN trader's real
round-trips, compute the UNDERLYING % move at exit per trade (signed by direction), and
look at where they actually CUT LOSERS vs take WINS. A copy SL should sit near the trader's
own loss-exit distance — too tight stops us out of trades they recover; too wide bleeds more
than they do. Recommends a per-trader SL from the loss distribution.
"""
import sys, json, statistics as st
sys.path.insert(0, "/root/hl-bot/venues")
from ostium import OstiumAdapter

DB = "/root/hl-bot/research/copyable_db.jsonl"
FLAT_SL = 0.03


def trips_from_fills(fills):
    """Pair open->close per coin (FIFO), return list of signed returns (frac)."""
    from collections import defaultdict, deque
    stacks = defaultdict(deque); rets = []
    for f in fills:
        coin = f["coin"]; px = f["px"]
        if f["closedPnl"] == 0 and f.get("side"):     # treat as an open leg
            stacks[coin].append((px, f["side"]))
        else:                                          # close leg
            if stacks[coin]:
                opx, oside = stacks[coin].popleft()
                if opx > 0:
                    ret = (px - opx) / opx if oside == "B" else (opx - px) / opx
                    rets.append((ret, f["closedPnl"]))
    return rets


def main():
    cands = [json.loads(l) for l in open(DB) if l.strip()
             if json.loads(l).get("venue") == "ostium"]
    cands = sorted(cands, key=lambda r: -(r.get("cscore") or 0))[:10]
    g = OstiumAdapter()
    print(f"{'trader':<13}{'tier':<10}{'losses':>7}{'medLoss%':>9}{'p75Loss%':>9}{'p90Loss%':>9}"
          f"{'medWin%':>8}{'>3%loss':>8}  recSL")
    for cand in cands:
        addr = cand["addr"]
        try:
            rets = trips_from_fills(g.get_fills(addr))
        except Exception as e:
            print(addr[:12], "err", e); continue
        if not rets:
            continue
        losses = [abs(r) for r, p in rets if r < 0]
        wins = [r for r, p in rets if r > 0]
        if len(losses) < 5:
            continue
        med_l = st.median(losses); p75 = sorted(losses)[int(.75*len(losses))]
        p90 = sorted(losses)[min(len(losses)-1, int(.90*len(losses)))]
        med_w = st.median(wins) if wins else 0
        over3 = sum(1 for x in losses if x > FLAT_SL) / len(losses)
        rec = round(max(med_l, p75) * 1.0, 4)         # SL ~ their p75 loss-exit
        print(f"{addr[:12]:<13}{cand.get('tier','?'):<10}{len(losses):>7}"
              f"{med_l*100:>8.2f}%{p75*100:>8.2f}%{p90*100:>8.2f}%{med_w*100:>7.2f}%"
              f"{over3*100:>7.0f}%  {rec*100:.1f}%")
    print(f"\nflat SL = {FLAT_SL*100:.0f}%. If medLoss% << 3% -> 3% is TOO WIDE (we bleed more "
          f"than they do). If many losses >3% or winners are volatile -> 3% may stop us out of "
          f"their recoveries. recSL = per-trader p75 loss-exit (mirror their real risk).")


if __name__ == "__main__":
    main()
