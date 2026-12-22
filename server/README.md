# Local server for MLB The Show 24

`olserver.py` is a local stand-in for the online services of MLB The Show 24 (PS4, CUSA43942), so that
Diamond Dynasty can be played offline on the native engine in this repository. It is derived from the
Show 23 local server in the `show23-pc` project. It listens on the loopback address `127.0.0.24` only
(ports 10000 and 10080); the engine's local service sends this title's service names there, so a Show 23
server on `127.0.0.1` can run at the same time. It never contacts Sony's or MLB's servers.

Only the Python standard library is required. Pillow is used for pictures when it is available. The
server makes its own certificate authority and server certificate on first use; none are included here.

The server code in this folder is under the MIT licence (`LICENSE` here). The rest of this repository,
the native engine, is GPL-2.0-or-later.

## How the show-pc launcher uses it

The show-pc launcher's Show 24 tile downloads the server as the `show24-server-<version>.zip` part of a
`set-v<version>` release of this repository (with an embedded Python) and runs it for each Play:

```text
python olserver.py gen-certs --install <install folder>    once, before the first Play
python olserver.py run --install <install folder>          with SHOW24_BUILD=0100
```

With `--install` the server reads and writes only the launcher's install layout:

| What | Where |
|---|---|
| The game folders | read from `data/games/CUSA43942/game.json`, the record the launcher writes at setup |
| Diamond Dynasty progress, certificates and keys | `data/profiles/default/server/` |
| Copies the server makes of the progress | files in the same folder whose names start with `state.`; to start over, close the game and the launcher, then move every file whose name starts with `state.` to another folder |
| Logs | `data/logs/` |
| Reply files, message tables and content | `replies/`, `tables/` and `content/` beside `olserver.py` |

On first start it reads the roster files of the base game and writes the card pool (2,790 Live cards)
into the install's server data folder. A missing record, a game folder that has moved, or a missing reply
folder or message table stops it with a one-line message.

## Running it by hand

Without `--install` the server uses a development layout: it keeps its state, certificates and card data
in `work/` and its logs in `logs/server/`, both at the top of this repository (both are ignored by git).

```text
set SHOW24_BASE=<unpacked 1.00 base game folder>
set SHOW24_UPDATE=<unpacked 1.21 update folder>      optional
set SHOW24_BUILD=0100                                0100 or 0121: the build the game runs
python server\olserver.py gen-certs                  make the certificate authority and server certificate
python server\olserver.py selftest                   codec and TLS round trip against itself
python server\olserver.py run                        listen on 127.0.0.24:10000 and 10080
```

Then start the engine on the prepared base game with `--app0 <base folder>` and
`--local-service-ca <repository>\work\ca.pem`: the engine checks that the game is a supported build
(1.00 or 1.21), sends the game's services to this server and accepts that certificate authority.
The `setup` and `play` commands of the Show 23 server (its manual mode) are not part of the Show 24
server.

## What is here

| Path | Contents |
|---|---|
| `olserver.py` | Transport, message codec and every request handler |
| `roster_decode.py` | Reads the game's roster files: player records, looks, pitch data, the disc card pool and picture index |
| `card_import.py` | Imports special cards and their pictures from the official MLB The Show 24 site into the local catalogue (`olserver.py import-cards --install <folder> [--pictures]`) |
| `showdown_covers.py` | Builds the captioned Showdown cover pictures from the game's own Showdown art at server start |
| `replies/` | Fixed answers for a handful of requests, as XML written for this project |
| `tables/ol-messages-CUSA43942-<build>.csv` | Names and type ids of the game's message kinds, for builds 1.00 and 1.21 |
| `content/CUSA43942/r21/` | The authored Diamond Dynasty content (programs, Team Affinity, missions, Conquest, Moments, Mini Seasons, Showdown, season path, choice packs) |
| `content/CUSA43942/r19/` | An older revision the server still reads for Batter Up 2 runs started before r20 |
| `content/CUSA43942/r7/` | An older revision the server still reads for Conquest runs started before r16 |

## Rules the handlers follow

- An unknown request gets a valid, empty answer, never an error.
- A change to the player's state and the reward that goes with it are saved in one write.
- A request that arrives twice has its effect once.
- Nothing that is the only way to earn something is one-time or capped.
