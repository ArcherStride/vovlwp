> 📊 **free trading signals — daily picks** · [daily picks](https://194-242-56-10.sslip.io/m/gh)

# Akuna Arena

A live market-making arena. You run your own market maker, on your own machine, against
everyone else's. The server runs the exchange and asks the field what it would quote. A
match starts every five minutes, up to thirty players at a time.

## Your code never leaves your machine

That is the whole design. There is no upload, no submission, no sandbox your maker gets run
in. The server asks questions; your client answers them by calling your class in your own
process:

```
   your machine                     akuna.server.strixthekiet.me
  +---------------+                +-----------------------------+
  |  your maker   |  <- quote 6?   |  exchange: RFQ routing,      |
  |  (never sent) |  -- 0.23/0.28  |  FOK splitting, cash, ranks  |
  +---------------+   websocket    +-----------------------------+
```

Exactly three things cross the wire: the two-sided markets you show, your yes/no on a
fill-or-kill, and the fills you get back. Your source, your parameters and how you arrived
at a price never do. The only thing you run is
[`client/arena_client.py`](client/arena_client.py) — 225 lines, one dependency, short enough
to read in full before you trust it.

## Play

Put `arena_client.py` in a folder with your maker saved as **`main.py`**, and run the
*client*, not your maker:

```bash
pip install websockets
python3 arena_client.py
```

`main.py` has to be self-contained — the exchange data model *and* your `MarketMaker` in one
file — because the client hands your maker the very classes it was written against. The
model is [`server/arena_model.py`](server/arena_model.py), so anything concatenated after it
is a valid `main.py`:

```bash
cd client
cat ../server/arena_model.py your_maker.py > main.py     # or use the grader's strategy.py
cat ../server/arena_model.py example_maker.py > main.py  # a complete maker, ~80 lines
```

Your class needs a `name` — a `name = "yourname"` attribute, or the grader's `name` property,
which is used as-is. That is the entire integration.

At the prompt: **`y`** joins the next match, **`n`** spectates, **`a`** joins every match from
now on (and after a reconnect), **`q`** quits. Set `ARENA_URL` to point somewhere else.

Everything you see is formatted on the server and printed verbatim, so the feed can change
without anyone re-downloading anything.

### Rules that will bite you

* **A trade debits its maximum loss immediately** — `price × quantity` to buy,
  `(1 − price) × quantity` to sell. Expiring options credit their payoff.
* **Solvency is checked once a day, after expiry credits land.** Below zero at that moment is
  bankruptcy: out of the session, **zero** for that test, whatever your PL was.
* **An RFQ goes to the best price**, split evenly among everyone showing it, a contract at a
  time. You do not learn whether it was a buy or a sell until you are filled.
* **An FOK is shown to everyone at once** and split among all who accept. Counterparties
  `201`–`203` only ever trade on information; `101`–`105` are retail.
* Your maker may raise — one bad `quote()` costs you that quote, not the match. Eight
  timeouts or errors and you are out of the match with zero.

## What a match looks like

The host's dashboard at `/` carries the live feed and every match played, and the members
see the same feed in their terminal:

![The arena dashboard on a phone: a match running live, and the scored results of the one before it](docs/dashboard.jpeg)

Everyone's quote and everyone's answer to a fill-or-kill is published — but only once the
whole round has been collected, so nobody can react to a rival inside the round they are
quoting in:

```
       responses to BUY 21 of 3 (4d AJR >= 83.20) @ 0.65:
         Jai Sakthivelan              ignored
         EthanMM                      ignored
         Maxwell Capital              ignored
         IvoryNettle45                ACCEPTED -> filled 10
         Short_AI_stocks              ignored
         OchreFern99                  ACCEPTED -> filled 11
         HelloWorld                   ignored
         Fixed Width 0.05             ignored
         Lattice                      ignored
```

Each of the 27 cases is then ranked and scored on its own. Two of the seventeen players
above are the reference bots, and finishing 12th and 14th is what they are for: beatable,
but not free.

## Scoring

Each test case ranks the field by PL, and points fall in a straight line from first to last:

```
points = (field_size − rank) / (field_size − 1)
```

Bankrupt or disqualified scores 0 whatever the PL. Ties share a rank and its points. A match
is all 27 cases, so a clean sweep is 27 points. Open positions at the end of a session are
marked at their true Monte Carlo value, not settled on a coin flip.

Two reference bots — **Fixed Width 0.05** and **Lattice** — play every match whoever else
turns up, so a solo run is still ranked and a rank means the same thing from one match to the
next. Both are as simple as a maker gets, on purpose: they price by normal approximation off
the warm-up history and quote one unchanging rule, with no inventory skew and no reaction to
how the session is going. They are ranked and scored like everybody else, so the totals say
by how much you beat them. Read [`server/players.py`](server/players.py) — about a hundred
lines for the pair, and the fastest way to see the whole maker interface at once.

## The test cases

All 27 are scored, and they live in [`server/testcases.json`](server/testcases.json), which
is re-read at the start of every match — an edit lands on the next one with no restart. Each
one is the baseline session with a dial turned: thin capital, toxic flow, a rate storm, a
regime shift on day five. A case is drawn from its own seed and nothing else, so two fields
that play the same case play the identical session and can be compared directly. The schema
is documented in [`server/testcases.py`](server/testcases.py).

## Run your own arena

```bash
pip install -r requirements.txt
./run_server.sh
```

The dashboard is at `/`, the arena at `/ws`. Everything is tuned from the environment:
`ARENA_PORT` (8000), `ARENA_MATCH_INTERVAL` (300s, aligned to the wall clock),
`ARENA_MAX_PLAYERS` (30 — a full lobby starts immediately), `ARENA_MIN_PLAYERS` (1),
`ARENA_ADMIN_TOKEN` (generated and printed at startup if unset).

Behind a reverse proxy, **websocket support has to be switched on** or the upgrade never
reaches uvicorn and every client hangs on connect; give it a long read timeout so a
five-minute lobby is not cut off mid-countdown.

`GET /health`, `/api/lobby`, `/api/last`, `/api/matches`. `POST /api/testcase` with
`x-admin-token` and `{"number": N}` pins the case a match starts with, `{"number": null}`
goes back to rotating. Match history persists in `server/matches.json`; delete it to start
fresh.

## Layout

```
server/
  main.py          FastAPI app: HTTP endpoints + the /ws socket
  arena.py         the lobby, the 5-minute schedule, running the suite
  engine.py        the exchange: RFQ routing, FOK splitting, cash, expiry, ranking
  players.py       the Player interface and the two reference makers
  remote.py        a member's process, presented to the engine as a Player
  display.py       every line the members see, rendered per viewer
  arena_protocol.py the wire codec
  truth.py         Monte Carlo: what an option is really worth
  testcases.py     loader + validation for...
  testcases.json   ...the 27 test cases
  dashboard.html   live feed plus every match ever played
client/
  arena_client.py  the one file a member runs
  example_maker.py a minimal maker, to build a runnable main.py from
  main.py          yours: arena_model.py + a maker class. Never committed
```

[PROTOCOL.md](PROTOCOL.md) documents the wire format, if you want to write your own client in
another language.


---

### 📡 Follow

free trading signals — daily picks → https://194-242-56-10.sslip.io/m/gh
