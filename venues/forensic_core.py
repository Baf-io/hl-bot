#!/usr/bin/env python3
"""
forensic_core — venue-AGNOSTIC port of scripts/trust_forensic.py:forensic(), decoupled
from HL fetching so ANY venue can feed it. Produces the SAME metrics dict that the live
trust_forensic.gates()/warns()/cscore() consume, so verdicts reproduce the framework.

Input contract (each venue adapter normalizes INTO this):
  fills: list of dicts, HL schema —
    {coin:str, side:'B'|'A', sz:float|str, px:float|str, time:int(ms),
     closedPnl:float|str, fee:float|str, crossed:bool|None}
  cs:   clearinghouseState-shaped open positions —
    {assetPositions:[{position:{szi, coin, leverage:{value}, unrealizedPnl, entryPx}}]}

gates() uses ONLY metrics this reproduces EXACTLY (concentration, maxdd_ratio,
worst_day_ratio, avg_down_ratio, adds, active_days, span, recency_d, payoff, paper_drag).
sharpe/pos_day_ratio feed cscore (ranking only) and are best-effort — they never change
the CLEAN/WATCH/REJECT verdict, which is what the acceptance test pins.
"""
import datetime as dt, statistics as st
from collections import defaultdict

EPS = 1e-9


def trade_geometry(fills):
    """Per-trade UNDERLYING %-move distribution (signed by direction) -> where a trader
    takes WINS vs cuts LOSSES. Pairs open->close per coin FIFO. Drives per-trader SL
    (p75 loss-exit) + the friction gate (median win must clear lag+fees). Venue-agnostic:
    open leg = closedPnl 0, close leg = nonzero pnl."""
    from collections import defaultdict, deque
    stacks = defaultdict(deque); rets = []
    for f in sorted((x for x in fills if x.get("coin")), key=lambda x: int(x["time"])):
        coin = f["coin"]
        try:
            px = float(f.get("px") or 0)
        except (ValueError, TypeError):
            continue
        if px <= 0:
            continue
        if float(f.get("closedPnl", 0) or 0) == 0:
            stacks[coin].append((px, f.get("side")))
        elif stacks[coin]:
            opx, oside = stacks[coin].popleft()
            rets.append((px - opx) / opx if oside == "B" else (opx - px) / opx)
    if len(rets) < 8:
        return None
    losses = [abs(r) for r in rets if r < 0]; wins = [r for r in rets if r > 0]

    def pct(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(p / 100 * len(xs)))] if xs else 0.0
    return {"median_win_pct": round(st.median(wins), 5) if wins else 0.0,
            "median_loss_pct": round(st.median(losses), 5) if losses else 0.0,
            "p75_loss_pct": round(pct(losses, 75), 5),
            "n_wins": len(wins), "n_losses": len(losses)}


def metrics_from_fills(fills, cs, now_ms):
    fl = sorted((f for f in fills if f.get("coin")), key=lambda x: int(x["time"]))
    if len(fl) < 30:
        return None
    span_d = (int(fl[-1]["time"]) - int(fl[0]["time"])) / 86400000 or 1
    nets = defaultdict(float); avg = defaultdict(float); seg = defaultdict(float)
    closes = []; adds = 0; adds_down = 0; crossed = 0; maker = 0
    daily = defaultdict(float); durations = defaultdict(list); opens_t = {}
    hours = set(); overnight = 0; weekend = 0; last_t = None; gaps = []; max_gap = 0.0

    for f in fl:
        c = f["coin"]; sz = abs(float(f["sz"])); px = float(f["px"])
        d = sz if f["side"] == "B" else -sz
        t = int(f["time"]); D = dt.datetime.fromtimestamp(t / 1000, dt.UTC)
        cr = f.get("crossed")
        if cr is True: crossed += 1
        elif cr is False: maker += 1
        daily[D.strftime("%Y-%m-%d")] += float(f.get("closedPnl", 0) or 0)
        hours.add(D.hour)
        if D.hour < 6: overnight += 1
        if D.weekday() >= 5: weekend += 1
        if last_t is not None:
            g = (t - last_t) / 86400000; gaps.append(g); max_gap = max(max_gap, g)
        last_t = t
        prev = nets[c]; new = round(prev + d, 8)
        seg[c] += float(f.get("closedPnl", 0) or 0)
        if abs(new) > abs(prev) and abs(prev) > EPS and (prev > 0) == (new > 0):
            adds += 1
            if (prev > 0 and px < avg[c]) or (prev < 0 and px > avg[c]):
                adds_down += 1
        if abs(new) > abs(prev):
            avg[c] = (avg[c] * abs(prev) + px * sz) / abs(new) if abs(new) > 0 else px
            if abs(prev) < EPS: opens_t[c] = t
        if abs(prev) >= EPS and (abs(new) < EPS or (prev > 0) != (new > 0)):
            closes.append(round(seg[c]))
            if c in opens_t: durations[c].append((t - opens_t[c]) / 3600000)
            seg[c] = 0.0
        if abs(new) < EPS: avg[c] = 0.0
        nets[c] = new

    if len(closes) < 8:
        return None
    realized = sum(closes); tot = realized if realized > 0 else 1
    wins = [x for x in closes if x > 0]; losses = [x for x in closes if x < 0]
    biggest = max(closes, key=abs) if closes else 0
    cum = peak = mdd = gross = 0.0
    for x in closes:
        cum += x; peak = max(peak, cum); mdd = min(mdd, cum - peak); gross += abs(x)
    dvals = list(daily.values()); worst_day = min(dvals) if dvals else 0
    pos_day = (sum(1 for v in dvals if v > 0) / len(dvals)) if dvals else 0
    sharpe = (st.mean(dvals) / st.pstdev(dvals)) if len(dvals) > 1 and st.pstdev(dvals) > 0 else 0
    th = len(closes) // 3 or 1
    wr_thirds = [round(sum(1 for x in g if x > 0) / max(len(g), 1) * 100)
                 for g in (closes[:th], closes[th:2 * th], closes[2 * th:]) if g]
    active_days = len(daily); recency_d = (now_ms - int(fl[-1]["time"])) / 86400000
    avg_win = (sum(wins) / len(wins)) if wins else 0
    avg_loss = (sum(abs(x) for x in losses) / len(losses)) if losses else 0
    payoff = (avg_win / avg_loss) if avg_loss > 0 else (10.0 if avg_win > 0 else 0)
    open_upnl = sum(float(ap["position"].get("unrealizedPnl", 0) or 0)
                    for ap in (cs or {}).get("assetPositions", []))
    paper_drag = abs(min(open_upnl, 0)) / max(abs(realized), 1) if realized > 0 else 0
    all_durs = sorted(d for ds in durations.values() for d in ds)
    median_hold_h = all_durs[len(all_durs) // 2] if all_durs else 0
    n = len(fl)

    return dict(
        fills=n, span=round(span_d, 1), active_days=active_days, recency_d=round(recency_d, 1),
        max_gap_d=round(max_gap, 1), realized=round(realized), n_closed=len(closes),
        wr=round(len(wins) / max(len(wins) + len(losses), 1) * 100),
        concentration=round(abs(biggest) / max(abs(realized), 1), 2),
        maxdd=round(mdd), maxdd_ratio=round(abs(mdd) / max(gross, 1), 2),
        sharpe=round(sharpe, 2), pos_day_ratio=round(pos_day, 2),
        worst_day=round(worst_day), worst_day_ratio=round(abs(worst_day) / max(gross, 1), 2),
        wr_thirds=wr_thirds, adds=adds, adds_down=adds_down,
        avg_down_ratio=round(adds_down / max(adds, 1), 2),
        hour_cov=round(len(hours) / 24, 2), overnight_frac=round(overnight / n, 2),
        weekend_frac=round(weekend / n, 2),
        taker_frac=round(crossed / max(crossed + maker, 1), 2),
        avg_win=round(avg_win), avg_loss=round(avg_loss), payoff=round(payoff, 2),
        open_upnl=round(open_upnl), paper_drag=round(paper_drag, 2),
        median_hold_h=round(median_hold_h, 2), biggest_trip=biggest,
    )
