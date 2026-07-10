#!/usr/bin/env python3
"""
omni_executor.py — IN-BROWSER Variational Omni executor (NO API keys).

Consumes the order intents copy_bot already produces (its `copies` table) and places them on
omni.variational.io by driving a persistent, wallet-connected Chrome profile with Playwright.
Reuses copy_bot's detection + per-trader sizing + SL/TP brackets — this file is ONLY the
"hands on the Omni UI" layer.

================  WHAT YOU OWN (by design)  ================
 1) wallet_confirm()  — the wallet sign/unlock node. Shipped as a STUB that RAISES, so this
    script CANNOT move funds until you implement it. Wire YOUR BURNER wallet only.
 2) The Omni UI selectors (marked `TODO-SELECTOR`) — fill from the live DOM; they will drift.
 3) Deploying + running it (where the wallet-Chrome lives: gaming-pc display, or LXC `xvfb-run`).
===========================================================

Safe to develop with: `--observe` fills the order form but NEVER clicks Place.

  xvfb-run -a python3 omni_executor.py --observe   # dry: navigate + fill, never place
  xvfb-run -a python3 omni_executor.py             # live (needs wallet_confirm wired + burner connected)

Setup once (manual, your hands): launch this profile's Chrome, install the wallet extension,
connect the BURNER wallet to omni.variational.io, leave it unlocked. Profile persists the session.
"""
import os, sys, json, time, re, sqlite3

DB = os.environ.get("COPY_DB", "/root/hl-bot/state/copy_bot.db")
PROFILE = os.environ.get("OMNI_PROFILE", "/root/hl-bot/state/omni_chrome_profile")
OMNI_URL = "https://omni.variational.io/"
POLL_S = int(os.environ.get("OMNI_POLL_S", "2"))   # queue read is ~free; keep latency low
OBSERVE = "--observe" in sys.argv


# ── DB seam: reuse copy_bot's `copies` table as the intent queue ──────────────
def _db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    try:
        c.execute("ALTER TABLE copies ADD COLUMN browser_status TEXT")  # idempotent
    except sqlite3.OperationalError:
        pass
    c.commit()
    return c


def pending_opens(c):
    return list(c.execute("SELECT * FROM copies WHERE status='open' AND "
                          "browser_status IS NULL ORDER BY id"))


def pending_closes(c):
    return list(c.execute("SELECT * FROM copies WHERE status='closed' AND "
                          "browser_status='placed' ORDER BY id"))


def mark(c, id_, st):
    c.execute("UPDATE copies SET browser_status=? WHERE id=?", (st, id_)); c.commit()


# ══ THE NODE YOU OWN ═══════════════════════════════════════════════════════════
def wallet_confirm(page):
    """YOU WIRE THIS — approve the wallet popup (and keep the extension unlocked).
    As shipped it RAISES, so the executor cannot place a real order. Options:
      (a) human taps Confirm in the wallet popup (semi-auto), or
      (b) Playwright clicks the extension's Confirm button (unattended; fragile/risky).
    BURNER wallet only."""
    raise NotImplementedError("wallet_confirm: wire your burner wallet sign step (see design)")
# ═══════════════════════════════════════════════════════════════════════════════


# ── Omni page object — selectors are TODO (fill from the live DOM) ────────────
class Omni:
    def __init__(self, page):
        self.page = page

    def goto_trade(self, instrument):
        # market = a URL: omni.variational.io/perpetual/<SYMBOL> (verified live)
        self.page.goto(f"https://omni.variational.io/perpetual/{instrument}",
                       wait_until="domcontentloaded")
        self.page.wait_for_timeout(2500)                 # let the order panel hydrate
        if f"/perpetual/{instrument}".lower() not in self.page.url.lower():
            raise RuntimeError(f"{instrument} not a tradeable Omni market "
                               f"(redirected to {self.page.url}) — skip, don't mis-trade")
        self.page.get_by_role("button", name="Market", exact=True).click()  # ensure Market order

    def _entry_price(self, side):
        # the Buy/Sell buttons show the live price, e.g. "Buy $67.7513" -> 67.7513
        label = "Buy" if side == "buy" else "Sell"
        btn = self.page.get_by_role("button", name=re.compile(label, re.I)).first
        m = re.search(r"([\d,]+\.?\d*)", btn.inner_text().replace(",", ""))
        return float(m.group(1)) if m else None

    def set_order(self, side, notional, sl_pct, tp_pct):
        label = "Buy" if side == "buy" else "Sell"
        self.page.get_by_role("button", name=re.compile(label, re.I)).first.click()  # side
        price = self._entry_price(side)
        if not price:
            raise RuntimeError("could not read entry price")
        qty = round(notional / price, 6)                 # size box is base-unit (default)
        size_box = self.page.get_by_placeholder("0").first  # CONFIRM via --observe (size vs % box)
        size_box.click(); size_box.fill(str(qty))
        # bracket — enable TP/SL, then fill the two revealed price inputs
        self.page.get_by_role("button", name="Take Profit / Stop Loss").click()
        self.page.wait_for_timeout(400)
        sl = round(price * (1 - sl_pct) if side == "buy" else price * (1 + sl_pct), 6)
        tp = round(price * (1 + tp_pct) if side == "buy" else price * (1 - tp_pct), 6)
        # TODO-SELECTOR(confirm via --observe): the TP and SL inputs revealed by the toggle.
        # Likely two new placeholder="0" boxes appended; identify by their labels (TP / SL):
        try:
            self.page.get_by_placeholder("0").nth(1).fill(str(tp))   # CONFIRM ordering
            self.page.get_by_placeholder("0").nth(2).fill(str(sl))   # CONFIRM ordering
        except Exception as e:
            print("  bracket inputs need --observe confirmation:", e, flush=True)

    def place(self):
        if OBSERVE:
            print("  [observe] order filled — NOT clicking submit", flush=True)
            return "observed"
        # after a size is entered, "Enter Size" becomes the Buy/Sell submit button
        self.page.get_by_role("button", name=re.compile(r"Enter Size|Buy|Sell", re.I)).last.click()
        return wallet_confirm(self.page)                 # sign step you own

    def read_position(self, instrument):
        # Positions table row for the instrument -> sign of Quantity = side
        try:
            row = self.page.get_by_role("row", name=re.compile(rf"\b{instrument}\b"))
            if row.count() == 0:
                return None
            txt = row.first.inner_text()
            m = re.search(r"(-?[\d,]+\.?\d*)", txt.replace(",", ""))
            if not m:
                return None
            q = float(m.group(1))
            return {"side": "buy" if q > 0 else "sell", "size": abs(q)}
        except Exception:
            return None

    def close_position(self, instrument):
        # navigate to the market, tick Reduce Only, full size opposite side, submit
        self.goto_trade(instrument)
        pos = self.read_position(instrument)
        if not pos:
            return                                       # already flat
        self.page.get_by_role("button", name=re.compile("Reduce Only", re.I)).click()
        opp = "sell" if pos["side"] == "buy" else "buy"
        self.page.get_by_role("button", name=re.compile(opp, re.I)).first.click()
        size_box = self.page.get_by_placeholder("0").first
        size_box.click(); size_box.fill(str(pos["size"]))
        self.place()


# ── execution wrappers (verify the fill matches the intent) ──────────────────
def execute_open(omni, r):
    omni.goto_trade(r["var"])
    omni.set_order(r["side"], r["notional"], r["sl_pct"], r["tp_pct"])
    res = omni.place()
    if OBSERVE:
        return "observed"
    pos = omni.read_position(r["var"])
    return "placed" if (pos and pos.get("side") == r["side"]) else "verify_failed"


def execute_close(omni, r):
    omni.close_position(r["var"])
    return "observed" if OBSERVE else "closed"


# ── main loop ────────────────────────────────────────────────────────────────
def main():
    c = _db()
    print(f"omni_executor {'OBSERVE' if OBSERVE else 'LIVE'} | db {DB} | profile {PROFILE} | "
          f"poll {POLL_S}s", flush=True)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("ERROR: pip install playwright && playwright install chromium", file=sys.stderr)
        sys.exit(1)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            PROFILE, headless=False,            # extensions need headful (use xvfb-run on a server)
            args=["--no-first-run", "--disable-blink-features=AutomationControlled"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        omni = Omni(page)
        while True:
            try:
                for r in pending_opens(c):
                    try:
                        st = execute_open(omni, r)
                    except NotImplementedError as e:
                        st = "needs_wiring"; print("  STUB:", e, flush=True)
                    except Exception as e:
                        st = f"err:{type(e).__name__}"
                    mark(c, r["id"], st)
                    print(f"  OPEN  #{r['id']} {r['var']} {r['side']} ${r['notional']} -> {st}", flush=True)
                for r in pending_closes(c):
                    try:
                        st = execute_close(omni, r)
                    except NotImplementedError as e:
                        st = "needs_wiring"
                    except Exception as e:
                        st = f"err:{type(e).__name__}"
                    mark(c, r["id"], "closed_" + st if st != "closed" else "closed")
                    print(f"  CLOSE #{r['id']} {r['var']} -> {st}", flush=True)
            except Exception as e:
                print("loop err:", type(e).__name__, e, flush=True)
            time.sleep(POLL_S)


if __name__ == "__main__":
    main()
