"""Stopping the backend with ^C, without losing the bookkeeping.

Closing a listener stops new peers arriving; it does not touch the tasks
already serving one.  Those end by recording the player's leave and the
game's end, so the database has to outlive them — closing it first left the
stop printing a traceback per connected peer and losing both writes.
"""

from __future__ import annotations

import asyncio
import logging

from blaze.hub import Role
from blaze.state import GameServer, Player
from harness import make_context


def _connected_game(context, title="alpha"):
    """A recorded game with one player in it, as storage sees it."""
    storage = context.storage
    game_row = storage.start_game(title, 61, name="Test", level="MP_Subway",
                                  mode="RushLarge0", max_players=32,
                                  host="127.0.0.1")
    storage.record_join(title, game_row, 15228897, slot=1)
    return game_row


async def _await_live(context, count, timeout=2.0):
    """Wait until ``count`` connections have registered themselves."""
    deadline = asyncio.get_running_loop().time() + timeout
    while len(context._live) < count:
        assert asyncio.get_running_loop().time() < deadline, "peer never arrived"
        await asyncio.sleep(0.01)
    return list(context._live)


def test_shutdown_records_leave_and_end_before_the_database_closes(tmp_path):
    """The regression: both writes land, and neither raises."""

    async def scenario():
        context = make_context(tmp_path)
        storage = context.storage
        game_row = _connected_game(context)

        listener = await context.start(Role.SERVER, 0)
        port = listener.sockets[0].getsockname()[1]
        peers = [await asyncio.open_connection("127.0.0.1", port) for _ in range(2)]
        server_side, client_side = await _await_live(context, 2)

        # One connection is the dedicated server holding the game, the other
        # the player in it — the two that tracebacked on ^C.
        game = GameServer(game_id=61, game_name="Test", connection=server_side,
                          record_id=game_row)
        game.claim_slot(15228897)
        context.registry.add_server(game)
        server_side.game_server = game

        player = Player(persona_id=15228897, user_id=15228897, name="patrick",
                        session_key="s", connection=client_side, game_id=61)
        context.registry.add_player(player)
        client_side.player = player

        listener.close()
        await context.shutdown()
        storage.close_open_games("still open at shutdown")

        row = storage.db.execute("SELECT ended_at FROM games WHERE id = ?",
                                 (game_row,)).fetchone()
        left = storage.db.execute(
            "SELECT left_at FROM game_players WHERE game_row = ? AND persona_id = ?",
            (game_row, 15228897)).fetchone()
        storage.close()
        for _, writer in peers:
            writer.close()
        return row["ended_at"], left["left_at"]

    ended_at, left_at = asyncio.run(scenario())
    assert ended_at is not None, "the game was never marked ended"
    assert left_at is not None, "the player's leave was never recorded"


def test_shutdown_leaves_nothing_live(tmp_path):
    async def scenario():
        context = make_context(tmp_path)
        listener = await context.start(Role.CLIENT, 0)
        port = listener.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await _await_live(context, 1)
        listener.close()
        await context.shutdown()
        remaining = len(context._live)
        context.storage.close()
        writer.close()
        return remaining

    assert asyncio.run(scenario()) == 0


def test_disconnect_on_a_closed_database_logs_instead_of_raising(tmp_path, caplog):
    """Belt and braces: teardown must never replace the reason a peer left.

    Raising here is what turned a CancelledError from the stop into
    "unhandled exception during asyncio.run() shutdown".
    """
    from harness import make_connection

    context = make_context(tmp_path)
    game_row = _connected_game(context)
    connection, _ = make_connection(Role.SERVER, context)
    connection.game_server = GameServer(game_id=61, connection=connection,
                                        record_id=game_row)
    context.registry.add_server(connection.game_server)

    context.storage.close()
    with caplog.at_level(logging.ERROR):
        connection._on_disconnect()  # must not raise
    assert "recording the disconnect" in caplog.text
