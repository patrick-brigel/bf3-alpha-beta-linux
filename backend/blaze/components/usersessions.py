"""User sessions component (0x7802): network info and session resumption."""

from __future__ import annotations

import logging

from ..hub import BlazeConnection, Role, handles
from ..packet import Component, Packet, notify
from ..state import LOCALE_EN_US, Address
from ..tdf import Struct, Union, Variable

log = logging.getLogger(__name__)

USER_SESSIONS = Component.USER_SESSIONS


def notify_user_added(connection: BlazeConnection, persona_id: int,
                      user_id: int, name: str, *,
                      with_session_data: bool = True) -> None:
    """UserSessions.notifyUserAdded — tells the peer about a persona."""
    values: dict = {}
    if with_session_data:
        # The empty session block has to be here: the game reads it before
        # it will consider the persona usable.
        values["DATA"] = Struct({
            "ADDR": Union(0x7F),
            "BPS ": "",
            "CTY ": "",
            "CVAR": Variable(),
            "HWFG": 0,
            "QDAT": Struct({"DBPS": 0, "NATT": 0, "UBPS": 0}),
            "UATT": 0,
        })
    values["USER"] = Struct({"AID ": user_id, "ALOC": LOCALE_EN_US,
                             "ID  ": persona_id, "NAME": name})
    connection.send(notify(USER_SESSIONS, 0x0002, values))


def notify_user_updated(connection: BlazeConnection, persona_id: int,
                        flags: int = 3) -> None:
    connection.send(notify(USER_SESSIONS, 0x0005,
                           {"FLGS": flags, "ID  ": persona_id}))


@handles(None, USER_SESSIONS, 0x0014, "UserSessions.updateNetworkInfo")
async def update_network_info(connection: BlazeConnection, packet: Packet) -> None:
    address = Address.from_union(packet.decoded.get("ADDR"), connection.peer_ip)

    owner = connection.player
    if connection.role is Role.SERVER and connection.game_server is not None:
        connection.game_server.address = address
    if owner is not None:
        owner.address = address

    connection.ack(packet)

    persona_id = owner.persona_id if owner else 0
    connection.send(notify(USER_SESSIONS, 0x0001, {
        "DATA": Struct({"ADDR": address.to_union()}),
        "USID": persona_id,
    }))


@handles(None, USER_SESSIONS, 0x0023, "UserSessions.resumeSession")
async def resume_session(connection: BlazeConnection, packet: Packet) -> None:
    key = packet.decoded.get("SKEY", "")
    player = connection.context.registry.player_by_session(key)
    if player is None:
        log.info("rejecting session resume from %s (unknown key)", connection.peer_ip)
        connection.fail(packet, 0x000B)
        connection.close()
        return
    if player.connection is not None:
        # The connection it left behind must not take the player with it.
        player.connection.player = None
        player.connection.close()
    player.connection = connection
    connection.player = player
    log.info("resumed session for %r", player.name)
    connection.ack(packet)
