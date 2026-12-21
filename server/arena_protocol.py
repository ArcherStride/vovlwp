# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""The server's side of the wire format, and the one place it is written down in code.

Everything on the wire is JSON. The dataclasses in `arena_model` are frozen and not
JSON-serialisable, so each one gets an explicit encode/decode pair here. The encoding
is deliberately positional-free (dicts, not tuples) so a future field can be added
without breaking older clients.

The stock client does not import this module -- it is a single file a member drops next
to their maker, and it decodes the handful of shapes it needs inline. `PROTOCOL.md` is
the contract between the two, and is what a client in another language implements.

The RPC surface is exactly the exchange's interface to a `MarketMaker` -- `warm_up`,
`quote`, `respond_to_fok`, `on_trade` and `on_step_advance`. Nothing else on a member's
class is ever called.
"""
from typing import Any

from arena_model import (BinaryOption, FokOrder, MarketHistory, OptionLeg, OrderType,
                         Quote, Underlying)

PROTOCOL_VERSION: int = 1

# --------------------------------------------------------------------------- #
# message types
# --------------------------------------------------------------------------- #

# server -> client
MSG_WELCOME = "welcome"
MSG_LOBBY = "lobby"
MSG_MATCH_START = "match_start"
MSG_CALL = "call"
MSG_EVENT = "event"
MSG_MATCH_END = "match_end"
MSG_ERROR = "error"
MSG_NOTICE = "notice"

# client -> server
MSG_HELLO = "hello"
MSG_JOIN = "join"
MSG_LEAVE = "leave"
MSG_RESULT = "result"
MSG_PONG = "pong"

# rpc methods (the `method` field of a MSG_CALL). Every one is a batch: the exchange
# asks for every quote in a round before it routes any of them, so a round trip per
# option would be both wrong and far too slow with thirty players connected.
CALL_INIT = "init"
CALL_WARM_UP = "warm_up"
CALL_QUOTE_BATCH = "quote_batch"
CALL_FOK_BATCH = "fok_batch"
CALL_TRADE_BATCH = "trade_batch"
CALL_STEP_ADVANCE = "step_advance"


# --------------------------------------------------------------------------- #
# codecs
# --------------------------------------------------------------------------- #
def encode_underlying(underlying: Underlying) -> dict[str, Any]:
    return {
        "name": underlying.name,
        "underlying_id": underlying.underlying_id,
        "value": underlying.value,
    }


def decode_underlying(payload: dict[str, Any]) -> Underlying:
    return Underlying(
        name=payload["name"],
        underlying_id=payload["underlying_id"],
        value=payload["value"],
    )


def encode_option(option: BinaryOption) -> dict[str, Any]:
    return {
        "legs": [{"underlying_id": leg.underlying_id, "weight": leg.weight} for leg in option.legs],
        "option_id": option.option_id,
        "steps_until_expiry": option.steps_until_expiry,
        "strike": option.strike,
    }


def decode_option(payload: dict[str, Any]) -> BinaryOption:
    return BinaryOption(
        legs=tuple(OptionLeg(underlying_id=leg["underlying_id"], weight=leg["weight"])
                   for leg in payload["legs"]),
        option_id=payload["option_id"],
        steps_until_expiry=payload["steps_until_expiry"],
        strike=payload["strike"],
    )


def encode_quote(quote: Quote) -> dict[str, Any]:
    return {
        "bid_price": quote.bid_price,
        "bid_quantity": quote.bid_quantity,
        "offer_price": quote.offer_price,
        "offer_quantity": quote.offer_quantity,
    }


def decode_quote(payload: dict[str, Any] | None) -> Quote | None:
    if payload is None:
        return None
    return Quote(
        bid_price=payload["bid_price"],
        bid_quantity=payload["bid_quantity"],
        offer_price=payload["offer_price"],
        offer_quantity=payload["offer_quantity"],
    )


def encode_fok(order: FokOrder) -> dict[str, Any]:
    return {
        "counterparty_id": order.counterparty_id,
        "option_id": order.option_id,
        "order_type": str(order.order_type),
        "price": order.price,
        "quantity": order.quantity,
    }


def decode_fok(payload: dict[str, Any]) -> FokOrder:
    return FokOrder(
        counterparty_id=payload["counterparty_id"],
        option_id=payload["option_id"],
        order_type=OrderType(payload["order_type"]),
        price=payload["price"],
        quantity=payload["quantity"],
    )


def encode_history(history: MarketHistory) -> dict[str, Any]:
    # JSON object keys are always strings, so the underlying ids round-trip as strings
    return {str(underlying_id): list(values)
            for underlying_id, values in history.values_by_underlying_id.items()}


def decode_history(payload: dict[str, Any]) -> MarketHistory:
    return MarketHistory({int(underlying_id): tuple(values)
                          for underlying_id, values in payload.items()})
