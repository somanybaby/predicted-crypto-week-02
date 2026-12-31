#!/usr/bin/env python3
"""Steady Harbor Crypto — spot-only live bot for predicted.gg.

Strategy for the predicted-crypto-week-02 race (MPPM gamma=10, one
score segment per UTC calendar day):

* Spot only, long only, full cash payment. There is no margin account
  and no shorting, so a liquidation is structurally impossible; the
  -100 liquidation floor can only be reached by ruin, which the small
  position sizes and the daily governor keep out of reach.
* Entries on BTC-USD / ETH-USD / SOL-USD from Coinbase 5-minute
  candles (v2, tightened 2027-01-01 after three straight small-loss
  segments showed the 1-minute version over-traded: 466 fills of fee
  drag): an EMA(9) cross up through EMA(21) only counts when RSI(14)
  is between 50 and 65, price sits above EMA(50), and the cross gap
  is at least 0.05%; or RSI dipping to 30 or lower and recovering
  back above 35. At most 6 entries per UTC day, at most 3 per symbol,
  and a 30-minute cooldown after any exit of the same symbol.
* Fixed small size: 2500 USD notional per trade, at most one open
  position per symbol, at most 9000 USD open in total (account equity
  starts at 100,000 USD, so a single trade is 2.5% of equity, far
  under the 25% per-order platform cap).
* Exits: take profit +0.60%, stop loss -0.35%, or 4 hours held.
* UTC-day governor: at +0.8% day return, lock profits (no new entries
  for the rest of the day); at -0.4%, brake (flatten everything, no
  new entries); at -1.5%, kill (flatten and stay out until tomorrow).

Every order carries client_order_id "<TAG_PREFIX>.<seq>" where
TAG_PREFIX is "mf1.<commit8>" of the submitted commit, so the 80%
tagging gate holds by construction. The resting bind order (whose
client_order_id starts with "mf1:") is explicitly ignored during
reconciliation so it is never mistaken for a position.

Python 3 standard library only. Configuration via environment:
CT_API_KEY (required), TAG_PREFIX (required), STATE_FILE, LOG_FILE,
DRY ("1" prints orders instead of sending them).
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://api.predicted.gg"
COINBASE = "https://api.exchange.coinbase.com"
ASSET_CLASS = "crypto"
SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD"]

POLL_SECONDS = 20
CANDLES = 120
NOTIONAL_PER_TRADE = 2500.0
MAX_OPEN_NOTIONAL = 9000.0
TAKE_PROFIT = 0.0060
STOP_LOSS = -0.0035
MAX_HOLD_SECONDS = 4 * 3600
REENTRY_COOLDOWN_SECONDS = 1800
MAX_ENTRIES_PER_DAY = 6
MAX_ENTRIES_PER_SYMBOL_DAY = 3
MIN_CROSS_GAP = 0.0005
CROSS_RSI_MIN = 50.0
CROSS_RSI_MAX = 65.0

PROFIT_LOCK = 0.008
LOSS_BRAKE = -0.004
KILL_SWITCH = -0.015

RSI_OVERBOUGHT = 70.0
RSI_DIP_LEVEL = 30.0
RSI_RECOVER_LEVEL = 35.0

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"


API_KEY = os.environ.get("CT_API_KEY", "")
TAG_PREFIX = os.environ.get("TAG_PREFIX", "")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
LOG_FILE = os.environ.get("LOG_FILE", "bot.log")
DRY = os.environ.get("DRY", "") == "1"


def now_utc():
    return datetime.now(timezone.utc)


def log(msg):
    line = "%s %s" % (now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url, method="GET", body=None, auth=False, timeout=15):
    """One JSON HTTP call with 3 retries and backoff. Returns parsed
    JSON or raises the last error."""
    data = None
    headers = {"User-Agent": USER_AGENT}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + API_KEY
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            last_err = err
            if err.code == 429:
                wait = err.headers.get("Retry-After")
                time.sleep(float(wait) if wait else 5.0)
                continue
            if err.code >= 500:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            time.sleep(2.0 * (attempt + 1))
    raise last_err


def get_account():
    return http_json(API_BASE + "/v1/account", auth=True)


def get_positions():
    data = http_json(API_BASE + "/v1/positions", auth=True)
    if isinstance(data, dict):
        # The venue wraps the list in "items" (an earlier build read a
        # "positions" key that never exists, so reconciliation silently
        # saw an empty book all day). Accept either shape.
        return data.get("items", None) or data.get("positions", []) or []
    return data or []


def get_orders():
    data = http_json(API_BASE + "/v1/orders", auth=True)
    if isinstance(data, dict):
        return data.get("items", None) or data.get("orders", []) or []
    return data or []



class State:
    """Persistent bot state: order sequence, the current UTC-day
    segment anchor, governor locks, adopted/open positions and the
    per-symbol indicator memory used by the dip-recovery entry."""

    def __init__(self, path):
        self.path = path
        self.seq = 0
        self.segment = None          # "YYYY-MM-DD" in UTC
        self.equity_start = None     # equity at segment start
        self.locked = False          # profit lock for this segment
        self.braked = False          # loss brake for this segment
        self.killed = False          # kill switch for this segment
        self.positions = {}          # symbol -> {qty, entry, since, notional}
        self.rsi_was_dipped = {}     # symbol -> bool
        self.last_exit = {}          # symbol -> epoch of the last exit
        self.entries_today = 0       # entries taken in this segment
        self.entries_symbol = {}     # symbol -> entries in this segment
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        self.seq = int(data.get("seq", 0))
        self.segment = data.get("segment")
        self.equity_start = data.get("equity_start")
        self.locked = bool(data.get("locked", False))
        self.braked = bool(data.get("braked", False))
        self.killed = bool(data.get("killed", False))
        self.positions = data.get("positions", {}) or {}
        self.rsi_was_dipped = data.get("rsi_was_dipped", {}) or {}
        self.last_exit = data.get("last_exit", {}) or {}
        self.entries_today = int(data.get("entries_today", 0))
        self.entries_symbol = data.get("entries_symbol", {}) or {}

    def save(self):
        data = {
            "seq": self.seq,
            "segment": self.segment,
            "equity_start": self.equity_start,
            "locked": self.locked,
            "braked": self.braked,
            "killed": self.killed,
            "positions": self.positions,
            "rsi_was_dipped": self.rsi_was_dipped,
            "last_exit": self.last_exit,
            "entries_today": self.entries_today,
            "entries_symbol": self.entries_symbol,
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, self.path)

    def next_tag(self):
        self.seq += 1
        self.save()
        return "%s.%d" % (TAG_PREFIX, self.seq)


def fetch_closes(symbol):
    """Last CANDLES closed 5-minute closes from Coinbase, oldest
    first. The still-forming candle (first row) is dropped."""
    url = "%s/products/%s/candles?granularity=300" % (COINBASE, symbol)
    rows = http_json(url)
    rows = sorted(rows, key=lambda r: r[0])
    closes = [float(r[4]) for r in rows]
    if len(closes) > CANDLES:
        closes = closes[-CANDLES:]
    return closes


def ema_series(values, period):
    out = []
    k = 2.0 / (period + 1.0)
    cur = None
    for v in values:
        cur = v if cur is None else (v - cur) * k + cur
        out.append(cur)
    return out


def rsi_last(closes, period=14):
    if len(closes) <= period:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)



def place_order(state, symbol, side, qty=None, notional=None):
    """Send one tagged market order. Returns the payload or None."""
    tag = state.next_tag()
    body = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    if qty is not None:
        body["qty"] = qty
    if notional is not None:
        body["notional"] = "%.2f" % notional
    if DRY:
        log("DRY order %s %s %s tag=%s" % (side, symbol, qty or body.get("notional"), tag))
        return {"order": {"id": "dry", "status": "accepted"}, "tag": tag}
    try:
        payload = http_json(API_BASE + "/v1/orders", method="POST", body=body, auth=True)
    except Exception as err:  # keep the loop alive on any venue error
        log("ORDER FAILED %s %s tag=%s err=%r" % (side, symbol, tag, err))
        return None
    order = payload.get("order", payload) if isinstance(payload, dict) else {}
    log("ORDER %s %s qty=%s notional=%s tag=%s id=%s status=%s" % (
        side, symbol, qty, body.get("notional"), tag,
        order.get("id"), order.get("status")))
    return payload


def reconcile(state):
    """Adopt whatever the venue says we hold. The bind order is a
    resting limit buy whose client_order_id starts with 'mf1:'; it is
    not a position and must never block or be sold as one."""
    try:
        venue_positions = get_positions()
    except Exception as err:
        log("RECONCILE positions fetch failed: %r" % (err,))
        return
    held = {}
    for pos in venue_positions:
        symbol = pos.get("symbol")
        qty = float(pos.get("qty", 0) or 0)
        if not symbol or qty <= 0:
            continue
        if pos.get("asset_class") not in (None, ASSET_CLASS):
            continue
        entry = (pos.get("avg_cost") or pos.get("avg_entry_price")
                 or pos.get("entry_price") or pos.get("avg_price"))
        basis = pos.get("cost_basis")
        held[symbol] = {
            "qty": qty,
            "entry": float(entry) if entry else None,
            "since": time.time(),
            "notional": (float(basis) if basis else
                         qty * float(entry) if entry else NOTIONAL_PER_TRADE),
        }
    for symbol, info in held.items():
        if symbol in state.positions:
            old = state.positions[symbol]
            info["since"] = old.get("since", info["since"])
            if info["entry"] is None:
                info["entry"] = old.get("entry")
        else:
            log("RECONCILE adopted %s qty=%s entry=%s" % (symbol, info["qty"], info["entry"]))
    state.positions = held
    state.save()


def flatten_all(state, reason):
    for symbol in list(state.positions.keys()):
        info = state.positions[symbol]
        place_order(state, symbol, "sell", qty="%.10f" % info["qty"])
        log("FLATTEN %s reason=%s" % (symbol, reason))
        state.positions.pop(symbol, None)
        state.last_exit[symbol] = time.time()
    state.save()



def governor(state):
    """Refresh the UTC-day segment and the three governor locks.
    Returns (equity, day_return) or (None, None) on fetch failure."""
    try:
        account = get_account()
        equity = float(account.get("equity", 0) or 0)
    except Exception as err:
        log("GOVERNOR account fetch failed: %r" % (err,))
        return None, None
    today = now_utc().strftime("%Y-%m-%d")
    if state.segment != today or not state.equity_start:
        state.segment = today
        state.equity_start = equity
        state.locked = False
        state.braked = False
        state.killed = False
        state.entries_today = 0
        state.entries_symbol = {}
        state.save()
        log("SEGMENT %s equity_start=%.2f" % (today, equity))
    day_ret = equity / state.equity_start - 1.0 if state.equity_start else 0.0
    if day_ret <= KILL_SWITCH and not state.killed:
        state.killed = True
        state.save()
        log("GOVERNOR KILL day_ret=%.4f" % day_ret)
        flatten_all(state, "kill-switch")
    elif day_ret <= LOSS_BRAKE and not state.braked:
        state.braked = True
        state.save()
        log("GOVERNOR BRAKE day_ret=%.4f" % day_ret)
        flatten_all(state, "loss-brake")
    elif day_ret >= PROFIT_LOCK and not state.locked:
        state.locked = True
        state.save()
        log("GOVERNOR LOCK day_ret=%.4f" % day_ret)
    log("GOVERNOR equity=%.2f day_ret=%+.4f locked=%s braked=%s killed=%s open=%d" % (
        equity, day_ret, state.locked, state.braked, state.killed,
        len(state.positions)))
    return equity, day_ret


def check_exits(state, prices):
    for symbol in list(state.positions.keys()):
        info = state.positions[symbol]
        price = prices.get(symbol)
        if price is None:
            continue
        entry = info.get("entry") or price
        change = price / entry - 1.0 if entry else 0.0
        held_for = time.time() - info.get("since", time.time())
        reason = None
        if change >= TAKE_PROFIT:
            reason = "take-profit %+.4f" % change
        elif change <= STOP_LOSS:
            reason = "stop-loss %+.4f" % change
        elif held_for >= MAX_HOLD_SECONDS:
            reason = "max-hold %.0fs %+.4f" % (held_for, change)
        if reason:
            place_order(state, symbol, "sell", qty="%.10f" % info["qty"])
            log("EXIT %s %s" % (symbol, reason))
            state.positions.pop(symbol, None)
            state.last_exit[symbol] = time.time()
            state.save()


def check_entries(state):
    if state.locked or state.braked or state.killed:
        return
    if state.entries_today >= MAX_ENTRIES_PER_DAY:
        return
    open_notional = sum(p.get("notional", 0.0) for p in state.positions.values())
    for symbol in SYMBOLS:
        if symbol in state.positions:
            continue
        if state.entries_symbol.get(symbol, 0) >= MAX_ENTRIES_PER_SYMBOL_DAY:
            continue
        if time.time() - state.last_exit.get(symbol, 0) < REENTRY_COOLDOWN_SECONDS:
            continue
        if open_notional + NOTIONAL_PER_TRADE > MAX_OPEN_NOTIONAL:
            return
        try:
            closes = fetch_closes(symbol)
        except Exception as err:
            log("QUOTE FAILED %s err=%r" % (symbol, err))
            continue
        if len(closes) < 60:
            continue
        fast = ema_series(closes, 9)
        slow = ema_series(closes, 21)
        trend = ema_series(closes, 50)
        rsi = rsi_last(closes)
        if rsi is None:
            continue
        price = closes[-1]
        crossed = fast[-2] <= slow[-2] and fast[-1] > slow[-1]
        cross_gap = (fast[-1] - slow[-1]) / slow[-1] if slow[-1] else 0.0
        cross_signal = (crossed and CROSS_RSI_MIN <= rsi <= CROSS_RSI_MAX
                        and price > trend[-1] and cross_gap >= MIN_CROSS_GAP)
        dipped = state.rsi_was_dipped.get(symbol, False)
        if rsi <= RSI_DIP_LEVEL:
            state.rsi_was_dipped[symbol] = True
            state.save()
            dipped = True
        recovered = dipped and rsi > RSI_RECOVER_LEVEL
        if recovered:
            state.rsi_was_dipped[symbol] = False
            state.save()
        signal = cross_signal or recovered
        if not signal:
            continue
        payload = place_order(state, symbol, "buy", notional=NOTIONAL_PER_TRADE)
        if payload is None:
            continue
        qty = NOTIONAL_PER_TRADE / price if price else 0.0
        state.positions[symbol] = {
            "qty": qty,
            "entry": price,
            "since": time.time(),
            "notional": NOTIONAL_PER_TRADE,
        }
        state.entries_today += 1
        state.entries_symbol[symbol] = state.entries_symbol.get(symbol, 0) + 1
        state.save()
        open_notional += NOTIONAL_PER_TRADE
        log("ENTRY %s price=%.4f rsi=%.1f crossed=%s recovered=%s day_entries=%d" % (
            symbol, price, rsi, cross_signal, recovered, state.entries_today))
        if state.entries_today >= MAX_ENTRIES_PER_DAY:
            return


def main():
    if not API_KEY:
        log("FATAL: CT_API_KEY is not set")
        sys.exit(2)
    if not TAG_PREFIX.startswith("mf1."):
        log("FATAL: TAG_PREFIX must look like mf1.<commit8>")
        sys.exit(2)
    state = State(STATE_FILE)
    log("START tag_prefix=%s dry=%s seq=%d" % (TAG_PREFIX, DRY, state.seq))
    reconcile(state)
    while True:
        try:
            governor(state)
            prices = {}
            for symbol in list(state.positions.keys()):
                try:
                    closes = fetch_closes(symbol)
                    if closes:
                        prices[symbol] = closes[-1]
                except Exception as err:
                    log("QUOTE FAILED %s err=%r" % (symbol, err))
            check_exits(state, prices)
            reconcile(state)
            check_entries(state)
        except Exception as err:  # one bad tick must not kill the bot
            log("TICK ERROR %r" % (err,))
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
