# Game file overlays

The launcher validates enabled packs against the selected game and writes a per-launch
manifest in `<install>/data/mods`. It opens that manifest for reading during Play and
passes its path to the engine as `BB_MODS_MANIFEST`. Play removes the manifest when
the session ends. An empty overlay needs no manifest. The server starts with the
normal game files.

The manifest is UTF-8 text. Its first line is `BBMODS1`, followed by tab-separated
`F <destination> <pack-folder/source>` or `R <destination> <app0/source>` records.
The format allows up to 4,096 records with up to 480 UTF-8 bytes per field.
An `F` source must be an ordinary file below the manifest's parent directory.
An `R` source must be an ordinary file or directory below the original app0 root.
The engine validates every record before using the table. A rejected manifest
produces a diagnostic and leaves the ordinary filesystem active.

Guest open, stat, access and directory reads share the same overlay for relative
game paths, `/app0` and `/hostapp`. Matching is ASCII case-insensitive. Later
records take priority at the same path or over an earlier subtree. A redirect
uses the original on-disc path directly, so redirect chains have no effect.
Folder redirects list the target folder's entries. Higher-priority entries merge
with that listing, and a new path can introduce virtual parent directories.
Redirected paths reject symbolic links and Windows reparse points, including
descendants of a redirected folder. Game asset reads stay read-only and
writable guest mounts, including saves, use their existing paths.

Build `file-mods-test` through the GPU CMake configuration and run it with a
fresh empty directory as its sole argument. On Linux `build.sh --test` creates
its own fixture directory. For scripted frame verification, set
`BB_WINDOW_OFFSCREEN=1` to create the game window hidden from startup and use
the presenter's `BB_FRAME_DUMP_TRIGGER` to obtain rendered frames.
