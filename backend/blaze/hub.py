"""Connection handling and command dispatch.

Two listeners speak the same protocol with slightly different behaviour:
the *client* hub (port 10041) serves game clients, the *server* hub
(port 10071) serves dedicated servers.  Handlers register themselves for a
(role, component, command) triple.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress

from .config import Config
from .packet import Packet, PacketStream
from .state import (
    GameServer,
    Player,
    Registry,
    is_local_ip,
)
from .storage import DEFAULT_TITLE, Storage, TitleStore

log = logging.getLogger(__name__)


class Role(enum.Enum):
    CLIENT = "client"
    SERVER = "server"


Handler = Callable[["BlazeConnection", Packet], Awaitable[None]]

#: (role, component, command) -> handler
_HANDLERS: dict[tuple[Role, int, int], Handler] = {}
#: (component, command) -> readable name, for logging
_NAMES: dict[tuple[int, int], str] = {}
#: (role, component, command) already reported as having no handler.  The
#: game repeats these every few seconds, so each is logged once per run.
_REPORTED_GAPS: set[tuple[Role, int, int]] = set()


def handles(role: Role | None, component: int, command: int, name: str = "") -> Callable:
    """Register a coroutine as the handler for one Blaze command."""

    def decorator(function: Handler) -> Handler:
        roles = (Role.CLIENT, Role.SERVER) if role is None else (role,)
        for one in roles:
            _HANDLERS[(one, component, command)] = function
        _NAMES[(component, command)] = name or function.__name__
        return function

    return decorator


def command_name(component: int, command: int) -> str:
    return _NAMES.get((component, command), f"{component:#06x}/{command:#06x}")


class BlazeConnection:
    """One TCP connection speaking Blaze."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 role: Role, context: ServerContext) -> None:
        self._reader = reader
        self._writer = writer
        self.role = role
        self.context = context
        self.alive = True
        self.peer: tuple[str, int] = writer.get_extra_info("peername") or ("?", 0)
        #: which BF3 build this peer is running ("alpha", "beta", ...); set
        #: from the service name in PreAuth, before anything is persisted.
        self.title = DEFAULT_TITLE
        #: name of the stat group this peer last fetched definitions for
        self.stat_group = ""
        #: set once the peer authenticates
        self.player: Player | None = None
        self.game_server: GameServer | None = None
        self._stream = PacketStream()
        self._lock = asyncio.Lock()

    # -- io ----------------------------------------------------------------

    @property
    def peer_ip(self) -> str:
        return self.peer[0]

    @property
    def peer_label(self) -> str:
        """``ip:port`` — on one host every peer shares an IP, so the port is
        the only thing that tells two dedicated servers apart in the log."""
        return f"{self.peer[0]}:{self.peer[1]}"

    @property
    def serving(self) -> str:
        """What this connection turned out to be, once it has said so."""
        if self.game_server is not None:
            return f"game {self.game_server.game_id} " \
                   f"({self.game_server.game_name or '?'})"
        if self.player is not None:
            return f"{self.player.name} (persona {self.player.persona_id})"
        return "not yet identified"

    @property
    def store(self) -> TitleStore:
        """Persistence scoped to this connection's game title."""
        return self.context.storage.for_title(self.title)

    def send(self, packet: Packet) -> None:
        if not self.alive:
            return
        if self.context.config.trace:
            log.debug("-> %s %s %s", self.role.value,
                      command_name(packet.component, packet.command),
                      dict(packet.decoded) if packet.body else {})
        try:
            self._writer.write(packet.encode())
        except (ConnectionResetError, BrokenPipeError):
            self.alive = False

    def ack(self, request: Packet) -> None:
        """Answer ``request`` with an empty success.

        The component and command come off the request, so a reply cannot
        name the wrong one.
        """
        self.send(Packet.response(request))

    def fail(self, request: Packet, code: int) -> None:
        """Answer ``request`` with a Blaze error, so the peer stops waiting."""
        self.send(Packet.error_reply(request, code))

    async def drain(self) -> None:
        try:
            await self._writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            self.alive = False

    def close(self) -> None:
        self.alive = False
        with suppress(Exception):  # best effort on a connection already going
            self._writer.close()

    # -- main loop ---------------------------------------------------------

    async def serve(self) -> None:
        log.info("%s connected from %s", self.role.value, self.peer_label)
        try:
            while True:
                data = await self._reader.read(65536)
                if not data:
                    break
                for packet in self._stream.feed(data):
                    await self._dispatch(packet)
                await self.drain()
        except (ConnectionResetError, asyncio.IncompleteReadError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("%s connection from %s (%s) failed",
                          self.role.value, self.peer_label, self.serving)
        finally:
            self.alive = False
            # Read before the teardown, which unhooks the player and the game.
            served = self.serving
            self._on_disconnect()
            self.close()
            log.info("%s from %s disconnected: %s, title=%s",
                     self.role.value, self.peer_label, served, self.title)

    async def _dispatch(self, packet: Packet) -> None:
        handler = _HANDLERS.get((self.role, packet.component, packet.command))
        name = command_name(packet.component, packet.command)
        if handler is None:
            gap = (self.role, packet.component, packet.command)
            if gap not in _REPORTED_GAPS:
                _REPORTED_GAPS.add(gap)
                log.info("nothing implements %s %s — answering it empty",
                         self.role.value, name)
            # An empty success keeps the client's request queue moving; an
            # unanswered request stalls until it times out.
            self.send(Packet.response(packet))
            return
        if self.context.config.trace:
            log.debug("<- %s %s %s", self.role.value, name,
                      dict(packet.decoded) if packet.body else {})
        else:
            log.debug("<- %s %s", self.role.value, name)
        try:
            await handler(self, packet)
        except Exception:  # noqa: BLE001
            log.exception("handler for %s failed", name)
            self.send(Packet.error_reply(packet, 0x0001))

    def release_game(self) -> None:
        """Close out whatever game this connection is holding, if any.

        Both places a game ends come through here: the connection dropping,
        and a dedicated server registering a second game on one connection.
        Whatever else has to happen when a game goes away belongs in this
        one function rather than in each caller.
        """
        if self.game_server is None:
            return
        if self.game_server.record_id:
            self.context.storage.end_game(self.game_server.record_id)
        self.context.registry.remove_server(self.game_server)
        self.game_server = None

    def release_player(self) -> None:
        """Take whoever plays on this connection out of their game."""
        player, self.player = self.player, None
        if player is None:
            return
        registry = self.context.registry
        server = registry.server(player.game_id)
        if server is not None:
            server.release_slot(player.persona_id)
            if server.record_id:
                self.context.storage.record_leave(server.record_id, player.persona_id)
        registry.remove_player(player)

    def _on_disconnect(self) -> None:
        """Unhook this peer from the registry and close its bookkeeping.

        Runs from serve()'s finally, so it must not raise: an exception here
        replaces whatever ended the connection.  At shutdown that reason is
        a CancelledError, and swapping it for a storage error is how one ^C
        turned into a screenful of tracebacks.  Losing a leave costs a row
        in the history, which is not worth taking the stop down with it.
        """
        try:
            self.release_game()
            self.release_player()
            self.context.registry.prune()
        except Exception:  # noqa: BLE001
            log.exception("recording the disconnect of %s failed", self.peer_label)


def notice_dead_peers(sock: socket.socket) -> None:
    """Have the kernel drop a peer that vanished without closing.

    A machine that loses power or its wifi sends nothing, and a socket only
    read from never finds out: its game would stay open, and matchmaking
    would keep sending players there.
    """
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 20)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
    # Milliseconds.  Also covers data we sent that is never acknowledged,
    # during which keepalive itself is silent.
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 60_000)


def may_be_dedicated_server(peer_ip: str) -> bool:
    """Whether a peer at this address may hold the dedicated-server role.

    That role carries ``createGame``, ``removePlayer`` and the round reports
    that write careers, so it is not something a peer may simply assert.
    The rule is that it has to arrive from a network we share: the same
    host, the same LAN, or the same overlay VPN, all of which
    :func:`blaze.state.is_local_ip` covers, including the shared address
    space Tailscale and Netbird hand out.

    There is no way to widen this, because there is nothing to widen it
    with: the 2011 dedicated server sends nothing configurable at PreAuth,
    only fixed build metadata, so a peer out on the internet could offer no
    token and naming its address would trust an address rather than a
    server.  A game server that is not on your network joins your overlay.

    Two things claim the role: the port a connection arrives on, and the
    ``CLNT`` string in its hello.  Those stay two decisions, because they
    happen at different moments; this is the one rule they share, so that
    tightening it later is a single edit instead of two that have to agree.
    Gating only the hello left the port wide open, which is exactly that
    failure.
    """
    return is_local_ip(peer_ip)


def role_for(port_role: Role, peer_ip: str) -> Role:
    """The role a peer actually gets, given the port it arrived on.

    A remote peer is served as a client rather than refused. The two roles
    are handler sets, not separate protocols, and a game client arriving on
    the server port is a case preAuth already handles.
    """
    if port_role is not Role.SERVER or may_be_dedicated_server(peer_ip):
        return port_role
    log.warning("%s connected to the dedicated-server port from outside; "
                "serving it as a client", peer_ip or "unknown peer")
    return Role.CLIENT


class ServerContext:
    """Everything the handlers need: config, registry, storage."""

    def __init__(self, config: Config, registry: Registry, storage: Storage) -> None:
        self.config = config
        self.registry = registry
        self.storage = storage
        #: connection -> the task serving it, for shutdown() to wait on
        self._live: dict[BlazeConnection, asyncio.Task | None] = {}

    async def start(self, role: Role, port: int) -> asyncio.AbstractServer:
        async def on_connect(reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
            notice_dead_peers(writer.get_extra_info("socket"))
            connection = BlazeConnection(reader, writer, role, self)
            connection.role = role_for(role, connection.peer_ip)
            self._live[connection] = asyncio.current_task()
            try:
                await connection.serve()
            finally:
                self._live.pop(connection, None)

        host = self.config.listen_host()
        server = await asyncio.start_server(on_connect, host, port)
        log.info("%s hub listening on %s:%d", role.value, host, port)
        return server

    async def shutdown(self, timeout: float = 5.0) -> None:
        """Close every open connection and let its teardown finish.

        Closing a listener only stops new peers arriving.  The tasks already
        serving one keep running, and each ends by recording the player's
        leave and the game's end through
        :meth:`BlazeConnection._on_disconnect`.  Waiting for them here is
        what lets those writes reach a database that is still open: the
        caller closes storage once this returns.
        """
        live = dict(self._live)
        if not live:
            return
        log.info("closing %d open connection(s)", len(live))
        for connection in live:
            connection.close()
        tasks = [task for task in live.values() if task is not None]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            # A peer that will not go quietly.  Cancel it, then still let the
            # finally in serve() run before the database closes underneath it.
            log.warning("%d connection(s) did not close within %.0fs",
                        len(pending), timeout)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
