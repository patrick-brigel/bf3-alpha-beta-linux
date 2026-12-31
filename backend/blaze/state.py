"""Live session state: logged-in players, running game servers, games.

Everything here is per-process and rebuilt on restart; only accounts and
stats are persisted (see :mod:`blaze.storage`).
"""

from __future__ import annotations

import ipaddress
import logging
import random
import socket
import struct
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .tdf import Struct, Union

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .hub import BlazeConnection

log = logging.getLogger(__name__)

#: BF3 sends locales as a packed four-character code; "enUS" as an int.
LOCALE_EN_US = 1701729619

#: Union member 0x02 of Blaze's NetworkAddress: an internal/external pair.
NETWORK_ADDRESS_PAIR = 0x02

#: An address range, either family.  Named so the functions that decide who
#: may act as a dedicated server can say what they take.
Network = ipaddress.IPv4Network | ipaddress.IPv6Network

#: Ranges a player can only reach us from if they share a network with the
#: game server: RFC 1918, loopback, link-local, and the shared address space
#: overlay VPNs (Tailscale, ZeroTier) hand out.
#:
#: Written out rather than delegated to :attr:`ipaddress.IPv4Address.is_private`,
#: whose membership is not stable enough to decide who gets told what: on
#: 3.13 that property calls 100.64.0.0/10 public and the documentation range
#: 203.0.113.0/24 private, which is both halves of this question wrong.
LOCAL_NETWORKS: tuple[Network, ...] = tuple(ipaddress.ip_network(cidr) for cidr in (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "::1/128",        # IPv6 loopback
    "fc00::/7",       # IPv6 unique local
    "fe80::/10",      # IPv6 link local
))

#: The dedicated server always logs in as this fixed persona.
SERVER_PERSONA_ID = 100000
SERVER_PERSONA_NAME = "bf3-server-pc"

#: Player persona ids start here, clear of the server's reserved id.
FIRST_PLAYER_PERSONA_ID = 200000

#: GameID 1 means "put me on any server of my title", so no game is given it.
#: It has to be an id rather than 0: asked for game 0 the client decides there
#: is nothing to reserve and exits without sending joinGame.
MATCHMAKING_GAME_ID = 1
#: Consequently the ids handed to real games start at 2.
FIRST_GAME_ID = MATCHMAKING_GAME_ID + 1


def ip_to_int(address: str) -> int:
    try:
        return struct.unpack("!L", socket.inet_aton(address))[0]
    except OSError:
        return 0


def int_to_ip(value: int) -> str:
    """The inverse of :func:`ip_to_int`, for log lines."""
    try:
        return socket.inet_ntoa(struct.pack("!L", int(value) & 0xFFFFFFFF))
    except (OSError, struct.error, TypeError, ValueError):
        return "0.0.0.0"


def in_networks(address: str, networks: Iterable[Network]) -> bool:
    """Is this address inside any of ``networks``?

    Anything unparseable is "no": callers use this to decide what a peer may
    do or be told, and neither answer should be guessed from an address we
    could not read.

    An IPv4-mapped IPv6 address is unwrapped first.  Binding dual-stack
    (``BLAZE_BIND=::``) makes every peer arrive as ``::ffff:a.b.c.d``,
    including peers from the internet, so the mapped form is judged on the
    address it carries rather than on being IPv6.
    """
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
        parsed = parsed.ipv4_mapped
    return any(parsed in network for network in networks)


def is_local_ip(address: str) -> bool:
    """Is this address on a network we share?"""
    return in_networks(address, LOCAL_NETWORKS)


def for_log(value: Any, limit: int = 64) -> str:
    """A peer-supplied string, made safe to put in a log line.

    Unprintable characters are replaced rather than escaped: a newline in a
    client name would otherwise begin what reads as a separate log record —
    letting a peer forge entries — and an ANSI escape would be interpreted by
    whichever terminal is tailing the file.  The length cap keeps one hello
    from filling a line.
    """
    text = str(value) if value is not None else "?"
    # Truncate before scanning, not after.  These are peer-supplied fields
    # out of a packet body that may run to megabytes, and the per-character
    # pass over one of those is milliseconds of blocked event loop — paid
    # seven times over for a single hello.
    head = text[:limit + 1]
    cleaned = "".join(char if char.isprintable() else "?" for char in head)
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "..."


def locale_name(value: Any) -> str:
    """BF3 packs a locale into an int: 1701729619 is ``enUS``."""
    try:
        return struct.pack("!I", int(value) & 0xFFFFFFFF).decode("ascii")
    except (struct.error, UnicodeDecodeError, TypeError, ValueError):
        return str(value)


@dataclass(slots=True)
class Address:
    """An internal/external address pair as BF3 exchanges them.

    On the wire this is a NetworkAddress union whose member 0x02 holds an
    ``EXIP``/``INIP`` struct pair; :meth:`to_union` and :meth:`from_union`
    are the only places that layout is written down.
    """

    internal_ip: int = 0
    internal_port: int = 0
    external_ip: int = 0
    external_port: int = 0

    def label(self) -> str:
        """``ip:port`` for logs, naming the LAN address when it differs."""
        external = f"{int_to_ip(self.external_ip)}:{self.external_port}"
        internal = f"{int_to_ip(self.internal_ip)}:{self.internal_port}"
        if internal in (external, "0.0.0.0:0"):
            return external
        return f"{external} (lan {internal})"

    def at(self, ip: int) -> Address:
        """This address with both halves moved to ``ip``, port kept.

        Both, not just the external half: which of ``EXIP`` and ``INIP`` the
        2011 client picks has never been measured here, and the private half
        is unroutable for the player this is built for either way, so there
        is nothing to lose by making the question moot.
        """
        port = self.external_port or self.internal_port
        return Address(internal_ip=ip, internal_port=port,
                       external_ip=ip, external_port=port)

    def to_union(self) -> Union:
        return Union(NETWORK_ADDRESS_PAIR, Struct({
            "EXIP": Struct({"IP  ": self.external_ip, "PORT": self.external_port}),
            "INIP": Struct({"IP  ": self.internal_ip, "PORT": self.internal_port}),
        }))

    @classmethod
    def from_union(cls, value: Any, peer_ip: str = "") -> Address:
        """Read a NetworkAddress, falling back to the socket's peer.

        BF3 behind NAT reports no external address, so the address the
        connection actually came from stands in for it.
        """
        if isinstance(value, Union):
            value = value.value
        if not isinstance(value, dict):
            value = {}
        internal = value.get("INIP") or {}
        external = value.get("EXIP") or {}
        internal_ip = internal.get("IP  ", 0)
        internal_port = internal.get("PORT", 0)
        external_port = external.get("PORT", 0) or internal_port
        return cls(
            internal_ip=internal_ip,
            internal_port=internal_port,
            external_ip=(external.get("IP  ", 0) or ip_to_int(peer_ip)
                         or internal_ip),
            external_port=external_port,
        )


@dataclass(slots=True)
class Player:
    """A logged-in game client."""

    persona_id: int
    user_id: int
    name: str
    session_key: str
    address: Address = field(default_factory=Address)
    connection: BlazeConnection | None = None
    game_id: int = 0
    slot: int = 0

    @property
    def online(self) -> bool:
        return self.connection is not None and self.connection.alive


@dataclass(slots=True)
class GameServer:
    """A dedicated server that has registered a game with us."""

    game_id: int
    persona_id: int = SERVER_PERSONA_ID
    user_id: int = SERVER_PERSONA_ID
    name: str = SERVER_PERSONA_NAME
    game_name: str = ""
    game_state: int = 1
    game_settings: int = 0
    attributes: dict[str, str] = field(default_factory=dict)
    max_players: int = 64
    max_spectators: int = 0
    address: Address = field(default_factory=Address)
    uuid: str = ""
    persisted_id: str = ""
    #: Opaque "persisted game secret" the dedicated server expects back; it
    #: refuses the game (and drops the connection) if this is empty.
    persisted_secret: bytes = b""
    ping_site: str = "ams"
    connection: BlazeConnection | None = None
    ready: bool = False
    #: row id of this game in the history table (0 = not recorded)
    record_id: int = 0
    #: slot index -> persona id (slot 0 belongs to the server itself)
    slots: dict[int, int] = field(default_factory=dict)
    #: every persona that has held a slot here, kept for the life of the game.
    #: Slots are freed the moment somebody leaves, but the round report that
    #: credits them arrives afterwards, so "is in the game" is the wrong
    #: question to ask of a report — "was ever in this game" is the right one.
    participants: set[int] = field(default_factory=set)

    @property
    def alive(self) -> bool:
        return self.connection is not None and self.connection.alive

    @property
    def title(self) -> str:
        """Which game title this server runs, taken from its connection.

        Not stored: the connection already knows, and a copy could disagree
        with it.
        """
        return self.connection.title if self.connection is not None else ""

    @property
    def has_free_slot(self) -> bool:
        """Whether :meth:`claim_slot` would find room."""
        return len(self.slots) < self.max_players

    def claim_slot(self, persona_id: int) -> int:
        """Assign the lowest free player slot; slot 0 is the server itself."""
        for slot in range(1, self.max_players + 1):
            if self.slots.get(slot) in (None, persona_id):
                self.slots[slot] = persona_id
                self.participants.add(persona_id)
                return slot
        raise RuntimeError("server is full")

    def has_participant(self, persona_id: int) -> bool:
        """Has this persona ever held a slot in this game?"""
        return persona_id in self.participants

    def release_slot(self, persona_id: int) -> bool:
        for slot, occupant in list(self.slots.items()):
            if occupant == persona_id:
                del self.slots[slot]
                return True
        return False


#: New accounts one address may create in :data:`NEW_ACCOUNT_WINDOW`.
#: Generous for a household — names are created once and reused forever —
#: and low enough to matter, because every new name seeds a full stat set of
#: several hundred rows that is never collected.  A thousand logins with
#: made-up names is otherwise a few seconds of work and megabytes of database.
MAX_NEW_ACCOUNTS_PER_ADDRESS = 20
NEW_ACCOUNT_WINDOW = 3600.0


class Registry:
    """Index of everything currently connected."""

    def __init__(self) -> None:
        self._servers: dict[int, GameServer] = {}
        self._players: dict[int, Player] = {}
        #: peer address -> when it last created accounts, for the rate limit
        self._new_accounts: dict[str, list[float]] = {}

    def may_create_account(self, peer_ip: str) -> bool:
        """Whether ``peer_ip`` may mint another account right now.

        Logging in as a name nobody has used creates that account, so this
        is the only thing standing between an open port and a database
        grown one throwaway persona at a time.  In memory and per process:
        it is a brake on a flood, not an access control.
        """
        now = time.monotonic()
        recent = [when for when in self._new_accounts.get(peer_ip, ())
                  if now - when < NEW_ACCOUNT_WINDOW]
        if not recent:
            # Nothing left in the window: drop the address rather than keep
            # an empty list for every peer that ever logged in.
            self._new_accounts.pop(peer_ip, None)
        else:
            self._new_accounts[peer_ip] = recent
        if len(recent) >= MAX_NEW_ACCOUNTS_PER_ADDRESS:
            return False
        recent.append(now)
        self._new_accounts[peer_ip] = recent
        return True

    # -- servers -----------------------------------------------------------

    def new_game_id(self, preferred: int = 0) -> int:
        """Allocate a game id, keeping ``preferred`` if it is free.

        Ids normally come from the database so they keep counting up across
        restarts; this only steps past an id that a live game still holds.
        """
        taken = {game_id for game_id, server in self._servers.items() if server.alive}
        candidate = max(preferred, FIRST_GAME_ID)
        while candidate in taken:
            candidate += 1
        return candidate

    def add_server(self, server: GameServer) -> None:
        self._servers[server.game_id] = server
        log.info("game %d registered by %r on %s: title=%s slots=%d pingsite=%s "
                 "uuid=%s", server.game_id, server.game_name,
                 server.address.label(), server.title, server.max_players,
                 server.ping_site, server.uuid or "?")

    def server(self, game_id: int) -> GameServer | None:
        server = self._servers.get(game_id)
        if server is not None and not server.alive:
            return None
        return server

    def matchmake(self, title: str = "") -> GameServer | None:
        """Pick a game for a client that asked for matchmaking (GameID 1).

        Scoped to the caller's title.  Accounts, stats and stat lists are all
        kept per title, so dropping a beta player into an alpha game would
        write the wrong career; game ids are handed out across titles, so
        with servers for both running this has to stay on the asking client's
        side of that line.

        Full servers are skipped, and one of the rest is picked at random, so
        that players spread over the servers that are up instead of piling
        onto whichever id happens to be lowest.  To reach a particular one,
        launch the client with that GameID (``--show games`` prints them).
        """
        candidates = self.open_games(title)
        return random.choice(candidates) if candidates else None

    def open_games(self, title: str = "") -> list[GameServer]:
        """Every live game of ``title`` still taking players."""
        return [server for server in self._servers.values()
                if server.alive and server.ready and server.has_free_slot
                and (not title or server.title == title)]

    def open_game_count(self, title: str = "") -> int:
        return len(self.open_games(title))

    def remove_server(self, server: GameServer) -> None:
        if self._servers.get(server.game_id) is server:
            del self._servers[server.game_id]
            log.info("game %d (%r) gone", server.game_id, server.game_name)

    # -- players -----------------------------------------------------------

    def add_player(self, player: Player) -> None:
        self._players[player.persona_id] = player
        log.info("player %r online: persona=%d from %s", player.name,
                 player.persona_id, player.address.label())

    def player(self, persona_id: int) -> Player | None:
        return self._players.get(persona_id)

    def player_count(self) -> int:
        return sum(player.online for player in self._players.values())

    def player_by_session(self, session_key: str) -> Player | None:
        for player in self._players.values():
            if player.session_key == session_key:
                return player
        return None

    def remove_player(self, player: Player) -> None:
        if self._players.get(player.persona_id) is player:
            del self._players[player.persona_id]
            log.info("player %r offline", player.name)

    def prune(self) -> None:
        """Drop entries whose connection died (called on disconnects)."""
        for game_id, server in list(self._servers.items()):
            if not server.alive:
                del self._servers[game_id]
        for persona_id, player in list(self._players.items()):
            if not player.online:
                del self._players[persona_id]
