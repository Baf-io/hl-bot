#!/usr/bin/env python3
"""
gp_exec — GpExecutor: a drop-in for var_exec.VarExecutor that forwards order intents to the
gaming-pc omni-executor over the tailnet. The gaming-pc drives omni.variational.io in the
wallet-connected browser (Variational/Omni has no order API). LXC sizes; gaming-pc executes.

DEPLOYED TO: /root/hl-bot/venues/gp_exec.py  (source of truth kept in omni-executor/.lxc/).
Selected in copy_bot.py when COPY_EXECUTOR=gp.

Env:
  GP_EXEC_URL    default http://100.123.223.76:8791  (gaming-pc tailnet)
  GP_EXEC_TOKEN  bearer token (must match the gaming-pc state/omni.token)
Live arming lives on the GAMING-PC side (OMNI_ARM); this shim only forwards and reports.
"""
import os
import json
import urllib.request
import urllib.error


class GpExecutor:
    def __init__(self, dry_run=True, max_notional=2000.0, base_url=None, token=None, timeout=120):
        self.base_url = (base_url or os.environ.get(
            "GP_EXEC_URL", "http://100.123.223.76:8791")).rstrip("/")
        self.token = token or os.environ.get("GP_EXEC_TOKEN", "")
        self.max_notional = float(max_notional)
        self.timeout = timeout
        # dry_run reflects the gaming-pc's actual arm state (probed via /health). Fail safe to
        # True (== will not place live) if the gaming-pc is unreachable.
        self.dry_run = dry_run
        ok = False
        for _attempt in range(3):
            h = self._req("GET", "/health", timeout=20)
            if isinstance(h, dict) and "dry_run" in h:
                self.dry_run = bool(h["dry_run"]); ok = True
                break
        if not ok:
            self.dry_run = True   # fail safe: couldn't confirm arm state -> stay dry

    def _req(self, method, path, body=None, timeout=None):
        url = self.base_url + path
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}", "detail": e.read().decode()[:200]}
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

    # ── VarExecutor-compatible surface ──────────────────────────────────────
    def open_copy(self, underlying, side, notional_usd, sl_pct, tp_pct, max_slippage=0.005):
        if notional_usd > self.max_notional:
            return {"error": "notional_cap", "notional": notional_usd, "cap": self.max_notional}
        return self._req("POST", "/open", {
            "underlying": underlying, "side": side, "notional_usd": notional_usd,
            "sl_pct": sl_pct, "tp_pct": tp_pct, "max_slippage": max_slippage})

    def close_copy(self, underlying, side, qty="0"):
        return self._req("POST", "/close", {
            "underlying": underlying, "side": side, "qty": qty})

    # parity helper (var_exec exposes get_portfolio; copy_bot doesn't call it, but keep parity)
    def get_portfolio(self):
        return self._req("GET", "/portfolio")
