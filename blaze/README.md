# blaze — a native Blaze backend for BF3 alpha/beta

A clean-room reimplementation of the repack's `BF3 Blaze Server`, written
against the protocol as the game actually speaks it. Pure Python 3 standard
library: **no Wine, no Twisted, no OpenSSL, no Python 2, no compiled deps.**

```sh
cd deploy
podman compose --profile blaze up -d  # the backend on its own
podman compose --profile alpha up     # backend + dedicated server + client
```

## Why replace the original

The original is Python 2.7 bytecode plus a Windows `redirector.exe`, so the
whole backend had to run under Proton just to serve a lobby. Decompiling it and
decrypting a captured SSL session with the key embedded in the binary turned up
more than an old runtime: the protocol layer built packets as **hex strings**
and searched them with `str.find`, and several state holders were mutable
*class* attributes shared by every connection.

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

Five bugs fixed here, each found by diffing against a recorded session: map
entries leaking between connections, an integer decoder that returned 0 for any
value with a continuation byte (and lost bit 6 for 64–127), a string reader
that garbled anything over 126 bytes, `getVar` returning garbage instead of
failing for a missing tag, and stats replies that answered the wrong command
id.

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
| `--show WHAT` | | `summary` | `summary`, `players`, `games`, or a player's name |
| `--title NAME` | | both | Limit `--show` and `--unlock` to `alpha` or `beta` |
| | `BLAZE_CERT` | `redirector.pem` in the state directory | The redirector's certificate, generated on first start |
| | `BLAZE_REDIRECTOR_PORT` | 42127 | |
| | `BLAZE_CLIENT_PORT` | 10041 | Where clients are sent |
| | `BLAZE_SERVER_PORT` | 10071 | Where dedicated servers are sent |

### The address a player is told to connect to

At `joinGame` the backend hands over the address the dedicated server reached
*it* from, copied onto both halves of the `EXIP`/`INIP` pair, with the port as
the server reported it. Not the address the server announced about itself:
those match on a LAN and part company as soon as a machine has more than one.
The observed address is reachable by construction, because the server used it
to get here and the player is on the same network.

There is no public-address setting and no port override. The first was removed
because rewriting the host to the backend's public IP is right only when
backend and game server sit behind one NAT. On a VPS with the servers elsewhere
it sent every player to the VPS, where nothing listens. The second could not be
useful: servers past the first take 25202, 25204 and up, and one number cannot
follow them.

Local means 10/8, 172.16/12, 192.168/16, 127/8, 169.254/16 and 100.64/10, plus
`::1/128`, `fc00::/7` and `fe80::/10`. That 100.64/10 is where Tailscale and
Netbird put their overlays, which is what makes an overlay the answer here. The
ranges are written out in `state.py` rather than taken from
`ipaddress.is_private`, which on 3.13 calls 100.64/10 public and the
documentation range 203.0.113.0/24 private.

Nothing here punches through a NAT. Gameplay is direct UDP to that address,
that needs both ends to cooperate, and the 2011 client is a fixed binary that
never will.

## One career per game title

The Alpha Trial and the Open Beta are different games, with different stat
lists and progression. Everything persisted is keyed by **title**, taken from
the service name in the PreAuth handshake:

| Service name (`CDAT.SVCN`) | Title |
|---|---|
| `battlefield-3-pc-trial` | `alpha` |
| `battlefield-3-pc-beta` | `beta` |
| `battlefield-3-pc` | `retail` |
| anything else | slugified service name |

A handler physically cannot reach another title's data: it is handed a
`TitleStore` bound to its connection's title, not the database itself.

## Inspecting the database

```sh
podman compose --profile blaze run --rm blaze --show patrick --title beta
```

Players arrive named `username@machine`. A name matches either the whole thing
or the part before the `@`, so the bare `patrick` finds every career it stands
for: one per title, per machine that person plays from.

The schema is plain SQLite, so `sqlite3 blaze.db` works too:

```sql
SELECT name, value FROM stats
  WHERE title = 'alpha' AND persona_id = 15228897 AND value != 0;
```

Player directories from the repack's file-based backend are imported on first
start and moved aside to `users.imported/`. The schema has one version, and a
database stamped with any other is refused rather than half-read; when there is
something to migrate from, the migration belongs in `Storage._check_schema`.

## Game IDs

Ids count up across restarts from `MAX(blaze_game_id) + 1`, are shared across
titles so two builds never collide, and are not released when a game ends.

**GameID 1 is matchmaking**, and no game is ever given it: a client asking for
it lands on a live server of its own title, picked at random among those with
room. Real games are therefore numbered from **2**, and asking for one means
that game. If it is not running, belongs to the other title, or is full, the
join is refused rather than quietly swapped: with several servers up, landing
somewhere you did not ask for is worse than being told no.

Title scoping is not cosmetic. With an alpha server on game 2 and beta servers
on 3 and 4, matchmaking for a beta client has to skip game 2 or the player
writes the wrong career.

Matchmaking has to be an id rather than 0 because the client cannot say "any":
launched with `gameid="0"` it decides there is nothing to reserve and exits
without sending `joinGame`. 1 is also what the repack's `.bat` files hardcode.

## Several servers at once

One backend serves any number of dedicated servers, of either title. Each
registers its own game on connect, and losing one leaves the others alone. A
second server of the *same* title needs its own compose project (`-p`), or it
takes over the first one's container.

```sh
podman compose --profile blaze up -d                                # one backend
podman compose --profile beta-server up                             # game 2
SERVER_ID=2 podman compose -p bf3-srv2 --profile beta-server up     # game 3
SERVER_ID=1 podman compose --profile alpha-server up                # game 4, other title
```

Connections are named by `ip:port` and peers report their build, SDK, platform
and MAC in the hello, which is what tells servers apart when they share a host:

```
game 2 registered by 'beta srv 1' on 127.0.0.1:25200 (lan 192.168.13.10:25200):
    title=beta slots=64 pingsite=ams uuid=cb4c03af-b1d1-4914-915f-1dd146dfe8e1
patrick joining game 2 in slot 1: from 127.0.0.1:52118, 1/64 slots taken
```

`BLAZE_LOG=DEBUG` adds a line per command and names any gap:

```
nothing implements client 0x0007/0x000a — answering it empty
```

A command nothing has ever registered has no name either, so it shows as
component and command in hex. `0x0007` is Stats.

## Stat definitions

Each build's stat list is read out of that build. `PersistenceData.Values` in
`persistence/valuetemplates/multiplayertemplate` is the template the client
checks a served name against, and each list is that template walked: 1,030
stats for the Alpha Trial, 1,371 for the Open Beta, in each build's own order.

The rank table and unlock ladders in `progression/<title>.json` come from the
same reading of `persistence/ranks/rankparams`, `persistence/scoring/scoring`
and `persistence/unlocks/mpstaticunlocks`. They check against themselves: every
unlock each rank names resolves against the build's own inventory with nothing
left over, and both builds yield 46 ranks numbered without a gap from 0 to
950,000 points.

The repack's own list could not be used. It is the **retail** one, holding
Close Quarters, Armored Kill, Aftermath and End Game stats (`xp2rgm_00`,
`c_trXP5__ki_g`, …) that no 2011 build ever had, and it fits neither build in
either direction.

**Too much.** A build only tolerates stats it has a slot for, and logs
`BlazeStorageHelper.cpp(117): Warning: Attempting to retrieve stat 'X' not in
template` for every name its template does not define. That warning is about
the **server's** list, not the build's. Served the repack's 1,432 names, the
Open Beta rejected 739. That leaves 693 the two lists share, and 678 of the
beta's own that the repack never heard of.

**Too little.** A build only *reports* stats its template defines, so a
reported name proves it knows that one, and a name it knows but is not served
is a value stored and never handed back: a career that appears to reset every
session. Applying a round report therefore widens the list too. No rare edge,
this: a recorded Alpha Trial round reports 18 stats, **15 of which are in no
file the repack ships**, and the first Open Beta round after reporting was
switched on reported 26, of which **22** were not being served. Widening can
only add a name the build has just used, so a list that only grows stays
correct. A widened name lands in `player_statcategory`.

`stats/<title>.list` wins for its title; failing that, per-group `.txt` files
under `stats/<title>/` in the state directory; failing that, `stats/default/`,
which is what `--import-stats` fills. Bundled lists are installed at startup
and never overwrite one already in the state directory, so editing a list by
hand is the supported way to correct it.

Round reports are **deltas** (`Using delta stats processing`). Score and
counters are added to the career; rank, elo and the award rows replace it.

## Unlocks

BF3 has no "unlocked" flag. Every unlock is gated on a stat: an attachment
appears once its weapon's kill counter passes a threshold, a rank once the
score does. Unlocking everything means putting those counters past every one.

```sh
podman compose --profile blaze run --rm blaze --unlock patrick --title beta
```

It sets `sc_*` (score), `*__kwa_g` / `*__sw_g` (kills with a weapon, which gate
its attachments and service star), `*__ki_g` (kills in a vehicle), every
`r<NN>_00` rank award, and `rank`. Deaths and elo are left alone, and the
values are absolute, so re-running it changes nothing. Two of the three numbers
are the build's own, out of `progression/<title>.json`:

* **A score bucket that gates a ladder** gets what its last rung asks: 41,000
  for the Alpha Trial's assault kit, 260,000 for the Open Beta's, 94,200 for
  either build's main battle tank.
* **A weapon or vehicle counter** gets the last gate its build defines: 350
  kills, from `persistence/gatelist/mainweapongatelist18`.
* **A bucket that gates nothing** gets the measured number below.

**Rank comes from score, not from the `rank` stat.** The rank table in the game
data ends at rank 45 (950,000 points, the last rank that unlocks anything); the
client keeps going, computing Colonel service stars above it. That part is
measured, not read, and the curve is shallow *and bounded*:

| score | rank shown |
|---|---|
| 1,000,000 | Colonel 74 (rank 119) |
| 2,000,000 | **Colonel 100 (rank 145)**, the top |
| 100,000,000 | nothing at all: past the end of the rank table |

Hence 2,000,000: just past the top, because overshooting does not clamp, it
breaks the display. The game reports the rank it computed back in its round
report, so setting a score, playing a round and reading `rank` out of the
database gives the curve directly.

Separate from `-Persistence.AllUnlocksAlwaysUnlocked`, which makes a session
*treat* everything as unlocked and ignore the career. The launcher leaves that
off (`BF3_ALL_UNLOCKS=1` turns it on) so the persisted career is what the game
reads back.

## What this trusts

Written for a LAN, and meant to stay on one: a LAN, or the overlay VPN that
makes distant machines into one. These checks hold that line.

**A peer's role is a claim, honoured only from the local network.**
`Util.preAuth` can turn a connection into a dedicated server, because the
beta's server dials the client hub (its `.bat` says :10041) and still needs the
server handlers, so the port alone cannot decide the role. That role carries
everything dangerous there is: creating games, removing players, and the round
reports that write careers. Giving *up* the role is unguarded, since it only
removes capability.

An address allowlist used to widen this, and removing it lost nothing. It was
never a credential. Everything the 2011 dedicated server sends at PreAuth is
fixed build metadata (`CLNT`, `CVER`, `BSDK`, `MAC`) with no field for a token,
so it trusted an address rather than a server, and whoever took that host over,
or spoofed a source address onto it, inherited the role.

**A round report is only applied to players that server actually had.** Persona
ids come out of the packet and are derived from names, so without the check one
report rewrites any career on the box, for someone who never logged in.
Membership means "has held a slot in this game", not "holds one now": players
leave before the round ends and still deserve their stats. Values must be
finite and in range, and reported names must look like stat names.

**Nothing in a body is believed past the bytes that are there.** Element counts
are bounded by the remaining length, varints by a continuation limit, nesting
by a depth limit, and every fixed-size read raises rather than running off the
end. Two of those are not tidiness: an unbounded list count and an unbounded
varint are an allocation loop and an arithmetic loop, not exceptions, so the
dispatcher's catch-all cannot see them and either takes the process down with
every player on it.

**The redirector gives up on peers that go quiet.** Handshakes have a deadline
and a concurrency cap; without both, a peer that connects and says nothing
holds a socket until the process runs out of them. An RSA key exchange that
does not check out continues with a random premaster and fails later at
Finished, so nothing distinguishes the ways it can be wrong.

**There are no passwords, by design.** The login token is the player name, so
anyone who knows a name can be that player, and persona ids are a hash of the
name. New accounts are rate limited per address because each writes over a
thousand stat rows that nothing collects: a brake on a flood, not access
control. Put this on a LAN or an overlay VPN, never on a public address. It
listens only on `BLAZE_IP` for that reason, and warns at startup if that
address is public.

## The SSLv3 layer

The client offers exactly two cipher suites, `TLS_RSA_WITH_RC4_128_SHA` and
`TLS_RSA_WITH_RC4_128_MD5`, over SSL 3.0. All of it was removed from OpenSSL
years ago, so no current `ssl` module can serve it, and rather than ship a
vintage OpenSSL, `sslv3.py` implements that one handshake.

**This is broken crypto by definition** (POODLE, RC4 biases) and exists only
because the 2011 client speaks nothing else. It protects a lobby address and a
made-up session key on your LAN. Do not reuse it, and do not expose the port.

Nothing ships a certificate. On first start the backend writes
`redirector.pem`: a fresh 1024-bit key and a self-signed certificate from
`selfsign.py`, about a third of a second's work, so no two installations share
a private key. `BLAZE_CERT` points at your own if you would rather. Earlier
versions shipped EA's leaked `gosredirector.ea.com` pair out of
`redirector.exe`, which was never necessary and is its own kind of problem.

The game does not care whose certificate it is: one reading `CN=blaze
redirector` completes the handshake exactly as EA's does. It does care about
the signature algorithm. The 2011 DirtySDK takes SHA-1 and rejects SHA-256, and
the failure looks precisely like a rejected certificate
(`SDK_ERR_BLAZE_CONN_FAILED`) rather than an unsupported algorithm. That is a
good half hour of your life if you have to find it twice.

## Tests

```sh
cd blaze && pip install pytest && pytest -q
```

252 tests, none skipped. The interesting ones replay a **recorded session**
between the real BF3 alpha client and dedicated server and the original
emulator: every recorded request must be answered, and every recorded packet
must survive a decode/re-encode byte-for-byte (306 of 311 exactly, the other
five differing only by a trailing terminator the original omitted). The
recording ships in `tests/`, so they run by default. See `tests/harness.py`.

`test_sslv3.py` is the exception, since the recording is of *decrypted* traffic
and never reaches the SSL layer. RC4 is pinned to published vectors instead,
the MAC and key expansion to the RFC 6101 formulas written out in the test, and
the handshake runs against a reference client that derives its own keys.

That client is the point: a server talking to itself agrees with itself however
it splits the key block. Verified by mutation, and swapping the read/write
keys, mirroring the split, dropping the sequence number or content type from
the MAC, flattening the PRF salt and restarting RC4 per record are all caught.

`test_hardening.py` pins what a hostile peer must not be able to do; see
*What this trusts* above. `test_handlers.py` walks the handler registry and
requires every registered command to answer, so handlers the recording never
reaches are exercised too, and so is anything registered later.
