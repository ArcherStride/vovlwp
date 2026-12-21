# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Loader for the scored arena test cases.

The cases themselves live in `testcases.json` so the arena can be retuned without
touching Python. This module is only the schema, the defaults merge, and validation.

A case either declares its option book contract by contract (`options`, an `OptionSpec`
each) or leaves it to the engine's strike generator. Declaring it is what makes a case a
fixed scenario rather than a distribution to draw from: same strikes, same expiries, same
listing days in every match. `freeze_book.py` converts one kind into the other.

`load_test_cases()` re-reads the file every call and the engine calls it when a match
starts, so an edit to the JSON lands on the very next match with no restart.
"""
import json
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Final

from arena_model import (AJARAI_UNDERLYING_ID, FED_FUNDS_RATE_UNDERLYING_ID,
                         MarketParameters, THERIODIC_UNDERLYING_ID)

TESTCASE_PATH: Final[Path] = Path(__file__).with_name("testcases.json")
# 1 is a case that draws its option book at run time, 2 is one that declares it. Both
# load, so dropping a declared book back to a drawn one -- or rolling the server back --
# never turns into a "match skipped" on a file the running process cannot read.
SUPPORTED_SCHEMA_VERSIONS: Final[tuple[int, ...]] = (1, 2)

UNDERLYING_ID_BY_NAME: Final[dict[str, int]] = {
    "FED": FED_FUNDS_RATE_UNDERLYING_ID,
    "AJR": AJARAI_UNDERLYING_ID,
    "THR": THERIODIC_UNDERLYING_ID,
}


@dataclass(frozen=True)
class OptionSpec:
    """One option a case lists by hand, rather than leaving it to the strike generator.

    `day` is the first day it can be quoted, so a case declares its whole session up
    front: the opening book is everything with `day` 1, and a later day is what replaces
    what expired. `size`, when set, is the exact quantity every order on this option
    trades in -- the case's own `customer_size` and `fok_size` ranges are what apply
    when it is left out.
    """
    legs: tuple[tuple[int, float], ...]
    strike: float
    expiry: int
    day: int = 1
    size: int | None = None

    @property
    def text(self) -> str:
        names = {value: key for key, value in UNDERLYING_ID_BY_NAME.items()}
        terms = "".join(f"{'+' if weight > 0 and index else ''}"
                        f"{'' if abs(weight) == 1 else abs(weight)}"
                        f"{'-' if weight < 0 else ''}{names[underlying_id]}"
                        for index, (underlying_id, weight) in enumerate(self.legs))
        return f"{terms} >= {self.strike:.2f} in {self.expiry}d"


@dataclass(frozen=True)
class TestCase:
    number: int
    name: str
    description: str
    parameters: MarketParameters
    seed: int
    capital: float
    num_days: int
    history_days: int
    # how many options are live at once, and how many of them get an RFQ each day. Real
    # traffic is far sparser than the book is wide, which is what separates a maker that
    # sizes against the book from one that sizes against observed round width.
    option_count: int
    rfq_per_day: int
    customer_size: tuple[int, int]
    fok_per_day: int
    fok_size: tuple[int, int]
    # An RFQ is split across makers by price priority and an FOK is split among everyone who
    # accepts it, so a fixed order size starves a thirty-player field. Order sizes are scaled
    # by `1 + (field - 1) * flow_per_player`; a case sets this to 0 to stay deliberately
    # starved and make tightness the only thing that pays.
    flow_per_player: float
    # fraction of FOKs priced off the true model rather than off a noisy guess: the
    # informed ones are the flow that picks a lazy maker apart
    informed_probability: float
    # how far from true value a customer will still cross. Without it a lone maker in an
    # empty lobby could quote 0.00/1.00 and print money off a customer with no limit.
    customer_tolerance: float
    min_expiry: int
    max_expiry: int
    spread_option_probability: float
    rate_option_probability: float
    strike_width: float
    start_values: dict[int, float]
    # the field a case wants to be ranked over. The two reference makers are in every
    # match whoever else turns up, so nothing is seeded off this any more; it stays as the
    # case's own statement of how many makers the case was tuned for
    min_field_size: int
    # a regime that switches halfway through the session, to punish a fit that never refits
    late_parameters: MarketParameters | None = None
    # the session's option book, written out contract by contract. A case that leaves this
    # empty draws its book instead, from `option_count`, the expiry range and `strike_width`
    options: tuple[OptionSpec, ...] = ()

    @property
    def label(self) -> str:
        return f"T{self.number:02d} {self.name}"

    @property
    def book_size(self) -> int:
        """How many options are live at once -- declared or drawn, whichever this case is."""
        if not self.options:
            return self.option_count
        return max(_live_book_by_day(self).values(), default=0)

    def parameters_for_day(self, day: int) -> MarketParameters:
        if self.late_parameters is None or day < self.num_days / 2:
            return self.parameters
        return self.late_parameters

    def summary(self) -> dict[str, Any]:
        """What the client prints when a match starts."""
        return {
            "number": self.number,
            "name": self.name,
            "description": self.description,
            "capital": self.capital,
            "num_days": self.num_days,
            "option_count": self.book_size,
            "rfq_per_day": self.rfq_per_day,
            "fok_per_day": self.fok_per_day,
            "history_days": self.history_days,
            "informed_probability": self.informed_probability,
            "regime_shift": self.late_parameters is not None,
            "declared_book": len(self.options),
        }


_PARAMETER_NAMES: Final[tuple[str, ...]] = tuple(f.name for f in fields(MarketParameters))
_CASE_NAMES: Final[tuple[str, ...]] = tuple(f.name for f in fields(TestCase))
_OPTION_NAMES: Final[frozenset[str]] = frozenset({"underlying", "legs", "strike", "expiry",
                                                  "day", "size"})


def _build_option(entry: dict[str, Any]) -> OptionSpec:
    """One entry of a case's `options` array.

    A single-name option is written `"underlying": "AJR"`; anything else lists its legs as
    `[["AJR", 1], ["THR", -1]]`, which is the AJR-vs-THR spread the exchange lists.
    """
    unknown = set(entry) - _OPTION_NAMES
    if unknown:
        raise ValueError(f"option {entry}: unknown field(s) {sorted(unknown)}")
    if ("underlying" in entry) == ("legs" in entry):
        raise ValueError(f"option {entry}: give exactly one of 'underlying' or 'legs'")

    raw_legs = [[entry["underlying"], 1.0]] if "underlying" in entry else entry["legs"]
    legs: list[tuple[int, float]] = []
    for leg in raw_legs:
        name, weight = (leg["underlying"], leg.get("weight", 1.0)) if isinstance(leg, dict) else leg
        if name not in UNDERLYING_ID_BY_NAME:
            raise ValueError(f"option {entry}: unknown underlying {name!r}; "
                             f"expected one of {sorted(UNDERLYING_ID_BY_NAME)}")
        legs.append((UNDERLYING_ID_BY_NAME[name], float(weight)))

    return OptionSpec(legs=tuple(legs), strike=float(entry["strike"]),
                      expiry=int(entry["expiry"]), day=int(entry.get("day", 1)),
                      size=None if entry.get("size") is None else int(entry["size"]))


def _build_case(defaults: dict[str, Any], entry: dict[str, Any]) -> TestCase:
    merged: dict[str, Any] = {**defaults, **entry}

    unknown = set(merged) - set(_CASE_NAMES) - {"parameters", "late_parameters"}
    if unknown:
        raise ValueError(f"case {entry.get('number', '?')}: unknown field(s) {sorted(unknown)}")

    base_parameters: dict[str, Any] = {**defaults.get("parameters", {}),
                                       **entry.get("parameters", {})}
    unknown = set(base_parameters) - set(_PARAMETER_NAMES)
    if unknown:
        raise ValueError(f"case {entry.get('number', '?')}: unknown parameter(s) {sorted(unknown)}")
    parameters = MarketParameters(**base_parameters)

    late_parameters: MarketParameters | None = None
    if "late_parameters" in entry:
        # a shift only lists what changes, on top of the case's own parameters
        late_parameters = MarketParameters(**{**base_parameters, **entry["late_parameters"]})

    merged["parameters"] = parameters
    merged["late_parameters"] = late_parameters
    merged["options"] = tuple(_build_option(option) for option in merged.get("options", ()))
    merged["customer_size"] = tuple(merged["customer_size"])
    merged["fok_size"] = tuple(merged["fok_size"])
    merged["start_values"] = {int(key): float(value)
                              for key, value in merged["start_values"].items()}

    case = TestCase(**{name: merged[name] for name in _CASE_NAMES})
    _validate(case)
    return case


def _validate(case: TestCase) -> None:
    problems: list[str] = []
    if case.capital <= 0:
        problems.append("capital must be positive")
    if case.num_days <= 0:
        problems.append("num_days must be positive")
    if case.option_count <= 0:
        problems.append("option_count must be positive")
    live = _live_book_by_day(case) if case.options else {}
    if case.options:
        widest = max(live.values(), default=0)
        if not 1 <= case.rfq_per_day <= widest:
            problems.append(f"rfq_per_day must be between 1 and {widest}, the most options "
                            "the declared book ever has live at once")
    elif not 1 <= case.rfq_per_day <= case.option_count:
        problems.append("rfq_per_day must be between 1 and option_count")
    if case.history_days < 2:
        problems.append("history_days must be at least 2")
    if not 1 <= case.min_expiry <= case.max_expiry:
        problems.append("expiries must satisfy 1 <= min_expiry <= max_expiry")
    if not 0.0 <= case.informed_probability <= 1.0:
        problems.append("informed_probability must be in [0, 1]")
    if case.spread_option_probability + case.rate_option_probability > 1.0:
        problems.append("spread and rate option probabilities must not sum above 1")
    for name in ("customer_size", "fok_size"):
        low, high = getattr(case, name)
        if not 1 <= low <= high:
            problems.append(f"{name} must satisfy 1 <= low <= high")
    if set(case.start_values) != {1, 2, 3}:
        problems.append("start_values must contain exactly underlyings 1 (FED), 2 (AJR), 3 (THR)")
    for index, option in enumerate(case.options):
        where = f"option {index + 1} ({option.text})"
        if option.expiry < 1:
            problems.append(f"{where}: expiry must be at least 1")
        if not 1 <= option.day <= case.num_days:
            problems.append(f"{where}: day must be between 1 and num_days ({case.num_days})")
        if option.size is not None and option.size < 1:
            problems.append(f"{where}: size must be at least 1")
        if not option.legs:
            problems.append(f"{where}: must have at least one leg")
        if any(weight == 0 for _, weight in option.legs):
            problems.append(f"{where}: leg weights must be non-zero")
        if len({underlying_id for underlying_id, _ in option.legs}) != len(option.legs):
            problems.append(f"{where}: legs must reference distinct underlyings")
    if case.options:
        if not live.get(1):
            problems.append("a declared book must list at least one option on day 1")
        empty = sorted(day for day in range(1, case.num_days + 1) if not live.get(day))
        if empty:
            problems.append(f"the declared book has no options live on day(s) {empty}")
    if problems:
        raise ValueError(f"test case {case.number} ({case.name}): " + "; ".join(problems))


def _live_book_by_day(case: TestCase) -> dict[int, int]:
    """How many declared options are quotable on each day of the session.

    An option listed on day `d` with `expiry` steps is quoted on `d` and settles at the end
    of day `d + expiry - 1`, so this is also what catches a book that runs dry halfway.
    """
    live: dict[int, int] = {day: 0 for day in range(1, case.num_days + 1)}
    for option in case.options:
        for day in range(option.day, min(option.day + option.expiry, case.num_days + 1)):
            live[day] += 1
    return live


def load_test_cases(path: Path | None = None) -> dict[int, TestCase]:
    document = json.loads((path or TESTCASE_PATH).read_text())
    if document.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(
            f"testcases.json schema_version {document.get('schema_version')!r} is not one of "
            f"the supported {list(SUPPORTED_SCHEMA_VERSIONS)}"
        )

    defaults: dict[str, Any] = document["defaults"]
    cases: dict[int, TestCase] = {}
    for entry in document["cases"]:
        case = _build_case(defaults, entry)
        if case.number in cases:
            raise ValueError(f"duplicate test case number {case.number}")
        cases[case.number] = case
    if not cases:
        raise ValueError("testcases.json defines no cases")
    return cases


def get_test_case(number: int, path: Path | None = None) -> TestCase:
    cases = load_test_cases(path)
    if number not in cases:
        raise KeyError(f"no such test case {number}; defined cases are {sorted(cases)}")
    return cases[number]
