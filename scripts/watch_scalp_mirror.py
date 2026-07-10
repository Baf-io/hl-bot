#!/usr/bin/env python3
"""
Scalp-mirror cross-check — runs on hl-bot; independent REST poll of source vs sub,
 alarms when the sleeve (WS path) fails to mirror an OPEN/CLOSE/FLIP.

Polls bbf82c80 (source) and SwingDyn (our sub) HYPE position every POLL_S sec.
Tracks state-level transitions (OPEN/CLOSE/FLIP/ADD/TRIM) rather than individual
fills, so it survives the rulebook's TRIM-ignore + ADD-cap semantics.

Alerts (ntfy + stdout) if a mirrorable source transition (OPEN/CLOSE/FLIP) isn't
matched on SwingDyn within MIRROR_WINDOW_S.
"""
import time, requests, traceback
from datetime import datetime, timezone

SRC  = '0xbbf82c801652198aaac1d06dd974b4d607edf0c9'
SUB  = '0x57e8b2f2627e13a5f0e090913f5ed6d507bea673'
COIN = 'HYPE'
POLL_S            = 5
MIRROR_WINDOW_S   = 5          # alert threshold for unmirrored OPEN/CLOSE/FLIP
NTFY              = 'https://ntfy.sh/bafscraper-1'
API               = 'https://api.hyperliquid.xyz/info'

def hms():
    return datetime.now(timezone.utc).strftime('%H:%M:%S')

def log(s):
    print(f'[{hms()}] {s}', flush=True)

def alert(msg):
    log(f'⚠ ALERT: {msg}')
    try:
        requests.post(NTFY, data=msg.encode(),
                      headers={'Title': 'scalp-mirror', 'Priority': 'high', 'Tags': 'warning'},
                      timeout=5)
    except Exception as e:
        log(f'ntfy fail: {e}')

def pos(addr):
    """Return signed HYPE size on this address (0.0 if flat)."""
    r = requests.post(API, json={'type': 'clearinghouseState', 'user': addr}, timeout=10).json()
    for p in r.get('assetPositions', []):
        po = p.get('position', {})
        if po.get('coin') == COIN:
            return float(po.get('szi', 0))
    return 0.0

def classify(prev, cur):
    if prev == 0 and cur != 0: return 'OPEN'
    if prev != 0 and cur == 0: return 'CLOSE'
    if cur * prev < 0:         return 'FLIP'
    if abs(cur) > abs(prev):   return 'ADD'
    return 'TRIM'

def main():
    log(f'startup | src={SRC[:10]}… sub={SUB[:10]}… coin={COIN} poll={POLL_S}s window={MIRROR_WINDOW_S}s')
    prev_src = pos(SRC)
    prev_sub = pos(SUB)
    log(f'baseline src={prev_src} sub={prev_sub}')
    pending = None  # {'t', 'kind', 'src_from', 'src_to'}
    while True:
        time.sleep(POLL_S)
        try:
            cur_src = pos(SRC)
            cur_sub = pos(SUB)
            now = time.time()
            src_changed = cur_src != prev_src
            sub_changed = cur_sub != prev_sub

            if src_changed:
                kind = classify(prev_src, cur_src)
                log(f'SRC {kind}: {prev_src} → {cur_src}')
                if sub_changed:
                    sub_kind = classify(prev_sub, cur_sub)
                    log(f'SUB same-tick {sub_kind}: {prev_sub} → {cur_sub} (Δ≤{POLL_S}s)')
                    pending = None
                elif kind in ('OPEN', 'CLOSE', 'FLIP', 'ADD'):
                    pending = {'t': now, 'kind': kind, 'src_from': prev_src, 'src_to': cur_src}
                else:  # TRIM — rulebook says ignore
                    log(f'SRC TRIM: no mirror expected (rulebook C)')

            elif sub_changed:
                sub_kind = classify(prev_sub, cur_sub)
                if pending:
                    age = now - pending['t']
                    log(f'SUB {sub_kind}: {prev_sub} → {cur_sub} mirrors SRC {pending["kind"]} (Δ={age:.1f}s)')
                    pending = None
                else:
                    log(f'SUB unsolicited {sub_kind}: {prev_sub} → {cur_sub}')
                    alert(f'SwingDyn moved {prev_sub}→{cur_sub} without source signal — investigate')

            # check stale pending
            if pending and now - pending['t'] > MIRROR_WINDOW_S:
                if pending['kind'] in ('OPEN', 'CLOSE', 'FLIP'):
                    alert(f'SRC {pending["kind"]} ({pending["src_from"]}→{pending["src_to"]}) not mirrored within {MIRROR_WINDOW_S}s — sub still {cur_sub}')
                elif pending['kind'] == 'ADD':
                    # ADD could be silently capped by budget — log but don't page
                    log(f'SRC ADD not mirrored within {MIRROR_WINDOW_S}s — likely budget cap (sub {cur_sub})')
                pending = None

            prev_src, prev_sub = cur_src, cur_sub
        except Exception as e:
            log(f'ERR: {e}\n{traceback.format_exc()}')

if __name__ == '__main__':
    main()
