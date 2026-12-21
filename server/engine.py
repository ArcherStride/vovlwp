# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""The arena exchange: runs one test case over a field of market makers.

Faithful to the exchange the members are actually writing against:

* **RFQ.** Every maker is asked to quote every option in the round *before* any order is
  routed, then the customer's order goes to the best price and is split across makers by
  price priority. The makers never learn whether the order was a buy or a sell until they
  are filled.
* **FOK.** The order is shown to every maker at once with full information; whoever accepts
  splits the quantity between them.
* **Cash.** A trade debits its maximum loss immediately -- `price * quantity` to buy,
  `(1 - price) * quantity` to sell. Expiring options credit their payoff, which can only
  ever increase a balance. Solvency is checked once, at the end of each day, *after* those
  credits land. Below zero at that moment is bankruptcy and the maker is out.

The only methods ever called on a member's class are the exchange's own interface:
`warm_up`, `quote`, `respond_to_fok`, `on_trade` and `on_step_advance`.
"""
import asyncio
import random
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Final

from arena_model import (AJARAI_UNDERLYING_ID, BinaryOption, FED_FUNDS_RATE_UNDERLYING_ID,
                         FokOrder, MarketHistory, OptionLeg, OrderType, Quote,
                         RATE_STRIKE_GRID, THERIODIC_UNDERLYING_ID, UNDERLYING_NAME_BY_ID,
                         Underlying)
from players import Player
from testcases import OptionSpec, TestCase
from truth import Truth

FED: Final[int] = FED_FUNDS_RATE_UNDERLYING_ID
AJR: Final[int] = AJARAI_UNDERLYING_ID
THR: Final[int] = THERIODIC_UNDERLYING_ID

# First place earns one point per testcase; remaining ranks receive a proportional share.
MAX_POINTS: Final[float] = 1.0

# a maker that errors or times out this many times is dropped from the session
MAX_FAULTS: Final[int] = 8

# counterparty ids the makers see. Kept in stable bands so a maker that tracks counterparty
# toxicity has something real to learn: the informed desks always trade on information.
RETAIL_COUNTERPARTIES: Final[tuple[int, ...]] = (101, 102, 103, 104, 105)
INFORMED_COUNTERPARTIES: Final[tuple[int, ...]] = (201, 202, 203)

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass
class Ledger:
    """The server's authoritative books for one maker. Never trusts the client's own."""
    player_id: int
    name: str
    is_bot: bool
    cash: float
    initial_cash: float
    # gross, not net: buying five and selling five debits both max losses up front and
    # credits both legs at expiry, so the two sides cannot be collapsed into one number
    longs: dict[int, int] = field(default_factory=dict)
    shorts: dict[int, int] = field(default_factory=dict)
    num_trades: int = 0
    volume: int = 0
    faults: int = 0
    bankrupt_day: int | None = None
    disqualified: str | None = None

    @property
    def alive(self) -> bool:
        return self.bankrupt_day is None and self.disqualified is None

    @property
    def status(self) -> str:
        if self.disqualified is not None:
            return "DISQUALIFIED"
        if self.bankrupt_day is not None:
            return "BANKRUPT"
        return "OK"

    def book(self, option_id: int, price: float, quantity: int) -> None:
        if quantity >= 0:
            self.longs[option_id] = self.longs.get(option_id, 0) + quantity
            self.cash -= price * quantity
        else:
            self.shorts[option_id] = self.shorts.get(option_id, 0) - quantity
            self.cash -= (1.0 - price) * -quantity
        self.num_trades += 1
        self.volume += abs(quantity)

    def credit_expiry(self, option_id: int, payoff: float) -> float:
        credit = payoff * self.longs.pop(option_id, 0) + (1.0 - payoff) * self.shorts.pop(option_id, 0)
        self.cash += credit
        return credit

    def open_position(self, option_id: int) -> int:
        return self.longs.get(option_id, 0) - self.shorts.get(option_id, 0)


@dataclass
class Fill:
    player_id: int
    name: str
    option: BinaryOption
    price: float
    quantity: int          # signed from the maker's point of view: + bought, - sold
    counterparty_id: int
    source: str            # "RFQ" or "FOK"


class MatchEngine:
    def __init__(
        self,
        case: TestCase,
        players: list[Player],
        emit: EmitFn,
        match_id: int,
        world_seed: int | None = None,
    ) -> None:
        self.case = case
        self.players = players
        self.emit = emit
        self.match_id = match_id
        # The world is drawn from the case's own seed, not from the match, so every match of
        # a case is the same session and two fields can be compared directly. `world_seed`
        # is the escape hatch the offline bench uses to sweep a case over many draws.
        world = case.seed if world_seed is None else case.seed ^ (world_seed * 0x9E3779B1)
        # Four independent streams, so that editing one part of a case leaves the rest of it
        # alone: a hand-written option book must not reshuffle the price path the strikes
        # were chosen against, which is exactly what one shared stream would do.
        self.path_rng = random.Random(world ^ 0x50415448)      # PATH
        self.book_rng = random.Random(world ^ 0x424F4F4B)      # BOOK
        self.flow_rng = random.Random(world ^ 0x464C4F57)      # FLOW
        self.ledgers: dict[int, Ledger] = {
            player.player_id: Ledger(
                player_id=player.player_id,
                name=player.name,
                is_bot=player.is_bot,
                cash=case.capital,
                initial_cash=case.capital,
            )
            for player in players
        }
        self.values: dict[int, float] = dict(case.start_values)
        self.options: list[BinaryOption] = []
        self.contracts: dict[int, BinaryOption] = {}
        self.next_option_id: int = 1
        self.truth = Truth(case.parameters, self.values, random.Random(world ^ 0x54525554))
        # options a declared book lists on a given day, and the exact size a declared option
        # trades in; both empty for a case that still draws its book at run time
        self.scheduled: dict[int, list[OptionSpec]] = defaultdict(list)
        for spec in case.options:
            self.scheduled[spec.day].append(spec)
        self.declared_size: dict[int, int] = {}
        # order size scales with the field: an RFQ split across thirty makers by price
        # priority and an FOK split among every acceptor would otherwise be a rounding error
        self.flow_scale: float = 1.0 + (len(players) - 1) * case.flow_per_player
        self.day: int = 0

    # ------------------------------------------------------------------ #
    # setup
    # ------------------------------------------------------------------ #
    def _build_history(self) -> MarketHistory:
        """Simulate the warm-up window forward so it is consistent with the true parameters.

        The session then starts where the history ends, which is what a maker fitting on
        that history is entitled to assume.
        """
        series: dict[int, list[float]] = {key: [value] for key, value in self.case.start_values.items()}
        values = dict(self.case.start_values)
        state = random.getstate()
        random.seed(self.path_rng.getrandbits(64))
        try:
            for _ in range(self.case.history_days - 1):
                values = self.case.parameters.advance_step(values)
                for underlying_id, value in values.items():
                    series[underlying_id].append(value)
        finally:
            random.setstate(state)
        self.values = values
        self.truth.set_state(self.case.parameters, self.values)
        return MarketHistory({key: tuple(value) for key, value in series.items()})

    def _new_option(self) -> BinaryOption:
        case = self.case
        steps = self.book_rng.randint(case.min_expiry, case.max_expiry)
        draw = self.book_rng.random()
        if draw < case.rate_option_probability:
            legs = (OptionLeg(FED, 1.0),)
        elif draw < case.rate_option_probability + case.spread_option_probability:
            # the only multi-leg shape the real exchange lists: is AJR worth more than THR
            legs = (OptionLeg(AJR, 1.0), OptionLeg(THR, -1.0))
        else:
            legs = (OptionLeg(self.book_rng.choice((AJR, THR)), 1.0),)

        # placing the strike a drawn number of sd from the observable's own forward mean puts
        # it at a known part of the distribution whatever the shape -- outright, rate or spread
        mean, sd = self.truth.observable_moments(legs, steps)
        offset = self.book_rng.uniform(-case.strike_width, case.strike_width)
        strike = mean + offset * sd
        if legs[0].underlying_id == FED and len(legs) == 1:
            strike = max(round(strike / RATE_STRIKE_GRID) * RATE_STRIKE_GRID, 0.0)
        strike = round(strike, 2)

        option = BinaryOption(legs=legs, option_id=self.next_option_id,
                              steps_until_expiry=steps, strike=strike)
        self.next_option_id += 1
        self.contracts[option.option_id] = option
        return option

    def _list_for_day(self, day: int) -> list[BinaryOption]:
        """The declared options that come on the board for `day`, as live contracts."""
        listed: list[BinaryOption] = []
        for spec in self.scheduled.get(day, ()):
            option = BinaryOption(legs=tuple(OptionLeg(underlying_id, weight)
                                             for underlying_id, weight in spec.legs),
                                  option_id=self.next_option_id,
                                  steps_until_expiry=spec.expiry, strike=spec.strike)
            self.next_option_id += 1
            self.contracts[option.option_id] = option
            if spec.size is not None:
                self.declared_size[option.option_id] = spec.size
            listed.append(option)
        return listed

    def _underlyings(self) -> list[Underlying]:
        return [Underlying(name=UNDERLYING_NAME_BY_ID[underlying_id],
                           underlying_id=underlying_id, value=value)
                for underlying_id, value in sorted(self.values.items())]

    # ------------------------------------------------------------------ #
    # the session
    # ------------------------------------------------------------------ #
    async def run(self) -> dict[str, Any]:
        case = self.case
        history = self._build_history()
        self.options = (self._list_for_day(1) if case.options
                        else [self._new_option() for _ in range(case.option_count)])

        await self.emit("session_open", {
            "match_id": self.match_id,
            "test_case": case.summary(),
            "players": [{"player_id": p.player_id, "name": p.name, "is_bot": p.is_bot}
                        for p in self.players],
            "underlyings": [{"underlying_id": u.underlying_id, "name": u.name, "value": u.value}
                            for u in self._underlyings()],
            "options": [{"option_id": o.option_id, "text": str(o)} for o in self.options],
            "flow_scale": round(self.flow_scale, 2),
        })

        await self._call_all("init", lambda player: player.init(
            self._underlyings(), list(self.options), case.capital))
        await self._call_all("warm_up", lambda player: player.warm_up(history))

        for day in range(1, case.num_days + 1):
            self.day = day
            if not any(ledger.alive for ledger in self.ledgers.values()):
                break
            await self._run_day(day)

        return await self._settle()

    async def _run_day(self, day: int) -> None:
        await self.emit("day_start", {
            "day": day,
            "num_days": self.case.num_days,
            "underlyings": {UNDERLYING_NAME_BY_ID[key]: value
                            for key, value in sorted(self.values.items())},
            "live_options": [{"option_id": o.option_id, "text": str(o)} for o in self.options],
        })

        await self._rfq_phase(day)
        await self._fok_phase(day)
        await self._advance_day(day)

    # ---------------------------------------------------------------- RFQ
    async def _rfq_phase(self, day: int) -> None:
        alive = [p for p in self.players if self.ledgers[p.player_id].alive]
        if not alive or not self.options:
            return

        width = min(self.case.rfq_per_day, len(self.options))
        rfq_options = self.flow_rng.sample(self.options, width)
        requests = [(option, self.flow_rng.choice(RETAIL_COUNTERPARTIES)) for option in rfq_options]

        await self.emit("rfq", {
            "day": day,
            "requests": [{"option_id": option.option_id, "text": str(option),
                          "counterparty_id": counterparty_id}
                         for option, counterparty_id in requests],
        })

        # every quote in the round is collected before a single order is routed
        results = await self._gather(alive, lambda player: player.quote_batch(requests))

        quotes_by_option: dict[int, list[tuple[Player, Quote]]] = {
            option.option_id: [] for option, _ in requests
        }
        book_rows: dict[int, list[dict[str, Any]]] = {
            option.option_id: [] for option, _ in requests
        }
        for player, outcome in zip(alive, results):
            for index, (option, _) in enumerate(requests):
                row: dict[str, Any] = {"player_id": player.player_id, "name": player.name}
                quote = self._validate_quote(outcome, index)
                if isinstance(quote, str):
                    row["status"] = quote
                else:
                    quotes_by_option[option.option_id].append((player, quote))
                    row.update(status="quoted", bid=quote.bid_price, bid_quantity=quote.bid_quantity,
                               offer=quote.offer_price, offer_quantity=quote.offer_quantity)
                book_rows[option.option_id].append(row)

        for option, counterparty_id in requests:
            rows = sorted(book_rows[option.option_id],
                          key=lambda row: (row.get("bid", -1.0) * -1, row.get("offer", 2.0)))
            await self.emit("book", {
                "day": day, "option_id": option.option_id, "text": str(option),
                "counterparty_id": counterparty_id, "quotes": rows,
            })

        fills: list[Fill] = []
        for option, counterparty_id in requests:
            fills.extend(await self._route_rfq(day, option, counterparty_id,
                                               quotes_by_option[option.option_id]))
        await self._book_fills(fills)

    def _validate_quote(self, outcome: Any, index: int) -> Quote | str:
        """A quote is only tradable if the client actually returned a legal one."""
        if isinstance(outcome, str):
            return outcome                       # a whole-batch fault: "timeout", "error"
        if index >= len(outcome):
            return "missing"
        quote = outcome[index]
        if quote is None:
            return "declined"
        if not isinstance(quote, Quote):
            return "invalid"
        return quote

    async def _route_rfq(
        self,
        day: int,
        option: BinaryOption,
        counterparty_id: int,
        quotes: list[tuple[Player, Quote]],
    ) -> list[Fill]:
        declared = self.declared_size.get(option.option_id)
        if declared is None:
            low, high = self.case.customer_size
            quantity = max(1, round(self.flow_rng.randint(low, high) * self.flow_scale))
        else:
            # a size the case wrote down is the size, not a base for the field to scale
            quantity = declared
        customer_buys = self.flow_rng.random() < 0.5
        fair = self.truth.price(option)
        # the customer is not infinitely naive: it walks away from a market far off value.
        # The limit is never broadcast -- it would leak the true price to every maker.
        limit = fair + self.case.customer_tolerance if customer_buys else fair - self.case.customer_tolerance

        await self.emit("order", {
            "day": day, "option_id": option.option_id, "text": str(option),
            "side": "buy" if customer_buys else "sell", "quantity": quantity,
            "counterparty_id": counterparty_id, "source": "RFQ",
        })

        if customer_buys:
            candidates = [(quote.offer_price, player, quote.offer_quantity)
                          for player, quote in quotes if quote.offer_price <= limit]
            candidates.sort(key=lambda entry: entry[0])
        else:
            candidates = [(quote.bid_price, player, quote.bid_quantity)
                          for player, quote in quotes if quote.bid_price >= limit]
            candidates.sort(key=lambda entry: -entry[0])

        fills: list[Fill] = []
        remaining = quantity
        index = 0
        while remaining > 0 and index < len(candidates):
            price = candidates[index][0]
            level = []
            while index < len(candidates) and candidates[index][0] == price:
                level.append((candidates[index][1], candidates[index][2]))
                index += 1
            # everyone showing the same price shares the flow evenly, a contract at a time
            self.flow_rng.shuffle(level)
            allocation = {player.player_id: 0 for player, _ in level}
            capacity = {player.player_id: size for player, size in level}
            while remaining > 0 and any(capacity.values()):
                for player, _ in level:
                    if remaining == 0:
                        break
                    if capacity[player.player_id] > 0:
                        capacity[player.player_id] -= 1
                        allocation[player.player_id] += 1
                        remaining -= 1
            for player, _ in level:
                filled = allocation[player.player_id]
                if filled:
                    fills.append(Fill(
                        player_id=player.player_id, name=player.name, option=option, price=price,
                        # the customer buying means the maker sold
                        quantity=-filled if customer_buys else filled,
                        counterparty_id=counterparty_id, source="RFQ",
                    ))

        if remaining:
            await self.emit("unfilled", {
                "day": day, "option_id": option.option_id, "remaining": remaining,
                "quantity": quantity, "side": "buy" if customer_buys else "sell",
                "reason": "no maker left inside the customer's limit",
            })
        return fills

    # ---------------------------------------------------------------- FOK
    async def _fok_phase(self, day: int) -> None:
        alive = [p for p in self.players if self.ledgers[p.player_id].alive]
        if not alive or not self.options or self.case.fok_per_day <= 0:
            return

        orders: list[tuple[BinaryOption, FokOrder, bool]] = []
        for _ in range(self.case.fok_per_day):
            option = self.flow_rng.choice(self.options)
            fair = self.truth.price(option)
            informed = self.flow_rng.random() < self.case.informed_probability
            taker_buys = self.flow_rng.random() < 0.5
            if informed:
                # an informed desk only trades where the maker is wrong: it buys below fair
                # and sells above it, so accepting without an edge test is a slow bleed
                edge = self.flow_rng.uniform(0.005, 0.05)
                price = fair - edge if taker_buys else fair + edge
                counterparty_id = self.flow_rng.choice(INFORMED_COUNTERPARTIES)
            else:
                # retail has its own view and is willing to pay up to act on it
                reference = fair + self.flow_rng.gauss(0.0, 0.08)
                crossing = self.flow_rng.uniform(0.0, 0.05)
                price = reference + crossing if taker_buys else reference - crossing
                counterparty_id = self.flow_rng.choice(RETAIL_COUNTERPARTIES)

            declared = self.declared_size.get(option.option_id)
            if declared is None:
                low, high = self.case.fok_size
                quantity = max(1, round(self.flow_rng.randint(low, high) * self.flow_scale))
            else:
                quantity = declared
            order = FokOrder(
                counterparty_id=counterparty_id, option_id=option.option_id,
                order_type=OrderType.BUY if taker_buys else OrderType.SELL,
                price=min(max(round(price, 2), 0.01), 0.99), quantity=quantity,
            )
            orders.append((option, order, informed))

        requests = [(option, order) for option, order, _ in orders]
        await self.emit("fok_sent", {
            "day": day,
            "orders": [{"option_id": option.option_id, "text": str(option),
                        "side": str(order.order_type), "price": order.price,
                        "quantity": order.quantity, "counterparty_id": order.counterparty_id}
                       for option, order, _ in orders],
        })

        results = await self._gather(alive, lambda player: player.fok_batch(requests))

        fills: list[Fill] = []
        for index, (option, order, _informed) in enumerate(orders):
            responses: list[dict[str, Any]] = []
            acceptors: list[Player] = []
            for player, outcome in zip(alive, results):
                if isinstance(outcome, str):
                    responses.append({"player_id": player.player_id, "name": player.name,
                                      "response": outcome})
                    continue
                accepted = bool(outcome[index]) if index < len(outcome) else False
                responses.append({"player_id": player.player_id, "name": player.name,
                                  "response": "accepted" if accepted else "rejected"})
                if accepted:
                    acceptors.append(player)

            allocation = self._split_fok(order.quantity, acceptors)
            for player in acceptors:
                size = allocation[player.player_id]
                if size:
                    fills.append(Fill(
                        player_id=player.player_id, name=player.name, option=option,
                        price=order.price,
                        # the taker buying means the maker sold
                        quantity=-size if order.order_type == OrderType.BUY else size,
                        counterparty_id=order.counterparty_id, source="FOK",
                    ))

            await self.emit("fok_result", {
                "day": day, "option_id": option.option_id, "text": str(option),
                "side": str(order.order_type), "price": order.price,
                "quantity": order.quantity, "counterparty_id": order.counterparty_id,
                "responses": responses,
                "allocation": [{"player_id": player.player_id, "name": player.name,
                                "quantity": allocation[player.player_id]}
                               for player in acceptors if allocation[player.player_id]],
            })

        await self._book_fills(fills)

    def _split_fok(self, quantity: int, acceptors: list[Player]) -> dict[int, int]:
        if not acceptors:
            return {}
        allocation = {player.player_id: quantity // len(acceptors) for player in acceptors}
        remainder = quantity - sum(allocation.values())
        for player in self.flow_rng.sample(acceptors, min(remainder, len(acceptors))):
            allocation[player.player_id] += 1
        return allocation

    # -------------------------------------------------------------- fills
    async def _book_fills(self, fills: list[Fill]) -> None:
        """Book on the server first, then tell each maker about its own fills only."""
        if not fills:
            return
        by_player: dict[int, list[Fill]] = {}
        rows: list[dict[str, Any]] = []
        for fill in fills:
            ledger = self.ledgers[fill.player_id]
            ledger.book(fill.option.option_id, fill.price, fill.quantity)
            by_player.setdefault(fill.player_id, []).append(fill)
            # cash is read straight after this fill is booked, so the feed reads as the
            # running balance it actually was rather than the end-of-round number
            rows.append({"player_id": fill.player_id, "name": fill.name,
                         "option_id": fill.option.option_id, "text": str(fill.option),
                         "side": "bought" if fill.quantity > 0 else "sold",
                         "price": fill.price, "quantity": abs(fill.quantity),
                         "counterparty_id": fill.counterparty_id, "source": fill.source,
                         "cash": round(ledger.cash, 4)})

        await self.emit("fills", {"day": self.day, "fills": rows})

        players_by_id = {player.player_id: player for player in self.players}
        await asyncio.gather(*[
            self._call_one(players_by_id[player_id], "on_trade",
                           players_by_id[player_id].trade_batch(
                               [(fill.option, fill.price, fill.quantity, fill.counterparty_id)
                                for fill in player_fills]))
            for player_id, player_fills in by_player.items()
        ])

    # ------------------------------------------------------- end of the day
    async def _advance_day(self, day: int) -> None:
        parameters = self.case.parameters_for_day(day)
        state = random.getstate()
        random.seed(self.path_rng.getrandbits(64))
        try:
            self.values = parameters.advance_step(self.values)
        finally:
            random.setstate(state)

        advanced: list[BinaryOption] = []
        expired: list[BinaryOption] = []
        for option in self.options:
            stepped = option.advance_step()
            self.contracts[stepped.option_id] = stepped
            (expired if stepped.steps_until_expiry == 0 else advanced).append(stepped)

        for option in expired:
            payoff = option.expiry_valuation(self.values)
            credits = []
            for ledger in self.ledgers.values():
                if option.option_id in ledger.longs or option.option_id in ledger.shorts:
                    long_size = ledger.longs.get(option.option_id, 0)
                    short_size = ledger.shorts.get(option.option_id, 0)
                    credit = ledger.credit_expiry(option.option_id, payoff)
                    credits.append({"player_id": ledger.player_id, "name": ledger.name,
                                    "long": long_size, "short": short_size,
                                    "credit": round(credit, 4),
                                    "cash": round(ledger.cash, 4)})
            await self.emit("expiry", {
                "day": day, "option_id": option.option_id, "text": str(option),
                "payoff": payoff,
                "observable": round(option.observable_value(self.values), 4),
                "credits": credits,
            })
            self.contracts.pop(option.option_id, None)

        # solvency is checked once a day, here -- after every expiry credit has landed
        for ledger in self.ledgers.values():
            if ledger.alive and ledger.cash < 0:
                ledger.bankrupt_day = day
                await self.emit("bankrupt", {
                    "day": day, "player_id": ledger.player_id, "name": ledger.name,
                    "cash": round(ledger.cash, 4),
                })

        self.truth.set_state(self.case.parameters_for_day(day + 1), self.values)
        self.options = advanced
        if self.case.options:
            # a declared book replaces what expired only when the case says so
            self.options.extend(self._list_for_day(day + 1))
        else:
            while len(self.options) < self.case.option_count:
                self.options.append(self._new_option())

        await self.emit("day_end", {
            "day": day, "num_days": self.case.num_days,
            "underlyings": {UNDERLYING_NAME_BY_ID[key]: value
                            for key, value in sorted(self.values.items())},
            "expired": [option.option_id for option in expired],
            "standings": self._standings(),
        })

        alive = [p for p in self.players if self.ledgers[p.player_id].alive]
        if alive:
            underlyings = self._underlyings()
            options = list(self.options)
            await self._gather(alive, lambda player: player.step_advance(underlyings, options))

    def _standings(self) -> list[dict[str, Any]]:
        rows = []
        for ledger in self.ledgers.values():
            rows.append({
                "player_id": ledger.player_id, "name": ledger.name, "is_bot": ledger.is_bot,
                "cash": round(ledger.cash, 4),
                "open_longs": sum(ledger.longs.values()),
                "open_shorts": sum(ledger.shorts.values()),
                "num_trades": ledger.num_trades, "volume": ledger.volume,
                "mark": round(self._mark(ledger), 4),
                "status": ledger.status,
            })
        rows.sort(key=lambda row: -row["mark"])
        return rows

    def _mark(self, ledger: Ledger) -> float:
        """Cash plus the true value of whatever is still open: the maker's PL right now."""
        value = ledger.cash
        for option_id, size in ledger.longs.items():
            option = self.contracts.get(option_id)
            if option is not None and size:
                value += self.truth.price(option) * size
        for option_id, size in ledger.shorts.items():
            option = self.contracts.get(option_id)
            if option is not None and size:
                value += (1.0 - self.truth.price(option)) * size
        return value - ledger.initial_cash

    # ------------------------------------------------------------ settlement
    async def _settle(self) -> dict[str, Any]:
        # open positions are marked at their true model value rather than settled on a coin
        # flip: the session ending is not an event the makers could have traded around
        results: list[dict[str, Any]] = []
        for ledger in self.ledgers.values():
            results.append({
                "player_id": ledger.player_id, "name": ledger.name, "is_bot": ledger.is_bot,
                "pl": round(self._mark(ledger), 4),
                "cash": round(ledger.cash, 4),
                "num_trades": ledger.num_trades, "volume": ledger.volume,
                "faults": ledger.faults, "status": ledger.status,
                "bankrupt_day": ledger.bankrupt_day,
                "disqualified": ledger.disqualified,
            })

        field_size = len(results)
        solvent = sorted([row for row in results if row["status"] == "OK"],
                         key=lambda row: -row["pl"])
        broken = sorted([row for row in results if row["status"] != "OK"],
                        key=lambda row: (-(row["bankrupt_day"] or 0), -row["pl"]))

        rank = 0
        previous_pl: float | None = None
        for index, row in enumerate(solvent, start=1):
            # ties share a rank, and share the points that go with it
            if previous_pl is None or row["pl"] < previous_pl:
                rank = index
                previous_pl = row["pl"]
            row["rank"] = rank
            row["points"] = self.points_for_rank(rank, field_size)
        # the broken finish behind everyone still standing, ordered by how long they lasted.
        # They are given real ranks rather than all being stamped last, so the table reads
        # 1, 2, 3, 4 -- but the points are zero regardless of where they land.
        for offset, row in enumerate(broken, start=len(solvent) + 1):
            row["rank"] = offset
            row["points"] = 0.0      # bankrupt or errored scores nothing, whatever the PL

        ordered = solvent + broken
        payload = {
            "match_id": self.match_id,
            "test_case": self.case.summary(),
            "field_size": field_size,
            "max_points": MAX_POINTS,
            "results": ordered,
        }
        await self.emit("match_result", payload)
        return payload

    @staticmethod
    def points_for_rank(rank: int, field_size: int) -> float:
        """First takes MAX_POINTS, last takes nothing, straight line in between."""
        if field_size <= 1:
            return MAX_POINTS
        return round(MAX_POINTS * (field_size - rank) / (field_size - 1), 3)

    # ------------------------------------------------------------------ #
    # calling out to the makers
    # ------------------------------------------------------------------ #
    async def _gather(self, players: list[Player], make: Callable[[Player], Awaitable[Any]]) -> list[Any]:
        return list(await asyncio.gather(*[self._call_one(player, "call", make(player))
                                           for player in players]))

    async def _call_all(self, label: str, make: Callable[[Player], Awaitable[Any]]) -> list[Any]:
        alive = [p for p in self.players if self.ledgers[p.player_id].alive]
        return list(await asyncio.gather(*[self._call_one(player, label, make(player))
                                           for player in alive]))

    async def _call_one(self, player: Player, label: str, awaitable: Awaitable[Any]) -> Any:
        """Every fault is the maker's own: it costs them the action, never the match."""
        try:
            return await awaitable
        except asyncio.TimeoutError:
            reason = "timeout"
        except Exception as error:                      # noqa: BLE001 - a maker may raise anything
            reason = f"error: {type(error).__name__}: {error}"[:200]

        ledger = self.ledgers[player.player_id]
        ledger.faults += 1
        await self.emit("fault", {
            "day": self.day, "player_id": player.player_id, "name": player.name,
            "stage": label, "reason": reason, "faults": ledger.faults,
        })
        if ledger.faults >= MAX_FAULTS and ledger.alive:
            ledger.disqualified = f"{ledger.faults} faults"
            await self.emit("disqualified", {
                "day": self.day, "player_id": player.player_id, "name": player.name,
                "reason": ledger.disqualified,
            })
        return reason
