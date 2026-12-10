"""Build a face-scan mod pack from the player's own unpacked 1.21 update.

The pack carries the head folders and three roster files whose D_PLYR_FLAGS first
byte is cleared for the update-only players that have a matched head, so a 1.00
game renders those 1.21 scans.

    python olserver.py import-faces --base <1.00 folder> --update <1.21 folder>
                                    --out <pack folder> [--roster-source base|patch]
                                    [--only STEM,STEM...] [--entries folder|per-file]
    python olserver.py import-faces --install <install folder> --out <pack folder> [...]

Exit codes: 0 pack written, 1 refused (report.json in --out), 2 usage error,
3 unexpected error (no report).
"""

import argparse
import csv
import hashlib
import json
import os
import shutil
import struct
import sys
import time
from collections import defaultdict
from pathlib import Path

import pvp_match
import roster_decode as decoder


PACK_NAME = 'Faces from your 1.21 update'
BASE_EXECUTABLE = pvp_match.BASE_EXECUTABLE       # 45,843,193 bytes, the 01.00 game
# The 01.21 update's eboot.bin; the runtime's local-service table and the launcher's
# Setup use the same size and digest (seen in the packaged runtime's build list).
UPDATE_EXECUTABLE = (46209529, 'c5a832f65a4c4a2bc227a619538b00d7fd75ec13271e7b79b3e7274fb24f1000')
SERVER_VERSION = pvp_match.VERSION               # "01.00", the server's title version constant

ROSTERS = ('PLAYERS.BIN', 'ROSTER.DAT', 'ROSTER_LIVE.DAT')
HEAD_SUFFIXES = ('_HEAD.PS4', '-COLOR.TEX', '-NORMAL.TEX')
PROFILE_SIZE = 299
FLAGS_OFFSET = 219          # D_PLYR_FLAGS descriptor in a profile row (roster_decode.records)
FLAG_BITS = 0x04          # the scan bit: clearing it alone renders the scan (PC A bit test, 12-10)
MAX_PER_FILE_ENTRIES = 4000


class Refused(Exception):
    """A player-facing reason the pack cannot be built."""


class UsageError(Exception):
    """The command line or output location cannot be used; nothing is written."""


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as file:
        for chunk in iter(lambda: file.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def check_executable(folder, expected, label, version):
    path = Path(folder) / 'eboot.bin'
    if not path.is_file():
        raise Refused(f'The {label} folder has no eboot.bin.')
    if (path.stat().st_size, sha256_file(path)) != expected:
        raise Refused(f'The {label} folder is not the {version} game: eboot.bin does not match.')
    return expected[1]


def head_folders(root, label):
    folder = Path(root) / 'PS4/CHARACTERS/HEADS'
    if not folder.is_dir():
        raise Refused(f'The {label} has no PS4/CHARACTERS/HEADS folder.')
    return sorted(entry.name for entry in os.scandir(folder) if entry.is_dir())


def missing_head_files(folder, stem):
    folder = Path(folder)
    return [suffix for suffix in (f'{stem}_HEAD.PS4', f'{stem}-COLOR.TEX', f'{stem}-NORMAL.TEX')
            if not (folder / suffix).is_file()]


def head_files(folder):
    """Every file of one head folder as (relative path with forward slashes, path)."""
    root = Path(folder)
    found = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(directory) / name
            found.append((path.relative_to(root).as_posix(), path))
    return found


def identity_rows(root, label):
    """Profile identities of one edition's PLAYERS.BIN."""
    stats = Path(root) / 'FRONTEND/STATS'
    try:
        raw, _, _ = decoder.source_tables(stats, 'base', False)
        rows = []
        for name, blocks, _ in decoder.records(raw):
            record = blocks['record']
            player_id = decoder.uint(record, 186, 2)
            if not player_id or not name:
                continue
            first = decoder.string(record[112:128])
            last = decoder.string(record[128:144])
            rows.append({'player_id': player_id, 'online_id': decoder.uint(record, 180, 4),
                         'stem': decoder.picture_stem(first, last), 'name': name})
        return rows
    except (OSError, ValueError, KeyError, struct.error) as error:
        raise Refused(f'The {label} roster (PLAYERS.BIN) cannot be read ({error}).')


def asset_names(root, label):
    """ASSETNAMES.CSV: player_id -> head folder name for names the profile cannot spell."""
    path = Path(root) / 'PS4/CHARACTERS/ASSETNAMES.CSV'
    try:
        with path.open(encoding='utf-8-sig', newline='') as file:
            return {int(row['player_id']): row['playername'].strip().upper()
                    for row in csv.DictReader(
                        line for line in file if line.strip() and not line.startswith('#'))}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError) as error:
        raise Refused(f'The {label} asset names (ASSETNAMES.CSV) cannot be read ({error}).')


def match_new_heads(stems, base_rows, update_ids, aliases):
    """Unique exact identity: one player shares the stem and has the same ids in the update.

    Returns (matched, skipped); matched maps stem to {player_id, online_id}, skipped
    maps stem to a player-facing reason.
    """
    matched, skipped = {}, {}
    for stem in sorted(stems):
        key = stem.upper()
        candidates = {
            (row['player_id'], row['online_id']) for row in base_rows
            if row['stem'] == key or aliases.get(row['player_id']) == key
        }
        found = sorted(candidate for candidate in candidates if candidate in update_ids)
        if len(found) == 1:
            matched[stem] = {'player_id': found[0][0], 'online_id': found[0][1]}
        elif found:
            skipped[stem] = 'ambiguous roster match'
        else:
            skipped[stem] = 'no exact roster match'
    return matched, skipped


def clear_flags(flags):
    """Clear the scan bit (0x04) in the first D_PLYR_FLAGS byte; True when it changed."""
    value = flags[0] & ~FLAG_BITS & 0xff
    changed = value != flags[0]
    flags[0] = value
    return changed


def roster_section(data, name):
    """(bundle prefix, players byte length) for one roster file."""
    if name == 'PLAYERS.BIN':
        return 0, len(data)
    if len(data) < 12:
        raise ValueError('too short for a roster bundle')
    players, teams, statistics = struct.unpack_from('<3I', data)
    if 12 + players + teams + statistics != len(data):
        raise ValueError('invalid section lengths')
    return 12, players


def changed_offsets(before, after):
    if len(before) != len(after):
        raise ValueError('the roster changed length')
    found = set()
    step = 1 << 16
    for start in range(0, len(before), step):
        left = before[start:start + step]
        right = after[start:start + step]
        if left == right:
            continue
        for index, (old, new) in enumerate(zip(left, right)):
            if old != new:
                found.add(start + index)
    return found


def clear_roster_flags(data, name, player_ids):
    """Clear the flag byte of each player in one roster buffer; return (cleared, already)."""
    try:
        prefix, length = roster_section(data, name)
        raw = bytes(data[prefix:prefix + length])
        start, count = decoder.section(raw, 'PLR_PROFS')
        positions = defaultdict(list)
        for index in range(count):
            row = start + PROFILE_SIZE * index
            player_id = decoder.uint(raw, row + 32, 2)
            if player_id in player_ids:
                offset, _ = decoder.table(raw, row + FLAGS_OFFSET, 'D_PLYR_FLAGS', 1)
                positions[player_id].append(prefix + offset)
    except (ValueError, struct.error) as error:
        raise Refused(f'The {name} roster cannot be read ({error}).')
    before = bytes(data)
    cleared = already = 0
    changed = set()
    changed_ids = set()
    for player_id, offsets in positions.items():
        for offset in offsets:
            old = data[offset]
            new = old & ~FLAG_BITS & 0xff
            if new == old:
                already += 1
            else:
                cleared += 1
                changed.add(offset)
                changed_ids.add(player_id)
            data[offset] = new
    if changed_offsets(before, bytes(data)) != changed:
        raise Refused(f'The {name} roster would change bytes outside the player flags.')
    return cleared, already, changed_ids


def pack_entries(copies, mode):
    """pack.json files list: one heads folder rule, or one rule per head file."""
    entries = []
    if mode == 'folder':
        entries.append({'path': 'PS4/CHARACTERS/HEADS', 'source': 'heads'})
    else:
        for stem, relative, _ in copies:
            entries.append({'path': f'PS4/CHARACTERS/HEADS/{stem}/{relative}',
                            'source': f'heads/{stem}/{relative}'})
        if len(entries) + len(ROSTERS) > MAX_PER_FILE_ENTRIES:
            raise Refused(f'This pack would need {len(entries) + len(ROSTERS)} entries; '
                          f'per-file packs are limited to {MAX_PER_FILE_ENTRIES:,}. '
                          'Use --only or folder entries.')
    for name in ROSTERS:
        entries.append({'path': f'FRONTEND/STATS/{name}', 'source': f'rosters/{name}'})
    return entries


def digest_files(files):
    """The pack hash: SHA-256 of the UTF-8 file lines sorted by their path bytes."""
    lines = [(relative.encode('utf-8'), f'{relative}\t{sha256_file(path)}\n')
             for relative, path in files]
    lines.sort(key=lambda line: line[0])
    digest = hashlib.sha256()
    for _, line in lines:
        digest.update(line.encode('utf-8'))
    return digest.hexdigest()


def pack_files(root):
    root = Path(root)
    files = []
    for directory, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if relative == 'report.json':
                continue
            files.append((relative, path))
    return files


def ordered_report(report):
    order = ('version', 'ok', 'reason', 'inputs', 'counts', 'skipped', 'new_heads',
             'rosters_sha256', 'pack_sha256', 'seconds')
    return {key: report[key] for key in order if key in report}


def write_report(directory, report):
    try:
        directory = Path(directory)
        directory.mkdir(exist_ok=True)
        with (directory / 'report.json').open('w', encoding='utf-8', newline='\n') as file:
            json.dump(ordered_report(report), file, indent=2, ensure_ascii=False)
            file.write('\n')
        return True
    except OSError:
        return False


def prepare_out(out):
    if out.is_symlink():
        raise UsageError('the output path is a link; give a new folder')
    if out.exists():
        if not out.is_dir():
            raise UsageError('the output path is not a folder')
        if any(out.iterdir()):
            raise UsageError('the output folder must be new or empty')
    if not out.parent.is_dir():
        raise UsageError('the parent folder of the output does not exist')


def select_heads(update_heads, only):
    if not only:
        return set(update_heads)
    by_key = {name.upper(): name for name in update_heads}
    selected = set()
    for stem in only:
        key = stem.strip().upper()
        if not key:
            continue
        name = by_key.get(key)
        if name is None:
            raise Refused(f'The update has no head folder named {stem.strip()}.')
        selected.add(name)
    return selected


def build_pack(base, update, out, report, started, roster_source, only, mode, progress):
    prepare_out(out)
    inputs = report['inputs']
    inputs['base_eboot_sha256'] = check_executable(base, BASE_EXECUTABLE, 'base', '1.00')
    inputs['update_eboot_sha256'] = check_executable(update, UPDATE_EXECUTABLE, 'update', '1.21')

    base_heads = head_folders(base, 'base game')
    update_heads = head_folders(update, 'update')
    selected = select_heads(update_heads, only)
    updated = [stem for stem in sorted(set(base_heads) & set(update_heads)) if stem in selected]
    new = [stem for stem in sorted(set(update_heads) - set(base_heads)) if stem in selected]

    heads_root = update / 'PS4/CHARACTERS/HEADS'
    skipped = {}
    incomplete = 0
    complete_new = []
    # An updated head folder carries only the files 1.21 changed. The engine merges the pack
    # folder over the stock folder per file, so it is copied as-is, like the update itself.
    # A new head has no stock folder to fall back to, so it must be complete.
    for stem in new:
        missing = missing_head_files(heads_root / stem, stem)
        if missing:
            skipped[stem] = f'incomplete head folder (missing {", ".join(missing)})'
            incomplete += 1
        else:
            complete_new.append(stem)

    base_rows = identity_rows(base, 'base game')
    update_rows = identity_rows(update, 'update')
    update_ids = {(row['player_id'], row['online_id']) for row in update_rows}
    matched, unmatched = match_new_heads(complete_new, base_rows, update_ids,
                                         asset_names(base, 'base game'))
    skipped.update(unmatched)

    counts = report['counts']
    counts['updated'] = len(updated)
    counts['new_matched'] = len(matched)
    counts['new_skipped'] = len(new) - len(matched)
    counts['incomplete'] = incomplete
    report['skipped'] = [{'stem': stem, 'reason': skipped[stem]} for stem in sorted(skipped)]

    copies = []
    for stem in sorted(updated + list(matched)):
        folder = heads_root / stem
        copies.extend((stem, relative, path) for relative, path in head_files(folder))
    entries = pack_entries(copies, mode)

    roster_root = base / 'FRONTEND/STATS' if roster_source == 'base' else update / 'FRONTEND/STATS'
    sources = {'PLAYERS.BIN': base / 'FRONTEND/STATS/PLAYERS.BIN',
               'ROSTER.DAT': roster_root / 'ROSTER.DAT',
               'ROSTER_LIVE.DAT': roster_root / 'ROSTER_LIVE.DAT'}
    buffers = {}
    for name, path in sources.items():
        try:
            buffers[name] = bytearray(path.read_bytes())
        except OSError:
            raise Refused(f'The {roster_source} roster file {name} is missing or cannot be read.')

    needed = (sum(path.stat().st_size for _, _, path in copies)
              + sum(len(data) for data in buffers.values()))
    free = shutil.disk_usage(out.parent).free
    if free < needed + needed // 10:
        raise Refused(f'This drive has {free:,} bytes free; the pack needs {needed + needed // 10:,}.')
    counts['flags_cleared'], counts['flags_already_clear'] = 0, 0  # bytes, over the 3 rosters
    player_ids = {info['player_id'] for info in matched.values()}
    rosters = {}
    flag_changed = set()
    for name, data in buffers.items():
        cleared, already, changed_ids = clear_roster_flags(data, name, player_ids)
        flag_changed |= changed_ids
        counts['flags_cleared'] += cleared
        counts['flags_already_clear'] += already
        rosters[name] = bytes(data)

    files_by_stem = defaultdict(list)
    for stem, relative, path in copies:
        files_by_stem[stem].append(f'heads/{stem}/{relative}')
    # A matched new head still needs its files when 1.00 already flags the player as scanned.
    counts['new_flag_changed'] = len(flag_changed)
    counts['new_flag_already_clear'] = len(matched) - len(flag_changed)
    report['new_heads'] = [
        {'stem': stem, 'player_id': info['player_id'], 'online_id': info['online_id'],
         'flag_changed': info['player_id'] in flag_changed,
         'files': files_by_stem[stem]}
        for stem, info in sorted(matched.items())
    ]

    temporary = out.with_name(f'{out.name}.tmp-{os.getpid()}')
    if temporary.is_symlink() or temporary.exists():
        if temporary.is_dir() and not temporary.is_symlink():
            shutil.rmtree(temporary)
        else:
            temporary.unlink()
    temporary.mkdir()
    total = len(copies) + len(ROSTERS)
    step = max(1, (total + 99) // 100)
    copied = 0
    try:
        for stem, relative, path in copies:
            destination = temporary / 'heads' / stem / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            copied += 1
            if copied % step == 0 or copied == total:
                progress(copied, total)
        (temporary / 'rosters').mkdir()
        for name in ROSTERS:
            (temporary / 'rosters' / name).write_bytes(rosters[name])
            copied += 1
            if copied % step == 0 or copied == total:
                progress(copied, total)
        pack = {'name': PACK_NAME, 'files': entries}
        with (temporary / 'pack.json').open('w', encoding='utf-8', newline='\n') as file:
            json.dump(pack, file, indent=2, ensure_ascii=False)
            file.write('\n')

        written = pack_files(temporary)
        counts['files'] = len(written)
        counts['bytes'] = sum(path.stat().st_size for _, path in written)
        counts['entries'] = len(entries)
        report['rosters_sha256'] = digest_files(
            [(f'rosters/{name}', temporary / 'rosters' / name) for name in ROSTERS])
        report['pack_sha256'] = digest_files(written)
        report['ok'] = True
        report['seconds'] = round(time.monotonic() - started, 3)
        if not write_report(temporary, report):
            raise Refused('The report could not be written.')
        if out.exists():
            out.rmdir()
        os.rename(temporary, out)
        temporary = None
    finally:
        if temporary is not None and temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)


def run(base, update, out, *, roster_source='base', only=(), entries='folder', progress=None,
        server_version=SERVER_VERSION):
    """Build one pack; return its report (also written to <out>/report.json)."""
    started = time.monotonic()
    base, update, out = Path(base), Path(update), Path(out)
    report = {
        'version': 1,
        'ok': False,
        'inputs': {'base_eboot_sha256': '', 'update_eboot_sha256': '',
                   'server_version': server_version, 'roster_source': roster_source},
        'counts': {key: 0 for key in ('updated', 'new_matched', 'new_skipped', 'incomplete',
                                      'new_flag_changed', 'new_flag_already_clear', 'flags_cleared',
                                      'flags_already_clear', 'files', 'bytes', 'entries')},
        'skipped': [],
        'new_heads': [],
        'rosters_sha256': '',
        'pack_sha256': '',
        'seconds': 0.0,
    }
    if roster_source not in ('base', 'patch'):
        raise UsageError('--roster-source must be base or patch')
    if entries not in ('folder', 'per-file'):
        raise UsageError('--entries must be folder or per-file')
    try:
        build_pack(base, update, out, report, started, roster_source, only, entries,
                   progress or (lambda copied, total: None))
    except Refused as error:
        report['reason'] = str(error)
    if not report['ok']:
        report['seconds'] = round(time.monotonic() - started, 3)
        usable = not out.is_symlink() and (not out.exists() or
                                           (out.is_dir() and not any(out.iterdir())))
        if usable:
            write_report(out, report)
    return ordered_report(report)


def print_progress(copied, total):
    print(f'faces: copied {copied}/{total}', flush=True)


def cli_import(arguments, install=None):
    parser = argparse.ArgumentParser(
        prog='import-faces',
        description='Build a face-scan mod pack from your own unpacked 1.21 update.')
    parser.add_argument('--base', help='the unpacked 1.00 game folder')
    parser.add_argument('--update', help='the unpacked 1.21 update folder')
    parser.add_argument('--out', required=True, help='the new or empty pack folder')
    parser.add_argument('--roster-source', choices=('base', 'patch'), default='base',
                        help='read ROSTER.DAT and ROSTER_LIVE.DAT from base (default) or patch')
    parser.add_argument('--only', default='',
                        help='comma-separated head stems to include')
    parser.add_argument('--server-version', default=SERVER_VERSION,
                        help='recorded verbatim as inputs.server_version (the launcher passes '
                             'the installed server part version)')
    parser.add_argument('--entries', choices=('folder', 'per-file'), default='folder',
                        help='one heads folder rule (default) or one rule per head file')
    options = parser.parse_args(arguments)
    if install is not None:
        if options.base or options.update:
            print('import-faces: give --install or --base and --update, not both', file=sys.stderr)
            return 2
        base, update = install.base, install.update
    else:
        base, update = options.base, options.update
    if not base or not update:
        print('import-faces: give --install, or --base and --update', file=sys.stderr)
        return 2
    only = [stem for stem in options.only.split(',') if stem.strip()]
    try:
        report = run(base, update, options.out, roster_source=options.roster_source,
                     only=only, entries=options.entries, progress=print_progress,
                     server_version=options.server_version)
    except UsageError as error:
        print(f'import-faces: {error}', file=sys.stderr)
        return 2
    except Exception as error:
        print(f'import-faces: unexpected error ({error})', file=sys.stderr)
        return 3
    counts = report['counts']
    if report['ok']:
        print(f'Wrote {options.out}: {counts["updated"]} updated heads, '
              f'{counts["new_matched"]} new faces, {counts["files"]} files, '
              f'{counts["bytes"]:,} bytes.')
        print('faces: done', flush=True)
        return 0
    print(f'import-faces: {report["reason"]}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(cli_import(sys.argv[1:]))
