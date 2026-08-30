"""Util component (0x0009): handshake, config, ping, user settings."""

from __future__ import annotations

import logging
import time

from ..hub import BlazeConnection, Role, handles, may_be_dedicated_server
from ..packet import Component, Packet, build
from ..state import LOCALE_EN_US, SERVER_PERSONA_ID, for_log, locale_name
from ..storage import title_for_service
from ..tdf import Struct

log = logging.getLogger(__name__)

UTIL = Component.UTIL

#: Component ids the backend claims to implement, echoed back at PreAuth.
CLIENT_COMPONENT_IDS = [1, 25, 4, 27, 28, 6, 7, 9, 10, 11,
                        30720, 30721, 30722, 30723, 20, 30725, 30726, 2000]
SERVER_COMPONENT_IDS = [1, 25, 4, 27, 28, 6, 7, 9, 10, 63490, 11,
                        30720, 30721, 30722, 30723, 20, 30725, 30726, 2000]

CONNECTION_CONFIG = {
    "connIdleTimeout": "90s",
    "defaultRequestTimeout": "80s",
    "pingPeriod": "20s",
    "voipHeadsetUpdateRate": "1000",
    "xlspConnectionIdleTimeout": "300",
}

#: Countries the telemetry service claims not to serve.  BF3 only checks
#: whether its own locale is absent, so the list is passed through verbatim.
TELEMETRY_DISABLED_COUNTRIES = (
    "AD,AF,AG,AI,AL,AM,AN,AO,AQ,AR,AS,AW,AX,AZ,BA,BB,BD,BF,BH,BI,BJ,BM,BN,BO,"
    "BR,BS,BT,BV,BW,BY,BZ,CC,CD,CF,CG,CI,CK,CL,CM,CN,CO,CR,CU,CV,CX,DJ,DM,DO,"
    "DZ,EC,EG,EH,ER,ET,FJ,FK,FM,FO,GA,GD,GE,GF,GG,GH,GI,GL,GM,GN,GP,GQ,GS,GT,"
    "GU,GW,GY,HM,HN,HT,ID,IL,IM,IN,IO,IQ,IR,IS,JE,JM,JO,KE,KG,KH,KI,KM,KN,KP,"
    "KR,KW,KY,KZ,LA,LB,LC,LI,LK,LR,LS,LY,MA,MC,MD,ME,MG,MH,ML,MM,MN,MO,MP,MQ,"
    "MR,MS,MU,MV,MW,MY,MZ,NA,NC,NE,NF,NG,NI,NP,NR,NU,OM,PA,PE,PF,PG,PH,PK,PM,"
    "PN,PS,PW,PY,QA,RE,RS,RW,SA,SB,SC,SD,SG,SH,SJ,SL,SM,SN,SO,SR,ST,SV,SY,SZ,"
    "TC,TD,TF,TG,TH,TJ,TK,TL,TM,TN,TO,TT,TV,TZ,UA,UG,UM,UY,UZ,VA,VC,VE,VG,VN,"
    "VU,WF,WS,YE,YT,ZM,ZW,ZZ"
)

#: Opaque telemetry keys, copied verbatim from a real session.  BF3 only
#: passes them to its telemetry client, which never gets to use them here —
#: but their exact bytes matter: a different length stalls the handshake.
TELEMETRY_KEY = bytes.fromhex(
    "5ee28093c3a2c3abc3b4c380e2809cc2adc2afc3b9c3bac2b7c2a0c2a4c5bec3afc3a9c3b6c391cb86c2b3c2b6c2a6c38bc2b9c3a5c3a4c399c2abc2a6c2aee280b9c2b8c3a3c398c388e280b0c2a6c2a7c592c593c2bac3aec3a0c391c383c3a6c28dc29dc3a1c3a4c3a8c2a1c2a6e280a0e280b9e28099c2b0c3a0c380c281c692e280a0c592cb9cc2b0c3a2c39ce28098c2b3e280a0c5bdcb9cc2b6c384c2b1c281c2b7c3ace280b9c2b1c3a1c3a8c391c3a3c396c38cc399c2b4c3a5c398e28098c3abc2b2c2a6e280b9c2b8c3a3c398c384c2a1c2a3c2a6c38dc5a1c2b9c3aec398c2a1e2809ce280a0c38bc2b2c3aec2aac38dc392e282ace282ac"
)
TELEMETRY_KEY_SERVER = bytes.fromhex(
    "5ec2bac2bbc386c5a1c2bdc397c3bec3a0e280a6c3b2e28094c2a5c39dc2bcc39be28099e280a0c29de280b0c2b3c2b6c2a6c38bc2b9c3a5c3a4c399c2abc2a6c2aee280b9c2b8c3a3c398c2b0c2a1e2809ae280a0c592cb9cc2b0c3a0c380c281c692c2a6c38ce280bac2b2c3a6c3a0c281c3a3c386cb9ce28093c3b0c386c2bde28098e28093c592c29dc2bac3acc38ae284a2c38bc396c592e280bac2b2c2adc3a6c2b4c281c2b7c592c38bcb9cc2b4c3a4c394c2a9e2809cc3a7c28de280bac2b4c3a2c2b0c2a9c3a6c2adc395c2a9c5a0e282ace282ac"
)
#: Session ids the telemetry block carries; also fixed per role.
TELEMETRY_SESSION = "2fj3StGgjcB"
TELEMETRY_SESSION_SERVER = "JTO+UtGgjcB"

QOS_PING_SITES = {
    "ams": ("gosprod-qos01.m3d-ams.ea.com", "ea-prod-ams-bf3"),
    "dfw": ("gosprod-qos01.m3d-dfw.ea.com", "mis-prod-dfw-bf3"),
    "iad": ("gosprod-qos01.m3d-iad.ea.com", "ea-prod-iad-bf3"),
    "lax": ("gosprod-qos01.m3d-lax.ea.com", "ea-prod-lax-bf3"),
    "lhr": ("gosprod-qos01.rspc-lhr.ea.com", "rs-prod-lhr-bf3"),
    "nrt": ("gosprod-qos01.m3d-nrt.ea.com", "i3d-prod-nrt-bf3"),
    "syd": ("gosprod-qos01.m3d-syd.ea.com", "ea-prod-syd-bf3"),
}

ACHIEVEMENTS = (
    "ACH32_00,ACH33_00,ACH34_00,ACH35_00,ACH36_00,ACH37_00,ACH38_00,ACH39_00,"
    "ACH40_00,XPACH01_00,XPACH02_00,XPACH03_00,XPACH04_00,XPACH05_00,"
    "XP2ACH01_00,XP2ACH04_00,XP2ACH03_00,XP2ACH05_00,XP2ACH02_00,XP3ACH01_00,"
    "XP3ACH05_00,XP3ACH03_00,XP3ACH04_00,XP3ACH02_00,XP4ACH01_00,XP4ACH02_00,"
    "XP4ACH03_00,XP4ACH04_00,XP4ACH05_00,XP5ACH01_00,XP5ACH02_00,XP5ACH03_00,"
    "XP5ach04_00,XP5ach05_00"
)
WIN_CODES = (
    "r01_00,r05_00,r04_00,r03_00,r02_00,r10_00,r08_00,r07_00,r06_00,r09_00,"
    "r11_00,r12_00,r13_00,r14_00,r15_00,r16_00,r17_00,r18_00,r19_00,r20_00,"
    "r21_00,r22_00,r23_00,r24_00,r25_00,r26_00,r27_00,r28_00,r29_00,r30_00,"
    "r31_00,r32_00,r33_00,r35_00,r36_00,r37_00,r34_00,r38_00,r39_00,r40_00,"
    "r41_00,r42_00,r43_00,r44_00,r45_00,xp2rgm_00,xp2rntdmcq_00,xp2rtdmc_00,"
    "xp3rts_00,xp3rdom_00,xp3rnts_00,xp3rngm_00,xp4rndom_00,xp4rscav_00,"
    "xp4rnscv_00,xp4ramb1_00,xp4ramb2_00,xp5r502_00,xp5r501_00,xp5ras_00,"
    "xp5asw_00"
)


@handles(None, UTIL, 0x0002, "Util.ping")
async def ping(connection: BlazeConnection, packet: Packet) -> None:
    connection.send(build(UTIL, 0x0002, packet.msg_id,
                          values={"STIM": int(time.time())}))


@handles(None, UTIL, 0x0007, "Util.preAuth")
async def pre_auth(connection: BlazeConnection, packet: Packet) -> None:
    config = connection.context.config
    body = packet.decoded
    client_info = body.get("CINF", {}) or {}

    # Which kind of peer this is comes from its own hello, not from the port
    # it happened to use: the beta's dedicated server is configured to dial
    # the client hub (its .bat says :10041), and it still needs the server
    # handshake and the server-side handlers.
    #
    # That makes the hello a claim, and the server role carries every
    # dangerous handler there is — creating games, removing players, and the
    # round reports that write careers.  A peer that could simply assert it
    # would need no account and no game to rewrite anyone's progress.
    #
    # may_be_dedicated_server is the same rule the listening port applies at
    # accept; see its docstring.  Demotion to CLIENT is left unguarded
    # because it only ever gives up capability.
    caller = str(client_info.get("CLNT", "")).lower()
    if "server" in caller and connection.role is not Role.SERVER:
        if may_be_dedicated_server(connection.peer_ip):
            log.info("peer on the client port identified itself as a dedicated "
                     "server; treating it as one")
            connection.role = Role.SERVER
        else:
            log.warning("refusing dedicated-server role to %s: the claim only "
                        "holds from a local network", connection.peer_label)
    elif "client" in caller and connection.role is not Role.CLIENT:
        log.info("peer on the server port identified itself as a game client; "
                 "treating it as one")
        connection.role = Role.CLIENT

    service_name = (body.get("CDAT", {}) or {}).get("SVCN", "")
    if service_name:
        connection.title = title_for_service(service_name)
    if client_info:
        # Everything the peer volunteers about itself, in one grep-able line.
        # On a single host the MAC is the only thing that identifies the
        # machine behind a connection, and the SDK/build strings are what
        # tell an alpha peer from a beta one when the title is not enough.
        log.info("%s hello from %s — %s / %s, title=%s plat=%s sku=%s "
                 "blaze=%s dirty=%s env=%s locale=%s mac=%s",
                 connection.role.value, connection.peer_label,
                 for_log(client_info.get("CLNT")), for_log(client_info.get("CVER")),
                 connection.title,
                 for_log(client_info.get("PLAT")), for_log(client_info.get("CSKU")),
                 for_log(client_info.get("BSDK")), for_log(client_info.get("DSDK")),
                 for_log(client_info.get("ENV ")),
                 locale_name(client_info.get("LOC ", 0)),
                 client_info.get("MAC ", "?"))

    is_server = connection.role is Role.SERVER

    if is_server:
        # LTPS is a *map* of ping-site name -> address, not a struct: the
        # game's SDK reads it by key, and a struct here makes it discard the
        # whole QoS block (and then never gets as far as creating a game).
        ping_sites = {
            site: Struct({"PSA ": host, "PSP ": 17502, "SNA ": name})
            for site, (host, name) in QOS_PING_SITES.items()
        }
        qos = Struct({
            "BWPS": Struct({"PSA ": config.announce_ip, "PSP ": 17502,
                            "SNA ": "rs-prod-lhr-bf3"}),
            "LNP ": 10,
            "LTPS": ping_sites,
            "SVID": 1337,
        })
        values: dict = {
            "ANON": 0,
            "ASRC": "300294",
            "CIDS": SERVER_COMPONENT_IDS,
            "CONF": Struct({"CONF": dict(CONNECTION_CONFIG)}),
            "INST": "battlefield-3-pc",
            "MINR": 0,
            "NASP": "cem_ea_id",
            "PLAT": "pc",
            "QOSS": qos,
            "RSRC": "300294",
            "SVER": "Blaze 3.15.08.0 (CL# 944265)",
        }
    else:
        # The QoS probe address stays an unroutable placeholder that the
        # handed out: the client only measures against it, and pointing it at
        # a real address makes it wait for a bandwidth test nothing answers.
        qos_entry = Struct({"PSA ": "10.0.0.1", "PSP ": 17502, "SNA ": "zlo"})
        values = {
            "ANON": 0,
            "ASRC": "300294",
            "CIDS": CLIENT_COMPONENT_IDS,
            "CNGN": "",
            "CONF": Struct({"CONF": dict(CONNECTION_CONFIG)}),
            "INST": "battlefield-3-pc",
            "MINR": 0,
            "NASP": "cem_ea_id",
            "PILD": "",
            "PLAT": "pc",
            "PTAG": "",
            "QOSS": Struct({
                "BWPS": qos_entry,
                "LNP ": 10,
                "LTPS": {"ams": qos_entry},
                "SVID": 1161889797,
            }),
            "RSRC": "300294",
            "SVER": "ZLOze 3.15.08.0 (CL# 834556)",
        }

    connection.send(build(UTIL, 0x0007, packet.msg_id, values=values))


def _telemetry(config, is_server: bool) -> Struct:
    return Struct({
        "ADRS": config.announce_ip,
        "ANON": 0,
        "DISA": TELEMETRY_DISABLED_COUNTRIES,
        "LOC ": LOCALE_EN_US,
        "NOOK": "US,CA,MX",
        "PORT": 9988,
        "SDLY": 15000,
        "SESS": TELEMETRY_SESSION_SERVER if is_server else TELEMETRY_SESSION,
        "SKEY": TELEMETRY_KEY,
        "SPCT": 30,
        "STIM": "Default",
    })


@handles(None, UTIL, 0x0008, "Util.postAuth")
async def post_auth(connection: BlazeConnection, packet: Packet) -> None:
    config = connection.context.config
    persona_id = connection.player.persona_id if connection.player else SERVER_PERSONA_ID
    if connection.role is Role.SERVER:
        ticker_key = f"{config.announce_ip}:8999,battlefield-3-pc"
    else:
        ticker_key = (f"{persona_id},{config.announce_ip}:8999,"
                      "battlefield-3-pc,10,50,50,50,50,0,12")
    connection.send(build(UTIL, 0x0008, packet.msg_id, values={
        "PSS ": Struct({"ADRS": config.announce_ip, "PJID": "123071",
                        "PORT": 8443, "RPRT": 9, "TIID": 0}),
        "TELE": _telemetry(config, connection.role is Role.SERVER),
        "TICK": Struct({"ADRS": config.announce_ip, "PORT": 8999,
                        "SKEY": ticker_key}),
        "UROP": Struct({"TMOP": 1, "UID ": persona_id}),
    }))


@handles(None, UTIL, 0x0005, "Util.getTelemetryServer")
async def get_telemetry_server(connection: BlazeConnection, packet: Packet) -> None:
    is_server = connection.role is Role.SERVER
    values = dict(_telemetry(connection.context.config, is_server))
    if is_server:
        # The dedicated server is handed a shorter key than the client here.
        values["SKEY"] = TELEMETRY_KEY_SERVER
    connection.send(build(UTIL, 0x0005, packet.msg_id, values=values))


@handles(None, UTIL, 0x0001, "Util.fetchClientConfig")
async def fetch_client_config(connection: BlazeConnection, packet: Packet) -> None:
    config_id = packet.decoded.get("CFID", "")
    values: dict = {}
    if config_id == "GOSAchievements":
        values["CONF"] = {"Achievements": ACHIEVEMENTS, "WinCodes": WIN_CODES}
    connection.send(build(UTIL, 0x0001, packet.msg_id, values=values))


@handles(None, UTIL, 0x000C, "Util.userSettingsLoadAll")
async def user_settings_load_all(connection: BlazeConnection, packet: Packet) -> None:
    settings = ""
    if connection.player is not None:
        settings = connection.store.settings(connection.player.persona_id)
    connection.send(build(UTIL, 0x000C, packet.msg_id,
                          values={"SMAP": {"cust": settings}}))


@handles(None, UTIL, 0x000A, "Util.userSettingsLoad")
async def user_settings_load(connection: BlazeConnection, packet: Packet) -> None:
    settings = ""
    if connection.player is not None:
        settings = connection.store.settings(connection.player.persona_id)
    connection.send(build(UTIL, 0x000A, packet.msg_id, values={"DATA": settings}))


@handles(None, UTIL, 0x000B, "Util.userSettingsSave")
async def user_settings_save(connection: BlazeConnection, packet: Packet) -> None:
    if connection.player is not None:
        blob = packet.decoded.get("DATA", "")
        connection.store.save_settings(connection.player.persona_id, blob)
    connection.ack(packet)


@handles(None, UTIL, 0x0016, "Util.setClientMetrics")
async def set_client_metrics(connection: BlazeConnection, packet: Packet) -> None:
    connection.ack(packet)
