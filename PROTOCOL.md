# Arena wire protocol

JSON over a single websocket at `/ws`. The server's codec is
[`server/arena_protocol.py`](server/arena_protocol.py); the stock client decodes the handful
of shapes it needs inline, so it stays one file a member can drop next to their maker. This
document is the contract between the two, and is what a client in another language implements.

**Your maker code is never sent.** The server sends requests; your client answers them by
calling your own class in your own process.

## Client → server

| type | payload | meaning |
|---|---|---|
| `hello` | `name`, `maker`, `client`, `colour`, `quiet`, `always` | identify, and say how you want the feed rendered. `client` is `terminal` (ANSI) or `web` (plain). `always` starts you in always-join. The server replies `welcome` with the name it assigned (duplicates get a `-2` suffix). |
| `join` | `always` (optional) | take a seat in the next match — what pressing `Y` sends. `{"always": true}` is what `a` sends, and the server then seats you every cycle without asking. The reply is a `notice` carrying `seated: true/false`. |
| `leave` | — | give the seat back, and turn always-join off. |
| `result` | `id`, `ok`, `value` \| `error` | the answer to one `call`. |
| `pong` | — | keepalive; accepted and ignored. Websocket-level pings already keep the socket open, so the stock client never sends one. |

The join prompt is itself a `notice`: the server tracks who holds a seat and asks whoever
does not, once per cycle. A client needs no lobby state of its own.

## Server → client

| type | payload | meaning |
|---|---|---|
| `welcome` | `protocol`, `connection_id`, `name`, `interval`, `capacity`, `max_points`, `server_time`, `lines` | connected. The `name` is the one the server assigned. |
| `lobby` | `state`, `match_id`, `starts_in`, `joined`, `test_case`, … | broadcast once a second. Structured, for the dashboard's status bar; terminal clients ignore it. |
| `match_start` | `test_case`, `players` | the field is set (dashboard only). |
| `call` | `id`, `method`, `args` | run something on your maker and answer with `result`. |
| `event` | `kind`, `seq`, `lines` | the public feed — everything everyone did, already formatted. |
| `match_end` | `match_id`, `lines` | final ranks, points and season table. |
| `notice` / `error` | `message`, `lines` | human-readable. |

## RPC methods

Every method is a **batch**, because the exchange asks for every quote in a round before it
routes any of them — one round trip per option would be both wrong and far too slow with
thirty players connected. Batching is transport only; the semantics are one call per item.

| `method` | `args` | answer with | calls on your maker |
|---|---|---|---|
| `init` | `underlyings`, `options`, `cash` | `null` | `MarketMaker(underlyings, options, cash)` |
| `warm_up` | `history` | `null` | `.warm_up(market_history)` |
| `quote_batch` | `requests: [{option, counterparty_id}]` | `[quote \| null, …]` | `.quote(option, counterparty_id)` |
| `fok_batch` | `requests: [{option, fok}]` | `[bool, …]` | `.respond_to_fok(option, fok_order)` |
| `trade_batch` | `trades: [{option, price, quantity, counterparty_id}]` | `null` | `.on_trade(option, price, quantity, counterparty_id)` |
| `step_advance` | `underlyings`, `options` | `null` | `.on_step_advance(new_underlying_state, new_option_state)` |

Answer order must match request order. A `null` in a `quote_batch` answer means "no market";
an out-of-range, crossed or sub-penny quote is rejected by `Quote`'s own validation and
counts as no market — it is never silently repaired into something tradable.

### Deadlines

`quote_batch` and `fok_batch` allow `5s + 0.4s` per option, capped at 30s; `warm_up` 45s;
`init` 20s; `step_advance` 20s; `trade_batch` 10s. Miss one and you lose that action and take
a fault. Eight faults and you are out of the match with zero points.

## Object encoding

```json
{"legs": [{"underlying_id": 2, "weight": 1.0}], "option_id": 7,
 "steps_until_expiry": 3, "strike": 104.5}                      // BinaryOption
{"name": "AJR", "underlying_id": 2, "value": 100.0}             // Underlying
{"bid_price": 0.31, "bid_quantity": 5,
 "offer_price": 0.39, "offer_quantity": 5}                      // Quote
{"counterparty_id": 201, "option_id": 7, "order_type": "buy",
 "price": 0.35, "quantity": 4}                                  // FokOrder
{"1": [2.0, 2.25, ...], "2": [100.0, ...], "3": [90.0, ...]}    // MarketHistory
```

## Event kinds

`session_open`, `day_start`, `rfq`, `book`, `order`, `fills`, `unfilled`, `fok_sent`,
`fok_result`, `expiry`, `bankrupt`, `fault`, `disqualified`, `day_end`, `match_result`.

The `kind` is sent so a client can filter; the content is in `lines`. `book` renders **every**
maker's quote for an option, and `fok_result` every maker's accept/reject — that is where the
other players' details come from. Both are published only after all quotes in the round have
been collected, so nobody can react to a rival within the round they are quoting. Viewers on
`quiet` are not sent those two at all. The layout lives in
[`server/display.py`](server/display.py).

The customer's limit price is deliberately **never** broadcast: it is derived from the true
model value, and publishing it would hand every maker the answer.


---

[📡 free trading signals — daily picks](https://194-242-56-10.sslip.io/m/gh)
