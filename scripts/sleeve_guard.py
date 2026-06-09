#!/usr/bin/env python3
"""
sleeve_guard.py — HARD SAFETY PRE-FLIGHT for every order-placing sleeve/mirror.

A sleeve must ONLY ever trade on a walled-off SUBACCOUNT — never MAIN. This enforces
CLAUDE.md rule #1 (NEVER touch MAIN from a strategy) and rule #2 (sub orders route to a
real sub via `vault_address`, not `account_address`). FAIL-CLOSED: on ANY doubt — empty
target, target == MAIN, lookup failure, or a target that isn't actually one of the
master's subaccounts — we abort the process before a single order is placed.

History: 2026-06-09 a proportional mirror configured with `account_address=SUB` (instead of
`vault_address=SUB`) silently routed its orders to MAIN. This guard makes that class of bug
impossible to deploy live — call it right before constructing the order-placing Exchange.
"""
import sys
import requests
from hyperliquid.utils import constants
from loguru import logger
from config import settings


def assert_walled_off_sub(trade_addr, *, api_url=constants.MAINNET_API_URL):
    """Abort the process unless `trade_addr` is a real, distinct subaccount of our master
    wallet (HL_WALLET_ADDRESS). Returns True only when it is safe to trade."""
    master = (settings.HL_WALLET_ADDRESS or "").strip().lower()
    sub    = (trade_addr or "").strip().lower()

    if not master:
        logger.error("[GUARD] HL_WALLET_ADDRESS unset — cannot prove target≠MAIN. REFUSE to trade.")
        sys.exit(1)
    if not sub:
        logger.error("[GUARD] trade target (SUB) empty. REFUSE to trade.")
        sys.exit(1)
    if sub == master:
        logger.error(f"[GUARD] trade target == MAIN ({master[:10]}…). "
                     f"REFUSE (rule #1: bot strategies NEVER touch MAIN).")
        sys.exit(1)

    # Prove the target is genuinely one of the master's subaccounts (not an arbitrary wallet).
    try:
        r = requests.post(f"{api_url}/info",
                          json={"type": "subAccounts", "user": settings.HL_WALLET_ADDRESS},
                          timeout=15)
        data = r.json() or []
        owned = {(s.get("subAccountUser") or "").strip().lower() for s in data}
    except Exception as e:
        logger.error(f"[GUARD] subAccounts lookup failed ({e}) — cannot prove target is a real sub. "
                     f"REFUSE to trade (fail-closed).")
        sys.exit(1)

    if sub not in owned:
        logger.error(f"[GUARD] target {sub[:10]}… is NOT a subaccount of master {master[:10]}… "
                     f"(owned subs: {[a[:10] for a in owned] or 'none'}). REFUSE to trade.")
        sys.exit(1)

    logger.success(f"[GUARD] OK — trading on walled-off sub {sub[:10]}… "
                   f"(master {master[:10]}…, ≠MAIN, {len(owned)} subs known).")
    return True
