# free signals: https://194-242-56-10.sslip.io/m/gh
"""The simulator's own view of the world: what an option is really worth.

The engine needs true prices for two jobs -- pricing the informed FOK flow, and marking
positions that are still open when the session ends. Both are Monte Carlo over the true
`MarketParameters`, so they share one sampler.

The trick that makes it cheap: every option with the same number of steps to expiry shares
the same forward distribution, so the terminal states are sampled once per horizon per day
and every option on that horizon is priced off the same sample.
"""
import random
from typing import Final

from arena_model import BinaryOption, MarketParameters, OptionLeg

DEFAULT_PATHS: Final[int] = 900


class Truth:
    def __init__(
        self,
        parameters: MarketParameters,
        values: dict[int, float],
        rng: random.Random,
        paths: int = DEFAULT_PATHS,
    ) -> None:
        self.parameters = parameters
        self.values = dict(values)
        self.paths = paths
        self._rng = rng
        self._terminal_by_horizon: dict[int, list[dict[int, float]]] = {}

    def set_state(self, parameters: MarketParameters, values: dict[int, float]) -> None:
        """A new day, or a regime shift: everything sampled so far is stale."""
        self.parameters = parameters
        self.values = dict(values)
        self._terminal_by_horizon.clear()

    def terminal(self, steps: int) -> list[dict[int, float]]:
        if steps <= 0:
            return [dict(self.values)]
        if steps in self._terminal_by_horizon:
            return self._terminal_by_horizon[steps]

        # `MarketParameters.advance_step` draws from the global `random` module, so the
        # sampler is seeded from our own rng to keep a match reproducible from its seed
        state = random.getstate()
        random.seed(self._rng.getrandbits(64))
        try:
            sample: list[dict[int, float]] = []
            for _ in range(self.paths):
                values = dict(self.values)
                for _ in range(steps):
                    values = self.parameters.advance_step(values)
                sample.append(values)
        finally:
            random.setstate(state)

        self._terminal_by_horizon[steps] = sample
        return sample

    def price(self, option: BinaryOption) -> float:
        sample = self.terminal(option.steps_until_expiry)
        hits = sum(option.expiry_valuation(values) for values in sample)
        return hits / len(sample)

    def observable_moments(self, legs: tuple[OptionLeg, ...], steps: int) -> tuple[float, float]:
        """Mean and standard deviation of an option's observable at its horizon.

        Used to place strikes: drawing a strike a given number of sd from the mean puts an
        option at a known part of the distribution regardless of whether it is a single
        name, a rate, or an AJR-vs-THR spread where the sector shock largely cancels.
        """
        sample = self.terminal(steps)
        observed = [sum(leg.weight * values[leg.underlying_id] for leg in legs)
                    for values in sample]
        mean = sum(observed) / len(observed)
        variance = sum((value - mean) ** 2 for value in observed) / max(len(observed) - 1, 1)
        return mean, variance ** 0.5
