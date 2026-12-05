"""Decode MLB The Show 23 (LE59) and 24 (LE77) disc rosters.

python tools/roster-decode.py [game_folder] [records.json] [--cards cards.json]
                              [--compare captured.json]
See reports/release/roster-decoding.md for runtime defaults and evidence.
"""
import argparse
import base64
import csv
from collections import Counter, defaultdict
import json
import math
import os
import re
from pathlib import Path
import struct
import tempfile
import unicodedata

ATTRIBUTES = ("overall contact_left contact_right power_left power_right batting_clutch "
              "bunting_ability drag_bunting_ability plate_vision plate_discipline potential "
              "durability speed stealing baserunning_aggression arm_strength arm_accuracy "
              "fielding_ability reaction_time blocking").split()
POSITIONS = "P C 1B 2B 3B SS LF CF RF DH".split()
HANDS = ["R", "L", "S"]
KINDS = ["SP", "RP", "CP"]
MODES = ["vs_R_DH", "vs_R", "vs_L_DH", "vs_L", "variant_5"]
STANCE = ("hand_offset_x hand_offset_y hand_offset_z hand_rot_z hand_waggle_rot_z "
          "back_elbow_offset_y front_elbow_offset_y hips_offset_x hips_offset_y "
          "hips_offset_z forward_foot_offset_x forward_foot_offset_z").split()
LOOK_SCALES = ("SKIN_U SKIN_V WEIGHT_ADJUST HEAD_SCALE NECK_SCALE SHOULDERS_SCALE "
               "SLEEVES_SCALE SPINE_SCALE COLLARBONE_SCALE HIPS_SCALE THIGHS_SCALE "
               "GLUTES_SCALE ARMS_SCALE BROW_COLOR_U BROW_COLOR_V FACIAL_H_COLOR_U "
               "FACIAL_H_COLOR_V HAIR_COLOR_U HAIR_COLOR_V COLOR_CONTRAST HAIR_ROUGHNESS "
               "HEAD_SHAPE HAIR_STYLE").split()
# Tuples are label, disc offset, memory offset, length in bytes.
LOOK_MAP = [("PACKED_U32", 0, 0, 24), ("APPEAR_VALUES", 24, 93, 175),
            ("CURR_SKIN_EFF", 199, 268, 1), ("PIMPLES", 200, 269, 1),
            ("ACCESSORY_COLORS", 201, 24, 38), ("FACE_HAIR_STYLE", 262, 62, 4)]
LOOK_MAP.extend((name, 239+i, 66+i, 1) for i, name in enumerate(LOOK_SCALES))
LOOK_MAP.extend((name, 266+i, 89+i, 1) for i, name in enumerate(
    ["BATTING_GLOVE", "GLASSES", "GLOVE", "SHOES"]))
# LE77 appearance fields are stored in descriptor order in the output block.
LE77_LOOK_FIELDS = [("PACKED_U32", 0, 12), ("FACE_HAIR_STYLE", 12, 4)]
LE77_LOOK_FIELDS.extend((name, 16+i, 1) for i, name in enumerate(LOOK_SCALES))
LE77_LOOK_FIELDS.extend([("PIMPLES", 39, 1), ("MOLES", 40, 1),
                         ("APPEAR_VALUES", 41, 194), ("CURR_SKIN_EFF", 235, 1)])

# MLB organization indices for minor league team IDs 35 through 124. The
# Show 23 workbook assigns one parent per team, and Show 24 retains those IDs
# and abbreviations in both editions even when a team name changes.
LE77_MINOR_CLUBS = (
    4, 5, 3, 16, 18, 0, 19, 2, 17, 1, 6, 15, 23, 20, 21, 24, 22, 8, 9, 7,
    26, 28, 27, 14, 10, 12, 25, 29, 11, 13,  # AAA
    17, 26, 4, 1, 18, 2, 6, 23, 0, 7, 19, 29, 5, 21, 11, 20, 22, 15, 3, 16,
    13, 8, 24, 27, 9, 25, 10, 14, 12, 28,  # AA
    21, 28, 27, 6, 12, 7, 16, 9, 24, 8, 20, 22, 0, 17, 2, 18, 19, 10, 3, 23,
    1, 14, 15, 5, 29, 13, 25, 26, 11, 4,  # A
)
# Named portions of the packed words. Each tuple is memory byte, bit, width.
BITS = {
    "team": (144, 0, 9), "position": (144, 15, 6), "pitcher_kind": (144, 21, 3),
    "throw_hand": (144, 30, 2), "weight_minus_100": (148, 0, 8),
    "weight_lb": (148, 0, 9),  # LE77 stores absolute pounds. LE59 uses weight_minus_100.
    "height_inches": (148, 9, 7), "age": (148, 16, 7), "bat_hand": (148, 23, 2),
    "ethnicity": (148, 25, 3), "mlb_service_years": (148, 42, 6),
    "has_actionshot": (156, 7, 1), "anim_follow_through": (156, 13, 4),
    "years_pro": (156, 26, 6), "player_icon": (156, 37, 5),
    "jersey_number": (164, 0, 7), "original_jersey_number": (164, 7, 7),
    "birthplace": (172, 14, 7), "i_am_legend": (76, 18, 1),
    "runtime_98_low": (152, 0, 6), "runtime_9c_low": (156, 0, 6),
    "runtime_a0_low": (160, 0, 5), "contract_grade_bits": (72, 14, 2),
    "contract_term": (72, 0, 4),
}
SECONDARY = POSITIONS[1:9] + KINDS
for idx, name in enumerate(SECONDARY):
    BITS["secondary_" + name] = (164, 21+idx if idx < 8 else 56+idx-8, 1)
for idx, name in enumerate("walkup take_pitch_strike practice_swing stride take_pitch miss".split()):
    BITS["anim_" + name] = (164, 32+4*idx, 4)


def uint(data, offset, width):
    return int.from_bytes(data[offset:offset+width], "little")


def bits(data, spec):
    offset, bit, width = spec
    return (uint(data, offset, (bit+width+7)//8) >> bit) & ((1 << width)-1)


def string(raw):
    return raw.split(b"\0", 1)[0].decode("latin-1")


def table(data, offset, name, count=None):
    if data[offset:offset+16] != name.encode().ljust(16, b"\0"):
        raise ValueError(f"expected {name} at file offset {offset:#x}")
    actual, = struct.unpack_from("<I", data, offset+16)
    if count is not None and count != actual:
        raise ValueError(f"{name} has {actual} rows, expected {count}")
    return offset+20, actual


def section(data, name):
    if data[:4] not in (b"LE59", b"LE77") or data[8:14] != b"[DESC]":
        raise ValueError(f"expected an LE59 or LE77 descriptor for {name}")
    marker = 8 + uint(data, 4, 4)
    if data[marker:marker+6] != b"[DATA]":
        raise ValueError(f"invalid descriptor length for {name}")
    return table(data, marker+6, name)


def potential(age, overall, raw):
    """Deterministic branches of 0x1a7c850. Use lower bound for age 29/30.
    Under 29, zero calls the game's random picker. Retain its disc sentinel.
    """
    if age >= 31:
        divisor = 1 - 0.3999999761581421 * ((min(age, 42)-30)/12)**2
        value = math.floor(overall/divisor + 0.5)
    elif age >= 29:
        value = overall
    else:
        value = raw
    if 0 < value < 40:
        value = int(45 + 15*min(value, 35)/35)
    return min(99, value)


def single(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def first_year_salary(total, term, schedule):
    """First annual payment from 0x80b880. Each scalar operation rounds to float32."""
    average = single(single(total)/term)
    if schedule not in (1, 2):
        return int(average)
    slope = 15 if term < 2 else single(15 + single(-10*single((min(term, 15)-2)/13)))
    payment_delta = single(average*single(single((0.5-0.5*term)*slope)/100))
    if schedule == 2:
        payment_delta = -payment_delta
    return int(single(average + payment_delta))


def initialized_fields(mem, overall, raw_potential):
    age = bits(mem, BITS["age"])
    # 0x1a7cea0 sets these together when the first packed value is missing.
    # Age-clamping covers all matched rows. Use the lower bound for the draw
    # at 0x1a7d3c9 (the range collapses when the clamped age is 32).
    if raw_potential and not mem[152] & 63 and (overall >= raw_potential or age >= 33):
        mem[152] = (mem[152] & 0xc0) | min(32, max(20, age))
        mem[160] = (mem[160] & 0xe0) | 2
    # 0x80f310 subtracts a random entry age, 18..23 for ages >=23.
    mem[156] = (mem[156] & 0xc0) | (max(0, age-23) & 63)
    grade = 3
    if overall > 84:
        grade = 0
    elif overall > 77:
        grade = 1
    elif overall >= 69 and bits(mem, BITS["position"]):
        grade = 2
    mem[73] = (mem[73] & 63) | (grade << 6)


def records(data):
    start, count = section(data, "PLR_PROFS")
    le77 = data[:4] == b"LE77"
    app_header = start+count*299
    app_stride = 270
    if le77:
        acc, _ = table(data, app_header, "D_PLAYER_ACC", count)
        app_header = acc+count*86
        app_stride = 236
    app, _ = table(data, app_header, "D_PLAYER_APP", count)
    att, _ = table(data, app+count*app_stride, "PLR_ATT", count)
    pit, _ = table(data, att+count*37, "PLR_PITCH_ATT", count)
    table(data, pit+count*31, "D_COACH_PROF")
    rows = []
    for i in range(count):
        offset = start + 299*i
        raw = data[offset:offset+299]
        for off, label in [(86, "D_PLYR_CONTRACT"), (117, "D_PLYR_ANIMS"),
                           (145, "D_PLYR_AUDIO"), (219, "D_PLYR_FLAGS"),
                           (243, "D_QUIRKS"), (267, "D_STANCE_DATA")]:
            table(raw, off, label, 1)
        name = (string(raw[36:52]) + " " + string(raw[52:68])).strip()
        mem = bytearray(200)
        for target, source, size in [
                (0, 137, 8), (8, 165, 54), (64, 108, 4), (68, 112, 4),
                (72, 106, 2), (74, 116, 1), (76, 239, 4), (80, 263, 4),
                (84, 287, 12), (112, 36, 32), (144, 28, 4), (148, 0, 28),
                (176, 76, 4), (180, 80, 4), (184, 68, 2), (186, 32, 2),
                (188, 34, 2), (190, 84, 2), (192, 70, 6)]:
            mem[target:target+size] = raw[source:source+size]
        a = data[app+i*app_stride:app+(i+1)*app_stride]
        v = data[att+i*37:att+(i+1)*37]
        rating = bytearray(v[:3]+v[24:25]+v[3:23]+v[23:24]+bytes(3)+v[25:])
        looks = a
        if not le77:
            # Apply the Show 23 runtime initialization established by captures.
            mem[17], mem[20] = 4, 1
            team = bits(mem, BITS["team"])
            term = raw[106] & 15
            if team == 511:
                mem[64:72] = bytes(8)
                mem[74] &= 0xF8
                term = 0
            elif term and not uint(raw, 112, 4):
                annual = first_year_salary(uint(raw, 108, 4), term, raw[116] & 7)
                mem[68:72] = annual.to_bytes(4, "little")
            mem[72] = 16 + (max(1, term) if team != 511 else 0)
            looks = bytearray(270)
            for _, src, dst, length in LOOK_MAP:
                looks[dst:dst+length] = a[src:src+length]
            initialized_fields(mem, v[3], v[13])
            rating[14] = potential(bits(mem, BITS["age"]), rating[4], v[13])
        blocks = dict(record=bytes(mem), looks=bytes(looks), rating=bytes(rating),
                      pitcher=data[pit+i*31:pit+(i+1)*31])
        rows.append((name, blocks, v[13]))
    return rows


def members(data, rows):
    start, count = section(data, "D_TEAM_PROF")
    stats, _ = table(data, start+count*95, "D_TEAM_STATS", count)
    helpers, _ = table(data, stats+314*count, "D_ROSTER_HLPR", count)
    table(data, helpers+503*count, "D_COACH_STAFF", count)
    teams, placements = {}, {}
    for i in range(count):
        profile = start + i*95
        tid = uint(data, profile+46, 4)
        teams[tid] = string(data[profile+20:profile+40])
        helper = helpers + i*503
        slots = struct.unpack_from("<95I", data, helper+4)
        rotation = uint(data, helper+384, 4)
        line, _ = table(data, helper+388, "D_LINEUP", 5)
        local = {}
        for slot, number in enumerate(slots):
            if not number:
                continue
            if not 1 <= number <= len(rows):
                raise ValueError(f"invalid player number {number} for team {tid}")
            index = number-1
            if bits(rows[index][1]["record"], BITS["team"]) != tid:
                continue  # All-Star helper references a player whose primary team owns him.
            if index in placements:
                raise ValueError(f"repeated primary team assignment for disc row {index}")
            entry = dict(roster_slot=slot, rotation_position=slot+1 if slot < 5 else None,
                         rotation_index=rotation, lineups={})
            local[slot] = placements[index] = entry
        for index, mode in enumerate(MODES):
            lineup = data[line+index*19:line+(index+1)*19]
            for order, position in enumerate(lineup[10:], 1):
                if position < 10 and lineup[position] in local:
                    entry = local[lineup[position]]
                    entry["lineups"][mode] = dict(batting_order=order, position=POSITIONS[position])
    return teams, placements


def input_clubs(path, teams):
    # The disc ships a tab-separated roster source with named organization sections.
    organizations = {teams[i]: i for i in range(30)}
    by_id = {}
    club = None
    with path.open(encoding="latin-1") as stream:
        for line in stream:
            if line.startswith("; "):
                title = line.strip()[2:].rsplit(" ", 1)[0]
                if title.rsplit(" ", 1)[-1] in ("AAA", "AA", "A"):
                    title = title.rsplit(" ", 1)[0]
                club = organizations.get(title)
            elif line.startswith(";first_name\t"):
                header = line.strip().lstrip(";").split("\t")
                cols = [header.index(k) for k in ("first_name", "last_name", "Player_ID")]
            elif club is not None and line.strip() and not line.startswith(";"):
                fields = line.rstrip("\r\n").split("\t")
                first, last, pid = (fields[col] for col in cols)
                by_id[int(pid), (first+" "+last).strip()] = club
    return by_id


def make_cards(rows, teams, places, sheet, version=b"LE59"):
    le77 = version == b"LE77"
    clubs = input_clubs(sheet, teams) if not le77 else None
    cards = []
    for i, (name, blocks, raw_potential) in enumerate(rows):
        r, v, pit = (blocks[k] for k in ("record", "rating", "pitcher"))
        get = lambda key: bits(r, BITS[key])
        team, pid = get("team"), uint(r, 186, 2)
        if not name or not (team < 30 or 35 <= team < 125):
            continue
        if team < 30:
            club = team
        elif le77:
            club = LE77_MINOR_CLUBS[team-35]
        else:
            club = clubs.get((pid, name))
            if club is None:
                raise ValueError(f"minor league affiliation missing in {sheet} for ID {pid}")
        pos, kind = get("position"), get("pitcher_kind")
        position = POSITIONS[pos] if pos < len(POSITIONS) else None
        if pos == 0 and kind < len(KINDS):
            position = KINDS[kind]
        attributes = dict(zip(ATTRIBUTES, v[4:24]))
        # This is an offline base roster card. Potential comes from the disc.
        attributes["potential"] = raw_potential
        pitches = [dict(slot=j+1, code=code, control=pit[12+j], velocity_rating=pit[18+j],
                        movement=pit[24+j]) for j, code in enumerate(pit[:6]) if code != 255]
        cards.append(dict(name=name, roster_player_id=pid, online_id=uint(r, 180, 4),
                          team_index=club, roster_team_index=team, roster_team=teams[team],
                          level="MLB" if team < 30 else "AAA" if team < 65 else "AA" if team < 95 else "A",
                          position=position, position_code=pos, pitcher_kind=kind,
                          secondary_positions=[p for p in SECONDARY if get("secondary_"+p)],
                          bats=(HANDS+[None])[get("bat_hand")], throws=(HANDS+[None])[get("throw_hand")],
                          height_inches=get("height_inches"),
                          weight_lb=get("weight_lb") if le77 else get("weight_minus_100")+100,
                          age=get("age"), jersey_number=get("jersey_number"), overall=v[4],
                          attributes=attributes, pitches=pitches, pitcher_attributes=dict(zip(
                              ["stamina", "clutch", "hits_per_bf", "hr_per_bf", "k_per_bf", "bb_per_bf"],
                              pit[6:12])), **places[i]))
    return cards


def fullness(blocks):
    looks = blocks["looks"]
    if len(looks) == 236:
        return 1000*any(looks[:12]) + sum(v != 0 for v in looks[12:])
    return 1000*any(looks[:24]) + sum(v != 0 for v in looks[66:])


def select_names(rows):
    chosen = {}
    for name, blocks, _ in rows:
        if name and (name not in chosen or fullness(blocks) > fullness(chosen[name])):
            chosen[name] = blocks
    return chosen


def comparison_fields(version=b"LE59"):
    fields = [(k, k, 0, n*8) for k, n in (("record", 200), ("looks", 236 if version == b"LE77" else 270),
                                           ("rating", 40), ("pitcher", 31))]
    def field(block, name, offset, size):
        fields.append((block+"."+name, block, 8*offset, 8*size))
    for name, (off, bit, size) in BITS.items():
        fields.append(("record."+name, "record", 8*off+bit, size))
    for name, off, n in [
            ("anim_batting_style",0,2), ("anim_home_run_celeb",2,2), ("anim_pitching_style",4,2),
            ("anim_homerun_left",6,1), ("anim_homerun_right",7,1), ("audio_data",8,16),
            ("pos_yell",24,6), ("neg_yell",30,6), ("pos_chant",36,6), ("neg_chant",42,6),
            ("walkup_handle",48,6), ("mound_handle",54,6), ("homerun_handle",60,2), ("padding_3e",62,2),
            ("total_salary",64,4), ("current_salary",68,4), ("contract_data",72,2),
            ("contract_data_byte",74,1), ("padding_4b",75,1), ("flags",76,4), ("quirks",80,4),
            ("looks_ptr",96,8), ("rating_ptr",104,8), ("first_name",112,16), ("last_name",128,16),
            ("signed_pack",144,4), ("unsigned_pack",148,28), ("waiver_claims",176,4),
            ("online_id",180,4), ("database_index",184,2), ("player_id",186,2),
            ("first_name_id",188,2), ("inj_date",190,2), ("energy",192,1), ("confidence",193,1), ("injury_dur",194,1),
            ("dl_time",195,1), ("mlb_sd_season",196,1), ("mlb_service_days",197,1),
            ("bytes_c6_c7",198,2)]:
        field("record", name, off, n)
    for i, name in enumerate(STANCE):
        field("record", "bs_"+name, 84+i, 1)
    for f in appearance_fields(version):
        field("looks", f["name"], f["offset"], f["bytes"])
    for i, name in enumerate(ATTRIBUTES):
        field("rating", name, 4+i, 1)
    for name, off, n in [("fly_gb",0,1), ("left",1,1), ("right",2,1), ("morale",3,1),
                         ("war_mod_rank",24,1), ("padding",25,3), ("hit_zones",28,12)]:
        field("rating", name, off, n)
    for base, name in [(0,"pitch_type"), (12,"control"), (18,"velocity_rating"), (24,"movement")]:
        for i in range(6):
            field("pitcher", f"{name}_{i+1}", base+i, 1)
    for i, name in enumerate("stamina clutch hits_per_bf hr_per_bf k_per_bf bb_per_bf".split()):
        field("pitcher", name, 6+i, 1)
    field("pitcher", "data", 30, 1)
    return fields


def compare(path, rows, chosen, version=b"LE59"):
    with path.open(encoding="utf-8") as stream:
        capture = json.load(stream)
    by_id = {(name, uint(blocks["record"], 186, 2)): blocks for name, blocks, _ in rows if name}
    fields = comparison_fields(version)
    matches, emitted = Counter(), Counter()
    samples = defaultdict(list)
    paired = selected = complete = exact_output = neutral_records = neutral_sets = 0
    collisions = []
    worst = []
    for name, values in capture.items():
        actual = {k: base64.b64decode(v, validate=True) if v is not None else None for k, v in values.items()}
        pid = uint(actual["record"], 186, 2)
        blocks = by_id.get((name, pid))
        if blocks is None:
            continue
        paired += 1
        picked = chosen[name] is blocks
        if not picked:
            collisions.append((name, pid, uint(chosen[name]["record"], 186, 2)))
        selected += picked
        complete += blocks == actual
        exact_output += picked and blocks == actual
        r, expected = blocks["record"], actual["record"]
        neutral = r[:96] == expected[:96] and r[112:] == expected[112:]
        neutral_records += neutral
        neutral_sets += neutral and all(blocks[k] == actual[k] for k in ("looks", "rating", "pitcher"))
        changes = {k: sum(a != b for a,b in zip(val, actual[k])) if actual[k] is not None
                   and len(actual[k]) == len(val) else len(val) for k, val in blocks.items()}
        worst.append((sum(changes.values()), name, pid, changes))
        for label, key, bit, width in fields:
            start = bit//8
            size = (bit%8+width+7)//8
            v = actual[key]
            spec = (start, bit%8, width)
            if v is not None and len(v) >= start+size and bits(v, spec) == bits(blocks[key], spec):
                matches[label] += 1
                emitted[label] += picked
            elif len(samples[label]) < 2 and width <= 32 and v is not None:
                samples[label].append(f"{name} {bits(blocks[key], spec)} vs {bits(v, spec)}")
    print(f"VERIFIED captured={len(capture)} matched_name_and_id={paired} "
          f"selected_in_output={selected} all_four_exact={complete} emitted_all_four_exact={exact_output}")
    print(f"VERIFIED ignoring only record[96:112], record_exact={neutral_records}/{paired} "
          f"all_four_exact={neutral_sets}/{paired}")
    for name, expected_id, emitted_id in collisions:
        print(f"Name collision: {name} captured ID {expected_id}, emitted ID {emitted_id}")
    print("field  exact disc identities / matched  |  exact emitted identities / captured")
    for label, *_ in fields:
        print(f"{label:36s} {matches[label]}/{paired}  {emitted[label]}/{len(capture)}  "
              + ", ".join(samples[label]))
    print("Worst matched players by differing bytes, including both pointer slots")
    for count, name, pid, changes in sorted(worst, reverse=True)[:8]:
        print(f"  {name} (ID {pid}) {count} {changes}")


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as stream:
            temp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=True, separators=(",", ":"))
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def source_tables(stats, source, need_teams):
    if source == "base":
        players = (stats/"PLAYERS.BIN").read_bytes()
        teams = (stats/"ROSTERS.BIN").read_bytes() if need_teams else None
        return players, teams, stats/"INPUT/ROSTER.XLS"
    bundle = (stats/"ROSTER_LIVE.DAT").read_bytes()
    players, teams, statistics = struct.unpack_from("<3I", bundle)
    if 12+players+teams+statistics != len(bundle):
        raise ValueError("invalid ROSTER_LIVE.DAT section lengths")
    return (bundle[12:12+players], bundle[12+players:12+players+teams] if need_teams else None,
            stats/"INPUT/ROSTER_LIVE.XLS")


def main(root):
    protected_capture = root / "probes/olserver/roster-records.json"
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("game_folder", type=Path, nargs="?", default=root/"Extracted/CUSA35521")
    cli.add_argument("output", type=Path, nargs="?", default=root/"probes/roster-study/roster-records.decoded.json")
    cli.add_argument("--cards", type=Path)
    cli.add_argument("--compare", type=Path)
    cli.add_argument("--source", choices=["base", "live"], default="base",
                     help="base uses PLAYERS.BIN; live reads the embedded ROSTER_LIVE.DAT tables")
    args = cli.parse_args()
    folder = args.game_folder.resolve()
    outputs = [p.resolve() for p in (args.output, args.cards) if p]
    protected = {protected_capture.resolve()}
    if args.compare:
        protected.add(args.compare.resolve())
    if len(set(outputs)) != len(outputs) or any(
            p in protected or p.is_relative_to(folder) or p.is_relative_to((root/"Extracted").resolve())
            or p.is_relative_to((root/"Prepared").resolve()) for p in outputs):
        cli.error("choose distinct output paths outside game inputs and the reference capture")
    stats = folder / "FRONTEND/STATS"
    players_data, team_data, sheet = source_tables(stats, args.source, args.cards is not None)
    rows = records(players_data)
    chosen = select_names(rows)
    cards = None
    if args.cards:
        teams, places = members(team_data, rows)
        cards = make_cards(rows, teams, places, sheet, players_data[:4])
    if args.compare:
        compare(args.compare, rows, chosen, players_data[:4])
    write_json(args.output, {name: {k: base64.b64encode(v).decode("ascii") for k,v in blocks.items()}
                             for name, blocks in chosen.items()})
    print(f"VERIFIED {sum(bool(row[0]) for row in rows)} named disc rows, {len(chosen)} name keys")
    if cards is not None:
        write_json(args.cards, cards)
        print(f"VERIFIED {len(cards)} affiliated cards, levels {dict(Counter(c['level'] for c in cards))}")


# Names for native codes already established by the roster comparison. No
# speed conversion is needed when the card carries native velocity ratings.
PITCH_NAMES = {
    0: "4-Seam Fastball", 1: "Sinker", 2: "Curveball", 3: "Slider",
    4: "Slurve", 5: "Splitter", 6: "Changeup", 7: "Knuckle",
    8: "2-Seam Fastball", 9: "Cutter", 10: "Circle Change",
    13: "Knuckle-curve", 14: "Screwball", 15: "12-6 Curve",
    16: "Sweeping Curve", 18: "Vulcan Change",
}


def appearance_fields(version=b"LE59"):
    fields = LE77_LOOK_FIELDS if version == b"LE77" else [(n, off, size) for n, _, off, size in LOOK_MAP]
    return [dict(name=name, offset=offset, bytes=size, elem=4 if name == "PACKED_U32" else 1,
                 count=size//4 if name == "PACKED_U32" else size,
                 type=5 if name in ("APPEAR_VALUES", "CURR_SKIN_EFF", "PIMPLES") else 6)
            for name, offset, size in fields]


def rarity(overall):
    if overall >= 85:
        return "Diamond"
    if overall >= 80:
        return "Gold"
    if overall >= 75:
        return "Silver"
    if overall >= 65:
        return "Bronze"
    return "Common"


def encode_blocks(blocks):
    return {k: base64.b64encode(v).decode("ascii") for k, v in blocks.items()}


def server_roster(stats, team_short_names):
    """Return the private server datasets from the selected loose roster tables."""
    players, teams_data, sheet = source_tables(stats, "base", True)
    version = players[:4]
    rows = records(players)
    teams, places = members(teams_data, rows)
    by_id = {uint(blocks["record"], 186, 2): (name, blocks) for name, blocks, _ in rows if name}
    by_name = select_names(rows)
    encoded = {name: encode_blocks(blocks) for name, blocks in by_name.items()}
    cards = []
    codes = set()
    for stock in make_cards(rows, teams, places, sheet, version):
        pid = stock["roster_player_id"]
        if not pid or stock["position"] not in POSITIONS[1:] + KINDS:
            continue
        _, blocks = by_id[pid]
        # Preserve the name dictionary for existing consumers, with an ID key
        # for the less-full record when different players share a name.
        key = stock["name"]
        if uint(by_name[key]["record"], 186, 2) != pid:
            key = f"disc-player-{pid}"
            encoded[key] = encode_blocks(blocks)
        position = stock["position"]
        is_hitter = position not in KINDS
        pitches = stock["pitches"] if not is_hitter else []
        codes.update(p["code"] for p in pitches)
        attrs = stock["attributes"].copy()
        attrs["potential"] = blocks["rating"][14]
        attrs.update(stock["pitcher_attributes"])
        attrs["pitching_clutch"] = attrs.pop("clutch")
        attrs["hitting_durability"] = attrs["fielding_durability"] = attrs["durability"]
        attrs["baserunning_ability"] = attrs["stealing"]
        for target, field in (("pitch_velocity", "velocity_rating"), ("pitch_control", "control"),
                              ("pitch_movement", "movement")):
            attrs[target] = round(sum(p[field] for p in pitches) / len(pitches)) if pitches else 0
        ovr = stock["overall"]
        team = stock["team_index"]
        inches = stock["height_inches"]
        cards.append(dict(attrs, item_id=1000000+pid, roster_player_id=pid,
                          uuid=f"disc-player-{pid}", roster_record_key=key, name=stock["name"],
                          online_id=stock["online_id"],
                          picture_stem=picture_stem(string(blocks["record"][112:128]),
                                                    string(blocks["record"][128:144])),
                          team_id=team, team_short_name=team_short_names[team], quantity=1,
                          series="Live", ovr=ovr, rarity=rarity(ovr), display_position=position,
                          age=stock["age"], jersey_number=stock["jersey_number"],
                          height=f"{inches//12}' {inches%12}", weight=stock["weight_lb"],
                          display_secondary_positions=",".join(stock["secondary_positions"]),
                          bat_hand=stock["bats"] or "R", throw_hand=stock["throws"] or "R",
                          is_hitter=is_hitter, disc_pitch=list(blocks["pitcher"][:30])))
    if len({c["item_id"] for c in cards}) != len(cards):
        raise ValueError("disc card IDs are not unique")
    return {
        "disc-cards.json": cards,
        "roster-records.json": encoded,
        "appearance-fields.json": appearance_fields(version),
        "pitch-table.json": {"types": {PITCH_NAMES.get(c, f"Pitch code {c}"): c for c in sorted(codes)},
                             "velocity": {}},
    }



def picture_stem(first, last):
    def part(value):
        ascii_name = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
        return re.sub(r"[^A-Z0-9]", "", ascii_name.upper())
    return part(last) + "_" + part(first)


def edition_picture_names(root):
    """Asset aliases and full roster identities for one installed edition."""
    try:
        with (root / "PS4/CHARACTERS/ASSETNAMES.CSV").open(encoding="utf-8-sig", newline="") as file:
            aliases = {int(row["player_id"]): row["playername"].strip().upper()
                       for row in csv.DictReader(line for line in file if line.strip() and not line.startswith("#"))}
    except FileNotFoundError:
        aliases = {}
    found = set()
    for source in ("base", "live"):
        try:
            raw, _, _ = source_tables(root / "FRONTEND/STATS", source, False)
        except FileNotFoundError:
            continue
        start, count = section(raw, "PLR_PROFS")
        for i in range(count):
            offset = start + i*299
            player_id = uint(raw, offset+32, 2)
            online_id = uint(raw, offset+80, 4)
            first = string(raw[offset+36:offset+52])
            last = string(raw[offset+52:offset+68])
            if player_id and first and last:
                stem = picture_stem(first, last)
                found.add((player_id, online_id, stem, aliases.get(player_id) or stem))
    return found


def edition_pictures(root):
    def textures(paths):
        result = {}
        for path in sorted(paths):
            if path.is_file():
                result.setdefault(path.stem.upper(), (path.relative_to(root).as_posix(), 0))
        return result

    art = root / "PS4/UI/ART"
    live = {}
    for file in (root / "CROSS/LIVE").glob("*.WEBP"):
        hit = re.fullmatch(r"AS_(.+)_([0-9]+)", file.stem.upper())
        if not hit or not file.is_file():
            continue
        handle, value = hit[1], int(hit[2])
        path = file.relative_to(root).as_posix()
        if (value, path) > (live.get(handle, ("", 0))[1], live.get(handle, ("", 0))[0]):
            live[handle] = (path, value)
    return {
        "action": textures((art / "ACTIONSHOTS").glob("*.TEX")),
        "webp": live,
        "mug": textures((art / "MUGS").glob("*/*.TEX")),
    }


def disc_art_index(cards, base, update=None):
    """Select one unambiguous plain source per player. Only paths and IDs are cached."""
    editions = [(name, Path(root)) for name, root in (("base", base), ("update", update)) if root]
    le77 = False
    for _, root in editions:
        try:
            with (root / "FRONTEND/STATS/PLAYERS.BIN").open("rb") as file:
                le77 = file.read(4) == b"LE77"
        except FileNotFoundError:
            continue
        break
    if le77:
        editions.reverse()  # The update overlays the base within each art kind.
    rows = {name: edition_picture_names(root) for name, root in editions}
    pictures = {name: edition_pictures(root) for name, root in editions}
    known_ids = defaultdict(set)
    for players in rows.values():
        for pid, online, stem, _ in players:
            if online:
                known_ids[pid, stem].add(online)

    def person(pid, online, stem):
        others = known_ids.get((pid, stem), ())
        online = online or (next(iter(others)) if len(others) == 1 else 0)
        return ("online", online) if online else ("roster", pid, stem)

    stems = {}
    alias_owners = {}
    roster_owners = {}
    all_stems = defaultdict(set)
    for name, players in rows.items():
        stems[name] = defaultdict(set)
        alias_owners[name] = defaultdict(set)
        roster_owners[name] = defaultdict(set)
        for pid, online, stem, alias in players:
            key = person(pid, online, stem)
            stems[name][key].add((stem, alias))
            all_stems[key].add((stem, alias))
            alias_owners[name][alias].add(key)
            roster_owners[name][stem].add(key)

    # The LE59 banks have four known ambiguous stems beyond the ownership
    # checks below. LE77 uses its own edition-specific alias evidence.
    unresolved = set() if le77 else {"GONZALEZ_JACOB", "CABALLERO_JOSE", "RODRIGUEZ_GABRIEL", "RAMOS_JOSE"}

    def owned_by(owners, edition, handle, key):
        local = owners[edition].get(handle)
        if local:
            return local == {key}
        return set().union(*(owners[name].get(handle, ()) for name, _ in editions)) == {key}

    result = {}
    for card in cards:
        if card["picture_stem"] in unresolved:
            continue
        pid = card["roster_player_id"]
        key = person(pid, card["online_id"], card["picture_stem"])
        selected = None
        for kind in ("action", "webp", "mug"):
            for edition, _ in editions:
                # A loose TEX uses its edition's effective asset name. A
                # plain WebP may use an older spelling, and a player absent
                # from the edition can still have a unique loose file.
                variants = stems[edition].get(key) if kind != "webp" else all_stems[key]
                variants = variants or all_stems[key]
                handles = {alias for _, alias in variants if owned_by(alias_owners, edition, alias, key)}
                if kind == "webp":
                    handles.update(stem for stem, _ in variants if owned_by(roster_owners, edition, stem, key))
                bank = pictures[edition][kind]
                matches = [(bank[h][1], h, bank[h][0]) for h in handles if h in bank]
                if matches:
                    art_id, handle, path = max(matches)
                    selected = dict(edition=edition, kind=kind, handle=handle, path=path, art_id=art_id)
                    break
            if selected:
                result[str(pid)] = selected
                break
    return result
