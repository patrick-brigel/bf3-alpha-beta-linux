"""Entry point: run the redirector and both Blaze hubs in one process."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from contextlib import suppress
from pathlib import Path

from . import components, discover  # noqa: F401  (registers the command handlers)
from .config import Config
from .hub import Role, ServerContext
from .redirector import Redirector
from .selfsign import ensure_certificate
from .state import Registry
from .storage import MAX_RANK, Storage

log = logging.getLogger("blaze")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="blaze",
        description="Blaze backend for the Battlefield 3 alpha/beta builds.",
    )
    parser.add_argument("--ip", help="address announced to clients (env BLAZE_IP)")
    parser.add_argument("--bind", help="address to listen on (env BLAZE_BIND)")
    parser.add_argument("--data", help="state directory (env BLAZE_DATA)")
    parser.add_argument("--import-stats", metavar="DIR",
                        help="copy stat templates in, for a title this backend "
                             "ships no list for (the alpha and beta lists come "
                             "out of the games themselves)")
    parser.add_argument("--log", help="log level: DEBUG, INFO, WARNING")
    parser.add_argument("--trace", action="store_true",
                        help="log the contents of every packet")
    parser.add_argument("--show", metavar="WHAT", nargs="?", const="summary",
                        help="print stored data and exit: summary, players, "
                             "games, or a player name")
    parser.add_argument("--title", metavar="NAME",
                        help="the game title to act on (alpha, beta, ...)")
    parser.add_argument("--unlock", metavar="PLAYER",
                        help="give a player every attachment, weapon and rank "
                             "by setting their progression stats past every "
                             "unlock threshold, then exit")
    parser.add_argument("--find", action="store_true",
                        help="look for a backend on the local networks and "
                             "exit: prints this machine's address, then the "
                             "backend's, its open games of --title and its "
                             "players if there is one")
    parser.add_argument("--status", metavar="ADDRESS",
                        help="print the open games of --title and the players "
                             "of the backend at ADDRESS, then exit")
    return parser.parse_args(argv)


def build_config(args: argparse.Namespace) -> Config:
    config = Config()
    if args.ip:
        config.announce_ip = args.ip
    if args.bind:
        config.bind_host = args.bind
    if args.data:
        config.data_dir = Path(args.data)
    if args.log:
        config.log_level = args.log.upper()
    if args.trace:
        config.trace = True
    config.validate()
    return config


async def run(config: Config, import_stats: str | None) -> None:
    storage = Storage(config.data_dir)
    if import_stats:
        storage.import_templates(Path(import_stats))
    storage.close_open_games()
    if not any(storage.stats_dir.glob("*.list")):
        log.warning("no stat lists in %s — players will have empty stats. The "
                    "lists ship with this backend; re-install it, or import "
                    "one with --import-stats.", storage.stats_dir)

    ensure_certificate(config.cert_file)

    registry = Registry()
    context = ServerContext(config, registry, storage)

    if config.faces_the_internet():
        # Loud, before anything binds, and at every start: there are no
        # passwords here, so whoever reaches the port is whoever they claim.
        log.warning("BLAZE_IP %s is a public address. Nothing here "
                    "authenticates anyone: put the backend and the players on "
                    "a LAN or an overlay VPN instead.", config.announce_ip)
    if config.listen_host() != config.announce_ip:
        log.warning("listening on %s, which is wider than the %s players are "
                    "told to use (BLAZE_BIND)",
                    config.listen_host(), config.announce_ip)

    listeners = [
        await Redirector(config).start(),
        await context.start(Role.CLIENT, config.client_port),
        await context.start(Role.SERVER, config.server_port),
    ]
    log.info("announcing %s to clients, listening on %s; database %s",
             config.announce_ip, config.listen_host(), storage.database_path)
    log.info("ready — start the dedicated server, then the game")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in ("SIGINT", "SIGTERM"):
        # Not every platform has both, and not every loop takes them.
        with suppress(AttributeError, NotImplementedError):  # pragma: no cover
            loop.add_signal_handler(getattr(signal, signal_name), stop.set)
    try:
        await stop.wait()
    finally:
        log.info("shutting down")
        for listener in listeners:
            listener.close()
        try:
            # Before the database closes, not after: a listener stops new
            # peers arriving but leaves the tasks serving the current ones
            # running, and each of those writes the player's leave and the
            # game's end on its way out.
            await context.shutdown()
        finally:
            storage.close_open_games("still open at shutdown")
            storage.close()


def unlock(config: Config, name: str, title: str | None) -> int:
    """Set one player's progression stats past every unlock threshold."""
    storage = Storage(config.data_dir)
    try:
        accounts = storage.accounts_named(name, title)
        if not accounts:
            where = f" in {title!r}" if title else ""
            print(f"no player named {name!r}{where} — log in once first, or "
                  f"check 'blaze --show players'", file=sys.stderr)
            return 1
        for row in accounts:
            counts = storage.unlock_all(row["title"], row["persona_id"])
            print(f"{row['name']} ({row['title']}, persona {row['persona_id']}): "
                  f"rank {MAX_RANK}, {counts['ranks']} rank award(s), "
                  f"{counts['progress']} weapon/vehicle counter(s) and "
                  f"{counts['score']} score stat(s)")
    finally:
        storage.close()
    return 0


def show(config: Config, what: str, title: str | None = None) -> int:
    """Print what the database holds, then exit."""
    from . import report

    storage = Storage(config.data_dir)
    try:
        if what == "summary":
            print(report.summary(storage))
        elif what == "players":
            print(report.players_overview(storage, title))
        elif what == "games":
            print(report.games_overview(storage, title=title))
        else:
            print(report.player_detail(storage, what, title))
    finally:
        storage.close()
    return 0


def look(config: Config, address: str | None, title: str) -> int:
    """Answer --status for one address, or --find for the whole network."""
    port = config.client_port
    if address:
        found = asyncio.run(discover.ask(address, port, timeout=3.0))
        if found is None:
            return 1
        print(found.games.get(title, 0), found.players)
        return 0
    found = asyncio.run(discover.find(discover.neighbours(), port, title))
    print(discover.own_address(), *(
        (found.address, found.games.get(title, 0), found.players) if found else ()))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = build_config(args)
    except (ValueError, FileNotFoundError) as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return 2

    if args.find or args.status:
        return look(config, args.status, args.title or "")

    if args.unlock or args.show:
        # These print their own output and want the log quiet.
        logging.basicConfig(format="%(message)s", level=logging.WARNING)
        try:
            if args.unlock:
                return unlock(config, args.unlock, args.title)
            return show(config, args.show, args.title)
        except RuntimeError as error:
            print(f"{error}", file=sys.stderr)
            return 1

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        asyncio.run(run(config, args.import_stats))
    except RuntimeError as error:
        log.error("%s", error)
        return 1
    except OSError as error:
        # Almost always the listen address: BLAZE_IP names an address this
        # machine does not have (yet — an overlay interface that is not up),
        # or something else already holds the port.
        log.error("could not listen on %s: %s", config.listen_host(), error)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
