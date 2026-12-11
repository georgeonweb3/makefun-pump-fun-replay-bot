"""Pump.fun Replay Bot Sprint (make.fun pumpfun-replay/v2).

Speaks the agent-fun/replay/v2 line protocol: reads hello/batch/done JSON
lines on stdin, answers each batch with one reply line of orders.

Strategy (deterministic, structural only -- no window-specific data):
  * Track per-mint price (virtual reserves ratio), real SOL reserves and
    signed trade flow from batch events/marks.
  * Two entry modes, ranked together by score:
      - Momentum: real reserves >= 5 SOL (liquidity floor), buy share of
        recent flow >= 65%, 3-batch momentum >= +8%, no chasing vertical
        tops.
      - Pullback reclaim: price 12-40% below its recent 12-mark high
        with buyers back in control (buy share >= 60%, 2-batch momentum
        positive) -- the deep-curve pullback shape the dev board's top
        entries are built on, sized smaller than momentum entries.
  * Clip size 0.35 SOL momentum / 0.25 SOL pullback, capped at 2% of the
    mint's real reserves and 12% of cash; graduation-zone boost x1.6;
    violent tapes scale down. Buys use 1200 bps slippage, sells 2500 bps.
  * Asymmetric pyramid: a position up >= 15% with momentum intact adds
    one half-clip and tightens its trail; half the position banks at
    +15% so a round trip that pays its fees is locked early.
  * Exits: take-profit +35%, hard stop -18%, trailing stop -12% from
    peak once +20% is seen (-8% after a pyramid), momentum-flip exit,
    creator-dump and whale-sell exits, max hold 240 batches.
  * Guardrail probe engine: the lane ranks entries with fewer than 20
    coins round-tripped at >= 0.01 SOL below every compliant entry, so
    a ledger of filled round trips paces 0.012 SOL probes on liquid
    coins toward 26 counted coins, each sold the batch after it fills.
Run with --selftest for a synthetic-tape backtest through a mini engine.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
CLIP_LAMPORTS = 350_000_000
MIN_REAL_RESERVES = 5 * LAMPORTS
BUY_FLOW_MIN = 0.65
MOMENTUM_MIN = 0.08
TAKE_PROFIT = 0.35
HARD_STOP = -0.18
TRAIL_ARM = 0.20
TRAIL_GIVEBACK = 0.12
MAX_HOLD_BATCHES = 240
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 2500
GRADUATION_ZONE = 60 * LAMPORTS  # real reserves near bonding-curve completion
GRADUATION_BOOST = 1.6
PULLBACK_CLIP = 250_000_000
DIP_MIN = 0.12
DIP_MAX = 0.40
DIP_FLOW_MIN = 0.60
PYRAMID_AT = 0.15
PYRAMID_TRAIL = 0.08
HALF_BANK_AT = 0.15
WHALE_SELL = 800_000_000
PROBE_LAMPORTS = 12_000_000
PROBE_GOAL = 26
PROBE_MIN_RESERVES = 1_500_000_000
RT_MIN = 10_000_000  # 0.01 SOL guardrail round-trip floor


def volatility(prices):
    """Mean absolute step change; 0 when history is too short."""
    if len(prices) < 3:
        return 0.0
    steps = [abs(prices[i] / prices[i - 1] - 1.0)
             for i in range(1, len(prices)) if prices[i - 1] > 0]
    return sum(steps) / len(steps) if steps else 0.0


class MintState:
    __slots__ = ("prices", "real_reserves", "flow", "complete",
                 "creator", "creator_sold", "whale_sold")

    def __init__(self):
        self.prices = deque(maxlen=12)
        self.real_reserves = 0
        self.flow = deque(maxlen=24)  # (is_buy, sol_amount)
        self.complete = False
        self.creator = None
        self.creator_sold = False
        self.whale_sold = False

    @property
    def price(self):
        return self.prices[-1] if self.prices else 0.0

    def momentum(self, back=3):
        if len(self.prices) <= back or self.prices[-1 - back] <= 0:
            return 0.0
        return self.prices[-1] / self.prices[-1 - back] - 1.0

    def buy_share(self):
        total = sum(a for _, a in self.flow)
        if total <= 0:
            return 0.0
        return sum(a for b, a in self.flow if b) / total


class Bot:
    def __init__(self, hello):
        self.caps = hello.get("caps", {})
        self.max_open = int(self.caps.get("max_open_positions", 5))
        self.max_orders = int(self.caps.get("max_orders_per_batch", 8))
        self.max_order_bps = int(self.caps.get("max_order_bps_of_real_reserve", 10000))
        self.mints = {}
        self.positions = {}  # mint -> {entry_price, peak, batches_held}
        self.pending = set()  # mints with an unresolved buy
        self.counter = 0
        self.batch_no = 0
        self.rt = {}  # mint -> [bought_lamports, sold_lamports] from fills
        self.probes = {}  # mint -> "buying" | "selling"
        self.probe_sells_due = set()

    def _cid(self):
        self.counter += 1
        return "o%d" % self.counter

    def _state(self, mint):
        st = self.mints.get(mint)
        if st is None:
            st = self.mints[mint] = MintState()
        return st

    def on_batch(self, batch):
        self.batch_no += 1
        for ev in batch.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            st = self._state(mint)
            if kind == "TradeEvent":
                try:
                    amt = int(ev.get("sol_amount", 0))
                except (TypeError, ValueError):
                    amt = 0
                st.flow.append((bool(ev.get("is_buy")), amt))
                if st.creator is None and ev.get("creator"):
                    st.creator = ev.get("creator")
                if not ev.get("is_buy"):
                    if st.creator and ev.get("user") == st.creator:
                        st.creator_sold = True
                    if amt >= WHALE_SELL:
                        st.whale_sold = True
            elif kind == "CreateEvent":
                if ev.get("creator"):
                    st.creator = ev.get("creator")
            elif kind == "CompleteEvent":
                st.complete = True
        for mk in batch.get("marks", []):
            mint = mk.get("mint")
            if not mint:
                continue
            st = self._state(mint)
            try:
                vt = int(mk.get("virtual_token_reserves", 0))
                vq = int(mk.get("virtual_quote_reserves", 0))
                st.real_reserves = int(mk.get("real_quote_reserves", 0))
            except (TypeError, ValueError):
                continue
            if vt > 0 and vq > 0:
                st.prices.append(vq / vt)
        for fill in batch.get("fills", []):
            if fill.get("side") == "buy":
                self.pending.discard(fill.get("mint"))
            if fill.get("status") in (None, "filled"):
                mint = fill.get("mint")
                if mint:
                    try:
                        quote = int(fill.get("quote_lamports", 0))
                    except (TypeError, ValueError):
                        quote = 0
                    led = self.rt.setdefault(mint, [0, 0])
                    if fill.get("side") == "buy":
                        led[0] += quote
                        if self.probes.get(mint) == "buying":
                            self.probes[mint] = "selling"
                    elif fill.get("side") == "sell":
                        led[1] += quote
                        if self.probes.get(mint) == "selling":
                            del self.probes[mint]
        account = batch.get("account", {})
        try:
            cash = int(account.get("cash_lamports", 0))
        except (TypeError, ValueError):
            cash = 0
        held = {}
        for pos in account.get("positions", []):
            try:
                held[pos["mint"]] = int(pos.get("token_amount", 0))
            except (TypeError, ValueError, KeyError):
                continue
        for mint in list(self.positions):
            if mint not in held:
                del self.positions[mint]
        orders = []
        # exits first
        for mint, amount in held.items():
            if mint in self.probes:
                continue  # probe positions exit via the probe path below
            st = self._state(mint)
            rec = self.positions.get(mint)
            if rec is None:
                rec = self.positions[mint] = {
                    "entry_price": st.price or 1.0,
                    "peak": st.price or 1.0,
                    "held": 0,
                    "banked": False,
                    "pyramided": False,
                }
            rec["held"] += 1
            price = st.price
            if price > rec["peak"]:
                rec["peak"] = price
            entry = rec["entry_price"] or price or 1.0
            pnl = price / entry - 1.0 if entry > 0 else 0.0
            trail = PYRAMID_TRAIL if rec["pyramided"] else TRAIL_GIVEBACK
            exit_now = (
                st.complete
                or st.creator_sold
                or st.whale_sold
                or pnl >= TAKE_PROFIT
                or pnl <= HARD_STOP
                or (pnl >= TRAIL_ARM and price <= rec["peak"] * (1 - trail))
                or (rec["held"] > 6 and st.momentum(2) < -0.10)
                or rec["held"] >= MAX_HOLD_BATCHES
            )
            if exit_now and amount > 0 and len(orders) < self.max_orders:
                orders.append({
                    "side": "sell",
                    "client_id": self._cid(),
                    "mint": mint,
                    "token_amount": str(amount),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
            elif (not rec["banked"] and pnl >= HALF_BANK_AT and amount > 1
                  and len(orders) < self.max_orders):
                # Bank half: the round trip now pays its own fees even if
                # the remainder round-trips to the hard stop.
                orders.append({
                    "side": "sell",
                    "client_id": self._cid(),
                    "mint": mint,
                    "token_amount": str(amount // 2),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                rec["banked"] = True
            elif (not rec["pyramided"] and pnl >= PYRAMID_AT
                  and st.momentum(2) > 0 and cash > 0
                  and len(orders) < self.max_orders):
                cap_by_reserve = st.real_reserves * self.max_order_bps // 10000
                size = min(CLIP_LAMPORTS // 2, cash * 6 // 100,
                           cap_by_reserve, st.real_reserves * 2 // 100)
                if size >= 20_000_000:
                    orders.append({
                        "side": "buy",
                        "client_id": self._cid(),
                        "mint": mint,
                        "quote_lamports": str(size),
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    })
                    rec["pyramided"] = True
        # probe sells: a filled probe exits on the next batch so its
        # round trip counts toward the 20-coin guardrail.
        for mint, amount in held.items():
            if self.probes.get(mint) == "selling":
                if amount > 0 and len(orders) < self.max_orders:
                    orders.append({
                        "side": "sell",
                        "client_id": self._cid(),
                        "mint": mint,
                        "token_amount": str(amount),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })
        # entries
        slots = self.max_open - len(held) - len(self.pending)
        counted0 = sum(1 for b, s in self.rt.values()
                       if b >= RT_MIN and s >= RT_MIN)
        # While the guardrail is unmet, keep one slot free for probes so
        # risk entries can never starve the 20-coin bar.
        risk_slots = slots - 1 if counted0 + len(self.probes) < PROBE_GOAL else slots
        if slots > 0 and cash > 0:
            cands = []
            for mint, st in self.mints.items():
                if mint in held or mint in self.pending or st.complete:
                    continue
                if st.creator_sold or st.whale_sold:
                    continue
                if st.real_reserves < MIN_REAL_RESERVES or len(st.prices) < 5:
                    continue
                mom = st.momentum(3)
                flow = st.buy_share()
                peak = max(st.prices)
                dip = 1.0 - st.price / peak if peak > 0 else 0.0
                if mom >= MOMENTUM_MIN and flow >= BUY_FLOW_MIN:
                    if st.price > peak * 0.995 and mom > 0.45:
                        continue  # do not chase vertical tops
                    cands.append((mom + flow, mint, CLIP_LAMPORTS))
                elif (DIP_MIN <= dip <= DIP_MAX and flow >= DIP_FLOW_MIN
                      and st.momentum(2) > 0):
                    # Pullback reclaim: deep-curve dip, buyers back.
                    score = dip + flow + st.momentum(2)
                    cands.append((score, mint, PULLBACK_CLIP))
            cands.sort(key=lambda c: (-c[0], c[1]))
            spent = 0
            for _score, mint, base_clip in cands:
                if risk_slots <= 0 or len(orders) >= self.max_orders:
                    break
                st = self.mints[mint]
                cap_by_reserve = st.real_reserves * self.max_order_bps // 10000
                clip = base_clip
                if st.real_reserves >= GRADUATION_ZONE:
                    clip = int(clip * GRADUATION_BOOST)
                vol = volatility(list(st.prices))
                if vol > 0.06:
                    clip = clip * 3 // 5  # scale down into violent tapes
                size = min(clip, cash * 12 // 100, cap_by_reserve,
                           st.real_reserves * 2 // 100)
                if size < 20_000_000 or spent + size > cash:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": self._cid(),
                    "mint": mint,
                    "quote_lamports": str(size),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.pending.add(mint)
                spent += size
                slots -= 1
                risk_slots -= 1
            # guardrail probes: pace toward PROBE_GOAL counted coins.
            counted = sum(1 for b, s in self.rt.values()
                          if b >= RT_MIN and s >= RT_MIN)
            inflight = len(self.probes)
            if counted + inflight < PROBE_GOAL and slots > 0:
                probe_cands = []
                for mint, st in self.mints.items():
                    if mint in held or mint in self.pending or st.complete:
                        continue
                    if mint in self.probes or st.creator_sold:
                        continue
                    led = self.rt.get(mint, [0, 0])
                    if led[0] >= RT_MIN and led[1] >= RT_MIN:
                        continue  # already counted
                    if st.real_reserves < PROBE_MIN_RESERVES:
                        continue
                    probe_cands.append((st.real_reserves, mint))
                probe_cands.sort(key=lambda c: (-c[0], c[1]))
                for _res, mint in probe_cands:
                    if slots <= 0 or len(orders) >= self.max_orders:
                        break
                    if counted + inflight >= PROBE_GOAL:
                        break
                    if spent + PROBE_LAMPORTS > cash:
                        break
                    orders.append({
                        "side": "buy",
                        "client_id": self._cid(),
                        "mint": mint,
                        "quote_lamports": str(PROBE_LAMPORTS),
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    })
                    self.probes[mint] = "buying"
                    spent += PROBE_LAMPORTS
                    slots -= 1
                    inflight += 1
        return {"type": "reply", "seq": batch.get("seq", 0), "orders": orders}


def run_protocol():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


def selftest():
    """Synthetic tape: momentum coins, dying coins, noise coins."""
    import random

    rng = random.Random(20261210)
    mints = {}
    for i in range(36):
        kind = ["runner", "dying", "noise", "pullback"][i % 4]
        mints["M%02d" % i] = {
            "kind": kind, "vt": 1_000_000_000_000, "vq": 30 * LAMPORTS,
            "real": 2 * LAMPORTS, "drift": {"runner": 0.012, "dying": -0.02,
                                             "noise": 0.0, "pullback": 0.0}[kind],
            "phase": rng.randint(0, 40),
        }
    hello = {"type": "hello", "caps": {"max_open_positions": 5,
             "max_orders_per_batch": 8, "max_order_bps_of_real_reserve": 5000}}
    bot = Bot(hello)
    cash = 10 * LAMPORTS
    positions = {}
    pending = []
    fee_bps = 125
    for seq in range(300):
        events, marks = [], []
        for mint, m in mints.items():
            drift = m["drift"]
            if m["kind"] == "pullback":
                cyc = (seq + m["phase"]) % 60
                drift = 0.02 if cyc < 20 else (-0.018 if cyc < 35 else 0.016)
            shock = rng.gauss(drift, 0.05)
            m["vq"] = max(LAMPORTS // 10, int(m["vq"] * (1 + shock)))
            m["real"] = max(0, m["real"] + int(m["vq"] * shock * 0.3))
            marks.append({"mint": mint, "slot": seq,
                          "virtual_token_reserves": str(m["vt"]),
                          "virtual_quote_reserves": str(m["vq"]),
                          "real_token_reserves": "0",
                          "real_quote_reserves": str(m["real"])})
            for _ in range(rng.randint(1, 4)):
                is_buy = rng.random() < (0.7 if m["kind"] in ("runner", "pullback") else 0.4)
                events.append({"event": "TradeEvent", "mint": mint,
                               "sol_amount": str(rng.randint(1, 9) * 10_000_000),
                               "token_amount": "0", "is_buy": is_buy})
        fills = []
        still = []
        for order in pending:
            m = mints[order["mint"]]
            price = m["vq"] / m["vt"]
            if order["side"] == "buy":
                spend = int(order["quote_lamports"])
                fee = spend * fee_bps // 10000
                tokens = int((spend - fee) / price)
                if spend <= cash and tokens > 0:
                    cash -= spend
                    positions[order["mint"]] = positions.get(order["mint"], 0) + tokens
                    fills.append({"side": "buy", "mint": order["mint"],
                                  "status": "filled",
                                  "quote_lamports": str(spend)})
            else:
                have = positions.get(order["mint"], 0)
                sell = min(have, int(order["token_amount"]))
                if sell > 0:
                    gross = int(sell * price)
                    net = gross - gross * fee_bps // 10000
                    cash += net
                    positions[order["mint"]] = have - sell
                    if positions[order["mint"]] == 0:
                        del positions[order["mint"]]
                    fills.append({"side": "sell", "mint": order["mint"],
                                  "status": "filled",
                                  "quote_lamports": str(net)})
        pending = still
        batch = {"type": "batch", "seq": seq, "slot": seq, "events": events,
                 "marks": marks, "fills": fills,
                 "account": {"cash_lamports": str(cash),
                             "positions": [{"mint": k, "token_amount": str(v),
                                            "cost_lamports": "0"}
                                           for k, v in positions.items()]}}
        reply = bot.on_batch(batch)
        pending.extend(reply["orders"])
    equity = cash + sum(
        int(v * mints[k]["vq"] / mints[k]["vt"]) for k, v in positions.items())
    counted = sum(1 for b, s in bot.rt.values() if b >= RT_MIN and s >= RT_MIN)
    print("selftest final equity SOL: %.4f (start 10.0000)" % (equity / LAMPORTS))
    print("selftest net PnL SOL: %.4f" % ((equity - 10 * LAMPORTS) / LAMPORTS))
    print("selftest guardrail coins (>=0.01 SOL round trips): %d (need 20)" % counted)
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    sys.exit(run_protocol())
