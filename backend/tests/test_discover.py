"""One backend being found by another machine's launcher."""

from __future__ import annotations

import asyncio

from harness import make_context, make_game_server

from blaze import components  # noqa: F401  (registers handlers)
from blaze import discover
from blaze.hub import Role


def _serve(context, question):
    """Run ``question(port)`` against a listening hub."""
    async def run():
        context.config.bind_host = "127.0.0.1"
        listener = await context.start(Role.CLIENT, 0)
        try:
            return await question(listener.sockets[0].getsockname()[1])
        finally:
            listener.close()
            await context.shutdown()
    return asyncio.run(run())


def test_a_backend_says_which_games_it_has(tmp_path):
    context = make_context(tmp_path)
    connection, _, _ = make_game_server(context)
    connection.title = "beta"
    status = _serve(context, lambda port: discover.ask("127.0.0.1", port))
    assert status.games == {"beta": 1}
    assert status.players == 0


def test_a_backend_without_games_is_still_found(tmp_path):
    status = _serve(make_context(tmp_path),
                    lambda port: discover.find(["127.0.0.1"], port, "beta"))
    assert status.address == "127.0.0.1"
    assert status.games == {}


def test_something_else_on_the_port_is_not_a_backend():
    async def run():
        async def web(reader, writer):
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            writer.close()
        server = await asyncio.start_server(web, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            return await discover.ask("127.0.0.1", port)
    assert asyncio.run(run()) is None


def test_everybody_looking_picks_the_same_backend(monkeypatch):
    known = {
        "192.168.1.9": discover.Status("192.168.1.9", {}, 5),
        "192.168.1.20": discover.Status("192.168.1.20", {"beta": 1}, 1),
        "192.168.1.100": discover.Status("192.168.1.100", {"beta": 1}, 1),
    }

    async def ask(address, port):
        return known.get(address)
    monkeypatch.setattr(discover, "ask", ask)
    for order in (list(known), list(reversed(known))):
        found = asyncio.run(discover.find([*order, "192.168.1.1"], 10041, "beta"))
        assert found.address == "192.168.1.20"


def test_the_lan_is_the_default_route_not_a_bridge(monkeypatch, tmp_path):
    import ipaddress
    monkeypatch.setattr(discover, "interfaces", lambda: {
        "virbr0": ipaddress.ip_interface("192.168.122.1/24"),
        "wlan0": ipaddress.ip_interface("192.168.1.10/24"),
    })
    routes = tmp_path / "route"
    header = "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
    routes.write_text(header + "virbr0 007AA8C0 0 1 0 0 0 0 0 0 0\n"
                               "wlan0 00000000 0 3 0 0 600 0 0 0 0\n")
    assert discover.own_address(str(routes)) == "192.168.1.10"
    routes.write_text(header)
    assert discover.own_address(str(routes)) == "127.0.0.1"


def test_a_machine_asks_its_own_address_too(monkeypatch):
    import ipaddress
    monkeypatch.setattr(discover, "interfaces", lambda: {
        "eth0": ipaddress.ip_interface("10.0.7.9/8"),
    })
    addresses = discover.neighbours()
    assert "10.0.7.9" in addresses
    assert len(addresses) == 254
