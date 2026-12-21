# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""A complete, deliberately minimal market maker, to build a runnable `main.py` from.

The client wants one self-contained file: the exchange data model *and* your `MarketMaker`.
The model is `server/arena_model.py`, so build the file the client runs by putting this
class after it:

    cat ../server/arena_model.py example_maker.py > main.py
    python3 arena_client.py

`Quote` and `OrderType` below come from that model, which is why this file does not import
them: on its own it is only half a program.

This is the same rule the arena's own Fixed Width bot quotes by, and it is meant to be
beaten -- it has no inventory skew, no view on which counterparty it is facing, and no
reaction to how the session is going. Replace the body of `quote` and `respond_to_fok`
with your own and you are playing.
"""
import math


class MarketMaker:
    name = "example"                # what everyone sees on the scoreboard -- change it

    HALF_SPREAD = 0.025             # quoted either side of the price: a 0.05-wide market
    CAPITAL_FRACTION = 0.30         # of remaining cash, spread over one round of quotes
    MAX_SIZE = 25

    def __init__(self, underlyings, options, cash):
        self.cash = cash
        self.values = {underlying.underlying_id: underlying.value for underlying in underlyings}
        self.contracts = {option.option_id: option for option in options}
        self.longs = {}
        self.shorts = {}
        self.daily_moves = {}

    def warm_up(self, market_history):
        """One day's move in each underlying: all this maker knows about risk."""
        self.daily_moves = {
            underlying_id: [series[day + 1] - series[day] for day in range(len(series) - 1)]
            for underlying_id, series in market_history.values_by_underlying_id.items()
        }

    def price_option(self, option):
        """The chance the observable ends at or above the strike, normally approximated.

        Measuring the option's own observable rather than each underlying separately is
        what keeps a spread honest: whatever cancels between the two legs never enters the
        number, and no correlation has to be estimated for that to happen.
        """
        observable = option.observable_value(self.values)
        if option.steps_until_expiry <= 0:
            return 1.0 if observable >= option.strike else 0.0
        moves = [sum(weight * self.daily_moves[underlying_id][day]
                     for underlying_id, weight in ((leg.underlying_id, leg.weight)
                                                   for leg in option.legs))
                 for day in range(min((len(self.daily_moves.get(leg.underlying_id, ()))
                                       for leg in option.legs), default=0))]
        average = sum(moves) / len(moves) if moves else 0.0
        variance = (sum((move - average) ** 2 for move in moves) / (len(moves) - 1)
                    if len(moves) > 1 else 0.0)
        deviation = max(math.sqrt(variance), 1e-6) * math.sqrt(option.steps_until_expiry)
        return 0.5 * (1.0 + math.erf((observable - option.strike) / (deviation * math.sqrt(2.0))))

    def quote(self, option, counterparty_id):
        try:
            price = self.price_option(option)
            bid = round(min(max(price - self.HALF_SPREAD, 0.0), 1.0), 2)
            offer = round(min(max(price + self.HALF_SPREAD, 0.0), 1.0), 2)
            # a trade debits its maximum loss up front and the exchange asks for every
            # quote in a round before routing any of them, so the budget for one quote is
            # what is left after assuming every other quote in the round trades
            budget = max(self.cash, 0.0) * self.CAPITAL_FRACTION / max(len(self.contracts), 1)
            size = min(int(budget / max(bid, 1.0 - offer, 0.05)), self.MAX_SIZE)
            if bid >= offer or size < 1:
                return None
            return Quote(bid_price=bid, bid_quantity=size,
                         offer_price=offer, offer_quantity=size)
        except Exception:
            return None                 # one bad quote costs a quote; raising costs points

    def respond_to_fok(self, option, fok_order):
        try:
            price = self.price_option(option)
            if fok_order.order_type == OrderType.BUY:
                edge = fok_order.price - price       # they buy from us, so we want a high price
                exposure = (1.0 - fok_order.price) * fok_order.quantity
            else:
                edge = price - fok_order.price
                exposure = fok_order.price * fok_order.quantity
            return (edge >= self.HALF_SPREAD
                    and exposure <= max(self.cash, 0.0) * self.CAPITAL_FRACTION)
        except Exception:
            return False

    def on_trade(self, option, price, quantity, counterparty_id):
        self.contracts[option.option_id] = option
        if quantity >= 0:
            self.longs[option.option_id] = self.longs.get(option.option_id, 0) + quantity
            self.cash -= price * quantity
        else:
            self.shorts[option.option_id] = self.shorts.get(option.option_id, 0) - quantity
            self.cash -= (1.0 - price) * -quantity

    def on_step_advance(self, new_underlying_state, new_option_state):
        self.values = {underlying.underlying_id: underlying.value
                       for underlying in new_underlying_state}
        live = {option.option_id for option in new_option_state}
        for option_id in list(set(self.longs) | set(self.shorts)):
            if option_id in live:
                continue
            # anything off the board has settled, on the values that arrived with this call
            option = self.contracts.pop(option_id, None)
            payoff = 0.0 if option is None else option.expiry_valuation(self.values)
            self.cash += payoff * self.longs.pop(option_id, 0)
            self.cash += (1.0 - payoff) * self.shorts.pop(option_id, 0)
        for option in new_option_state:
            self.contracts[option.option_id] = option
