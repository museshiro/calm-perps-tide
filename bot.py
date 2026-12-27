#!/usr/bin/env python3
"""Calm Perps Tide - conservative crypto perpetuals bot for predicted.gg.

Design notes (written for the predicted-perps-week-01 race):
- The model only produces a SCORE per symbol (volatility-normalised EMA
  momentum). It never decides on its own: hard brakes in plain code outside
  the model decide whether any order may leave this process.
- Permission to do nothing: below the score threshold the bot stays flat.
  Cash (MPPM = 0) beats a variance-heavy loss under gamma = 10 scoring.
- Small size: about 3% of equity notional per symbol, 7.5% gross cap, so
  leverage stays far below 1x and a single bad hour cannot ruin the week.
- Brakes: daily loss brake, daily profit-lock, per-position take-profit /
  stop-loss, entry cooldown, and a full flatten before the race deadline.
- Fail-safe: if the account reports open market value but the parsed
  positions list is empty, entries are skipped that cycle (parser mismatch
  guard). predicted.gg returns positions as {"items": [...]}, verified live.
- Prices come from Hyperliquid's public allMids endpoint (predicted.gg
  itself serves no market quotes). Orders go to https://api.predicted.gg.
- Every race order is tagged client_order_id = mf1.<commit8>.<n>.

Environment: CT_API_KEY (required), RACE_COMMIT8, STATE_FILE, LOG_FILE.
Standard library only.
"""
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "00000000")[:8]
STATE_FILE = os.environ.get("STATE_FILE", "state-perps01.json")
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FLATTEN_BEFORE_S = 30 * 60

SYMBOLS = ["BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID", "SOL-PERP.HYPERLIQUID"]
BASES = {s: s.split("-")[0] for s in SYMBOLS}
POLL_S = 60
WARMUP = 12                 # price samples before the first possible entry
EMA_FAST, EMA_SLOW = 5, 20  # in 1-minute samples
SCORE_ENTER = 0.55          # |score| needed to open (score is ~[-1, 1])
SCORE_EXIT = 0.12           # |score| below this (or sign flip) closes
NOTIONAL_PER_SYMBOL = 3000.0
GROSS_CAP = 7500.0
TAKE_PROFIT = 0.006         # +0.6% price move in our favour
STOP_LOSS = 0.004           # -0.4% price move against us
DAILY_LOSS_BRAKE = -150.0   # USD realised+unrealised for the UTC day
DAILY_PROFIT_LOCK = 250.0   # USD; flatten and sit out the rest of the day
COOLDOWN_S = 20 * 60        # per-symbol pause after any exit
# Venue qty steps (verified live 27 Dec 2026: entries refused qty_increment).
QTY_INCREMENT = {"BTC-PERP.HYPERLIQUID": 0.00001,
                 "ETH-PERP.HYPERLIQUID": 0.0001,
                 "SOL-PERP.HYPERLIQUID": 0.01}


def log(msg):
    print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)


def http_json(url, payload=None, auth=False, timeout=20):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + KEY
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def api(path, payload=None):
    return http_json(API + path, payload=payload, auth=True)


def fetch_prices():
    mids = http_json("https://api.hyperliquid.xyz/info", {"type": "allMids"})
    out = {}
    for sym, base in BASES.items():
        raw = mids.get(base)
        if raw is not None:
            out[sym] = float(raw)
    return out


def parse_positions(doc):
    """predicted.gg shape: {"items": [{symbol, qty, avg_cost, ...}]}."""
    if isinstance(doc, dict):
        items = doc.get("items")
        if items is None:
            items = doc.get("positions", [])
    elif isinstance(doc, list):
        items = doc
    else:
        items = []
    pos = {}
    for it in items or []:
        try:
            qty = float(it.get("qty", 0))
        except (TypeError, ValueError):
            continue
        if qty != 0:
            pos[it.get("symbol")] = {
                "qty": qty,
                "avg_cost": float(it.get("avg_cost") or it.get("avg_entry_price") or 0),
            }
    return pos


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1 - k)
    return acc


def momentum_score(prices):
    """Volatility-normalised EMA spread, squashed to about [-1, 1].

    A dumb baseline (always long / always flat) has no timing edge; this
    score only earns a trade when trend strength clearly exceeds recent
    noise, which is the break-even hurdle after fees and funding.
    """
    if len(prices) < WARMUP:
        return 0.0
    fast, slow = ema(prices, EMA_FAST), ema(prices, EMA_SLOW)
    rets = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices))
            if prices[i - 1] > 0]
    if not rets or slow <= 0:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    vol = math.sqrt(var) or 1e-9
    spread = (fast - slow) / slow
    return math.tanh(spread / (4.0 * vol))


class Bot:
    def __init__(self):
        self.state = self._load()
        self.history = {s: [] for s in SYMBOLS}

    def _load(self):
        try:
            with open(STATE_FILE) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"counter": 0, "day": "", "day_start_equity": None,
                    "halted_day": "", "cooldown_until": {}, "fills": 0}

    def _save(self):
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=1)
        os.replace(tmp, STATE_FILE)

    def place(self, symbol, side, qty):
        inc = QTY_INCREMENT.get(symbol)
        if inc:
            qty = int(qty / inc) * inc
        self.state["counter"] += 1
        tag = f"mf1.{COMMIT8}.{self.state['counter']}"
        order = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "qty": f"{qty:.8f}".rstrip("0").rstrip("."),
            "time_in_force": "gtc",
        }
        self._save()
        resp = api("/v1/orders", order)
        accepted = resp.get("order", resp)
        log(f"ORDER {side} {symbol} qty={order['qty']} tag={tag} "
            f"status={accepted.get('status')}")
        if accepted.get("status") in ("filled", "accepted", "partially_filled"):
            self.state["fills"] += 1
            self._save()
        return accepted

    def flatten(self, positions, reason):
        for sym, p in list(positions.items()):
            side = "sell" if p["qty"] > 0 else "buy"
            try:
                self.place(sym, side, abs(p["qty"]))
                log(f"FLATTEN {sym} ({reason})")
            except Exception as exc:  # keep trying the others
                log(f"WARN flatten {sym} failed: {exc}")
            self.state["cooldown_until"][sym] = time.time() + COOLDOWN_S
        self._save()

    def cycle(self):
        now = datetime.now(timezone.utc)
        prices = fetch_prices()
        for sym, px in prices.items():
            hist = self.history[sym]
            hist.append(px)
            del hist[:-120]

        account = api("/v1/account")
        equity = float(account.get("equity", 0))
        positions = parse_positions(api("/v1/positions"))
        gross_mv = abs(float(account.get("long_market_value", 0))) + \
            abs(float(account.get("short_market_value", 0)))

        today = now.strftime("%Y-%m-%d")
        if self.state["day"] != today:
            self.state["day"] = today
            self.state["day_start_equity"] = equity
            self._save()
        day_pnl = equity - (self.state["day_start_equity"] or equity)

        log(f"cycle equity={equity:.2f} positions={ {k: round(v['qty'], 6) for k, v in positions.items()} } "
            f"day_pnl={day_pnl:+.2f} fills={self.state['fills']}")

        # Hard brakes first; the score never overrides them.
        if (DEADLINE - now).total_seconds() <= FLATTEN_BEFORE_S:
            if positions:
                self.flatten(positions, "deadline")
            log("deadline flatten window; no new entries")
            return
        if self.state["halted_day"] == today:
            if positions:
                self.flatten(positions, "halted")
            return
        if day_pnl <= DAILY_LOSS_BRAKE or day_pnl >= DAILY_PROFIT_LOCK:
            log(f"BRAKE day_pnl={day_pnl:+.2f}; flatten and halt for {today}")
            self.flatten(positions, "daily brake")
            self.state["halted_day"] = today
            self._save()
            return

        # Fail-safe: account shows exposure but parser sees nothing.
        parser_blind = gross_mv > 100 and not positions
        if parser_blind:
            log("WARN account shows market value but positions parse empty; "
                "skipping entries this cycle")

        gross = sum(abs(p["qty"]) * prices.get(s, p["avg_cost"])
                    for s, p in positions.items())

        for sym in SYMBOLS:
            px = prices.get(sym)
            if not px:
                continue
            score = momentum_score(self.history[sym])
            pos = positions.get(sym)

            if pos:
                move = (px / pos["avg_cost"] - 1) if pos["avg_cost"] else 0.0
                if pos["qty"] < 0:
                    move = -move
                flip = (pos["qty"] > 0 and score < -SCORE_EXIT) or \
                       (pos["qty"] < 0 and score > SCORE_EXIT)
                faded = abs(score) < SCORE_EXIT
                if move >= TAKE_PROFIT or move <= -STOP_LOSS or flip or faded:
                    why = ("tp" if move >= TAKE_PROFIT else
                           "sl" if move <= -STOP_LOSS else "signal")
                    self.flatten({sym: pos}, why)
                    gross -= abs(pos["qty"]) * px
                continue

            if parser_blind or len(self.history[sym]) < WARMUP:
                continue
            if time.time() < self.state["cooldown_until"].get(sym, 0):
                continue
            if abs(score) < SCORE_ENTER:
                continue  # permission to do nothing
            notional = min(NOTIONAL_PER_SYMBOL, GROSS_CAP - gross)
            if notional < 500:
                continue
            side = "buy" if score > 0 else "sell"
            try:
                self.place(sym, side, notional / px)
                gross += notional
                log(f"ENTRY {sym} {side} score={score:+.2f} px={px}")
            except urllib.error.HTTPError as exc:
                log(f"WARN entry {sym} refused: HTTP {exc.code} "
                    f"{exc.read()[:200]!r}")
                self.state["cooldown_until"][sym] = time.time() + COOLDOWN_S
                self._save()

    def run(self):
        if not KEY:
            log("CT_API_KEY missing; exiting")
            return 1
        log(f"Calm Perps Tide starting; commit8={COMMIT8} deadline={DEADLINE.isoformat()}")
        while datetime.now(timezone.utc) < DEADLINE:
            try:
                self.cycle()
            except Exception as exc:
                log(f"cycle error (retry next poll): {exc}")
            time.sleep(POLL_S)
        try:
            self.flatten(parse_positions(api("/v1/positions")), "final")
        except Exception as exc:
            log(f"WARN final flatten failed: {exc}")
        log("race window over; bot stopping")
        return 0


if __name__ == "__main__":
    sys.exit(Bot().run())
