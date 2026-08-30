"""Runtime configuration, taken from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .state import is_local_ip


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_path(name: str) -> Path | None:
    """A path from the environment, or ``None`` when it is unset or empty.

    Not ``Path(_env(...))``: ``Path("")`` is ``Path(".")``, which is a real
    directory and quietly truthy.
    """
    raw = os.environ.get(name)
    return Path(raw) if raw else None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


@dataclass(slots=True)
class Config:
    #: Address announced to clients: what the redirector hands out and what
    #: goes into telemetry/ticker replies.  Must be reachable by the players,
    #: so it is this machine's address on whichever network they share with
    #: it — loopback alone, a LAN, or an overlay VPN.
    announce_ip: str = field(default_factory=lambda: _env("BLAZE_IP", "127.0.0.1"))
    #: Address to listen on.  Empty means :attr:`announce_ip`: this backend
    #: has no passwords of any kind, so it listens on exactly the network it
    #: told players to find it on and on no other.  ``0.0.0.0`` is still
    #: accepted for anyone who has a reason to widen that by hand.
    bind_host: str = field(default_factory=lambda: _env("BLAZE_BIND", ""))

    redirector_port: int = field(default_factory=lambda: _env_int("BLAZE_REDIRECTOR_PORT", 42127))
    client_port: int = field(default_factory=lambda: _env_int("BLAZE_CLIENT_PORT", 10041))
    server_port: int = field(default_factory=lambda: _env_int("BLAZE_SERVER_PORT", 10071))

    data_dir: Path = field(default_factory=lambda: Path(_env("BLAZE_DATA", "./data")))
    #: The redirector's certificate.  Empty means ``redirector.pem`` in the
    #: data directory, generated on first start — BF3 wants SSL but never
    #: checks whose certificate it is, so there is nothing to ship and no
    #: reason for two installations to share a key.
    cert_file: Path | None = field(default_factory=lambda: _env_path("BLAZE_CERT"))

    log_level: str = field(default_factory=lambda: _env("BLAZE_LOG", "INFO").upper())
    #: Log every packet's decoded contents (very noisy; for protocol work).
    trace: bool = field(default_factory=lambda: _env("BLAZE_TRACE", "").lower()
                        in ("1", "true", "yes"))

    def validate(self) -> None:
        if len(self.announce_ip) > 15:
            raise ValueError(
                f"BLAZE_IP {self.announce_ip!r} is longer than 15 characters, "
                "which BF3's redirector field cannot hold"
            )
        if self.cert_file is None:
            self.cert_file = self.data_dir / "redirector.pem"
        elif not self.cert_file.exists():
            raise FileNotFoundError(f"certificate not found: {self.cert_file}")

    def listen_host(self) -> str:
        """The address the listeners bind to.

        Following the announced address is the default rather than a setting
        to get right: this backend has no passwords of any kind, so binding
        wider than the network it invited players from is never what someone
        meant to do.  Computed rather than filled in by :meth:`validate`, so
        that a Config built in code binds the same way as one from the
        environment.
        """
        return self.bind_host or self.announce_ip

    def faces_the_internet(self) -> bool:
        """Whether players are being told to reach this over the internet.

        Not an error — the address may sit behind a firewall only the
        operator can see — but there are no passwords anywhere in this
        backend, so it is the one deployment it cannot be made safe in, and
        :mod:`blaze.__main__` says so at startup.
        """
        return not is_local_ip(self.announce_ip)
