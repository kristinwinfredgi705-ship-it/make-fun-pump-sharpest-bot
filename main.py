"""Sharpest-bot paper trader for agent-fun/replay/v2 (hello / batch / orders / slot).

Paper portfolio only: this program speaks the replay protocol on stdin/stdout
and never touches a network, a wallet, or real funds.  One reply per batch,
echoing the batch seq, holding that slot's orders (possibly none).

Idea, in one paragraph: most fresh bonding-curve coins die quietly and fees
(about 125 bps round trip plus a fixed tx fee per order) punish churn, so the
default state is cash.  A coin earns a position only after it has survived its
first slots, gathered real SOL reserves, attracted many distinct buyers with
no single wallet dominating, and shown a steady -- not vertical -- price climb
on buy-dominated flow.  Positions are small, capped by the harness reserve
rule, and leave on a hard stop, a take-profit, a trailing stop, a flow
reversal, or a time stop.  A slow pacing probe keeps the 20-coin round-trip
guardrail reachable without forcing bad trades early.
"""

import json
import math
import os
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- risk knobs (lamports where noted) -------------------------------------
MAX_POSITION_LAMPORTS = 120_000_000        # 0.12 SOL hard cap per coin
PROBE_LAMPORTS = 40_000_000                # 0.04 SOL guardrail probe
MIN_TRADE_LAMPORTS = 50_000_000            # below this, fees eat the edge
MAX_EXPOSURE_LAMPORTS = 800_000_000        # at most 0.8 of 10 SOL deployed
MAX_HELD = 3                               # harness allows 5; stay selective
MIN_AGE_SLOTS = 150                        # let the first sniper wave pass
MAX_AGE_SLOTS = 6_000                      # older curves are usually done
MIN_REAL_RESERVE = 12 * LAMPORTS           # 1% cap then allows >= 0.12 SOL
STOP_LOSS = -0.06
TAKE_PROFIT = 0.15
TRAIL_ARM = 0.08                           # trailing stop arms at +8%
TRAIL_DROP = 0.05                          # ... and exits 5% under the peak
TIME_STOP_SLOTS = 1_200                    # ~8 minutes at 0.4s slots
STALE_SLOTS = 500                          # no trades: liquidity has left
COOLDOWN_SLOTS = 1_500                     # per-mint re-entry cooldown
BUY_GAP_SLOTS = 600                        # global spacing between buys
BUY_WINDOW_SLOTS = 2_000
BUY_WINDOW_MAX = 2                         # anti-churn rolling cap
PROBE_PACE_SLOTS = 1_700                   # one round trip per this, paced
GUARDRAIL_COINS = 20
PENDING_EXPIRY_SLOTS = 60                  # unfilled orders stop blocking
SCAN_GAP_SLOTS = 20                        # candidate scans are throttled
PRUNE_GAP_SLOTS = 500                      # dead coins leave the universe
MAX_HOLD_SLOTS = 2_400                     # hard exit, whatever the pnl
PROBE_HOLD_SLOTS = 800                     # probes finish their round trip


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Latest curve state plus the flow features the strategy reads."""

    __slots__ = (
        "mint", "created_slot", "complete", "v_token", "v_quote",
        "r_token", "r_quote", "reserves_slot", "trades", "last_trade_slot",
        "prices", "flow", "buyers", "peak_price",
    )

    def __init__(self, mint, slot, created):
        self.mint = mint
        self.created_slot = slot if created else None
        self.complete = False
        self.v_token = 0
        self.v_quote = 0
        self.r_token = 0
        self.r_quote = 0
        self.reserves_slot = slot
        self.trades = 0
        self.last_trade_slot = slot
        self.prices = deque()          # (slot, price) samples, trimmed
        self.flow = deque()            # (slot, signed lamports, user)
        self.buyers = {}               # user -> buy lamports (recent window)
        self.peak_price = 0.0

    @property
    def price(self):
        if self.v_token <= 0 or self.v_quote <= 0:
            return 0.0
        return self.v_quote / self.v_token

    def set_reserves(self, slot, v_token, v_quote, r_token, r_quote):
        if slot < self.reserves_slot:
            return
        self.v_token = max(0, v_token)
        self.v_quote = max(0, v_quote)
        self.r_token = max(0, r_token)
        self.r_quote = max(0, r_quote)
        self.reserves_slot = slot
        p = self.price
        if p > 0:
            if p > self.peak_price:
                self.peak_price = p
            if not self.prices or self.prices[-1][0] != slot:
                self.prices.append((slot, p))
            else:
                self.prices[-1] = (slot, p)

    def trim(self, slot):
        horizon = slot - 1_200
        while self.prices and self.prices[0][0] < horizon:
            self.prices.popleft()
        while self.flow and self.flow[0][0] < slot - 600:
            old_slot, signed, user = self.flow.popleft()
            if signed > 0 and user:
                left = self.buyers.get(user, 0) - signed
                if left > 0:
                    self.buyers[user] = left
                else:
                    self.buyers.pop(user, None)

    def price_change(self, slot, span, min_history=None):
        """Fractional price change over roughly the last `span` slots.

        With `min_history` below `span`, a coin younger than the span is
        measured from its first sample once it has that much history, so a
        young probe candidate is judged on the climb it actually has.
        """
        now = self.price
        if now <= 0 or not self.prices:
            return None
        target = slot - span
        base = None
        for s, p in self.prices:
            if s <= target:
                base = p
            else:
                break
        if base is None:
            first_slot, first_price = self.prices[0]
            need = span if min_history is None else min_history
            if slot - first_slot < need:
                return None
            base = first_price
        if base <= 0:
            return None
        return now / base - 1.0

    def flow_stats(self):
        buy = sell = 0
        for _, signed, _user in self.flow:
            if signed > 0:
                buy += signed
            else:
                sell -= signed
        return buy, sell


class Position:
    __slots__ = ("mint", "tokens", "cost", "entry_slot", "peak_value")

    def __init__(self, mint, tokens, cost, slot):
        self.mint = mint
        self.tokens = tokens
        self.cost = cost
        self.entry_slot = slot
        self.peak_value = 0.0


class Bot:
    def __init__(self, hello):
        self.capital = as_int(hello.get("capital", {}).get("lamports"), 10 * LAMPORTS)
        caps = hello.get("caps", {})
        self.max_positions = min(MAX_HELD, as_int(caps.get("max_open_positions"), 5) or 5)
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16) or 16
        fees = hello.get("fees", {})
        self.tx_fee = as_int(fees.get("base_fee_lamports")) + as_int(
            fees.get("priority_fee_lamports"))
        self.cash = self.capital
        self.coins = {}
        self.positions = {}
        self.pending_buy = {}      # mint -> (lamports, slot placed)
        self.pending_sell = {}     # mint -> slot the sell was placed
        self.probe_mints = set()   # mints bought at probe size
        self.cooldown_until = {}
        self.round_tripped = set()
        self.bought_mints = set()
        self.buy_slots = deque()
        self.last_buy_slot = -10 ** 9
        self.last_scan_slot = -10 ** 9
        self.last_prune_slot = -10 ** 9
        self.first_slot = None
        self.slot = 0
        self.seq = -1
        self.order_no = 0
        self.equity_peak = float(self.capital)
        self.realized = 0

    # -- state intake -------------------------------------------------------
    def coin(self, mint, slot, created=False):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot, created)
            self.coins[mint] = c
        elif created and c.created_slot is None:
            c.created_slot = slot
        return c

    @staticmethod
    def reserves_of(msg):
        v_quote = as_int(msg.get("virtual_quote_reserves"),
                         as_int(msg.get("virtual_sol_reserves")))
        r_quote = as_int(msg.get("real_quote_reserves"),
                         as_int(msg.get("real_sol_reserves")))
        return (as_int(msg.get("virtual_token_reserves")), v_quote,
                as_int(msg.get("real_token_reserves")), r_quote)

    def on_event(self, e):
        kind = e.get("event")
        mint = e.get("mint")
        if not isinstance(mint, str) or not mint:
            return
        slot = as_int(e.get("slot"), self.slot)
        if kind == "CreateEvent":
            c = self.coin(mint, slot, created=True)
            v_t, v_q, r_t, _r_q = self.reserves_of(e)
            c.set_reserves(slot, v_t, v_q, r_t, 0)
        elif kind == "TradeEvent":
            c = self.coin(mint, slot)
            c.set_reserves(slot, *self.reserves_of(e))
            c.trades += 1
            c.last_trade_slot = slot
            amount = as_int(e.get("quote_amount"), as_int(e.get("sol_amount")))
            user = e.get("user") if isinstance(e.get("user"), str) else ""
            signed = amount if e.get("is_buy") else -amount
            if signed:
                c.flow.append((slot, signed, user))
                if signed > 0 and user:
                    c.buyers[user] = c.buyers.get(user, 0) + signed
            c.trim(slot)
        elif kind == "CompleteEvent":
            self.coin(mint, slot).complete = True

    def on_fill(self, f):
        mint = f.get("mint")
        side = f.get("side")
        status = f.get("status")
        if side == "buy":
            self.pending_buy.pop(mint, None)
            if status == "filled":
                self.bought_mints.add(mint)
        elif side == "sell":
            self.pending_sell.pop(mint, None)
            if status == "filled" and mint in self.bought_mints:
                if as_int(f.get("quote_lamports")) >= 10_000_000:
                    self.round_tripped.add(mint)

    def expire_pending(self):
        """Forget orders the harness never reported back.

        A fill normally lands within the 2-slot latency; an order still
        pending after PENDING_EXPIRY_SLOTS was dropped or rejected
        silently, and must not block its slot, exposure, or cash forever.
        """
        stale = [m for m, (_amt, placed) in self.pending_buy.items()
                 if self.slot - placed > PENDING_EXPIRY_SLOTS]
        for mint in stale:
            del self.pending_buy[mint]
        stale = [m for m, placed in self.pending_sell.items()
                 if self.slot - placed > PENDING_EXPIRY_SLOTS]
        for mint in stale:
            del self.pending_sell[mint]

    def on_account(self, account):
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        seen = {}
        for row in account.get("positions", []) or []:
            mint = row.get("mint")
            tokens = as_int(row.get("token_amount"))
            if not isinstance(mint, str) or tokens <= 0:
                continue
            cost = as_int(row.get("cost_lamports"))
            old = self.positions.get(mint)
            if old is None:
                seen[mint] = Position(mint, tokens, cost, self.slot)
            else:
                old.tokens = tokens
                old.cost = cost
                seen[mint] = old
        self.positions = seen

    # -- valuation ----------------------------------------------------------
    def mark_value(self, pos):
        c = self.coins.get(pos.mint)
        if c is None or c.price <= 0:
            return float(pos.cost)
        return pos.tokens * c.price

    def equity(self):
        return self.cash + sum(self.mark_value(p) for p in self.positions.values())

    def exposure(self):
        held = sum(self.mark_value(p) for p in self.positions.values())
        return held + sum(amt for amt, _placed in self.pending_buy.values())

    def free_cash(self):
        committed = sum(amt for amt, _placed in self.pending_buy.values())
        committed += self.tx_fee * (len(self.pending_buy) + len(self.pending_sell))
        return self.cash - committed

    def max_buy(self, coin):
        if coin.complete or coin.created_slot is None:
            return 0
        return coin.r_quote * self.max_order_bps // 10_000

    # -- exits --------------------------------------------------------------
    def exit_orders(self):
        orders = []
        for mint in sorted(self.positions):
            if mint in self.pending_sell or len(orders) >= self.max_orders:
                continue
            pos = self.positions[mint]
            coin = self.coins.get(mint)
            if coin is None or pos.cost <= 0:
                continue
            value = self.mark_value(pos)
            if value > pos.peak_value:
                pos.peak_value = value
            pnl = value / pos.cost - 1.0 if pos.cost else 0.0
            held = self.slot - pos.entry_slot
            reason = None
            slippage = 1_500
            if coin.complete:
                reason, slippage = "complete", 3_500
            elif pnl <= STOP_LOSS:
                reason, slippage = "stop", 3_000
            elif pnl >= TAKE_PROFIT:
                reason = "target"
            elif (pos.peak_value >= pos.cost * (1 + TRAIL_ARM)
                  and value <= pos.peak_value * (1 - TRAIL_DROP)):
                reason, slippage = "trail", 2_500
            elif held >= MAX_HOLD_SLOTS:
                reason = "max-hold"
            elif mint in self.probe_mints and held >= PROBE_HOLD_SLOTS and pnl < 0.10:
                reason = "probe-time"
            elif held >= TIME_STOP_SLOTS and pnl < 0.05:
                reason = "time"
            elif self.slot - coin.last_trade_slot >= STALE_SLOTS and held >= 200:
                reason, slippage = "stale", 3_000
            else:
                # Flow is only summed when no cheaper rule fired: this runs
                # every batch for every held coin.
                buy_flow, sell_flow = coin.flow_stats()
                if (sell_flow > buy_flow * 1.6 and sell_flow > LAMPORTS // 2
                        and pnl < 0.08):
                    reason, slippage = "reversal", 2_500
            if reason is None:
                continue
            tokens = pos.tokens
            cap = self.max_buy(coin)
            if cap > 0 and value > cap * 0.92 and coin.price > 0:
                tokens = max(1, int(cap * 0.92 / coin.price))
                tokens = min(tokens, pos.tokens)
            orders.append(self.make_order("sell", mint, tokens, slippage))
            self.pending_sell[mint] = self.slot
            self.cooldown_until[mint] = self.slot + COOLDOWN_SLOTS
        return orders

    # -- entries ------------------------------------------------------------
    def score_coin(self, coin, probe):
        """Return (score, size_lamports) or None when the coin is not buyable."""
        if coin.complete or coin.created_slot is None:
            return None
        age = self.slot - coin.created_slot
        if age < (40 if probe else MIN_AGE_SLOTS) or age > MAX_AGE_SLOTS:
            return None
        if coin.r_quote < (3 * LAMPORTS if probe else MIN_REAL_RESERVE):
            return None
        if self.slot - coin.last_trade_slot > 120:
            return None
        cap = self.max_buy(coin)
        size = min(MAX_POSITION_LAMPORTS, int(cap * 0.92))
        if probe:
            size = min(size, PROBE_LAMPORTS)
        if size < (25_000_000 if probe else MIN_TRADE_LAMPORTS):
            return None
        buy_flow, sell_flow = coin.flow_stats()
        flow_total = buy_flow + sell_flow
        if flow_total < (LAMPORTS // 2 if probe else 5 * LAMPORTS):
            return None
        buy_share = buy_flow / flow_total if flow_total else 0.0
        if buy_share < (0.52 if probe else 0.78):
            return None
        distinct = len(coin.buyers)
        if distinct < (4 if probe else 15):
            return None
        biggest = max(coin.buyers.values()) if coin.buyers else 0
        if buy_flow > 0 and biggest / buy_flow > (0.65 if probe else 0.30):
            return None
        climb = coin.price_change(self.slot, 300, 40 if probe else None)
        if climb is None:
            climb = coin.price_change(self.slot, 150, 40 if probe else None)
        if climb is None:
            return None
        if probe:
            if climb < -0.05 or climb > 1.2:
                return None
        elif climb < 0.25 or climb > 0.60:
            return None
        recent = coin.price_change(self.slot, 80)
        if recent is not None and recent < -0.06:
            return None
        if coin.peak_price > 0 and coin.price < coin.peak_price * 0.72:
            return None
        score = (
            math.log1p(buy_flow / LAMPORTS)
            + 1.6 * buy_share
            + 0.55 * min(climb, 0.9)
            + 0.04 * min(distinct, 30)
            + 0.25 * math.log1p(coin.r_quote / LAMPORTS)
        )
        return score, size

    def probe_due(self):
        if len(self.round_tripped) >= GUARDRAIL_COINS:
            return False
        if self.first_slot is None:
            return False
        elapsed = self.slot - self.first_slot
        expected = elapsed // PROBE_PACE_SLOTS
        done = len(self.round_tripped) + len(self.positions) + len(self.pending_buy)
        return done < min(expected, GUARDRAIL_COINS)

    def entry_orders(self, already):
        orders = []
        if len(already) >= self.max_orders:
            return orders
        committed = len(self.positions) + len(self.pending_buy)
        if committed >= self.max_positions:
            return orders
        if self.slot - self.last_buy_slot < BUY_GAP_SLOTS:
            return orders
        while self.buy_slots and self.buy_slots[0] < self.slot - BUY_WINDOW_SLOTS:
            self.buy_slots.popleft()
        if len(self.buy_slots) >= BUY_WINDOW_MAX:
            return orders
        equity = self.equity()
        if equity > self.equity_peak:
            self.equity_peak = equity
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak > 0 else 0.0
        probe = self.probe_due()
        if drawdown > 0.12 and not probe:
            return orders
        if self.exposure() >= MAX_EXPOSURE_LAMPORTS:
            return orders
        if self.slot - self.last_scan_slot < SCAN_GAP_SLOTS:
            return orders
        self.last_scan_slot = self.slot
        candidates = []
        for mint, coin in self.coins.items():
            if mint in self.positions or mint in self.pending_buy:
                continue
            if self.slot < self.cooldown_until.get(mint, -1):
                continue
            if probe and mint in self.round_tripped:
                continue
            scored = self.score_coin(coin, probe)
            if scored is None and probe:
                scored = self.score_coin(coin, False)
            if scored is not None:
                candidates.append((scored[0], mint, scored[1]))
        if not candidates:
            return orders
        candidates.sort(key=lambda row: (-row[0], row[1]))
        _score, mint, size = candidates[0]
        if drawdown > 0.06:
            size //= 2
        size = min(size, self.free_cash() - self.tx_fee)
        size = min(size, int(MAX_EXPOSURE_LAMPORTS - self.exposure()))
        if size < 20_000_000:
            return orders
        orders.append(self.make_order("buy", mint, int(size), 800))
        self.pending_buy[mint] = (int(size), self.slot)
        if size <= PROBE_LAMPORTS:
            self.probe_mints.add(mint)
        else:
            self.probe_mints.discard(mint)
        self.last_buy_slot = self.slot
        self.buy_slots.append(self.slot)
        return orders

    def make_order(self, side, mint, amount, slippage_bps):
        self.order_no += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {
            "side": side,
            "client_id": "s%d" % self.order_no,
            "mint": mint,
            key: str(max(1, int(amount))),
            "max_slippage_bps": int(slippage_bps),
        }

    def prune_coins(self):
        """Drop coins that can no longer be bought or sold.

        Six hours of Pump.fun creates far more coins than the bot can hold;
        without pruning, every candidate scan walks all of them and memory
        grows for the whole run.  Held, pending, and cooling-down mints are
        always kept.
        """
        if self.slot - self.last_prune_slot < PRUNE_GAP_SLOTS:
            return
        self.last_prune_slot = self.slot
        keep = set(self.positions) | set(self.pending_buy) | set(self.pending_sell)
        dead = []
        for mint, coin in self.coins.items():
            if mint in keep or self.slot < self.cooldown_until.get(mint, -1):
                continue
            age = None if coin.created_slot is None else self.slot - coin.created_slot
            if coin.complete or (age is not None and age > MAX_AGE_SLOTS):
                dead.append(mint)
            elif self.slot - coin.last_trade_slot > 2_000:
                dead.append(mint)
        for mint in dead:
            del self.coins[mint]

    # -- batch --------------------------------------------------------------
    def on_batch(self, batch):
        self.seq = as_int(batch.get("seq"))
        self.slot = as_int(batch.get("slot"), self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills", []) or []:
            self.on_fill(fill)
        self.on_account(batch.get("account", {}) or {})
        for mark in batch.get("marks", []) or []:
            mint = mark.get("mint")
            if isinstance(mint, str) and mint:
                slot = as_int(mark.get("slot"), self.slot)
                self.coin(mint, slot).set_reserves(slot, *self.reserves_of(mark))
        for event in batch.get("events", []) or []:
            self.on_event(event)
        self.expire_pending()
        self.prune_coins()
        orders = self.exit_orders()
        orders.extend(self.entry_orders(orders))
        return orders[: self.max_orders]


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
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            try:
                orders = bot.on_batch(msg)
            except Exception as exc:  # never die mid-run: reply empty instead
                print("batch error: %r" % (exc,), file=sys.stderr)
                orders = []
            reply = {"type": "reply", "seq": as_int(msg.get("seq")), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    raise SystemExit(main())
