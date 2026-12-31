# Battlefield 3 Alpha and Beta on Linux

This runs the 2011 Battlefield 3 Alpha Trial and Open Beta on Linux. EA's
servers for them are long gone, so I wrote a replacement for the Blaze backend
the games log in to. The backend, the dedicated servers and the game itself run
in rootless Podman containers that systemd looks after.

The games are not included. You need your own copy of the AIO repack archive.

![Battlefield 3 Open Beta running on Linux, with the dedicated server's log in
a terminal behind the game window](screenshot.webp)

## Install

You need systemd, rootless Podman 5.3 or newer, a Wayland desktop, and an AMD or
Intel GPU. X11 sessions don't work. For NVIDIA, see [below](#nvidia). The games
take about 11 GB of disk space, and the containers and Wine another 3 GB.

Put `Battlefield 3 Alpha-Beta AIO Repack v3.7z` in `~/Downloads`, then run:

```sh
git clone https://github.com/patrick-brigel/bf3-alpha-beta-linux.git
cd bf3-alpha-beta-linux
./bf3 install
```

If you keep the archive somewhere else, pass its path:
`./bf3 install /path/to/archive.7z`.

To update, run `git pull` and then `./bf3 install` again. Your games, careers
and settings are kept. Run it again if you move this directory too, because the
services point into it.

## Play

```sh
./bf3 play beta      # or alpha
```

This looks for a game on your network and joins it. If there isn't one, it
starts the backend and a dedicated server on your machine first. When you quit
the game or press Ctrl+C, everything it started is stopped again. The first
start takes a little longer because Wine has to be set up.

If you're not sure what to run, start at the top:

```mermaid
flowchart TD
    A(["Will you play on this machine?"])
    A -->|Yes| B(["Who with?"])
    A -->|"No, only host"| H["<b>./bf3&nbsp;host&nbsp;beta</b>"]
    B -->|"Nobody, or people<br>on my home network"| P["<b>./bf3&nbsp;play&nbsp;beta</b>"]
    B -->|"Friends<br>over a VPN"| V["Everyone sets BLAZE_IP to the host's VPN address.<br>The host starts first."]
    B -->|"Nobody, and I don't<br>trust this network"| L["Set BLAZE_IP<br>to 127.0.0.1"]
    V --> P
    L --> P
```

`BLAZE_IP` is a line in `~/.config/bf3/bf3.env`. Over a VPN, set it on a machine
that only hosts too. [Play with others](#play-with-others) has the details.

These are all the commands:

| Command | What it does |
|---|---|
| `./bf3 play alpha\|beta [NAME]` | Joins a game on your network, or hosts one |
| `./bf3 join alpha\|beta [NAME]` | Joins a game, but never hosts |
| `./bf3 host [alpha\|beta] [N]` | Hosts in the background, without playing. N is for more servers |
| `./bf3 stop` | Stops everything |
| `./bf3 logs` | Follows all the logs |
| `./bf3 stats [PLAYER\|players\|games]` | Shows careers and past games |
| `./bf3 unlock PLAYER` | Permanently unlocks everything for a player |
| `./bf3 uninstall` | Removes everything except careers and settings |

The Alpha and the Beta keep separate careers. Add `--title alpha` or
`--title beta` to `stats` or `unlock` if you only want one of them.

## Settings

Your settings are in `~/.config/bf3/bf3.env`. You can change your name, the
server's name, the Beta's map and mode, and how fast careers progress. The file
explains each setting, and changes apply the next time you start something.

There are a few more that you can add to the file yourself:

| Variable | Default | What it does |
|---|---|---|
| `BF3_GAME_REPORTS` | `1` | Set to `0` to stop the Beta from recording stats |
| `BF3_CLIENT_EXTRA` | | Extra command line arguments for the Beta client |
| `BLAZE_LOG` | `INFO` | How much the backend logs |
| `BLAZE_BIND` | `BLAZE_IP` | Makes the backend listen on a different address than the one players use. Needs a fixed `BLAZE_IP` |
| `WINEDEBUG` | `-all` | Wine's debug output |

## Play with others

If you're all on the same LAN, everyone runs the same command:

```sh
./bf3 play beta
```

The first one to start hosts the game, and everyone after that finds it and
joins. If two people start at the same moment, they settle on one of them. When
the host quits while others are still playing, the server keeps running on that
machine until someone runs `./bf3 stop` there.

If the host is running a different game from the one you want, `play` waits two
minutes for yours to appear. Then it starts a server for it on your machine.

Careers are stored on whichever machine hosts, so they end up spread out if the
host keeps changing. To keep them in one place, pick one machine and set
`BLAZE_IP` to its address on every machine. That machine then has to be running
the backend before anyone else can play. Its owner can use `play`, or
`./bf3 host beta` to run a server without playing.

You also have to set `BLAZE_IP` by hand on a VPN like WireGuard or Tailscale.
The search asks every address in your part of the local network (up to 254 of
them) and usually can't see through a VPN. Run `./bf3 stop` before you change
the setting.

**Don't put this on the public internet.** There are no passwords. Anyone who
can reach the backend can log in under your name and overwrite your career. For
the same reason, set `BLAZE_IP=127.0.0.1` if you want to play alone on a network
you don't trust.

If the host has a firewall, open these ports:

| Port | Used by |
|---|---|
| 42127, 10041 and 10071 (TCP) | Backend |
| 25100 and 25101 (TCP and UDP) | Alpha server |
| 25200 and 25201 (TCP and UDP) | Beta server |

### More servers and players

`./bf3 host beta 2` starts a second Beta server, which uses the next two ports
up. By default you join whichever server is running. To pick one, find its id
with `./bf3 stats games` and set `GAME_ID` to it.

If two people play on the same machine, give the second one a name:
`./bf3 join beta sven`.

### Running only the backend

The backend can run by itself on a NAS or a VPS. It doesn't need the repack or
a GPU.

```sh
./bf3 install --backend
loginctl enable-linger     # keeps it running after you log out
./bf3 host
```

On a VPS, set `BLAZE_IP` to its VPN address first.

`./bf3 host beta` on another machine then runs only a dedicated server and
connects it to that backend. `stats` and `unlock` work on the backend's machine,
because the careers are there.

## When something goes wrong

`./bf3 logs` usually tells you what happened.

### The log says "no backend at ..."

Nothing is answering at that address any more. If the host has quit, run
`./bf3 stop` and start again. If you set `BLAZE_IP` yourself, check that the host
really has that address.

### It doesn't find the game on your network

The host's firewall is probably blocking it, so check the ports
[above](#play-with-others). Guest Wi-Fi often keeps devices apart as well. If you
know the host's address, you can set `BLAZE_IP` to it.

### The game starts and then quits

Look for `asked for beta game 7, which is not running` in the log. It means
`GAME_ID` points to a game that has ended. Set it back to `1`.

### The installer refuses the archive

Your download is probably incomplete or damaged. If you're sure it's fine, skip
the check with `BF3_SKIP_CHECKSUM=1 ./bf3 install`.

### A game's files are damaged

Delete its volume and install again. For the Beta client:

```sh
podman volume rm bf3-beta
./bf3 install
```

Be careful with `podman volume prune`. It can delete every volume that isn't in
use at that moment, including your games and careers.

### NVIDIA

I haven't tested this. Set up CDI support with the NVIDIA Container Toolkit. In
both `quadlet/bf3-*-client@.container` files, replace `AddDevice=/dev/dri` with
`AddDevice=nvidia.com/gpu=all`, then run `./bf3 install`.

## How it works

| Path | What's in it |
|---|---|
| `bf3` | The command you run |
| `quadlet/` | The systemd services |
| `backend/` | The Blaze backend, which has [its own README](backend/README.md) |
| `game/` | The Wine image for the servers and the game |
| `installer/` | The script that unpacks the repack |

The services are regular
[Podman quadlets](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html),
so `systemctl --user` and `journalctl --user` work with them. They are called
`bf3-backend`, `bf3-beta-server@1` and `bf3-beta-client@NAME`, and the Alpha has
its own server and client. Always start the game through `./bf3`, because it
has to find your display and sound first.

The dedicated servers are 2011 programs that accept data from other people's
machines, so I gave them as little access as possible. They can't reach your
display, GPU or sound, and the only game files they can see are their own.

Everything is stored in Podman volumes. The games are in `bf3-alpha`,
`bf3-beta` and `bf3-beta-server`, the Wine prefixes in `bf3-wine-data`, and the
careers in `bf3-blaze-data`. A normal uninstall leaves the careers alone. To
delete them and your settings as well, run `./bf3 uninstall --careers`.

## License

The code in this repository is under the [MIT license](LICENSE). Battlefield 3
and everything in the repack belong to EA and DICE, and none of it is
distributed here.
