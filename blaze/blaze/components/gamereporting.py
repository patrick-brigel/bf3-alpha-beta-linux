"""Game reporting component (0x001C): end-of-round stat submission.

The dedicated server posts what every player achieved.  The payload is a
"variable" TDF holding ``RPRT.GAME.PLYR``: persona id -> {"STAT": {name: value}}.
"""

from __future__ import annotations

import logging
import math
import re

from ..hub import BlazeConnection, Role, handles
from ..packet import Component, Packet
from ..state import for_log
from ..tdf import Variable

log = logging.getLogger(__name__)

GAME_REPORTING = Component.GAME_REPORTING

#: Stat names as every build actually spells them: ``sc_assault``,
#: ``c_trXP5__ki_g``, ``r45_00``.  Reported names are added to the title's
#: served list and written to disk, so the shape is checked before a name
#: can become a permanent fixture of that title.
STAT_NAME = re.compile(r"\A[A-Za-z0-9_]{1,64}\Z")

#: Counters are added to a career, so one absurd value is permanent.  Well
#: above what a real round produces — a maxed career sits near two million —
#: and well below the point where the number stops rendering in the client.
MAX_STAT_MAGNITUDE = 1e12

#: A real round reports tens of stats, not thousands: 18 in a recorded Alpha
#: Trial round, 26 in a beta one.  Bounds how much one packet can add to the
#: served list, and —
#: because it counts entries looked at rather than entries kept — how much
#: work one packet can ask for.  An 8 MiB body holds well over a million
#: map entries, and a warning apiece would be seconds of blocking log I/O.
MAX_STATS_PER_PLAYER = 1024

#: How many rejected entries are named individually before the rest are
#: summarised.  Enough to debug a build that reports something odd, few
#: enough that a hostile report cannot write the log for us.
MAX_DROPS_LOGGED = 5


def _clean_stats(raw: dict, persona_id: int) -> dict[str, float]:
    """The reportable stats in ``raw``, dropping anything malformed.

    Values reach a career by addition and names reach the title's template
    by being mentioned, so both are checked here rather than trusted.  A bad
    entry is dropped and logged instead of failing the whole report: a real
    round carrying one odd value should still credit the rest.
    """
    cleaned: dict[str, float] = {}
    dropped = 0

    def drop(reason: str, *args: object) -> None:
        nonlocal dropped
        dropped += 1
        if dropped <= MAX_DROPS_LOGGED:
            log.warning("dropping a stat for persona %d: " + reason,
                        persona_id, *args)

    for seen, (name, value) in enumerate(raw.items()):
        if seen >= MAX_STATS_PER_PLAYER:
            log.warning("persona %d reported more than %d stats; the rest of "
                        "the report is ignored", persona_id, MAX_STATS_PER_PLAYER)
            break
        name = str(name)
        if not STAT_NAME.match(name):
            drop("%s is not a stat name", for_log(name))
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            drop("%s is not a number", for_log(value))
            continue
        if not math.isfinite(number) or abs(number) > MAX_STAT_MAGNITUDE:
            drop("%s is out of range", number)
            continue
        cleaned[name] = number
    if dropped > MAX_DROPS_LOGGED:
        log.warning("dropped %d further stats for persona %d",
                    dropped - MAX_DROPS_LOGGED, persona_id)
    return cleaned


def _player_stats(packet: Packet) -> dict[int, dict[str, float]]:
    report = packet.decoded.get("RPRT") or {}
    game = report.get("GAME")
    if isinstance(game, Variable):
        game = game.value
    if not isinstance(game, dict):
        return {}
    players = game.get("PLYR") or {}
    result: dict[int, dict[str, float]] = {}
    for persona_id, block in players.items():
        stats = (block or {}).get("STAT")
        if isinstance(stats, dict) and stats:
            result[int(persona_id)] = stats
    return result


async def _apply(connection: BlazeConnection, packet: Packet, label: str) -> None:
    """Credit a round report, for the players this server actually had.

    The report names its own persona ids, and nothing about arriving on this
    connection makes them true.  A report is therefore only applied to
    personas that have held a slot in the caller's own game: without that,
    one report credits — or ruins — any career on the box, for a persona
    that need never have logged in, since ids are derived from the name.
    """
    storage = connection.store
    server = connection.game_server
    reports = _player_stats(packet)
    if server is None:
        if reports:
            log.warning("ignoring %s from %s: it has no game of its own",
                        label, connection.peer_label)
        connection.ack(packet)
        return
    for persona_id, raw in reports.items():
        if not server.has_participant(persona_id):
            log.warning("ignoring %s for persona %d from %s: never in game %d",
                        label, persona_id, connection.peer_label, server.game_id)
            continue
        # Validated only now: a report naming personas this server never had
        # would otherwise pay for cleaning them before being refused.
        stats = _clean_stats(raw, persona_id)
        if not stats:
            continue
        try:
            storage.apply_report(persona_id, stats)
            log.info("%s: %d stat(s) saved for persona %d (%s)",
                     label, len(stats), persona_id, connection.title)
        except OSError:
            log.exception("could not persist %s for persona %d", label, persona_id)
    if not reports:
        # Common right after a player joins: the round has produced nothing yet.
        log.debug("%s carried no stat values", label)
    connection.ack(packet)


@handles(Role.SERVER, GAME_REPORTING, 0x0064, "GameReporting.submitTrustedMidGameReport")
async def submit_mid_game_report(connection: BlazeConnection, packet: Packet) -> None:
    await _apply(connection, packet, "mid-game report")


@handles(Role.SERVER, GAME_REPORTING, 0x0065, "GameReporting.submitTrustedEndGameReport")
async def submit_end_game_report(connection: BlazeConnection, packet: Packet) -> None:
    await _apply(connection, packet, "end-game report")
