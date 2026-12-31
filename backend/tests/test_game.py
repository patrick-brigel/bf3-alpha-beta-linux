"""Game manager behaviour that only shows up with players coming and going."""

from __future__ import annotations

import asyncio

import pytest
from harness import LOCAL_PEER, make_connection, make_context, replies

from blaze import components  # noqa: F401  (registers handlers)
from blaze.components.game import _host_address_for, join_game, remove_player
from blaze.hub import Role
from blaze.packet import Component, MessageType, build
from blaze.state import (
    MATCHMAKING_GAME_ID,
    Address,
    GameServer,
    Player,
    int_to_ip,
    ip_to_int,
)

GAME = Component.GAME_MANAGER
NOTIFY_PLAYER_JOINING = 0x0015
NOTIFY_GAME_SETUP = 0x0016
NOTIFY_PLAYER_REMOVED = 0x0028


@pytest.fixture()
def context(tmp_path):
    return make_context(tmp_path)


def _game(context, game_id: int = 1, address: Address | None = None,
          peer: tuple[str, int] = LOCAL_PEER):
    """A registered dedicated server, and the connection it speaks on."""
    connection, writer = make_connection(Role.SERVER, context, peer=peer)
    server = GameServer(game_id=game_id, game_name="Test", connection=connection,
                        ready=True, address=address or Address())
    connection.game_server = server
    context.registry.add_server(server)
    return server, connection, writer


def _join(context, server: GameServer, name: str, persona_id: int,
          peer: tuple[str, int] = ("127.0.0.1", 3659)):
    """Put a player into ``server``, and return their connection."""
    connection, writer = make_connection(Role.CLIENT, context, peer=peer)
    player = Player(persona_id=persona_id, user_id=persona_id, name=name,
                    session_key=name, address=Address(), connection=connection)
    connection.player = player
    context.registry.add_player(player)
    asyncio.run(join_game(connection, build(GAME, 0x0009, 7, MessageType.REQUEST,
                                            {"GID ": server.game_id})))
    return connection, writer


def test_a_joining_player_is_handed_the_whole_roster(context):
    """The list a client is given on join is its entire view of who is there.

    It used to contain only the joining player, so however many people were
    in the game every client saw an empty one.
    """
    server, _, _ = _game(context)
    _join(context, server, "first", 111)
    _, second_writer = _join(context, server, "second", 222)

    setup = [p for p in replies(second_writer)
             if p.component == GAME and p.command == NOTIFY_GAME_SETUP]
    assert len(setup) == 1
    roster = [entry["NAME"] for entry in setup[0].decoded["PROS"]]
    assert roster == ["first", "second"]


def test_players_already_in_the_game_hear_about_a_newcomer(context):
    server, _, _ = _game(context)
    first_connection, first_writer = _join(context, server, "first", 111)
    before = len(replies(first_writer))
    _join(context, server, "second", 222)

    arrivals = [p for p in replies(first_writer)[before:]
                if p.component == GAME and p.command == NOTIFY_PLAYER_JOINING]
    assert [p.decoded["PDAT"]["NAME"] for p in arrivals] == ["second"]


def test_removal_is_confirmed_even_when_the_slot_is_already_free(context):
    """The dedicated server needs the confirmation, or the player is stuck.

    A client whose socket dies first has its slot freed on disconnect; the
    server only notices seconds later and asks us to remove it.  Skipping the
    answer because we no longer held the slot left that player on the
    server's roster forever, and every later join was dropped with "player
    already in the game" until the server was restarted.
    """
    server, server_connection, server_writer = _game(context)
    _join(context, server, "first", 111)

    server.release_slot(111)  # what a client disconnect does
    before = len(replies(server_writer))
    request = build(GAME, 0x000B, 9, MessageType.REQUEST,
                    {"GID ": server.game_id, "PID ": 111, "REAS": 8})
    asyncio.run(remove_player(server_connection, request))

    removals = [p for p in replies(server_writer)[before:]
                if p.component == GAME and p.command == NOTIFY_PLAYER_REMOVED]
    assert [p.decoded["PID "] for p in removals] == [111]


def test_a_removal_is_not_relayed_to_the_other_clients(context):
    """Telling the survivors makes this build quit — see _notify_player_removed."""
    server, server_connection, _ = _game(context)
    _join(context, server, "first", 111)
    _, second_writer = _join(context, server, "second", 222)
    before = len(replies(second_writer))

    request = build(GAME, 0x000B, 9, MessageType.REQUEST,
                    {"GID ": server.game_id, "PID ": 111, "REAS": 8})
    asyncio.run(remove_player(server_connection, request))

    assert not [p for p in replies(second_writer)[before:]
                if p.component == GAME and p.command == NOTIFY_PLAYER_REMOVED]


# -- several dedicated servers at once ---------------------------------------

def _server_for(context, title: str, game_id: int, slots: int = 64):
    """A registered server belonging to one game title."""
    connection, _ = make_connection(Role.SERVER, context)
    connection.title = title
    server = GameServer(game_id=game_id, game_name=f"{title}-{game_id}",
                        connection=connection, ready=True, address=Address(),
                        max_players=slots)
    connection.game_server = server
    context.registry.add_server(server)
    return server


def _client(context, title: str, name: str, persona_id: int, wants: int):
    """A client of ``title`` asking to join game ``wants``."""
    connection, writer = make_connection(Role.CLIENT, context)
    connection.title = title
    player = Player(persona_id=persona_id, user_id=persona_id, name=name,
                    session_key=name, address=Address(), connection=connection)
    connection.player = player
    context.registry.add_player(player)
    asyncio.run(join_game(connection, build(GAME, 0x0009, 7, MessageType.REQUEST,
                                            {"GID ": wants})))
    return player, writer


def test_matchmaking_picks_a_server_of_the_client_s_own_title(context):
    """Matchmaking must never cross into the other title's game.

    Careers, stats and stat lists are all per title, and ids are handed out
    across titles, so with an alpha server holding a low id every beta client
    would otherwise land in it and write the wrong career.
    """
    _server_for(context, "alpha", game_id=7)
    beta_ids = {_server_for(context, "beta", game_id=2).game_id,
                _server_for(context, "beta", game_id=3).game_id}

    for run in range(12):
        player, _ = _client(context, "beta", f"p{run}", 200000 + run, wants=MATCHMAKING_GAME_ID)
        assert player.game_id in beta_ids


def test_matchmaking_spreads_players_over_the_servers(context):
    """Picked at random, so joins do not all pile onto the lowest id."""
    ids = {_server_for(context, "beta", game_id=game_id).game_id
           for game_id in (2, 3, 4)}

    landed = {_client(context, "beta", f"p{run}", 200000 + run, wants=MATCHMAKING_GAME_ID)[0].game_id
              for run in range(40)}

    assert landed == ids, "every live server should see players over 40 joins"


def test_matchmaking_skips_a_full_server(context):
    full = _server_for(context, "beta", game_id=2, slots=1)
    free = _server_for(context, "beta", game_id=3)
    full.claim_slot(111)

    player, _ = _client(context, "beta", "patrick", 200001, wants=MATCHMAKING_GAME_ID)

    assert player.game_id == free.game_id


def test_a_game_id_that_is_not_running_is_refused(context):
    """A named game has to be that game: no silent substitution.

    Ids count up and are never reused, so a stale one means the game the
    player wanted is over — putting them in a different one is worse than
    saying so.
    """
    _server_for(context, "beta", game_id=2)

    connection, writer = make_connection(Role.CLIENT, context)
    connection.title = "beta"
    player = Player(persona_id=200001, user_id=200001, name="patrick",
                    session_key="patrick", address=Address(), connection=connection)
    connection.player = player
    context.registry.add_player(player)
    asyncio.run(join_game(connection, build(GAME, 0x0009, 7, MessageType.REQUEST,
                                            {"GID ": 999})))

    assert replies(writer)[0].msg_type == MessageType.ERROR
    assert player.game_id == 0


def test_a_game_id_from_the_other_title_is_refused(context):
    """Naming the alpha game's id from a beta client is not a match."""
    alpha = _server_for(context, "alpha", game_id=2)

    connection, writer = make_connection(Role.CLIENT, context)
    connection.title = "beta"
    player = Player(persona_id=200001, user_id=200001, name="patrick",
                    session_key="patrick", address=Address(), connection=connection)
    connection.player = player
    context.registry.add_player(player)
    asyncio.run(join_game(connection, build(GAME, 0x0009, 7, MessageType.REQUEST,
                                            {"GID ": alpha.game_id})))

    assert replies(writer)[0].msg_type == MessageType.ERROR
    assert player.game_id == 0


def test_joining_a_full_server_is_refused_not_a_crash(context):
    """The last free slot gone is an answer, not an unhandled exception."""
    only = _server_for(context, "beta", game_id=10, slots=1)
    only.claim_slot(111)

    connection, writer = make_connection(Role.CLIENT, context)
    connection.title = "beta"
    player = Player(persona_id=200002, user_id=200002, name="late",
                    session_key="late", address=Address(), connection=connection)
    connection.player = player
    context.registry.add_player(player)
    asyncio.run(join_game(connection, build(GAME, 0x0009, 7, MessageType.REQUEST,
                                            {"GID ": only.game_id})))

    reply = replies(writer)[0]
    assert reply.msg_type == MessageType.ERROR
    assert player.game_id == 0


# --------------------------------------------------------------------------
# which address a joining client is told the game host is at
# --------------------------------------------------------------------------

#: What the dedicated server says about itself at createGame: the address of
#: the interface it bound, which is not necessarily one the player shares
#: with it.
ANNOUNCED = Address(internal_ip=ip_to_int("192.168.1.50"), internal_port=25200,
                    external_ip=ip_to_int("192.168.1.50"), external_port=25200)

#: 198.51.100.0/24 and 203.0.113.0/24 are TEST-NET-2 and TEST-NET-3.  They
#: stand in for real internet addresses here and are deliberately ones that
#: ``ipaddress.IPv4Address.is_private`` gets wrong (it calls both private),
#: so these tests fail if LOCAL_NETWORKS is ever swapped for that property.
REMOTE_PEER = ("198.51.100.7", 5000)


def _announced_host(writer) -> tuple[str, str, int]:
    """``(EXIP, INIP, port)`` from the game setup a client was sent."""
    setup = [p for p in replies(writer)
             if p.component == GAME and p.command == NOTIFY_GAME_SETUP]
    assert len(setup) == 1
    host = setup[0].decoded["GAME"]["HNET"][0].value
    return (int_to_ip(host["EXIP"]["IP  "]),
            int_to_ip(host["INIP"]["IP  "]),
            host["EXIP"]["PORT"])


def test_a_client_is_told_the_address_the_server_reached_us_from(context):
    """Not the one the server announced, which is its own idea of its network.

    Both are the same when everything is on one LAN.  They part company as
    soon as the dedicated server has more than one interface — and the
    announced one is then an address the player may have no route to, while
    the observed one is by definition reachable: the server used it to get
    here, and the player used the same network to get here too.
    """
    server, _, _ = _game(context, game_id=2, address=ANNOUNCED,
                         peer=("10.9.0.4", 5000))

    _, writer = _join(context, server, "player", 111, peer=("10.9.0.7", 5000))

    assert _announced_host(writer) == ("10.9.0.4", "10.9.0.4", 25200)


def test_an_overlay_peer_is_told_the_overlay_address(context):
    """The case the whole rule exists for: a game server on a VPN.

    100.64.0.0/10 is the shared address space Tailscale and Netbird hand
    out.  A server there also has a LAN address, and announcing that one to
    a player on the overlay points them at their own network.
    """
    server, _, _ = _game(context, game_id=2, address=ANNOUNCED,
                         peer=("100.100.5.7", 5000))

    _, writer = _join(context, server, "tailscale", 111, peer=("100.100.5.9", 5000))

    assert _announced_host(writer) == ("100.100.5.7", "100.100.5.7", 25200)


def test_the_pair_is_collapsed_onto_one_address(context):
    """Which of EXIP and INIP this build picks has never been measured here,
    so both are set and the question stops mattering."""
    server, _, _ = _game(context, game_id=2, address=ANNOUNCED,
                         peer=("192.168.1.50", 5000))

    _, writer = _join(context, server, "lan", 111, peer=("192.168.1.51", 5000))

    external, internal, port = _announced_host(writer)
    assert external == internal == "192.168.1.50"
    # The port is the server's, untouched: the second server on a host takes
    # 25202, and gameplay goes straight to it.
    assert port == 25200


def test_a_server_without_a_connection_keeps_what_it_announced():
    """Nothing can be observed about a peer that is not there.

    Such a game is already on its way out of the registry and cannot be
    joined, so this is the type's edge rather than a reachable path — but
    the answer still has to be an address rather than an exception.
    """
    server = GameServer(game_id=2, game_name="Test", address=ANNOUNCED)

    assert _host_address_for(server) == ANNOUNCED


def test_the_dedicated_server_is_not_told_a_rewritten_address(context):
    """The collapse is per joining client, not a rewrite of the game.

    The server describes itself with the address it bound; telling it that
    it lives somewhere else would be a lie it has to act on.
    """
    server, _, server_writer = _game(context, game_id=2, address=ANNOUNCED,
                                     peer=("100.100.5.7", 5000))

    _join(context, server, "tailscale", 111, peer=("100.100.5.9", 5000))

    assert server.address == ANNOUNCED
    assert not [p for p in replies(server_writer)
                if p.component == GAME and p.command == NOTIFY_GAME_SETUP]
