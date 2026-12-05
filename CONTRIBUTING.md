# Contributing to MLB The Show 24 PC

This repository contains the upstream native engine with Show 24 changes and a local Diamond Dynasty server. Launcher and companion set behaviour is documented in the [show-pc launcher](https://github.com/ChronoRixun/show-pc-launcher). You can contribute code, documentation, a reproducible bug report or test results. Reports in any language are welcome.

Use `show24-local`, the default branch. It is based on [victorgbd/mlb_pc 0.4.5](https://github.com/victorgbd/mlb_pc). Keep upstream attribution, notices and source links intact. The frozen `main` branch preserves links used by earlier builds.

## Send a pull request

1. Fork the repository on GitHub, clone your fork, and make a branch from the matching project branch.
2. Make one focused change. Use synthetic fixtures, record the game and build versions when relevant, and run the applicable tests below.
3. Stage the files, run the content guard, and read your staged diff before committing. Push your own branch to your fork, then open a PR into the branch named above. Describe the change, the tests you ran, and any validation you could not do.
4. Keep your name on your commits. PRs are merged with your name and the changelog credits contributors. Maintainer-authored commits use ChronoRixun and carry no attribution trailers.

## Build and test

Follow [Building in the README](README.md#building) for the MSYS2 CLANG64 toolchain and Vulkan dependencies. From the root in that shell:

~~~bash
git submodule update --init --recursive
bash build.sh
~~~

Standalone native test targets are defined in [the engine CMake file](gpu/CMakeLists.txt). On case-insensitive Windows filesystems, some older targets can pick up the checkout's `VERSION` in place of libc++'s `<version>` header. The POSIX build path also accepts `--test` with its Linux dependencies.

Run the Python engine tests from the root in MSYS2 CLANG64 so the native probe can load its runtime DLLs:

~~~bash
python -m unittest discover -s tests
~~~

Report skips for missing binaries or locally supplied game data. Debian-family Linux builds follow the separate [experimental instructions](docs/LINUX_BUILD.md).

## What belongs in Git

The repository holds our code and our words, never anything from the games. These rules apply to every new contribution. Ten existing upstream documentation images are pinned to their current bytes in the allowlist.

| OK to commit | Keep out of Git and PR attachments |
| --- | --- |
| Code you wrote, original documentation, and third-party code with its licence and attribution | Game executables such as `EBOOT` or `eboot.bin`, PKG/PFS pieces, extracted `param.sfo` or `param.json`, `sce_sys` contents, and game or console firmware `.sprx`, `.prx` and other libraries |
| Format and interoperability facts in your own words, including addresses, offsets, and short guard signatures | Console, game or local install keys and certificates, decompiled or disassembled listings, shader dumps and RenderDoc captures |
| Synthetic fixtures and hashes of known-good inputs | Extracted textures, models, audio, video, card art or catalogues, rosters and content dumps, saves, game text beyond a few words, game screenshots, and links to dumps or ROM sites |
| Version numbers, GPU and driver details, elapsed time, and redacted reproduction steps | User-profile paths, IP addresses, email addresses, account names or PSN IDs, passwords, tokens and other personal data |

Public bug and performance issues may include a small screenshot cropped to the problem. Mask names, IDs, IPs, full paths and tokens. Paste only the relevant, redacted log lines. Keep full albums, screenshots for decoration, raw logs, captures, saves and game files off GitHub.

## Mods

This GitHub repository does not host mod packs. Keep original and modified game files, including mod packs built from them, out of pull requests, issues and their attachments. Use your own copy of the game to test mods.

The launcher's [`docs/mods.md`](https://github.com/ChronoRixun/show-pc-launcher/blob/main/docs/mods.md) documents the mod format, including the `BBMODS1` manifest, the `mod-overlay-v1` capability, how directory redirects merge with the base tree, and why broken packs are skipped.

## Run the content guard

Use Git and Python 3.10 or newer from the repository root.

~~~bash
python tools/check_no_game_content.py --staged
python tools/check_no_game_content.py --all
python tools/check_no_game_content.py --self-test
~~~

`--all` checks the tracked Git index. Stage additions and updates first. To check a specific file on disk, pass its path in place of a flag. To run the staged check automatically, install [pre-commit](https://pre-commit.com/) and run `pre-commit install`. GitHub Actions runs the full check and the self-test.

Run the staged check before every commit. The guard looks for common signals. Review the staged content and its provenance yourself. An allowlist change needs maintainer review and names the rule, exact path, SHA-256 of the reviewed Git blob and a reason.

## Questions

For setup help, mod questions and discussion, join [The Show PC Community on Discord](https://discord.gg/uJ729Q9TYJ). Use the GitHub issue forms for reproducible problems or performance reports. Open [LEGAL.md](LEGAL.md) for rights-holder concerns.

## Resumen en español

Puedes informar de errores y hacer preguntas en español. Usa `show24-local` y conserva los créditos y las licencias de victorgbd y de los proyectos de origen.
Crea un fork y una rama para tu cambio. Ejecuta las pruebas aplicables y el control de contenido (`--staged` y `--all`) antes de abrir el PR. Tu contribución conserva tu nombre y aparece en el registro de cambios.

Este repositorio acepta código y documentación. Mantén los archivos del juego, originales o modificados, fuera de los PR, las incidencias y sus archivos adjuntos. Esto incluye los paquetes de mods creados a partir de archivos del juego. Tampoco adjuntes volcados, claves ni datos personales. En un reporte público puedes adjuntar una captura recortada que muestre el fallo y unas líneas del registro, con los datos personales ocultos. Para pedir ayuda, entra en [el Discord de la comunidad](https://discord.gg/uJ729Q9TYJ).
