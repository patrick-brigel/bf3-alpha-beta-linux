"""Redirector service (component 0x0005) on port 42127.

This is the first thing BF3 talks to.  It asks, over SSLv3, "where is the
lobby for this title?" and is told a host and port.  Clients are sent to the
client hub, dedicated servers to the server hub — the request's ``CLNT``
field says which one is calling.

A handful of lines on top of :mod:`blaze.sslv3`, over a certificate this
deployment generated for itself (see :mod:`blaze.selfsign`); the game does
not check whose it is.
"""

from __future__ import annotations

import asyncio
import logging

from .config import Config
from .packet import Component, MessageType, Packet, PacketStream, build
from .sslv3 import SSLv3Connection, SSLv3Server
from .state import for_log
from .tdf import Struct, Union

log = logging.getLogger(__name__)

REDIRECTOR = Component.REDIRECTOR
GET_SERVER_INSTANCE = 0x0001

#: Union member 0x00 of ServerAddress: a host name plus port.
SERVER_ADDRESS_HOSTNAME = 0x00


class Redirector:
    def __init__(self, config: Config) -> None:
        self.config = config

    async def _handle(self, connection: SSLv3Connection, peer) -> None:
        host = peer[0] if peer else "?"
        stream = PacketStream()
        try:
            while True:
                data = await connection.read()
                if not data:
                    return
                for packet in stream.feed(data):
                    await self._dispatch(connection, packet, host)
                await connection.drain()
        except (ConnectionResetError, asyncio.IncompleteReadError):
            return
        except Exception:  # noqa: BLE001
            log.exception("redirector connection from %s failed", host)

    async def _dispatch(self, connection: SSLv3Connection, packet: Packet,
                        host: str) -> None:
        if packet.component != REDIRECTOR or packet.command != GET_SERVER_INSTANCE:
            connection.write(Packet(component=packet.component,
                                    command=packet.command,
                                    msg_id=packet.msg_id,
                                    msg_type=MessageType.ERROR).encode())
            return

        body = packet.decoded
        caller = str(body.get("CLNT", "bf3 client")).lower()
        is_server = "server" in caller
        port = self.config.server_port if is_server else self.config.client_port
        log.info("redirect: %s at %s -> %s:%d (%s)",
                 for_log(body.get("CLNT")), host, self.config.announce_ip,
                 port, for_log(body.get("NAME")))

        reply = build(REDIRECTOR, GET_SERVER_INSTANCE, packet.msg_id, values={
            "ADDR": Union(SERVER_ADDRESS_HOSTNAME, Struct({
                "HOST": self.config.announce_ip,
                "IP  ": 0,
                "PORT": port,
            })),
            "SECU": 0,   # the lobby connection itself is plain TCP
            "XDNS": 0,
        })
        connection.write(reply.encode())

    async def start(self) -> asyncio.AbstractServer:
        server = SSLv3Server(self.config.cert_file, self._handle)
        host = self.config.listen_host()
        listener = await server.start(host, self.config.redirector_port)
        log.info("redirector listening on %s:%d (SSLv3)",
                 host, self.config.redirector_port)
        return listener
