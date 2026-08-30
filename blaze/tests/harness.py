"""Driving a handler without a socket, and finding the recorded session.

The handlers only ever touch the connection through ``send``/``drain``, so a
writer that keeps the bytes is enough to run one and read back what it would
have put on the wire.
"""

from __future__ import annotations

from pathlib import Path

from blaze.config import Config
from blaze.hub import BlazeConnection, Role, ServerContext
from blaze.packet import Packet, PacketStream
from blaze.state import Address, GameServer, Registry
from blaze.storage import Storage

#: A full recorded session between the real BF3 alpha client / dedicated
#: server and the original emulator.  It ships with the tests because it is
#: the only thing that checks this implementation against the actual game
#: rather than against its own assumptions, and a recording that has to be
#: supplied is one nobody supplies.
CAPTURE = str(Path(__file__).resolve().parent / "capture-blaze.jsonl")


#: What a connection reports as its peer unless a test asks for another.
LOCAL_PEER = ("127.0.0.1", 3659)


class FakeWriter:
    def __init__(self, peer: tuple[str, int] = LOCAL_PEER) -> None:
        self.sent = bytearray()
        self.peer = peer

    def write(self, data: bytes) -> None:
        self.sent += data

    async def drain(self) -> None:
        pass

    def get_extra_info(self, _name: str, default=None):
        return self.peer

    def close(self) -> None:
        pass


def make_context(tmp_path: Path) -> ServerContext:
    return ServerContext(Config(announce_ip="127.0.0.1", data_dir=tmp_path),
                         Registry(), Storage(tmp_path))


def make_connection(role: Role, context: ServerContext,
                    peer: tuple[str, int] = LOCAL_PEER,
                    ) -> tuple[BlazeConnection, FakeWriter]:
    writer = FakeWriter(peer)
    return BlazeConnection(reader=None, writer=writer, role=role,
                           context=context), writer


def make_game_server(context: ServerContext, game_id: int = 2, *,
                     name: str = "Test", address: Address | None = None,
                     peer: tuple[str, int] = LOCAL_PEER,
                     ) -> tuple[BlazeConnection, GameServer, FakeWriter]:
    """A registered dedicated server, its connection and its writer.

    Every game and reporting test needs this same object graph, and it grows
    a field whenever GameServer does.
    """
    connection, writer = make_connection(Role.SERVER, context, peer=peer)
    server = GameServer(game_id=game_id, game_name=name, connection=connection,
                        ready=True, address=address or Address())
    connection.game_server = server
    context.registry.add_server(server)
    return connection, server, writer


def replies(writer: FakeWriter) -> list[Packet]:
    """Everything written to ``writer``, parsed back into packets."""
    return list(PacketStream().feed(bytes(writer.sent)))
