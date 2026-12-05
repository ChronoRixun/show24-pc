# Agent guidance for MLB The Show 24 PC

These instructions apply to work in this repository and to pull-request review.

## Sources of truth

Start with [README.md](README.md), [server/README.md](server/README.md) and [experimental Linux build notes](docs/LINUX_BUILD.md). Read [the upstream README](docs/upstream-README.md) for inherited behaviour and the affected `gpu/`, `src/`, `server/` or `packaging/windows/` code for the current implementation.

Use `show24-local`, the default branch. It is based on [victorgbd/mlb_pc 0.4.5](https://github.com/victorgbd/mlb_pc). Keep upstream attribution, notices and source links intact. The frozen `main` branch preserves links used by earlier builds. Preserve source credits, third-party notices and licence boundaries.

## Content and privacy

Use the [contribution rules](CONTRIBUTING.md#what-belongs-in-git) for every file, test, log and attachment. Keep all game and firmware content, keys, disassembly/decompiler output, shader dumps, captures, game text beyond a few words, and personal data outside the tree. Use synthetic fixtures and document observable formats and behaviour in your own words. Keep original and modified game files, including mod packs built from them, out of this repository's pull requests, issues and attachments. See the [mod contribution rules](CONTRIBUTING.md#mods) and the launcher's [mod format documentation](https://github.com/ChronoRixun/show-pc-launcher/blob/main/docs/mods.md).

Run `python tools/check_no_game_content.py --staged` before every commit and review the staged content and its provenance yourself. Review exact-path allowlist entries against the Git blob and its provenance.

## Implementation and review

- Check shader and instruction semantics, descriptor/layout changes, synchronization, memory lifetime and VRAM pressure. Cover Vulkan capabilities and Pascal/Turing fallback paths as well as recent GPUs.
- Verify the local service keeps its loopback routing, existing save and progression formats, content revision mapping and protocol encoding. Use synthetic inputs for retry, older save and malformed-record cases.
- Preserve inherited credits and relevant notices. Keep `show24-local` changes scoped and keep companion launcher changes tied to the published set contract.

Review the code along its normal call paths. For a finding, give the file and line, trigger and consequence. Keep test data synthetic and report the tests, skips and remaining uncertainty. Get the maintainer's approval for publishing, releases, deployment, desktop testing or game launches.

## Validation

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

~~~bash
python tools/check_no_game_content.py --self-test
python tools/check_no_game_content.py --staged
python tools/check_no_game_content.py --all
~~~
