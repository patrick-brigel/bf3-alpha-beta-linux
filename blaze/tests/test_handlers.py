"""Every registered handler must answer.

The recorded session covers the commands BF3 actually sends during a normal
round, which is most of them but not all: a dozen handlers were written from
the protocol rather than from traffic and had never been run at all.  That is
worse than not having them, because dispatch answers an unknown command with
an empty success, while a handler that raises answers with an error.

So rather than a test per command, this walks the registry.  A handler added
later is covered the day it is registered.
"""

from __future__ import annotations

import asyncio

import pytest
from harness import FakeWriter, make_connection, make_context, replies

from blaze import components  # noqa: F401  (registers handlers)
from blaze.hub import _HANDLERS, BlazeConnection, Role, command_name
from blaze.packet import MessageType, Packet
from blaze.state import Address, GameServer, Player


def _populated(tmp_path, role: Role) -> tuple[BlazeConnection, FakeWriter]:
    """A connection that already has a player and a game, as handlers expect."""
    context = make_context(tmp_path)
    connection, writer = make_connection(role, context)
    player = Player(persona_id=4242, user_id=4242, name="tester",
                    session_key="key", address=Address(), connection=connection)
    connection.player = player
    context.registry.add_player(player)
    server = GameServer(game_id=1, game_name="Test", connection=connection,
                        ready=True, address=Address())
    connection.game_server = server
    context.registry.add_server(server)
    return connection, writer


@pytest.mark.parametrize(
    "key", sorted(_HANDLERS, key=lambda k: (k[0].value, k[1], k[2])),
    ids=lambda key: f"{key[0].value}:{command_name(key[1], key[2])}")
def test_handler_answers_an_empty_request(key, tmp_path):
    role, component, command = key
    connection, writer = _populated(tmp_path, role)
    request = Packet(component=component, command=command, msg_id=77,
                     msg_type=MessageType.REQUEST)

    asyncio.run(_HANDLERS[key](connection, request))

    answers = [p for p in replies(writer)
               if p.component == component and p.command == command
               and p.msg_id == 77]
    assert answers, f"{command_name(component, command)} answered nothing"


def test_user_settings_survive_a_round_trip_through_the_handlers(tmp_path):
    """userSettingsSave/Load are a pair the recorded session never exercises."""
    from blaze.components.util import user_settings_load, user_settings_save
    from blaze.packet import Component, build

    connection, writer = _populated(tmp_path, Role.CLIENT)
    save = build(Component.UTIL, 0x000B, 1, MessageType.REQUEST,
                 {"DATA": "video=1", "KEY ": "cust"})
    asyncio.run(user_settings_save(connection, save))

    load = build(Component.UTIL, 0x000A, 2, MessageType.REQUEST, {"KEY ": "cust"})
    asyncio.run(user_settings_load(connection, load))

    loaded = [p for p in replies(writer)
              if p.component == Component.UTIL and p.command == 0x000A]
    assert loaded and loaded[-1].decoded["DATA"] == "video=1"
