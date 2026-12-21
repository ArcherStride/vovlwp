"""Everything the members see, rendered here rather than on their machines.

The client is deliberately dumb: any message it receives that carries a `lines` field is
printed verbatim. All the formatting, the colour, the "(you)" highlighting and the
per-viewer verbosity live on this side, so a member's client never has to be updated when
the feed changes -- and there is only ever one copy of the layout to keep right.

Rendering is per viewer, because each one has their own name highlighted and their own
colour and verbosity preferences. That is a few hundred short f-strings per event across a
full lobby, which is nothing next to running the match itself.
"""
from typing import Any, Final

GREY: Final[str] = "90"
RED: Final[str] = "31"
GREEN: Final[str] = "32"
YELLOW: Final[str] = "33"
BLUE: Final[str] = "34"
PURPLE: Final[str] = "35"
CYAN: Final[str] = "36"
BOLD: Final[str] = "1"

# events a viewer on `quiet` does not want: the per-maker detail rather than the outcome
QUIET_SKIPS: Final[frozenset[str]] = frozenset({"book", "fok_result"})


class Style:
    """One viewer's formatting: their name, and whether they can render colour."""

    def __init__(self, me: str = "", colour: bool = True) -> None:
        self.me = me
        self.colour = colour

    def ink(self, colour: str, text: Any) -> str:
        return f"\033[{colour}m{text}\033[0m" if self.colour else str(text)

    def who(self, name: str, width: int = 0) -> str:
        """A maker's name, with the viewer's own highlighted.

        Padded before colouring -- pad afterwards and the escape codes count toward the
        width, which silently breaks every column in the tables below.
        """
        label = f"{name} (you)" if name == self.me else name
        return self.ink(CYAN, label.ljust(width)) if name == self.me else label.ljust(width)

    def rule(self, title: str = "") -> str:
        line = "-" * 78 if not title else f"--- {title} " + "-" * max(0, 74 - len(title))
        return self.ink(GREY, line)


def event_lines(event: dict[str, Any], style: Style, quiet: bool = False) -> list[str]:
    """One event from the public feed, as the lines this viewer should see."""
    kind = event["kind"]
    if quiet and kind in QUIET_SKIPS:
        return []
    ink, who = style.ink, style.who

    if kind == "session_open":
        case = event["test_case"]
        field = ", ".join(who(p["name"]) + (ink(GREY, " [bot]") if p["is_bot"] else "")
                          for p in event["players"])
        return ["", style.rule(f"MATCH {event['match_id']}  ::  "
                               f"T{case['number']:02d} {case['name']}"),
                f"  {case['description']}",
                f"  {ink(BOLD, '$%.2f' % case['capital'])} · {case['num_days']} days · "
                f"{case['option_count']} options · {case['rfq_per_day']} RFQ/day · "
                f"{case['fok_per_day']} FOK/day · {case['informed_probability']:.0%} informed"
                + ("  · REGIME SHIFT" if case.get("regime_shift") else ""),
                f"  field ({len(event['players'])}): {field}",
                "  spot: " + "  ".join(f"{u['name']}={u['value']}" for u in event["underlyings"]),
                style.rule()]

    if kind == "day_start":
        spot = "  ".join(f"{name}={value}" for name, value in event["underlyings"].items())
        return [style.rule(f"DAY {event['day']}/{event['num_days']}   {spot}")]

    if kind == "rfq":
        return [f"  {ink(BLUE, 'RFQ')}   quote {ink(BOLD, r['text'])}"
                + ink(GREY, f"  (for counterparty {r['counterparty_id']})")
                for r in event["requests"]]

    if kind == "book":
        return [ink(GREY, f"        book for option {event['option_id']}:")] + [
            f"          {who(r['name'], 26)} " + (
                f"{r['bid']:.2f} x{r['bid_quantity']:<4d}/ {r['offer']:.2f} "
                f"x{r['offer_quantity']:<4d}" + ink(GREY, f" ({r['offer'] - r['bid']:.2f} wide)")
                if r["status"] == "quoted" else ink(YELLOW, r["status"].upper()))
            for r in event["quotes"]]

    if kind == "order":
        side = event["side"].upper()
        return [f"  {ink(PURPLE, 'ORDER')} counterparty {event['counterparty_id']} "
                f"{ink(GREEN if side == 'BUY' else RED, side)}S "
                f"{ink(BOLD, event['quantity'])} of {event['text']}"
                + ink(GREY, f"  [{event['source']}]")]

    if kind == "fills":
        return [f"  {ink(GREEN, 'FILL')}  {who(f['name'])} "
                f"{ink(GREEN if f['side'] == 'bought' else RED, f['side'])} "
                f"{f['quantity']} @ {f['price']:.2f} on {f['text']}"
                + ink(GREY, f"  [{f['source']} vs {f['counterparty_id']}]")
                + (ink(GREY, f"  cash={f['cash']:.2f}") if f["name"] == style.me else "")
                for f in event["fills"]]

    if kind == "unfilled":
        return [f"  {ink(YELLOW, 'UNFILLED')} {event['remaining']} of {event['quantity']} "
                f"on option {event['option_id']} -- {event['reason']}"]

    if kind == "fok_sent":
        return [f"  {ink(PURPLE, 'FOK')}   counterparty {o['counterparty_id']} wants to "
                f"{ink(GREEN if str(o['side']).upper() == 'BUY' else RED, str(o['side']).upper())} "
                f"{o['quantity']} of {o['text']} @ " + ink(BOLD, "%.2f" % o["price"])
                for o in event["orders"]]

    if kind == "fok_result":
        taken = {row["name"]: row["quantity"] for row in event["allocation"]}

        def answer(row: dict[str, Any]) -> str:
            if row["response"] != "accepted":
                return ink(GREY, "ignored") if row["response"] == "rejected" \
                    else ink(YELLOW, row["response"].upper())
            size = taken.get(row["name"], 0)
            return ink(GREEN, f"ACCEPTED -> filled {size}") if size \
                else ink(YELLOW, "ACCEPTED -> allocated 0")

        return [ink(GREY, f"        responses to {str(event['side']).upper()} "
                          f"{event['quantity']} of {event['text']} @ {event['price']:.2f}:")] + [
            f"          {who(r['name'], 26)} {answer(r)}" for r in event["responses"]]

    if kind == "expiry":
        return [f"  {ink(BLUE, 'EXPIRY')} {event['text']} settled at {event['observable']} -- "
                + (ink(GREEN, "PAYS 1.00") if event["payoff"] >= 1.0
                   else ink(RED, "PAYS 0.00"))] + [
            f"          {who(c['name'], 26)} long {c['long']} short {c['short']} "
            f"-> +${c['credit']:.2f}" + ink(GREY, f"  cash={c['cash']:.2f}")
            for c in event["credits"]]

    if kind == "day_end":
        return [ink(GREY, f"  standings after day {event['day']}:")] + [
            f"    {index:>2d}. {who(r['name'], 26)} PL "
            + ink(GREEN if r["mark"] > 0 else (RED if r["mark"] < 0 else GREY),
                  "%+7.2f" % r["mark"])
            + f"  cash {r['cash']:>7.2f}  pos +{r['open_longs']}/-{r['open_shorts']}  "
              f"{r['num_trades']} trades"
            + ("" if r["status"] == "OK" else ink(RED, f"  {r['status']}"))
            for index, r in enumerate(event["standings"], start=1)]

    if kind == "fault":
        return [f"  {ink(YELLOW, 'FAULT')} {who(event['name'])} {event['stage']}: "
                f"{event['reason']}" + ink(GREY, f"  ({event['faults']} so far)")]

    if kind == "bankrupt":
        return [ink(RED, f"  BANKRUPT  {event['name']} ended day {event['day']} at "
                         f"${event['cash']:.2f} and is out.")]

    if kind == "disqualified":
        return [ink(RED, f"  DISQUALIFIED  {event['name']}: {event['reason']}")]

    return []


def result_lines(payload: dict[str, Any], style: Style) -> list[str]:
    ink, who = style.ink, style.who
    case = payload["test_case"]
    lines = ["", style.rule(f"RESULT  match {payload['match_id']}  ::  "
                            f"T{case['number']:02d} {case['name']}"),
             f"  {'#':>3s}  {'maker':<24s} {'PL':>9s} {'cash':>9s} "
             f"{'trades':>7s} {'vol':>6s}  {'points':>7s}"]
    lines += [f"  {r['rank']:>3d}  {who(r['name'], 24)} "
              + ink(GREEN if r["pl"] > 0 else (RED if r["pl"] < 0 else GREY), "%+9.2f" % r["pl"])
              + f" {r['cash']:>9.2f} {r['num_trades']:>7d} {r['volume']:>6d}  "
              + (ink(RED, f"{r['points']:.2f} {r['status']}") if r["status"] != "OK" else
                 ink(GREEN, f"{r['points']:.2f}") if r["rank"] == 1 else f"{r['points']:.2f}")
              for r in payload["results"]]
    lines.append(ink(GREY, f"  field of {payload['field_size']} -- first takes "
                           f"{payload['max_points']:.0f} points, last takes 0, "
                           f"bankrupt takes 0"))

    return lines + [style.rule(), ""]


def suite_result_lines(match_id: int, results: list[dict[str, Any]], style: Style) -> list[str]:
    """Scoreboard for the complete testcase suite that just finished."""
    # the reference bots are ranked and scored like anyone else, so they stand in the
    # totals too -- a member beating them wants to see by how much
    totals: dict[str, dict[str, Any]] = {}
    for result in results:
        for row in result["results"]:
            entry = totals.setdefault(row["name"], {"points": 0.0, "wins": 0,
                                                    "is_bot": row["is_bot"]})
            entry["points"] = round(entry["points"] + row["points"], 3)
            entry["wins"] += int(row["rank"] == 1 and row["status"] == "OK")

    rows = sorted(({"name": name, **total} for name, total in totals.items()),
                  key=lambda row: (-row["points"], -row["wins"], row["name"]))
    lines = ["", style.rule("MATCH {}  ::  TOTAL POINTS".format(match_id)),
             "  {:>3}  {:<24} {:>14} {:>6}".format("#", "maker", "total points", "wins")]
    lines += ["  {:>3}  {} {:>14.3f} {}".format(
        index, style.who(row["name"] + (" [bot]" if row["is_bot"] else ""), 24), row["points"],
        style.ink(GREEN, "{:>6d}".format(row["wins"])) if row["wins"]
        else "{:>6d}".format(row["wins"]))
        for index, row in enumerate(rows, start=1)]
    lines.append(style.ink(GREY, "  {} test cases · 1 point for each win".format(len(results))))
    return lines + [style.rule(), ""]


def prompt_lines(lobby: dict[str, Any], style: Style) -> list[str]:
    """The join prompt, sent once per cycle to whoever has not taken a seat."""
    case = lobby.get("test_case") or {}
    return ["", style.ink(BOLD, f"  Next match: {lobby.get('test_case_count', 0)} cases "
                                f"(starting T{case.get('number', 0):02d} "
                                f"{case.get('name', '?')})  "
                                f"(starts in {lobby['starts_in']:.0f}s, "
                                f"{len(lobby['joined'])}/{lobby['capacity']} in)"),
            style.ink(GREY, f"  {case.get('description', '')}"),
            style.ink(YELLOW, "  Join this match?  [Y/n/a] ")
            + style.ink(GREY, "(y = join, n = spectate, a = always join, q = quit)")]


def welcome_lines(welcome: dict[str, Any], style: Style) -> list[str]:
    return [style.ink(GREY, f"  connected as {style.ink(BOLD, welcome['name'])} -- match every "
                            f"{welcome['interval']}s, up to {welcome['capacity']} players, "
                            f"{welcome['max_points']:.0f} points per test-case win")]
