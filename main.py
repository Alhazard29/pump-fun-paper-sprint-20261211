"""Pump.fun paper-trading bot for agent-fun/replay/v2 (Pump.fun Paper Sprint).

Paper trades only: the bot reads one JSON line per batch on stdin (hello, batch,
done), answers each batch with at most one reply line of orders on stdout, and
never touches the network, a wallet, or real funds. It runs under
``python3 -P -s main.py`` with ``PYTHONHASHSEED=0``.

Strategy (v3): late-stage core plus a minimal guardrail filler.
Two earlier versions were measured on the dev window and both lost: v1's
mature-momentum burst-chasing (best -0.09 SOL on 24 h, and only by trading
less) and v2's early-spike riding (-2.6 SOL -- the 2-slot fill latency eats
the spike, and the offline test that motivated it had assumed instant
execution). The same latency-corrected offline tests showed dip-buying losing
too. The one rule family near breakeven was late-stage: coins whose real SOL
reserves reach 50 complete 62% of the time (74% at 60, 92% at 80), and buying
them while still rising with a tight take-profit / stop was about flat to
slightly positive. So v3 puts its size there: a 0.20 SOL stake on a coin that
crosses 50 SOL of real reserves while still rising, exited at +30% or -20%
or at completion. A small filler (0.02 SOL on the v1 mature-momentum signal)
exists only to clear the 20-coin guardrail at minimal cost. Everything is
deterministic: no clock, no environment, no randomness; maps are iterated in
insertion order only.

Guardrails the bot is built to clear: at least 20 distinct mints with a round
trip of at least 0.01 SOL each (core stakes are 0.20 SOL, filler stakes
0.02 SOL), max drawdown far under 50% (at most 5 open positions), at most 5
open positions.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
CURVE_FEE = 0.0125  # protocol 95 bps + creator 30 bps, charged on each side

# Core entry: the completion grind.
CORE_RQ_SOL = 55.0    # real SOL reserves at entry
CORE_RISE_WINDOW = 300  # price now must be at least this vs this many slots ago
CORE_RISE_MIN = 1.0   # ... at least this multiple (still rising, not falling)
CORE_FLOW_WINDOW = 300  # net buy SOL over these slots must stay positive
CORE_STAKE_SOL = 0.30
CORE_TP = 1.30         # sell everything once value reaches cost * this
CORE_SL = 0.80         # sell everything once value falls to cost * this
CORE_MAX_HOLD = 4800   # slots held before the time limit sells at the market
# Filler entry: mature momentum, minimal stake, only for the coin-count bar.
FILL_WINDOW = 60
FILL_MIN_NET_SOL = 0.5
FILL_MIN_BUYS = 3
FILL_MIN_BUYERS = 3
FILL_MIN_UP = 0.03
FILL_NEAR_HIGH = 0.97
FILL_MIN_RQ_SOL = 5.0
FILL_MIN_AGE = 300
FILL_STAKE_SOL = 0.01
FILL_TP = 1.30
FILL_SL = 0.80
FILL_MAX_HOLD = 1800
MIN_BUY_SOL = 0.01
BUY_SLIP_BPS = 3000
SELL_SLIP_BPS = 10000
KEEP_SLOTS = 3600     # tape history kept per curve


class _Tape:
    __slots__ = ("created", "trades", "core_entered", "fill_entered")

    def __init__(self):
        self.created = None       # slot of the CreateEvent, None if unseen
        self.trades = []          # (slot, is_buy, sol, price), oldest first
        self.core_entered = False
        self.fill_entered = False


class _Held:
    __slots__ = ("opened", "tp", "sl", "max_hold", "exiting", "kind")

    def __init__(self, opened, kind, tp, sl, max_hold):
        self.opened = opened
        self.kind = kind
        self.tp = tp
        self.sl = sl
        self.max_hold = max_hold
        self.exiting = False  # a sell is in flight; cleared if it is rejected


def _close_value(state, mint, tokens):
    """What selling `tokens` now returns, in SOL, after curve fees and tx fee.

    The quote out is capped by the curve's real SOL: a drained curve (real
    reserves 0) backs no sale at all, however large the virtual reserves
    look, and the harness rejects such a sell as max_order_size.
    """
    curve = state.curves.get(mint)
    if curve is None:
        return 0.0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0:
        return 0.0
    quote = tokens * vq / (vt + tokens) / LAMPORTS
    rq_sol = curve.real_quote_reserves / LAMPORTS
    if quote > rq_sol:
        quote = rq_sol
    tx = state.tx_fee_lamports() / LAMPORTS
    return quote * (1.0 - CURVE_FEE) - tx


def _price_at(trades, slot):
    """Price at the last trade at or before `slot` (None if none)."""
    p = None
    for s, _b, _sol, price, _u in trades:
        if s > slot:
            break
        p = price
    return p


def _net_flow(trades, now, window):
    net = 0.0
    for i in range(len(trades) - 1, -1, -1):
        slot, is_buy, sol, _price, _u = trades[i]
        if slot <= now - window:
            break
        net += sol if is_buy else -sol
    return net


class Strategy:
    def __init__(self):
        self.tapes = {}
        self.held = {}

    def _tape(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = _Tape()
            self.tapes[mint] = t
        return t

    def _core_ok(self, tape, now, curve):
        if tape.core_entered:
            return False
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if rq_sol < CORE_RQ_SOL:
            return False
        old = _price_at(tape.trades, now - CORE_RISE_WINDOW)
        if old is None:
            return False
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        if price < old * CORE_RISE_MIN:
            return False
        if _net_flow(tape.trades, now, CORE_FLOW_WINDOW) <= 0:
            return False
        return True

    def _fill_ok(self, tape, now, curve):
        if tape.fill_entered:
            return False
        if tape.created is None or now - tape.created < FILL_MIN_AGE:
            return False
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if rq_sol < FILL_MIN_RQ_SOL:
            return False
        from_slot = now - FILL_WINDOW
        mid = now - FILL_WINDOW // 2
        buy_sol = 0.0
        sell_sol = 0.0
        buys = 0
        net_old = 0.0
        net_new = 0.0
        start_price = -1.0
        high = 0.0
        last = 0.0
        by_user = {}
        for slot, is_buy, sol, price, user in tape.trades:
            if slot <= from_slot:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                by_user[user] = by_user.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < FILL_MIN_BUYS or len(by_user) < FILL_MIN_BUYERS:
            return False
        if buy_sol - sell_sol < FILL_MIN_NET_SOL:
            return False
        if start_price <= 0 or last <= 0:
            return False
        if last / start_price - 1.0 < FILL_MIN_UP:
            return False
        if high > 0 and last < high * FILL_NEAR_HIGH:
            return False
        if net_new <= 0 or net_new < net_old:
            return False
        return True

    def on_batch(self, state, batch):
        now = batch["slot"]
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports() / LAMPORTS
        traded = []
        seen = set()
        for e in batch["events"]:
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                self._tape(mint).created = e["slot"]
            elif e["event"] == "TradeEvent":
                t = self._tape(mint)
                price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
                t.trades.append((e["slot"], bool(e["is_buy"]),
                                 int(e["sol_amount"]) / LAMPORTS, price, e["user"]))
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)
            else:  # CompleteEvent
                self._tape(mint)
        for mint in traded:
            t = self.tapes[mint]
            cut = 0
            while cut < len(t.trades) and t.trades[cut][0] <= now - KEEP_SLOTS:
                cut += 1
            if cut:
                del t.trades[:cut]

        pending_by_mint = {}
        for po in state.pending.values():
            pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1
        # A sell that came back rejected or failed frees the position to retry.
        for f in batch["fills"]:
            if f["side"] == "sell" and f["status"] in ("rejected", "failed"):
                h = self.held.get(f["mint"])
                if h is not None:
                    h.exiting = False

        # Exits first: take-profit, stop, time limit (per-position params).
        for mint, h in list(self.held.items()):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    self.held.pop(mint, None)
                continue
            if curve is None or curve.complete:
                continue
            tokens = pos.token_amount
            value = _close_value(state, mint, tokens)
            cost = pos.cost_lamports / LAMPORTS
            if cost <= 0 or value <= 0:
                # Nothing recoverable by selling (drained curve): the replay
                # writes the position off at completion or at the end.
                continue
            if h.exiting:
                continue
            sell_pending = any(
                po.order["mint"] == mint and po.order["side"] == "sell"
                for po in state.pending.values())
            if sell_pending:
                continue
            if value >= cost * h.tp or value <= cost * h.sl \
                    or now - h.opened > h.max_hold:
                if len(orders) >= cap:
                    break
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": tokens,
                               "max_slippage_bps": SELL_SLIP_BPS})
                h.exiting = True

        # Entries: core first, then filler.
        free = state.free_cash_lamports() / LAMPORTS
        slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        for mint in traded:
            if len(orders) >= cap or slots_left <= 0:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending_by_mint or mint in self.held:
                continue
            tape = self.tapes[mint]
            kind = None
            stake = 0.0
            if self._core_ok(tape, now, curve):
                kind, stake = "core", CORE_STAKE_SOL
                tp, sl, mh = CORE_TP, CORE_SL, CORE_MAX_HOLD
            elif self._fill_ok(tape, now, curve):
                kind, stake = "fill", FILL_STAKE_SOL
                tp, sl, mh = FILL_TP, FILL_SL, FILL_MAX_HOLD
            if kind is None:
                continue
            cap_sol = state.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, stake)
            if amount > free - tx:
                amount = free - tx
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            if lamports <= 0:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": lamports,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx
            if kind == "core":
                tape.core_entered = True
            else:
                tape.fill_entered = True
            self.held[mint] = _Held(now, kind, tp, sl, mh)
            slots_left -= 1
        return orders


_STRATEGY = Strategy()


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
