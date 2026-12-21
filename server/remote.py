# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""A member's own process, at the far end of a websocket, presented to the engine as a Player.

Their code never crosses the wire. The server sends a request -- "quote these options",
"here is an FOK, do you want it" -- and their client runs their own `MarketMaker` locally
and sends back only the answer.

Every call is a batch, because the exchange asks for every quote in a round before routing
any of them: a round trip per option would be both wrong and far too slow with thirty
players connected.
"""
import asyncio
import contextlib
import time
from typing import Any, Final

from arena_model import BinaryOption, FokOrder, MarketHistory, Underlying
import arena_protocol as wire
from display import Style
from players import Player

# per-call deadlines. Generous, because a member's pricer may be doing real Monte Carlo,
# but finite, because thirty players share one match clock.
TIMEOUT_INIT: Final[float] = 20.0
TIMEOUT_WARM_UP: Final[float] = 45.0
TIMEOUT_PER_OPTION: Final[float] = 0.4
TIMEOUT_QUOTE_BASE: Final[float] = 5.0
TIMEOUT_QUOTE_MAX: Final[float] = 30.0
TIMEOUT_TRADE: Final[float] = 10.0
TIMEOUT_STEP: Final[float] = 20.0


class ClientGoneError(RuntimeError):
    """The socket closed, or the client answered something that was not an answer."""


class Connection:
    """One websocket, with request/response correlation on top of it."""

    def __init__(self, websocket: Any, connection_id: int) -> None:
        self.websocket = websocket
        self.connection_id = connection_id
        self.name: str = f"anon-{connection_id}"
        self.maker_label: str = "unknown"
        self.joined_match: int | None = None
        # how this viewer wants the feed rendered -- the server does all of it
        self.colour: bool = True
        self.quiet: bool = False
        self.always: bool = False
        self.web: bool = False
        self.prompted: bool = False
        self.open: bool = True
        self.connected_at: float = time.time()
        self.last_seen: float = time.time()
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_call_id: int = 1
        self._send_lock = asyncio.Lock()

    @property
    def style(self) -> Style:
        return Style(me=self.name, colour=self.colour and not self.web)

    async def send(self, message: dict[str, Any]) -> None:
        if not self.open:
            raise ClientGoneError(f"{self.name} is not connected")
        async with self._send_lock:
            await self.websocket.send_json(message)

    async def send_quietly(self, message: dict[str, Any]) -> None:
        """Broadcasts must never take the server down with one dead socket."""
        with contextlib.suppress(Exception):
            await self.send(message)

    async def call(self, method: str, args: dict[str, Any], timeout: float) -> Any:
        if not self.open:
            raise ClientGoneError(f"{self.name} disconnected")
        call_id = self._next_call_id
        self._next_call_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[call_id] = future
        try:
            await self.send({"type": wire.MSG_CALL, "id": call_id, "method": method, "args": args})
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(call_id, None)

    def resolve(self, message: dict[str, Any]) -> None:
        future = self._pending.get(message.get("id"))
        if future is None or future.done():
            return                                  # a late answer to a call that already timed out
        if message.get("ok"):
            future.set_result(message.get("value"))
        else:
            future.set_exception(RuntimeError(str(message.get("error"))[:300]))

    def close(self) -> None:
        self.open = False
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ClientGoneError(f"{self.name} disconnected"))
        self._pending.clear()


class RemotePlayer(Player):
    def __init__(self, connection: Connection, player_id: int) -> None:
        self.connection = connection
        self.player_id = player_id
        self.name = connection.name
        self.is_bot = False

    async def init(self, underlyings: list[Underlying], options: list[BinaryOption],
                   cash: float) -> None:
        await self.connection.call(wire.CALL_INIT, {
            "underlyings": [wire.encode_underlying(u) for u in underlyings],
            "options": [wire.encode_option(o) for o in options],
            "cash": cash,
        }, TIMEOUT_INIT)

    async def warm_up(self, history: MarketHistory) -> None:
        await self.connection.call(wire.CALL_WARM_UP, {
            "history": wire.encode_history(history),
        }, TIMEOUT_WARM_UP)

    async def quote_batch(self, requests: list[tuple[BinaryOption, int]]) -> list[Any]:
        payload = await self.connection.call(wire.CALL_QUOTE_BATCH, {
            "requests": [{"option": wire.encode_option(option), "counterparty_id": counterparty_id}
                         for option, counterparty_id in requests],
        }, self._quote_timeout(len(requests)))
        if not isinstance(payload, list):
            raise ClientGoneError(f"{self.name} returned {type(payload).__name__} for quote_batch")

        quotes: list[Any] = []
        for entry in payload[:len(requests)]:
            if entry is None:
                quotes.append(None)
                continue
            try:
                # `Quote` validates itself: crossed, out of range or sub-penny prices are
                # rejected here rather than being silently repaired into a tradable market
                quotes.append(wire.decode_quote(entry))
            except Exception:                       # noqa: BLE001 - the client's problem, not ours
                quotes.append("invalid")
        return quotes

    async def fok_batch(self, requests: list[tuple[BinaryOption, FokOrder]]) -> list[bool]:
        payload = await self.connection.call(wire.CALL_FOK_BATCH, {
            "requests": [{"option": wire.encode_option(option), "fok": wire.encode_fok(order)}
                         for option, order in requests],
        }, self._quote_timeout(len(requests)))
        if not isinstance(payload, list):
            raise ClientGoneError(f"{self.name} returned {type(payload).__name__} for fok_batch")
        return [bool(entry) for entry in payload[:len(requests)]]

    async def trade_batch(self, trades: list[tuple[BinaryOption, float, int, int]]) -> None:
        await self.connection.call(wire.CALL_TRADE_BATCH, {
            "trades": [{"option": wire.encode_option(option), "price": price,
                        "quantity": quantity, "counterparty_id": counterparty_id}
                       for option, price, quantity, counterparty_id in trades],
        }, TIMEOUT_TRADE)

    async def step_advance(self, underlyings: list[Underlying],
                           options: list[BinaryOption]) -> None:
        await self.connection.call(wire.CALL_STEP_ADVANCE, {
            "underlyings": [wire.encode_underlying(u) for u in underlyings],
            "options": [wire.encode_option(o) for o in options],
        }, TIMEOUT_STEP)

    @staticmethod
    def _quote_timeout(num_requests: int) -> float:
        return min(TIMEOUT_QUOTE_BASE + TIMEOUT_PER_OPTION * num_requests, TIMEOUT_QUOTE_MAX)
