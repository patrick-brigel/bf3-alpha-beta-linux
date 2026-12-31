"""Finding the other backends on this machine's networks.

Every address on the local network is asked once, on the port players use
anyway.  A broadcast would take fewer packets, but a stateful firewall drops
the answers to one, and this needs nothing open that playing does not.
"""

from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import socket
import struct
from dataclasses import dataclass
from pathlib import Path

from .packet import Component, MessageType, PacketStream, build
from .state import is_local_ip

STATUS = 0x0001

SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B

#: Seconds an address gets to answer.
TIMEOUT = 1.0
#: How many are asked at a time, well under the usual limit on open files.
AT_ONCE = 256


@dataclass(slots=True)
class Status:
    """What a backend says about itself."""

    address: str
    games: dict[str, int]   #: title -> servers with room
    players: int


def _interface_address(sock: socket.socket, name: str, request: int) -> str:
    reply = fcntl.ioctl(sock, request, struct.pack("256s", name.encode()[:15]))
    return socket.inet_ntoa(reply[20:24])


def interfaces() -> dict[str, ipaddress.IPv4Interface]:
    """The interfaces on a local network that has room for others."""
    found = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                address = _interface_address(sock, name, SIOCGIFADDR)
                netmask = _interface_address(sock, name, SIOCGIFNETMASK)
            except OSError:  # no IPv4 address
                continue
            interface = ipaddress.ip_interface(f"{address}/{netmask}")
            if (is_local_ip(address) and not interface.is_loopback
                    and interface.network.prefixlen < 31):
                found[name] = interface
    return found


def own_address(routes: str = "/proc/net/route") -> str:
    """Where others on the LAN reach this machine; loopback without a LAN.

    The interface of the default route, which is what tells the LAN from the
    bridges that containers and virtual machines bring along.
    """
    local = interfaces()
    defaults = []
    for line in Path(routes).read_text().splitlines()[1:]:
        name, destination, _, _, _, _, metric, *_ = line.split()
        if destination == "00000000" and name in local:
            defaults.append((int(metric), name))
    return str(local[min(defaults)[1]].ip) if defaults else "127.0.0.1"


def neighbours() -> list[str]:
    """Every address worth asking: the /24 around each of ours at most.

    Ours included.  Two machines that both just started hosting settle it by
    looking again, and only agree if each also sees itself.
    """
    addresses = {}
    for interface in interfaces().values():
        prefix = max(interface.network.prefixlen, 24)
        network = ipaddress.ip_network(f"{interface.ip}/{prefix}", strict=False)
        addresses.update((str(ip), None) for ip in network.hosts())
    return list(addresses)


async def ask(address: str, port: int, timeout: float = TIMEOUT) -> Status | None:
    """The status of the backend at ``address``, if there is one."""
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(address, port)
            writer.write(build(Component.DISCOVERY, STATUS, 1,
                               MessageType.REQUEST).encode())
            stream = PacketStream()
            while data := await reader.read(65536):
                for packet in stream.feed(data):
                    body = packet.decoded
                    if packet.component == Component.DISCOVERY and "PLRS" in body:
                        return Status(address, dict(body.get("GAME") or {}),
                                      body["PLRS"])
    except Exception:  # noqa: BLE001 - whatever answers there is not a backend
        pass
    finally:
        if writer is not None:
            writer.close()
    return None


async def find(addresses: list[str], port: int, title: str = "") -> Status | None:
    """The backend to join out of ``addresses``.

    One with a game of ``title`` before one without, then the busiest, then
    the lowest address, so that everybody looking picks the same.
    """
    limit = asyncio.Semaphore(AT_ONCE)

    async def one(address: str) -> Status | None:
        async with limit:
            return await ask(address, port)

    answers = [status for status in await asyncio.gather(*map(one, addresses))
               if status is not None]
    return min(answers, default=None, key=lambda status: (
        not status.games.get(title), -status.players,
        ipaddress.ip_address(status.address)))
