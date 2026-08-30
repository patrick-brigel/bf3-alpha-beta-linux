# blaze — a native Blaze backend for BF3 alpha/beta

A clean-room reimplementation of the repack's `BF3 Blaze Server`, written
against the protocol as the game actually speaks it. Pure Python 3 standard
library: **no Wine, no Twisted, no OpenSSL, no Python 2, no compiled deps.**

Everything runs through compose, from `deploy/`:

```sh
cd deploy
podman compose --profile blaze up -d  # the backend on its own
podman compose --profile alpha up     # backend + dedicated server + client
```

## Why replace the original

The original is Python 2.7 bytecode plus a Windows `redirector.exe`, so the
whole backend had to run under Proton just to serve a lobby.

Reverse engineering it — decompiling the `.pyc` files, decrypting a captured
SSL session with the key embedded in the binary — turned up more than an old
runtime. The protocol layer built packets as **hex strings** and searched them
with `str.find`, and several state holders were mutable *class* attributes
shared by every connection.

| | original | blaze |
|---|---|---|
| Runtime | Python 2.7 + Twisted under Wine | Python 3.11+, asyncio, stdlib only |
| Redirector | `redirector.exe` (Windows, OpenSSL 1.0.1h) | `sslv3.py`, ~520 lines |
| Wire format | hex strings, `str.find` by tag | binary codec, typed values |
| Packet framing | two hard-coded variants, recursive reassembly | one framer, flat buffer |
| Per-connection state | shared class attributes (leaked between players) | per-connection objects |
| Persistence | 1400-line text file rewritten per round | SQLite, one transaction per report |
| Unknown commands | logged, left unanswered (client stalls) | answered empty, logged |
| Image size | ~2 GB (Proton + 32-bit stack) | ~60 MB |

Bugs fixed here, each found by diffing against a recorded session: map entries
leaking from one connection into another packet, an integer decoder that
silently returned 0 for any value with a continuation byte (and lost bit 6 for
64–127), a string reader that garbled anything over 126 bytes, `getVar`
returning garbage instead of failing for a missing tag, and stats replies that
answered the wrong command id.

## Layout

| File | What it does |
|---|---|
| `blaze/tdf.py` | Blaze TDF codec: tags, varints, structs, maps, unions, lists |
| `blaze/packet.py` | Packet framing and stream reassembly |
| `blaze/sslv3.py` | Minimal SSL 3.0 server (RSA + RC4) for the redirector |
| `blaze/redirector.py` | Port 42127: tells the game where the lobby is |
| `blaze/hub.py` | Connections and command dispatch |
| `blaze/components/` | One module per Blaze component (auth, game, stats, …) |
| `blaze/storage.py` | SQLite: accounts, stats, awards, settings, game history |
| `blaze/state.py` | Live registry of players and games |
| `blaze/report.py` | Read-only views behind `--show` |
| `blaze/stats/<title>.list` | That build's own stat list, read out of the game |
| `blaze/progression/<title>.json` | Its rank table and unlock ladders, from the same reading |
| `blaze/stats/default/` | Per-group lists a title with no list of its own falls back to |

## Configuration

Most of it has both a flag and an environment variable:

| Flag | Variable | Default | Meaning |
|---|---|---|---|
| `--ip` | `BLAZE_IP` | `127.0.0.1` | Address announced to clients (max 15 chars) |
| `--bind` | `BLAZE_BIND` | `BLAZE_IP` | Listen address, when it should differ from the announced one |
| `--data` | `BLAZE_DATA` | `./data` | State directory (holds `blaze.db`) |
| `--log` | `BLAZE_LOG` | `INFO` | Log level |
| `--trace` | `BLAZE_TRACE` | off | Log every packet's decoded contents |
| `--import-stats DIR` | | | Copy stat definitions in, for a title with no bundled list |
| `--unlock PLAYER` | | | Give a player every attachment, weapon and rank, then exit |
| `--show WHAT` | | `summary` | Print a read-only view and exit: `summary`, `players`, `games`, or a name |
| `--title NAME` | | both | Limit `--show` and `--unlock` to `alpha` or `beta` |
| | `BLAZE_CERT` | `redirector.pem` in the state directory | The redirector's certificate, generated on first start |
| | `BLAZE_REDIRECTOR_PORT` | 42127 | |
| | `BLAZE_CLIENT_PORT` | 10041 | Where clients are sent |
| | `BLAZE_SERVER_PORT` | 10071 | Where dedicated servers are sent |

### The address a player is told to connect to

The backend's whole job at `joinGame` is to introduce two peers, and the
address it hands over is the one the dedicated server reached *it* from —
collapsed onto both halves of the `EXIP`/`INIP` pair, with the port left as
the server reported it.

Not the address the server announced about itself. The two are the same on a
LAN and part company as soon as the machine has more than one interface: a
game server that talks to the backend over an overlay VPN announces the LAN
address of whatever it is plugged into, which the player has no route to. The
observed address is reachable by construction — the server used it to get
here, and the player is on that same network, because there is no other way
for them to have got here either.

There is no public-address setting, and it is worth saying why not, because
there was one. It rewrote the host address to the backend's public IP for any
player who did not arrive from a local network, which is right only when the
backend and the game server sit behind the same NAT. Point it at a backend on
a VPS with the servers elsewhere — the arrangement its own documentation
recommended — and every player was sent to the VPS, where nothing listens on
the game port. The rule above needs no configuration and is correct in every
arrangement this supports.

What it does not do is make a port reachable. Gameplay is direct UDP to that
address, and nothing here punches a hole through a NAT: that needs both ends
to cooperate, and the 2011 client is a fixed binary that will never take part.
Either every machine is on one network, or an overlay VPN makes it look as
though they are. Nothing in this backend is built to face the internet.

Local means 10/8, 172.16/12, 192.168/16, 127/8, 169.254/16 and 100.64/10, plus
`::1/128`, `fc00::/7` and `fe80::/10` on the IPv6 side. That 100.64/10 is
shared address space, where Tailscale and Netbird put their overlays, and
counting it as local is what makes an overlay the answer to everything the
public-address setting used to be for.

The ranges are written out in `state.py` rather than taken from Python's
`ipaddress.is_private`, which on 3.13 calls 100.64/10 public and the
documentation range 203.0.113.0/24 private — both halves of this question
wrong. A property that has moved between releases is a poor thing to hang
who-gets-told-what on.

Both halves of the pair are set because which of the two this build picks has
never been measured here, and there is no override for the port because there
could not be a useful one: servers past the first take 25202, 25204 and up,
and one number cannot follow them.

## One career per game title

The Alpha Trial and the Open Beta are different games: different stat lists,
different progression. Everything persisted — accounts, stats, awards,
settings, game history — is keyed by **title**, taken from the service name
the game sends in its PreAuth handshake:

| Service name (`CDAT.SVCN`) | Title |
|---|---|
| `battlefield-3-pc-trial` | `alpha` |
| `battlefield-3-pc-beta` | `beta` |
| `battlefield-3-pc` | `retail` |
| anything else | slugified service name |

The same login name gets its own account and career in each. A handler
physically cannot reach another title's data: it is handed a `TitleStore`
bound to its connection's title, not the database itself.

## Inspecting the database

```sh
podman compose --profile blaze run --rm blaze --show summary             # per-title totals
podman compose --profile blaze run --rm blaze --show players             # accounts, games, awards
podman compose --profile blaze run --rm blaze --show games               # game history
podman compose --profile blaze run --rm blaze --show patrick             # a player, per title
podman compose --profile blaze run --rm blaze --show games --title beta  # limit to one title
```

Players arrive named `username@machine`, which is what the launcher logs in
with. A name given here matches either the whole name or the part before the `@`,
so the bare `patrick` finds every career it stands for: one per title, per
machine that person plays from.

The schema is plain SQLite, so `sqlite3 blaze.db` works too:

```sql
SELECT name, value FROM stats
  WHERE title = 'alpha' AND persona_id = 15228897 AND value != 0;
SELECT title, COUNT(*) FROM games GROUP BY title;
SELECT g.name, g.level, COUNT(p.persona_id) FROM games g
  LEFT JOIN game_players p ON p.game_row = g.id GROUP BY g.id;
```

Player directories from the repack's original file-based backend are imported
on first start and moved aside to `users.imported/`.

The schema has one version. A database stamped with any other is refused on
open rather than half-read — there is nothing to migrate from yet, and when
there is, the migration belongs in `Storage._check_schema`.

## Game IDs

Every game gets its own id, counting up across restarts from
`MAX(blaze_game_id) + 1` in the database. Ids are shared across titles so two
builds running side by side never collide, and ending a game does not release
its id.

**GameID 1 is matchmaking**, and no game is ever given it. A client asking for
it lands on a live server of its own title, picked at random among those with
room:

```
matchmaking for patrick: picked live beta game 5 of 3 with room
```

Real games are therefore numbered from **2**. Asking for one of those means
that game: if it is not running, belongs to the other title, or is full, the
join is refused rather than quietly swapped. With several servers up, landing
somewhere you did not ask for is worse than being told no.

Title scoping is not cosmetic. With an alpha server holding game 2 and beta
servers on 3 and 4, matchmaking for a beta client has to skip game 2 or the
player writes the wrong career.

Matchmaking has to be an id rather than 0 because the client cannot say "any"
on its own: launched with `gameid="0"` it decides there is nothing to reserve
and exits without sending `joinGame`. 1 is also what the repack's `.bat` files
hardcode.

To reach a *particular* server, launch the client with that game's id.
`--show games` prints them and marks which are live:

```
game title    started                players  server / map / mode
----------------------------------------------------------------------------------------
  25 beta     2026-08-29T00:46:58+00:00       1  Second Server (MP_007 / ConquestLarge) [running]
  24 beta     2026-08-29T00:46:38+00:00       0  BF3 Container Server (MP_007 / ConquestLarge) [running]
```

## Several servers at once

One backend serves any number of dedicated servers, of either title, at once.
They are independent, and losing one leaves the others alone. Nothing needs
configuring — each server registers its own game on connect. A second server
of the *same* title needs its own compose project (`-p`), or it takes over the
first one's container.

```sh
podman compose --profile blaze up -d                                # one backend
podman compose --profile beta-server up                             # game 2
SERVER_ID=2 podman compose -p bf3-srv2 --profile beta-server up     # game 3
SERVER_ID=1 podman compose --profile alpha-server up                # game 4, other title
podman compose --profile blaze run --rm blaze --show games          # what is live
```

Every log line carries enough to tell them apart, which matters when they
share one host and so one IP. Connections are named by `ip:port`, peers report
their build, SDK, platform and MAC in the hello, and games are logged with the
address they announce:

```
server connected from 127.0.0.1:39059
server hello from 127.0.0.1:39059 — bf3 server / VeniceOpenBeta868283final-1.0,
    title=beta plat=Windows sku=pc blaze=3.15.2.0 dirty=8.14.2.0 env=prod
    locale=enUS mac=02:00:00:00:00:01
game 2 registered by 'beta srv 1' on 127.0.0.1:25200 (lan 192.168.13.10:25200):
    title=beta slots=64 pingsite=ams uuid=cb4c03af-b1d1-4914-915f-1dd146dfe8e1
game 2 'beta srv 1' created: MP_007 / ConquestLarge, 64+8 slots, settings=0x52f
patrick joining game 2 in slot 1: from 127.0.0.1:52118, 1/64 slots taken
server from 127.0.0.1:39059 disconnected: game 2 (beta srv 1), title=beta
```

`BLAZE_LOG=DEBUG` adds a line per command and names anything the game asks for
that nothing here implements. That line is how you find a gap:

```
nothing implements client 0x0007/0x000a — answering it empty
```

A command nothing has ever registered has no name either, so it shows as
component and command in hex — `0x0007` is Stats.

## Stat definitions

Each build's stat list is read out of that build: `PersistenceData.Values` in
`persistence/valuetemplates/multiplayertemplate` is the template the client
checks a served name against, and each list is that template walked. The lists
ship as `stats/<title>.list` — 1,030 stats for the Alpha Trial, 1,371 for the
Open Beta, each in the order its build keeps them.

The rank table and the unlock ladders in `progression/<title>.json` come from
the same reading: `persistence/ranks/rankparams`, `persistence/scoring/scoring`
and `persistence/unlocks/mpstaticunlocks`. What makes them trustworthy is that
they check against themselves — every unlock each rank names resolves against
the build's own unlock inventory, with nothing left over, and both builds yield
46 ranks numbered without a gap from 0 to 950,000 points.

The repack's own list is not used, and could not be: it is the **retail** one,
holding Close Quarters, Armored Kill, Aftermath and End Game stats
(`xp2rgm_00`, `c_trXP5__ki_g`, …) that no 2011 build ever had, and it fits
neither build in either direction.

**Too much.** A build only tolerates stats it has a slot for. For every name
in `Stats.getStatGroup` its template does not define, it logs

```
BlazeStorageHelper.cpp(117): Warning: Attempting to retrieve stat 'X' not in template
```

— a warning about the **server's** list, not the build's. Served the repack's
1,432 names, the Open Beta rejected 739 of them. Which leaves 693 the two
lists share, and 678 of the beta's own that the repack never heard of.

**Too little.** A build only *reports* stats its template defines, so a
reported name proves it knows that one — and a name it knows but is not served
is a value stored and never handed back, which reads as a career that resets
every session. Applying a round report therefore also widens the list. Not a
rare edge: a recorded Alpha Trial round reports 18 stats, **15 of which are in
no file the repack ships**, and the first Open Beta round after reporting was
switched on reported 26, of which **22** were not being served.

Widening can only add a name the build has just used, so a list that only
grows stays correct — hence no narrowing counterpart. A widened name lands in
`player_statcategory`.

`stats/<title>.list` wins for its title. Failing that — a title we have no
build of, such as retail — the older per-group files under `stats/<title>/`
or `stats/default/` are used, and `--import-stats` fills those from whatever
list you have. Bundled lists are installed at startup and never overwrite one
already in the state directory, so editing a list by hand is the supported way
to correct it.

Round reports are **deltas** — the server says so plainly (`Using delta stats
processing`). Score and counters are added to the career; rank, elo and the
award rows are absolute and replace it.

## Unlocks

BF3 has no "unlocked" flag. Every unlock is gated on a stat: an attachment
appears once its weapon's kill counter passes a threshold, a rank once the
score does. Unlocking everything means putting those counters past every one:

```sh
podman compose --profile blaze run --rm blaze --unlock patrick               # both titles
podman compose --profile blaze run --rm blaze --unlock patrick --title beta  # just the beta
```

It sets `sc_*` (score), `*__kwa_g` / `*__sw_g` (kills with a weapon, which
gate its attachments and service star), `*__ki_g` (kills in a vehicle), every
`r<NN>_00` rank award, and `rank`. Deaths and elo are left alone, and the
values are absolute, so re-running it changes nothing.

Two of the three numbers it writes are the build's own, out of
`progression/<title>.json`:

* **A score bucket that gates a ladder** gets exactly what its last rung asks:
  41,000 for the Alpha Trial's assault kit, 260,000 for the Open Beta's,
  94,200 for either build's main battle tank.
* **A weapon or vehicle counter** gets the last gate its build defines — 350
  kills, from `persistence/gatelist/mainweapongatelist18`, rather than the
  million it used to be handed.
* **A bucket that gates nothing** gets the measured number below, because the
  rank the client shows runs past the end of the rank table in the data.

**Rank comes from score, not from the `rank` stat** — the client works it out
from the points and ignores the stat. The rank table in the game data ends at
rank 45 (950,000 points, the last rank that unlocks anything); the client
keeps going, computing Colonel service stars above it. That part is measured,
not read, and the curve is shallow *and bounded*:

| score | rank shown |
|---|---|
| 1,000,000 | Colonel 74 (rank 119) |
| 2,000,000 | **Colonel 100 (rank 145)** — the top |
| 100,000,000 | nothing at all: past the end of the rank table |

Hence 2,000,000: just past the top, because overshooting does not clamp, it
breaks the display. Measured, not guessed — the game reports the rank it
computed back in its round report, so setting a score, playing a round and
reading `rank` out of the database gives the curve directly.

This is separate from `-Persistence.AllUnlocksAlwaysUnlocked`, which makes a
session *treat* everything as unlocked and ignore the career. The launcher
leaves that off (`BF3_ALL_UNLOCKS=1` turns it on) precisely so the persisted
career is what the game reads back.

## What this trusts

The backend was written for a LAN, where every peer is someone you know, and
it is meant to stay on one: a LAN, or the overlay VPN that makes distant
machines into one. These checks are what hold that line.

**A peer's role is a claim, honoured only from the local network.**
`Util.preAuth` can turn a connection into a dedicated server, because the
beta's server dials the client hub (its `.bat` says :10041) and still needs the
server handlers — so the port alone cannot decide the role. But that role
carries everything dangerous there is: creating games, removing players, and
the round reports that write careers. So the upgrade is only honoured from an
address the dedicated server can actually be at. Giving *up* the role is
unguarded, because it only removes capability.

There used to be a list of addresses that widened this — for a backend on a
VPS with the game servers elsewhere — and removing it lost nothing. It was
never a credential: everything the 2011 dedicated server sends at PreAuth is
fixed build metadata (`CLNT`, `CVER`, `BSDK`, `MAC` and so on) with no field
an operator can put a token in, so the list trusted an address rather than a
server, and anyone who took over that host, or spoofed a source address onto
it, inherited the role. A game server that is not on your network joins your
overlay instead, which puts it in one of the local ranges and needs no list.

**A round report is only applied to players that server actually had.** The
persona ids come out of the packet, and ids are derived from names, so without
the check one report rewrites any career on the box for someone who never
logged in. Membership means "has held a slot in this game", not "holds one
now" — players leave before the round ends and still deserve their stats.
Values must be finite and in range, and reported names must look like stat
names before joining a title's list.

**Nothing in a body is believed past the bytes that are there.** Element
counts are bounded by the remaining length, varints by a continuation limit,
nesting by a depth limit, and every fixed-size read raises rather than running
off the end. Two of those are not tidiness: an unbounded list count and an
unbounded varint are an allocation loop and an arithmetic loop, not
exceptions, so the dispatcher's catch-all cannot see them — either one takes
the process down with every player on it.

**The redirector gives up on peers that go quiet.** Its handshakes have a deadline
and a cap on how many run at once; without both, a peer that connects and says
nothing holds a socket until the process runs out of them. An RSA key exchange
that does not check out continues with a random premaster and fails later at
Finished, so nothing distinguishes the ways it can be wrong.

**Still true by design:** there are no passwords. The login token is the player
name, so anyone who knows a name can be that player, and persona ids are a
hash of the name. New accounts are rate limited per address because each one
writes over a thousand stat rows that nothing collects — a brake on a flood,
not access control. This is a service for people you would let onto your
network: put it on a LAN or an overlay VPN, never on a public address. It
listens only on `BLAZE_IP` for that reason, and warns at every startup if that
address is a public one.

## About the SSLv3 layer

The client offers exactly two cipher suites, `TLS_RSA_WITH_RC4_128_SHA` and
`TLS_RSA_WITH_RC4_128_MD5`, over SSL 3.0 — all removed from OpenSSL years ago,
so no current `ssl` module can serve it. Rather than ship a vintage OpenSSL,
`sslv3.py` implements that one handshake directly.

**This is broken crypto by definition** (POODLE, RC4 biases) and exists only
because the 2011 client speaks nothing else. It protects a lobby address and a
made-up session key on your LAN. Do not reuse it for anything, and do not
expose the port to the internet.

### The certificate

Nothing ships one. On first start the backend writes `redirector.pem` into the
data directory — a fresh 1024-bit key and a self-signed certificate, generated
by `selfsign.py` in about a third of a second, so no two installations share a
private key. `BLAZE_CERT` points at your own if you would rather.

The game does not care whose certificate it is. Measured, not assumed: a
certificate reading `CN=blaze redirector`, with no mention of EA anywhere,
completes the handshake exactly as EA's own does. What it *does* care about is
the signature algorithm — the 2011 DirtySDK understands SHA-1 and rejects
SHA-256, and the failure looks precisely like a rejected certificate
(`SDK_ERR_BLAZE_CONN_FAILED`) rather than an unsupported algorithm. That is a
good half hour of your life if you have to find it twice.

Earlier versions shipped EA's leaked `gosredirector.ea.com` key pair, lifted
out of the repack's `redirector.exe`. There was never a reason to: the game
was not checking, and distributing somebody's private key is its own kind of
problem.

## Tests

```sh
cd blaze && pip install pytest && pytest -q
```

252 tests, none skipped. The interesting ones replay a **recorded session**
between the real BF3 alpha client/dedicated server and the original emulator:
every recorded request must be answered, and every recorded packet must
survive a decode/re-encode byte-for-byte (306 of 311 exactly; the other five
differ only by a trailing terminator the original omitted). The recording ships in
`tests/`, so they run by default — see `tests/harness.py`.

`test_sslv3.py` is the exception: the recording is of *decrypted* traffic, so
nothing in it reaches the SSL layer. Instead RC4 is pinned to published
vectors, the MAC and key expansion to the RFC 6101 formulas written out in the
test, and the handshake is run against a reference client that derives its own
keys. A server talking to itself agrees with itself however it splits the key
block, so only a peer that writes with the half the server reads with can tell
a correct split from a mirrored one. Verified by mutation: swapping the
read/write keys, mirroring the split, dropping the sequence number or content
type from the MAC, flattening the PRF salt and restarting RC4 per record are
all caught.

`test_hardening.py` pins what a hostile peer must not be able to do — see
*What this trusts* above. `test_handlers.py` walks the handler registry and
requires every registered command to answer, so handlers the recording never
reaches are exercised too, and so is anything registered later.
