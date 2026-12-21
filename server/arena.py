# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""The lobby: who is here, when the next match starts, and running it when it does.

Matches start on a wall-clock cadence -- every `MATCH_INTERVAL` seconds on the clock, so
everyone can see the same countdown -- and start early the moment the lobby is full. Each
match runs the complete testcase suite in order. A lobby that is short of players when the
bell rings still runs: the standing field -- the two reference makers -- is in every
match, so a solo practice run is ranked against something, and against the same something
every other match is.
"""
import asyncio
import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any, Final

import arena_protocol as wire
import display
from engine import MAX_POINTS, MatchEngine
from players import make_reference_bots
from remote import Connection, RemotePlayer
from testcases import TestCase, load_test_cases

MATCH_INTERVAL: Final[int] = int(os.environ.get("ARENA_MATCH_INTERVAL", "300"))
MAX_PLAYERS: Final[int] = int(os.environ.get("ARENA_MAX_PLAYERS", "30"))
MIN_PLAYERS: Final[int] = int(os.environ.get("ARENA_MIN_PLAYERS", "1"))
EVENT_BUFFER: Final[int] = 400
MATCH_HISTORY: Final[int] = 10
MATCHES_PATH: Final[Path] = Path(
    os.environ.get("ARENA_MATCHES", str(Path(__file__).with_name("matches.json")))
)

STATE_WAITING: Final[str] = "waiting"
STATE_RUNNING: Final[str] = "running"


class Arena:
    def __init__(self) -> None:
        self.connections: dict[int, Connection] = {}
        self.lobby: set[int] = set()          # connection ids that confirmed for the next match
        self.playing: set[int] = set()        # connection ids in the match running right now
        self.state: str = STATE_WAITING
        self.match_id: int = int(time.time()) % 100000
        self.next_start: float = self._next_boundary()
        self.forced_case: int | None = None
        self.current_case: TestCase | None = None
        self.recent_events: list[dict[str, Any]] = []
        self.last_result: dict[str, Any] | None = None
        # Plain-text event lines retained with each completed match for the dashboard.
        self._match_log: list[str] | None = None
        self._log_style = display.Style(colour=False)
        # A match is a complete testcase suite. Discard legacy per-case history on upgrade.
        saved_matches = _read_json(MATCHES_PATH, [])
        self.matches: list[dict[str, Any]] = [row for row in saved_matches if "cases" in row][
            -MATCH_HISTORY:]
        self._next_connection_id: int = 1
        self._full = asyncio.Event()
        self._sequence: int = 0

    # ------------------------------------------------------------------ #
    # connections
    # ------------------------------------------------------------------ #
    def register(self, websocket: Any) -> Connection:
        connection = Connection(websocket, self._next_connection_id)
        self._next_connection_id += 1
        self.connections[connection.connection_id] = connection
        return connection

    def unregister(self, connection: Connection) -> None:
        connection.close()
        self.connections.pop(connection.connection_id, None)
        self.lobby.discard(connection.connection_id)
        self.playing.discard(connection.connection_id)

    def join(self, connection: Connection) -> tuple[bool, str]:
        """Confirm a seat in the next match.

        Returns whether the member actually holds a seat, because a refused join -- a full
        lobby -- must not leave their client believing it is about to play.
        """
        if connection.connection_id in self.playing:
            return True, "you are already in the match that is running"
        if connection.connection_id in self.lobby:
            return True, "you are already in the lobby for the next match"
        if len(self.lobby) >= MAX_PLAYERS:
            return False, (f"the lobby is full ({MAX_PLAYERS}) -- you are not in this match. "
                           f"Press Y again when the next one opens.")
        self.lobby.add(connection.connection_id)
        connection.joined_match = self.match_id
        if len(self.lobby) >= MAX_PLAYERS:
            self._full.set()
        return True, f"joined -- seat {len(self.lobby)} of {MAX_PLAYERS}"

    def leave(self, connection: Connection) -> tuple[bool, str]:
        if connection.connection_id in self.lobby:
            self.lobby.discard(connection.connection_id)
            connection.joined_match = None
            return False, "left the lobby"
        return False, "you were not in the lobby"

    # ------------------------------------------------------------------ #
    # broadcasting
    # ------------------------------------------------------------------ #
    async def broadcast(self, message: dict[str, Any]) -> None:
        targets = list(self.connections.values())
        if targets:
            await asyncio.gather(*[target.send_quietly(message) for target in targets])

    async def emit(self, kind: str, payload: dict[str, Any]) -> None:
        """Render the event once per viewer and send them only the finished lines.

        Each one has their own name highlighted and their own colour and verbosity
        settings, so the formatting cannot be done once and shared -- but doing it here
        means a member's client never needs updating when the feed changes.
        """
        self._sequence += 1
        event = {"kind": kind, "seq": self._sequence, "match_id": self.match_id, **payload}
        self.recent_events.append(event)
        del self.recent_events[:-EVENT_BUFFER]
        if self._match_log is not None:
            self._match_log.extend(display.event_lines(event, self._log_style))

        await asyncio.gather(*[
            connection.send_quietly({"type": wire.MSG_EVENT, "kind": kind, "seq": event["seq"],
                                     "lines": lines})
            for connection, lines in (
                (connection, display.event_lines(event, connection.style, connection.quiet))
                for connection in list(self.connections.values()))
            if lines
        ])

    async def send_lines(self, connection: Connection, message_type: str,
                         lines: list[str], **extra: Any) -> None:
        if lines:
            await connection.send_quietly({"type": message_type, "lines": lines, **extra})

    def lobby_state(self) -> dict[str, Any]:
        cases = self._selected_cases()
        case = cases[0] if cases else None
        return {
            "type": wire.MSG_LOBBY,
            "state": self.state,
            "match_id": self.match_id,
            "starts_in": max(0.0, round(self.next_start - time.time(), 1)),
            "interval": MATCH_INTERVAL,
            "capacity": MAX_PLAYERS,
            "min_players": MIN_PLAYERS,
            "joined": [self.connections[cid].name for cid in sorted(self.lobby)
                       if cid in self.connections],
            "playing": [self.connections[cid].name for cid in sorted(self.playing)
                        if cid in self.connections],
            "spectators": max(0, len(self.connections) - len(self.lobby) - len(self.playing)),
            "test_case": case.summary() if case else None,
            "test_case_count": len(cases) if cases else 0,
            "test_case_locked": self.forced_case is not None,
        }

    # ------------------------------------------------------------------ #
    # the schedule
    # ------------------------------------------------------------------ #
    @staticmethod
    def _next_boundary() -> float:
        now = time.time()
        return (int(now // MATCH_INTERVAL) + 1) * MATCH_INTERVAL

    def _selected_cases(self) -> list[TestCase] | None:
        """Return the complete testcase suite, optionally starting with an admin choice."""
        try:
            cases = load_test_cases()
        except Exception:                                # noqa: BLE001 - a bad edit to the JSON
            return None
        numbers = sorted(cases)
        if self.forced_case is not None and self.forced_case in cases:
            numbers.remove(self.forced_case)
            numbers.insert(0, self.forced_case)
        return [cases[number] for number in numbers]

    async def scheduler(self) -> None:
        """Runs forever: count down, run a match, count down again."""
        while True:
            try:
                await self._cycle()
            except asyncio.CancelledError:
                raise
            except Exception as error:                   # noqa: BLE001 - never kill the loop
                await self.broadcast({"type": wire.MSG_ERROR,
                                      "message": f"scheduler recovered from: {error!r}"})
                await asyncio.sleep(2.0)

    async def _cycle(self) -> None:
        self.state = STATE_WAITING
        self.next_start = self._next_boundary()
        self._full.clear()
        for connection in self.connections.values():
            connection.prompted = False
        await self.broadcast(self.lobby_state())

        while time.time() < self.next_start and not self._full.is_set():
            await self._seat_and_prompt()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._full.wait(), timeout=1.0)
            await self.broadcast(self.lobby_state())

        participants = [self.connections[cid] for cid in sorted(self.lobby)
                        if cid in self.connections and self.connections[cid].open]
        self.lobby.clear()
        self._full.clear()

        if len(participants) < MIN_PLAYERS:
            await self.broadcast({
                "type": wire.MSG_ERROR,
                "message": f"no match this cycle: {len(participants)} of {MIN_PLAYERS} "
                           f"players confirmed. Next start in {MATCH_INTERVAL}s.",
            })
            return

        await self._run_match(participants)

    async def _seat_and_prompt(self) -> None:
        """Anyone on always-join takes their seat automatically; everyone else is asked once."""
        lobby = self.lobby_state()
        for connection in list(self.connections.values()):
            if (connection.web or not connection.open
                    or connection.connection_id in self.lobby
                    or connection.connection_id in self.playing):
                continue
            if connection.always:
                seated, message_text = self.join(connection)
                await self.send_lines(connection, wire.MSG_NOTICE,
                                      [connection.style.ink(display.CYAN, f"  {message_text}")],
                                      seated=seated)
            elif not connection.prompted:
                connection.prompted = True
                await self.send_lines(connection, wire.MSG_NOTICE,
                                      display.prompt_lines(lobby, connection.style))

    async def _run_match(self, participants: list[Connection]) -> None:
        cases = self._selected_cases()
        if cases is None:
            await self.broadcast({"type": wire.MSG_ERROR,
                                  "message": "testcases.json failed to load; match skipped"})
            return

        self.state = STATE_RUNNING
        self.playing = {connection.connection_id for connection in participants}
        suite_id = self.match_id
        self._match_log = []
        results: list[dict[str, Any]] = []
        try:
            for case_index, case in enumerate(cases, start=1):
                result = await self._run_case(case, participants, case_index, len(cases), suite_id)
                if result is not None:
                    results.append(result)
        finally:
            self.playing.clear()
            self.state = STATE_WAITING

        if results:
            self._record_match(suite_id, results, self._match_log)
            await asyncio.gather(*[
                connection.send_quietly({
                    "type": wire.MSG_MATCH_END, "match_id": suite_id,
                    "suite_complete": True,
                    "lines": display.suite_result_lines(suite_id, results, connection.style)})
                for connection in list(self.connections.values())
            ])
        self._match_log = None
        self.match_id += 1

    async def _run_case(self, case: TestCase, participants: list[Connection],
                        case_index: int, case_count: int,
                        suite_id: int) -> dict[str, Any] | None:
        """Run one case while its complete suite is in progress."""
        self.current_case = case
        remotes = [RemotePlayer(connection, index)
                   for index, connection in enumerate(participants, start=1)]
        # The standing field -- the two reference makers -- plays every match, full lobby
        # or not, so that a rank is worth the same thing in every one of them. Nothing is
        # topped up beyond them: what a member is ranked against no longer depends on who
        # turned up, and every opponent quotes by one unchanging published rule.
        references = make_reference_bots(first_player_id=len(remotes) + 1)
        players = [*remotes, *references]

        await self.broadcast({
            "type": wire.MSG_MATCH_START,
            "match_id": suite_id,
            "test_case": case.summary(),
            "case_index": case_index,
            "case_count": case_count,
            "max_points": MAX_POINTS,
            "players": [{"player_id": p.player_id, "name": p.name, "is_bot": p.is_bot}
                        for p in players],
        })

        try:
            result = await MatchEngine(case, players, self.emit, suite_id).run()
        except Exception as error:                       # noqa: BLE001 - one bad case, not the suite
            await self.broadcast({"type": wire.MSG_ERROR,
                                  "message": f"match {suite_id} aborted: {error!r}"})
            result = None

        if result is not None:
            self.last_result = result
            await asyncio.gather(*[
                connection.send_quietly({
                    "type": wire.MSG_MATCH_END, "match_id": result["match_id"],
                    "lines": display.result_lines(result, connection.style)})
                for connection in list(self.connections.values())
            ])
        return result

    # ------------------------------------------------------------------ #
    # standings across matches
    # ------------------------------------------------------------------ #
    @staticmethod
    def _compact_result(result: dict[str, Any]) -> dict[str, Any]:
        return {
            "test_case": {"number": result["test_case"]["number"],
                          "name": result["test_case"]["name"]},
            "field_size": result["field_size"],
            "results": [{key: row[key] for key in
                         ("name", "is_bot", "rank", "points", "pl", "cash",
                          "num_trades", "volume", "status")}
                        for row in result["results"]],
        }

    def _record_match(self, suite_id: int, results: list[dict[str, Any]],
                      log: list[str] | None = None) -> None:
        """Persist one complete testcase suite, retaining only the latest ten suites."""
        self.matches.append({
            "match_id": suite_id,
            "finished_at": time.time(),
            "case_count": len(results),
            "cases": [self._compact_result(result) for result in results],
            "log": list(log or []),
        })
        del self.matches[:-MATCH_HISTORY]
        _write_json(MATCHES_PATH, self.matches)


def _read_json(path: Path, fallback: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except Exception:                                    # noqa: BLE001 - absent or corrupt is fine
        return fallback


def _write_json(path: Path, payload: Any) -> None:
    with contextlib.suppress(Exception):
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
