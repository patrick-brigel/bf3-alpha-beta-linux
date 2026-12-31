"""Small components: clubs, the connection echo, and discovery."""

from __future__ import annotations

from collections import Counter

from ..discover import STATUS
from ..hub import BlazeConnection, handles
from ..packet import Component, MessageType, Packet, build

CLUBS = Component.CLUBS
MISC = Component.MISC


@handles(None, CLUBS, 0x0A8C, "Clubs.getClubMembershipForUsers")
async def get_club_membership(connection: BlazeConnection, packet: Packet) -> None:
    """BF3 asks about platoons; an empty membership list is a valid answer."""
    connection.ack(packet)


@handles(None, MISC, 0x0032, "Misc.echo")
async def echo(connection: BlazeConnection, packet: Packet) -> None:
    """Keep-alive echo.  Answered with the error message type, as BF3 expects."""
    connection.send(Packet(component=MISC, command=0x0032,
                           msg_id=packet.msg_id, msg_type=MessageType.ERROR))


@handles(None, Component.DISCOVERY, STATUS, "Discovery.status")
async def status(connection: BlazeConnection, packet: Packet) -> None:
    """What another machine wants to know before joining; see blaze.discover."""
    registry = connection.context.registry
    values: dict = {}
    if games := Counter(server.title for server in registry.open_games()):
        values["GAME"] = dict(games)
    values["PLRS"] = registry.player_count()
    connection.send(build(Component.DISCOVERY, STATUS, packet.msg_id, values=values))
