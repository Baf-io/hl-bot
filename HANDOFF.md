# HANDOFF — copy-trade build (resume here; driven remotely via claude-remote)
Full synthesis in memory: verified-copy-venues.md (EXECUTION PIVOT + RESUME), hl-bot-framework.md. Read those first.

GOAL: in-browser Omni execution automation for the vetted copy roster.
Variational has NO API (var_exec.py mothballed) -> drive omni.variational.io in the
WALLET-CONNECTED Chrome on the GAMING-PC (ssh roels@100.123.223.76, reachable from here).

DO NOT REINVENT — reuse on this LXC (/root/hl-bot):
  copy_bot.py (detect/size/per-trader-SL/bracket/guards; running DRY, service copy-trade),
  venues/* adapters (HL/Ostium/Injective/gTrade), rank_survivors.py,
  research/copyable_db.jsonl (22 playable: 13 swing + 9 intraday).

NEXT (the ONE net-new piece = Omni browser-executor):
  1. gaming-pc: Playwright/CDP script driving omni.variational.io -> open market order +
     set SL/TP bracket, using the existing wallet-connected session. MANUAL one-trade test first.
  2. wire copy_bot -> hand order intents to that gaming-pc executor (LXC detects/sizes, GP executes).
  3. tighten rank_survivors to the lag-tolerant cohort (swing/wider-bracket), re-rank.
  4. dry -> small live on the \$200 Omni acct.

SAFETY: per-trade SL/TP + notional cap + max_pos already in copy_bot. cs-floor 50.
  KILL: touch /root/hl-bot/state/copy_bot.STOP
  Drive the wallet-connected browser SESSION only; user keeps signing control (standing stance).
