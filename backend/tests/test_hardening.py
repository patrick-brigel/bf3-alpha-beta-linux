"""The checks that stand between a LAN backend and a hostile peer.

Each test here pins one thing a peer must *not* be able to do. They are
grouped by the trust boundary they defend rather than by module, because
that is how they were found: the interesting failures were all cases where
something arriving off the wire was believed without being checked.
"""

from __future__ import annotations

import asyncio
import math

import pytest
from harness import make_connection, make_context, make_game_server, replies

from blaze import components  # noqa: F401  (registers handlers)
from blaze.components.authentication import silent_login
from blaze.components.game import remove_player
from blaze.components.gamereporting import (
    MAX_STAT_MAGNITUDE,
    submit_end_game_report,
)
from blaze.components.stats import MAX_REQUESTED_PERSONAS, get_stats_by_group
from blaze.components.util import pre_auth
from blaze.hub import Role, role_for
from blaze.packet import Component, MessageType, build
from blaze.state import (
    MAX_NEW_ACCOUNTS_PER_ADDRESS,
    Address,
    Player,
    for_log,
    is_local_ip,
)
from blaze.storage import DEFAULT_TITLE, title_for_service
from blaze.tdf import Variable

GAME = Component.GAME_MANAGER
UTIL = Component.UTIL
STATS = Component.STATS
REPORTING = Component.GAME_REPORTING

LOCAL = ("192.168.1.50", 4000)
REMOTE = ("198.51.100.7", 4000)


@pytest.fixture()
def context(tmp_path):
    return make_context(tmp_path)


def _hello(context, peer, caller="bf3 server"):
    """Run PreAuth for a peer that calls itself ``caller``."""
    connection, _ = make_connection(Role.CLIENT, context, peer=peer)
    packet = build(UTIL, 0x0007, 1, MessageType.REQUEST, {
        "CDAT": {"SVCN": "battlefield-3-pc-beta"},
        "CINF": {"CLNT": caller},
    })
    asyncio.run(pre_auth(connection, packet))
    return connection


# --------------------------------------------------------------------------
# who is allowed to be a dedicated server
# --------------------------------------------------------------------------

def test_a_remote_peer_cannot_call_itself_a_dedicated_server(context):
    """The server role carries every handler that writes a career.

    The hello is the peer's own claim, so honouring it from anywhere would
    let a stranger create games, remove players and submit round reports
    without an account and without ever joining anything.
    """
    connection = _hello(context, REMOTE)
    assert connection.role is Role.CLIENT


def test_a_local_peer_still_becomes_a_dedicated_server(context):
    """The beta's server dials the client hub, so the upgrade has to survive.

    Its .bat points at :10041 and it needs the server-side handlers, which
    is why the port cannot simply decide the role.
    """
    connection = _hello(context, LOCAL)
    assert connection.role is Role.SERVER


def test_an_overlay_peer_may_be_a_dedicated_server(context):
    """An overlay VPN is how a game server that is not on your LAN joins it.

    Those addresses are the shared space Tailscale and Netbird hand out, and
    is_local_ip counts them as ours.  There is no list of public addresses
    to widen the rule with instead: this is what replaces it.
    """
    assert _hello(context, ("100.100.5.7", 5000)).role is Role.SERVER


def test_giving_up_the_server_role_is_allowed_from_anywhere(context):
    """Demotion only ever removes capability, so it needs no gate."""
    connection, _ = make_connection(Role.SERVER, context, peer=REMOTE)
    packet = build(UTIL, 0x0007, 1, MessageType.REQUEST,
                   {"CINF": {"CLNT": "bf3 client"}})
    asyncio.run(pre_auth(connection, packet))
    assert connection.role is Role.CLIENT


# --------------------------------------------------------------------------
# what a round report may write
# --------------------------------------------------------------------------

def _reporting_server(context, game_id=2):
    connection, server, _ = make_game_server(context, game_id, peer=LOCAL)
    return connection, server


def _report(connection, stats, persona_id=777):
    # RPRT.GAME is a "variable" holding one tagged struct, and PLYR lives
    # inside it — the shape the recorded end-of-round report actually has.
    packet = build(REPORTING, 0x0065, 5, MessageType.REQUEST, {
        "RPRT": {"GAME": Variable(1, "REPT",
                                  {"PLYR": {persona_id: {"STAT": stats}}})},
    })
    asyncio.run(submit_end_game_report(connection, packet))


def test_a_report_only_credits_players_this_server_had(context):
    """Persona ids come from the packet, and ids are derived from names.

    Without the membership check one report rewrites any career on the box,
    for someone who need never have logged in.
    """
    connection, server = _reporting_server(context)
    connection.store.save_stats(777, [("sc_assault", "0.00")])

    _report(connection, {"sc_assault": 500})
    assert float(dict(connection.store.stats(777))["sc_assault"]) == 0.0

    server.claim_slot(777)
    _report(connection, {"sc_assault": 500})
    assert float(dict(connection.store.stats(777))["sc_assault"]) == 500.0


def test_a_player_who_already_left_is_still_credited(context):
    """Slots are freed on leaving, but the round report arrives afterwards.

    Checking "is in the game" instead of "was ever in the game" would throw
    away the stats of everyone who quit before the round ended.
    """
    connection, server = _reporting_server(context)
    connection.store.save_stats(777, [("sc_assault", "0.00")])
    server.claim_slot(777)
    server.release_slot(777)

    _report(connection, {"sc_assault": 250})
    assert float(dict(connection.store.stats(777))["sc_assault"]) == 250.0


# inf and nan travel as TDF floats; an enormous magnitude cannot (float32
# will not hold 1e300, so the wire format refuses it before we do) and
# arrives as an integer instead, which is what the big value here stands for.
@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan, 10 ** 15])
def test_values_that_are_not_real_numbers_are_dropped(context, value):
    """Counters are added to a career, so one absurd value is permanent."""
    connection, server = _reporting_server(context)
    server.claim_slot(777)
    connection.store.save_stats(777, [("sc_assault", "0.00")])

    _report(connection, {"sc_assault": value})

    stored = float(dict(connection.store.stats(777))["sc_assault"])
    assert stored == 0.0
    assert math.isfinite(stored)


def test_a_value_inside_the_range_still_lands(context):
    connection, server = _reporting_server(context)
    server.claim_slot(777)
    connection.store.save_stats(777, [("sc_assault", "0.00")])

    _report(connection, {"sc_assault": MAX_STAT_MAGNITUDE / 2})

    assert float(dict(connection.store.stats(777))["sc_assault"]) > 0


def test_a_reported_name_that_is_not_a_stat_name_is_dropped(context):
    """Reported names are written to the title's template and served forever."""
    connection, server = _reporting_server(context)
    server.claim_slot(777)

    _report(connection, {"../../escape": 1, "with space": 1, "x" * 200: 1,
                         "sc_assault": 5})

    names = dict(connection.store.stats(777))
    assert "sc_assault" in names
    assert not [n for n in names if not n.replace("_", "").isalnum()]


# --------------------------------------------------------------------------
# reaching into somebody else's game
# --------------------------------------------------------------------------

def test_one_server_cannot_remove_a_player_from_another_s_game(context):
    """It never released the victim's real slot, only cleared their game id.

    The victim's own disconnect then could not find the game whose slot to
    free, so the slot leaked for as long as that game ran.
    """
    victim_conn, victim_server = _reporting_server(context, game_id=2)
    attacker_conn, _ = _reporting_server(context, game_id=3)

    victim = Player(persona_id=555, user_id=555, name="victim", session_key="k",
                    address=Address(), connection=victim_conn)
    context.registry.add_player(victim)
    victim.slot = victim_server.claim_slot(555)
    victim.game_id = victim_server.game_id

    asyncio.run(remove_player(attacker_conn, build(
        GAME, 0x000B, 9, MessageType.REQUEST, {"PID ": 555})))

    assert victim.game_id == victim_server.game_id
    assert victim.slot != 0
    assert victim_server.slots == {1: 555}


# --------------------------------------------------------------------------
# amplification and namespace
# --------------------------------------------------------------------------

def test_a_stats_request_cannot_ask_about_unlimited_players(context):
    """The reply carries the whole stat list per persona — roughly 700 values.

    One small packet naming a thousand ids used to answer with megabytes.
    """
    connection, writer = make_connection(Role.CLIENT, context, peer=REMOTE)
    asked = list(range(200000, 200000 + MAX_REQUESTED_PERSONAS * 4))
    asyncio.run(get_stats_by_group(connection, build(
        STATS, 0x0010, 3, MessageType.REQUEST, {"EID ": asked})))

    notifications = [p for p in replies(writer)
                     if p.component == STATS and p.command == 0x0032]
    assert len(notifications) == 1
    rows = notifications[0].decoded["STS "]["STAT"]
    assert len(rows) == MAX_REQUESTED_PERSONAS


def test_a_peer_cannot_claim_the_shared_fallback_stat_list():
    """Titles without their own list fall back to 'default'.

    A peer that could be titled 'default' would write into the shipped
    reference data, and every other title would inherit the additions.
    """
    assert title_for_service("default") == DEFAULT_TITLE
    assert title_for_service("DEFAULT") == DEFAULT_TITLE
    assert title_for_service("battlefield-3-pc-beta") == "beta"


@pytest.mark.parametrize("name,expected", [
    ("../../etc", "etc"),
    ("/etc/passwd", "etc-passwd"),
    ("..", DEFAULT_TITLE),
    ("", DEFAULT_TITLE),
])
def test_no_service_name_escapes_the_stats_directory(name, expected):
    """Every non-alphanumeric character becomes a dash, so no separator
    survives into a path. Pinned because the slug is what makes the title
    safe to use as a directory name."""
    assert title_for_service(name) == expected


# --------------------------------------------------------------------------
# logging
# --------------------------------------------------------------------------

def test_a_peer_cannot_forge_log_lines_through_its_own_name():
    """A newline in a client name would begin what reads as a new record."""
    forged = for_log("bf3\r\nINFO blaze.auth: ADMIN logged in")
    assert "\n" not in forged and "\r" not in forged
    assert for_log("\x1b[31mred") .startswith("?[31m")
    assert len(for_log("x" * 500)) < 100
    assert for_log("bf3 server") == "bf3 server"


# --------------------------------------------------------------------------
# how fast the database can be made to grow
# --------------------------------------------------------------------------

def test_one_address_cannot_mint_unlimited_accounts(context):
    """A name nobody has used seeds several hundred stat rows, kept forever.

    Connect, log in with a fresh name, disconnect, repeat: a few seconds of
    that is megabytes of database and it is never collected.
    """
    created = 0
    for index in range(MAX_NEW_ACCOUNTS_PER_ADDRESS * 2):
        connection, _ = make_connection(Role.CLIENT, context, peer=REMOTE)
        asyncio.run(silent_login(connection, build(
            Component.AUTHENTICATION, 0x0032, 1, MessageType.REQUEST,
            {"AUTH": f"throwaway-{index}"})))
        if connection.player is not None:
            created += 1
    assert created == MAX_NEW_ACCOUNTS_PER_ADDRESS


def test_a_returning_player_is_never_turned_away(context):
    """The limit is on growth, not on playing: an existing name always works."""
    def login(name):
        connection, _ = make_connection(Role.CLIENT, context, peer=REMOTE)
        asyncio.run(silent_login(connection, build(
            Component.AUTHENTICATION, 0x0032, 1, MessageType.REQUEST,
            {"AUTH": name})))
        return connection.player

    assert login("patrick") is not None
    for index in range(MAX_NEW_ACCOUNTS_PER_ADDRESS * 2):
        login(f"throwaway-{index}")          # burn the allowance
    assert login("patrick") is not None, "an existing player was locked out"


# --------------------------------------------------------------------------
# the port is a claim too
# --------------------------------------------------------------------------

@pytest.mark.parametrize("peer_ip,expected", [
    ("192.168.1.50", Role.SERVER),          # the dedicated server, as always
    ("127.0.0.1", Role.SERVER),
    ("100.100.5.7", Role.SERVER),           # over an overlay VPN
    ("198.51.100.7", Role.CLIENT),          # the internet
    ("::ffff:198.51.100.7", Role.CLIENT),   # the same, dual-stack
    ("", Role.CLIENT),                      # unknown: no privilege
])
def test_the_server_port_only_grants_the_server_role_locally(peer_ip, expected):
    """Gating preAuth's string claim was not enough on its own.

    The server hub stamps Role.SERVER on everything it accepts, so a peer
    that simply connected to that port skipped the preAuth check entirely.
    There is no list of addresses that widens this: a game server that is
    not on your network joins your overlay, which lands it in one of the
    ranges above.
    """
    assert role_for(Role.SERVER, peer_ip) is expected


def test_the_client_port_is_never_upgraded_by_this_check():
    assert role_for(Role.CLIENT, "192.168.1.50") is Role.CLIENT
    assert role_for(Role.CLIENT, "198.51.100.7") is Role.CLIENT


@pytest.mark.parametrize("address,local", [
    ("192.168.1.50", True), ("10.0.0.5", True), ("127.0.0.1", True),
    ("100.100.5.7", True), ("::1", True), ("fd00::1", True), ("fe80::1", True),
    ("::ffff:192.168.1.50", True),
    ("198.51.100.7", False), ("8.8.8.8", False), ("2001:db8::1", False),
    # A public address in IPv4-mapped form: judged on what it carries, not on
    # being IPv6. Binding dual-stack makes every peer arrive like this.
    ("::ffff:198.51.100.7", False),
    # Unparseable must not mean trusted — the answer grants a privilege.
    ("?", False), ("", False), ("not-an-address", False),
])
def test_local_means_a_network_the_dedicated_server_could_be_on(address, local):
    assert is_local_ip(address) is local
