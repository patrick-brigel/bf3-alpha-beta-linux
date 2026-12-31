"""Authentication component (0x0001).

Clients arrive with a login token instead of credentials (the game is
launched with ``-loginToken <name>``), and dedicated servers log in as the
fixed ``bf3-server-pc`` persona.  No passwords are involved anywhere.
"""

from __future__ import annotations

import json
import logging
import secrets
import string

from ..hub import BlazeConnection, Role, handles
from ..packet import Component, Packet, build
from ..state import SERVER_PERSONA_ID, SERVER_PERSONA_NAME, Address, Player, ip_to_int
from ..tdf import Struct
from .usersessions import notify_user_added, notify_user_updated

log = logging.getLogger(__name__)

AUTH = Component.AUTHENTICATION

SERVER_MAIL = "bf3.server.pc@ea.com"
#: A fixed "last login" timestamp; the client only displays it.
SERVER_LAST_LOGIN = 1403663841

_ALPHABET = string.ascii_uppercase + string.digits


def new_session_key() -> str:
    """A session key, from the CSPRNG.

    ``random`` is a Mersenne Twister: its output is reproducible from enough
    observed values.  This key is the only thing guarding
    ``UserSessions.resumeSession``, which will hand a connection somebody
    else's identity, so it has to come from somewhere unpredictable.
    """
    return "".join(secrets.choice(_ALPHABET) for _ in range(42))


def _persona_details(persona_id: int, name: str, status: int = 0,
                     last: int = 0) -> Struct:
    return Struct({
        "DSNM": name,
        "LAST": last,
        "PID ": persona_id,
        "STAS": status,
        "XREF": 0,
        "XTYP": 0,
    })


# --------------------------------------------------------------------------
# client: silent login with a token
# --------------------------------------------------------------------------

@handles(Role.CLIENT, AUTH, 0x0032, "Auth.silentLogin")
async def silent_login(connection: BlazeConnection, packet: Packet) -> None:
    body = packet.decoded
    token = str(body.get("AUTH", "")).strip()
    if not token:
        log.warning("client from %s sent an empty login token", connection.peer_ip)
        connection.fail(packet, 0x000B)
        connection.close()
        return

    # Creating an account writes several hundred stat rows that nothing ever
    # collects, so a name nobody has used before is rate limited by address.
    # An existing name is always allowed through: the limit is on growth, not
    # on playing.
    known = connection.store.account_exists(token)
    if not known and not connection.context.registry.may_create_account(
            connection.peer_ip):
        log.warning("refusing a new account for %r: %s has created too many "
                    "recently", token, connection.peer_ip)
        connection.fail(packet, 0x000B)
        connection.close()
        return

    account = connection.store.login(token)
    earlier = connection.context.registry.player(account.persona_id)
    if earlier is not None and earlier.connection not in (None, connection):
        # One name is one player.  Left in place, the earlier session would
        # free this one's slot when it ends.
        log.warning("%r logged in again from %s; closing the session from %s. "
                    "Two people need two names.", account.name,
                    connection.peer_label, earlier.connection.peer_label)
        earlier.connection.release_player()
        earlier.connection.close()
    player = Player(
        persona_id=account.persona_id,
        user_id=account.persona_id,
        name=account.name,
        session_key=new_session_key(),
        address=Address(external_ip=ip_to_int(connection.peer_ip)),
        connection=connection,
    )
    connection.player = player
    connection.context.registry.add_player(player)

    connection.send(build(AUTH, 0x0032, packet.msg_id, values={
        "AGUP": 0,
        "LDHT": "",
        "NTOS": 0,
        "PCTK": "LoginKey_1337",
        "PRIV": "",
        "SESS": Struct({
            "BUID": player.persona_id,
            "FRST": 0,
            "KEY ": player.session_key,
            "LLOG": 0,
            "MAIL": player.name,
            "PDTL": _persona_details(player.persona_id, player.name),
            "UID ": player.user_id,
        }),
        "SPAM": 0,
        "THST": "",
        "TSUI": "",
        "TURI": "",
    }))
    notify_user_added(connection, player.persona_id, player.user_id, player.name)
    notify_user_updated(connection, player.persona_id)


# --------------------------------------------------------------------------
# dedicated server: login + persona login
# --------------------------------------------------------------------------

@handles(Role.SERVER, AUTH, 0x0028, "Auth.login")
async def login(connection: BlazeConnection, packet: Packet) -> None:
    player = Player(
        persona_id=SERVER_PERSONA_ID,
        user_id=SERVER_PERSONA_ID,
        name=SERVER_PERSONA_NAME,
        session_key=new_session_key(),
        address=Address(external_ip=ip_to_int(connection.peer_ip)),
        connection=connection,
    )
    connection.player = player
    connection.send(build(AUTH, 0x0028, packet.msg_id, values={
        "LDHT": "",
        "NTOS": 0,
        "PCTK": "LoginKey_1337.",
        "PLST": [_persona_details(SERVER_PERSONA_ID, SERVER_PERSONA_NAME,
                                 status=2, last=SERVER_LAST_LOGIN)],
        "PRIV": "",
        "SKEY": player.session_key,
        "SPAM": 1,
        "THST": "",
        "TSUI": "",
        "TURI": "",
        "UID ": SERVER_PERSONA_ID,
    }))


@handles(Role.SERVER, AUTH, 0x006E, "Auth.loginPersona")
async def login_persona(connection: BlazeConnection, packet: Packet) -> None:
    name = packet.decoded.get("PNAM", SERVER_PERSONA_NAME)
    player = connection.player
    if player is None:  # a persona login without a preceding login
        player = Player(persona_id=SERVER_PERSONA_ID, user_id=SERVER_PERSONA_ID,
                        name=name, session_key=new_session_key(),
                        connection=connection)
        connection.player = player
    player.name = name
    log.info("dedicated server logged in from %s: persona=%r id=%d title=%s",
             connection.peer_label, name, SERVER_PERSONA_ID, connection.title)

    connection.send(build(AUTH, 0x006E, packet.msg_id, values={
        "BUID": player.persona_id,
        "FRST": 0,
        "KEY ": player.session_key,
        "LLOG": SERVER_LAST_LOGIN,
        "MAIL": SERVER_MAIL,
        "PDTL": _persona_details(player.persona_id, player.name, status=2,
                                 last=SERVER_LAST_LOGIN),
        "UID ": player.user_id,
    }))
    notify_user_updated(connection, player.persona_id)
    notify_user_added(connection, player.persona_id, player.user_id, player.name)


@handles(Role.SERVER, AUTH, 0x001D, "Auth.listUserEntitlements2")
async def list_user_entitlements(connection: BlazeConnection, packet: Packet) -> None:
    """Hand back the entitlement list (DLC ownership) if one is configured."""
    if packet.decoded.get("ETAG", ""):
        connection.ack(packet)
        return

    entitlements: list[Struct] = []
    source = connection.context.config.data_dir / "global_entitlements.json"
    if source.exists():
        try:
            records = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            log.warning("could not read %s; sending no entitlements", source)
            records = []
        for record in records:
            entitlements.append(Struct({
                "DEVI": "", "GDAY": "",
                "GNAM": record.get("GroupName", ""),
                "ID  ": 1, "ISCO": 0, "PID ": 0, "PJID": "", "PRCA": 2,
                "PRID": record.get("PRID", ""),
                "STAT": 1, "STRC": 0,
                "TAG ": record.get("TAG", ""),
                "TDAY": "",
                "TYPE": record.get("Type", 0),
                "UCNT": 0, "VER ": 0,
            }))
    values = {"NLST": entitlements} if entitlements else {}
    connection.send(build(AUTH, 0x001D, packet.msg_id, values=values))
