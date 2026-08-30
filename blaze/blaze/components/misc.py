"""Small components: clubs (0x000B) and the connection echo (0x0801)."""

from __future__ import annotations

from ..hub import BlazeConnection, handles
from ..packet import Component, MessageType, Packet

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
