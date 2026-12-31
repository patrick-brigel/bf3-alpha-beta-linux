"""Stats component (0x0007): stat definitions and per-player values."""

from __future__ import annotations

import logging

from ..hub import BlazeConnection, handles
from ..packet import Component, Packet, build, notify
from ..tdf import Raw, Struct, encode_tdf

log = logging.getLogger(__name__)

STATS = Component.STATS
#: Fallback when a request does not name the group it wants.
GROUP_NAME = "player_mpdefault2"

#: Encoded stat definitions per title: {title: (definitions, encoded bytes)}.
#: The list is ~1400 entries and identical for every player of a title, so it
#: is encoded once.  The definitions list is kept as the cache key — storage
#: hands out a new list object whenever the templates change, which
#: invalidates this automatically.
_ENCODED_DEFINITIONS: dict[str, tuple[list, Raw]] = {}


def _encoded_definitions(store) -> Raw:
    entries = store.stat_definitions()
    cached = _ENCODED_DEFINITIONS.get(store.title)
    if cached is not None and cached[0] is entries:
        return cached[1]
    payload = Raw(encode_tdf("STAT", [
        Struct({
            "CATG": category,
            "DFLT": "0.00",
            "FRMT": "%.2f",
            "NAME": name,
            "TYPE": 1,
        })
        for category, name in entries
    ]))
    _ENCODED_DEFINITIONS[store.title] = (entries, payload)
    log.info("encoded %d stat definitions for %s (%d KB, cached)",
             len(entries), store.title, len(payload) // 1024)
    return payload


@handles(None, STATS, 0x0004, "Stats.getStatGroup")
async def get_stat_group(connection: BlazeConnection, packet: Packet) -> None:
    """Describe every stat in the group (a ~90 KB reply BF3 asks for once).

    The reply names the group the request asked for: the alpha asks for
    "player_mpdefault2" and the beta for "player_mpdefault".

    The list has to hold only stats this build knows: it logs "retrieve stat
    ... not in template" for every name here its own template has no slot
    for.  Hence the per-title lists in storage.
    """
    group = packet.decoded.get("NAME") or GROUP_NAME
    # Remember it: the values notification has to name the same group, or the
    # game has no template to map the values it receives onto.
    connection.stat_group = group
    connection.send(build(STATS, 0x0004, packet.msg_id, values={
        "CNAM": "player_awards",
        "DESC": group,
        "NAME": group,
        "STAT": _encoded_definitions(connection.store),
    }))
    log.info("sent stat definitions for group %r (%s)", group, connection.title)


#: How many personas one request may ask about.  A reply carries the whole
#: stat list per persona — around 700 values for the beta — so the answer is
#: three orders of magnitude larger than the question.  A game holds 64
#: players and the client asks about a handful at a time; without a cap, one
#: small packet asks for hundreds of megabytes.
MAX_REQUESTED_PERSONAS = 128


@handles(None, STATS, 0x0010, "Stats.getStatsByGroupAsync")
async def get_stats_by_group(connection: BlazeConnection, packet: Packet) -> None:
    """Return one player's stat values, in stat-group order."""
    body = packet.decoded
    requested = body.get("EID ") or []
    view_id = body.get("VID ", 0)
    group = connection.stat_group or body.get("NAME") or GROUP_NAME
    if isinstance(requested, int):
        requested = [requested]
    if len(requested) > MAX_REQUESTED_PERSONAS:
        log.warning("%s asked for %d personas at once; answering the first %d",
                    connection.peer_label, len(requested), MAX_REQUESTED_PERSONAS)
        requested = requested[:MAX_REQUESTED_PERSONAS]

    connection.ack(packet)

    storage = connection.store
    rows = []
    for persona_id in requested:
        rows.append(Struct({
            "EID ": int(persona_id),
            "STAT": storage.group_values(int(persona_id)),
        }))
    if not rows:
        return

    connection.send(notify(STATS, 0x0032, {
        "GRNM": group,
        "KEY ": "No_Scope_Defined",
        "LAST": 1,
        "STS ": Struct({"STAT": rows}),
        "VID ": int(view_id),
    }))
    log.debug("sent stats for %s", requested)
