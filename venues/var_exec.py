#!/usr/bin/env python3
"""
var_exec — self-contained SYNC Variational execution client (ported from copy-scanner
venues/var.py VarExecutor; same HMAC signing + official-SDK order payloads). Used by
copy_bot to AUTO-EXECUTE copies with a mandatory SL/TP bracket.

Creds from env: VARIATIONAL_API_KEY / VARIATIONAL_API_SECRET (set via secure-transport,
never pasted here). DRY_RUN unless VARIATIONAL_LIVE=1 — the user's arm switch.
"""
import os, json, time, hmac, hashlib, urllib.request, urllib.error
from urllib.parse import urlparse

SDK_BASE = "https://api.variational.io/v1"


def _sign(url, method, body_bytes, api_key, api_secret):
    ts = str(int(time.time() * 1000))
    p = urlparse(url)
    path_url = p.path + (f"?{p.query}" if p.query else "")
    msg = f"{api_key}|{ts}|{method}|{path_url}"
    signer = hmac.new(bytes.fromhex(api_secret), msg.encode(), hashlib.sha256)
    if body_bytes:
        signer.update(b"|"); signer.update(body_bytes)
    return {"X-Request-Timestamp-Ms": ts, "X-Variational-Key": api_key,
            "X-Variational-Signature": signer.hexdigest(), "Content-Type": "application/json"}


class VarExecutor:
    def __init__(self, dry_run=True, max_notional=2000.0):
        self.api_key = os.environ.get("VARIATIONAL_API_KEY", "")
        self.api_secret = os.environ.get("VARIATIONAL_API_SECRET", "")
        # live ONLY if user armed it AND creds present
        self.dry_run = dry_run or os.environ.get("VARIATIONAL_LIVE", "") != "1" \
            or not (self.api_key and self.api_secret)
        self.max_notional = max_notional

    def _request(self, method, path, body=None):
        url = f"{SDK_BASE}{path}"
        body_bytes = json.dumps(body).encode() if body else b""
        if self.dry_run:
            return {"dry_run": True, "method": method, "path": path, "body": body}
        headers = _sign(url, method, body_bytes, self.api_key, self.api_secret)
        try:
            req = urllib.request.Request(url, data=(body_bytes or None), headers=headers,
                                         method=method)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}", "detail": e.read().decode()[:200]}
        except Exception as e:
            return {"error": str(e)}

    def get_quote(self, underlying, qty):
        return self._request("POST", "/quotes/indicative", {
            "instrument": {"underlying": underlying, "instrument_type": "perpetual_future",
                           "settlement_asset": "USDC", "funding_interval_s": 3600},
            "qty": str(qty)})

    def get_portfolio(self):
        return self._request("GET", "/portfolio?compute_margin=true")

    def open_copy(self, underlying, side, notional_usd, sl_pct, tp_pct, max_slippage=0.005):
        """Convert notional+pct bracket -> qty + absolute SL/TP, then open with bracket.
        side: 'buy' (long) | 'sell' (short). Returns the order result (or dry-run echo)."""
        q = self.get_quote(underlying, "1")
        if self.dry_run:
            # estimate for the dry-run echo (no live mark available)
            mark = 0.0
        else:
            if not q or "quote_id" not in q:
                return {"error": "no quote", "underlying": underlying, "raw": q}
            mark = float(q.get("mark_price", 0) or 0)
        if mark > 0:                              # magnitude-rounded qty (avoids odd-lot rejects)
            q = notional_usd / mark
            qty = float(f"{q:.3f}" if q >= 1 else f"{q:.4f}" if q >= 0.01 else f"{q:.6f}")
        else:
            qty = notional_usd
        long = side == "buy"
        sl = mark * (1 - sl_pct) if long else mark * (1 + sl_pct)
        tp = mark * (1 + tp_pct) if long else mark * (1 - tp_pct)
        notional = qty * mark
        if mark > 0 and notional > self.max_notional:
            return {"error": "notional_cap", "notional": round(notional), "cap": self.max_notional}
        if self.dry_run:
            return {"dry_run": True, "action": "OPEN", "underlying": underlying, "side": side,
                    "notional_usd": round(notional_usd, 2), "sl_pct": sl_pct, "tp_pct": tp_pct}
        q2 = self.get_quote(underlying, qty)
        if not q2 or "quote_id" not in q2:
            return {"error": "no exec quote", "raw": q2}
        return self._request("POST", "/orders/new/market", {
            "quote_id": q2["quote_id"], "side": side, "max_slippage": max_slippage,
            "take_profit": str(tp), "tp_is_auto_resize": True, "tp_use_mark_price": True,
            "tp_slippage_limit": "0.003", "stop_loss": str(sl), "sl_is_auto_resize": True,
            "sl_use_mark_price": True, "sl_slippage_limit": "0.003", "is_reduce_only": False})

    def close_copy(self, underlying, side, qty="0"):
        """Reduce-only close. side here = the CLOSING side (opposite of the open)."""
        if self.dry_run:
            return {"dry_run": True, "action": "CLOSE", "underlying": underlying, "side": side}
        q = self.get_quote(underlying, qty or "1")
        if not q or "quote_id" not in q:
            return {"error": "no quote"}
        return self._request("POST", "/quotes/accept", {
            "quote_id": q["quote_id"], "side": side, "max_slippage": 0.005,
            "is_reduce_only": True})
