# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""The two kinds of maker in a match.

`RemotePlayer`, in `remote.py`, is a member's own process at the far end of a websocket:
every call is an RPC, and the member's code never leaves their machine. `ReferenceBot` is
the other kind -- an in-process maker named for the one rule it quotes by, Fixed Width or
Lattice, seeded into *every* match however full the lobby is.

The reference field is there so that a rank means the same thing from one match to the
next: a field made only of members moves under you between matches, and a member cannot
then tell an improvement in their own maker from a change in who turned up. That only
works if the yardstick itself never changes, so these two are kept as simple as a maker
can be -- a textbook normal approximation for the price, one fixed rule for the market
around it, and nothing anywhere that adapts to how the session is going. They are meant to
be beaten; by how much is the score.

Both present the same interface to the engine, which is the exchange's interface: quote,
respond to an FOK, take a fill, advance a day.
"""
import math
from abc import ABC, abstractmethod
from typing import Final

from arena_model import (BinaryOption, FokOrder, MarketHistory, OptionLeg, OrderType,
                         Quote, Underlying)

SQRT_TWO: Final[float] = math.sqrt(2.0)


class Player(ABC):
    player_id: int
    name: str
    is_bot: bool

    @abstractmethod
    async def init(self, underlyings: list[Underlying], options: list[BinaryOption],
                   cash: float) -> None: ...

    @abstractmethod
    async def warm_up(self, history: MarketHistory) -> None: ...

    @abstractmethod
    async def quote_batch(
        self, requests: list[tuple[BinaryOption, int]]
    ) -> list[Quote | None]: ...

    @abstractmethod
    async def fok_batch(
        self, requests: list[tuple[BinaryOption, FokOrder]]
    ) -> list[bool]: ...

    @abstractmethod
    async def trade_batch(
        self, trades: list[tuple[BinaryOption, float, int, int]]
    ) -> None: ...

    @abstractmethod
    async def step_advance(self, underlyings: list[Underlying],
                           options: list[BinaryOption]) -> None: ...


def _penny(price: float) -> float:
    return round(min(max(price, 0.0), 1.0), 2)


class ReferenceBot(Player):
    """A simple price, a fixed market around it, and a size it can afford.

    The price is a normal approximation and nothing more. Each day of the warm-up history
    is one observation of how far this option's *own* observable moves in a day -- a single
    name, the rate, or the AJR-minus-THR spread -- so the standard deviation of those moves,
    grown over the days left to expiry, is all it takes to say how likely the strike is to
    be reached. Measuring the observable itself rather than each underlying separately is
    what keeps a spread honest: the sector shock that cancels between the two names never
    enters the number, and no correlation has to be estimated to make that happen.

    Drift is deliberately left out. A mean daily move measured over a few dozen days is
    mostly noise, and a yardstick that guesses at the trend stops being a yardstick.

    Subclasses differ only in `_market`, which places a two-sided market `width` wide
    around that price.
    """

    # of its own tracked cash, spread across one round of quotes
    CAPITAL_FRACTION: Final[float] = 0.30
    MAX_SIZE: Final[int] = 25
    # the worst case per contract is never taken as less than this, so a market quoted at
    # the very edge of the range cannot divide a whole round's budget by nearly zero
    MIN_WORST_CASE: Final[float] = 0.05
    # a history in which the observable never moved would otherwise divide by zero
    MIN_DAILY_MOVE: Final[float] = 1e-6

    def __init__(self, player_id: int, name: str, width: float) -> None:
        self.player_id = player_id
        self.name = name
        self.is_bot = True
        self.width = width
        self.cash = 0.0
        self.values: dict[int, float] = {}
        self.contracts: dict[int, BinaryOption] = {}
        self.longs: dict[int, int] = {}
        self.shorts: dict[int, int] = {}
        self.daily_moves: dict[int, list[float]] = {}
        self.volatility: dict[tuple[tuple[int, float], ...], float] = {}

    def _market(self, price: float) -> tuple[float, float]:
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # the price
    # ------------------------------------------------------------------ #
    def _volatility(self, legs: tuple[OptionLeg, ...]) -> float:
        """One day's standard deviation of this option's observable, from the history."""
        key = tuple((leg.underlying_id, leg.weight) for leg in legs)
        if key not in self.volatility:
            days = min((len(self.daily_moves.get(underlying_id, ())) for underlying_id, _ in key),
                       default=0)
            moves = [sum(weight * self.daily_moves[underlying_id][day]
                         for underlying_id, weight in key)
                     for day in range(days)]
            average = sum(moves) / len(moves) if moves else 0.0
            variance = (sum((move - average) ** 2 for move in moves) / (len(moves) - 1)
                        if len(moves) > 1 else 0.0)
            self.volatility[key] = max(math.sqrt(variance), self.MIN_DAILY_MOVE)
        return self.volatility[key]

    def _price(self, option: BinaryOption) -> float:
        """The chance the observable ends at or above the strike."""
        observable = option.observable_value(self.values)
        if option.steps_until_expiry <= 0:
            return 1.0 if observable >= option.strike else 0.0
        deviation = self._volatility(option.legs) * math.sqrt(option.steps_until_expiry)
        return 0.5 * (1.0 + math.erf((observable - option.strike) / (deviation * SQRT_TWO)))

    # ------------------------------------------------------------------ #
    # the exchange's interface
    # ------------------------------------------------------------------ #
    async def init(self, underlyings: list[Underlying], options: list[BinaryOption],
                   cash: float) -> None:
        self.cash = cash
        self.values = {underlying.underlying_id: underlying.value for underlying in underlyings}
        self.contracts = {option.option_id: option for option in options}

    async def warm_up(self, history: MarketHistory) -> None:
        self.daily_moves = {
            underlying_id: [series[day + 1] - series[day] for day in range(len(series) - 1)]
            for underlying_id, series in history.values_by_underlying_id.items()
        }
        self.volatility.clear()

    async def quote_batch(self, requests: list[tuple[BinaryOption, int]]) -> list[Quote | None]:
        quotes: list[Quote | None] = []
        for option, _counterparty_id in requests:
            try:
                bid, offer = self._market(self._price(option))
                # the round's risk budget is split across every option it is asked about,
                # because none of these fills are debited until the whole round is routed
                budget = max(self.cash, 0.0) * self.CAPITAL_FRACTION / max(len(requests), 1)
                worst_case = max(bid, 1.0 - offer, self.MIN_WORST_CASE)
                size = min(int(budget / worst_case), self.MAX_SIZE)
                quotes.append(Quote(bid_price=bid, bid_quantity=size,
                                    offer_price=offer, offer_quantity=size)
                              if bid < offer and size >= 1 else None)
            except Exception:                        # noqa: BLE001 - one option, not the round
                quotes.append(None)
        return quotes

    async def fok_batch(self, requests: list[tuple[BinaryOption, FokOrder]]) -> list[bool]:
        decisions: list[bool] = []
        for option, order in requests:
            try:
                price = self._price(option)
                if order.order_type == OrderType.BUY:
                    edge, exposure = order.price - price, (1.0 - order.price) * order.quantity
                else:
                    edge, exposure = price - order.price, order.price * order.quantity
                # the same half-width it shows on a resting quote, so the two decisions
                # cannot disagree about what this bot thinks an edge is worth
                decisions.append(edge >= self.width / 2.0
                                 and exposure <= max(self.cash, 0.0) * self.CAPITAL_FRACTION)
            except Exception:                        # noqa: BLE001
                decisions.append(False)
        return decisions

    async def trade_batch(self, trades: list[tuple[BinaryOption, float, int, int]]) -> None:
        for option, price, quantity, _counterparty_id in trades:
            self.contracts[option.option_id] = option
            # a trade debits its maximum loss immediately, exactly as the exchange books it
            if quantity >= 0:
                self.longs[option.option_id] = self.longs.get(option.option_id, 0) + quantity
                self.cash -= price * quantity
            else:
                self.shorts[option.option_id] = self.shorts.get(option.option_id, 0) - quantity
                self.cash -= (1.0 - price) * -quantity

    async def step_advance(self, underlyings: list[Underlying],
                           options: list[BinaryOption]) -> None:
        self.values = {underlying.underlying_id: underlying.value for underlying in underlyings}
        live = {option.option_id for option in options}
        for option_id in list(set(self.longs) | set(self.shorts)):
            if option_id in live:
                continue
            option = self.contracts.pop(option_id, None)
            # anything no longer on the board has settled, on the values that arrived with
            # this very call -- which is the same moment the exchange valued it at
            payoff = 0.0 if option is None else option.expiry_valuation(self.values)
            self.cash += payoff * self.longs.pop(option_id, 0)
            self.cash += (1.0 - payoff) * self.shorts.pop(option_id, 0)
        for option in options:
            self.contracts[option.option_id] = option


class FixedWidthBot(ReferenceBot):
    """Quotes the price plus and minus half its width, and nothing else."""

    def _market(self, price: float) -> tuple[float, float]:
        half_width = self.width / 2.0
        return _penny(price - half_width), _penny(price + half_width)


class LatticeBot(ReferenceBot):
    """Quotes the `width`-sized cell of a fixed price lattice that the price falls in.

    The same width as a fixed-width maker of the same setting, but pinned to the grid
    instead of centred on the price, so it is inside on one side and outside on the other
    depending on where in its cell the price lands. That is what makes it a second opponent
    rather than a second copy of the first.
    """

    def _market(self, price: float) -> tuple[float, float]:
        # never let the top cell run past 1.00: a market clamped to 1.00/1.00 is no market,
        # and deep in-the-money options are exactly where this bot would meet that edge
        floor = min(math.floor(price / self.width) * self.width, 1.0 - self.width)
        return _penny(floor), _penny(floor + self.width)


# The standing field, seeded into every match whoever else is in it. Named for what they
# do, because the name is what a member sees standing next to them in the feed. Adding one
# is a row here: a class, and the width of the market it shows.
REFERENCE_FIELD: Final[tuple[tuple[str, type[ReferenceBot], float], ...]] = (
    ("Fixed Width 0.05", FixedWidthBot, 0.05),
    ("Lattice", LatticeBot, 0.05),
)


def make_reference_bots(first_player_id: int) -> list[ReferenceBot]:
    return [flavour(player_id=first_player_id + index, name=name, width=width)
            for index, (name, flavour, width) in enumerate(REFERENCE_FIELD)]
