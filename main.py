"""Pump.fun 6H paper sprint bot (agent-fun/replay/v2), standalone stdlib only.

Two sleeves, both buying only with 0 bps max slippage: an order fills only if the
price did not rise during the 2-slot latency, which filters entries that chase a
spike that already happened.

Sleeve A (conviction momentum): price up >=80% over the last 250 slots with
buy-dominated flow, sized at the per-order cap (1% of real SOL reserve).
Sleeve B (guardrail): small fixed-size momentum entries that accumulate the
>=20 round trips on distinct coins the guardrails require, capped in count and
in open positions so they never crowd out sleeve A. A B position that later
shows an A signal is topped up to A size and managed with A exits.

Exits for both: take-profit, stop-loss, trailing stop after a run, max hold.
Deterministic: no randomness, no clock, no network, sorted tie-breaks.
"""

import json
import sys

LAMPORTS = 1_000_000_000
LOOKBACK = 250

# Sleeve A parameters
A_MOM = 0.80
A_DOM = 0.65
A_RQ_LO, A_RQ_HI = 2.0, 60.0
A_MAX_AGE = 20_000
A_MIN_TRADES, A_MIN_BUYERS = 8, 5
A_MIN_BUY_VOL = 0.5 * LAMPORTS
A_MAX_DD_PEAK = 0.35
A_STAKE_CAP = 2 * LAMPORTS
A_EXIT = {"tp": 0.35, "sl": 0.18, "hold": 1500, "trail": 0.12, "trail_arm": 0.25}

# Sleeve B parameters
B_MOM = 0.0
B_DOM = 0.40
B_RQ_LO, B_RQ_HI = 1.3, 60.0
B_MAX_AGE = 20_000
B_MIN_TRADES, B_MIN_BUYERS = 5, 3
B_MIN_BUY_VOL = 0.15 * LAMPORTS
B_MAX_DD_PEAK = 0.35
B_STAKE = 12_000_000  # 0.012 SOL, just over the 0.01 SOL round-trip minimum
B_RT_TARGET = 23
B_UNTIL_ELAPSED = 90_000  # slots from first batch; final window is ~100k slots
B_MAX_OPEN_TOTAL = 3
B_EXIT = {"tp": 0.35, "sl": 0.18, "hold": 600, "trail": 0.12, "trail_arm": 0.25}

SELL_SLIPPAGE_BPS = 5000
BUY_SLIPPAGE_BPS = 0
CASH_RESERVE = 200_000_000


class Curve:
    __slots__ = ("created", "vq", "vt", "rq", "rt", "complete", "trades",
                 "buyers", "peak_price", "hist")

    def __init__(self, created, vq, vt, rq, rt):
        self.created = created
        self.vq, self.vt, self.rq, self.rt = vq, vt, rq, rt
        self.complete = False
        self.trades = 0
        self.buyers = set()
        self.peak_price = vq / vt if vt else 0.0
        self.hist = []  # (slot, price, buy_lamports, sell_lamports)

    def price(self):
        return self.vq / self.vt if self.vt else 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.fee_bps = int(fees["protocol_bps_fallback"]) + int(fees["creator_bps_fallback"])
        self.curves = {}
        self.positions = {}  # mint -> (token_amount, cost_lamports)
        self.cash = int(hello["capital"]["lamports"])
        self.pending = {}  # client_id -> order dict
        self.entry_info = {}  # mint -> {slot, peak, p0, sleeve}
        self.entered_a = set()
        self.entered_b = set()
        self.bought = {}  # mint -> filled/pending buy lamports not yet round-tripped
        self.rt_done = set()
        self.first_slot = None
        self.counter = 0

    def client_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def apply_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch["fills"]:
            sent = self.pending.pop(fill["client_id"], None)
            if fill["status"] == "filled" and fill["side"] == "buy":
                amt = int(fill["quote_lamports"])
                if amt > self.bought.get(fill["mint"], 0):
                    self.bought[fill["mint"]] = amt
            elif fill["side"] == "buy" and sent is not None:
                # Rejected/failed buy (0 bps slippage rejects often): it never
                # became a position, so it must not count toward the B target.
                mint = fill["mint"]
                if mint not in self.positions and not self._pending_for(mint):
                    if self.bought.get(mint, 0) <= int(sent["quote_lamports"]):
                        self.bought.pop(mint, None)
                    # The mint stays marked entered: one attempt per coin per
                    # sleeve, so a rejected chase is never repeated higher.
        self.cash = int(batch["account"]["cash_lamports"])
        self.positions = {}
        for pos in batch["account"]["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mint, amt in list(self.bought.items()):
            if mint not in self.positions and not self._pending_for(mint):
                if amt >= 10_000_000:
                    self.rt_done.add(mint)
                del self.bought[mint]
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                self.curves[mint] = Curve(
                    event["slot"],
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                    0,
                    int(event["real_token_reserves"]),
                )
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = Curve(None, 0, 0, 0, 0)
                    self.curves[mint] = curve
                curve.vq = int(event["virtual_quote_reserves"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.rq = int(event["real_quote_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.trades += 1
                sol = int(event["sol_amount"])
                if event["is_buy"]:
                    curve.buyers.add(event["user"])
                    curve.hist.append((slot, curve.price(), sol, 0))
                else:
                    curve.hist.append((slot, curve.price(), 0, sol))
                if curve.price() > curve.peak_price:
                    curve.peak_price = curve.price()
                self._prune(curve, slot)
            elif kind == "CompleteEvent":
                curve = self.curves.get(mint)
                if curve is not None:
                    curve.complete = True
        # Marks last: they carry reserves adjusted for our own fills, which
        # is what exit quotes must use; event reserves would understate the
        # sell proceeds of a held position and trigger stops early.
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is None:
                curve = Curve(None, 0, 0, 0, 0)
                self.curves[mark["mint"]] = curve
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
            curve.rt = int(mark["real_token_reserves"])

    def _prune(self, curve, slot):
        # Keep trades inside the lookback window plus one older anchor point.
        hist = curve.hist
        if len(hist) < 64:
            return
        cut = slot - LOOKBACK - 50
        idx = 0
        while idx < len(hist) and hist[idx][0] < cut:
            idx += 1
        if idx > 1:
            del hist[: idx - 1]

    def _pending_for(self, mint):
        return any(o["mint"] == mint for o in self.pending.values())

    def _pending_side(self, mint, side):
        return any(o["mint"] == mint and o["side"] == side for o in self.pending.values())

    def features(self, curve, slot):
        price = curve.price()
        anchor = None
        buy_vol = sell_vol = 0
        for s, hp, hb, hs in reversed(curve.hist):
            if s >= slot - LOOKBACK:
                buy_vol += hb
                sell_vol += hs
            if anchor is None and s <= slot - LOOKBACK:
                anchor = hp
                break
        if anchor is None or anchor <= 0:
            return None
        return {
            "price": price,
            "mom": price / anchor - 1.0,
            "dom": buy_vol / (buy_vol + sell_vol) if buy_vol + sell_vol > 0 else 0.0,
            "buy_vol": buy_vol,
            "dd_peak": 1.0 - price / curve.peak_price if curve.peak_price else 0.0,
        }

    def sell_proceeds(self, curve, tokens):
        if curve.vt + tokens <= 0:
            return 0
        gross = tokens * curve.vq // (curve.vt + tokens)
        if gross > curve.rq:
            gross = curve.rq
        fee = -(-gross * self.fee_bps // 10_000)
        return gross - fee

    def decide(self, batch):
        slot = batch["slot"]
        orders = []
        # Exits first: free position slots before considering entries.
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            curve = self.curves.get(mint)
            if curve is None or curve.complete or self._pending_side(mint, "sell"):
                continue
            info = self.entry_info.get(mint)
            if info is None:
                info = {"slot": slot, "peak": curve.price(), "p0": curve.price(), "sleeve": "A"}
                self.entry_info[mint] = info
            price = curve.price()
            if price > info["peak"]:
                info["peak"] = price
            proceeds = self.sell_proceeds(curve, tokens)
            ret = (proceeds - self.tx_fee) / cost - 1.0 if cost else 0.0
            ex = A_EXIT if info["sleeve"] == "A" else B_EXIT
            peak_ret = info["peak"] / info["p0"] - 1.0 if info["p0"] else 0.0
            if (
                ret >= ex["tp"]
                or ret <= -ex["sl"]
                or slot - info["slot"] >= ex["hold"]
                or (peak_ret >= ex["trail_arm"] and price <= info["peak"] * (1.0 - ex["trail"]))
            ):
                orders.append({
                    "side": "sell", "client_id": self.client_id(), "mint": mint,
                    "token_amount": str(tokens), "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.entry_info.pop(mint, None)
        open_count = len(self.positions) + len({
            o["mint"] for o in self.pending.values()
            if o["side"] == "buy" and o["mint"] not in self.positions
        })
        pending_spend = sum(
            int(o["quote_lamports"]) + self.tx_fee
            for o in self.pending.values() if o["side"] == "buy"
        )
        free_cash = self.cash - pending_spend
        rt_so_far = len(self.rt_done) + sum(
            1 for amt in self.bought.values() if amt >= 10_000_000
        )
        elapsed = slot - self.first_slot if self.first_slot is not None else 0
        cand_a, cand_b = [], []
        seen = set()
        for event in batch["events"]:
            if event["event"] != "TradeEvent":
                continue
            mint = event["mint"]
            if mint in seen:
                continue
            seen.add(mint)
            if self._pending_for(mint):
                continue
            held_b = (
                mint in self.positions
                and self.entry_info.get(mint, {}).get("sleeve") == "B"
            )
            if mint in self.positions and not held_b:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete or curve.created is None:
                continue
            age = slot - curve.created
            rq_sol = curve.rq / LAMPORTS
            feat = self.features(curve, slot)
            if feat is None:
                continue
            cap = curve.rq * self.caps["max_order_bps_of_real_reserve"] // 10_000
            if (
                mint not in self.entered_a
                and feat["mom"] >= A_MOM and feat["dom"] >= A_DOM
                and A_RQ_LO <= rq_sol <= A_RQ_HI and age <= A_MAX_AGE
                and curve.trades >= A_MIN_TRADES and len(curve.buyers) >= A_MIN_BUYERS
                and feat["buy_vol"] >= A_MIN_BUY_VOL and feat["dd_peak"] <= A_MAX_DD_PEAK
            ):
                stake = min(cap * 99 // 100, A_STAKE_CAP)
                if stake >= 11_000_000:
                    cand_a.append((-feat["mom"], mint, stake, feat["price"]))
                    continue
            if (
                mint not in self.positions
                and mint not in self.entered_b and mint not in self.entered_a
                and rt_so_far < B_RT_TARGET and elapsed < B_UNTIL_ELAPSED
                and feat["mom"] >= B_MOM and feat["dom"] >= B_DOM
                and B_RQ_LO <= rq_sol <= B_RQ_HI and age <= B_MAX_AGE
                and curve.trades >= B_MIN_TRADES and len(curve.buyers) >= B_MIN_BUYERS
                and feat["buy_vol"] >= B_MIN_BUY_VOL and feat["dd_peak"] <= B_MAX_DD_PEAK
            ):
                stake = min(cap * 99 // 100, B_STAKE)
                if stake >= 10_500_000:
                    cand_b.append((-feat["mom"], mint, stake, feat["price"]))
        max_orders = self.caps["max_orders_per_batch"]
        for sleeve, cands, open_limit in (
            ("A", cand_a, self.caps["max_open_positions"]),
            ("B", cand_b, B_MAX_OPEN_TOTAL),
        ):
            cands.sort()
            for _neg_mom, mint, stake, price in cands:
                if open_count >= open_limit or len(orders) >= max_orders:
                    break
                if free_cash < stake + self.tx_fee + CASH_RESERVE:
                    continue
                order = {
                    "side": "buy", "client_id": self.client_id(), "mint": mint,
                    "quote_lamports": str(stake), "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
                orders.append(order)
                if mint not in self.positions:
                    open_count += 1
                free_cash -= stake + self.tx_fee
                if stake > self.bought.get(mint, 0):
                    self.bought[mint] = stake
                if sleeve == "A":
                    self.entered_a.add(mint)
                    self.entry_info[mint] = {
                        "slot": slot, "peak": price, "p0": price, "sleeve": "A",
                    }
                else:
                    self.entered_b.add(mint)
                    self.entry_info[mint] = {
                        "slot": slot, "peak": price, "p0": price, "sleeve": "B",
                    }
        for order in orders:
            self.pending[order["client_id"]] = order
        return orders


def main():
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
        elif kind == "batch":
            orders = []
            if bot is not None:
                try:
                    bot.apply_batch(msg)
                    orders = bot.decide(msg)
                except Exception:
                    orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
