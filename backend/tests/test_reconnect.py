"""One player on two connections: a reconnect, or the same name twice."""

from __future__ import annotations

import asyncio

import pytest
from harness import make_connection, make_context, make_game_server

from blaze import components  # noqa: F401  (registers handlers)
from blaze.components.authentication import silent_login
from blaze.components.game import join_game
from blaze.components.usersessions import resume_session
from blaze.hub import Role
from blaze.packet import Component, MessageType, build


@pytest.fixture()
def context(tmp_path):
    return make_context(tmp_path)


def _request(component, command, values):
    return build(component, command, 7, MessageType.REQUEST, values)


def _login(context, name: str, peer: str):
    connection, _ = make_connection(Role.CLIENT, context, peer=(peer, 3659))
    asyncio.run(silent_login(connection, _request(
        Component.AUTHENTICATION, 0x0032, {"AUTH": name})))
    return connection


def _join(connection, game_id: int):
    asyncio.run(join_game(connection, _request(
        Component.GAME_MANAGER, 0x0009, {"GID ": game_id})))


def test_the_same_name_from_a_second_machine_takes_over(context):
    """Two machines with one hostname and username are one player to us."""
    _, server, _ = make_game_server(context)
    first = _login(context, "deck@steamdeck", "192.168.1.10")
    _join(first, server.game_id)

    second = _login(context, "deck@steamdeck", "192.168.1.11")
    assert not first.alive
    assert not server.slots
    _join(second, server.game_id)

    first._on_disconnect()  # the first one's socket closes only now
    assert list(server.slots.values()) == [second.player.persona_id]
    assert context.registry.player(second.player.persona_id) is second.player


def test_a_resumed_session_outlives_the_connection_it_left(context):
    _, server, _ = make_game_server(context)
    old = _login(context, "patrick@thinkpad", "192.168.1.10")
    player = old.player
    _join(old, server.game_id)

    new, _ = make_connection(Role.CLIENT, context, peer=("192.168.1.10", 3660))
    asyncio.run(resume_session(new, _request(
        Component.USER_SESSIONS, 0x0023, {"SKEY": player.session_key})))
    old._on_disconnect()

    assert context.registry.player(player.persona_id) is player
    assert player.online
    assert list(server.slots.values()) == [player.persona_id]

    new._on_disconnect()
    assert context.registry.player(player.persona_id) is None
    assert not server.slots
