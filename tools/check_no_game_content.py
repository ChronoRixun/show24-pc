#!/usr/bin/env python3
"""Flag likely game content and personal data before a commit or pull request.

Use --staged for the pending commit, --all for every tracked index entry, or
pass changed file paths to scan the working copy. The guard is a heuristic.
Review actual provenance, logs and diffs before publishing.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
from unittest.mock import patch

ALLOW_FILE = ".content-guard-allow"
MAX_SIZE = 1024 * 1024
SCAN_SIZE = 8 * MAX_SIZE

# Precise exceptions for original or redistributable material use
# RULE SHA256 exact/path # reason. Run --all to see obsolete exceptions.
RULES = {
    "GAME_PATH", "GAME_EXT", "GAME_MAGIC", "KEY_FILE", "ARCHIVE", "MEDIA", "BINARY",
    "SIZE", "DISASM", "GAME_TEXT", "PERSONAL_PATH", "IP", "EMAIL", "PSN_ID",
    "SECRET", "DUMP_LINK", "SYMLINK",
}
GAME_NAMES = {
    "eboot", "eboot.bin", "param.sfo", "param.json", "pfs_image", "roster.csv",
    "rosters.csv", "roster.json", "rosters.json", "roster.xml", "card_catalog.json",
    "players.bin", "players_live.bin",
}
GAME_DIRS = {
    "sce_sys", "sce_module", "app0", "dvdroot_ps4", "dvdroot_ps5", "shader_dump",
    "shader_dumps", "shader-dumps", "renderdoc_captures", "game_dumps", "dumps",
}
GAME_EXTS = {
    ".pkg", ".pfs", ".pfs0", ".pfsc", ".psarc", ".sfo", ".self", ".sprx", ".prx",
    ".pup", ".iso", ".img", ".chd", ".xdelta", ".sav", ".save", ".rdc", ".rgp",
    ".nsight-gfx-capture", ".spv", ".spvasm", ".dxbc", ".dxil", ".gcn", ".gnm", ".idb", ".i64",
    ".bndb", ".gzf", ".gpr", ".asm", ".lst", ".disasm", ".decomp",
}
NATIVE_EXTS = {".exe", ".dll", ".sys", ".so", ".dylib", ".msi", ".pyd", ".o", ".a", ".lib"}
MEDIA_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tga", ".dds", ".tif", ".tiff",
    ".ico", ".psd", ".gnf", ".gltf", ".glb", ".fbx", ".obj", ".dae", ".ktx", ".ktx2",
    ".wav", ".ogg", ".mp3", ".flac", ".at3", ".at9", ".bnk", ".wem", ".opus",
    ".mp4", ".avi", ".mkv", ".mov", ".wmv", ".webm", ".mpg", ".pam", ".bik", ".usm",
}
ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".tgz", ".tar", ".zst"}
KEY_EXTS = {".key", ".pem", ".p12", ".pfx", ".jks", ".crt", ".cer", ".kdbx"}
PACKAGE_PART = re.compile(r"\.(?:pkg|pfs)(?:[._-]?(?:part)?\d+)$|\.part\d+\.pkg$")
GAME_MAGICS = (
    (b"\x7fCNT", "PlayStation package"),
    (b"\x4f\x15\x3d\x1d", "PlayStation SELF"),
    (b"\x00PSF", "PlayStation parameter data"),
    (b"\x7fELF", "ELF executable or module"),
    (b"\x03\x02\x23\x07", "SPIR-V binary"),
    (b"DXBC", "compiled DirectX shader"),
    (b"RDOC", "RenderDoc capture"),
)
MEDIA_MAGICS = (
    b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"DDS ", b"GNF ",
    b"OggS", b"fLaC", b"ID3", b"\x1a\x45\xdf\xa3", b"glTF",
)
ARCHIVE_MAGICS = (
    b"PK\x03\x04", b"PK\x05\x06", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07",
    b"\x1f\x8b", b"\xfd7zXZ\0", b"BZh", b"\x28\xb5\x2f\xfd",
)

# Adapted from Legends Classic's addressed-listing and private-data checks.
MNEMONIC = (
    r"(?:mov(?:zx|sx|ss|sd|aps|ups)?|lea|push|pop|call|jmp|j[a-z]{1,3}|"
    r"cmp|test|add|sub|xor|and|or|sh[lr]|imul|ret[qn]?|nop|v[a-z]{3,14}|"
    r"ldr|str|adrp|stp|ldp|bl|b\.[a-z]{2}|s_[a-z_0-9]+)\b"
)
LISTING = re.compile(
    r"(?im)^[ \t]*(?:\.text:)?(?:0x)?[0-9a-f]{5,16}(?=[: \t])"
    r"(?::[ \t]+|[ \t]+)(?:[0-9a-f]{2}[ \t]+){0,15}" + MNEMONIC
)
DECOMP_SYMBOL = re.compile(r"\b(?:FUN|DAT|LAB|PTR|SUB)_[0-9a-fA-F]{6,16}\b")
DECOMP_TYPE = re.compile(r"\b(?:undefined[1248]?|unaff_[a-z0-9]+|in_stack_[0-9a-f]+)\b")
USER_PATH = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/]{1,2}Users[\\/]{1,2}|(?<![\w.])/(?:[a-z]/)?Users/|(?<![\w.])/home/)"
    r"(?!(?:you|your[-_ ]?name|user(?:name)?|example|public|default|runner(?:admin)?|ubuntu|builder)"
    r"(?:[\\/\"'\x60]|$))[A-Za-z0-9._-]+"
)
EMAIL = re.compile(r"(?i)(?<![\w.+-])[a-z0-9._%+-]+@([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})\b")
SAFE_EMAIL_DOMAINS = {
    "users.noreply.github.com", "noreply.github.com", "example.com", "example.org", "example.net",
}
IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
IPV6 = re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{0,4}:){2,}[0-9a-f]{0,4}(?![\w:])")
SAMPLE_IPS = tuple(map(ipaddress.ip_network, (
    "0.0.0.0/32", "127.0.0.0/8", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24",
    "255.255.255.255/32", "::/128", "::1/128", "2001:db8::/32",
)))
CGNAT = ipaddress.IPv4Network((0x64400000, 10))
CGNAT_NETWORK_LITERAL = "100.64" ".0.0/10"
IP_CONTEXT = re.compile(
    r"(?i)(?:https?://\[?|(?<![\w-])(?:ip(?:v[46])?(?:[ _-]?(?:addr(?:ess)?))?|"
    r"bind|endpoint|host|peer|address)[\"']?\s*[:=]\s*[\"'\[]?)$"
)
PSN_ID = re.compile(
    r"""(?ix)(?:^|\{|,|["'])\s*\bpsn[ _-]?(?:id|account|username|online[ _-]?id)["']?
    \s*[:=]\s*(?P<quoted>["']?)([a-z][a-z0-9_-]{2,31}|[0-9]{6,20})
    (?P=quoted)(?=[ \t]*(?:$|[},;]))"""
)
SECRET = re.compile(
    r"(?i)(?:^[ \t]*-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|CERTIFICATE)-----[ \t]*$"
    r"|-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|CERTIFICATE)-----\\n[A-Za-z0-9+/]{12,})"
    r"|\b(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{22,}|sk-(?:proj-)?[a-z0-9_-]{20,})\b"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    r"|\bauthorization[\"']?\s*:\s*bearer[ \t]+[a-z0-9._+/=-]{12,}"
    r"|\b(?:access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|password|passcode|"
    r"pkg[_-]?key|pfs[_-]?key)[\"']?\s*[:=]\s*[\"'][a-z0-9_+./=-]{16,}[\"']"
)
DUMP_LINK = re.compile(
    r"(?i)\bhttps?://(?:[a-z0-9-]+\.)*(?:roms?[a-z0-9-]*|"
    r"[a-z0-9-]*(?:roms|romset|warez|repacks|ps[45]pkg|dlps|ps[45]dump)[a-z0-9-]*)\.[a-z]{2,}\b"
    r"|\bhttps?://[^\s\"'<>)]*/[^\s\"'<>)]*\.(?:pkg|pfs|iso|sprx|pup)\b"
)
GAME_PROSE = re.compile(
    r"""(?ix)["']?(?:dialogue|line_text|subtitle|commentary_text|objective_text|item_description|
    game_text|player_bio)["']?\s*[:=]\s*["']([^"'\r\n]{12,})["']"""
)
WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def ip_match(line: str) -> bool:
    for pattern in (IPV4, IPV6):
        for match in pattern.finditer(line):
            try:
                address = ipaddress.ip_address(match[0])
            except ValueError:
                continue
            if any(address in network for network in SAMPLE_IPS) or (
                    line[match.start():].startswith(CGNAT_NETWORK_LITERAL)):
                continue
            if address.is_private or address.is_link_local or (
                    address.version == 4 and address in CGNAT):
                return True
            if IP_CONTEXT.search(line[max(0, match.start() - 40):match.start()]):
                return True
    return False


PRIVACY = (
    ("PERSONAL_PATH", "user-profile path", USER_PATH.search),
    ("IP", "private or identifying IP address", ip_match),
    ("EMAIL", "email address", lambda line: any(
        match[1].lower() not in SAFE_EMAIL_DOMAINS for match in EMAIL.finditer(line))),
    ("PSN_ID", "PSN account value", PSN_ID.search),
    ("SECRET", "credential, key or certificate", SECRET.search),
    ("DUMP_LINK", "possible game-download link", DUMP_LINK.search),
)


def file_kind(path: str, data: bytes) -> tuple[str, str] | None:
    """Return one file-kind finding, prioritizing named game inputs and magic."""
    parts = PurePosixPath(path.casefold()).parts
    name = parts[-1]
    suffix = PurePosixPath(name).suffix
    if name in GAME_NAMES or GAME_DIRS.intersection(parts[:-1]):
        return "GAME_PATH", "game input, dump or game-derived data path"
    for magic, description in GAME_MAGICS:
        if data.startswith(magic):
            return "GAME_MAGIC", description
    if data[32769:32774] == b"CD001":
        return "GAME_MAGIC", "ISO 9660 disc image"
    if len(data) >= 64 and data.startswith(b"MZ"):
        offset = int.from_bytes(data[60:64], "little")
        if data[offset:offset + 4] == b"PE\0\0":
            return "GAME_MAGIC", "Windows executable or library"
    if suffix in GAME_EXTS | NATIVE_EXTS or ".so." in name or PACKAGE_PART.search(name):
        return "GAME_EXT", "game data, binary, capture or listing extension"
    if suffix in KEY_EXTS or name in {".env", "id_rsa", "id_ed25519", "keys.txt", "keys.json"}:
        return "KEY_FILE", "private key, local environment or certificate file"
    if suffix in ARCHIVE_EXTS or data.startswith(ARCHIVE_MAGICS) or data[257:262] == b"ustar":
        return "ARCHIVE", "archive with contents the guard cannot validate"
    if suffix in MEDIA_EXTS or data.startswith(MEDIA_MAGICS) or data[4:8] == b"ftyp" or (
            data.startswith(b"RIFF") and data[8:12] in (b"AVI ", b"WAVE", b"WEBP")):
        return "MEDIA", "image, model, audio or video requires provenance review"
    return None


def inspect(path: str, data: bytes, size: int) -> list[tuple[str, int, str]]:
    findings = []
    for rule, message, matches in PRIVACY:
        if matches(path):
            findings.append((rule, 0, message + " in filename"))
    if size > MAX_SIZE:
        findings.append(("SIZE", 0, f"file is {size:,} bytes (review threshold {MAX_SIZE:,})"))
    kind = file_kind(path, data)
    if kind:
        rule, message = kind
        return findings + [(rule, 0, message)]
    if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
        return findings + [("BINARY", 0, "Git LFS pointer to an unscanned artifact")]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        decoded = data.decode("utf-16", errors="replace")
    elif b"\0" in data[:8192] or data.startswith((b"wOFF", b"wOF2")):
        return findings + [("BINARY", 0, "unrecognized binary")]
    else:
        decoded = data.decode("utf-8-sig", errors="replace")
        if decoded.count("\ufffd") > max(4, len(decoded) // 50):
            return findings + [("BINARY", 0, "unrecognized binary encoding")]
    seen = set()
    for number, line in enumerate(decoded.splitlines(), 1):
        for rule, message, matches in PRIVACY:
            if rule not in seen and matches(line):
                findings.append((rule, number, message))
                seen.add(rule)
    addressed = list(LISTING.finditer(decoded))
    if len(addressed) >= 5 or (DECOMP_TYPE.search(decoded) and len(DECOMP_SYMBOL.findall(decoded)) >= 2):
        line = decoded.count("\n", 0, addressed[0].start()) + 1 if addressed else 0
        findings.append(("DISASM", line, "possible compiled-code listing"))
    if PurePosixPath(path).suffix.casefold() in {".json", ".jsonl", ".xml", ".yaml", ".yml", ".csv", ".txt"}:
        for match in GAME_PROSE.finditer(decoded):
            if len(WORD.findall(match[1])) > 4 and not match[1].startswith(("<", "{", "$")):
                findings.append(("GAME_TEXT", decoded.count("\n", 0, match.start()) + 1,
                                 "possible copied game prose in a content field"))
                break
    return findings


def git(root: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def index_entries(root: Path) -> dict[str, tuple[str, str]]:
    entries = {}
    for item in git(root, "ls-files", "--stage", "-z").split(b"\0"):
        if not item:
            continue
        meta, path = item.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        if stage != "0":
            raise RuntimeError("Resolve unmerged paths before checking the index")
        entries[path.decode("utf-8", errors="surrogateescape")] = mode, oid
    return entries


@contextmanager
def blob_reader(root: Path):
    """Read blob content by object ID, never by a potentially hostile filename."""
    with subprocess.Popen(["git", "-C", str(root), "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        def read(oid: str) -> tuple[bytes, int, str]:
            process.stdin.write(oid.encode("ascii") + b"\n")
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise RuntimeError("Git index refers to an unavailable blob")
            size = int(header[2])
            data, digest = read_content(process.stdout, size)
            if process.stdout.read(1) != b"\n":
                raise RuntimeError("Git blob response is incomplete")
            return data, size, digest

        try:
            yield read
        finally:
            process.stdin.close()


def read_content(stream, size: int) -> tuple[bytes, str]:
    head = stream.read(min(size, SCAN_SIZE))
    digest = hashlib.sha256(head)
    remaining = size - len(head)
    while remaining:
        part = stream.read(min(remaining, MAX_SIZE))
        if not part:
            raise RuntimeError("File changed or ended during scan")
        digest.update(part)
        remaining -= len(part)
    return head, digest.hexdigest()


def allowlist(data: bytes) -> set[tuple[str, str, str]]:
    entries = set()
    for number, row in enumerate(data.decode("utf-8-sig").splitlines(), 1):
        if not row.strip() or row.lstrip().startswith("#"):
            continue
        body, _, reason = row.partition(" #")
        parts = body.strip().split(maxsplit=2)
        if (len(parts) != 3 or parts[0] not in RULES or not re.fullmatch(r"[0-9a-f]{64}", parts[1])
                or not reason.strip() or parts[2].startswith(("/", "../")) or "\\" in parts[2]
                or any(char in parts[2] for char in "*?[]")):
            raise ValueError(f"{ALLOW_FILE}:{number}: expected RULE SHA256 exact/path # reason")
        rule, digest, path = parts
        entry = (rule, path, digest)
        if entry in entries:
            raise ValueError(f"{ALLOW_FILE}:{number}: duplicate exception")
        entries.add(entry)
    return entries


def printable_path(path: str) -> str:
    if any(matches(path) for _, _, matches in PRIVACY):
        return "<redacted filename>"
    # repr escapes control characters in paths before they reach terminal/CI logs.
    return repr(path)


def report(records, allowed, *, quiet: bool, full: bool = False) -> int:
    checked, count = 0, 0
    used = set()
    for path, digest, findings in records:
        checked += 1
        for rule, line, details in findings:
            key = (rule, path, digest)
            if key in allowed:
                used.add(key)
                continue
            count += 1
            if not quiet:
                location = f":{line}" if line else ""
                print(f"{printable_path(path)}{location}: {rule}: {details}", file=sys.stderr)
    if not quiet:
        if full:
            for rule, path, _ in sorted(allowed - used):
                print(f"{ALLOW_FILE}: unused exception {rule} {printable_path(path)}", file=sys.stderr)
        print(f"content guard: {checked} checked, {count} finding(s), {len(used)} exception(s) matched",
              file=sys.stderr)
    return int(count != 0)


def git_scan(root: Path, *, staged: bool, quiet: bool = False) -> int:
    entries = index_entries(root)
    names = entries
    if staged:
        changed = git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMRT",
                      "--no-renames", "--no-ext-diff", "-z")
        names = [path.decode("utf-8", errors="surrogateescape") for path in changed.split(b"\0") if path]
    with blob_reader(root) as read:
        allowed = set()
        if ALLOW_FILE in entries:
            mode, oid = entries[ALLOW_FILE]
            if mode != "100644":
                raise ValueError(f"{ALLOW_FILE} must be a regular text file")
            data, size, _ = read(oid)
            if size > MAX_SIZE:
                raise ValueError(f"{ALLOW_FILE} is too large")
            allowed = allowlist(data)

        def records():
            for path in names:
                mode, oid = entries[path]
                # Submodule content lives in its own repository. Scan its path;
                # review committed .gitmodules URLs and pinned revisions separately.
                if mode == "160000":
                    yield path, "", inspect(path, b"", 0)
                    continue
                data, size, digest = read(oid)
                findings = inspect(path, data, size)
                if mode == "120000":
                    findings.append(("SYMLINK", 0, "repository symlink requires review"))
                yield path, digest, findings

        return report(records(), allowed, quiet=quiet, full=not staged)


def path_scan(root: Path, paths: list[str], *, quiet: bool = False) -> int:
    path = root / ALLOW_FILE
    allowed = allowlist(path.read_bytes()) if path.is_file() and not path.is_symlink() else set()

    def records():
        for value in paths:
            raw_path = Path(os.path.abspath(root / value))
            if not raw_path.is_relative_to(root):
                continue
            relative = raw_path.relative_to(root).as_posix()
            if relative == ".git" or relative.startswith(".git/"):
                continue
            if raw_path.is_symlink():
                yield relative, "", [("SYMLINK", 0, "repository symlink requires review")]
                continue
            if not raw_path.resolve().is_relative_to(root) or not raw_path.is_file():
                continue
            with raw_path.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                data, digest = read_content(stream, size)
            yield relative, digest, inspect(relative, data, size)

    return report(records(), allowed, quiet=quiet)


def hook_scan(root: Path, client: str, payload: str, *, quiet: bool = False) -> int:
    """Use the edit payload as data only. A finding is a post-edit diagnostic."""
    try:
        event = json.loads(payload)
        if client == "antigravity":
            if event.get("error"):
                return 0
            file = event["toolCall"]["args"]["Path"]
        else:
            file = event["tool_input"]["file_path"]
        cwd = Path(event.get("cwd") or root)
        if not isinstance(file, str) or not file:
            return 0
    except (KeyError, TypeError, ValueError, AttributeError):
        if not quiet:
            print("content guard: hook input had no editable path; run --staged before committing", file=sys.stderr)
        return 0
    return 2 if path_scan(root, [str(cwd / file)], quiet=quiet) else 0



def self_test() -> int:
    """Synthetic formats and identities only. Exercise Git's index in a throwaway repo."""
    addr = ".".join(("192", "168", "11", "21"))
    public_ip = ".".join(("142", "32", "41", "51"))
    email = "person" + "@" + "mail.synthetic.test"
    token = "gh" + "p_" + "a" * 36
    disasm = "\n".join(f"0x1000{i} 48 89 ca mov rdx, rcx" for i in range(5))
    plain = b"synthetic\n"
    cases = [
        ("file/EBoot.BIN", plain, {"GAME_PATH"}),
        ("file/PARAM.JSON", plain, {"GAME_PATH"}),
        ("file/param.sfo", plain, {"GAME_PATH"}),
        ("assets/ScE_SyS/test.txt", plain, {"GAME_PATH"}),
        ("inputs/app0/README.md", plain, {"GAME_PATH"}),
        ("inputs/local.PKG.003", plain, {"GAME_EXT"}),
        ("inputs/sub.pfs0", plain, {"GAME_EXT"}),
        ("lib.sprx", plain, {"GAME_EXT"}),
        ("lib.prx", plain, {"GAME_EXT"}),
        ("local.pem", plain, {"KEY_FILE"}),
        ("shader.spv", plain, {"GAME_EXT"}),
        ("captures/frame.rdc", plain, {"GAME_EXT"}),
        ("dumps/roster.csv", plain, {"GAME_PATH"}),
        ("frontend/players_live.bin", plain, {"GAME_PATH"}),
        ("artifact.dat", b"version https://git-lfs.github.com/spec/v1\n", {"BINARY"}),
        ("mesh.obj", b"v 0 1 2", {"MEDIA"}),
        ("data.md", bytes.fromhex("7f434e54"), {"GAME_MAGIC"}),
        ("data.md", bytes.fromhex("4f153d1d"), {"GAME_MAGIC"}),
        ("data.md", bytes.fromhex("00505346"), {"GAME_MAGIC"}),
        ("data.md", bytes.fromhex("03022307"), {"GAME_MAGIC"}),
        ("hidden.txt", bytes.fromhex("504b0304"), {"ARCHIVE"}),
        ("note", bytes.fromhex("89504e47"), {"MEDIA"}),
        ("file.md", disasm.encode(), {"DISASM"}),
        ("program.py", b"\n".join(f"{700000 + i}: ShopPack()".encode() for i in range(6)), set()),
        ("good.md", b"Use a display name like a PSN online ID: letters, digits.", set()),
        ("good.cpp", b'constexpr auto marker = "-----BEGIN CERTIFICATE-----";', set()),
        ("cert.txt", b"-----BEGIN " + b"CERTIFICATE-----\n" + b"a" * 60, {"SECRET"}),
        ("file.c", b"undefined8 FUN_" + b"00102030(void) { return DAT_" + b"00102230; }", {"DISASM"}),
        ("file.json", ('{"dialogue": "' + "This line has too many words." + '"}').encode(), {"GAME_TEXT"}),
        ("note.md", ("C:" + r"\Users\Actual Name\file").encode(), {"PERSONAL_PATH"}),
        ("note.md", ("Path=" + addr).encode(), {"IP"}),
        ("note.md", ("peer IP: " + public_ip).encode(), {"IP"}),
        ("note.md", ("mail=" + email).encode(), {"EMAIL"}),
        ("note.md", ("token=" + token).encode(), {"SECRET"}),
        ("save.json", ('{"psn_id": ' + '"LocalTester_2"}').encode(), {"PSN_ID"}),
        ("issues.yml", b"Put your PSN ID here for the test.", set()),
        ("note.md", ("see https://" + "roms" + "fun.example/game").encode(), {"DUMP_LINK"}),
        ("big.txt", plain, {"SIZE"}),
        ("source.cpp", b"auto addr = 0x100020; // an authored offset\n", set()),
        ("note.md", b"127.0.0.1 192.0.2.8 203.0.113.8 Windows 10.0.26200", set()),
        ("clean.txt", b"user@example.org noreply@users.noreply.github.com", set()),
        ("note.md", b"C:\\Users\\<user>\\Documents, /home/<user>/file", set()),
        ("utf16.txt", ("mail=" + email).encode("utf-16"), {"EMAIL"}),
        ("note.md", b"sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", set()),
    ]
    for path, data, expected in cases:
        size = MAX_SIZE + 1 if path == "big.txt" else len(data)
        result = {rule for rule, _, _ in inspect(path, data, size)}
        assert result == expected, (path, result, expected)

    git_test_environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    with patch.dict(os.environ, git_test_environment, clear=True), tempfile.TemporaryDirectory(
            prefix="content-guard-") as temp:
        root = Path(temp)
        git(root, "init", "-q")
        relative = "file with spaces.txt"
        file = root / relative
        file.write_bytes(token.encode())
        git(root, "add", "--", relative)
        file.write_bytes(plain)
        assert git_scan(root, staged=True, quiet=True) == 1, "staged bytes must win over working copy"
        assert git_scan(root, staged=False, quiet=True) == 1, "all scans tracked index bytes"
        assert path_scan(root, [str(file)], quiet=True) == 0

        allow = root / ALLOW_FILE
        allow.write_text(f"SECRET {hashlib.sha256(token.encode()).hexdigest()} {relative} # synthetic test\n",
                         encoding="utf-8")
        assert git_scan(root, staged=True, quiet=True) == 1, "unstaged allowlist cannot suppress findings"
        git(root, "add", "--", ALLOW_FILE)
        assert git_scan(root, staged=True, quiet=True) == 0
        file.write_bytes((token + "\n").encode())
        git(root, "add", "--", relative)
        assert git_scan(root, staged=True, quiet=True) == 1, "exception only applies to reviewed bytes"
        file.unlink()
        git(root, "add", "-u")
        assert git_scan(root, staged=True, quiet=True) == 0, "deletions are allowed"
        outside = root.parent / "outside.txt"
        assert path_scan(root, [str(outside)], quiet=True) == 0, "out-of-repo files are ignored"
        file.write_bytes(token.encode())
        allow.unlink()
        claude = json.dumps({"cwd": str(root), "tool_input": {"file_path": str(file)}})
        antigravity = json.dumps({"cwd": str(root), "toolCall": {"args": {"Path": relative}}})
        assert hook_scan(root, "claude", claude, quiet=True) == 2
        assert hook_scan(root, "antigravity", antigravity, quiet=True) == 2
        assert hook_scan(root, "antigravity", '{"error":"edit failed"}', quiet=True) == 0
        assert hook_scan(root, "claude", "unparseable", quiet=True) == 0
        file.write_bytes(plain)
        assert hook_scan(root, "claude", claude, quiet=True) == 0
    assert not inspect("tools/check_no_game_content.py", Path(__file__).read_bytes(), Path(__file__).stat().st_size)
    print(f"content guard self-test: {len(cases)} rule cases plus Git index, allowlist and hook checks passed")
    return 0



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--self-test", action="store_true")
    mode.add_argument("--hook-input", choices=("antigravity", "claude"), help=argparse.SUPPRESS)
    parser.add_argument("paths", nargs="*", help="individual changed files to check on disk")
    args = parser.parse_args()
    if args.paths and (args.staged or args.all or args.self_test or args.hook_input):
        parser.error("use either one scan mode or file paths")
    if not (args.paths or args.staged or args.all or args.self_test or args.hook_input):
        parser.error("select --staged, --all, --self-test or pass file paths")
    try:
        if args.self_test:
            return self_test()
        anchor = Path(__file__).absolute().parents[1] if args.hook_input else Path.cwd()
        root = Path(os.fsdecode(git(anchor, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()
        if args.hook_input:
            result = hook_scan(root, args.hook_input, sys.stdin.read())
            if args.hook_input == "antigravity":
                print("{}")
            return result
        if args.paths:
            return path_scan(root, [str(Path(path).absolute()) for path in args.paths])
        return git_scan(root, staged=args.staged)
    except (OSError, RuntimeError, ValueError) as exc:
        # Avoid OSError's filename rendering, which can repeat private paths.
        message = "unable to read a scan input" if isinstance(exc, OSError) else str(exc)
        print(f"content guard: {message}", file=sys.stderr)
        if args.hook_input:
            if args.hook_input == "antigravity":
                print("{}")
            return 0
        return 2


if __name__ == "__main__":
    sys.exit(main())
