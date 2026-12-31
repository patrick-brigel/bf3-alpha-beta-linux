"""Blaze packet framing.

Wire layout of one packet:

    u16 size_low       payload size, low 16 bits
    u16 component
    u16 command
    u16 error
    u16 msg_type       0x1000 request, 0x1000|... see MessageType
    u16 msg_id
    [u32 size_high]    present only when the size does not fit in 16 bits
    payload

One :class:`Packet` covers every case, and :func:`Packet.encode` always
returns the complete frame.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from .tdf import Struct, decode_tdf_stream, encode_pairs

HEADER_SIZE = 12

#: Set in the message-type field when a 2-byte size extension follows the
#: header, carrying the high 16 bits of the payload length.  The dedicated
#: server's SDK sets it on every packet it sends; the client only when a
#: payload exceeds 64 KiB (the stats reply does, at ~92 KiB).
EXTENDED_SIZE_FLAG = 0x0010


class MessageType(IntEnum):
    REQUEST = 0x1000
    RESPONSE = 0x1000
    NOTIFICATION = 0x2000
    ERROR = 0x3000


class Component(IntEnum):
    AUTHENTICATION = 0x0001
    GAME_MANAGER = 0x0004
    REDIRECTOR = 0x0005
    STATS = 0x0007
    UTIL = 0x0009
    CLUBS = 0x000B
    GAME_REPORTING = 0x001C
    MISC = 0x0801
    DISCOVERY = 0x0BF3  # ours, not EA's; see blaze.discover
    USER_SESSIONS = 0x7802


@dataclass(slots=True)
class Packet:
    component: int
    command: int
    msg_id: int = 0
    msg_type: int = MessageType.RESPONSE
    error: int = 0
    body: bytes = b""

    # -- construction ------------------------------------------------------

    @classmethod
    def response(cls, request: Packet, body: bytes = b"") -> Packet:
        """A reply to ``request`` on the same component/command/id."""
        return cls(
            component=request.component,
            command=request.command,
            msg_id=request.msg_id,
            msg_type=MessageType.RESPONSE,
            body=body,
        )

    @classmethod
    def notification(cls, component: int, command: int, body: bytes = b"") -> Packet:
        return cls(
            component=component,
            command=command,
            msg_id=0,
            msg_type=MessageType.NOTIFICATION,
            body=body,
        )

    @classmethod
    def error_reply(cls, request: Packet, code: int) -> Packet:
        """An error response to ``request`` carrying a Blaze error code."""
        return cls(
            component=request.component,
            command=request.command,
            msg_id=request.msg_id,
            msg_type=MessageType.ERROR,
            error=code,
        )

    # -- codec -------------------------------------------------------------

    def encode(self) -> bytes:
        size = len(self.body)
        msg_type = self.msg_type
        extended = size > 0xFFFF
        if extended:
            msg_type |= EXTENDED_SIZE_FLAG
        header = struct.pack(
            "!HHHHHH",
            size & 0xFFFF,
            self.component,
            self.command,
            self.error,
            msg_type,
            self.msg_id,
        )
        if extended:
            return header + struct.pack("!H", size >> 16) + self.body
        return header + self.body

    @property
    def decoded(self) -> Struct:
        """The body decoded into a :class:`~blaze.tdf.Struct`."""
        return decode_tdf_stream(self.body)

    def __repr__(self) -> str:
        return (
            f"Packet(component={self.component:#06x}, command={self.command:#06x}, "
            f"id={self.msg_id}, type={self.msg_type:#06x}, {len(self.body)}B)"
        )


def build(
    component: int,
    command: int,
    msg_id: int = 0,
    msg_type: int = MessageType.RESPONSE,
    values: dict[str, Any] | list[tuple[str, Any]] | None = None,
) -> Packet:
    """Build a *response*: encode ``values`` as the packet body.

    For unsolicited messages use :func:`notify` — a notification sent with
    the response type has no request to match and the game ignores it.
    """
    body = encode_pairs(values) if values else b""
    return Packet(component, command, msg_id, msg_type, body=body)


def notify(
    component: int,
    command: int,
    values: dict[str, Any] | list[tuple[str, Any]] | None = None,
) -> Packet:
    """Build an unsolicited notification (message type 0x2000, no id)."""
    body = encode_pairs(values) if values else b""
    return Packet(component, command, 0, MessageType.NOTIFICATION, body=body)


class PacketStream:
    """Reassembles packets from a TCP byte stream.

    Blaze frames arrive split or coalesced; feed everything that arrives and
    iterate over whatever is complete.  The original emulator re-entered its
    own ``dataReceived`` recursively for trailing data and mis-handled a
    retransmitted identical buffer; this keeps a single flat buffer instead.
    """

    def __init__(self, max_packet: int = 8 * 1024 * 1024) -> None:
        self._buffer = bytearray()
        self._max_packet = max_packet

    def feed(self, data: bytes) -> Iterator[Packet]:
        self._buffer += data
        while True:
            if len(self._buffer) < HEADER_SIZE:
                return
            size_low, component, command, error, msg_type, msg_id = struct.unpack_from(
                "!HHHHHH", self._buffer
            )
            body_offset = HEADER_SIZE
            size = size_low
            if msg_type & EXTENDED_SIZE_FLAG:
                if len(self._buffer) < HEADER_SIZE + 2:
                    return
                high = struct.unpack_from("!H", self._buffer, HEADER_SIZE)[0]
                size = (high << 16) | size_low
                body_offset = HEADER_SIZE + 2
            if size > self._max_packet:
                raise ValueError(f"refusing {size} byte packet (limit {self._max_packet})")
            total = body_offset + size
            if len(self._buffer) < total:
                return
            # One copy: slicing a bytearray then converting would make two,
            # and the stats reply that arrives here is ~92 KB.
            body = bytes(memoryview(self._buffer)[body_offset:total])
            del self._buffer[:total]
            yield Packet(component, command, msg_id, msg_type, error, body)
