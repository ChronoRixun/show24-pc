# Game file overlays

Launcher 1.5.0 validates enabled packs against the selected game and writes a
per-launch manifest in the game's `data/mods` directory. It pins that manifest
read-only during Play and passes its absolute path as `BB_MODS_MANIFEST` when the
selected engine supports the overlay and the overlay has entries. Play removes
the manifest when the session ends. With the variable unset, the engine uses the
stock filesystem. The server reads the original game files.

An eligible schema 1 runtime set declares top-level `"capabilities": ["mod-overlay-v1"]`
and `"min_launcher": "1.5.0"` (or later). The launcher persists the capability in
the installed emulator part and gates export of `BB_MODS_MANIFEST` on that part.

The manifest is UTF-8 text. Its first line is `BBMODS1`, followed by tab-separated
`F <destination> <pack-folder/source>` or `R <destination> <app0/source>` records.
The format allows up to 4,096 records with up to 480 UTF-8 bytes per field.
An `F` source is a file in a pack directory beside the manifest. An `R` source
is a file or directory below the original app0 root. The engine validates every
record before using the table. It logs and rejects an invalid manifest as a whole.
A missing source at startup or during play logs a separate diagnostic and uses
the stock destination for that rule. Other valid rules remain active.

Guest open, stat, access and directory reads share the same overlay for relative
game paths, `/app0` and `/hostapp`. Matching is ASCII case-insensitive. Later
records take priority at the same path or over an earlier subtree. A redirect
uses the original on-disc path directly, so redirect chains have no effect.
Folder redirects merge source entries into the destination. Source children win
at matching paths, missing children use the stock destination, and later entries
can override individual children. A new path can introduce virtual parent
directories.
Redirected paths reject symbolic links and Windows reparse points, including
descendants of a redirected folder. Game asset reads stay read-only and
writable guest mounts, including saves, use their existing paths.

Build `file-mods-test` through the GPU CMake configuration and run it with a
fresh empty directory as its sole argument. On Linux `build.sh --test` creates
its own fixture directory. For scripted frame verification, set
`BB_WINDOW_OFFSCREEN=1` to create the game window hidden from startup and use
the presenter's `BB_FRAME_DUMP_TRIGGER` to obtain rendered frames.
