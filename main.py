#!/usr/bin/env python3
"""Hourly Solana Trading Bot Sprint -- basket trend-exposure paper trader.

Competition: make.fun "Hourly Solana Trading Bot Sprint (Dec 26): Free
Entry, Top 10 Paid" (u-anhtan7d123-hourly-solana-trading-bb48c7e2).
Harness: agent-fun/bars-replay/v1.  The bot reads newline-delimited JSON
on stdin (one "hello" message, then one "batch" of hourly bars per line)
and writes exactly one JSON "reply" line per batch on stdout
({"type": "reply", "seq": <batch seq>, "orders": [...]}).  Orders
fill at the next bar's open with fees, slippage and market impact, so
every decision here is made knowing it executes one bar later
(latency_bars = 1).  The bot is fully deterministic: no clock, no
randomness, no environment, no network, standard library only.

Strategy: basket trend-exposure
--------------------------------
The score is measured against a buy-and-hold (B&H) equal-weight basket
baseline on an unseen forward window, so simply holding the basket can
at best tie before fees.  To beat B&H the bot must (a) be invested when
the basket is rising, (b) be mostly in cash when the basket is falling,
and (c) avoid the worst individual names, all while trading rarely
enough that fees/slippage/impact do not eat the edge.  Concretely:

1. Trend-following exposure timing.  Every 12 bars (and on the first
   tradable bar) the bot computes the equal-weight basket's trailing
   12-bar log return across the ~7 Solana tokens.  Target gross
   exposure is 0.95 when that return is above +0.5% (uptrend: stay
   essentially fully invested so upside participation matches or beats
   B&H), 0.70 in the flat band between -0.5% and +0.5% (mostly
   invested: give up little in a drift, lose less in a slide), and
   0.25 below -0.5% (downtrend: sit mostly in cash and let B&H absorb
   most of the drawdown alone -- this is where most of the relative
   edge is earned, since crypto baskets fall faster and further than
   they rise).  With fewer than 12 bars of history the available
   history (>= 3 bars) is used; with almost no history the bot
   defaults to a neutral 0.60 exposure rather than guessing.  Hourly
   bars with a 12-bar lookback and a 12-bar rebalance cadence react to
   regime changes within hours, not days, without chasing single-bar
   noise or churning the book.

2. Falling-knife filter.  Within the basket, any symbol whose own
   trailing 12-bar return is worse than -8% is excluded entirely and
   its weight redistributed equally over the survivors.  In a small
   Solana-token universe a single token in free-fall (exploit, unlock,
   liquidity drain) can drag the whole B&H basket down; B&H is forced
   to hold it, this bot is not.  Per-symbol weight is also capped at
   the harness cap (caps.max_weight_bps), so no single name can
   dominate the book.

3. Low turnover.  Rebalancing only every 12 bars, a 6%-of-equity
   no-trade band per symbol, and a minimum order size of
   max(min_notional, 1% of equity) keep the bot from paying the
   fee + slippage + impact toll on noise.  Sells are issued first and
   buys only in a reply with no sells (sell proceeds cannot fund
   same-reply buys in this harness), with the buy leg carried to the
   next batch against the stored target.  max_slippage_bps is set to
   300 so genuine rebalances fill despite hourly volatility, while
   still bounding worst-case execution.

Account tracking
----------------
Cash and positions are tracked from the bot's own fills (batch.fills),
read defensively: quantity may arrive as qty / filled_qty / quantity,
notional as notional_quote_units / quote_units / filled_notional, and
price as price / fill_price / execution_price / avg_price, in scaled
integer or decimal form.  If a batch carries an authoritative
account/cash/positions snapshot in a recognised shape it is used to
re-sync.  Equity is tracked cash plus positions marked at the latest
close.  The bot never crashes on unknown fields: any exception while
handling a batch produces an empty reply (orders: []) for that seq.
"""

import json
import math
import sys

# --- Strategy parameters -------------------------------------------------
LOOKBACK_BARS = 12          # trailing window for basket/symbol returns
REBALANCE_EVERY_BARS = 12   # exposure re-evaluated this often
TREND_UP_THRESHOLD = 0.005  # basket 12-bar log return above -> full risk
TREND_DOWN_THRESHOLD = -0.005
EXPOSURE_UP = 0.95
EXPOSURE_FLAT = 0.70
EXPOSURE_DOWN = 0.25
EXPOSURE_NO_HISTORY = 0.60  # default before enough bars exist
KNIFE_THRESHOLD = -0.08     # exclude symbols down more than this (12-bar)
NO_TRADE_BAND = 0.06        # per-symbol band, fraction of equity
MIN_ORDER_EQUITY_FRACTION = 0.01
MAX_SLIPPAGE_BPS = 300


def _as_float(value):
    """Best-effort float conversion; returns None when impossible."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_present(mapping, names):
    for name in names:
        if isinstance(mapping, dict) and mapping.get(name) is not None:
            return mapping[name]
    return None


class Bot:
    def __init__(self):
        self.symbols = []            # ordered symbol names from hello
        self.price_scale = {}        # symbol -> int exponent
        self.qty_scale = {}          # symbol -> int exponent
        self.quote_scale = 6
        self.cash = 0.0              # tracked cash, in quote units
        self.positions = {}          # symbol -> raw qty units (float)
        self.closes = {}             # symbol -> [raw close prices]
        self.last_bar_t = {}         # symbol -> last bar timestamp seen
        self.fee_bps = 0.0
        self.min_notional = 0.0      # quote units
        self.max_open_positions = None
        self.max_orders_per_bar = None
        self.max_weight = 1.0        # fraction of equity per symbol
        self.warmup_bars = 0
        self.batches_seen = 0
        self.tradable_bars = 0       # batches since warmup ended
        self.last_rebalance_bar = None
        self.pending_target = None   # stored target weights awaiting buys
        self.pending_orders = {}     # client_id -> order dict we sent
        self.retry_rebalance = False  # set when a fill is rejected
        self.processed_fills = set()  # (client_id, status) already booked
        self.order_counter = 0

    # -- hello ------------------------------------------------------------
    def on_hello(self, msg):
        for entry in msg.get("symbols") or []:
            if not isinstance(entry, dict):
                continue
            symbol = entry.get("symbol")
            if not symbol:
                continue
            self.symbols.append(symbol)
            self.price_scale[symbol] = int(entry.get("price_scale") or 0)
            self.qty_scale[symbol] = int(entry.get("qty_scale") or 0)
            self.positions.setdefault(symbol, 0.0)
            self.closes.setdefault(symbol, [])
        capital = msg.get("capital") or {}
        self.quote_scale = int(capital.get("quote_scale") or 6)
        self.cash = _as_float(capital.get("quote_units")) or 0.0
        caps = msg.get("caps") or {}
        self.max_open_positions = caps.get("max_open_positions")
        self.max_orders_per_bar = caps.get("max_orders_per_bar")
        max_weight_bps = _as_float(caps.get("max_weight_bps"))
        if max_weight_bps:
            self.max_weight = max_weight_bps / 10000.0
        fees = msg.get("fees") or {}
        self.fee_bps = _as_float(fees.get("fee_bps")) or 0.0
        self.min_notional = (
            _as_float(fees.get("min_notional_quote_units")) or 0.0
        )
        self.warmup_bars = int(msg.get("warmup_bars") or 0)

    # -- unit helpers -------------------------------------------------------
    def _real_price(self, symbol, raw_price):
        return raw_price / (10 ** self.price_scale.get(symbol, 0))

    def _value_per_raw_qty(self, symbol, raw_price):
        """Quote units one raw qty unit is worth at raw_price."""
        real_price = self._real_price(symbol, raw_price)
        return real_price * (10 ** self.quote_scale) / (
            10 ** self.qty_scale.get(symbol, 0)
        )

    def _latest_close(self, symbol):
        history = self.closes.get(symbol) or []
        return history[-1] if history else None

    def _position_value(self, symbol):
        qty = self.positions.get(symbol, 0.0)
        close = self._latest_close(symbol)
        if not qty or close is None:
            return 0.0
        return qty * self._value_per_raw_qty(symbol, close)

    def _equity(self):
        return self.cash + sum(
            self._position_value(s) for s in self.symbols
        )

    # -- batch ingestion ----------------------------------------------------
    def _ingest_bars(self, msg):
        for bar in msg.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            symbol = bar.get("symbol")
            close = _as_float(bar.get("c"))
            if symbol is None or close is None or close <= 0:
                continue
            if symbol not in self.closes:
                # Symbol not announced in hello; adopt it defensively.
                self.symbols.append(symbol)
                self.price_scale.setdefault(symbol, 0)
                self.qty_scale.setdefault(symbol, 0)
                self.positions.setdefault(symbol, 0.0)
                self.closes[symbol] = []
            t = bar.get("t")
            last_t = self.last_bar_t.get(symbol)
            if t is not None and last_t is not None and t < last_t:
                continue  # stale bar
            if t is not None and t == last_t and self.closes[symbol]:
                self.closes[symbol][-1] = close  # repeated bar: refresh
            else:
                self.closes[symbol].append(close)
            if t is not None:
                self.last_bar_t[symbol] = t

    def _normalise_qty(self, symbol, value):
        """Fill quantity -> raw qty units (decimal form scaled up)."""
        qty = _as_float(value)
        if qty is None:
            return None
        if isinstance(value, str) and "." in value:
            qty *= 10 ** self.qty_scale.get(symbol, 0)
        elif isinstance(value, float) and qty != int(qty):
            qty *= 10 ** self.qty_scale.get(symbol, 0)
        return qty

    def _normalise_price(self, symbol, value):
        """Fill price -> raw scaled price (decimal form scaled up)."""
        price = _as_float(value)
        if price is None or price <= 0:
            return None
        if isinstance(value, str) and "." in value:
            price *= 10 ** self.price_scale.get(symbol, 0)
        elif isinstance(value, float) and price != int(price):
            price *= 10 ** self.price_scale.get(symbol, 0)
        return price

    def _process_fills(self, msg):
        fee_rate = self.fee_bps / 10000.0
        for fill in msg.get("fills") or []:
            if not isinstance(fill, dict):
                continue
            client_id = fill.get("client_id")
            status = str(fill.get("status") or "").lower()
            if client_id is not None:
                key = (str(client_id), status)
                if key in self.processed_fills:
                    continue
                self.processed_fills.add(key)
            if status and status != "filled":
                # Rejected / cancelled: nothing to book, but the book is
                # now off-target, so retry the rebalance next batch
                # instead of waiting out the 12-bar cadence.
                self.retry_rebalance = True
                continue
            pending = self.pending_orders.get(str(client_id)) or {}
            symbol = fill.get("symbol") or pending.get("symbol")
            side = str(fill.get("side") or pending.get("side") or "").lower()
            if symbol is None or side not in ("buy", "sell"):
                continue
            if symbol not in self.positions:
                self.positions[symbol] = 0.0
                if symbol not in self.symbols:
                    self.symbols.append(symbol)
                    self.closes.setdefault(symbol, [])
                    self.price_scale.setdefault(symbol, 0)
                    self.qty_scale.setdefault(symbol, 0)
            qty = self._normalise_qty(
                symbol,
                _first_present(
                    fill, ("qty", "filled_qty", "quantity", "qty_units")
                ),
            )
            notional = _as_float(
                _first_present(
                    fill,
                    (
                        "notional_quote_units",
                        "quote_units",
                        "filled_notional_quote_units",
                        "filled_notional",
                        "notional",
                    ),
                )
            )
            price = self._normalise_price(
                symbol,
                _first_present(
                    fill,
                    ("price", "fill_price", "execution_price", "avg_price"),
                ),
            )
            if price is None:
                price = self._latest_close(symbol)
            value_per_qty = (
                self._value_per_raw_qty(symbol, price)
                if price is not None
                else None
            )
            if side == "buy":
                if notional is None:
                    notional = _as_float(pending.get("notional_quote_units"))
                if qty is None and notional is not None and value_per_qty:
                    qty = notional / value_per_qty
                if qty is None and value_per_qty:
                    qty = 0.0
                if notional is None and qty is not None and value_per_qty:
                    notional = qty * value_per_qty
                if qty:
                    self.positions[symbol] += qty
                if notional:
                    self.cash -= notional * (1.0 + fee_rate)
            else:  # sell
                if qty is None:
                    qty = self._normalise_qty(symbol, pending.get("qty"))
                if qty is None and notional is not None and value_per_qty:
                    qty = notional / value_per_qty
                proceeds = None
                if qty is not None and value_per_qty:
                    proceeds = qty * value_per_qty
                elif notional is not None:
                    proceeds = notional
                if qty:
                    self.positions[symbol] = max(
                        0.0, self.positions[symbol] - qty
                    )
                if proceeds:
                    self.cash += proceeds * (1.0 - fee_rate)

    def _sync_account(self, msg):
        """Re-sync from an authoritative account snapshot if recognisable."""
        account = msg.get("account")
        if not isinstance(account, dict):
            return
        cash = _as_float(
            _first_present(
                account,
                (
                    "cash_quote_units",
                    "available_quote_units",
                    "quote_balance_units",
                    "cash_units",
                ),
            )
        )
        if cash is not None and cash >= 0:
            self.cash = cash
        positions = account.get("positions")
        parsed = {}
        if isinstance(positions, list):
            for entry in positions:
                if not isinstance(entry, dict):
                    continue
                symbol = entry.get("symbol")
                qty = self._normalise_qty(
                    symbol,
                    _first_present(
                        entry, ("qty", "qty_units", "quantity", "filled_qty")
                    ),
                )
                if symbol is not None and qty is not None:
                    parsed[symbol] = qty
        elif isinstance(positions, dict):
            for symbol, entry in positions.items():
                if isinstance(entry, dict):
                    qty = self._normalise_qty(
                        symbol,
                        _first_present(
                            entry, ("qty", "qty_units", "quantity")
                        ),
                    )
                else:
                    qty = self._normalise_qty(symbol, entry)
                if qty is not None:
                    parsed[symbol] = qty
        if parsed:
            for symbol in self.symbols:
                self.positions[symbol] = parsed.get(symbol, 0.0)
            for symbol, qty in parsed.items():
                if symbol not in self.positions:
                    self.positions[symbol] = qty

    # -- strategy -------------------------------------------------------------
    def _trailing_return(self, symbol):
        """Simple trailing return over up to LOOKBACK_BARS, or None."""
        history = self.closes.get(symbol) or []
        if len(history) < 3:
            return None
        lookback = min(LOOKBACK_BARS, len(history) - 1)
        start = history[-1 - lookback]
        if start <= 0:
            return None
        return history[-1] / start - 1.0

    def _target_weights(self):
        returns = {}
        for symbol in self.symbols:
            ret = self._trailing_return(symbol)
            if ret is not None:
                returns[symbol] = ret
        if returns:
            basket_log_return = sum(
                math.log1p(max(ret, -0.999999)) for ret in returns.values()
            ) / len(returns)
            if basket_log_return > TREND_UP_THRESHOLD:
                exposure = EXPOSURE_UP
            elif basket_log_return < TREND_DOWN_THRESHOLD:
                exposure = EXPOSURE_DOWN
            else:
                exposure = EXPOSURE_FLAT
        else:
            exposure = EXPOSURE_NO_HISTORY
        eligible = [
            s
            for s in self.symbols
            if self._latest_close(s) is not None
            and returns.get(s, 0.0) >= KNIFE_THRESHOLD
        ]
        weights = {s: 0.0 for s in self.symbols}
        if eligible:
            weight = min(exposure / len(eligible), self.max_weight)
            for symbol in eligible:
                weights[symbol] = weight
        return weights

    def _next_client_id(self):
        self.order_counter += 1
        return "ord-%d" % self.order_counter

    def _build_orders(self, weights):
        equity = self._equity()
        if equity <= 0:
            return [], False
        band = NO_TRADE_BAND * equity
        min_order = max(
            self.min_notional, MIN_ORDER_EQUITY_FRACTION * equity
        )
        diffs = {}
        for symbol in self.symbols:
            if self._latest_close(symbol) is None:
                continue
            target_value = weights.get(symbol, 0.0) * equity
            diffs[symbol] = target_value - self._position_value(symbol)

        # Sells first: overweight or excluded symbols, largest excess first.
        sells = []
        for symbol, diff in sorted(diffs.items(), key=lambda kv: kv[1]):
            if diff >= -band:
                continue
            excess = -diff
            if excess < min_order:
                continue
            close = self._latest_close(symbol)
            value_per_qty = self._value_per_raw_qty(symbol, close)
            if value_per_qty <= 0:
                continue
            qty = int(excess / value_per_qty)
            held = int(self.positions.get(symbol, 0.0))
            qty = min(qty, held)
            if qty <= 0 or qty * value_per_qty < min_order:
                continue
            sells.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": self._next_client_id(),
                }
            )
        buys_needed = any(diff > band and diff >= min_order
                          for diff in diffs.values())
        if sells:
            # Sell proceeds cannot fund same-reply buys; carry the buy
            # leg to the next batch against the stored target.
            return self._cap_orders(sells), buys_needed

        # Buys: largest shortfall first, scaled to available cash.
        fee_rate = self.fee_bps / 10000.0
        available = max(0.0, self.cash) / (1.0 + fee_rate)
        candidates = [
            (symbol, diff)
            for symbol, diff in sorted(
                diffs.items(), key=lambda kv: -kv[1]
            )
            if diff > band and diff >= min_order
        ]
        total_wanted = sum(diff for _, diff in candidates)
        scale = 1.0
        if total_wanted > available and total_wanted > 0:
            scale = available / total_wanted
        open_count = sum(
            1 for s in self.symbols if self.positions.get(s, 0.0) > 0
        )
        buys = []
        for symbol, diff in candidates:
            notional = diff * scale
            if notional < min_order:
                continue
            if self.positions.get(symbol, 0.0) <= 0:
                if (
                    self.max_open_positions is not None
                    and open_count >= int(self.max_open_positions)
                ):
                    continue
                open_count += 1
            buys.append(
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": str(int(notional)),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": self._next_client_id(),
                }
            )
        capped = self._cap_orders(buys)
        # If the per-bar order cap truncated the buy leg, carry the
        # target to the next batch so the remaining buys are placed
        # then instead of being dropped until the next rebalance.
        return capped, bool(capped) and len(capped) < len(buys)

    def _cap_orders(self, orders):
        if self.max_orders_per_bar is not None:
            orders = orders[: int(self.max_orders_per_bar)]
        for order in orders:
            self.pending_orders[order["client_id"]] = order
        return orders

    # -- batch handling -------------------------------------------------------
    def on_batch(self, msg):
        seq = msg.get("seq")
        self.batches_seen += 1
        self._ingest_bars(msg)
        self._process_fills(msg)
        self._sync_account(msg)

        warmup = (
            self.batches_seen <= self.warmup_bars
            or bool(msg.get("warmup"))
            or bool(msg.get("is_warmup"))
            or msg.get("tradable") is False
        )
        if warmup:
            return {"type": "reply", "seq": seq, "orders": []}
        self.tradable_bars += 1

        orders = []
        if self.pending_target is not None:
            # Buy leg of a previous rebalance, against the stored target.
            weights = self.pending_target
            self.pending_target = None
            orders, still_needs_buys = self._build_orders(weights)
            if still_needs_buys:
                self.pending_target = weights
            self.last_rebalance_bar = self.tradable_bars
        elif (
            self.retry_rebalance
            or self.last_rebalance_bar is None
            or self.tradable_bars - self.last_rebalance_bar
            >= REBALANCE_EVERY_BARS
        ):
            self.retry_rebalance = False
            weights = self._target_weights()
            orders, needs_buys = self._build_orders(weights)
            if needs_buys:
                self.pending_target = weights
            self.last_rebalance_bar = self.tradable_bars
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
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
        msg_type = msg.get("type")
        if msg_type == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif msg_type == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                reply = {
                    "type": "reply",
                    "seq": msg.get("seq"),
                    "orders": [],
                }
            out.write(json.dumps(reply) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
