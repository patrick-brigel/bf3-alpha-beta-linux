"""Game manager component (0x0004).

The dedicated server creates a game here; clients join it.  The backend's
only real job is to introduce the two to each other: it hands the client the
server's address so the actual gameplay traffic can flow directly over UDP.
"""

from __future__ import annotations

import logging
import os
import uuid

from ..hub import BlazeConnection, Role, handles
from ..packet import Component, Packet, build, notify
from ..state import (
    LOCALE_EN_US,
    MATCHMAKING_GAME_ID,
    SERVER_PERSONA_ID,
    SERVER_PERSONA_NAME,
    Address,
    GameServer,
    Player,
    ip_to_int,
)
from ..tdf import Blob, Struct, Union
from .usersessions import notify_user_added, notify_user_updated

log = logging.getLogger(__name__)

GAME = Component.GAME_MANAGER

# Blaze error codes.  The client acts on the reply being an error at all, so
# these only have to be distinct and non-zero.
ERR_INVALID_GAME_ID = 0x0004    # GAMEMANAGER_ERR_INVALID_GAME_ID
ERR_GAME_FULL = 0x0007          # GAMEMANAGER_ERR_GAME_FULL
ERR_NO_SESSION = 0x000B
USER_SESSIONS = Component.USER_SESSIONS

#: Player connection states as BF3 uses them.
STATE_CONNECTING = 2
STATE_CONNECTED = 4


def _game_struct(server: GameServer, *, for_client: bool,
                 host_player: Player | None = None,
                 address: Address | None = None) -> Struct:
    """The GAME block describing a running game.

    The two peers want slightly different shapes: the joining client is told
    it is the platform host and gets no persisted-game secret, while the
    dedicated server is told the opposite.  Everything else is shared.

    ``address`` replaces the host address in ``HNET``.  The join path passes
    the one that particular client can reach; see :func:`_host_address_for`.

    Blaze requires a struct's tags in ascending order, so the result is
    sorted rather than relying on the literals below staying in order.
    """
    fields: dict[str, object] = {
        "ATTR": dict(server.attributes),
        "CAP ": [server.max_players, server.max_spectators],
        "GID ": server.game_id,
        "GNAM": server.game_name,
        "GPVH": 6667,
        "GSET": server.game_settings,
        "GSID": 1337,
        "GSTA": server.game_state,
        "GTYP": "frostbite_multiplayer",
        "HNET": [(address or server.address).to_union()],
        "HSES": 13666,
        "IGNO": 0,
        "NRES": 1,
        "NTOP": 1,
        "PGID": server.persisted_id,
        "PRES": 1,
        "PSAS": server.ping_site,
        "QCAP": 0,
        "SEED": 11181,
        "THST": Struct({"HPID": server.persona_id, "HSLT": 0}),
        "UUID": server.uuid,
        "VOIP": 0,
        "VSTR": "67",
    }
    if for_client:
        host = host_player
        fields |= {
            "ADMN": [host.persona_id] if host else [],
            "MCAP": server.max_players,
            # The secret is the dedicated server's; the client gets none.
            "PGSR": Blob(b""),
            "PHST": Struct({"HPID": host.persona_id if host else server.persona_id,
                            "HSLT": host.slot if host else 0}),
            "TCAP": 0,
            "XNNC": Blob(b""),
            "XSES": Blob(b""),
        }
    else:
        fields |= {
            "ADMN": [],
            "MCAP": 128,
            "NQOS": Struct({"DBPS": 0, "NATT": 4, "UBPS": 0}),
            "PGSR": Blob(server.persisted_secret),
            "PHST": Struct({"HPID": server.persona_id, "HSLT": 0}),
        }
    return Struct(sorted(fields.items()))


def _player_struct(player: Player, server: GameServer, *,
                   state: int = STATE_CONNECTING, with_reason: bool = False) -> Struct:
    values = Struct({
        "BLOB": Blob(b""),
        "EXID": 0,
        "GID ": server.game_id,
        "LOC ": LOCALE_EN_US,
        "NAME": player.name,
        "PATT": {"premium": "false"},
        "PID ": player.persona_id,
        "PNET": player.address.to_union(),
        "SID ": player.slot,
        "STAT": state,
        "TIDX": 0xFFFF,
        "UID ": player.user_id,
    })
    if with_reason:
        values["REAS"] = Union(0x00, Struct({"DCTX": 3}))
    return values


# --------------------------------------------------------------------------
# dedicated server side
# --------------------------------------------------------------------------

@handles(Role.SERVER, GAME, 0x0001, "Game.createGame")
async def create_game(connection: BlazeConnection, packet: Packet) -> None:
    body = packet.decoded
    registry = connection.context.registry
    player = connection.player

    host_networks = body.get("HNET") or []
    address = Address.from_union(host_networks[0] if host_networks else None,
                                 connection.peer_ip)

    capacities = body.get("PCAP") or [64, 0]
    identifier = str(uuid.uuid4())
    server = GameServer(
        game_id=registry.new_game_id(connection.store.next_game_id()),
        persona_id=player.persona_id if player else SERVER_PERSONA_ID,
        user_id=player.user_id if player else SERVER_PERSONA_ID,
        name=player.name if player else SERVER_PERSONA_NAME,
        game_name=body.get("GNAM", ""),
        game_state=1,
        game_settings=body.get("GSET", 0),
        attributes=dict(body.get("ATTR") or {}),
        max_players=int(capacities[0]) if capacities else 64,
        # The server asks for 0 spectator slots but expects the backend to
        # grant the usual 8; with 0 it rejects its own game.
        max_spectators=int(capacities[1]) if len(capacities) > 1 and capacities[1] else 8,
        address=address,
        uuid=identifier,
        persisted_id=identifier,
        persisted_secret=os.urandom(56),
        ping_site=body.get("GCTR", "ams"),
        connection=connection,
    )
    # A connection that creates a second game replaces the first, and only
    # the one it is holding at disconnect gets closed — so without this the
    # earlier rows stay open in the history until a restart sweeps them.
    connection.release_game()
    connection.game_server = server
    registry.add_server(server)
    server.record_id = connection.store.start_game(
        server.game_id,
        name=server.game_name,
        level=server.attributes.get("level", ""),
        mode=server.attributes.get("mode", ""),
        max_players=server.max_players,
        host=connection.peer_ip,
    )

    connection.send(build(GAME, 0x0001, packet.msg_id,
                          values={"GID ": server.game_id}))
    connection.send(notify(GAME, 0x0014, {
        "GAME": _game_struct(server, for_client=False),
        "XNNC": Blob(b""),
        "XSES": Blob(b""),
    }))
    # The address, title, ping site and uuid are on the "registered" line the
    # registry logs; this one is what the game itself is set to.
    log.info("game %d %r created: %s / %s, %d+%d slots, settings=%#x",
             server.game_id, server.game_name,
             server.attributes.get("level", "?"), server.attributes.get("mode", "?"),
             server.max_players, server.max_spectators, server.game_settings)


@handles(Role.SERVER, GAME, 0x000F, "Game.finalizeGameCreation")
async def finalize_game_creation(connection: BlazeConnection, packet: Packet) -> None:
    if connection.game_server is not None:
        connection.game_server.ready = True
        log.info("game %d is accepting players (GameID %d)",
                 connection.game_server.game_id, connection.game_server.game_id)
    connection.ack(packet)


@handles(Role.SERVER, GAME, 0x0003, "Game.advanceGameState")
async def advance_game_state(connection: BlazeConnection, packet: Packet) -> None:
    state = packet.decoded.get("GSTA", 0)
    connection.ack(packet)
    server = connection.game_server
    if server is None:
        return
    server.game_state = state
    update = notify(GAME, 0x0064, {"GID ": server.game_id, "GSTA": state})
    connection.send(update)
    _broadcast_to_players(connection, server, update)


@handles(Role.SERVER, GAME, 0x0004, "Game.setGameSettings")
async def set_game_settings(connection: BlazeConnection, packet: Packet) -> None:
    settings = packet.decoded.get("GSET", 0)
    connection.ack(packet)
    server = connection.game_server
    if server is None:
        return
    server.game_settings = settings
    connection.send(notify(GAME, 0x006E,
                           {"ATTR": settings, "GID ": server.game_id}))


@handles(Role.SERVER, GAME, 0x0007, "Game.setGameAttributes")
async def set_game_attributes(connection: BlazeConnection, packet: Packet) -> None:
    attributes = dict(packet.decoded.get("ATTR") or {})
    connection.ack(packet)
    server = connection.game_server
    if server is None:
        return
    server.attributes.update(attributes)
    notification = notify(GAME, 0x0050,
                          {"ATTR": attributes, "GID ": server.game_id})
    connection.send(notification)
    _broadcast_to_players(connection, server, notification)


@handles(Role.SERVER, GAME, 0x0005, "Game.setPlayerCapacity")
async def set_player_capacity(connection: BlazeConnection, packet: Packet) -> None:
    capacities = packet.decoded.get("PCAP") or []
    if connection.game_server is not None and capacities:
        connection.game_server.max_players = int(capacities[0])
        if len(capacities) > 1:
            connection.game_server.max_spectators = int(capacities[1])
    connection.ack(packet)


@handles(Role.SERVER, GAME, 0x0027, "Game.updateGameName")
async def update_game_name(connection: BlazeConnection, packet: Packet) -> None:
    if connection.game_server is not None:
        connection.game_server.game_name = packet.decoded.get("GNAM", "")
    connection.ack(packet)


@handles(Role.SERVER, GAME, 0x0013, "Game.replayGame")
async def replay_game(connection: BlazeConnection, packet: Packet) -> None:
    connection.ack(packet)
    server = connection.game_server
    if server is None:
        return
    server.game_state = 130
    connection.send(notify(GAME, 0x0064, {"GID ": server.game_id, "GSTA": 130}))


# --------------------------------------------------------------------------
# client side
# --------------------------------------------------------------------------

def _game_for(connection: BlazeConnection, packet: Packet,
              player: Player) -> GameServer | None:
    """The game this join asks for, or ``None`` having refused it.

    GameID 1 is matchmaking — "any server of my title" — and is never given
    to a game; anything else has to name a game that is actually running.  A
    wrong id is refused rather than quietly swapped for another game: with
    several servers up, landing somewhere you did not ask for is worse than
    being told no.
    """
    registry = connection.context.registry
    title = connection.title
    requested = packet.decoded.get("GID ", 0)

    if requested in (0, MATCHMAKING_GAME_ID):
        server = registry.matchmake(title)
        if server is None:
            log.warning("matchmaking for %s found no %s game with room",
                        player.name, title)
            connection.fail(packet, ERR_INVALID_GAME_ID)
            return None
        log.info("matchmaking for %s: picked live %s game %d of %d with room",
                 player.name, title, server.game_id,
                 registry.open_game_count(title))
        return server

    server = registry.server(requested)
    if server is None or server.title != title:
        log.warning("%s asked for %s game %s, which is not running",
                    player.name, title, requested)
        connection.fail(packet, ERR_INVALID_GAME_ID)
        return None
    if not server.has_free_slot:
        log.info("%s asked for game %d, which is full (%d/%d)", player.name,
                 server.game_id, len(server.slots), server.max_players)
        connection.fail(packet, ERR_GAME_FULL)
        return None
    return server


def _host_address_for(server: GameServer) -> Address:
    """The game host's address as a joining client should be told it.

    Whatever the dedicated server announced about itself, what a player can
    reach it at is the address it reached *us* from: one host, one LAN or
    one overlay VPN, and there is no fourth case — nothing here is meant to
    be reachable over the internet, and a backend that cannot see a server
    could not describe it to anyone either.

    So the pair is collapsed onto that address.  Both halves, because which
    of ``EXIP`` and ``INIP`` the 2011 client picks has never been measured
    here, and the announced half is the server's own idea of its network —
    the LAN address of a machine that talks to us over an overlay, say,
    which the player has no route to.  The port is left exactly as reported:
    servers past the first take 25202, 25204 and up, and gameplay goes
    straight to it.
    """
    host = server.connection.peer_ip if server.connection is not None else ""
    if not host:
        return server.address
    return server.address.at(ip_to_int(host))


@handles(Role.CLIENT, GAME, 0x0009, "Game.joinGame")
async def join_game(connection: BlazeConnection, packet: Packet) -> None:
    player = connection.player
    if player is None:
        connection.fail(packet, ERR_NO_SESSION)
        return
    server = _game_for(connection, packet, player)
    if server is None:
        return

    player.slot = server.claim_slot(player.persona_id)
    player.game_id = server.game_id
    if server.record_id:
        connection.store.record_join(server.record_id, player.persona_id, player.slot)
    host_address = _host_address_for(server)
    log.info("%s joining game %d in slot %d: from %s, %d/%d slots taken%s",
             player.name, server.game_id, player.slot, connection.peer_label,
             len(server.slots), server.max_players,
             "" if host_address == server.address
             else f", told the host is at {host_address.label()}")

    # 1. tell the dedicated server and everyone already in the game that a
    #    player is arriving.
    arriving = notify(GAME, 0x0015, {
        "GID ": server.game_id,
        "PDAT": _player_struct(player, server),
    })
    if server.connection is not None and server.connection.alive:
        server.connection.send(arriving)
        await server.connection.drain()
    _broadcast_to_players(connection, server, arriving, exclude=player.persona_id)

    # 2. acknowledge the join to the client
    connection.send(build(GAME, 0x0009, packet.msg_id,
                          values={"GID ": server.game_id, "JGS ": 0}))

    # 3. introduce the dedicated server's persona to the client: the same
    #    pair the login path sends, with an empty ADDR union.
    notify_user_added(connection, server.persona_id, server.user_id, server.name)
    notify_user_updated(connection, server.persona_id)

    # 4. hand over the game itself, with everyone who is already in it —
    #    this list is the joining client's whole view of the roster.
    connection.send(notify(GAME, 0x0016, {
        "GAME": _game_struct(server, for_client=True, host_player=player,
                             address=host_address),
        "PROS": [
            _player_struct(
                other, server,
                state=STATE_CONNECTING if other is player else STATE_CONNECTED,
                with_reason=other is player,
            )
            for other in _roster(connection, server)
        ],
    }))


def _notify_player_removed(connection: BlazeConnection, server: GameServer,
                           persona_id: int, reason: int = 1) -> None:
    """Tell the peer that reported it that a player left.

    Only that peer.  Relaying the removal to the *other* clients, which is
    what a real Blaze server does, makes this build quit: in a two-player
    test the surviving client dropped its game channel and exited within
    200 ms of being told the first player was gone.  It learns about the
    departure over the game connection instead, which works, so the
    notification stays between us and the dedicated server.
    """
    connection.send(notify(GAME, 0x0028, {
        "GID ": server.game_id, "PID ": persona_id, "REAS": reason,
    }))


def _mesh_targets(body) -> list[tuple[int, int]]:
    """Read ``(persona id, status)`` pairs out of an updateMeshConnection.

    BF3 nests these in a ``TARG`` list.  The original emulator searched the
    raw packet for the "PID " tag anywhere, which happened to find the one
    inside the list; reading the list is what the protocol actually says.
    """
    targets = body.get("TARG") or []
    pairs = [
        (entry.get("PID ", 0), entry.get("STAT", 0))
        for entry in targets
        if isinstance(entry, dict)
    ]
    if not pairs and "PID " in body:  # flat form, seen on some builds
        pairs = [(body.get("PID ", 0), body.get("STAT", 0))]
    return pairs


@handles(Role.SERVER, GAME, 0x000B, "Game.removePlayer")
async def remove_player(connection: BlazeConnection, packet: Packet) -> None:
    """The dedicated server dropped a player (left, kicked, timed out).

    The removal is announced whether or not we still had the player in a
    slot.  Tying the announcement to our own bookkeeping meant that a client
    whose socket died first — we free the slot on disconnect, the dedicated
    server only notices 10 s later and asks us to remove it — was never
    confirmed as removed, so the server kept it on its roster forever and
    dropped every later join with "player already in the game".  That player
    could not get back in until the server was restarted.
    """
    body = packet.decoded
    persona_id = body.get("PID ", 0)
    connection.ack(packet)
    server = connection.game_server
    if server is None:
        return
    if server.release_slot(persona_id) and server.record_id:
        connection.store.record_leave(server.record_id, persona_id)
    player = connection.context.registry.player(persona_id)
    log.info("%s left game %d (reason %s)",
             player.name if player else f"persona {persona_id}",
             server.game_id, body.get("REAS", 0))
    # Only for a player of this game.  The persona id is the caller's, and
    # the lookup is global, so without the check one server can clear a
    # player out of another server's game: the slot there is never released
    # (that server's own bookkeeping is untouched), and having lost the game
    # id the player's own disconnect can no longer find the slot to free, so
    # it leaks for as long as the game runs.
    if player is not None:
        if player.game_id == server.game_id:
            player.game_id = 0
            player.slot = 0
        elif player.game_id:
            log.warning("game %d asked to remove %s, who is in game %d; "
                        "leaving them alone",
                        server.game_id, player.name, player.game_id)
    _notify_player_removed(connection, server, persona_id, body.get("REAS", 1))


@handles(None, GAME, 0x001D, "Game.updateMeshConnection")
async def update_mesh_connection(connection: BlazeConnection, packet: Packet) -> None:
    """Both peers report their direct-connection status here.

    When the dedicated server reports a player as connected, the player is
    told the mesh is established, which is what lets the client leave the
    loading screen and spawn.
    """
    body = packet.decoded
    targets = _mesh_targets(body)
    status = targets[0][1] if targets else body.get("STAT", 0)
    connection.ack(packet)

    registry = connection.context.registry
    if connection.role is Role.SERVER:
        server = connection.game_server
        if server is None:
            return
        for persona_id, target_status in targets:
            player = registry.player(persona_id)
            if target_status == STATE_CONNECTING and player is not None:
                log.info("%s is connected to game %d", player.name, server.game_id)
                _notify_mesh_established(connection, server, player)
            elif target_status != STATE_CONNECTING and server.release_slot(persona_id):
                # Only if the slot was still ours: a mesh update that follows
                # an explicit removePlayer would otherwise repeat it, and the
                # server answers the repeat with "dropping async
                # NotifyPlayerRemoved for unknown player".
                if server.record_id:
                    connection.store.record_leave(server.record_id, persona_id)
                log.info("persona %d left game %d", persona_id, server.game_id)
                _notify_player_removed(connection, server, persona_id)
        return

    player = connection.player
    if player is None:
        return
    server = registry.server(body.get("GID ", player.game_id))
    if server is None:
        return
    if status == STATE_CONNECTING:
        _notify_mesh_established(connection, server, player)
    else:
        _notify_player_removed(connection, server, player.persona_id)


def _notify_mesh_established(connection: BlazeConnection, server: GameServer,
                             player: Player) -> None:
    """Announce that ``player``'s direct connection is up.

    This is what lets the client leave the loading screen.  Coming from the
    dedicated server it also carries the player's session data, and reaches
    the other clients — they wait to hear it before treating the player as in
    the game.  Coming from the client itself it is only about that client,
    which already has its own session data.
    """
    from_server = connection.role is Role.SERVER
    if from_server:
        connection.send(notify(USER_SESSIONS, 0x0001, {
            "DATA": Struct({"ADDR": player.address.to_union()}),
            "USID": player.persona_id,
        }))
    packets = (
        notify(GAME, 0x0074, {"GID ": server.game_id, "PID ": player.persona_id,
                              "STAT": STATE_CONNECTED}),
        notify(GAME, 0x001E, {"GID ": server.game_id, "PID ": player.persona_id}),
    )
    for packet in packets:
        connection.send(packet)
    if from_server:
        _broadcast_to_players(connection, server, *packets,
                              exclude=player.persona_id)


def _broadcast_to_players(origin: BlazeConnection, server: GameServer,
                          *packets: Packet, exclude: int = 0) -> None:
    """Send notifications to every player currently in ``server``.

    ``exclude`` leaves out one persona — used when the notification is *about*
    that player, who has already been told directly.
    """
    for player in _roster(origin, server):
        if player.persona_id != exclude and player.connection is not origin:
            for packet in packets:
                player.connection.send(packet)


def _roster(connection: BlazeConnection, server: GameServer) -> list[Player]:
    """Everyone holding a slot in ``server``, in slot order."""
    registry = connection.context.registry
    players = []
    for slot in sorted(server.slots):
        player = registry.player(server.slots[slot])
        if player is not None and player.online:
            players.append(player)
    return players
