#!/usr/bin/env python3
"""Pump.fun 6H paper sprint bot: liquidity-momentum with hard exits.

Protocol v2 NDJSON: hello, batch..., done on stdin; one reply per batch
on stdout echoing seq. Standard library only.
"""
import json
import sys

SOL = 1_000_000_000
STAKE = SOL // 20            # 0.05 SOL per coin
MIN_BUY = SOL // 200         # 0.005 SOL floor
SLIPPAGE_BPS = 3000
TAKE_PROFIT = 2.2            # sell when marked value >= 2.2x cost
STOP_LOSS = 0.55             # sell when marked value <= 0.55x cost
MAX_HOLD_BATCHES = 900  # stale positions are flattened, win or lose


class Coin:
    __slots__ = ("first_price", "price", "buys", "net_sol", "reserve",
                 "born_batch", "decided", "peak")

    def __init__(self, price, reserve, batch_no):
        self.first_price = price
        self.price = price
        self.buys = 0
        self.net_sol = 0
        self.reserve = reserve
        self.born_batch = batch_no
        self.decided = False
        self.peak = price


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def price_of(event):
    vs = as_int(event.get("virtual_sol_reserves") or event.get("virtual_quote_reserves"))
    vt = as_int(event.get("virtual_token_reserves"))
    if vs > 0 and vt > 0:
        return vs / vt
    return 0.0


def main():
    caps = {}
    coins = {}
    held_since = {}
    batch_no = 0
    counter = 0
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
            caps = msg.get("caps") or {}
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        batch_no += 1
        account = msg.get("account") or {}
        cash = as_int(account.get("cash_lamports"))
        positions = {p["mint"]: p for p in account.get("positions") or []}
        for mint in positions:
            held_since.setdefault(mint, batch_no)
        for mint in list(held_since):
            if mint not in positions:
                del held_since[mint]

        touched = []
        for event in msg.get("events") or []:
            mint = event.get("mint")
            if not mint:
                continue
            price = price_of(event)
            reserve = as_int(event.get("real_sol_reserves") or event.get("real_quote_reserves"))
            coin = coins.get(mint)
            if coin is None:
                if price <= 0:
                    continue
                coin = Coin(price, reserve, batch_no)
                coins[mint] = coin
            if price > 0:
                coin.price = price
                coin.peak = max(coin.peak, price)
            if reserve > 0:
                coin.reserve = reserve
            if event.get("event") == "TradeEvent" or "is_buy" in event:
                amount = as_int(event.get("sol_amount") or event.get("quote_amount"))
                if event.get("is_buy"):
                    coin.buys += 1
                    coin.net_sol += amount
                else:
                    coin.net_sol -= amount
            if mint not in touched:
                touched.append(mint)
        for mark in msg.get("marks") or []:
            mint = mark.get("mint")
            coin = coins.get(mint)
            if coin is None:
                continue
            price = price_of(mark)
            if price > 0:
                coin.price = price
                coin.peak = max(coin.peak, price)
            reserve = as_int(mark.get("real_quote_reserves"))
            if reserve > 0:
                coin.reserve = reserve

        orders = []
        max_orders = as_int(caps.get("max_orders_per_batch"), 10) or 10
        max_positions = as_int(caps.get("max_open_positions"), 20) or 20
        order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 10000) or 10000

        # Exits first: take profit, stop loss, trailing drop, stale hold.
        for mint, pos in positions.items():
            if len(orders) >= max_orders:
                break
            coin = coins.get(mint)
            tokens = as_int(pos.get("token_amount"))
            cost = as_int(pos.get("cost_lamports"))
            if coin is None or tokens <= 0 or cost <= 0 or coin.price <= 0:
                continue
            value = coin.price * tokens
            trailing = coin.peak > 0 and coin.price < 0.6 * coin.peak and value > cost
            stale = batch_no - held_since.get(mint, batch_no) > MAX_HOLD_BATCHES
            if value >= TAKE_PROFIT * cost or value <= STOP_LOSS * cost or trailing or stale:
                counter += 1
                orders.append({
                    "side": "sell",
                    "client_id": f"s{counter}",
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

        # Entries: fresh coins with real buy pressure and rising price.
        slots = max_positions - len(positions)
        for mint in touched:
            if len(orders) >= max_orders or slots <= 0:
                break
            coin = coins[mint]
            if coin.decided or mint in positions:
                continue
            age = batch_no - coin.born_batch
            if age > 240:
                coin.decided = True
                continue
            momentum = coin.first_price > 0 and coin.price >= 1.25 * coin.first_price
            pressure = coin.buys >= 3 and coin.net_sol >= SOL // 2
            liquid = coin.reserve >= SOL // 2
            if not (momentum and pressure and liquid):
                continue
            coin.decided = True
            cap = coin.reserve * order_bps // 10000
            amount = min(STAKE, cap, cash - SOL // 100)
            if amount < MIN_BUY:
                continue
            counter += 1
            orders.append({
                "side": "buy",
                "client_id": f"b{counter}",
                "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            cash -= amount
            slots -= 1

        sys.stdout.write(json.dumps(
            {"type": "reply", "seq": msg.get("seq", 0), "orders": orders}) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
