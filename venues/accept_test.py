#!/usr/bin/env python3
"""
Acceptance test (HANDOVER_TO_SCANNER_AGENT §4). Proves the generalized venue pipeline
(forensic_core -> live trust_forensic.gates/warns) reproduces the framework verdict on 9
known addresses. If this passes, the venue-adapter generalization is faithful and any new
venue that normalizes into the fill schema inherits the exact same vetting.
"""
import sys, time
sys.path.insert(0, "/root/hl-bot/venues")
from hl import HLAdapter
from base import vet

# (addr, accepted verdicts) — first 6 must REJECT, last 3 must NOT reject.
CASES = [
    ("0x9c16bc8f1104e4d2f72267eb981fa12de7cc4a6f", {"REJECT"}),
    ("0x6bea81d7a0c5939a5ce5552e125ab57216cc597f", {"REJECT"}),
    ("0xf899937184168b1d9dee75acbaa3fef0f52888db", {"REJECT"}),
    ("0x9c972d06eceee9dc08e2d295742d2045f8e54fa2", {"REJECT"}),
    ("0x27c5fdef9a082abd0711c611dbde9d7db9611aae", {"REJECT"}),
    ("0x143c28ae5b8642f58c98b8a6f82a0f314d23f6ab", {"REJECT"}),
    ("0x77998579f578c01030db65e75edc47bfe890c291", {"WATCH"}),
    ("0xc4ea203e2eb096c4d949b9a64a5d49c0a8a1d8b3", {"CLEAN", "WATCH"}),
    ("0xe6deb8055207cf89fd3111f581708705a1bd0c4f", {"CLEAN", "WATCH"}),
]


def main():
    hl = HLAdapter(); passed = 0
    for i, (addr, expected) in enumerate(CASES):
        if i:
            time.sleep(6)            # space addresses so HL doesn't throttle the run
        r = vet(hl, addr)
        ok = r["verdict"] in expected
        passed += ok
        flags = "; ".join(r.get("flags") or [])[:90]
        print(f"[{'PASS' if ok else 'FAIL'}] {addr[:10]} -> {r['verdict']:<12} "
              f"exp {'/'.join(sorted(expected)):<12} cs={r.get('cscore','-')}  {flags}")
    print(f"\n{passed}/{len(CASES)} acceptance cases pass.")
    print("OK — generalization faithful." if passed == len(CASES)
          else "MISMATCH — core diverges from framework; do not ship adapters yet.")


if __name__ == "__main__":
    main()
