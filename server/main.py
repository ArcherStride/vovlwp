# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""FastAPI entry point for the Akuna arena.

    uvicorn main:app --host 0.0.0.0 --port 8000

Sits behind Nginx Proxy Manager at akuna.server.strixthekiet.me, so the members' clients
connect to wss://akuna.server.strixthekiet.me/ws. Websocket support must be switched on in
the proxy host, otherwise the upgrade never reaches this process.
"""
import asyncio
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Final

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

import arena_protocol as wire
import display
from arena import MATCH_HISTORY, MATCH_INTERVAL, MAX_PLAYERS, MIN_PLAYERS, Arena
from engine import MAX_POINTS
from testcases import load_test_cases

DASHBOARD_PATH: Final[Path] = Path(__file__).with_name("dashboard.html")
NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9 _.\-]")
MAX_NAME_LENGTH: Final[int] = 24

ADMIN_TOKEN: Final[str] = os.environ.get("ARENA_ADMIN_TOKEN") or secrets.token_urlsafe(12)
ADMIN_TOKEN_WAS_GENERATED: Final[bool] = "ARENA_ADMIN_TOKEN" not in os.environ

arena = Arena()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    banner = [
        "",
        "  Akuna arena listening.",
        f"    match every {MATCH_INTERVAL}s on the clock, up to {MAX_PLAYERS} players, "
        f"{MIN_PLAYERS} minimum",
        f"    {len(load_test_cases())} test cases loaded from testcases.json",
    ]
    if ADMIN_TOKEN_WAS_GENERATED:
        banner.append(f"    admin token (generated, set ARENA_ADMIN_TOKEN to pin it): {ADMIN_TOKEN}")
    print("\n".join(banner) + "\n", flush=True)

    task = asyncio.create_task(arena.scheduler())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Akuna Arena", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# http
# --------------------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
async def dashboard() -> str:
    return DASHBOARD_PATH.read_text()


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "state": arena.state, "connections": len(arena.connections),
            "match_id": arena.match_id, "time": time.time()}


@app.get("/api/lobby")
async def lobby() -> dict[str, Any]:
    return arena.lobby_state()


@app.get("/api/testcases")
async def testcases() -> dict[str, Any]:
    cases = load_test_cases()
    return {
        "selected": arena.forced_case,
        "rotating": arena.forced_case is None,
        "max_points": MAX_POINTS,
        "cases": [cases[number].summary() for number in sorted(cases)],
    }


@app.get("/api/leaderboard")
async def leaderboard() -> dict[str, Any]:
    """Compatibility endpoint; the arena no longer keeps season standings."""
    return {"leaderboard": [], "max_points": MAX_POINTS}


@app.get("/api/matches")
async def matches(limit: int = 500) -> dict[str, Any]:
    """The latest complete testcase suites, newest first, without event logs."""
    rows = list(reversed(arena.matches))[:min(max(limit, 0), MATCH_HISTORY)]
    return {"matches": [
                {**{key: value for key, value in row.items() if key != "log"},
                 "log_lines": len(row.get("log", []))}
                for row in rows
            ],
            "total": len(arena.matches), "max_points": MAX_POINTS}


@app.get("/api/matches/{match_id}/log")
async def match_log(match_id: int) -> dict[str, Any]:
    """The saved public event log for one completed match."""
    for row in reversed(arena.matches):
        if row["match_id"] == match_id:
            return {"match_id": match_id, "lines": row.get("log", [])}
    raise HTTPException(status_code=404, detail=f"no match {match_id}")


@app.get("/api/last")
async def last_result() -> dict[str, Any]:
    return arena.last_result or {"results": [], "message": "no match has finished yet"}


@app.post("/api/testcase")
async def set_testcase(body: dict[str, Any], x_admin_token: str = Header(default="")) -> dict[str, Any]:
    """Choose the first case in every full-suite match, or restore numeric order."""
    if not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=403, detail="bad admin token")

    number = body.get("number")
    if number is None:
        arena.forced_case = None
    else:
        cases = load_test_cases()
        if number not in cases:
            raise HTTPException(status_code=400,
                                detail=f"no such test case {number}; have {sorted(cases)}")
        arena.forced_case = int(number)

    await arena.broadcast(arena.lobby_state())
    return {"selected": arena.forced_case, "rotating": arena.forced_case is None,
            "runs_all": True}


# --------------------------------------------------------------------------- #
# websocket
# --------------------------------------------------------------------------- #
def _unique_name(requested: str, connection_id: int) -> str:
    clean = NAME_PATTERN.sub("", str(requested or "")).strip()[:MAX_NAME_LENGTH]
    if not clean:
        clean = f"anon-{connection_id}"
    taken = {other.name for other in arena.connections.values()
             if other.connection_id != connection_id}
    if clean not in taken:
        return clean
    for suffix in range(2, 100):
        candidate = f"{clean}-{suffix}"
        if candidate not in taken:
            return candidate
    return f"{clean}-{connection_id}"


def _welcome(connection: Any) -> dict[str, Any]:
    payload = {
        "type": wire.MSG_WELCOME,
        "protocol": wire.PROTOCOL_VERSION,
        "connection_id": connection.connection_id,
        "name": connection.name,
        "interval": MATCH_INTERVAL,
        "capacity": MAX_PLAYERS,
        "max_points": MAX_POINTS,
        "server_time": time.time(),
    }
    return {**payload, "lines": display.welcome_lines(payload, connection.style)}


@app.websocket("/ws")
async def arena_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    connection = arena.register(websocket)
    try:
        # no greeting until `hello` arrives: it carries the name and the colour setting, and
        # a welcome rendered before them would come out in the wrong style under a
        # placeholder name
        await connection.send(arena.lobby_state())

        while True:
            message = await websocket.receive_json()
            await _handle(connection, message)
    except WebSocketDisconnect:
        pass
    except Exception:                                    # noqa: BLE001 - one socket, not the server
        pass
    finally:
        arena.unregister(connection)


async def _handle(connection: Any, message: dict[str, Any]) -> None:
    kind = message.get("type")
    connection.last_seen = time.time()

    if kind == wire.MSG_RESULT:
        # the answer to a call the engine is waiting on -- the hot path, so it goes first
        connection.resolve(message)
        return

    if kind == wire.MSG_HELLO:
        if connection.connection_id in arena.playing:
            await _notice(connection, "cannot rename while in a match")
            return
        connection.name = _unique_name(message.get("name", ""), connection.connection_id)
        connection.maker_label = str(message.get("maker", "unknown"))[:80]
        # the viewer's display settings, so every line they get is rendered the way they want
        connection.web = str(message.get("client", "terminal")) == "web"
        connection.colour = bool(message.get("colour", True))
        connection.quiet = bool(message.get("quiet", False))
        connection.always = bool(message.get("always", False))
        await connection.send(_welcome(connection))
        await arena.broadcast(arena.lobby_state())
        return

    if kind in (wire.MSG_JOIN, wire.MSG_LEAVE):
        if kind == wire.MSG_JOIN:
            # "always" rides along on the join rather than needing a message of its own
            connection.always = bool(message.get("always", connection.always))
            seated, message_text = arena.join(connection)
            if connection.always:
                message_text += " -- joining every match from now on"
        else:
            connection.always = False
            seated, message_text = arena.leave(connection)
        await _notice(connection, message_text, seated=seated)
        await arena.broadcast(arena.lobby_state())
        return

    if kind == wire.MSG_PONG:
        return

    await _notice(connection, f"ignored unknown message {kind!r}")


async def _notice(connection: Any, text: str, **extra: Any) -> None:
    """Notices are rendered here too -- the client only ever prints what it is given."""
    await connection.send({"type": wire.MSG_NOTICE, "message": text,
                           "lines": [connection.style.ink(display.CYAN, f"  {text}")], **extra})
