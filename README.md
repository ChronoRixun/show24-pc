# show24-pc

MLB The Show 24 on PC, with Diamond Dynasty against a local server.

This project runs your own copy of the PlayStation 4 game *MLB The Show 24* (`CUSA43942`) on a Windows PC
through a native engine: the game's own code runs directly on Windows, with a Vulkan renderer for the PS4
GPU. A small server that runs on your own machine answers the game where its online services used to, so
Diamond Dynasty can be played offline. No game files are included: you bring your own unpacked copy of the
game (the folder with `eboot.bin`, `PS4\`, `sce_module\` and `sce_sys\`).

**Based on [victorgbd/mlb_pc](https://github.com/victorgbd/mlb_pc) 0.4.5.** The port itself (the loader and
runtime, the renderer, the original launcher and the packaging) is victorgbd's work and that of the projects
listed under [Credits](#credits). What this port adds is listed under
[What this port adds](#what-this-port-adds). Upstream's own README is kept in
[docs/upstream-README.md](docs/upstream-README.md).

**Status:** Stable [0.1.5](https://github.com/ChronoRixun/show24-pc/releases/tag/set-v0.1.5) (show-pc launcher 1.1.0 or later) and Beta [0.1.8-beta.1](https://github.com/ChronoRixun/show24-pc/releases/tag/set-v0.1.8-beta.1) (launcher 1.8.0 or later), with [head-to-head play over the internet](#head-to-head-beta) in the Beta.

**Community:** join [The Show PC Community on Discord](https://discord.gg/uJ729Q9TYJ) for help, news and opponents for the head-to-head beta.

## What you will need

- Windows 10 (1903 or later) or 11, 64-bit, and a graphics card with Vulkan support and current drivers.
- Your own, legally obtained copy of MLB The Show 24 for PS4 (`CUSA43942`), version 1.00, unpacked. An
  unpacked 1.21 update can be selected as well, but it is not used to play yet (see below).

## How to play

You play through the [**show-pc launcher**](https://github.com/ChronoRixun/show-pc-launcher/releases) (1.1.0 or later), one launcher
with a tile for each supported game.

1. In the launcher's MLB The Show 24 tile, choose **Set up**, select your unpacked game folder and pick an
   install folder. Your game folder is used in place and is not changed.
2. The launcher downloads the engine and the local server from this repository's releases and checks each
   download before installing it.
3. Press **Play**. The first start prepares the game files and compiles shaders, so the title screen can
   take a couple of minutes to appear. Later starts are quicker.

**Game versions.** The launcher recognises the 1.00 base game and the 1.21 update (it checks the size and
SHA-256 of `eboot.bin`). Play always runs **1.00** for now: running 1.21 needs a merged base-and-update
folder, which the launcher does not make yet.

**First start.** A new profile asks four questions: favourite team, gameplay style, difficulty (with dynamic
difficulty) and Options Explorer. Answer **No** to Options Explorer; Yes leads into a practice game before
the main menu.

## Diamond Dynasty

Seen working in the game:

- Sign-in against the local server, the roster download ("Live Roster" notice), creating your Diamond
  Dynasty team and the Diamond Dynasty hub.
- A card pool of 2,790 Live Series cards built from your game's own roster files; the squad and its edits;
  buying and opening packs with Stubs.
- Play vs. CPU, with the result read by the server.
- Conquest and Mini Seasons games that count: XP on the season path, Stubs and missions.
- The season path, Programs, the Team Affinity track, the Showdown draft, starting a Moment, Collect and the
  Exchanges list.
- With content r21 (checked on game version 1.21): the 35-stop season path; Team Affinity division pages with
  their tasks and Moments, where a won Moment credits its row; Other Programs and their Moments; the Moments
  screen outside Diamond Dynasty; Classic Mini Season with its 24 goals and their rewards; Batter Up 2's
  start and goals; captioned Showdown covers.

The missions, programs, Team Affinity, Moments, Conquest maps, Mini Seasons, Showdowns and season path are
data files written for this project, in [`server/content/CUSA43942/r21/`](server/content/CUSA43942/r21/manifest.json):
a 35-stop season path with a repeating bonus, Team Affinity chapters for all six divisions, nine Mini
Seasons, a Moments screen with 13 groups and 58 Moments, three Conquest maps and two seven-tile Showdowns.
Their layout follows the retail game; the cards, packs and rewards come from your own game's disc.

## Head-to-head (beta)

Head-to-head play over the internet is in the **Beta** channel only: Show 24 Beta 0.1.8-beta.1 or later with the
show-pc launcher 1.8.0 or later. The stable release stays single-player. Matches start from the game's own menus.

1. On the MLB The Show 24 page in the launcher, choose **Manage updates** and set the game to **Beta**. Then choose **Check for updates**, **Download** and **Update engine and server**.
2. Turn on **Play online**, confirm your online name and press **Play**. Both players need the same Beta version
   and matching roster mods.
3. Open **Diamond Dynasty** and choose a mode.

**Modes (all 1 vs 1)**

- **Ranked Seasons** with your own squad: climb the rating ladder, check Standings and earn rewards in the Ranked
  Forever Program.
- **Events:** **Moonshot: Forever**, a three-inning event with Common pitchers. The handbook shows its rules; it has
  a win reward track and a leaderboard.
- **Battle Royale:** draft a squad and play three-inning games for rewards in the **BR Forever Program**. A run
  ends at 12 wins or 2 losses.
- From earlier betas: Diamond Dynasty **Casual**, friend challenges and **Online Rated** with MLB teams.

Entry is free. Your squad, progress and rewards are saved on your PC.

**How it works.** Your game still talks only to the local server on your PC. For a match, that server asks the
project's pairing service to pair you with another player and relays the game between the two PCs.

**What this beta is for.** So far, matches have been tested between PCs on the same home network through the
pairing service. Play between different networks and over real distances is what this beta tests.

**Known display limits on game version 1.00**

- Moonshot win rewards show rarity art in place of player cards.
- Programs leave out the **Ends In** timer.
- The Ranked ladder leaves claimed stops unmarked.
- Ranked **Highest Rating** can show a wrong number.

Once you have played on 0.1.8-beta.1, the launcher does not roll back to the earlier online betas.

**Finding opponents and reporting.** Post in **#find-a-match** on [Discord](https://discord.gg/uJ729Q9TYJ) to find
an opponent. Tell us how your matches go in **#h2h-reports**, including when they work. For crashes and other
bugs, use the [issue forms](https://github.com/ChronoRixun/show24-pc/issues/new/choose).

## Known limits

- Tested on a few PCs so far.
- The launcher runs game version 1.00. The engine and server also run version 1.21 (the version the content
  was checked on), started by hand.
- Not seen in the game yet: a full Showdown run on the seven-tile board (the picks after a won tile, the
  final), an exchange trade that reaches its total, and the themed Mini Seasons.
- Not available: Storylines. The Community Market is empty offline.
- The stable release is single-player. Head-to-head play is in the Beta channel; see [Head-to-head (beta)](#head-to-head-beta).
- Showdown perk picks: the game has art for only seven perks, all Bronze, so Gold and Diamond picks show
  Bronze perks and the perk rounds run out after about three tiles.
- On game 1.00 the hub's season box reads "OBJSTASH99".
- Trophies are off.

<a id="what-this-fork-adds"></a>
## What this port adds

- **A local service in the engine** (`gpu/bbnet/local_service.cpp`). When the engine is started with
  `--local-service-ca <ca.pem>` and the game folder is a supported build (MLB The Show 24 1.00 or 1.21),
  the game's online services resolve to `127.0.0.24` on the same PC and the game accepts that certificate
  authority. Without the option the engine behaves as upstream. Also: a fix that lets Play vs CPU start on
  1.00, buffered log output, build paths kept out of release builds, and the renderer changes made for MLB
  The Show 23.
- **A local server** in [`server/`](server/README.md) (MIT licence): a stand-in for the game's online
  services that runs on the player's own PC and listens on `127.0.0.24` only. It never contacts Sony's or
  MLB's servers, and no game files are included.
- **Releases for the show-pc launcher** (see [Release layout](#release-layout)).

## What's in this repository

| Path | What it is |
|---|---|
| `gpu/`, `src/`, `third_party/`, `build.sh` | The native engine: upstream's port plus the local service |
| `scripts/` | The preparation scripts that turn your game folder into what the engine starts |
| [`server/`](server/README.md) | The local server (MIT) |
| `launcher/`, `packaging/`, `run.py` | Upstream's own launcher and Windows package. They still build, but their update check points at upstream; this port's releases are made for the show-pc launcher |
| [`docs/`](docs/MLB_PORT.md) | Upstream's port notes (fixes, settings, known gaps) and [its README](docs/upstream-README.md) |

Branches:

| Branch | What it is |
|---|---|
| `show24-local` | MLB The Show 24: upstream's port plus the local service and the server (this README) |
| `main` | Kept frozen as the upstream mlb_pc 0.4.5 base this port was built on. Contributions back to upstream are staged in [ChronoRixun/mlb_pc-upstream](https://github.com/ChronoRixun/mlb_pc-upstream) |

The MLB The Show 23 engine lives in the show23-pc project. The tags `show23-0.2.0` and `show23-0.2.7` stay
here, so the source notices of its older builds keep resolving.

### Release layout

A runtime release is tagged `set-v<version>` (for example `set-v0.1.0`) and has these files:

| File | Contents |
|---|---|
| `set.json` | The set's description: game (`show24`), version, channel, the lowest launcher version, and for each part its file name, size and SHA-256 |
| `show24-emulator-<version>.zip` | The engine: `bb-probe.exe` built from this branch, its DLLs, licences, `SOURCE.txt`, default settings and the preparation scripts |
| `show24-server-<version>.zip` | The local server from `server/`, with an embedded Python |
| `show24-profile-<version>.zip` | The game profile defaults |
| `SHA256SUMS.txt` | SHA-256 of every other file in the release |

The launcher reads `set.json`, downloads the parts it does not have yet and checks each against its
size and SHA-256 before installing it. A part's version is the set in which its ZIP last changed. Each
engine ZIP names the branch and commit it was built from in `SOURCE.txt`. Upstream's own `v<VERSION>`
releases and its launcher's update check stay with `victorgbd/mlb_pc`.

## Building

These are upstream's build instructions, unchanged except for the note on build paths. Install
[MSYS2](https://www.msys2.org) (`winget install MSYS2.MSYS2`), open the **MSYS2 CLANG64** shell and install
the toolchain and libraries:

```bash
pacman -S --needed git patch \
  mingw-w64-clang-x86_64-{toolchain,cmake,ninja,pkgconf,python} \
  mingw-w64-clang-x86_64-{vulkan-headers,vulkan-loader,vulkan-memory-allocator,glslang} \
  mingw-w64-clang-x86_64-{sdl3,fmt,boost,robin-map,xxhash,ffmpeg,zydis} \
  mingw-w64-clang-x86_64-{spirv-tools,spirv-headers,spirv-cross} \
  mingw-w64-clang-x86_64-{protobuf,openssl,zlib,miniupnpc,nlohmann-json}
```

magic_enum, miniz, xbyak and the other libraries MSYS2 does not package are submodules. Then,
in the repository:

```bash
git submodule update --init --recursive
bash build.sh                           # out/bb-probe.exe, out/bb-gpu-capabilities.exe, out/bb-play.exe
BB_GAME_DIR=C:/path/to/CUSA43942 python run.py
python launcher/mlb_launcher.py         # the launcher, from a python.org Python with Pillow
bash packaging/windows/package_mlb.sh   # dist/mlb-windows/ and dist/mlb-windows.zip
```

`build.sh` records source file names relative to the repository (`./gpu/...`, `./src/...`), so a
release build carries no paths of the build machine; `BB_PREFIX_MAP=OFF bash build.sh` keeps the
absolute paths for local debugging.

`run.py` starts the game the way upstream does, without the local service. To play Diamond Dynasty from your
own build, start the server and the engine as described in
[server/README.md](server/README.md#running-it-by-hand). The Linux build (experimental), the `BB_*` settings
of `run.py`, and upstream's packaging and update check are described in
[docs/upstream-README.md](docs/upstream-README.md#linux-experimental) and [docs/MLB_PORT.md](docs/MLB_PORT.md).

## Credits

This port is based on [mlb_pc](https://github.com/victorgbd/mlb_pc) by victorgbd, version 0.4.5: the port
and everything it builds on is his work and that of the projects below. The local server is derived from
the local server of the show23-pc project.

This port stands on the work of these projects:

- [bloodborne_pc](https://github.com/deadinside28/bloodborne_pc) (bbport) by deadinside28: the
  loader, the HLE runtime and the approach of running the PS4 executable directly; its Windows
  port and launcher are by [Supermedo](https://github.com/Supermedo). MLB came to it through the
  Uncharted collection port built on the same base.
- [shadPS4](https://github.com/shadps4-emu/shadPS4): the Vulkan renderer for the PS4 GPU (video
  core, shader recompiler, Gnm/VideoOut drivers) and the PKG/PFS code.
- [ps4-pkg-tools](https://github.com/xXJSONDeruloXx/ps4-pkg-tools): installing the game from its
  PKG files.
- [FSR-Vulkan](https://github.com/FireBurn/FSR-Vulkan) (AMD FidelityFX): FSR 1 upscaling and
  sharpening.
- [LibAtrac9](https://github.com/Thealexbarney/LibAtrac9): the game's audio.
- [SDL](https://github.com/libsdl-org/SDL): window, input and audio output.
- [Dear ImGui](https://github.com/ocornut/imgui), [sirit](https://github.com/shadps4-emu/sirit),
  [xbyak](https://github.com/herumi/xbyak), [Zydis](https://github.com/zyantific/zydis),
  [magic_enum](https://github.com/Neargye/magic_enum), [miniz](https://github.com/richgel999/miniz),
  [Vulkan Memory Allocator](https://github.com/GPUOpen-LibrariesAndSDKs/VulkanMemoryAllocator),
  [Vulkan-Headers](https://github.com/KhronosGroup/Vulkan-Headers),
  [SPIRV-Tools](https://github.com/KhronosGroup/SPIRV-Tools), [glslang](https://github.com/KhronosGroup/glslang),
  [fmt](https://github.com/fmtlib/fmt), [Boost](https://www.boost.org),
  [robin-map](https://github.com/Tessil/robin-map), [xxHash](https://github.com/Cyan4973/xxHash),
  [FFmpeg](https://ffmpeg.org), [protobuf](https://github.com/protocolbuffers/protobuf),
  [OpenSSL](https://www.openssl.org), [zlib](https://zlib.net), [miniupnpc](https://github.com/miniupnp/miniupnp),
  [cpp-httplib](https://github.com/yhirose/cpp-httplib), [wepoll](https://github.com/piscisaureus/wepoll),
  [half](https://half.sourceforge.net), [nlohmann/json](https://github.com/nlohmann/json),
  [stb](https://github.com/nothings/stb), [DejaVu fonts](https://dejavu-fonts.github.io) and
  [Kenney input prompts](https://kenney.nl/assets/input-prompts).
- Launcher: Python, [Pillow](https://python-pillow.org), [tkinterdnd2](https://github.com/Eliav2/tkinterdnd2)
  and [PyInstaller](https://pyinstaller.org).

## Licence

The engine is GPL-2.0-or-later ([LICENSE](LICENSE)). The renderer is built on shadPS4 (GPL-2.0-or-later); the
licences of the bundled libraries are in `packaging/windows/licenses/` and ship in the package; each release's
engine ZIP carries the notices of the libraries it contains. The local server in `server/` is under the MIT licence
([server/LICENSE](server/LICENSE)).

## Disclaimer

This is an unofficial fan project. It is not affiliated with, endorsed by or sponsored by Sony Interactive
Entertainment, San Diego Studio, Major League Baseball, the MLB Players Association or any of their partners.
"MLB The Show", "MLB" and the related names and logos are trademarks of their owners; they appear here only
to say which game this project works with.

- No game files are included in this repository or in its releases, and none will be.
- You need your own legally obtained copy of the game. This project does not provide, link to or explain how
  to obtain game files, decryption keys or tools that bypass copy protection; requests for them, and links
  to them, will be removed.
- The project never connects to Sony's or MLB's servers. Diamond Dynasty runs against a local server on your
  own PC.
- The software is provided as is, without any warranty (see [LICENSE](LICENSE) and
  [server/LICENSE](server/LICENSE)).

*Proyecto no oficial, sin relación con Sony Interactive Entertainment, San Diego Studio, MLB ni la MLBPA. No
incluye archivos del juego: necesitas tu propia copia legal. No se facilitan archivos del juego, claves ni
herramientas para saltarse la protección anticopia. No se conecta a los servidores de Sony ni de MLB:
Diamond Dynasty funciona con un servidor local en tu propio PC.*
