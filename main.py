"""Pump.fun 6h paper sprint bot: capital preservation first, momentum second.

Paper portfolio of 10 SOL on the agent-fun/replay/v2 harness. The bot answers
each batch with orders decided only from that batch stream (hello, then batch
after batch, each stamped with its slot): no clock, no randomness, no network,
so the two graded executions produce byte-identical action logs.

Why this shape, from earlier pump.fun sprints:
  * Fresh launches are mostly bundled wallets dumping on late buyers, so an
    entry needs a mature curve (age since its CreateEvent, or a long observed
    tape when the create was never seen) carrying real SOL already.
  * Fees are about 1.25% each way plus a fixed tx fee per order, and the size
    cap is 1% of real reserves, so positions start tiny and only pyramid into
    strength. A false start costs a few hundredths of a SOL; a runner earns
    real size. Never all-in: total cost at risk is capped well under the
    10 SOL bankroll, which also keeps drawdown far from the 50% guardrail.
  * Exits are mechanical: hard stop-loss, trailing stop once in profit, a
    take-profit ladder (bank half, then the rest), a fade exit when net flow
    turns hard negative, a big-sell exit, and a time/staleness exit.
  * Guardrail: at least 20 coins need a >=0.01 SOL round trip. Small probe
    round trips on liquid mature curves keep that pace without risking size,
    in case genuine momentum entries are scarce in the final window.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE = 0.0125  # protocol + creator fallback, for liquidation estimates

# --- entry signal (rolling tape window, in slots) ---
WINDOW = 60            # slots of tape the momentum signal reads
MIN_AGE = 400          # slots since CreateEvent before an entry is allowed
MIN_TAPE_UNKNOWN = 30  # trades observed when the create slot is unknown
MIN_NET = 2.0          # net SOL inflow (buys - sells) inside the window
MIN_BUYS = 5
MIN_BUYERS = 5         # distinct buying wallets: no one-wallet pumps
MAX_BUYER_SHARE = 0.60
MIN_UP = 0.03          # price rise across the window
MAX_UP = 1.20          # already ran too far inside one window: skip
NEAR_HIGH = 0.92       # price now vs window high
ACCEL = 0.80           # newer-half net >= ACCEL * older-half net
MIN_RQ = 8.0           # real SOL reserves at entry: liquid, proven curves
MAX_RQ = 80.0          # past this the curve is nearly graduated; upside thin

# --- sizing: small first, pyramid into strength, hard exposure cap ---
INITIAL = 0.04         # SOL for the first buy of a position
ADD = 0.12             # SOL per pyramid add while the signal still holds
MAX_STAKE = 0.60       # SOL total cost per coin
MIN_BUY = 0.011        # smallest buy worth its tx fee
MAX_EXPOSURE = 2.5     # SOL of cost across open positions (of 10 bankroll)
MAX_MAIN = 4           # momentum positions at once; one slot stays for probes

# --- exits ---
STOP_LOSS = 0.10       # liquidation value 10% under cost: out
TRAIL_ARM = 0.06       # trailing stop arms once value reached cost * 1.06
TRAIL = 0.22           # ... and exits 22% below the best value seen
TP_HALF = 0.90         # +90% vs cost: sell half, bank the stake
TP_ALL = 2.20          # +220% vs cost: sell everything
FADE_NET = -1.5        # net SOL in window below this: flow reversed, out
BIG_SELL = 3.0         # one recorded sell this large while held: out
MAX_HOLD = 1400        # slots held at most
STALE = 300            # no trades on a held coin for this long: out
COOLDOWN = 250         # slots before the same coin may be re-entered
MAX_ENTRIES = 2        # entries per coin over the run

BUY_SLIP = 1500
SELL_SLIP = 10_000     # exits must land; slippage cap wide open

# --- guardrail probes ---
PROBE = 0.013          # SOL per probe round trip (>= 0.01 guardrail minimum)
PROBE_TARGET = 24      # distinct round-tripped coins to pace toward
PROBE_PACE_SLOTS = 40_000  # reach the target by about this many slots in
PROBE_MIN_RQ = 5.0


class Book:
    """Per-coin tape and bookkeeping."""

    __slots__ = ("created", "ticks", "entries", "cool_until", "last_trade")

    def __init__(self):
        self.created = None
        self.ticks = []        # (slot, is_buy, sol, user, price)
        self.entries = 0
        self.cool_until = -1
        self.last_trade = -1


class Held:
    __slots__ = ("since", "peak", "committed", "kind", "selling", "banked")

    def __init__(self, since, kind):
        self.since = since
        self.peak = 0.0        # best liquidation/cost ratio seen
        self.committed = 0.0   # SOL sent in buys (filled or in flight)
        self.kind = kind       # "main" or "probe"
        self.selling = False   # a sell is in flight; do not stack another
        self.banked = False    # take-profit half already sold


books = {}
held = {}
bought = {}        # mint -> filled buy lamports (guardrail accounting)
round_tripped = set()
first_slot = None


def book(mint):
    b = books.get(mint)
    if b is None:
        b = Book()
        books[mint] = b
    return b


def price_of(state, mint):
    c = state.curves.get(mint)
    if c is None or c.virtual_token_reserves <= 0:
        return 0.0
    return c.virtual_quote_reserves / c.virtual_token_reserves


def liquidation(state, mint):
    """SOL the whole holding would roughly net if sold now (curve + fees)."""
    pos = state.positions.get(mint)
    c = state.curves.get(mint)
    if pos is None or c is None or c.virtual_token_reserves <= 0:
        return 0.0
    t = pos.token_amount
    return (t * c.virtual_quote_reserves) / (c.virtual_token_reserves + t) * (1 - FEE) / SOL


def window_stats(b, slot):
    """(net, buys, buyers, max_share, up, near_high, accel_ok) over the tape window."""
    ticks = [t for t in b.ticks if t[0] > slot - WINDOW]
    if len(ticks) < MIN_BUYS:
        return None
    net = 0.0
    buys = 0
    by_user = {}
    older = newer = 0.0
    mid = slot - WINDOW // 2
    for t_slot, is_buy, sol, user, _price in ticks:
        signed = sol if is_buy else -sol
        net += signed
        if t_slot <= mid:
            older += signed
        else:
            newer += signed
        if is_buy:
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
    if buys < MIN_BUYS or len(by_user) < MIN_BUYERS:
        return None
    buy_sol = sum(by_user.values())
    max_share = max(by_user.values()) / buy_sol if buy_sol > 0 else 1.0
    first_price = ticks[0][4]
    last_price = ticks[-1][4]
    high = max(t[4] for t in ticks)
    if first_price <= 0 or high <= 0:
        return None
    up = last_price / first_price - 1.0
    near_high = last_price / high
    accel_ok = newer >= ACCEL * older if older > 0 else newer > 0
    return net, buys, len(by_user), max_share, up, near_high, accel_ok


def signal(state, mint, slot):
    """True when the coin passes every entry filter right now."""
    b = books.get(mint)
    c = state.curves.get(mint)
    if b is None or c is None or c.complete:
        return False
    if b.entries >= MAX_ENTRIES or slot < b.cool_until:
        return False
    if b.created is not None:
        if slot - b.created < MIN_AGE:
            return False
    elif len(b.ticks) < MIN_TAPE_UNKNOWN:
        return False
    rq = c.real_quote_reserves / SOL
    if rq < MIN_RQ or rq > MAX_RQ:
        return False
    stats = window_stats(b, slot)
    if stats is None:
        return False
    net, _buys, _buyers, max_share, up, near_high, accel_ok = stats
    return (
        net >= MIN_NET
        and max_share <= MAX_BUYER_SHARE
        and MIN_UP <= up <= MAX_UP
        and near_high >= NEAR_HIGH
        and accel_ok
    )


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []
    big_sell = set()

    # Ingest events into tapes; note big sells on coins we hold.
    for e in batch["events"]:
        mint = e["mint"]
        b = book(mint)
        if e["event"] == "CreateEvent":
            b.created = e["slot"]
        elif e["event"] == "TradeEvent":
            vt = int(e["virtual_token_reserves"])
            price = int(e["virtual_quote_reserves"]) / vt if vt > 0 else 0.0
            sol = int(e["quote_amount"]) / SOL
            b.ticks.append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
            if len(b.ticks) > 400:
                del b.ticks[:200]
            b.last_trade = e["slot"]
            if not e["is_buy"] and sol >= BIG_SELL and mint in held:
                big_sell.add(mint)

    # Guardrail accounting from our own fills.
    for f in batch["fills"]:
        if f.get("status") != "filled":
            continue
        if f["side"] == "buy":
            bought[f["mint"]] = bought.get(f["mint"], 0) + int(f["quote_lamports"])
        elif bought.get(f["mint"], 0) >= 10_000_000:
            round_tripped.add(f["mint"])

    # Drop bookkeeping for positions that are gone (sold, completed, flattened).
    for mint in list(held):
        if mint not in state.positions and not any(
            p.order["mint"] == mint for p in state.pending.values()
        ):
            del held[mint]

    free = state.free_cash_lamports()
    exposure = sum(
        pos.cost_lamports for pos in state.positions.values()
    ) / SOL + sum(
        int(p.order["quote_lamports"]) / SOL
        for p in state.pending.values()
        if p.order["side"] == "buy"
    )

    def send(order, sol_cost=0.0):
        nonlocal free, exposure
        if len(orders) >= caps["max_orders_per_batch"]:
            return False
        orders.append(order)
        free -= tx + int(sol_cost * SOL)
        exposure += sol_cost
        return True

    # --- exits first: capital preservation beats every entry ---
    for mint in list(held):
        h = held[mint]
        pos = state.positions.get(mint)
        if pos is None or h.selling:
            continue
        c = state.curves.get(mint)
        if c is not None and c.complete:
            continue  # the harness closes completed curves itself
        cost = pos.cost_lamports / SOL
        value = liquidation(state, mint)
        ratio = value / cost if cost > 0 else 0.0
        h.peak = max(h.peak, ratio)
        b = books.get(mint)
        stats = window_stats(b, slot) if b else None
        fade = stats is not None and stats[0] < FADE_NET
        stale = b is not None and b.last_trade >= 0 and slot - b.last_trade > STALE
        exit_all = (
            h.kind == "probe"
            or mint in big_sell
            or ratio <= 1.0 - STOP_LOSS
            or ratio >= 1.0 + TP_ALL
            or (h.peak >= 1.0 + TRAIL_ARM and ratio <= h.peak * (1.0 - TRAIL))
            or fade
            or stale
            or slot - h.since > MAX_HOLD
        )
        if exit_all:
            if send({"side": "sell", "mint": mint,
                     "token_amount": pos.token_amount, "max_slippage_bps": SELL_SLIP}):
                h.selling = True
                if b is not None:
                    b.cool_until = slot + COOLDOWN
            continue
        if not h.banked and ratio >= 1.0 + TP_HALF:
            half = pos.token_amount // 2
            if half > 0 and send({"side": "sell", "mint": mint,
                                  "token_amount": half, "max_slippage_bps": SELL_SLIP}):
                h.banked = True
                h.selling = True  # cleared next batch once the fill lands

    # A banked half-sell that has landed frees the position to exit later.
    for mint, h in held.items():
        if h.banked and h.selling and not any(
            p.order["side"] == "sell" and p.order["mint"] == mint
            for p in state.pending.values()
        ):
            h.selling = False

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    main_open = sum(1 for h in held.values() if h.kind == "main")

    # --- pyramid into strength on positions already held ---
    for mint in list(held):
        h = held[mint]
        if h.kind != "main" or h.selling or mint not in state.positions:
            continue
        if h.committed >= MAX_STAKE or exposure >= MAX_EXPOSURE:
            continue
        if not signal(state, mint, slot):
            continue
        amount = min(ADD, MAX_STAKE - h.committed, state.max_buy_lamports(mint) / SOL)
        if amount < MIN_BUY or free < int(amount * SOL) + tx:
            continue
        if send({"side": "buy", "mint": mint, "quote_lamports": int(amount * SOL),
                 "max_slippage_bps": BUY_SLIP}, amount):
            h.committed += amount

    # --- fresh momentum entries, strongest net inflow first ---
    if main_open < MAX_MAIN and slots_free > 0 and exposure < MAX_EXPOSURE:
        candidates = []
        for mint in books:
            if mint in held or mint in state.positions:
                continue
            if signal(state, mint, slot):
                stats = window_stats(books[mint], slot)
                candidates.append((-(stats[0] if stats else 0.0), mint))
        candidates.sort()
        for _neg_net, mint in candidates:
            if main_open >= MAX_MAIN or slots_free <= 0 or exposure >= MAX_EXPOSURE:
                break
            amount = min(INITIAL, state.max_buy_lamports(mint) / SOL)
            if amount < MIN_BUY or free < int(amount * SOL) + tx:
                continue
            if send({"side": "buy", "mint": mint, "quote_lamports": int(amount * SOL),
                     "max_slippage_bps": BUY_SLIP}, amount):
                held[mint] = Held(slot, "main")
                held[mint].committed = amount
                books[mint].entries += 1
                main_open += 1
                slots_free -= 1

    # --- guardrail probes: pace distinct round trips, risk almost nothing ---
    elapsed = slot - first_slot
    due = PROBE_TARGET * min(1.0, elapsed / PROBE_PACE_SLOTS)
    probe_open = any(h.kind == "probe" for h in held.values())
    # Only probe when a whole coin behind pace (or late, catching up), so an
    # early probe never squats on a coin a momentum entry wants.
    behind = len(round_tripped) + 1 <= due or (
        elapsed > 30_000 and len(round_tripped) < PROBE_TARGET
    )
    if (
        behind
        and not probe_open
        and slots_free > 0
        and free >= int(PROBE * SOL) + tx
    ):
        for mint, b in books.items():
            if mint in held or mint in round_tripped or mint in bought:
                continue
            c = state.curves.get(mint)
            if c is None or c.complete or c.real_quote_reserves / SOL < PROBE_MIN_RQ:
                continue
            if b.created is not None and slot - b.created < MIN_AGE:
                continue
            if state.max_buy_lamports(mint) < int(PROBE * SOL):
                continue
            if send({"side": "buy", "mint": mint, "quote_lamports": int(PROBE * SOL),
                     "max_slippage_bps": BUY_SLIP}, PROBE):
                held[mint] = Held(slot, "probe")
                held[mint].committed = PROBE
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
