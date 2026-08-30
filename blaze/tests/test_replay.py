"""Replay the captured original session against the new implementation.

``capture-blaze.jsonl`` holds a full recorded session between the real BF3
alpha client / dedicated server and the original Python 2 emulator.  These
tests feed the *recorded requests* to the new handlers and check that every
command is answered and that the answers carry the fields the game reads.

"""

from __future__ import annotations

import asyncio
import json

import pytest
from harness import CAPTURE, make_connection, make_context, replies

from blaze import components  # noqa: F401  (registers handlers)
from blaze.hub import _HANDLERS, Role
from blaze.packet import Packet, PacketStream
from blaze.state import FIRST_GAME_ID


def load_requests(hub: str) -> list[Packet]:
    with open(CAPTURE) as capture:
        records = [json.loads(line) for line in capture]
    data = b"".join(
        bytes.fromhex(record["hex"])
        for record in records
        if record["hub"] == hub and record["dir"] == "c2s" and record["hex"]
    )
    return list(PacketStream().feed(data))


@pytest.mark.parametrize("hub,role", [("client", Role.CLIENT), ("server", Role.SERVER)])
def test_every_recorded_request_is_answered(hub, role, tmp_path):
    """Each request the game sent must produce a reply with a matching id."""
    connection, writer = make_connection(role, make_context(tmp_path))
    for request in load_requests(hub):
        if not connection.alive:
            # A rejected session resume closes the connection; the game then
            # reconnects and logs in again, so continue on a fresh one.
            connection, writer = make_connection(role, make_context(tmp_path))
        writer.sent.clear()
        asyncio.run(connection._dispatch(request))
        answers = replies(writer)
        assert answers, f"{hub}: no reply to {request.component:#06x}/{request.command:#06x}"
        matching = [
            reply for reply in answers
            if reply.msg_id == request.msg_id
            and reply.component == request.component
            and reply.command == request.command
        ]
        assert matching, (
            f"{hub}: {request.component:#06x}/{request.command:#06x} "
            f"(id {request.msg_id}) got no response with a matching id"
        )


@pytest.mark.parametrize("hub,role", [("client", Role.CLIENT), ("server", Role.SERVER)])
def test_every_recorded_command_has_a_handler(hub, role):
    """No request in a real session should fall through to the empty default."""
    missing = {
        (request.component, request.command)
        for request in load_requests(hub)
        if (role, request.component, request.command) not in _HANDLERS
    }
    assert not missing, "unhandled commands: " + ", ".join(
        f"{component:#06x}/{command:#06x}" for component, command in sorted(missing)
    )


def test_client_login_flow_produces_a_session(tmp_path):
    """The recorded client handshake must leave a logged-in player behind."""
    connection, writer = make_connection(Role.CLIENT, make_context(tmp_path))
    for request in load_requests("client"):
        asyncio.run(connection._dispatch(request))
        if request.component == 0x0001 and request.command == 0x0032:
            break
    assert connection.player is not None
    assert connection.player.name == "patrick"  # the token in the capture
    assert len(connection.player.session_key) == 42


def test_server_create_game_registers_a_game(tmp_path):
    """Replaying the dedicated server's handshake must register its game."""
    connection, writer = make_connection(Role.SERVER, make_context(tmp_path))
    for request in load_requests("server"):
        asyncio.run(connection._dispatch(request))
        if request.component == 0x0004 and request.command == 0x000F:
            break
    # The first game gets FIRST_GAME_ID: id 1 is the matchmaking request.
    server = connection.context.registry.server(FIRST_GAME_ID)
    assert server is not None, f"game {FIRST_GAME_ID} was not registered"
    assert server.ready, "game never finalised"
    assert server.game_name == "BF3 Container Server"
    assert server.attributes["level"] == "MP_Subway"
    assert server.address.internal_port == 25200


def _replay_a_round(tmp_path, claimant: int):
    """Replay createGame then the recorded report, with ``claimant`` in a slot.

    The order is the recording's own: the server registers its game first.
    The slot is claimed by hand because a report is only credited to players
    the calling server actually had, and the recording reaches that state
    through the client hub, which this server-side replay does not carry.
    """
    connection, _ = make_connection(Role.SERVER, make_context(tmp_path))
    storage = connection.store  # scoped to the connection's game title
    storage.save_stats(750, [("c_arM16__sw_g", "0.00"), ("c___sa_g", "0.00")])

    requests = load_requests("server")
    create = next(r for r in requests
                  if (r.component, r.command) == (0x0004, 0x0001))
    asyncio.run(connection._dispatch(create))
    assert connection.game_server is not None, "createGame did not register a game"
    connection.game_server.claim_slot(claimant)

    reports = [request for request in requests if request.component == 0x001C]
    assert reports, "capture has no game report"
    asyncio.run(connection._dispatch(reports[0]))
    return dict(storage.stats(750))


def test_the_captured_report_lands_in_the_player_s_stats(tmp_path):
    """Persona 750 is the one the recording credits."""
    stats = _replay_a_round(tmp_path, claimant=750)
    assert float(stats["c_arM16__sw_g"]) == pytest.approx(51.2, rel=1e-3)


def test_a_report_for_someone_elses_player_is_ignored(tmp_path):
    """A server may only credit personas that were in its own game.

    The ids in a report are the caller's own claim, so without this one
    report rewrites any career on the box — persona ids come from the name,
    so the target need never have logged in.
    """
    stats = _replay_a_round(tmp_path, claimant=999)   # somebody else entirely
    assert float(stats["c_arM16__sw_g"]) == 0.0


@pytest.mark.parametrize("hub,role", [("client", Role.CLIENT), ("server", Role.SERVER)])
def test_title_is_learned_from_the_handshake(hub, role, tmp_path):
    """The capture is an Alpha Trial session, so both peers must land there."""
    connection, _ = make_connection(role, make_context(tmp_path))
    pre_auth = next(request for request in load_requests(hub)
                    if request.component == 0x0009 and request.command == 0x0007)
    asyncio.run(connection._dispatch(pre_auth))
    assert connection.title == "alpha"
    assert connection.store.title == "alpha"


def test_a_dedicated_server_on_the_client_port_is_recognised(tmp_path):
    """The beta's server dials the client hub; it must still be a server.

    Its .bat sets ``-blazeip <ip>:10041``, so the peer's own hello decides
    the role, not the port it arrived on.
    """
    connection, _ = make_connection(Role.CLIENT, make_context(tmp_path))
    pre_auth = next(request for request in load_requests("server")
                    if request.component == 0x0009 and request.command == 0x0007)
    asyncio.run(connection._dispatch(pre_auth))
    assert connection.role is Role.SERVER

    # ...and the server-only commands now reach their handlers.
    login = next(request for request in load_requests("server")
                 if request.component == 0x0001 and request.command == 0x0028)
    asyncio.run(connection._dispatch(login))
    assert connection.player is not None
    assert connection.player.name == "bf3-server-pc"


def test_a_client_on_the_server_port_is_recognised(tmp_path):
    connection, _ = make_connection(Role.SERVER, make_context(tmp_path))
    pre_auth = next(request for request in load_requests("client")
                    if request.component == 0x0009 and request.command == 0x0007)
    asyncio.run(connection._dispatch(pre_auth))
    assert connection.role is Role.CLIENT
