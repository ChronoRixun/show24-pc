# A local stand-in for the online servers of MLB The Show 24 (PS4 CUSA43942), derived from the
# Show 23 local server (show23-pc). It accepts the game's
# connections, answers the sign-in exchange and the keep-alive, logs every message, and answers
# every "x.y" service request with a canned XML body (replies\<name>.xml next to this file if it
# exists, otherwise an empty document). The running game service uses only the local machine.
#
#   python server\olserver.py gen-certs                  make our own authority and server certificate
#   python server\olserver.py selftest                  codec and TLS round trip against itself
#   python server\olserver.py friend-account-id         print the decimal ID for BB_LOCAL_ACCOUNT_ID
#   python server\olserver.py friend-runtime-env        print BB_LOCAL_ACCOUNT_ID=... and BB_USER_NAME=...
#   python server\olserver.py run                    listen on 127.0.0.24:10000 (auth and session)
#
# Development runs need the game folders: SHOW24_BASE (the unpacked base game) and optionally
# SHOW24_UPDATE (the unpacked 1.21 update); SHOW24_BUILD picks the message table (0100 or 0121,
# the build the game runs). The runtime's local service resolves this title's service names to
# 127.0.0.24, so this server and a Show 23 server (127.0.0.1) can run side by side.
#
# Protocol facts: a frame is
# [u32 total length incl. these 8 bytes][u32 type id][body], little-endian. A string is a u32
# length and, if not empty, the length again as a base-128 varint and then the bytes. A block of
# bytes is a u32 length and the bytes. Type IDs come from the packaged message table or the research table.
#
# Installed run: python server\olserver.py run --install <folder>
# Optional public catalogue: python server\olserver.py import-cards --install <folder> [--pictures]
# Face pack from the player's own update:
#   python server\olserver.py import-faces --base <1.00 folder> --update <1.21 folder> --out <pack folder>
# The install launcher passes --show23-local-ca with the ca.pem from data\profiles\default\server.
# Development runs keep their own working folder outside the install layout.
import asyncio, base64, codecs, csv, datetime, hashlib, io, ipaddress, json, math, os, random, re, secrets, ssl, stat, struct, sys, tempfile, time, zipfile, zlib
import xml.etree.ElementTree as ET
from collections import ChainMap, Counter
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from uuid import UUID, uuid4

if os.name == 'nt':
    from ctypes import WinDLL, WinError, c_uint32, c_wchar_p, get_last_error

    _overlay_attributes = WinDLL('kernel32', use_last_error=True).GetFileAttributesW
    _overlay_attributes.argtypes = [c_wchar_p]
    _overlay_attributes.restype = c_uint32


DEFAULT_ADDRESS = '127.0.0.24'


class ServerLayout(NamedTuple):
    install: str | None
    base: str
    update: str | None
    work: str
    state: str
    logs: str
    replies: str
    messages: str
    catalogue: str
    executables: tuple = ()
    address: str = DEFAULT_ADDRESS


def install_option(args):
    install = None
    command = []
    it = iter(args)
    for arg in it:
        if arg == '--install' or arg.startswith('--install='):
            value = next(it, '') if arg == '--install' else arg.split('=', 1)[1]
            if not value or value.startswith('--') or install is not None:
                sys.exit('install layout: give one folder with --install')
            install = os.path.abspath(value)
        else:
            command.append(arg)
    return install, command


def instance_option(args):
    instance = None
    command = []
    it = iter(args)
    for arg in it:
        if arg == '--instance' or arg.startswith('--instance='):
            value = next(it, '') if arg == '--instance' else arg.split('=', 1)[1]
            if not value or value.startswith('--') or instance is not None:
                sys.exit('give one IPv4 loopback address with --instance')
            instance = value
        else:
            command.append(arg)
    return instance, command


TITLE_ID = 'CUSA43942'
GAME_BUILD = os.environ.get('SHOW24_BUILD', '0100')
# Diagnostics: SHOW24_LOG_REPLIES="universal_profile.,online.,arena_created_player." logs the reply body
# (first 2 KB) of every request whose name starts with one of the prefixes.
REPLY_LOG_PREFIXES = tuple(part.strip() for part in os.environ.get('SHOW24_LOG_REPLIES', '').split(',')
                           if part.strip())
if GAME_BUILD not in ('0100', '0121'):
    sys.exit('SHOW24_BUILD must be 0100 or 0121')


def resolve_layout(here, root, install, *, instance=None):
    address = DEFAULT_ADDRESS if instance is None else instance
    try:
        if not ipaddress.IPv4Address(address).is_loopback:
            raise ValueError()
    except ValueError:
        sys.exit('--instance requires an IPv4 loopback address')
    alternate = address != DEFAULT_ADDRESS
    packaged_table = os.path.join(here, 'tables', f'ol-messages-{TITLE_ID}-{GAME_BUILD}.csv')
    if install is None:
        work = os.path.join(root, 'work')
        logs = os.path.join(root, 'logs', 'server')
        if alternate:
            work = os.path.join(work, 'instances', address)
            logs = os.path.join(logs, address)
        base = os.environ.get('SHOW24_BASE')
        update = os.environ.get('SHOW24_UPDATE') or None
        if not base or not os.path.isdir(base):
            sys.exit('development layout: set SHOW24_BASE to the unpacked CUSA43942 base game')
        if update is not None and not os.path.isdir(update):
            sys.exit('development layout: SHOW24_UPDATE is not a folder')
        return ServerLayout(None, os.path.abspath(base), update and os.path.abspath(update),
                            work, os.path.join(work, 'state.json'), logs, os.path.join(here, 'replies'),
                            packaged_table, os.path.join(work, 'import-cache'), address=address)

    data = os.path.join(install, 'data')
    record_path = os.path.join(data, 'games', TITLE_ID, 'game.json')
    try:
        with open(record_path, encoding='utf-8') as f:
            record = json.load(f)
    except FileNotFoundError:
        sys.exit(f'install layout: game.json not found under data/games/{TITLE_ID}')
    except (OSError, ValueError):
        sys.exit('install layout: cannot read a valid game.json')
    if not isinstance(record, dict) or type(record.get('schema')) is not int or record['schema'] != 1:
        sys.exit('install layout: game.json schema must be 1')
    if record.get('title_id') != TITLE_ID:
        sys.exit(f'install layout: game.json title_id must be {TITLE_ID}')

    def game_folder(kind):
        entry = record.get(kind)
        path = entry.get('path') if isinstance(entry, dict) else None
        if not isinstance(path, str) or not os.path.isabs(path):
            sys.exit(f'install layout: game.json {kind}.path must be an absolute folder')
        if not isinstance(entry.get('version'), str) or not entry['version'].strip():
            sys.exit(f'install layout: game.json {kind}.version must be a string')
        if not os.path.isdir(path):
            sys.exit(f'install layout: game.json {kind} folder does not exist')
        return os.path.abspath(path)

    base = game_folder('base')
    update = game_folder('update') if 'update' in record else None
    replies = os.path.join(here, 'replies')
    if not os.path.isdir(replies):
        sys.exit('install layout: packaged replies folder is missing beside olserver.py')
    if not os.path.isfile(packaged_table):
        sys.exit('install layout: packaged tables/ol-messages.csv is missing beside olserver.py')
    work = os.path.join(data, 'profiles', address if alternate else 'default', 'server')
    logs = os.path.join(data, 'logs', address) if alternate else os.path.join(data, 'logs')
    catalogue = os.path.join(work if alternate else data, 'import-cache')
    return ServerLayout(install, base, update, work, os.path.join(work, 'state.json'),
                        logs, replies, packaged_table, catalogue,
                        tuple(json.dumps(record.get(kind, {}).get('executable'), sort_keys=True)
                              for kind in ('base', 'update')), address)


def load_adjacent(module_name):
    import importlib.util
    path = os.path.join(HERE, module_name + '.py')
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    # The release program folder can be read-only.
    with open(path, 'rb') as file:
        exec(compile(file.read(), path, 'exec'), module.__dict__)
    return module


def use_vendor(vendor):
    # The portable archive ships a Windows wheel. Other interpreters can
    # still use Pillow from their own environment.
    if sys.platform != 'win32' or not os.path.isdir(vendor):
        return
    from importlib.machinery import EXTENSION_SUFFIXES
    if any(os.path.isfile(os.path.join(vendor, 'PIL', '_imaging' + suffix)) for suffix in EXTENSION_SUFFIXES):
        if vendor in sys.path:
            sys.path.remove(vendor)
        sys.path.insert(0, vendor)
        sys.dont_write_bytecode = True


HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.append(HERE)
ROOT = os.path.dirname(HERE)  # the repository folder (server is one level down)
_install, _command_args = install_option(sys.argv[1:] if __name__ == '__main__' else [])
_instance, _command_args = instance_option(_command_args)
if _command_args[:1] == ['setup']:
    sys.exit(load_adjacent('manual_mode').setup_cli(_install, _command_args[1:]))
if _command_args[:1] == ['import-faces']:
    from face_import import cli_import
    _faces_install = None
    if _install is not None:
        try:
            _faces_install = resolve_layout(HERE, ROOT, _install, instance=_instance)
        except SystemExit as error:
            if error.code not in (None, 0):
                print(error.code, file=sys.stderr)
            sys.exit(2)
        if _faces_install.update is None:
            print('install layout: import-faces needs an update in game.json', file=sys.stderr)
            sys.exit(2)
    sys.exit(cli_import(_command_args[1:], install=_faces_install))
use_vendor(os.path.join(HERE, 'vendor'))
LAYOUT = globals().get('_INHERITED_LAYOUT') or resolve_layout(HERE, ROOT, _install, instance=_instance)
WORK = LAYOUT.work
REPLIES_DIR = LAYOUT.replies
LOGDIR = LAYOUT.logs
CATALOGUE_DIR = LAYOUT.catalogue
HOSTS = ['production.mlb.mlbtheshow.net', 'production.mlb24.mlbtheshow.net']
# The runtime's local service resolves this title's service names to its own loopback address.
ADDRESS = LAYOUT.address
PORT = 10000
ACCOUNT_ID = 0x0123456789abcdef  # the emulator's local account id (scout_online.h)
USER_NAME = 'ScoutLocal'

NAMES = {}
IDS = {}
with open(LAYOUT.messages) as f:
    for row in csv.DictReader(f):
        if row['type_id']:
            NAMES[int(row['type_id'], 16)] = row['name']
            IDS[row['name']] = int(row['type_id'], 16)


# ---------------------------------------------------------------- codec
class Writer:
    def __init__(self):
        self.b = bytearray()

    def u8(self, v):
        self.b += struct.pack('<B', v & 0xff)
        return self

    def u16(self, v):
        self.b += struct.pack('<H', v & 0xffff)
        return self

    def u32(self, v):
        self.b += struct.pack('<I', v & 0xffffffff)
        return self

    def u64(self, v):
        self.b += struct.pack('<Q', v & 0xffffffffffffffff)
        return self

    def raw(self, data):
        self.b += data
        return self

    def string(self, s):
        data = s.encode('utf-8') if isinstance(s, str) else bytes(s)
        self.u32(len(data))
        if data:
            n = len(data)
            while n > 0x7f:
                self.b.append((n & 0x7f) | 0x80)
                n >>= 7
            self.b.append(n)
            self.b += data
        return self

    def blob(self, data):
        self.u32(len(data))
        self.b += data
        return self


# The head folder builder (01.00 0xea20f0) folds these letters one byte at a time.
ONE_BYTE_LETTERS = 'ÑÁÉÍÓÚñáéíóú'


def one_byte_letter(error):
    # Keep valid UTF-8, including mixed play logs, and recover only the game's twelve bytes.
    letter = chr(error.object[error.start])
    if letter in ONE_BYTE_LETTERS:
        return letter, error.start + 1
    return '\ufffd', error.end


codecs.register_error('show24_player_name', one_byte_letter)


class Reader:
    def __init__(self, data):
        self.d = data
        self.p = 0

    def left(self):
        return len(self.d) - self.p

    def take(self, n):
        if self.left() < n:
            raise ValueError(f'short read: want {n}, have {self.left()}')
        out = self.d[self.p:self.p + n]
        self.p += n
        return out

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return struct.unpack('<H', self.take(2))[0]

    def u32(self):
        return struct.unpack('<I', self.take(4))[0]

    def u64(self):
        return struct.unpack('<Q', self.take(8))[0]

    def string(self, check_length=False):
        n = self.u32()
        if n == 0:
            return ''
        m, shift = 0, 0
        while True:
            c = self.u8()
            m |= (c & 0x7f) << shift
            shift += 7
            if not c & 0x80:
                break
            if check_length and shift >= 35:    # repeated length must fit the preceding u32
                raise ValueError('unterminated string length')
        if check_length and m != n:
            raise ValueError('mismatched string lengths')
        return self.take(m).decode('utf-8', 'show24_player_name')

    def blob(self):
        return self.take(self.u32())


def frame(name, body):
    body = bytes(body.b if isinstance(body, Writer) else body)
    return struct.pack('<II', len(body) + 8, IDS[name]) + body


# Below the frames there is a chunk layer (connection update routine at image offset 0x16ce9d0):
# the byte stream of frames is cut into pieces of at most 0x7fc0 bytes, each sent as
# [0xa5][flags: 2, plus 4 if the piece is LZ4-compressed][u32 length][bytes]. The receiver drops
# the connection on any other first byte or a length above 0x8000.
CHUNK_MAX = 0x7fc0


def chunk(data):
    out = bytearray()
    for i in range(0, len(data), CHUNK_MAX):
        piece = data[i:i + CHUNK_MAX]
        out += b'\xa5\x02' + struct.pack('<I', len(piece)) + piece
    return bytes(out)


def lz4_block_decode(src, limit=0x8000):
    out = bytearray()
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        out += src[i:i + lit]
        i += lit
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        length = token & 15
        if length == 15:
            while True:
                b = src[i]
                i += 1
                length += b
                if b != 255:
                    break
        length += 4
        if offset == 0 or offset > len(out):
            raise ValueError('bad LZ4 offset')
        for _ in range(length):
            out.append(out[-offset])
        if len(out) > limit:
            raise ValueError('LZ4 output too long')
    return bytes(out)


async def read_chunk(reader):
    """One chunk from the wire: (flags, plain bytes)."""
    head = await reader.readexactly(6)
    length = struct.unpack_from('<I', head, 2)[0]
    if head[0] != 0xa5 or length > 0x8000:
        rest = b''
        try:
            rest = await asyncio.wait_for(reader.read(64), 0.5)
        except Exception:
            pass
        raise ValueError('not a chunk header: ' + (head + rest).hex(' '))
    data = await reader.readexactly(length)
    return head[1], (lz4_block_decode(data) if head[1] & 4 else data)


def expiry(hours=24):
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours)
    return t.strftime('%Y-%m-%dT%H:%M:%S.00Z')


def auth_ticket(w):
    # expiry, 16 bytes, two blocks (they look like a token and its signature)
    return w.string(expiry()).raw(b'SCOUT-AUTH-TKT01').blob(b'scout-token').blob(b'scout-signature')


# CUSA43942 1.00 reads capabilities from the second ticket u64.
# Preserve the legacy local-service flags, including cross-platform bit 0x20. Sign-in copies that
# bit to account flag 0x40000 (+0x250), and the bit is what lets a friend listed as NSW be
# challenged (0x990830 at 0xd8781b) and lets the invited game take a non-PlayStation challenge
# (0xa935c0). The same account flag makes every online pipeline's CrossPlayWarning module
# (begin 0xab1500, test at 0xab1603) queue the "Entering a cross-play gaming area" notice; the
# peer's platform plays no part there. The game's own platform is the constant "PS4"
# (0x16842d0), and a PlayStation-family friend sends ol_ChallengeLobby to the PSN invitation
# route (0x1683960), so the notice cannot be avoided from the server without breaking friend
# challenges (work/pvp-friend/design.md section 7).
LOCAL_SESSION_FLAGS = 0x0123456789abcdef


def session_ticket(w, name=USER_NAME):
    # account id, 64-bit account flags, name, expiry, 16 bytes, two blocks
    return (w.u64(ACCOUNT_ID).u64(LOCAL_SESSION_FLAGS).string(name).string(expiry())
            .raw(b'SCOUT-SESS-TKT01').blob(b'scout-session').blob(b'scout-signature'))


def build_auth_result():
    w = Writer().u8(1)
    auth_ticket(w)
    return frame('olAuthLoginResultV3', w.u32(0).string('').u64(0))


def build_account_response(name=USER_NAME):
    w = Writer().u8(0)
    return frame('olAccountLoginResponse', session_ticket(w, name))


def build_service_answer():
    # Reply to olQueryService ("which server do I use"): a flag byte; an address as the game
    # stores one (IPv4 bytes in network order, ff ff, ten zero bytes) and a port; 16 bytes (the
    # node id the game echoes in olServiceRegisterClient) and a 64-bit number the game's callback
    # ignores (reader 0x16c5340, handler 0xa5b410, callback 0xa0b710).
    # The flag byte must NOT be 0: the handler passes (byte == 0) to the callback, which then
    # throws the sign-in ticket away (0xb13e00) before it takes the node. Runs 72 to 76 sent 0;
    # that is why the game signed in a second time and registered with an all-zero ticket.
    w = Writer().u8(1)
    # The port goes out in network byte order: run 73 sent it little-endian and the game
    # connected to 4135 (0x1027) instead of 10000 (0x2710).
    w.raw(bytes(int(part) for part in ADDRESS.split('.')) + bytes([0xff, 0xff]) + bytes(10)).raw(struct.pack('>H', PORT))
    w.raw(b'SCOUT-NODE-ID-01').u64(1)
    return frame('olServiceAnswer', w)


def parse_service_request(body):
    r = Reader(body)
    out = {'id': r.u32(), 'name': r.string(), 'params': r.string(), 'attachments': {}, 'blobs': {}}
    if r.left():
        names = [r.string() for _ in range(r.u32())]
        # Writer 0x16c4130: a separate blob count follows the list of names. If the bytes do not fit that
        # reading, keep the request anyway (a request that cannot be read is never answered and the game
        # would wait): the old reading counted sizes only.
        try:
            if (names or r.left()) and r.u32() != len(names):
                raise ValueError('attachment name and blob counts differ')
            for n in names:
                data = r.blob()
                out['attachments'][n] = len(data)
                out['blobs'][n] = data
        except Exception as e:
            out['attachments'] = {n: -1 for n in names}
            out['blobs'] = {}
            out['attachment_error'] = repr(e)
    return out


TEAM_SERVICES = {'arena_team.view', 'arena_team.view_by_team', 'arena_mini_season.view_cpu_teams',
                 'singles_mission.view_teams', 'raids.view_team'}


def player_name_bytes(body, tag):
    """Encode just the two name fields in the server's quoted player rows, after XML assembly."""
    data = bytearray()
    start = 0
    for row in re.finditer(rf'<{tag} [^>]*>', body):
        for field in re.finditer(r' (?:first|last)_name="([^"]*)"', row[0]):
            name = field[1]
            if name.isascii() or any(not c.isascii() and c not in ONE_BYTE_LETTERS for c in name):
                continue
            data.extend(body[start:row.start() + field.start(1)].encode('utf-8'))
            data.extend(name.encode('latin-1'))
            start = row.start() + field.end(1)
    data.extend(body[start:].encode('utf-8'))
    return data


def build_service_response(req_id, name, body):
    if isinstance(body, str):
        if name in TEAM_SERVICES:
            body = player_name_bytes(body, 'arena_player')
        elif name == 'arena_squad.get_loading_screen':
            body = player_name_bytes(body, 'player')
    return frame('olServiceResponse', Writer().u32(req_id).string(name).string(body))


# The reply to a service request is an XML document with any root element and two children:
#   <status><id>0</id><message>text</message></status>   id 0 = good (validator 0xa79db0; without
#                                                         it the game shows "Response Error. Code 2.")
#   <response ...>...</response>                          what the request's handler reads; missing
#                                                         gives "Response Error. Code 1."
# Inside <response> the handlers read values from ATTRIBUTES (accessors 0xacd5a0 text, 0xacdc10
# and 0xacda50 numbers); child elements are sub-records. Run 77 sent a bare <response/> and got
# code 2.
def envelope(inner='<response/>', status=0, message='OK'):
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<result><status><id>%d</id><message>%s</message></status>'
            '%s</result>\n' % (status, message, inner))


EMPTY_XML = envelope()
POST_GAME_FALLBACK = envelope('<response><post_game/></response>')  # required by 0xbfbd30 / 0xbfc05c


# ---------------------------------------------------------------- content updates (rosters)
# The game asks content_update.latest {"content_update_type": T} for each type and expects
#   <response><content_update uuid= created_at= content_url= md5= description= id= name= size=/></response>
# (parser 0xaebf10; all eight attributes are required). If md5 and size differ from the zip it
# has cached, it downloads content_url (plain HTTP GET, which the emulator's sink sends to our web
# listener) and reads one named file out of the zip (0xa08610). Without the element the game
# reports "Failed to Download Live Roster." and Diamond Dynasty refuses to open (run 78).
# Serve roster bundles from the selected disc source with any launcher overlays applied.
# The resulting archives stay in the server's local work directory.
CONTENT_DIR = os.path.join(WORK, 'content')
CONTENT_URL = 'https://s3.amazonaws.com/mlb24-production-2024/scout-content/'
# Where the roster files come from: "base" is the v1.00 disc (launch-day rosters), "patch" the
# v1.21 update. Both use the LE77 roster format. The default remains "base".
ROSTER_DIRS = {'base': os.path.join(LAYOUT.base, 'FRONTEND', 'STATS')}
if LAYOUT.update is not None:
    ROSTER_DIRS['patch'] = os.path.join(LAYOUT.update, 'FRONTEND', 'STATS')
ROSTER_SOURCE = 'base'
CONTENT = {  # type: (file name inside the zip, file on the disc)
    'LIVE_ROSTERS': ('roster_LIVE.dat', 'ROSTER_LIVE.DAT'),
    'DEFAULT_ROSTERS': ('roster.dat', 'ROSTER.DAT'),
    'MTO_ROSTERS': ('roster_MTO.dat', 'ROSTER_MTO.DAT'),
    'INJ_ROSTERS': ('roster_LIVE.dat', 'ROSTER_INJ.DAT'),   # the client uses the Live ZIP member for injuries
}
_content_info = {}
# A real roster file is 11,329,484 bytes. Mod-pack rosters above these caps are refused and the
# stock roster is served instead, so a broken or hostile pack cannot stall Play or fill memory.
# Stock files are never capped.
ROSTER_MAX_BYTES = 32 * 1024 * 1024
ROSTER_OVERLAY_TOTAL_BYTES = 64 * 1024 * 1024


class RosterRule(NamedTuple):
    guest: bytes
    root: Path
    source: bytes
    directory: bool | None   # None: the source was missing when the manifest was read


def overlay_components(path):
    """Validate BBMODS1 components before passing any of them to the host filesystem."""
    components = path.split(b'/')
    for part in components:
        if (not part or len(part) > 255 or part.endswith((b'.', b' ')) or
                any(c < 32 or c == 127 or c in b'\\:<>"|?*' for c in part)):
            raise ValueError('invalid relative path')
        stem = part.split(b'.', 1)[0].rstrip(b' ').upper()
        if (stem in (b'CON', b'AUX', b'PRN', b'NUL', b'CONIN$', b'CONOUT$') or
                stem[:3] in (b'COM', b'LPT') and
                stem[3:] in (b'0', b'1', b'2', b'3', b'4', b'5', b'6', b'7', b'8', b'9',
                             b'\xc2\xb9', b'\xc2\xb2', b'\xc2\xb3')):
            raise ValueError('reserved device name')
    return [part.decode('utf-8') for part in components]


def overlay_directory(path):
    if os.name == 'nt':
        # Inspect the reparse entry itself, including tags that lstat may follow.
        attributes = _overlay_attributes(str(path))
        if attributes == 0xffffffff:
            raise WinError(get_last_error())
        if attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DEVICE):
            raise ValueError('reparse point or device')
        return bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY)
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError('link or special file')
    return stat.S_ISDIR(info.st_mode)


def overlay_source(root, relative):
    if len(os.fsencode(root)) + 1 + len(relative) >= 1024:
        raise ValueError('host path too long')
    parts = overlay_components(relative)
    path = root
    directory = overlay_directory(path)
    for part in parts:
        if not directory:
            raise NotADirectoryError(str(path))
        child = path / part
        try:
            directory = overlay_directory(child)
        except FileNotFoundError:
            if os.name == 'nt':
                raise
            # The engine checks exact names first and folds ASCII case only on a miss.
            match = next((name for name in os.listdir(path)
                          if os.fsencode(name).lower() == part.encode('utf-8').lower()), None)
            if match is None:
                raise
            child = path / match
            directory = overlay_directory(child)
        path = child
    return path, directory


def load_roster_overlay(manifest, app0, log):
    """Read the same startup snapshot and limits as runtime_file.c's configure_mods."""
    if not manifest:
        return []
    manifest = Path(manifest)
    rules = []
    line_number = 1
    try:
        if overlay_directory(manifest):
            raise ValueError('manifest is a directory')
        with manifest.open('rb') as file:
            if file.readline(965).removesuffix(b'\n').removesuffix(b'\r') != b'BBMODS1':
                raise ValueError('invalid header')
            while line := file.readline(965):
                line_number += 1
                line = line.removesuffix(b'\n')
                if len(line) > 964 or len(rules) == 4096:
                    raise ValueError('overlay limit exceeded')
                kind, guest, source = line.removesuffix(b'\r').split(b'\t')
                if kind not in (b'F', b'R') or len(guest) > 480 or len(source) > 480:
                    raise ValueError('invalid overlay entry')
                overlay_components(guest)
                if kind == b'F' and (b'/' not in source or source.startswith(b'.')):
                    raise ValueError('pack source must start with its installed pack folder')
                root = manifest.parent if kind == b'F' else Path(app0)
                try:
                    _, directory = overlay_source(root, source)
                except FileNotFoundError:
                    # Like configure_mods: a missing source keeps its rule (stock is served
                    # where it applies), and every other rule still applies.
                    log(f'content: missing overlay source {os.fsdecode(source)} for '
                        f'{os.fsdecode(guest)}; falling back to stock')
                    directory = None
                rules.append(RosterRule(guest.lower(), root, source, directory))
    except (OSError, ValueError) as error:
        log(f'content: rejected roster overlay at line {line_number} ({error}); using stock')
        return []
    return rules


def read_limited(path, limit, limit_name):
    """Stat, then read at most limit + 1 bytes, so a file that grows after the stat is still refused."""
    with path.open('rb') as file:
        size = os.fstat(file.fileno()).st_size
        if size > limit:
            raise ValueError(f'{size:,} bytes, over {limit_name}')
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'grew past {limit_name} while being read')
    return data


def read_effective_roster(stock, disc_name, rules, log, budget=None):
    """Resolve one guest file. Directory redirects merge stock files on a miss.

    An overlay file over ROSTER_MAX_BYTES, or over budget (the overlay bytes the caller has
    left), falls back to stock. Callers charge the budget when the returned source is not stock."""
    if budget is None or budget >= ROSTER_MAX_BYTES:
        limit, limit_name = ROSTER_MAX_BYTES, f'the {ROSTER_MAX_BYTES:,}-byte roster limit'
    else:
        limit = max(budget, 0)
        limit_name = f'the {limit:,} bytes left of the {ROSTER_OVERLAY_TOTAL_BYTES:,}-byte overlay roster total'
    requested = b'FRONTEND/STATS/' + disc_name.encode('ascii')
    guest = requested.lower()
    child = None
    for rule in reversed(rules):
        if guest == rule.guest or guest.startswith(rule.guest + b'/'):
            suffix = requested[len(rule.guest):]
            relative = rule.source + suffix
            try:
                if rule.directory is None:
                    raise FileNotFoundError('the overlay source is missing')
                if suffix and not rule.directory:
                    raise NotADirectoryError('overlay file masks a roster parent')
                source, directory = overlay_source(rule.root, relative)
                if directory or child:
                    raise ValueError('overlay directory masks the roster file')
                return source, read_limited(source, limit, limit_name)
            except (OSError, ValueError) as error:
                log(f'content {disc_name}: {rule.root.as_posix()}/{os.fsdecode(relative)} ({error}); using stock')
            break
        if rule.guest.startswith(guest + b'/'):
            child = rule
    else:
        if child:
            log(f'content {disc_name}: {child.root.as_posix()}/{os.fsdecode(child.source)} '
                '(overlay directory masks the roster file); using stock')
    return stock, stock.read_bytes()


def roster_zip(path, inner, roster, log):
    """Reuse the byte-keyed archive when intact, or atomically replace it."""
    try:
        data = path.read_bytes()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() == [inner] and archive.getinfo(inner).file_size == len(roster):
                if archive.read(inner) == roster:
                    return data
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error):
        pass
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(zipfile.ZipInfo(inner), roster, zipfile.ZIP_DEFLATED, compresslevel=6)
    data = buffer.getvalue()
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.part', delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        os.replace(temporary, path)
    except OSError as error:
        log(f'content: could not cache {path.name} ({error})')
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                log(f'content: could not remove {temporary.name} ({error})')
    return data


def build_content(log=print, *, rules=None):
    """Snapshot effective rosters once, so their metadata and HTTP bytes agree."""
    folder = Path(CONTENT_DIR) / ROSTER_SOURCE / 'roster-v1'
    if rules is None:
        rules = load_roster_overlay(os.environ.get('BB_MODS_MANIFEST'), LAYOUT.base, log)
    log(f'content: rosters from "{ROSTER_SOURCE}" ({ROSTER_DIRS[ROSTER_SOURCE]})')
    updates = {}
    digests = {}
    overlay_budget = ROSTER_OVERLAY_TOTAL_BYTES
    for slot, (kind, (inner, disc_name)) in enumerate(CONTENT.items(), 1):
        stock = Path(ROSTER_DIRS[ROSTER_SOURCE]) / disc_name
        try:
            source, roster = read_effective_roster(stock, disc_name, rules, log, overlay_budget)
        except OSError as error:
            log(f'content {kind}: cannot read {stock} ({error}); no update available')
            continue
        if source != stock:
            overlay_budget -= len(roster)
        digest = hashlib.sha256(roster).hexdigest()
        digests[disc_name] = digest
        name = f'{kind}-{digest}.zip'
        data = roster_zip(folder / name, inner, roster, log)
        md5 = hashlib.md5(data).hexdigest()
        # Keep the ID positive and reserve three low bits for the four roster types.
        update_id = ((int(digest[:8], 16) & 0x0fffffff) << 3) | slot
        update_uuid = UUID(bytes=hashlib.sha256(name.encode('ascii')).digest()[:16], version=4)
        updates[kind] = {'name': name, 'data': data, 'md5': md5, 'id': update_id, 'uuid': update_uuid}
        log(f'content {kind}: {source} -> {name}, {len(data)} bytes, md5 {md5}')
    _content_info.clear()
    _content_info.update(updates)
    return digests


def content_update_reply(params):
    try:
        kind = json.loads(params or '{}').get('content_update_type', '')
    except ValueError:
        kind = ''
    info = _content_info.get(kind)
    if not info:
        return None
    return ('<response><content_update uuid="%s" created_at="2023-03-28T00:00:00Z" '
            'content_url="%s%s" md5="%s" description="Local roster" id="%d" name="%s" size="%d"/></response>'
            % (info['uuid'], CONTENT_URL, info['name'], info['md5'], info['id'], kind, len(info['data'])))


# ---------------------------------------------------------------- what the server remembers
# One JSON file for the local player (probes\\olserver\\state.json, local only). So far: the
# Diamond Dynasty team made with arena_team.create.
STATE_FILE = LAYOUT.state
DD_TEAM_ID = 10001       # custom logo and uniform branches (0x9e7885, 0x199723a)
LEGACY_DD_TEAM_ID = 1


def migrate_local_team(state):
    team = state.get('arena_team')
    old_ids = (LEGACY_DD_TEAM_ID, str(LEGACY_DD_TEAM_ID))
    if not isinstance(team, dict) or team.get('id') not in old_ids:
        return False
    team['id'] = DD_TEAM_ID
    if team.get('arena_team_id') in old_ids:
        team['arena_team_id'] = DD_TEAM_ID
    for side in ('home', 'away'):
        key = f'{side}_uniform_id'
        # An absent selector inherited the custom ID. An explicit 1 can also mean Boston
        # home (0xdb8a18). GUESS for old saves with no selection history: saved parts on
        # this side indicate a custom save, as in run 85.
        if key not in team or (team[key] in old_ids and any(
                name.startswith('uniform_') and name.endswith(f'_{side}') for name in team)):
            team[key] = DD_TEAM_ID
    return True


# A progress file that exists but cannot be read is never treated as "no progress": the next save
# would replace the player's collection with an almost empty file. Another program (a virus scanner,
# a backup) can hold the file for a moment, so the read is retried briefly first.
STATE_READ_TRIES = 5
STATE_READ_PAUSE = 0.05


# Reloaded reply code uses the running server's module, because that one may hold an unsaved change.
progress_file = globals().get('_INHERITED_PROGRESS') or load_adjacent('progress_file')
dd_squads = load_adjacent('dd_squads')
StateUnreadable = progress_file.StateUnreadable
UNSAVED_RETRY = 5.0         # seconds between tries to write a change that could not be saved
UNSAVED_LAST_WAIT = 3.0     # the same when the server ends; stop_service has this much time left


def load_state(*, migrate_team=True):
    state = progress_file.progress(STATE_FILE).read(STATE_READ_TRIES, STATE_READ_PAUSE)
    if migrate_team:
        changed = migrate_local_team(state)
        if 'bullpen_slots' not in state:
            changed = migrate_bullpens(state) or changed
            state['bullpen_slots'] = 1
        if changed:
            save_state(state)
    return state


def save_state(state):
    """Never raises for a file problem: a change that cannot be written yet is kept and tried again.

    False while the change is only in memory, for example on a full disk, or if another program changed the
    file while an earlier save was waiting: then that file is used, and load_state() returns it."""
    return progress_file.progress(STATE_FILE).write(state)


def confirm_saved():
    """Raises OSError while the newest change is only in memory and would be lost if the server ended."""
    progress = progress_file.progress(STATE_FILE)
    if not progress.kept():
        progress.flush()
    if not progress.kept():
        raise OSError('the progress is only in memory')


def refuse_start(log, error):
    log(f'progress: the server does not start. {error}')    # Players send this file, not the console text.
    sys.exit(str(error))


async def retry_unsaved():
    while True:
        await asyncio.sleep(UNSAVED_RETRY)
        progress_file.flush_all()


# ---------------------------------------------------------------- profile XP and rewards
# Both Show 24 initializers register the same signed amounts. See docs/xp-events-24.md.
XP_GRANT_24 = (50, 25, 40, 100, 150, 8, 15, -30, 75, -25, -20, -10, -30, 30, 15,
               75, 15, 60, 60, -50, 5, 75, -25, -25, 0, -10, -10)
XP_GRANT = {'0100': XP_GRANT_24, '0121': XP_GRANT_24}[GAME_BUILD]
# The local service uses base XP for Amateur and Minors (2 and 3), which lack initialized rates.
XP_DIFFICULTY_PERCENT = (100, 125, 100, 100, 100, 110, 115, 120, 125)
GRANT_CLOCK_SLACK = 300           # seconds a grant may lie ahead of this PC's clock
UP_XP_PER_LEVEL = 10000                   # invented level curve
PATH_LEVELS = 40                          # invented reward path, including level 1 at 0 tickets
PATH_STEP = 2500                          # invented tickets per tier
PATH_TOTAL = (PATH_LEVELS - 1) * PATH_STEP
BONUS_STEP = 25000                        # shown by the game's Unlimited Bonus Rewards text
# Since schema 15 (r17) the season data lists the retail stop thresholds and its own loop step.
RETAIL_PATH_SCHEMA = 15
# Since schema 16 (r18) team_affinity.json carries the Team Affinity chapter track and its task rows.
AFFINITY_CHAPTER_SCHEMA = 16
# Since schema 17 (r19) mini_seasons.json carries the Mini Season Select tiles and their goals.
MINI_SEASON_SCHEMA = 17
# Since schema 18 (r20) the shop packs with recorded odds use them (shop_pack_odds).
RECORDED_RULES_SCHEMA = 18
# Since schema 19 (r21) moments.json lays out the Moments screen: one browser set per program,
# recorded lengths and goal text, and each Moment's own reward paid once.
MOMENT_SCREEN_SCHEMA = 19
CONTENT_MAX_SCHEMA = MOMENT_SCREEN_SCHEMA
RETAIL_PATH_MAX_STOPS = 60
RETAIL_PATH_MAX_QUANTITY = 50
STUBS_PER_GAME = 200                      # invented flat amount until win/loss is known
STARTING_STUBS = 5000                     # a new install's opening balance, enough for a few packs
PROGRAM_ID = 1                            # local reward path
PROGRAM_NAME = 'Season 1 XP Reward Path'
PROGRAM_DESCRIPTION = 'Earn XP by playing games.'
STUBS_EXTRA_TYPE = 0                       # older revisions' recorded replies (an XP icon in Show 24)
STUBS_EXTRA_TYPE_24 = 1                    # Show 24 icon tables in FRONTEND.PS4: icon_xp (0), icon_stub (1)


class PathTier(NamedTuple):
    level: int
    threshold: int
    stubs: int
    pack_id: int
    card: dict | None = None
    claim: str = 'reward'
    quantity: int = 1


LEGACY_PATH_TIERS = tuple(
    PathTier(level, (level - 1) * PATH_STEP, 0 if level % 5 == 0 else 200,
             510003 if level == PATH_LEVELS else 510001 if level % 5 == 0 else 0)
    for level in range(1, PATH_LEVELS + 1)
)


class SeasonPath(NamedTuple):
    revision: str
    tiers: tuple
    bonus: tuple
    duration_days: int = 0
    bonus_step: int = BONUS_STEP


def path_layout(season=None):
    """Stop thresholds and loop step of a season path. Without one, the invented 40-tier layout."""
    if season is None:
        season = active_title_content().season_path
    tiers = season.tiers if season is not None and season.tiers else LEGACY_PATH_TIERS
    thresholds = tuple(tier['threshold'] if isinstance(tier, dict) else tier.threshold for tier in tiers)
    return thresholds, season.bonus_step if season is not None else BONUS_STEP


def disc_card_uuid(item_id):
    # roster_decode.py indexes a Live Series edition by its native 16-bit roster ID.
    roster_id = item_id - 1_000_000
    return f'disc-player-{roster_id}' if 0 < roster_id <= 0xffff else None


def effective_season_path():
    """Resolve exact editions and usable packs before presenting or paying a tier."""
    path = active_title_content().season_path
    if path is None:
        return SeasonPath('', LEGACY_PATH_TIERS, ())
    cards_by_id = {card['item_id']: card for card in all_cards()}
    art = player_art()['override'] if cards_by_id else {}
    imported = imported_pack_cards()
    usable_packs = {}

    def resolve(reward, level, threshold):
        kind = reward['kind']
        if kind == 'stubs':
            return PathTier(level, threshold, reward['amount'], 0)
        if kind == 'card':
            item_id = reward['item_id']
            card = cards_by_id.get(item_id)
            handle, art_id = art.get(item_id, ('', 0))
            if (card and card['uuid'] == reward['uuid'] and card['display_position'] in FIELD_NUMBER
                    and handle and handle != 'ACTIONGENERIC' and art_id > 0
                    and (art_id == item_id or card['uuid'] == disc_card_uuid(item_id))):
                return PathTier(level, threshold, 0, 0, card)
        else:
            pack_id = reward['product_id']
            if pack_id not in usable_packs:
                pack = SHOP_PACKS.get(pack_id)
                # A choice pack is granted like an authored program's; it opens with fillers.
                usable_packs[pack_id] = (pack_id in choice_pack_products() if pack is None else
                                         shop_picture_available(pack)
                                         and shop_reward_pools(pack, imported) is not None)
            if usable_packs[pack_id]:
                return PathTier(level, threshold, 0, pack_id, quantity=reward.get('quantity', 1))
        return PathTier(level, threshold, reward['fallback']['amount'], 0, claim='substitute')

    tiers = tuple(resolve(tier['reward'], tier['level'], tier['threshold']) for tier in path.tiers)
    bonus = tuple(resolve(reward, index, path.bonus_step) for index, reward in enumerate(path.bonus, 1))
    return SeasonPath(path.revision, tiers, bonus, path.duration_days, path.bonus_step)


def program_tickets(profile):
    return max(0, profile.get('program_tickets', 0))


def grant_card_copies(state, card, amount):
    gains = state.setdefault('pack_shop', {}).setdefault('gained_cards', {})
    gains[card['uuid']] = gains.get(card['uuid'], 0) + amount


def grant_path_reward(state, profile, tier):
    if tier.card is not None:
        grant_card_copies(state, tier.card, 1)
    elif tier.pack_id:
        for _ in range(tier.quantity):
            grant_owned_pack(state.setdefault('pack_shop', {}), tier.pack_id)
    else:
        profile['stubs'] = profile.get('stubs', 0) + tier.stubs


def path_claims(profile, season):
    return set(profile.get('program_reward_claims', {}).get(season.revision, ()))


def path_tier_claimed(tier, claims):
    return f'{tier.level}:reward' in claims or f'{tier.level}:{tier.claim}' in claims


def grant_program_tiers(state, tickets, season=None):
    """Grant eligible tiers before persisting rewards and their claim IDs together."""
    if season is None:
        season = effective_season_path()
    profile = state.setdefault('profile', {})
    claimed = set(profile.get('program_tier_claims', ()))
    claims = path_claims(profile, season)
    changed = False
    for tier in season.tiers:
        paid = path_tier_claimed(tier, claims) if season.revision else tier.level in claimed
        if tier.threshold > tickets or paid:
            continue
        grant_path_reward(state, profile, tier)
        claims.add(f'{tier.level}:{tier.claim}')
        claimed.add(tier.level)
        changed = True
    if changed:
        profile['program_tier_claims'] = sorted(claimed)
        if season.revision:
            profile.setdefault('program_reward_claims', {})[season.revision] = sorted(claims)
    if season.bonus:
        thresholds, step = path_layout(season)
        earned = max(0, (tickets - thresholds[-1]) // step)
        paid = profile.get('program_bonus_claims', {}).get(season.revision, 0)
        for index in range(paid, earned):
            grant_path_reward(state, profile, season.bonus[index % len(season.bonus)])
        if earned > paid:
            profile.setdefault('program_bonus_claims', {})[season.revision] = earned
            changed = True
    return changed


def program_fields(profile, *, available=True, duration_days=0, season=None):
    thresholds, step = path_layout(season)
    total = thresholds[-1]
    earned = program_tickets(profile)
    capped = min(earned, total)
    # Stops reached. The 40-tier layout pays level 1 at 0 XP; the retail one starts at its first stop.
    reached = sum(threshold <= capped for threshold in thresholds)
    level = max(1, reached)
    next_level = min(reached + 1, len(thresholds))
    name = PROGRAM_NAME if available else 'Program unavailable'
    desc = PROGRAM_DESCRIPTION if available else 'This program is unavailable on the local server.'
    return dict(id=PROGRAM_ID if available else 0, name=name, name_short=name, subtitle=desc, description=desc,
                tickets_earned=capped, total_program_tickets=total, xp_earned=earned,
                current_level=level, next_level=next_level, xp_to_next_level=thresholds[next_level - 1] - capped,
                percent_complete=100 * capped // total, is_complete=int(capped == total),
                # The Show 24 program reader starts a countdown from seconds in this field.
                current_stage=0, remaining_time=duration_days * 86400, ui_type=0,
                unlimited_tickets_earned=max(0, earned - total) % step,
                texture_name='', texture_name_bkg='',
                xp_earned_apao34n_=earned,  # script 0xe344726d, amount paired with progress_subtitle
                bonus_xp_aaaaaaavtey_=max(0, earned - total) % step,  # script 0xc4737c06
                program_banner_aepd1z99='',  # script 0x861a496e, optional header binding
                reward_unlocks_aaaa0aaa_yvx=reached if available else 0)  # script 0xf97c6860, P_DATA count


def program_goal(program, tickets, *, available=True, maximum=PATH_TOTAL, goal_name='Earn XP',
                 show_xp_tier=True, levels=PATH_LEVELS):
    # Use one unlocked stage and one non-moment goal. 0xf0b888 selects stage index zero.
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    name = goal_name if available else 'Unavailable'
    maximum = maximum if available else 1
    description = program.attrib['description']
    if available and show_xp_tier:
        level = int(program.attrib['reward_unlocks_aaaa0aaa_yvx'])
        remaining = int(program.attrib['xp_to_next_level'])
        description = (f'Tier {level} of {levels}. {remaining} XP to the next tier.'
                       if remaining else f'Tier {levels} of {levels}. Reward path complete.')
    common = dict(id=1, name=name, description=description, type=10,
                  type_tab=0, is_complete=int(tickets >= maximum), tickets=0)
    goals = mini_node(stage, 'goals', is_group=0, mode_name='', **common)
    goal = mini_node(goals, 'goal', progress_current=tickets, progress_max=maximum,
                     mission_criteria_id=0, preview_count=0, stat='', **common)
    ET.SubElement(goal, 'items')
    return stage


def program_pack_fields(pack_id):
    pack = SHOP_PACKS.get(pack_id)
    if pack is None:
        choice = choice_pack_products()[pack_id]
        name, description, texture = (choice[key] for key in ('name', 'description', 'texture'))
        item_type, rarity = 6, RARITY_ID['Diamond']
    else:
        name, description, texture = pack.name, shop_description(pack, None), shop_pack_texture(pack)
        item_type, rarity = 4, max(RARITY_ID.get(draw.rarity, 0) for draw in pack.draws)
    return dict(id=pack_id, item_id=pack_id, type_id=item_type, name=name, description=description,
                texture_name=texture, quantity=1, rank=0, rarity_id=rarity,
                no_sell=1, odds_valid=0, item_draft_pack_id=0, anim_index=0,
                is_live_set=0, captain=0, captained=0, set_name='',
                item_label_aaadeb49z9__=name)  # script 0xf1697e59


def program_card_item(card, quantity, *, tag='item'):
    item = ET.fromstring(shop_revealed_card(card, quantity, is_new=False))
    item.tag = tag
    item.set('item_label_aaadeb49z9__', card['name'])
    ET.SubElement(item, 'item_exclusives')
    return item


def program_item(parent, tier, *, tag='item'):
    if tier.card is not None:
        parent.append(program_card_item(tier.card, 1, tag=tag))
        return
    fields = dict(program_pack_fields(tier.pack_id), quantity=tier.quantity) if tier.pack_id else dict(
        id=0, item_id=0, type_id=-1, name='Stubs', description='Stubs credited to your wallet.',
        quantity=0, rank=0, rarity_id=0, texture_name='', item_label_aaadeb49z9__='Stubs')
    item = mini_node(parent, tag, **fields)
    ET.SubElement(item, 'item_exclusives')


def program_extra(parent, tag, amount, *, type_index=STUBS_EXTRA_TYPE):
    mini_node(parent, tag, amount=amount, type_index=type_index, label='Stubs')


def reward_item_tab():
    # Both ol_MissionGroup and Programs_RewardList_Type put unknownitem before Card in Show 24.
    return 1 if active_title_content().schema_version >= 14 else 0


def program_tier_row(parent, tier, tickets, claimed):
    item_tab = reward_item_tab()
    if tier.card is not None:
        item_id, name, type_id = tier.card['item_id'], tier.card['name'], 0
    elif tier.pack_id:
        fields = program_pack_fields(tier.pack_id)
        item_id, name, type_id = fields['id'], fields['name'], fields['type_id']
    else:
        item_id, name, type_id = 0, 'Stubs', -1
    has_item = type_id >= 0
    row = mini_node(parent, 'reward', id=item_id, level=tier.level, name=name,
                    type_id=type_id, tickets_required=tier.threshold, cur_val=tickets,
                    start_of_stage=0, no_sell=1, is_featured=0,
                    display_index=item_tab if has_item else item_tab + 1, label_index=1 if has_item else 2,
                    is_claimed=int(claimed), status_index=int(claimed),
                    stage_level_9irt____=tier.level,  # script 0x86784c76
                    reward_status_aafaaa9agx_5=tier.threshold)  # script 0xbb1f070a
    program_item(row, tier)
    # The label template binds extra[0].amount even when it picks the card or pack name.
    program_extra(ET.SubElement(row, 'extras'), 'extra', tier.stubs,
                  type_index=STUBS_EXTRA_TYPE_24 if item_tab else STUBS_EXTRA_TYPE)
    return row


def program_view(params):
    PROGRAM_MOMENT_CONTEXT.set(None)
    PROGRAM_MOMENT_LAUNCH.set(None)
    BROWSER_MOMENT_CONTEXT.set(())
    query = params_of(params)
    program_id = query.get('program_id', 0) if isinstance(query, dict) else None
    division = affinity_index(program_id, AFFINITY_PROGRAM_BASE, len(AFFINITY_DIVISIONS))
    if division is None:
        club = affinity_index(program_id, AFFINITY_LEGACY_PROGRAM_BASE, len(MLB_TEAMS))
        if club is not None:
            division = club // 5
    if division is not None:
        return affinity_view(division)
    content = active_title_content()
    authored = next((record for key, record in content.programs.items() if str(key) == str(program_id)), None)
    if authored is not None:
        return authored_program_view(authored)
    available = str(program_id) in ('0', str(PROGRAM_ID))
    state = load_state() if available else {}
    profile = state.get('profile', {})
    tickets = program_tickets(profile)
    season = effective_season_path() if available else SeasonPath('', (), ())
    # Reconcile existing saves and never consume the pending delta before view_post_game.
    if available and grant_program_tiers(state, tickets, season):
        save_state(state)
        profile = state['profile']
    response = ET.Element('response')
    # Program_IsComplete (0xf0e522) uses max_program_tickets on detail.
    # total_program_tickets is the separate progress-list field (0x9c3f32).
    # Program_CheckForReward (0xf0e980) takes True as a request to enter the
    # native bonus transition (UI 0x359990). We settle bonus rewards in the save.
    thresholds, step = path_layout(season)
    total = thresholds[-1]
    program = mini_node(response, 'program', max_program_tickets=total,
                        max_bonus_tickets=step, has_unlimited_reward='False',
                        just_completed_program='False',
                        **program_fields(profile, available=available, duration_days=season.duration_days,
                                         season=season))
    stage = program_goal(program, min(tickets, total), available=available, maximum=total,
                         levels=len(thresholds))
    if available:
        program_daily_goals(stage, profile)
    rewards = ET.SubElement(program, 'rewards')
    if available:
        claims = path_claims(profile, season)
        legacy_claims = set(profile.get('program_tier_claims', ()))
        for tier in season.tiers:
            paid = path_tier_claimed(tier, claims) if season.revision else tier.level in legacy_claims
            program_tier_row(rewards, tier, min(tickets, total), paid)
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    if season.bonus:
        paid = profile.get('program_bonus_claims', {}).get(season.revision, 0)
        for offset in range(len(season.bonus)):  # Indexed texture paths 0x360670–0x3608b0.
            reward = season.bonus[(paid + offset) % len(season.bonus)]
            pack = SHOP_PACKS.get(reward.pack_id)
            amount = reward.quantity if pack and reward.quantity > 1 else reward.stubs
            mini_node(unlimited, 'unlimited_reward', texture_name=shop_pack_texture(pack) if pack else '',
                      name=pack.name if pack else 'Stubs', amount=amount, type_id=4 if pack else -1)
    else:
        for _ in range(6):
            mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


# Game 1.21 asks for some program list groups under other ids than 1.00 (seen live 2026-11-29:
# Programs > Team Affinity sent 10015, Moments > Other Programs sent 10017). Map them to the 1.00 ids
# the content uses.
PROGRAM_GROUP_ALIASES = {'0121': {'10015': '10002', '10017': '10005'}}


def client_program_group(group):
    """The id this build's client uses for a 1.00 program group id."""
    for client, ours in PROGRAM_GROUP_ALIASES.get(GAME_BUILD, {}).items():
        if ours == str(group):
            return int(client)
    return group


def program_list(params):
    query = params_of(params)
    group = str(query.get('program_group_id', 10000)) if isinstance(query, dict) else ''
    group = PROGRAM_GROUP_ALIASES.get(GAME_BUILD, {}).get(group, group)
    if group == '10002':
        return affinity_list(range(len(AFFINITY_DIVISIONS)))
    club = affinity_index(group, AFFINITY_CLUB_GROUP_BASE, len(MLB_TEAMS))
    if club is not None:
        return affinity_list((club // 5,))
    authored = [program for program in active_title_content().programs.values()
                if any(str(group_id) == group for group_id in program['list_groups'])]
    if authored:
        return authored_program_list(authored)
    # 10000 is the default catalogue. Unimplemented groups have countable empty lists.
    response = ET.Element('response')
    fields = program_fields(load_state().get('profile', {})) if group == '10000' else None
    mini_node(response, 'active_program', id=fields['id'] if fields else 0,
              name_short=fields['name_short'] if fields else '', texture_name='')
    programs = mini_node(response, 'programs', display_mode='list')
    if fields:
        season = effective_season_path()
        fields['remaining_time'] = season.duration_days * 86400
        program = mini_node(programs, 'program', **fields, featured_label_rtay_8i_='Tier Rewards')
        featured = ET.SubElement(program, 'featured_items')
        if season.revision:
            items = [tier for tier in season.tiers if tier.card is not None or tier.pack_id]
            for tier in (items[:1] + items[-1:] if len(items) > 1 else items):
                program_item(featured, tier, tag='featured_item')
        else:
            for pack_id in (510001, 510003):
                program_item(featured, PathTier(0, 0, 0, pack_id), tag='featured_item')
    return mini_xml(response)


def add_bonus_xp(params):
    # Both callbacks immediately return (0xbfd550, 0xf0bc50). No delta or claim is read.
    return '<response><bonus_xp amount="0"/></response>'


MISSION_CONTENT_DIR = Path(HERE) / 'content' / TITLE_ID / 'r21'
DAILY_GOAL_GROUP_ID = 730000
MISSION_REROLL_FLAG = 'reward_flag_ab_dkxi'  # 0x35fa44, hash 0xbc667a79 gates Get New Mission
# Type-0 detail indexes the global slot vector. Keep one small ordered board.
DAILY_SLOT_LIMIT = 10
MISSION_MODES = (3, 6, 8)  # Play vs. CPU, Mini Seasons, Conquest
CARD_MISSION_SERIES = ('Live Series', 'Monthly Awards', 'Topps Now', 'World Baseball Classic', 'Awards')
# Each tuple holds the display unit followed by the team/card stats to sum.
STAT_MISSIONS = {
    'hits': ('Hits', 'hits'),
    'home_runs': ('HR', 'home_runs'),
    'extra_base_hits': ('XBH', 'doubles', 'triples', 'home_runs'),
    'rbi': ('RBI', 'rbi'),
    'runs': ('Runs', 'runs'),
    'stolen_bases': ('SB', 'stolen_bases'),
    'pitching_strikeouts': ('K', 'pitching_strikeouts'),
    'shutout': ('Games',),
    'win_margin': ('Games',),
    'walks': ('Walks', 'walks'),
    'doubles': ('Doubles', 'doubles'),
    'triples': ('Triples', 'triples'),
}


class MissionContentInvalid(ValueError):
    """An authored Diamond Dynasty revision could not be activated."""


class TitleContent(NamedTuple):
    missions: dict
    programs: dict
    moments: dict
    situations: dict
    conquest: dict
    showdowns: dict
    moment_groups: dict
    season_path: SeasonPath | None = None
    choice_packs: dict | None = None
    schema_version: int = 1
    affinity: dict | None = None
    mini_seasons: dict | None = None


# Ordinary Moment stats: batting R (0xae1005), HR (0xae12ab), OUTS (0xae14fd),
# pitching K (0xae10fd) and RUNS (0xae1723).
MOMENT_OBJECTIVES = {
    'walk_off': ('batting', 'WINS', 1),  # Historical r4-r8 wire definition.
    'walk_off_runs': ('batting', 'R', 2),
    'pitching_strikeouts': ('pitching', 'K', 2),
    'home_run': ('batting', 'HR', 1),
    # Schema 19 adds the same stats with other targets.
    'score_run': ('batting', 'R', 1),
    'strikeout': ('pitching', 'K', 1),
    'strikeout_side': ('pitching', 'K', 3),
}
# Starting half (top = the user pitches), allowed user leads and the most outs at the start.
MOMENT_OBJECTIVE_SITUATIONS = {
    'walk_off': (False, (-1,), 2), 'walk_off_runs': (False, (-1,), 2),
    'pitching_strikeouts': (True, (1,), 1), 'home_run': (False, (0,), 2),
    'score_run': (False, (0,), 2), 'strikeout': (True, (1, 2, 3), 2), 'strikeout_side': (True, (1, 2, 3), 0),
}
# DurationData types read by the client next to 'outs' (eboot strings at 0x2104c8e).
MOMENT_LENGTH_TYPES = ('plate_appearances', 'outs', 'innings', 'game')
# The goal text the recorded Moments screen shows (pre, plural, singular).
MOMENT_GOAL_TEXT = {
    ('batting', 'R'): ('Score ', ' Runs', ' Run'), ('batting', 'HR'): ('Hit ', ' Home Runs', ' Home Run'),
    ('pitching', 'K'): ('Strike Out ', ' Batters (K)', ' Batter (K)'),
    ('batting', 'OUTS'): ("Don't Make ", ' Outs', ' Out'), ('pitching', 'RUNS'): ('Do Not Give Up ', ' Runs', ' Run'),
}


def content_positive(value):
    return type(value) is int and 0 < value <= 0x7fffffff


def content_text(value):
    return (isinstance(value, str) and bool(value.strip())
            and not re.search(r'[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]', value))


def content_record(value, fields):
    return isinstance(value, dict) and value.keys() == fields


def load_title_content(directory):
    directory = Path(directory)

    def invalid(detail):
        return MissionContentInvalid(f'Cannot load Diamond Dynasty content from {directory}: {detail}.')

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate key {key!r}')
            result[key] = value
        return result

    def read_json(name):
        try:
            return json.loads((directory / name).read_text(encoding='utf-8'),
                              object_pairs_hook=unique_keys)
        except (OSError, ValueError, RecursionError) as error:
            raise invalid(f'{name} could not be read ({error})') from error

    manifest = read_json('manifest.json')
    if not isinstance(manifest, dict) or manifest.keys() != {'schema_version', 'title', 'revision', 'files'}:
        raise invalid('manifest.json must contain schema_version, title, revision and files')
    version = manifest['schema_version']
    if type(version) is not int or not 1 <= version <= CONTENT_MAX_SCHEMA:
        raise invalid(f'manifest.json schema_version must be an integer from 1 through {CONTENT_MAX_SCHEMA}')
    if manifest['title'] != TITLE_ID or manifest['revision'] != directory.name:
        raise invalid(f'manifest.json must identify title {TITLE_ID} and revision {directory.name}')
    expected_files = {'missions.json'} if version == 1 else {'missions.json', 'programs.json'}
    if version >= 4:
        expected_files.add('moments.json')
    if version >= 5:
        expected_files.add('conquest.json')
    if version >= 6:
        expected_files.add('showdowns.json')
    if version >= 11:
        expected_files.add('season_path.json')
    if version >= 12:
        expected_files.add('choice_packs.json')
    if version >= AFFINITY_CHAPTER_SCHEMA:
        expected_files.add('team_affinity.json')
    if version >= MINI_SEASON_SCHEMA:
        expected_files.add('mini_seasons.json')
    files = manifest['files']
    if (not isinstance(files, list) or len(files) != len(expected_files)
            or any(not isinstance(name, str) for name in files) or set(files) != expected_files):
        raise invalid(f'manifest.json files must list {", ".join(sorted(expected_files))} once')
    try:
        present = {path.name for path in directory.iterdir()} - {'manifest.json'}
    except OSError as error:
        raise invalid(f'the revision files could not be listed ({error})') from error
    if present != expected_files:
        differences = ', '.join(sorted(present ^ expected_files))
        raise invalid(f'manifest.json files do not match the revision directory ({differences})')

    missions = read_json('missions.json')
    if not isinstance(missions, list) or not missions:
        raise invalid('missions.json must contain a nonempty list of missions')
    common = {'id', 'name', 'description', 'evaluator', 'target', 'cadence'}
    if version >= 10:
        common.add('xp')
    mission_index = {}
    slots = set()
    for index, mission in enumerate(missions, 1):
        label = f'missions.json mission {index}'
        fields = common | {'slot_id', 'reward'}
        if version >= 2:
            placement = mission.get('shows_in') if isinstance(mission, dict) else None
            if (not isinstance(placement, list) or not placement
                    or any(surface not in ('daily', 'program') for surface in placement)
                    or len(set(placement)) != len(placement)):
                raise invalid(f'{label} shows_in must list daily, program, or both without duplicates')
            fields = common | {'shows_in'}
            if 'daily' in placement:
                fields |= {'slot_id', 'reward'}
        if version >= 3:
            fields |= {'modes'}
            if isinstance(mission, dict):
                fields |= mission.keys() & {'card_filter', 'min_margin'}
        if not content_record(mission, fields):
            raise invalid(f'{label} must contain {", ".join(sorted(fields))}')
        for field in ('id', 'target', 'slot_id') if 'slot_id' in fields else ('id', 'target'):
            if not content_positive(mission[field]):
                raise invalid(f'{label} {field} must be a positive integer within signed 32-bit range')
        if 'xp' in fields and not content_positive(mission['xp']):
            raise invalid(f'{label} xp must be a positive integer within signed 32-bit range')
        mission_id = mission['id']
        if mission_id in mission_index:
            raise invalid(f'{label} has duplicate id {mission_id}')
        if 'slot_id' in fields:
            slot_id = mission['slot_id']
            if slot_id in slots:
                raise invalid(f'{label} has duplicate slot_id {slot_id}')
            slots.add(slot_id)
        for field in ('name', 'description'):
            if not content_text(mission[field]):
                raise invalid(f'{label} {field} must be nonempty text valid in XML')
        evaluator = mission['evaluator']
        if not isinstance(evaluator, str) or (
                evaluator not in ('cpu_game_finished', 'cpu_game_won')
                and (version < 3 or evaluator not in STAT_MISSIONS)):
            raise invalid(f'{label} has an unsupported evaluator')
        if version >= 3:
            validate_mission_options(mission, label, invalid)
        if mission['cadence'] != 'permanent':
            raise invalid(f'{label} cadence must be permanent')
        if 'reward' in fields:
            reward = mission['reward']
            if not content_record(reward, {'kind', 'amount'}):
                raise invalid(f'{label} reward must contain kind and amount')
            if reward['kind'] != 'stubs':
                raise invalid(f'{label} has an unsupported reward kind')
            if not content_positive(reward['amount']):
                raise invalid(f'{label} reward.amount must be a positive integer within signed 32-bit range')
        mission_index[mission_id] = mission
    if len(slots) > DAILY_SLOT_LIMIT:
        raise invalid(f'missions.json daily board exceeds {DAILY_SLOT_LIMIT} slots')
    moments, situations, groups = (validate_moment_content(read_json('moments.json'), invalid, browser=version >= 7,
                                                           require_run_criteria=version >= 9)
                                   if version >= 4 else ({}, {}, {}))
    browser_moments = {mid for mid, moment in moments.items()
                       if moment['set_id'] in groups.get(moment['group_id'], {}).get('sets', {})}
    choices = (validate_choice_packs(read_json('choice_packs.json'), invalid, program_rewards=version >= 13)
               if version >= 12 else None)
    programs = (validate_authored_programs(read_json('programs.json'), mission_index, invalid,
                                           moments if version >= 4 else None, browser_moments=browser_moments,
                                           reward_packs=choices if version >= 13 else None,
                                           extra_moments=version >= MOMENT_SCREEN_SCHEMA)
                if version >= 2 else {})
    if moments.keys() & (mission_index.keys() | programs.keys()):
        raise invalid('moments.json moment ids cannot reuse a mission or program id')
    conquest = (validate_conquest_content(read_json('conquest.json'), programs, invalid, multi_club=version >= 8)
                if version >= 5 else {})
    showdowns = (validate_showdown_content(read_json('showdowns.json'), programs, moments, directory.name, invalid,
                                           multiple=version >= 8)
                 if version >= 6 else {})
    season = (validate_season_path(read_json('season_path.json'), invalid, disc_rewards=version >= 14,
                                   choice_packs=choices if version >= RETAIL_PATH_SCHEMA else None)
              if version >= 11 else None)
    affinity = (validate_affinity_chapter(read_json('team_affinity.json'), invalid, moments=moments,
                                          conquest=conquest, choice_packs=choices)
                if version >= AFFINITY_CHAPTER_SCHEMA else None)
    mini_seasons = (validate_mini_seasons(read_json('mini_seasons.json'), invalid, affinity)
                    if version >= MINI_SEASON_SCHEMA else None)
    if version >= MOMENT_SCREEN_SCHEMA:
        validate_moment_screen(groups, programs, affinity, invalid)
    return TitleContent(mission_index, programs, moments, situations, conquest, showdowns, groups, season, choices,
                        version, affinity, mini_seasons)


MINI_GOAL_PLAYOFF = ('playoffs', 'semifinal', 'champion')
MINI_GOAL_METRICS = ('wins', *MINI_GOAL_PLAYOFF, 'hits', 'total_bases', 'home_runs', 'rbi', 'runs', 'stolen_bases',
                     'strikeouts', 'innings', 'on_base', 'extra_base_hits', 'saves', 'pxp')
MINI_GOAL_REPEATS = ('season', 'once', 'each')  # once per season, once per account, every target reached


def validate_mini_seasons(raw, invalid, affinity):
    """mini_seasons.json (schema 17): the Mini Season Select tiles in screen order and each tile's goals."""
    if not content_record(raw, {'seasons'}) or not isinstance(raw['seasons'], list) or not raw['seasons']:
        raise invalid('mini_seasons.json must contain a nonempty seasons list')
    season_fields = {'id', 'name', 'texture', 'classic', 'roster_rule', 'squad_filter', 'xp', 'reward_packs', 'goals'}
    goal_fields = {'id', 'name', 'description', 'metric', 'target', 'repeat', 'reward'}
    rarities = ('Common', 'Bronze', 'Silver', 'Gold', 'Diamond')
    seasons = {}
    for number, season in enumerate(raw['seasons'], 1):
        label = f'mini_seasons.json season {number}'
        if not content_record(season, season_fields):
            raise invalid(f'{label} must contain {", ".join(sorted(season_fields))}')
        if not content_positive(season['id']) or season['id'] in seasons:
            raise invalid(f'{label} needs a new positive id')
        if (season['classic'] is not (number == 1) or (number == 1 and season['id'] != 1)
                or not content_text(season['name']) or not isinstance(season['roster_rule'], str)
                or not isinstance(season['texture'], str) or not re.fullmatch(r'[A-Z0-9_]+', season['texture'])):
            raise invalid(f'{label} name, texture, rule text or classic flag is invalid (Classic is tile 1, id 1)')
        squad_filter = season['squad_filter']
        if squad_filter is not None and (
                not isinstance(squad_filter, dict) or not squad_filter or not squad_filter.keys() <= {'series', 'pitcher_rarity'}
                or any(not isinstance(values, list) or not values or not all(content_text(v) for v in values)
                       for values in squad_filter.values())
                or not set(squad_filter.get('pitcher_rarity', ())) <= set(rarities)):
            raise invalid(f'{label} squad_filter is invalid')
        goals = season['goals']
        if not isinstance(goals, list) or not goals:
            raise invalid(f'{label} needs goals')
        xp_total, cards = 0, 0
        for index, goal in enumerate(goals, 1):
            where = f'{label} goal {index}'
            # Since r20 a goal can name the lowest difficulty it counts (read from the upload).
            optional = {'filter', 'unchecked', 'min_difficulty'}
            if (not isinstance(goal, dict) or not goal_fields <= goal.keys() <= goal_fields | optional
                    or goal['id'] != index or not content_text(goal['name']) or not content_text(goal['description'])):
                raise invalid(f'{where} must be numbered {index} with a name, description and the goal fields')
            if (goal['metric'] not in MINI_GOAL_METRICS or not content_positive(goal['target'])
                    or goal['repeat'] not in MINI_GOAL_REPEATS
                    or (goal['repeat'] == 'each' and goal['metric'] != 'wins')
                    or (goal['metric'] in MINI_GOAL_PLAYOFF and goal['target'] != 1)
                    or ('unchecked' in goal and not content_text(goal['unchecked']))
                    or goal.get('min_difficulty', 'Rookie') not in AFFINITY_DIFFICULTIES
                    or ('min_difficulty' in goal and goal['metric'] in MINI_GOAL_PLAYOFF)):
                raise invalid(f'{where} metric, target, repeat, unchecked text or difficulty is invalid')
            goal_filter = goal.get('filter')
            if goal_filter is not None and (
                    not isinstance(goal_filter, dict) or not goal_filter
                    or not goal_filter.keys() <= {'series', 'role', 'league', 'rarity', 'bosses'}
                    or goal_filter.get('series', 'Live') != 'Live'
                    or goal_filter.get('role', 'starter') not in ('starter', 'reliever')
                    or goal_filter.get('league', 'AL') not in ('AL', 'NL')
                    or not isinstance(goal_filter.get('rarity', ['Common']), list)
                    or not set(goal_filter.get('rarity', ['Common'])) <= set(rarities)
                    or goal_filter.get('bosses', 'any') not in ('hitter', 'pitcher', 'any')
                    or ('bosses' in goal_filter and affinity is None)
                    or goal['metric'] in ('wins', *MINI_GOAL_PLAYOFF)):
                raise invalid(f'{where} filter is invalid')
            reward = goal['reward']
            kinds = [kind for kind in ('pack', 'card', 'stand_in') if isinstance(reward, dict) and kind in reward]
            allowed = {'xp', 'stubs', 'recorded', 'pack', 'quantity', 'card', 'uuid', 'fallback', 'stand_in'}
            if (not isinstance(reward, dict) or not reward.keys() <= allowed or len(kinds) != 1
                    or not content_text(reward.get('recorded'))
                    or any(key in reward and not content_positive(reward[key]) for key in ('xp', 'stubs'))):
                raise invalid(f'{where} reward needs one pack, card or stand-in, its recorded name and valid XP/Stubs')
            kind = kinds[0]
            if kind == 'pack' and (reward['pack'] not in SHOP_PACKS or type(reward.get('quantity')) is not int
                                   or not 1 <= reward['quantity'] <= RETAIL_PATH_MAX_QUANTITY
                                   or reward.keys() & {'card', 'uuid', 'fallback'}):
                raise invalid(f'{where} pack reward needs a known pack and a quantity of 1 to {RETAIL_PATH_MAX_QUANTITY}')
            if kind == 'card' and (not content_positive(reward['card'])
                                   or reward.get('uuid') != disc_card_uuid(reward['card'])
                                   or not content_positive(reward.get('fallback')) or 'quantity' in reward):
                raise invalid(f'{where} card reward needs the item ID, its edition UUID and a Stubs fallback')
            if kind == 'stand_in' and (not content_text(reward['stand_in']) or 'stubs' not in reward
                                       or reward.keys() & {'quantity', 'uuid', 'fallback'}):
                raise invalid(f'{where} stand-in reward pays Stubs in place of the named item')
            xp_total += reward.get('xp', 0)
            cards += kind == 'card'
        if season['xp'] != xp_total or season['reward_packs'] != len(goals) - cards:
            raise invalid(f'{label} XP must equal the goal XP ({xp_total}) and reward packs the non-player goals '
                          f'({len(goals) - cards})')
        seasons[season['id']] = season
    return seasons


def validate_choice_packs(products, invalid, *, program_rewards=False):
    if not isinstance(products, list) or not products:
        raise invalid('choice_packs.json must contain a nonempty list of products')
    index = {}
    textures, sold_textures, divisions = {}, set(), set()
    for number, product in enumerate(products, 1):
        label = f'choice_packs.json product {number}'
        fields = {'id', 'name', 'description', 'cost', 'texture', 'source', 'rounds'}
        if program_rewards and isinstance(product, dict):
            fields |= product.keys() & {'partial_pool', 'affinity_division'}
        if not content_record(product, fields):
            raise invalid(f'{label} has invalid fields')
        product_id = product['id']
        if not content_positive(product_id) or product_id in SHOP_PACKS or product_id in index:
            raise invalid(f'{label} needs a unique positive product ID')
        if not all(content_text(product[key]) for key in ('name', 'description', 'texture')):
            raise invalid(f'{label} needs valid text')
        texture = product['texture']
        if type(product['cost']) is not int or not 0 <= product['cost'] <= 0x7fffffff:
            raise invalid(f'{label} needs a nonnegative Stubs price')
        if (not re.fullmatch(r'CPACK_[A-Z0-9_]+', texture) or product['source'] not in ('base', 'update')
                or texture in textures and (not program_rewards or textures[texture] != product['source']
                                            or product['cost'] > 0 and texture in sold_textures)):
            raise invalid(f'{label} needs a valid choice-pack texture and art source')
        if 'partial_pool' in product and (product['partial_pool'] is not True or product['cost']):
            raise invalid(f'{label} partial_pool requires a reward-only pack')
        if 'affinity_division' in product:
            division = product['affinity_division']
            if (type(division) is not int or not 0 <= division < len(AFFINITY_DIVISIONS)
                    or division in divisions or not product.get('partial_pool')):
                raise invalid(f'{label} needs a unique Team Affinity division on a reward-only pack')
            divisions.add(division)
        # Reward-only program rewind pools can be larger than the regular shop choices.
        max_options = 12
        if program_rewards:
            max_options = 52 if product['cost'] == 0 else 18
        rounds = product['rounds']
        if not isinstance(rounds, list) or not 1 <= len(rounds) <= 12:
            raise invalid(f'{label} needs 1 to 12 rounds')
        for round_number, row in enumerate(rounds, 1):
            if not content_record(row, {'picks', 'options'}):
                raise invalid(f'{label} round {round_number} must contain picks and options')
            picks, options = row['picks'], row['options']
            if (not isinstance(options, list) or not 1 <= len(options) <= max_options
                    or not all(content_positive(item_id) for item_id in options)
                    or len(options) != len(set(options))):
                raise invalid(f'{label} round {round_number} needs distinct positive card IDs')
            if not content_positive(picks) or picks > len(options):
                raise invalid(f'{label} round {round_number} cannot require more picks than options')
            if picks > 12:  # inventory.draft_pack_submit_picks accepts up to 12 submitted IDs.
                raise invalid(f'{label} round {round_number} exceeds 12 picks')
        if sum(row['picks'] for row in rounds) > 50:
            raise invalid(f'{label} exceeds 50 total picks')
        index[product_id] = product
        textures[texture] = product['source']
        if product['cost']:
            sold_textures.add(texture)
    return index


AFFINITY_TASK_GROUPS = ('moments', 'pxp', 'single_player', 'exchanges', 'conquest')
# The Team Affinity Moments group. A page with it went white on 2026-11-29: a unicode escape in a
# situation's JSON stalled the client's scanner; situations are now written unescaped.
# SHOW24_PROGRAM_MOMENTS=0 leaves the group out.
PROGRAM_MOMENT_ROWS = os.environ.get('SHOW24_PROGRAM_MOMENTS', '1') != '0'
AFFINITY_TASK_EVALUATORS = {'moments': ('moment',), 'pxp': ('pxp',), 'single_player': ('stat',),
                            'exchanges': ('exchange',), 'conquest': ('conquest',)}
# Card stat lines summed by a Team Affinity stat row. Innings pitched are counted in outs.
AFFINITY_STATS = {
    'hits': (('batting', 'hits'),),
    'home_runs': (('batting', 'home_runs'),),
    'rbi': (('batting', 'rbi'),),
    'extra_base_hits': (('batting', 'doubles'), ('batting', 'triples'), ('batting', 'home_runs')),
    'on_base': (('batting', 'hits'), ('batting', 'walks')),
    'total_bases': (('batting', 'total_bases'),),
    'pitching_strikeouts': (('pitching', 'pitching_strikeouts'),),
    'innings_pitched': (('pitching', 'pitching_outs'),),
}
AFFINITY_OUTS_PER_INNING = 3
AFFINITY_DIFFICULTIES = ('Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend')  # Conquest skill_level order


def validate_affinity_chapter(data, invalid, *, moments, conquest, choice_packs):
    """team_affinity.json (schema 16): one chapter, its reward track and six division task lists."""
    fields = {'season', 'chapter', 'claim_key', 'uniform_stand_in', 'track', 'divisions'}
    if not content_record(data, fields):
        raise invalid(f'team_affinity.json must contain {", ".join(sorted(fields))}')
    if not content_positive(data['season']) or not content_positive(data['chapter']):
        raise invalid('team_affinity.json season and chapter must be positive integers')
    if not isinstance(data['claim_key'], str) or not re.fullmatch(r'[a-z0-9]{1,16}', data['claim_key']):
        raise invalid('team_affinity.json claim_key must be 1 to 16 lowercase letters or digits')
    stand_in = data['uniform_stand_in']
    if not (content_record(stand_in, {'kind', 'amount'}) and stand_in['kind'] == 'stubs'
            and content_positive(stand_in['amount'])):
        raise invalid('team_affinity.json uniform_stand_in must pay a positive Stubs amount')
    track = data['track']
    if not isinstance(track, list) or not 1 <= len(track) <= RETAIL_PATH_MAX_STOPS:
        raise invalid(f'team_affinity.json track needs 1 to {RETAIL_PATH_MAX_STOPS} stops')
    previous = 0
    for number, stop in enumerate(track, 1):
        label = f'team_affinity.json stop {number}'
        if (not isinstance(stop, dict) or not {'threshold', 'reward'} <= stop.keys() <= {'threshold', 'reward', 'xp'}
                or not content_positive(stop['threshold']) or stop['threshold'] <= previous
                or 'xp' in stop and not content_positive(stop['xp'])):
            raise invalid(f'{label} needs a strictly increasing threshold and an optional positive xp')
        previous = stop['threshold']
        reward = stop['reward']
        kind = reward.get('kind') if isinstance(reward, dict) else None
        if kind in ('division_pack', 'player_choice', 'uniform_choice') and content_record(reward, {'kind'}):
            continue
        if kind == 'stubs' and content_record(reward, {'kind', 'amount'}) and content_positive(reward['amount']):
            continue
        if (kind == 'pack' and isinstance(reward, dict)
                and {'kind', 'product_id'} <= reward.keys() <= {'kind', 'product_id', 'quantity'}
                and reward['product_id'] in SHOP_PACKS
                and ('quantity' not in reward or type(reward['quantity']) is int
                     and 2 <= reward['quantity'] <= RETAIL_PATH_MAX_QUANTITY)):
            continue
        raise invalid(f'{label} has an unsupported reward')
    divisions = data['divisions']
    if not isinstance(divisions, list) or [row.get('division') if isinstance(row, dict) else None
                                           for row in divisions] != list(range(len(AFFINITY_DIVISIONS))):
        raise invalid('team_affinity.json must list the six divisions in order')
    index, rows, linked_moments = {}, {}, set()
    division_fields = {'division', 'name', 'short', 'division_pack', 'player_choice', 'uniforms', 'bosses', 'tasks'}
    for entry in divisions:
        division = entry['division']
        label = f'team_affinity.json division {division}'
        if not division_fields <= entry.keys() <= division_fields | {'stop_xp'}:
            raise invalid(f'{label} must contain {", ".join(sorted(division_fields))}')
        if entry['name'] != AFFINITY_DIVISIONS[division] or not content_text(entry['short']):
            raise invalid(f'{label} needs its division name and a short label')
        pack = SHOP_PACKS.get(entry['division_pack'])
        if pack is None or not pack.draws or not pack.draws[0].teams:
            raise invalid(f'{label} division_pack must be a club-limited player pack')
        choice = (choice_packs or {}).get(entry['player_choice'])
        bosses = entry['bosses']
        if (not isinstance(bosses, list) or len(bosses) != 5
                or any(not content_record(boss, {'recorded', 'item_id', 'role'}) or not content_text(boss['recorded'])
                       or not content_positive(boss['item_id']) or boss['role'] not in ('hitter', 'pitcher')
                       for boss in bosses)
                or len({boss['item_id'] for boss in bosses}) != 5):
            raise invalid(f'{label} needs five distinct bosses with a recorded name, item_id and role')
        if choice is None or choice_pack_options(choice) != {boss['item_id'] for boss in bosses}:
            raise invalid(f'{label} player_choice must offer exactly the five bosses')
        uniforms = entry['uniforms']
        if not isinstance(uniforms, list) or len(uniforms) != 5 or not all(content_text(name) for name in uniforms):
            raise invalid(f'{label} needs five uniform names')
        stop_xp = entry.get('stop_xp', {})
        if (not isinstance(stop_xp, dict)
                or any(not re.fullmatch(r'[1-9][0-9]?', key) or not 1 <= int(key) <= len(track)
                       or not content_positive(value) for key, value in stop_xp.items())):
            raise invalid(f'{label} stop_xp must map track stops to positive XP')
        tasks = entry['tasks']
        if not isinstance(tasks, list) or not tasks:
            raise invalid(f'{label} needs task rows')
        for task in tasks:
            validate_affinity_task(task, label, invalid, moments=moments, conquest=conquest)
            if task['id'] in rows:
                raise invalid(f'{label} task id {task["id"]} is not unique')
            if task['evaluator'] == 'moment':
                if task['moment_id'] in linked_moments:
                    raise invalid(f'{label} links Moment {task["moment_id"]} twice')
                linked_moments.add(task['moment_id'])
            rows[task['id']] = dict(task, division=division)
        index[division] = entry
    return dict(data, divisions=index, rows=rows)


def validate_affinity_task(task, label, invalid, *, moments, conquest):
    common = {'id', 'group', 'name', 'description', 'ta', 'repeatable', 'evaluator', 'target'}
    extra = {'moment': {'moment_id'}, 'conquest': {'map_id'}, 'exchange': {'clubs'}}
    if not isinstance(task, dict) or task.get('group') not in AFFINITY_TASK_GROUPS:
        raise invalid(f'{label} task needs a known group')
    evaluator = task.get('evaluator')
    if evaluator not in AFFINITY_TASK_EVALUATORS[task['group']]:
        raise invalid(f'{label} task {task.get("id")} has an unsupported evaluator for its group')
    if evaluator in extra:
        expected = common | extra[evaluator]
    else:
        scope = task.keys() & {'clubs', 'bosses'}
        if len(scope) != 1:
            raise invalid(f'{label} task {task.get("id")} needs clubs or bosses')
        expected = common | scope | ({'stat'} if evaluator == 'stat' else set())
        if evaluator == 'stat' and 'min_difficulty' in task:
            expected.add('min_difficulty')
    if task.keys() != expected:
        raise invalid(f'{label} task {task.get("id")} must contain {", ".join(sorted(expected))}')
    if not all(content_positive(task[key]) for key in ('id', 'ta', 'target')) or type(task['repeatable']) is not bool:
        raise invalid(f'{label} task {task["id"]} needs positive id, ta and target and a repeatable flag')
    if not content_text(task['name']) or not content_text(task['description']):
        raise invalid(f'{label} task {task["id"]} needs name and description text')
    if 'clubs' in task and (not isinstance(task['clubs'], list) or not task['clubs']
                            or any(type(club) is not int or not 0 <= club < len(MLB_TEAMS) for club in task['clubs'])
                            or len(set(task['clubs'])) != len(task['clubs'])):
        raise invalid(f'{label} task {task["id"]} clubs must be distinct MLB club indexes')
    if 'bosses' in task and task['bosses'] not in ('all', 'hitters', 'pitchers'):
        raise invalid(f'{label} task {task["id"]} bosses must be all, hitters or pitchers')
    if evaluator == 'stat' and (task['stat'] not in AFFINITY_STATS
                                or task.get('min_difficulty', 'Rookie') not in AFFINITY_DIFFICULTIES):
        raise invalid(f'{label} task {task["id"]} has an unknown stat or difficulty')
    once = evaluator in ('moment', 'conquest', 'exchange')
    if once and (task['repeatable'] or evaluator != 'exchange' and task['target'] != 1):
        raise invalid(f'{label} task {task["id"]} is a one-time, one-unit row')
    if 'min_difficulty' in task and task['repeatable']:
        raise invalid(f'{label} task {task["id"]} difficulty rows are one-time rows')
    if evaluator == 'moment' and task['moment_id'] not in moments:
        raise invalid(f'{label} task {task["id"]} references an unknown Moment')
    if evaluator == 'conquest' and task['map_id'] not in conquest:
        raise invalid(f'{label} task {task["id"]} references an unknown Conquest map')


def validate_season_path(data, invalid, *, disc_rewards=False, choice_packs=None):
    """choice_packs (schema 15) selects the retail layout: authored stop thresholds, loop step,
    choice-pack stops and pack quantities."""
    retail = choice_packs is not None
    fields = {'reward_revision', 'bonus_step', 'tiers', 'bonus'}
    if disc_rewards:
        fields.add('duration_days')
    if not content_record(data, fields):
        raise invalid(f'season_path.json must contain {", ".join(sorted(fields))}')
    days = data.get('duration_days', 0)
    if disc_rewards and (type(days) is not int or not 1 <= days <= 366):
        raise invalid('season_path.json duration_days must be an integer from 1 through 366')
    revision, tiers, bonus, step = data['reward_revision'], data['tiers'], data['bonus'], data['bonus_step']
    if not isinstance(revision, str) or not re.fullmatch(r'r[1-9][0-9]*', revision):
        raise invalid('season_path.json reward_revision must identify a reward revision')
    if retail:
        if not content_positive(step):
            raise invalid('season_path.json bonus_step must be a positive integer within signed 32-bit range')
        if not isinstance(tiers, list) or not 1 <= len(tiers) <= RETAIL_PATH_MAX_STOPS:
            raise invalid(f'season_path.json tiers must contain 1 to {RETAIL_PATH_MAX_STOPS} rows')
        if not isinstance(bonus, list) or not 1 <= len(bonus) <= 6:
            raise invalid('season_path.json bonus must contain one to six rewards')
    else:
        if type(step) is not int or step != BONUS_STEP:
            raise invalid(f'season_path.json bonus_step must be {BONUS_STEP}')
        if not isinstance(tiers, list) or len(tiers) != PATH_LEVELS:
            raise invalid(f'season_path.json tiers must contain {PATH_LEVELS} rows')
        if not isinstance(bonus, list) or len(bonus) != 6:
            raise invalid('season_path.json bonus must contain six rewards')

    def valid_stubs(reward):
        return (content_record(reward, {'kind', 'amount'}) and reward['kind'] == 'stubs'
                and content_positive(reward['amount']))

    card_ids = set()

    def validate_reward(reward, label, *, allow_card):
        kind = reward.get('kind') if isinstance(reward, dict) else None
        if valid_stubs(reward):
            return
        if not isinstance(reward, dict) or not valid_stubs(reward.get('fallback')):
            raise invalid(f'season_path.json {label} must have positive Stubs or a valid item with a Stubs fallback')
        pack_fields = {'kind', 'product_id', 'fallback'}
        if retail and isinstance(reward, dict) and 'quantity' in reward:
            pack_fields.add('quantity')
        if kind == 'pack' and content_record(reward, pack_fields):
            quantity = reward.get('quantity', 2)
            if type(quantity) is not int or not 2 <= quantity <= RETAIL_PATH_MAX_QUANTITY:
                raise invalid(f'season_path.json {label} quantity must be 2 to {RETAIL_PATH_MAX_QUANTITY}')
            product = reward['product_id']
            if content_positive(product) and (product in SHOP_PACKS
                                              or allow_card and retail and product in choice_packs):
                return
            raise invalid(f'season_path.json {label} references an unknown pack product')
        if allow_card and kind == 'card' and content_record(reward, {'kind', 'item_id', 'uuid', 'fallback'}):
            item_id = reward['item_id']
            if not content_positive(item_id):
                raise invalid(f'season_path.json {label} must identify a card by its item ID and edition UUID')
            uuid = (disc_card_uuid(item_id) if disc_rewards else
                    hashlib.md5(str(item_id).encode('ascii'), usedforsecurity=False).hexdigest())
            if uuid is None or reward['uuid'] != uuid:
                raise invalid(f'season_path.json {label} must identify a card by its item ID and edition UUID')
            if item_id in card_ids:
                raise invalid(f'season_path.json {label} repeats a card edition')
            card_ids.add(item_id)
            return
        raise invalid(f'season_path.json {label} has an unsupported reward')

    previous = 0
    for level, tier in enumerate(tiers, 1):
        required = (level - 1) * PATH_STEP
        if (not content_record(tier, {'level', 'threshold', 'reward'})
                or type(tier['level']) is not int or tier['level'] != level):
            raise invalid(f'season_path.json tier {level} must be numbered {level}' if retail else
                          f'season_path.json tier {level} must require {required} tickets')
        threshold = tier['threshold']
        if retail:
            if not content_positive(threshold) or threshold <= previous:
                raise invalid(f'season_path.json tier {level} threshold must be positive and above tier {level - 1}')
            previous = threshold
        elif type(threshold) is not int or threshold != required:
            raise invalid(f'season_path.json tier {level} must require {required} tickets')
        validate_reward(tier['reward'], f'tier {level}', allow_card=True)
    for index, reward in enumerate(bonus, 1):
        validate_reward(reward, f'bonus {index}', allow_card=False)
    return SeasonPath(revision, tuple(tiers), tuple(bonus), days, step)


def validate_mission_options(mission, label, invalid):
    modes = mission['modes']
    if (not isinstance(modes, list) or not modes
            or any(type(mode) is not int or mode not in MISSION_MODES for mode in modes)
            or len(set(modes)) != len(modes)):
        raise invalid(f'{label} modes must contain distinct supported modes (3, 6, 8)')
    evaluator = mission['evaluator']
    if evaluator == 'win_margin':
        if not content_positive(mission.get('min_margin')):
            raise invalid(f'{label} win_margin needs a positive min_margin')
    elif 'min_margin' in mission:
        raise invalid(f'{label} min_margin is only valid for win_margin')
    if 'card_filter' in mission:
        filters = mission['card_filter']
        if (len(STAT_MISSIONS.get(evaluator, ())) <= 1 or not isinstance(filters, dict)
                or not filters or filters.keys() - {'series', 'club'}):
            raise invalid(f'{label} card_filter needs a card statistic and series, club, or both')
        if 'series' in filters and filters['series'] not in CARD_MISSION_SERIES:
            raise invalid(f'{label} card_filter has an unknown series')
        if 'club' in filters and filters['club'] not in tuple(team[0] for team in MLB_TEAMS):
            raise invalid(f'{label} card_filter has an unknown club')


def validate_moment_content(content, invalid, *, browser=False, require_run_criteria=False):
    keys = {'moments', 'situations', 'groups'} if browser else {'moments', 'situations'}
    if (not content_record(content, keys)
            or any(not isinstance(rows, list) or not rows for rows in content.values())):
        raise invalid(f'moments.json needs nonempty {", ".join(sorted(keys))} lists')
    situations = {}
    bounds = {'inning': (9, 9), 'user_runs': (0, 98), 'cpu_runs': (1, 99),
              'outs': (0, 2), 'balls': (0, 3), 'strikes': (0, 2)}
    for row in content['situations']:
        fields = {'id', 'base_runners', *bounds}
        if browser and isinstance(row, dict) and 'inning_is_top' in row:
            fields.add('inning_is_top')
        if (not content_record(row, fields)
                or not content_positive(row['id']) or row['id'] in situations):
            raise invalid('moments.json situations need unique positive ids and all situation fields')
        if type(row.get('inning_is_top', False)) is not bool:
            raise invalid('moments.json inning_is_top must be a boolean')
        for field, (low, high) in bounds.items():
            if browser and field in ('user_runs', 'cpu_runs'):
                low, high = 0, 99
            value = row[field]
            if type(value) is not int or not low <= value <= high:
                raise invalid(f'moments.json situation {row["id"]} {field} must be between {low} and {high}')
        bases = row['base_runners']
        if (not isinstance(bases, list) or len(bases) != 3
                or any(type(slot) is not int or slot not in (-1, *range(1, 9)) for slot in bases)
                or len({slot for slot in bases if slot != -1}) != sum(slot != -1 for slot in bases)):
            raise invalid('moments.json needs three base runners with distinct batting slots or -1')
        situations[row['id']] = row

    moments, team_ids = {}, set()
    fields = {'id', 'group_id', 'set_id', 'team_id', 'name', 'description', 'texture_name',
              'user_club', 'opponent_club', 'situation_id', 'stubs', 'difficulty'}
    reserved = {row.identifier for row in (*SHOWDOWN_LEGACY_MOMENTS, *showdown_blue_order(0))}
    for row in content['moments']:
        expected = (fields | ({'objective', 'length'} & row.keys()) if browser and isinstance(row, dict)
                    else fields)
        if not content_record(row, expected):
            raise invalid(f'moments.json each moment must contain {", ".join(sorted(fields))}')
        for field in ('id', 'group_id', 'set_id', 'team_id', 'situation_id', 'stubs'):
            if not content_positive(row[field]):
                raise invalid(f'moments.json moment {field} must be a positive integer')
        if row['id'] in moments or row['id'] in reserved:
            raise invalid('moments.json moment ids must be unique and cannot reuse a Showdown id')
        if row['situation_id'] not in situations:
            raise invalid('moments.json moment references an unknown situation')
        situation = situations[row['situation_id']]
        objective = row.get('objective', 'walk_off')
        if not isinstance(objective, str) or objective not in MOMENT_OBJECTIVES:
            raise invalid('moments.json moment objective is unsupported')
        if require_run_criteria and objective == 'walk_off':
            raise invalid('moments.json needs walk_off_runs for a walk-off objective')
        top = situation.get('inning_is_top', False)
        lead = situation['user_runs'] - situation['cpu_runs']
        half, leads, most_outs = MOMENT_OBJECTIVE_SITUATIONS[objective]
        if top != half or lead not in leads or situation['outs'] > most_outs:
            raise invalid(f'moments.json situation does not match the {objective} objective')
        if 'length' in row:
            validate_moment_length(row, situation, invalid)
        if not 10002 <= row['team_id'] <= 65535 or row['team_id'] in team_ids:
            raise invalid('moments.json moment needs a unique custom team id between 10002 and 65535')
        if (any(type(row[club]) is not int or not 0 <= row[club] < len(MLB_TEAMS)
                for club in ('user_club', 'opponent_club')) or row['user_club'] == row['opponent_club']):
            raise invalid('moments.json moment needs distinct MLB user and opponent clubs')
        if not all(content_text(row[field]) for field in ('name', 'description')):
            raise invalid('moments.json moment name and description need nonempty XML text')
        if not isinstance(row['texture_name'], str) or not re.fullmatch(r'[A-Z0-9_]*', row['texture_name']):
            raise invalid('moments.json moment texture_name must be a bare texture key or empty text')
        if row['difficulty'] not in SHOWDOWN_DIFFICULTIES:
            raise invalid('moments.json moment difficulty is unsupported')
        moments[row['id']] = row
        team_ids.add(row['team_id'])
    if set(situations) != {moment['situation_id'] for moment in moments.values()}:
        raise invalid('moments.json contains a situation unreferenced by a Moment')
    groups = validate_moment_groups(content['groups'], moments, invalid) if browser else {}
    return moments, situations, groups


def program_linked_moments(program):
    """The Moments a program's task rows use, in stage order."""
    return tuple(mid for stage in program['stages'] if 'moment_goal' in stage
                 for mid in (stage['moment_goal']['moment_id'], *stage['moment_goal'].get('extra_moment_ids', ())))


def affinity_division_moments(affinity, program_id):
    division = program_id - AFFINITY_PROGRAM_BASE
    if not affinity or not 0 <= division < len(affinity['divisions']):
        return None
    return tuple(row['moment_id'] for row in affinity['divisions'][division]['tasks'] if row['evaluator'] == 'moment')


def validate_moment_screen(groups, programs, affinity, invalid):
    # Every browser set is one program and lists exactly the Moments its task rows use,
    # so a Moment won from the screen counts toward that program.
    for group in groups.values():
        for row in group['sets'].values():
            program_id = row.get('program_id')
            if program_id is None:
                raise invalid('moments.json browser sets need a program_id')
            linked = (program_linked_moments(programs[program_id]) if program_id in programs
                      else affinity_division_moments(affinity, program_id))
            if linked is None:
                raise invalid(f'moments.json browser set {row["id"]} names an unknown program')
            if sorted(linked) != sorted(row['moment_ids']):
                raise invalid(f'moments.json browser set {row["id"]} must list the Moments of program {program_id}')


def moment_length(moment, situation):
    """DurationData type and value, and the outs a batting Moment may make."""
    left = 3 - situation['outs']
    length = moment.get('length')
    if length is None:
        return 'outs', left, left
    kind, value = length['type'], length['value']
    return kind, value, {'plate_appearances': min(value, left), 'outs': value}.get(kind, left)


def validate_moment_length(row, situation, invalid):
    length = row['length']
    left = 3 - situation['outs']
    if not content_record(length, {'type', 'value'}) or length['type'] not in MOMENT_LENGTH_TYPES:
        raise invalid(f'moments.json Moment {row["id"]} length needs a type of {", ".join(MOMENT_LENGTH_TYPES)}')
    kind, value = length['type'], length['value']
    limit = {'plate_appearances': 4, 'outs': left, 'innings': 1, 'game': 1}[kind]
    if type(value) is not int or not 1 <= value <= limit or kind == 'innings' and situation['outs']:
        raise invalid(f'moments.json Moment {row["id"]} length does not fit its situation')
    mode, _, target = MOMENT_OBJECTIVES[row.get('objective', 'walk_off')]
    outs = {'plate_appearances': value, 'outs': value}.get(kind, left)
    if mode == 'pitching' and target > outs:
        raise invalid(f'moments.json Moment {row["id"]} length is too short for its strikeouts')


def validate_moment_groups(groups, moments, invalid):
    fields = {'id', 'name', 'description', 'texture_name'}
    index, set_ids = {}, set()

    def valid(row, extra):
        return (content_record(row, fields | extra) and content_positive(row['id'])
                and all(content_text(row[field]) for field in ('name', 'description'))
                and isinstance(row['texture_name'], str) and re.fullmatch(r'[A-Z0-9_]*', row['texture_name']))

    for group in groups:
        if (not valid(group, {'sets'}) or group['id'] in index
                or not isinstance(group['sets'], list) or not group['sets']):
            raise invalid('moments.json browser groups need unique ids, text, texture keys and nonempty sets')
        sets = {}
        for row in group['sets']:
            extra = {'program_id'} & row.keys() if isinstance(row, dict) else set()
            if not valid(row, extra) or row['id'] in set_ids or extra and not content_positive(row['program_id']):
                raise invalid('moments.json browser sets need unique ids, text and texture keys')
            ids = tuple(mid for mid, moment in moments.items()
                        if (moment['group_id'], moment['set_id']) == (group['id'], row['id']))
            if not ids:
                raise invalid('moments.json browser sets need at least one Moment')
            sets[row['id']] = dict(row, moment_ids=ids)
            set_ids.add(row['id'])
        index[group['id']] = dict(group, sets=sets)
    for moment in moments.values():
        group, set_id = moment['group_id'], moment['set_id']
        if (group in index or set_id in set_ids) and set_id not in index.get(group, {}).get('sets', {}):
            raise invalid('moments.json Moment references a mismatched browser group and set')
    return index


def validate_authored_programs(programs, missions, invalid, moments=None, *, browser_moments=(), reward_packs=None,
                               extra_moments=False):
    if not isinstance(programs, list) or not programs:
        raise invalid('programs.json must contain a nonempty list of programs')
    index = {}
    referenced = set()
    linked_moments = set()
    fields = {'id', 'list_groups', 'name', 'subtitle', 'texture_name', 'texture_name_bkg',
              'repeat', 'total_points', 'stages', 'tiers'}
    for position, program in enumerate(programs, 1):
        label = f'programs.json program {position}'
        if not content_record(program, fields):
            raise invalid(f'{label} must contain {", ".join(sorted(fields))}')
        program_id = program['id']
        if (not content_positive(program_id) or program_id == PROGRAM_ID or program_id in index
                or affinity_index(program_id, AFFINITY_LEGACY_PROGRAM_BASE, len(MLB_TEAMS)) is not None
                or affinity_index(program_id, AFFINITY_PROGRAM_BASE, len(AFFINITY_DIVISIONS)) is not None):
            raise invalid(f'{label} has an invalid, reserved or duplicate program id')
        groups = program['list_groups']
        if (not isinstance(groups, list) or not groups
                or any(not content_positive(group) or group in (10000, 10002)
                       or affinity_index(group, AFFINITY_CLUB_GROUP_BASE, len(MLB_TEAMS)) is not None
                       for group in groups) or len(set(groups)) != len(groups)):
            raise invalid(f'{label} list_groups must contain distinct, non-reserved group IDs')
        for field in ('name', 'subtitle'):
            if not content_text(program[field]):
                raise invalid(f'{label} {field} must be nonempty text valid in XML')
        for field in ('texture_name', 'texture_name_bkg'):
            value = program[field]
            if not isinstance(value, str) or not re.fullmatch(r'[A-Z0-9_]*', value):
                raise invalid(f'{label} {field} must be a bare texture key or empty text')
        total = program['total_points']
        if not content_positive(total):
            raise invalid(f'{label} total_points must be a positive integer')
        if program['repeat'] != 'next_game':
            raise invalid(f'{label} repeat must be next_game')
        stages = program['stages']
        if not isinstance(stages, list) or not 1 <= len(stages) <= 255:
            raise invalid(f'{label} must contain 1 to 255 stages')
        stage_ids, goal_ids = set(), set()
        points = 0
        for stage in stages:
            stage_fields = {'id', 'name', 'goals'}
            if moments is not None and isinstance(stage, dict) and 'moment_goal' in stage:
                stage_fields.add('moment_goal')
            if (not content_record(stage, stage_fields) or not content_positive(stage['id'])
                    or stage['id'] in stage_ids or not content_text(stage['name'])
                    or not isinstance(stage['goals'], list) or not stage['goals']):
                raise invalid(f'{label} stages need unique ids, names and a nonempty goal list')
            stage_ids.add(stage['id'])
            for goal in stage['goals']:
                if not content_record(goal, {'mission_id', 'points'}):
                    raise invalid(f'{label} each goal must contain mission_id and points')
                mid = goal['mission_id']
                if not content_positive(mid) or mid not in missions:
                    raise invalid(f'{label} goal references an unknown mission')
                if 'program' not in missions[mid]['shows_in'] or mid in goal_ids:
                    raise invalid(f'{label} goal mission {mid} needs program placement and a unique reference')
                if not content_positive(goal['points']):
                    raise invalid(f'{label} goal points must be a positive integer')
                goal_ids.add(mid)
                points += goal['points']
            if 'moment_goal' in stage_fields:
                link = stage['moment_goal']
                link_fields = {'group_id', 'moment_id', 'credit_mission_id'}
                if extra_moments and isinstance(link, dict) and 'extra_moment_ids' in link:
                    link_fields.add('extra_moment_ids')
                if (not content_record(link, link_fields)
                        or any(not content_positive(link[field]) for field in link_fields - {'extra_moment_ids'})):
                    raise invalid(f'{label} moment_goal needs positive group, moment and credit mission ids')
                extras = link.get('extra_moment_ids', [])
                if 'extra_moment_ids' in link and (not isinstance(extras, list) or not extras):
                    raise invalid(f'{label} extra_moment_ids must be a nonempty list')
                for mid in (link['moment_id'], *extras):
                    if not content_positive(mid) or mid not in moments or mid in linked_moments:
                        raise invalid(f'{label} moment_goal references an unknown or already linked Moment')
                    linked_moments.add(mid)
                mid = link['moment_id']
                credit = link['credit_mission_id']
                if (not any(goal['mission_id'] == credit for goal in stage['goals'])
                        or missions[credit]['target'] != 1
                        or missions[credit]['shows_in'] != ['program']):
                    raise invalid(f'{label} moment_goal needs a one-unit program goal in its stage')
                if link['group_id'] in stage_ids:
                    raise invalid(f'{label} moment_goal group id conflicts with a stage')
                stage_ids.add(link['group_id'])
        if total != points:
            raise invalid(f'{label} total_points must equal the sum of goal points')
        referenced.update(goal_ids)
        tiers = program['tiers']
        if not isinstance(tiers, list) or not tiers:
            raise invalid(f'{label} must contain at least one reward tier')
        previous = 0
        for tier in tiers:
            if (not content_record(tier, {'threshold', 'reward'}) or not content_positive(tier['threshold'])
                    or not previous < tier['threshold'] <= total):
                raise invalid(f'{label} tier thresholds must be positive and strictly increasing up to total_points')
            previous = tier['threshold']
            reward = tier['reward']
            kind = reward.get('kind') if isinstance(reward, dict) else None
            if kind == 'stubs' and content_record(reward, {'kind', 'amount'}) and content_positive(reward['amount']):
                continue
            pack_fields = {'kind', 'product_id'}
            if kind == 'pack' and reward_packs is not None and 'replaces' in reward:
                pack_fields.add('replaces')
            if kind == 'pack' and content_record(reward, pack_fields):
                product = reward['product_id']
                known_packs = SHOP_PACKS.keys() | (reward_packs or {}).keys()
                if not content_positive(product) or product not in known_packs:
                    raise invalid(f'{label} tier references an unknown pack product')
                if 'replaces' in reward and (not content_positive(reward['replaces'])
                                             or reward['replaces'] not in known_packs
                                             or reward['replaces'] == product):
                    raise invalid(f'{label} replaces must reference a different known pack')
                continue
            raise invalid(f'{label} tier must award positive Stubs or an owned pack product')
        if previous != total:
            raise invalid(f'{label} last tier threshold must equal total_points')
        index[program_id] = program
    if any('program' in mission['shows_in'] and mid not in referenced for mid, mission in missions.items()):
        raise invalid('missions.json has a mission with program placement and no program goal reference')
    if moments is not None and linked_moments.union(browser_moments) != moments.keys():
        raise invalid('moments.json has an unlinked program Moment')
    return index


def load_mission_content(directory):
    return tuple(load_title_content(directory).missions.values())


@lru_cache(maxsize=1)
def active_title_content():
    return load_title_content(MISSION_CONTENT_DIR)


def active_missions():
    return tuple(mission for mission in active_title_content().missions.values()
                 if 'daily' in mission.get('shows_in', ('daily',)))


def mission_count(counters, key):
    value = counters.get(key, 0) if isinstance(counters, dict) else 0
    return max(0, value) if type(value) is int else 0


def mission_unit(mission):
    return STAT_MISSIONS.get(mission['evaluator'], ('Games',))[0]


def mission_rows(profile):
    progress = profile.get('mission_progress')
    paid_cycles = profile.get('mission_paid_cycles')
    for mission in active_missions():  # Preserve the shared stage/slot row order.
        key = str(mission['id'])
        target = mission['target']
        remaining = mission_count(progress, key) - mission_count(paid_cycles, key) * target
        current = min(target, max(0, remaining))
        xp = mission.get('xp', 0)
        reward = f'{mission["reward"]["amount"]} Stubs'
        if xp:
            reward += f' and {xp} XP'
        description = f'{mission["description"]} Reward: {reward}.'
        yield mission, dict(id=mission['id'], name=mission['name'], description=description,
                            type_tab=0, is_complete=int(current == target),
                            progress_current=current, progress_max=target, stat=mission_unit(mission))


def program_daily_goals(stage, profile):
    rows = list(mission_rows(profile))
    group = mini_node(stage, 'goals', id=DAILY_GOAL_GROUP_ID, name='Daily Missions',
                      description='Finish games against the CPU in Diamond Dynasty.',
                      type=0, is_group=1, is_complete=int(all(fields['is_complete'] for _, fields in rows)),
                      type_tab=0, tickets=0, mode_name='')
    for _, fields in rows:
        goal = mini_node(group, 'goal', type=0, tickets=0, mission_criteria_id=0,
                         preview_count=0, mode_name='', **fields)
        ET.SubElement(goal, 'items')


def mission_slots(params):
    profile = load_state(migrate_team=False).get('profile', {})
    response = ET.Element('response')
    missions = ET.SubElement(response, 'missions')
    for mission, fields in mission_rows(profile):
        # The type-0 script binds current_progress/max_progress at 0x35fc94/0x35fcc4.
        row = mini_node(missions, 'mission', mission_slot_id=mission['slot_id'],
                        current_progress=fields['progress_current'], max_progress=fields['progress_max'],
                        timed_tab=0, timed_remaining=0, submode=0, **{MISSION_REROLL_FLAG: 0}, **fields)
        # The type-0 detail reads the amount (0x35fa94) with a fixed XP display
        # argument (0x3539a0). The description also advertises the Stubs.
        extras = ET.SubElement(ET.SubElement(row, 'reward'), 'extras')
        mini_node(extras, 'extra', amount=mission.get('xp', 0))
    return mini_xml(response)


def authored_program_state(profile, program):
    return profile.get('authored_programs', {}).get(str(program['id']), {})


def authored_program_status(program, saved, missions):
    """Return points and the first unfinished stage (or the stage count when complete)."""
    units = saved.get('units')
    current_stage = len(program['stages'])
    points = 0
    for index, stage in enumerate(program['stages']):
        for goal in stage['goals']:
            mid = goal['mission_id']
            if mission_count(units, str(mid)) >= missions[mid]['target']:
                points += goal['points']
            else:
                current_stage = min(current_stage, index)
    return points, current_stage


def authored_program_tiers(program):
    for level, tier in enumerate(program['tiers'], 1):
        reward = tier['reward']
        yield PathTier(level, tier['threshold'], reward.get('amount', 0), reward.get('product_id', 0))


def authored_texture(key):
    if key and any(Path(folder, 'CROSS', 'LIVE', key + '.WEBP').is_file()
                   for folder in (LAYOUT.update, LAYOUT.base) if folder):
        return key
    return ''


def authored_program_fields(program, saved, missions):
    points, current = authored_program_status(program, saved, missions)
    tiers = tuple(authored_program_tiers(program))
    reached = sum(tier.threshold <= points for tier in tiers)
    next_level = min(len(tiers), reached + 1)
    total = program['total_points']
    fields = program_fields({})
    fields.update(id=program['id'], name=program['name'], name_short=program['name'],
                  subtitle=program['subtitle'], description=program['subtitle'],
                  program_group_id=client_program_group(program['list_groups'][0]),
                  texture_name=authored_texture(program['texture_name']),
                  texture_name_bkg=authored_texture(program['texture_name_bkg']),
                  tickets_earned=points, total_program_tickets=total, max_program_tickets=total,
                  max_tickets=total, percent_complete=points * 100 // total, is_complete=int(points == total),
                  current_stage=min(current, len(program['stages']) - 1),
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=tiers[next_level - 1].threshold - points,
                  xp_earned=points, xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached,
                  # The native loop check reads this threshold (0xf0e842).
                  # FRONTEND 0x3617bd still uses a literal /25,000 caption.
                  has_unlimited_reward='False', just_completed_program='False', max_bonus_tickets=total)
    return fields


def authored_goal_xp(mission):
    # A mission on both boards earns its XP through daily cycle settlement.
    return 0 if 'daily' in mission.get('shows_in', ()) else mission.get('xp', 0)


def authored_program_goals(parent, program, saved, missions, current_stage, *, include_moments=False):
    stages = ET.SubElement(parent, 'stages')
    units = saved.get('units')
    cpu_mode = 'Play vs. CPU'
    mini_mode = 'Play vs. CPU or Mini Seasons'
    for index, definition in enumerate(program['stages']):
        mini_goals = {goal['mission_id'] for goal in definition['goals']
                      if 6 in missions[goal['mission_id']].get('modes', ())}
        mode = mini_mode if mini_goals else cpu_mode
        where = 'the modes listed on each goal' if 0 < len(mini_goals) < len(definition['goals']) else mode
        stage = mini_node(stages, 'stage', stage=index, is_unlocked=int(index <= current_stage))
        goals = mini_node(stage, 'goals', id=definition['id'], name=definition['name'],
                          description=f'Complete {definition["name"]} goals in {where}.',
                          type=2, is_group=1, is_complete=1, type_tab=0, tickets=0, mode_name=mode)
        # Type 2 uses these goal rows directly, as Team Affinity does. Type 0
        # would index the global daily DATA_M slots and show the wrong goals.
        for goal in definition['goals']:
            mission = missions[goal['mission_id']]
            target = mission['target']
            current = min(target, mission_count(units, str(mission['id'])))
            complete = int(current == target)
            description = mission['description']
            xp = authored_goal_xp(mission)
            if xp:
                description += f' Reward: {xp} XP.'
            row = mini_node(goals, 'goal', id=mission['id'], type=2, type_tab=0,
                            mode_name=mini_mode if mission['id'] in mini_goals else cpu_mode,
                            name=mission['name'], description=description,
                            is_complete=complete, tickets=goal['points'], progress_current=current,
                            progress_max=target, mission_criteria_id=0, preview_count=0,
                            stat=mission_unit(mission))
            ET.SubElement(row, 'items')
            if not complete:
                goals.set('is_complete', '0')
        if include_moments and 'moment_goal' in definition:
            link = definition['moment_goal']
            linked = [active_title_content().moments[mid]
                      for mid in (link['moment_id'], *link.get('extra_moment_ids', ()))]
            credit = next(goal for goal in definition['goals'] if goal['mission_id'] == link['credit_mission_id'])
            wins = [int(moment['id'] in saved.get('moment_wins', ())) for moment in linked]
            desc = f'Earn the same {credit["points"]} program points through either {definition["name"]} task.'
            group = mini_node(stage, 'goals', id=link['group_id'], name='Moments', description=desc,
                              type=1, is_group=1, is_complete=max(wins), type_tab=0, tickets=0, mode_name='Moments')
            for moment, won in zip(linked, wins):
                row = mini_node(group, 'goal', id=moment['id'], type=1, type_tab=0, mode_name='Moments',
                                name=moment['name'], description=moment['description'], is_complete=won,
                                tickets=credit['points'], progress_current=won, progress_max=1,
                                mission_criteria_id=0, preview_count=0, stat='Games')
                ET.SubElement(row, 'items')


def authored_program_view(program):
    state = load_state(migrate_team=False)
    profile = state.get('profile', {})
    saved = authored_program_state(profile, program)
    missions = active_title_content().missions
    PROGRAM_MOMENT_CONTEXT.set(program_linked_moments(program) or None)
    fields = authored_program_fields(program, saved, missions)
    if grant_authored_tiers(state, program, saved, fields['tickets_earned'], upgrades_only=True):
        save_state(state)
    response = ET.Element('response')
    row = mini_node(response, 'program', **fields)
    authored_program_goals(row, program, saved, missions, fields['current_stage'], include_moments=True)
    rewards = ET.SubElement(row, 'rewards')
    claimed = set(saved.get('claimed_tiers', ()))
    for tier in authored_program_tiers(program):
        program_tier_row(rewards, tier, fields['tickets_earned'], tier.level in claimed)
    unlimited = ET.SubElement(row, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def authored_program_list(programs):
    profile = load_state(migrate_team=False).get('profile', {})
    missions = active_title_content().missions
    response = ET.Element('response')
    first = programs[0]
    mini_node(response, 'active_program', id=first['id'], name_short=first['name'],
              texture_name=authored_texture(first['texture_name']))
    rows = mini_node(response, 'programs', display_mode=0)
    for program in programs:
        fields = authored_program_fields(program, authored_program_state(profile, program), missions)
        row = mini_node(rows, 'program', **fields, featured_label_rtay_8i_='Tier Rewards')
        featured = ET.SubElement(row, 'featured_items')
        tiers = tuple(authored_program_tiers(program))
        previews = [tier for tier in tiers if tier.pack_id] or list(tiers)
        while len(previews) < 2:
            previews.append(previews[0])
        for tier in previews[:2]:
            program_item(featured, tier, tag='featured_item')
    return mini_xml(response)


# One Team Affinity track per division. Store club points as the source of truth.
AFFINITY_PROGRAM_BASE = 20100
AFFINITY_LEGACY_PROGRAM_BASE = 20000
AFFINITY_CLUB_GROUP_BASE = 10030
AFFINITY_DIVISIONS = ('AL East', 'AL Central', 'AL West', 'NL East', 'NL Central', 'NL West')
AFFINITY_SEASON = 5
AFFINITY_ART_BASE = 520100
AFFINITY_GAME_CREDITS = 1
AFFINITY_WIN_BONUS = 1
AFFINITY_TASK_CREDITS = 10
AFFINITY_STOP_TA = 5000
AFFINITY_BONUS_STUBS = 100
AFFINITY_CARD_FALLBACK_STUBS = 300
AFFINITY_LEGACY_CLUB_CAP = 60
AFFINITY_LEGACY_TRACK_TA = 200000  # Fixed migration scale after the old 300-point track.
# Stable claim key, kind, quantity, pack product or card club slot. None selects the division pack.
AFFINITY_TIERS = (
    ('pack', 'pack', 1, None),
    ('stubs', 'stubs', 150, None),
    ('xp', 'xp', 250, None),
    ('pack-04', 'pack', 1, 510001),
    ('stubs-05', 'stubs', 350, None),
    ('card', 'card', 1, 0),
    ('xp-07', 'xp', 500, None),
    ('pack-08', 'pack', 1, 510004),
    ('stubs-09', 'stubs', 500, None),
    ('xp-10', 'xp', 750, None),
    ('pack-11', 'pack', 1, 510002),
    ('stubs-12', 'stubs', 650, None),
    ('card', 'card', 1, 1),
    ('xp-14', 'xp', 1000, None),
    ('pack-15', 'pack', 1, 510005),
    ('stubs-16', 'stubs', 750, None),
    ('xp-17', 'xp', 1250, None),
    ('pack-18', 'pack', 1, 510001),
    ('stubs-19', 'stubs', 1100, None),
    ('card', 'card', 1, 2),
    ('xp-21', 'xp', 1500, None),
    ('pack-22', 'pack', 1, 510006),
    ('stubs-23', 'stubs', 1250, None),
    ('xp-24', 'xp', 1750, None),
    ('pack-25', 'pack', 1, 510002),
    ('stubs-26', 'stubs', 1500, None),
    ('pack-27', 'pack', 1, 510004),
    ('xp-28', 'xp', 2000, None),
    ('stubs-29', 'stubs', 1750, None),
    ('card', 'card', 1, 3),
    ('xp-31', 'xp', 2250, None),
    ('pack-32', 'pack', 1, 510005),
    ('stubs-33', 'stubs', 2000, None),
    ('xp-34', 'xp', 2500, None),
    ('pack-35', 'pack', 1, 510002),
    ('stubs-36', 'stubs', 2250, None),
    ('xp-37', 'xp', 3000, None),
    ('pack-38', 'pack', 1, 510006),
    ('stubs-39', 'stubs', 2500, None),
    ('card', 'card', 1, 4),
)
AFFINITY_DIVISION_CAP = len(AFFINITY_TIERS) * AFFINITY_STOP_TA
_affinity_lineup = None


def affinity_index(value, base, count):
    try:
        index = int(str(value)) - base
    except ValueError:
        return None
    return index if 0 <= index < count else None


def affinity_task_credits(state, club):
    return state.get('team_affinity', {}).get('task_credits', {}).get(str(club), 0)


def affinity_division_clubs(division):
    return range(division * 5, division * 5 + 5)


def affinity_division_points(state, division):
    clubs = affinity_division_clubs(division)
    old = state.get('team_affinity', {}).get('points', {})
    legacy = sum(min(old.get(str(club), 0), AFFINITY_LEGACY_CLUB_CAP) for club in clubs)
    old_cap = 5 * AFFINITY_LEGACY_CLUB_CAP
    # Preserve the fractional old progress, rounded up to the next whole TA point.
    migrated = (legacy * AFFINITY_LEGACY_TRACK_TA + old_cap - 1) // old_cap
    completed = sum(affinity_task_credits(state, club) // AFFINITY_TASK_CREDITS for club in clubs)
    return migrated + completed * AFFINITY_STOP_TA


def affinity_pack_id(division):
    return next((pid for pid, pack in choice_pack_products().items() if pack.get('affinity_division') == division),
                510010 + division)


def affinity_basic_card(club):
    # A deterministic Live Series reward. Prefer a Bronze/Silver-level card when possible.
    pool = [card for card in all_cards() if card['team_id'] == club and card.get('series') == 'Live'
            and card['roster_player_id'] > 0 and card['display_position'] in FIELD_NUMBER]
    return max(pool, key=lambda card: (card['ovr'] < 80, card['ovr'], -card['item_id']), default=None)


def affinity_art_name(division, season):
    division_key = AFFINITY_DIVISIONS[division].replace(' ', '').upper()
    return f'PRO_TA_{division_key}_{season:02d}'


@lru_cache(maxsize=2)
def affinity_tile_art(update_dir):
    """Register the six stock division tiles without creating files."""
    registry = {'entries': [], 'files': {}, 'names': set()}
    if update_dir is None:
        return registry
    directory = os.path.join(update_dir, 'CROSS', 'LIVE')
    for division in range(len(AFFINITY_DIVISIONS)):
        name = affinity_art_name(division, AFFINITY_SEASON)
        try:
            with open(os.path.join(directory, name + '.WEBP'), 'rb') as source:
                data = source.read(512 * 1024 + 1)
        except OSError:
            continue
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            if register_picture(registry, name, AFFINITY_ART_BASE + division, f'affinity-{division}', data):
                registry['names'].add(name)
    return registry


def affinity_chapter():
    """The active Team Affinity chapter (schema 16 and later), or None for the code-defined track."""
    return active_title_content().affinity


def affinity_chapter_progress(state, chapter, *, create=False):
    if create:
        return state.setdefault('team_affinity', {}).setdefault('chapters', {}).setdefault(chapter['claim_key'], {})
    return state.get('team_affinity', {}).get('chapters', {}).get(chapter['claim_key'], {})


def affinity_row_units(row):
    """Units that complete one cycle of a task row. Innings pitched are counted in outs."""
    return row['target'] * (AFFINITY_OUTS_PER_INNING if row.get('stat') == 'innings_pitched' else 1)


def affinity_row_cycles(units, row):
    done = mission_count(units, str(row['id'])) // affinity_row_units(row)
    return done if row['repeatable'] else min(1, done)


def affinity_task_points(state, division):
    chapter = affinity_chapter()
    if not chapter:
        return 0
    units = affinity_chapter_progress(state, chapter).get('units', {})
    return sum(affinity_row_cycles(units, row) * row['ta'] for row in chapter['divisions'][division]['tasks'])


def affinity_points(state, division):
    """Division TA: ordinary-game credits (and migrated r1-r17 progress) plus chapter task rows."""
    return affinity_division_points(state, division) + affinity_task_points(state, division)


def affinity_chapter_tiers(division):
    """Each chapter stop as a PathTier and the XP its badge pays."""
    chapter = affinity_chapter()
    entry = chapter['divisions'][division]
    stop_xp = entry.get('stop_xp', {})
    for stop, row in enumerate(chapter['track'], 1):
        reward, threshold = row['reward'], row['threshold']
        kind = reward['kind']
        if kind == 'division_pack':
            tier = PathTier(stop, threshold, 0, entry['division_pack'])
        elif kind == 'player_choice':
            tier = PathTier(stop, threshold, 0, entry['player_choice'])
        elif kind == 'uniform_choice':
            # No uniform or cosmetic reward exists on this server; the stand-in pays Stubs.
            tier = PathTier(stop, threshold, chapter['uniform_stand_in']['amount'], 0, claim='uniform')
        elif kind == 'pack':
            tier = PathTier(stop, threshold, 0, reward['product_id'], quantity=reward.get('quantity', 1))
        else:
            tier = PathTier(stop, threshold, reward['amount'], 0)
        yield tier, stop_xp.get(str(stop), row.get('xp', 0))


def affinity_chapter_cap(chapter):
    return chapter['track'][-1]['threshold']


def affinity_chapter_claims(state, chapter, division):
    claims = affinity_chapter_progress(state, chapter).get('claims', {}).get(str(division), ())
    return {stop for stop in claims if type(stop) is int}


def affinity_bonus_cycles(state, division, points, cap):
    """After the last stop every AFFINITY_STOP_TA pays AFFINITY_BONUS_STUBS, without a limit."""
    key = str(division)
    cycles = max(0, (points - cap) // AFFINITY_STOP_TA)
    paid = state.get('team_affinity', {}).get('bonus_cycles', {}).get(key, 0)
    if cycles <= paid:
        return False
    profile = state.setdefault('profile', {})
    profile['stubs'] = profile.get('stubs', 0) + (cycles - paid) * AFFINITY_BONUS_STUBS
    state.setdefault('team_affinity', {}).setdefault('bonus_cycles', {})[key] = cycles
    return True


def affinity_chapter_grant(state, division, points):
    """Pay each reached chapter stop once. Rewards paid on the r1-r17 track stay paid."""
    chapter = affinity_chapter()
    claimed = affinity_chapter_claims(state, chapter, division)
    paid = set(claimed)
    profile = state.setdefault('profile', {})
    for tier, xp in affinity_chapter_tiers(division):
        if tier.level in paid or points < tier.threshold:
            continue
        grant_path_reward(state, profile, tier)
        if xp:
            profile['xp'] = min(0xffffffff, profile.get('xp', 0) + xp)
        paid.add(tier.level)
    changed = paid != claimed
    if changed:
        affinity_chapter_progress(state, chapter, create=True).setdefault('claims', {})[str(division)] = sorted(paid)
    return affinity_bonus_cycles(state, division, points, affinity_chapter_cap(chapter)) or changed


def affinity_settle(state, division):
    """Grant the active track's reached stops for one division."""
    if affinity_chapter():
        return affinity_chapter_grant(state, division, affinity_points(state, division))
    return affinity_grant_tiers(state, division, affinity_division_points(state, division))


def affinity_chapter_fields(state, division, chapter):
    division_name = AFFINITY_DIVISIONS[division]
    points = affinity_points(state, division)
    thresholds = [row['threshold'] for row in chapter['track']]
    cap = thresholds[-1]
    reached = sum(points >= threshold for threshold in thresholds)
    next_level = min(len(thresholds), reached + 1)
    season, number = chapter['season'], chapter['chapter']
    preferred = affinity_art_name(division, season)
    texture = preferred if preferred in affinity_tile_art(UPDATE_DIR)['names'] else affinity_art_name(division, 1)
    fields = program_fields({})
    fields.update(id=AFFINITY_PROGRAM_BASE + division, name=f'{division_name} S{season}: Chapter {number}',
                  name_short=division_name.upper(), subtitle=f'S{season}: CHAPTER {number}',
                  description=f'Earn Team Affinity points with {division_name} players and tasks.',
                  program_group_id=client_program_group(10002), texture_name=texture,
                  tickets_earned=points, total_program_tickets=cap,
                  max_tickets=cap, max_program_tickets=cap,
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=max(0, thresholds[next_level - 1] - points),
                  percent_complete=min(100, points * 100 // cap),
                  is_complete=int(points >= cap), ui_type=2,
                  max_bonus_tickets=BONUS_STEP, has_unlimited_reward='False', just_completed_program='False',
                  xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached)
    return fields


def affinity_fields(state, division):
    chapter = affinity_chapter()
    if chapter:
        return affinity_chapter_fields(state, division, chapter)
    division_name = AFFINITY_DIVISIONS[division]
    points = affinity_division_points(state, division)
    reached = min(len(AFFINITY_TIERS), points // AFFINITY_STOP_TA)
    next_level = min(len(AFFINITY_TIERS), reached + 1)
    season = 1 if active_title_content().schema_version >= 14 else AFFINITY_SEASON
    preferred = affinity_art_name(division, season)
    texture = preferred if preferred in affinity_tile_art(UPDATE_DIR)['names'] else affinity_art_name(division, 1)
    fields = program_fields({})
    fields.update(id=AFFINITY_PROGRAM_BASE + division, name=f'{division_name} - Season {season}',
                  name_short=division_name.upper(), subtitle=f'SEASON {season}',
                  description=f'Play with {division_name} players to earn Team Affinity points.',
                  program_group_id=client_program_group(10002), texture_name=texture,
                  tickets_earned=points, total_program_tickets=AFFINITY_DIVISION_CAP,
                  max_tickets=AFFINITY_DIVISION_CAP, max_program_tickets=AFFINITY_DIVISION_CAP,
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=max(0, next_level * AFFINITY_STOP_TA - points),
                  percent_complete=min(100, points * 100 // AFFINITY_DIVISION_CAP),
                  is_complete=int(points >= AFFINITY_DIVISION_CAP), ui_type=2,
                  max_bonus_tickets=BONUS_STEP, has_unlimited_reward='False', just_completed_program='False',
                  xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached)
    return fields


def affinity_goals(program, state, division):
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    affinity_team_build_group(stage, state, division)


# Group title, description, mode label and goal type (1 = Moments, 2 = listed rows) per task group.
AFFINITY_GROUP_TEXT = {
    'moments': ('{name} Moments', 'Win each Moment once on Veteran to earn TA in the {program} program.',
                'Moments', 1),
    'pxp': ('Repeatable (PXP) Missions', 'Earn Parallel XP with {name} clubs and bosses in Play vs. CPU, '
            'Mini Seasons, and Conquest.', 'Play vs. CPU, Mini Seasons, and Conquest', 2),
    'single_player': ('Single Player Missions', 'Complete stat missions with {name} players and bosses. A '
                      'difficulty row counts Conquest games played on that difficulty or higher.',
                      'Play vs. CPU, Mini Seasons, and Conquest', 2),
    'exchanges': ('Player Exchanges', 'Choose an exchange and View Exchange to trade {name} players for TA in the '
                  '{program} program. Each exchange counts once.', 'Exchanges', 2),
    'conquest': ('{conquest}', 'Complete every goal on the Conquest map to earn TA in the {program} program.',
                 'Conquest', 2),
}
# A program goal with mission_criteria_id 2 opens the exchange screen for its own ID: the Program
# script compares GOAL[...].mission_criteria_id with 2, then passes the goal ID to
# ArenaQuest_SetMissionID, which mission.view_exchange and mission.advance send back. The strings sit
# together in FRONTEND.PS4 at 0x2dfe18-0x2dfec8 (base) and 0x2dee48-0x2deef8 (1.21), in the same
# order as in the Show 23 script whose program exchanges open from Team Affinity.
AFFINITY_EXCHANGE_CRITERIA = 2
AFFINITY_STAT_LABELS = {'hits': 'Hits', 'home_runs': 'HR', 'rbi': 'RBI', 'extra_base_hits': 'XBH',
                        'on_base': 'Times on Base', 'total_bases': 'TB', 'pitching_strikeouts': 'K',
                        'innings_pitched': 'IP'}


def affinity_row_stat(row):
    if row['evaluator'] == 'stat':
        return AFFINITY_STAT_LABELS[row['stat']]
    return {'pxp': 'PXP', 'exchange': 'Exchange Value', 'moment': 'Games', 'conquest': 'Goals'}[row['evaluator']]


def affinity_chapter_goals(program, state, division, chapter):
    entry = chapter['divisions'][division]
    units = affinity_chapter_progress(state, chapter).get('units', {})
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    program_name = f'{entry["name"]} S{chapter["season"]}: Chapter {chapter["chapter"]}'
    rules = affinity_exchange_rules(chapter)
    for number, key in enumerate(AFFINITY_TASK_GROUPS, 1):
        rows = [row for row in entry['tasks'] if row['group'] == key]
        if not rows or (key == 'moments' and not PROGRAM_MOMENT_ROWS):
            continue
        title, text, mode, goal_type = AFFINITY_GROUP_TEXT[key]
        names = dict(name=entry['name'], program=program_name, conquest=rows[0]['name'])
        group = mini_node(stage, 'goals', id=741000 + division * 100 + 90 + number, name=title.format(**names),
                          description=text.format(**names), type=goal_type, is_group=1, is_complete=1,
                          type_tab=0, tickets=0, mode_name=mode)
        for row in rows:
            count = mission_count(units, str(row['id']))
            per = affinity_row_units(row)
            scale = per // row['target']
            complete = int(not row['repeatable'] and affinity_row_cycles(units, row) == 1)
            current = count % per if row['repeatable'] else min(count, per)
            if row['evaluator'] == 'exchange' and not complete and row['id'] in rules:
                current = exchange_progress(state, row['id'], rules[row['id']]) * scale
            # The game takes a Moment row's id as the Moment to load (singles_mission.view_missions_by_ids);
            # a task id there left it without a definition and it crashed (0xa7d248, live 2026-11-29).
            row_id = row['moment_id'] if row['evaluator'] == 'moment' else row['id']
            goal = mini_node(group, 'goal', id=row_id, type=goal_type, type_tab=0, mode_name=mode,
                             name=row['name'], description=row['description'], is_complete=complete,
                             tickets=row['ta'], progress_current=current // scale, progress_max=row['target'],
                             mission_criteria_id=AFFINITY_EXCHANGE_CRITERIA if row['evaluator'] == 'exchange' else 0,
                             preview_count=0, stat=affinity_row_stat(row))
            ET.SubElement(goal, 'items')
            if not complete:
                group.set('is_complete', '0')
    affinity_team_build_group(stage, state, division)


def affinity_team_build_group(stage, state, division):
    """Ordinary games keep earning TA through the club game-credit rows of every revision."""
    modes = 'Play vs. CPU, Mini Seasons, Conquest, and Showdown'
    group = mini_node(stage, 'goals', id=division + 1, name='Team Build Missions',
                      description='Repeat club tasks to earn Team Affinity points.',
                      type=2, type_tab=0, is_group=1, is_complete=0, tickets=0, mode_name=modes)
    for club in affinity_division_clubs(division):
        club_name = MLB_TEAMS[club][2]
        credits = affinity_task_credits(state, club) % AFFINITY_TASK_CREDITS
        description = (f'Finish a game with a {club_name} player in the lineup or rotation. '
                       f'A finish gives {AFFINITY_GAME_CREDITS} credit and a win adds {AFFINITY_WIN_BONUS}. '
                       'Only successful Showdown moments count. '
                       f'After the track, every {AFFINITY_STOP_TA} TA pays {AFFINITY_BONUS_STUBS} Stubs.')
        goal = mini_node(group, 'goal', id=club + 1, type=2, type_tab=0, mode_name=modes,
                         name=f'REPEATABLE: {AFFINITY_TASK_CREDITS} game credits with {club_name}',
                         description=description, is_complete=0, tickets=AFFINITY_STOP_TA,
                         progress_current=credits, progress_max=AFFINITY_TASK_CREDITS,
                         mission_criteria_id=0, preview_count=0, stat='GAME CREDITS')
        ET.SubElement(goal, 'items')


def affinity_reward_key(kind, club):
    return f'card:{club}' if kind == 'card' else kind


def affinity_tiers(division):
    for level, (key, kind, amount, target) in enumerate(AFFINITY_TIERS, 1):
        if kind == 'card':
            target = division * 5 + target
            key = affinity_reward_key(kind, target)
        elif kind == 'pack' and target is None:
            target = affinity_pack_id(division)
            if target != 510010 + division:
                key = f'pack:{target}'
        yield level, level * AFFINITY_STOP_TA, key, kind, amount, target


def affinity_claims(affinity, division):
    claims = set(affinity.get('division_claims', {}).get(str(division), ()))
    old_claims = affinity.get('claims', {})
    for club in affinity_division_clubs(division):
        for tier in old_claims.get(str(club), ()):
            # Legacy tiers 1-3 were the same wallet/XP/division pack per club.
            if tier in (1, 2, 3):
                claims.add(('stubs', 'xp', 'pack')[tier - 1])
            elif tier == 4:
                claims.add(affinity_reward_key('card', club))
    return claims


def affinity_chapter_rewards(program, state, division, chapter, points):
    claimed = affinity_chapter_claims(state, chapter, division)
    rewards = ET.SubElement(program, 'rewards')
    for tier, xp in affinity_chapter_tiers(division):
        row = program_tier_row(rewards, tier, points, tier.level in claimed)
        if xp:
            # The stop's XP badge, paid with the stop. In-game display of this second extra is unverified.
            mini_node(row.find('extras'), 'extra', amount=xp, type_index='0' if reward_item_tab() else '1',
                      label='XP')


def affinity_view(division):
    state = load_state()
    chapter = affinity_chapter()
    if chapter:
        PROGRAM_MOMENT_CONTEXT.set(tuple(row['moment_id'] for row in chapter['divisions'][division]['tasks']
                                         if row['evaluator'] == 'moment') or None)
    if affinity_settle(state, division):
        save_state(state)
    fields = affinity_fields(state, division)
    points = fields['tickets_earned']
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    if chapter:
        affinity_chapter_goals(program, state, division, chapter)
        affinity_chapter_rewards(program, state, division, chapter, points)
        unlimited = ET.SubElement(program, 'unlimited_rewards')
        for _ in range(6):
            mini_node(unlimited, 'unlimited_reward', texture_name='')
        return mini_xml(response)
    claimed = affinity_claims(state.get('team_affinity', {}), division)
    affinity_goals(program, state, division)
    rewards = ET.SubElement(program, 'rewards')
    for level, threshold, key, kind, amount, target in affinity_tiers(division):
        pack_id = target if kind == 'pack' else 0
        card = affinity_basic_card(target) if kind == 'card' else None
        stubs = amount if kind == 'stubs' else 0
        if kind == 'card' and card is None:
            stubs = AFFINITY_CARD_FALLBACK_STUBS
        paid = key in claimed
        row = program_tier_row(rewards, PathTier(level, threshold, stubs, pack_id, card), points, paid)
        # A migrated payout can already be paid even when its new stop is ahead.
        row.set('status_index', str(int(points >= threshold)))
        if card is not None or kind == 'pack':
            row.find('item').set('quantity', str(amount))
        elif kind == 'xp':
            row.set('name', 'XP')
            row.find('item').set('item_label_aaadeb49z9__', 'XP')
            extra = row.find('extras/extra')
            extra.attrib.update(amount=str(amount), type_index='0' if reward_item_tab() else '1', label='XP')
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def affinity_list(divisions):
    state = load_state()
    response = ET.Element('response')
    rows = [(division, affinity_fields(state, division)) for division in divisions]
    chapter = affinity_chapter()
    first = rows[0][1]
    mini_node(response, 'active_program', id=first['id'], name_short=first['name_short'],
              texture_name=first['texture_name'])
    # FRONTEND 0x7410a8 BranchValue selects TeamProgramList with decimal mode 0.
    # The literal "list" is a separate argument to the tile selection command.
    programs = mini_node(response, 'programs', display_mode=0)
    # ol_ProgramGroups reads only row identity, the tile labels, art and progress.
    # Keep the Program detail attributes on program.view.
    list_fields = ('id', 'name', 'name_short', 'subtitle', 'texture_name', 'percent_complete',
                   'is_complete', 'tickets_earned', 'max_tickets')
    for division, fields in rows:
        program = mini_node(programs, 'program', **{name: fields[name] for name in list_fields},
                            featured_label_rtay_8i_='Division Rewards')
        featured = ET.SubElement(program, 'featured_items')
        entry = chapter['divisions'][division] if chapter else None
        featured_packs = ((entry['player_choice'], entry['division_pack']) if entry
                          else (affinity_pack_id(division), 510001))
        for pack_id in featured_packs:
            item = mini_node(featured, 'featured_item', **program_pack_fields(pack_id))
            ET.SubElement(item, 'item_exclusives')
    return mini_xml(response)


def affinity_home_panel(state):
    panel = ET.Element('TeamAffinity')
    chapter = affinity_chapter()
    cap = affinity_chapter_cap(chapter) if chapter else AFFINITY_DIVISION_CAP
    for division, name in enumerate(AFFINITY_DIVISIONS):
        points = min(affinity_points(state, division), cap)
        mini_node(panel, 'program', name_short=name, tickets_earned=points, max_tickets=cap,
                  affinity_percent_aaaaaaahpal_=points * 100 // cap)  # script 0xea787a3a
    return ET.tostring(panel, encoding='unicode')


def affinity_card_clubs(cards):
    return sorted({card['team_id'] for card in cards if card and 0 <= card['team_id'] < len(MLB_TEAMS)})


def affinity_squad_clubs(squad):
    lineup, dh, _, rotation, _ = squad
    return affinity_card_clubs(lineup + dh + rotation)


def affinity_upload_clubs(state, record):
    global _affinity_lineup
    ids = [record['ids'][side] for side in SUMMARY_SIDES]
    setup, _affinity_lineup = _affinity_lineup, None
    if setup and setup[0] == ids:
        return setup[1]
    return affinity_squad_clubs(current_squad(active_saved_squad(state) or default_squad()))


def affinity_grant_tiers(state, division, points):
    affinity = state.get('team_affinity', {})
    key = str(division)
    claimed = affinity_claims(affinity, division)
    for _, threshold, reward, kind, amount, target in affinity_tiers(division):
        upgraded = reward.startswith('pack:') and 'pack' in claimed
        if reward in claimed or (points < threshold and not upgraded):
            continue
        profile = state.setdefault('profile', {})
        if kind == 'pack':
            shop = state.setdefault('pack_shop', {})
            for _ in range(amount):
                grant_owned_pack(shop, target)
        elif kind == 'xp':
            profile['xp'] = min(0xffffffff, profile.get('xp', 0) + amount)
        elif kind == 'card':
            card = affinity_basic_card(target)
            if card is None:
                profile['stubs'] = profile.get('stubs', 0) + AFFINITY_CARD_FALLBACK_STUBS
            else:
                grant_card_copies(state, card, amount)
        else:
            profile['stubs'] = profile.get('stubs', 0) + amount
        claimed.add(reward)
    changed = claimed != set(affinity.get('division_claims', {}).get(key, ()))
    if changed:
        state.setdefault('team_affinity', {}).setdefault('division_claims', {})[key] = sorted(claimed)
    cycles = max(0, (points - AFFINITY_DIVISION_CAP) // AFFINITY_STOP_TA)
    paid_cycles = affinity.get('bonus_cycles', {}).get(key, 0)
    if cycles > paid_cycles:
        profile = state.setdefault('profile', {})
        profile['stubs'] = profile.get('stubs', 0) + (cycles - paid_cycles) * AFFINITY_BONUS_STUBS
        state.setdefault('team_affinity', {}).setdefault('bonus_cycles', {})[key] = cycles
        changed = True
    return changed


def affinity_record_game(state, receipt, clubs, won, units=None, skill=None):
    """Credit one accepted game once: club game credits and, with a chapter, its task-row units."""
    affinity = state.setdefault('team_affinity', {})
    receipts = affinity.setdefault('game_receipts', {})
    if receipt in receipts:
        return
    clubs = sorted(set(clubs))
    receipts[receipt] = clubs
    credits = affinity.setdefault('task_credits', {})
    gained = AFFINITY_GAME_CREDITS + (AFFINITY_WIN_BONUS if won else 0)
    for club in clubs:
        key = str(club)
        credits[key] = credits.get(key, 0) + gained
    for division in sorted({club // 5 for club in clubs} | affinity_add_units(state, units or {}, skill)):
        affinity_settle(state, division)


def affinity_row_card(chapter, row, card):
    if 'clubs' in row:
        return card.get('team_id') in row['clubs']
    return any(boss['item_id'] == card.get('item_id') and row['bosses'] in ('all', boss['role'] + 's')
               for boss in chapter['divisions'][row['division']]['bosses'])


def affinity_game_units(state, record, *, card_ids=None, pxp=()):
    """Measure the chapter's stat and PXP rows for one result without changing state.

    pxp lists (card, PXP gained) from settle_batting_pxp. Stat rows read the local side's card lines
    of a finished Play vs. CPU, Mini Seasons or Conquest game."""
    chapter = affinity_chapter()
    if not chapter:
        return {}
    lines = {}
    if (record['game_type'] == 'ARENA' and record['outcome'] == 'FINISHED'
            and record['sub_mode'] in MISSION_MODES):
        sides = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
        if len(sides) == 1:
            lines = ((record.get('stats') or {}).get(sides[0]) or {}).get('cards') or {}
    cards = match_stat_cards(state, record, card_ids) if lines else {}
    units = {}
    for row in chapter['rows'].values():
        if row['evaluator'] == 'stat':
            total = sum(mission_count(line.get(part), field)
                        for item, line in lines.items()
                        if (card := cards.get(item)) and affinity_row_card(chapter, row, card)
                        for part, field in AFFINITY_STATS[row['stat']])
        elif row['evaluator'] == 'pxp':
            total = sum(gain for card, gain in pxp if affinity_row_card(chapter, row, card))
        else:
            continue
        if total:
            units[str(row['id'])] = total
    return units


def affinity_add_units(state, units, skill=None):
    """Add task-row units and return the divisions they changed. A difficulty row needs the
    game's known difficulty (Conquest skill_level); a finished one-time row takes nothing."""
    chapter = affinity_chapter()
    if not chapter or not units:
        return set()
    saved = affinity_chapter_progress(state, chapter, create=True).setdefault('units', {})
    touched = set()
    for key, amount in units.items():
        row = chapter['rows'].get(int(key)) if re.fullmatch(r'[1-9][0-9]{0,9}', str(key)) else None
        if row is None or type(amount) is not int or amount <= 0:
            continue
        level = row.get('min_difficulty')
        if level and (type(skill) is not int or skill < AFFINITY_DIFFICULTIES.index(level)):
            continue
        if not row['repeatable'] and affinity_row_cycles(saved, row):
            continue
        name = str(row['id'])
        saved[name] = min(0x7fffffff, mission_count(saved, name) + amount)
        touched.add(row['division'])
    return touched


def affinity_complete_rows(state, evaluator, field, value):
    """Complete the one-time rows that a won Moment, a finished Conquest map or an exchange credits."""
    chapter = affinity_chapter()
    if not chapter:
        return False
    units = {str(row['id']): affinity_row_units(row) for row in chapter['rows'].values()
             if row['evaluator'] == evaluator and row.get(field) == value}
    touched = affinity_add_units(state, units)
    for division in sorted(touched):
        affinity_settle(state, division)
    return bool(touched)


def cpu_upload_win(state, record):
    """Return the local result of a decisive, finished Play vs. CPU report."""
    if (not record['uuid'] or len(record['uuid']) > 128
            or record['scheduled'] <= 0 or record['outcome'] != 'FINISHED'):
        return None
    try:
        teams = summary_teams(record, summary_local_team(state))
    except ValueError:
        return None
    local, = (side for side, team in teams.items() if summary_is_local(team))
    away, home = (record['totals'][side]['runs'] for side in ('away', 'home'))
    if away == home:
        return None
    return (away > home) == (local == 'away')


def match_stat_card_ids(state, record):
    ids = [record['ids'][side] for side in SUMMARY_SIDES]
    setup = _affinity_lineup
    return setup[2] if setup and len(setup) == 3 and setup[0] == ids else squad_ids(active_saved_squad(state) or {})


def match_stat_cards(state, record, card_ids=None):
    """Resolve only unambiguous items in this side's match squad."""
    if card_ids is None:
        card_ids = match_stat_card_ids(state, record)
    if not card_ids:
        return {}
    selected, cards = set(card_ids), {}
    try:
        for card in all_cards():
            item = card['item_id']
            if item in selected:
                # A second catalogue entry for the same item makes the join ambiguous.
                cards[item] = None if item in cards else card
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return {}
    return cards


def stat_mission_units(mission, stats, margin, cards):
    evaluator = mission['evaluator']
    if evaluator == 'shutout':
        return int(margin is not None and margin > 0 and stats['team'].get('runs_allowed') == 0)
    if evaluator == 'win_margin':
        return int(margin is not None and margin >= mission['min_margin'])
    fields = STAT_MISSIONS[evaluator][1:]
    if any(field not in stats['team'] for field in fields):
        return 0
    filters = mission.get('card_filter')
    if not filters:
        return sum(stats['team'][field] for field in fields)
    total = 0
    for item, line in stats['cards'].items():
        card = cards.get(item)
        if not card:
            continue
        series = card.get('series')
        if series == 'Live':
            series = 'Live Series'
        if 'series' in filters and filters['series'] != series:
            continue
        club = card.get('team_id')
        if 'club' in filters and (type(club) is not int or not 0 <= club < len(MLB_TEAMS)
                                  or MLB_TEAMS[club][0] != filters['club']):
            continue
        total += sum(line['batting'].get(field, 0) + line['pitching'].get(field, 0) for field in fields)
    return total


def mission_game_credits(state, record, won, *, card_ids=None):
    """Measure an accepted result without changing state or paying anything."""
    if (record['game_type'] != 'ARENA' or record['outcome'] != 'FINISHED'
            or record['sub_mode'] not in MISSION_MODES):
        return {}
    sides = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
    if len(sides) != 1:
        return {}
    local = sides[0]
    other = 'away' if local == 'home' else 'home'
    sides_stats = record.get('stats') or {}
    stats = sides_stats.get(local)
    scores = [sides_stats.get(side, {}).get('team', {}).get('runs') for side in (local, other)]
    margin = scores[0] - scores[1] if None not in scores else None
    missions = [mission for mission in active_title_content().missions.values()
                if record['sub_mode'] in mission.get('modes', (3,))]
    cards = (match_stat_cards(state, record, card_ids)
             if stats is not None and any(mission.get('card_filter') for mission in missions) else {})
    credits = {}
    for mission in missions:
        evaluator = mission['evaluator']
        if evaluator == 'cpu_game_finished':
            amount = 1
        elif evaluator == 'cpu_game_won':
            amount = int(won)
        else:
            amount = stat_mission_units(mission, stats, margin, cards) if stats is not None else 0
        if amount:
            credits[str(mission['id'])] = amount
    return credits


def settle_daily_missions(profile, credits):
    progress = profile.setdefault('mission_progress', {})
    paid_cycles = profile.setdefault('mission_paid_cycles', {})
    for mission in active_missions():
        key = str(mission['id'])
        amount = credits.get(key, 0)
        if not amount:
            continue
        units = mission_count(progress, key) + amount
        progress[key] = units
        cycles = units // mission['target']
        newly_earned = cycles - mission_count(paid_cycles, key)
        if newly_earned > 0:
            profile['stubs'] = profile.get('stubs', 0) + newly_earned * mission['reward']['amount']
            xp = mission.get('xp', 0)
            if xp:
                queue_profile_xp(profile, newly_earned * xp)
            paid_cycles[key] = cycles


def grant_authored_tiers(state, program, saved, points, *, upgrades_only=False):
    claimed = set(saved.get('claimed_tiers', ()))
    pack_claims = saved.get('claimed_pack_rewards', {})
    changed = False
    for level, tier in enumerate(program['tiers'], 1):
        reward = tier['reward']
        product_id = reward.get('product_id')
        replacement = 'replaces' in reward
        earned = level in claimed
        if earned:
            if not replacement or pack_claims.get(str(level)) == product_id:
                continue
        elif upgrades_only or points < tier['threshold']:
            continue
        if product_id:
            grant_owned_pack(state.setdefault('pack_shop', {}), product_id)
            if replacement:
                pack_claims[str(level)] = product_id
        else:
            profile = state['profile']
            profile['stubs'] = profile.get('stubs', 0) + reward['amount']
        claimed.add(level)
        changed = True
    if changed:
        saved['claimed_tiers'] = sorted(claimed)
        if pack_claims:
            saved['claimed_pack_rewards'] = pack_claims
    return changed


def settle_authored_programs(state, credits, *, program_id=None):
    content = active_title_content()
    if not content.programs:
        return
    profile = state.setdefault('profile', {})
    programs = content.programs.values() if program_id is None else (content.programs[program_id],)
    for program in programs:
        key = str(program['id'])
        saved = authored_program_state(profile, program)
        points, current = authored_program_status(program, saved, content.missions)
        # Apply replacements in the saved cycle before advancing into the next one.
        grant_authored_tiers(state, program, saved, points, upgrades_only=True)
        completed = current == len(program['stages'])
        stage = program['stages'][0 if completed else current]
        if not any(credits.get(str(goal['mission_id'])) for goal in stage['goals']):
            continue
        if completed or not saved:
            # Keep the completed stage and paid tiers visible until the next
            # game that advances the first stage. The cycle number is the prior paid watermark.
            saved = {'cycle': saved.get('cycle', 0) + 1, 'units': {}, 'claimed_tiers': []}
            profile.setdefault('authored_programs', {})[key] = saved
        units = saved['units']
        for goal in stage['goals']:
            mission = content.missions[goal['mission_id']]
            mid = str(mission['id'])
            if mid in credits:
                target = mission['target']
                before = mission_count(units, mid)
                after = min(target, before + credits[mid])
                units[mid] = after
                xp = authored_goal_xp(mission)
                if xp and before < target == after:
                    queue_profile_xp(profile, xp)
        points, _ = authored_program_status(program, saved, content.missions)
        grant_authored_tiers(state, program, saved, points)


def settle_game_missions(state, credits):
    if credits:
        settle_daily_missions(state.setdefault('profile', {}), credits)
        settle_authored_programs(state, credits)


# Cumulative levels shown on the retail Show 24 Parallels bar.
PXP_THRESHOLDS = (0, 500, 1000, 2000, 4000, 8000)
# Retail Show 24 Parallels panel. A single is the remainder after removing XBH.
PXP_BATTING_RATES = (
    ('plate_appearances', 10, 'PA', 'PA', 'pa'),
    ('singles', 5, 'single', 'singles', '1b'),
    ('doubles', 10, 'double', 'doubles', '2b'),
    ('triples', 20, 'triple', 'triples', '3b'),
    ('home_runs', 20, 'home run', 'home runs', 'hr'),
    ('runs', 5, 'run', 'runs', 'run'),
    ('rbi', 5, 'RBI', 'RBI', 'rbi'),
    ('stolen_bases', 5, 'stolen base', 'stolen bases', 'sb'),
    ('walks', 5, 'walk', 'walks', 'bb'),
)
PXP_PITCHING_RATES = (
    ('innings_pitched', 40, 'inning pitched', 'innings pitched', 'ip'),
    ('pitching_wins', 20, 'pitching win', 'pitching wins', 'w'),
    ('pitching_strikeouts', 10, 'strikeout', 'strikeouts', 'so'),
    ('quality_starts', 10, 'quality start', 'quality starts', 'qs'),
    ('saves', 20, 'save', 'saves', 's'),
    ('holds', 20, 'hold', 'holds', 'h'),
    ('complete_games', 25, 'complete game', 'complete games', 'cg'),
    ('shutouts', 25, 'shutout', 'shutouts', 'sho'),
)
PXP_CARD_FIELDS = tuple('hits' if field == 'singles' else field for field, *_ in PXP_BATTING_RATES)
PXP_MODIFIER_FIELDS = tuple('itemseq_skill_mod_' + skill for skill in ('rookie', 'veteran', 'allstar', 'hof', 'legend')) + (
    'itemseq_online_mod', 'itemseq_offline_mod')


def parallel_editions(state):
    progress = state.get('parallel_xp')
    editions = progress.get('cards') if isinstance(progress, dict) else None
    return editions if isinstance(editions, dict) else {}


def parallel_level(xp):
    return sum(xp >= threshold for threshold in PXP_THRESHOLDS[1:])


def owned_parallel_levels(state, owned=None):
    editions = parallel_editions(state)
    if not editions:
        return {}
    if owned is None:
        owned = playable_cards(state)
    levels = {}
    for card in owned:
        uuid = card['uuid']
        if card['quantity'] > 0 and (level := parallel_level(mission_count(editions.get(uuid), 'xp'))):
            levels[uuid] = level
    return levels


def parallel_item_seq(xp, level):
    # 0xb22a50 binds this sibling as SEQ_STATS. The tab selectors are zero-based
    # and the six discovery pairs are one-based (Base is the first pair).
    fields = {'xp': xp, 'mylevel': level}
    for index in range(1, len(PXP_THRESHOLDS) + 1):
        fields[f'myseq{index}'] = fields[f'allseq{index}'] = int(index <= level + 1)
    for index, threshold in enumerate(PXP_THRESHOLDS[1:], 1):
        # The compiled paths hash these aliases to 0x972e3231 through 0x972e3235.
        fields[f'pxp_threshold_a_a_addrmz88{index}'] = threshold
    for _, amount, _, _, suffix in PXP_BATTING_RATES + PXP_PITCHING_RATES:
        fields[f'itemseq_xpmod_{suffix}'] = amount
    return mini_xml(ET.Element('item_seq', {key: str(value) for key, value in fields.items()}))


def batting_pxp(line):
    events = {field: line.get(field) for field in PXP_CARD_FIELDS}
    if any(type(count) is not int or count < 0 for count in events.values()):
        return 0, ''
    events['singles'] = events['hits'] - events['doubles'] - events['triples'] - events['home_runs']
    if events['singles'] < 0 or events['hits'] + events['walks'] > events['plate_appearances']:
        return 0, ''
    return describe_pxp(events, PXP_BATTING_RATES)


def pitching_pxp(line):
    # Every full inning pays. One or two remaining outs do not earn IP PXP.
    events = {field: mission_count(line, field) for field, *_ in PXP_PITCHING_RATES}
    events['innings_pitched'] = mission_count(line, 'pitching_outs') // 3
    return describe_pxp(events, PXP_PITCHING_RATES)


def describe_pxp(events, rates):
    earned = sum(events[field] * rate for field, rate, *_ in rates)
    description = ', '.join(f'{count} {single if count == 1 else plural}'
                            for field, _, single, plural, _ in rates
                            if (count := events[field]))
    return earned, description


def card_game_pxp(card, line, mode):
    earned, description = batting_pxp(line['batting'])
    if card.get('display_position') in ('SP', 'RP', 'CP'):
        pitched, pitching_description = pitching_pxp(line.get('pitching', {}))
        earned += pitched
        description = ', '.join(filter(None, (description, pitching_description)))
    # Ranked, Battle Royale and Events earn 1.5x, floored once per card.
    # Friend and Casual deliberately use 1.0x (owner decision 2026-12-06).
    if mode in (0, 7, 9):
        earned = earned * 3 // 2
    return earned, description


def clear_parallel_xp_result(state):
    state.get('parallel_xp', {}).pop('latest', None)


# Head-to-head modes that pay Season XP and PXP like a game against the CPU (owner's decisions,
# 2026-12-05/06): paid once from this copy's local final score; Online Rated pays neither.
PVP_PAID_MODES = ('dd_friend', 'dd_casual', 'events', 'battle_royale')


def settle_batting_pxp(state, record, won, receipt, *, card_ids=None, local_side=None):
    """Credit card PXP and return (card, PXP gained) for Team Affinity's PXP rows."""
    clear_parallel_xp_result(state)
    gains = []
    pvp = local_side is not None
    mode = record['sub_mode']
    modes = (0, 1, 2, 7, 9) if pvp else MISSION_MODES
    if (record['game_type'] != 'ARENA' or mode not in modes
            or record['outcome'] != 'FINISHED' or not record.get('stats')):
        return gains
    if local_side is None:
        sides = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
        if len(sides) != 1:
            return gains
        local_side, = sides
    lines = record['stats'][local_side]['cards']
    appearances = [card['batting'].get('plate_appearances') for card in lines.values()]
    # Scale the nine-inning PvP requirement for short games. Requiring at
    # least three PA still filters losses with too little batting to qualify.
    min_pa = max(3, (8 * record['scheduled'] + 8) // 9) if pvp else 8
    if not won and (any(type(pa) is not int or pa < 0 for pa in appearances) or sum(appearances) < min_pa):
        return gains
    match_cards = match_stat_cards(state, record, card_ids)
    if not match_cards:
        return gains
    try:
        # Every mode, Battle Royale included, pays the cards this player can field (owned,
        # or unlocked by the free-economy unlock-all option): a drafted BR pick earns PXP
        # only when it is also one of those cards (inferred for BR).
        owned = {card['uuid'] for card in playable_cards(state) if card['quantity'] > 0}
    except (OSError, ValueError, KeyError, TypeError, struct.error):
        return gains   # A catalogue problem must not prevent the game from settling.
    updates = []
    for item, line in lines.items():
        card = match_cards.get(item)
        if not card or card.get('uuid') not in owned:
            continue
        earned, description = card_game_pxp(card, line, mode)
        if not earned:
            continue
        progress = state.setdefault('parallel_xp', {'rules_version': 1, 'cards': {}})
        edition = progress['cards'].setdefault(card['uuid'], {'xp': 0, 'crossings': {}})
        before = mission_count(edition, 'xp')
        after = min(0x7fffffff, before + earned)
        if after <= before:
            continue
        edition['xp'] = after
        gains.append((card, after - before))
        for tier, threshold in enumerate(PXP_THRESHOLDS[1:], 1):
            if before < threshold <= after:
                edition['crossings'].setdefault(str(tier), receipt)
        # The bar animates from the pre-game tier. At max, keep the last
        # positive span so the client's two bound operands never coincide.
        level = sum(before >= threshold for threshold in PXP_THRESHOLDS[1:-1])
        updates.append(dict(name=card['name'], describe=description, delta_xp=after - before, after_xp=after,
                            prev_level=PXP_THRESHOLDS[level], next_level=PXP_THRESHOLDS[level + 1],
                            prev_level_index=level, next_level_index=level + 1))
    if updates:
        progress['latest'] = {'receipt': receipt, 'sub_mode': record['sub_mode'], 'updates': updates}
    return gains


def remember_parallel_cpu_quit(state, record, data):
    if not record['uuid'] or len(record['uuid']) > 128:
        return False
    try:
        summary_teams(record, summary_local_team(state))
    except ValueError:
        return False
    # CPU quits have no game-credit receipt. Track their display-only reset
    # so a delayed retry cannot remove the result of a newer completed game.
    receipt = hashlib.sha256(data).hexdigest()
    progress = state.setdefault('parallel_xp', {'rules_version': 1, 'cards': {}})
    seen = progress.setdefault('cpu_quit_receipts', [])
    if receipt in seen:
        return False
    seen.append(receipt)
    clear_parallel_xp_result(state)
    return True


def parallel_levelups(_params):
    # 0xbfd870 builds skill/mode lists from info and independently stashes
    # the xp_updates vector.
    progress = load_state(migrate_team=False).get('parallel_xp', {})
    response = ET.Element('response')
    mini_node(response, 'info', levelup_trophy=0, **dict.fromkeys(PXP_MODIFIER_FIELDS, '1.0'))
    ET.SubElement(response, 'items')
    updates = ET.SubElement(response, 'xp_updates')
    for row in progress.get('latest', {}).get('updates', ()):
        mini_node(updates, 'xp_update', **row)
    return mini_xml(response)


def up_levels(xp):
    # GUESS: level_prog is a percent and cur_level_xp is XP into this level (0xaa1e30).
    level, into = divmod(xp, UP_XP_PER_LEVEL)
    return level, into * 100 // UP_XP_PER_LEVEL, into, UP_XP_PER_LEVEL


def queue_profile_xp(profile, amount):
    # pending_xp follows the XP the profile really moved (floor 0, u32 ceiling), so Season XP
    # plus pending XP minus profile XP stays constant: neither clamp can mint or burn Season XP.
    before = profile.get('xp', 0)
    profile['xp'] = max(0, min(0xffffffff, before + amount))
    profile['pending_xp'] = profile.get('pending_xp', 0) + profile['xp'] - before


def redeem_pending_xp(profile, delta=0):
    """Add delta to the queued XP and take out what may become Season XP now.

    The game's signed XP grants can take profile XP down (the client shows the lower total), but
    Season XP (the path tickets) never goes down: tiers it paid stay paid. A net negative balance
    therefore stays queued as a debt across postgames and later positive XP repays it before any
    Season XP is redeemed. Season XP only grows when profile XP passes its previous high-water
    mark, so alternating losing and earning games cannot farm the path (lan03: -42 after a
    redemption used to be dropped, leaving Season XP 42 ahead of profile XP for good)."""
    pending = profile.get('pending_xp', 0) + delta
    earned = max(0, pending)
    profile['pending_xp'] = pending - earned
    return earned


def xp_grant_amount(index, difficulty):
    if difficulty >= len(XP_DIFFICULTY_PERCENT):
        return 0
    base = XP_GRANT[index]
    # The client rounds each signed event to nearest, with halves away from zero.
    magnitude = (abs(base) * XP_DIFFICULTY_PERCENT[difficulty] + 50) // 100
    return -magnitude if base < 0 else magnitude


def xp_grant_answer(body, *, record_grants=True, hold_for=None):
    # Writers 0x164ec70 / 0x167f040: count, 18-byte entries, zero and send time (two u64s).
    r = Reader(body)
    n = r.u32()
    if r.left() != n * 18 + 16:
        raise ValueError(f'XP grant count {n} does not match body length {len(body)}')
    if not record_grants:
        profile = load_state(migrate_team=False).get('profile', {})
        xp = profile.get('xp', 0)
        level, prog, into, need = up_levels(xp)
        answer = (Writer().u32(xp).u32(level).u32(prog).u32(profile.get('prestige', 0))
                  .u32(into).u32(need).u8(1).u64(0))
        return frame('olUniversalProfileXPGrantEventResponse', answer), 'DD Casual result-only progression'
    state = load_state()
    p = state.setdefault('profile', {})
    mark = p.get('grant_mark', {})
    clock_set_back = mark.get('time', -1) > time.time() + GRANT_CLOCK_SLACK
    if clock_set_back:
        # Both times are UTC seconds of this PC. Its clock was ahead and has been corrected: without a
        # new start here, no play would earn XP until the real time has caught up.
        mark = {}
    mark_t, mark_counts = mark.get('time', -1), mark.get('counts', {})
    newest_t, newest_counts = mark_t, Counter(mark_counts)
    seen_at_mark = Counter()
    added, counted, unknown = 0, 0, 0
    diagnostic = SHOWDOWN_BLUE_TEST and SHOWDOWN_BLUE_GAME.get()
    # The queue is appended in time order. There is no unique grant ID. Keep the highest time
    # and the count of each wire record at that time; distinct records can share a second.
    for _ in range(n):
        event = r.take(18)
        idx, t, difficulty = struct.unpack_from('<IQB', event)
        if t < mark_t:
            continue
        if t > newest_t:
            newest_t, newest_counts = t, Counter()
        identity = event.hex()
        if t == mark_t:
            seen_at_mark[identity] += 1
            if seen_at_mark[identity] <= mark_counts.get(identity, 0):
                continue
        if t == newest_t:
            newest_counts[identity] += 1
        if idx < len(XP_GRANT):
            if not diagnostic:
                added += xp_grant_amount(idx, difficulty)
        else:
            unknown += 1
        counted += 1

    if n:
        p['grant_mark'] = {'time': newest_t, 'counts': dict(newest_counts)}
    if hold_for is None:
        queue_profile_xp(p, added)
    else:
        ranked_hold_xp(state, hold_for, added)     # DD Ranked: paid at settlement (Show 23)
    # A fresh profile has no XP yet when Ranked holds its first grants for settlement.
    level, prog, into, need = up_levels(p.setdefault('xp', 0))
    # Consumers 0xae1dd0 / 0xaf0410 clear the accepted queue. Send zero cap seconds.
    w = (Writer().u32(p['xp']).u32(level).u32(prog).u32(p.get('prestige', 0)).u32(into).u32(need)
         .u8(1).u64(0))
    answer = frame('olUniversalProfileXPGrantEventResponse', w)
    save_state(state)
    note = ('the PC clock was set back, counting again from here: ' if clock_set_back
            else 'first answer/backlog: ' if n and not mark else '')
    note += f'{n} grants, {counted} new, {added:+d} XP, total {p["xp"]}, level {level + 1}'
    if hold_for is not None:
        note += f', DD Ranked {hold_for[:8]} (settlement gated)'
    if diagnostic:
        note += ', Blue Test diagnostic'
    if unknown:
        note += f', {unknown} unknown grant indices (0 XP)'
    return answer, note


def game_create(params, game_data=None):
    # 0x9e8460: keep the empty completion reply for mlb_game.create.
    if game_data is None:
        return '<response/>'
    try:
        record = decode_summary_record(game_data, include_stats=True)
    except (ValueError, struct.error):
        return '<response/>'
    state = load_state(migrate_team=False)
    if (record['game_type'], record['sub_mode']) == ('ARENA', 3):
        won = cpu_upload_win(state, record)
        if won is None:
            # Keep the existing quit summary while withholding all game credit.
            if record['outcome'] in ('QUIT', 'QUIT_ON'):
                summary_changed = remember_summary_upload(state, record)
                pxp_changed = remember_parallel_cpu_quit(state, record, game_data)
                if summary_changed or pxp_changed:
                    save_state(state)
            return '<response/>'
        # A UUID can be reused by a subsequent game. Reuse the exact-payload receipt
        # from Team Affinity so old uploads and retries cannot earn any game credit.
        receipt = hashlib.sha256(game_data).hexdigest()
        if receipt in state.get('team_affinity', {}).get('game_receipts', {}):
            return '<response/>'
        credits = mission_game_credits(state, record, won)
        pxp = settle_batting_pxp(state, record, won, receipt)  # Before affinity consumes the setup roster.
        units = affinity_game_units(state, record, pxp=pxp)
        affinity_record_game(state, receipt, affinity_upload_clubs(state, record), won, units, record['difficulty'])
        settle_game_missions(state, credits)
    else:
        clear_parallel_xp_result(state)

    # Dispatch and persistence are synchronous on the service event loop. All
    # credit, the receipt and any legacy team migration commit in one replace.
    migrate_local_team(state)
    p = state.setdefault('profile', {})
    p['games'] = p.get('games', 0) + 1
    p['stubs'] = p.get('stubs', 0) + STUBS_PER_GAME
    remember_summary_upload(state, record)
    save_state(state)
    return '<response/>'


def view_post_game(params, *, consume=True):
    # 0xb6dd40 reads every threshold and the UPCOMING tiers: the first xp_reward row is the
    # next level, one less is the current one, and without a row the level bar stays empty.
    # A full ladder needs none. Cards and packs just reached go into the generic list, which the page
    # shows as won items (0xb6dfaa, CARD_99_<n>). Stubs would be an empty frame there; the page
    # shows them beside the XP anyway. Both seen in the game.
    state = load_state()
    p = state.setdefault('profile', {})
    # A negative queue (net XP penalties) is kept as a debt; see redeem_pending_xp.
    earned = redeem_pending_xp(p) if consume else 0
    before = program_tickets(p)
    after = before + earned
    season = effective_season_path()
    if consume:
        p['program_tickets'], p['last_game_tickets'] = after, earned
        grant_program_tiers(state, after, season)
    response = ET.Element('response')
    post = mini_node(response, 'post_game', earned_tickets=earned)
    won = ET.SubElement(post, 'rewards')
    reached = [tier for tier in season.tiers if before < tier.threshold <= after and (tier.card or tier.pack_id)]
    for tier in reached[:8]:
        program_item(won, tier, tag='reward')
        # The page's script reads these from every won item; without them its buttons could have no text.
        role = {'SP': 0, 'RP': 1, 'CP': 2}.get(tier.card['display_position'], 7) if tier.card else 0
        won[-1].attrib.update(source_name=f'Level {tier.level}', role=str(role), qaction_eligible='0',
                              market_best_buy_price='0', quick_sell_value='0')
        if tier.card is None:
            won[-1].set('position', '0')
    total = path_layout(season)[0][-1]
    program = mini_node(post, 'program', ticket_earned=min(after, total), total_tickets=total,
                        **program_fields(p, duration_days=season.duration_days, season=season))
    # 0xb70b80 finds a level's start by row number, so row 0 must be level 0 for the bar to fill.
    if season.tiers and season.tiers[0].level == 1:
        mini_node(program, 'reward_data', level=0, tickets_required=0)
    for tier in season.tiers:
        mini_node(program, 'reward_data', level=tier.level, tickets_required=tier.threshold)
    upcoming = [tier for tier in season.tiers if tier.threshold > after]
    for tier in upcoming[:8]:  # 0xbfcfff and 0xbfd238 populate only eight per-row display selectors.
        row = mini_node(program, 'xp_reward', level=tier.level, tickets_required=tier.threshold)
        extras = ET.SubElement(row, 'extra_reward')
        if tier.pack_id or tier.card is not None:
            program_item(ET.SubElement(row, 'reward'), tier)
        else:
            program_extra(extras, 'reward', tier.stubs)
    reply = mini_xml(response)
    if consume:
        save_state(state)
    return reply


def all_progress(params):
    # 0x9c3ae0 / 0xbfde90: stable program, stage and goal shape; the total is a divisor.
    profile = load_state().get('profile', {})
    content = active_title_content()
    days = content.season_path.duration_days if content.season_path else 0
    fields = program_fields(profile, duration_days=days)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    program_goal(program, fields['tickets_earned'], maximum=fields['total_program_tickets'],
                 levels=len(path_layout()[0]))
    for definition in content.programs.values():
        saved = authored_program_state(profile, definition)
        points, current = authored_program_status(definition, saved, content.missions)
        row = mini_node(response, 'program', id=definition['id'], name=definition['name'],
                        tickets_earned=points, total_program_tickets=definition['total_points'])
        authored_program_goals(row, definition, saved, content.missions, current)
    return mini_xml(response)


def update_currency(params):
    # 0xaa13d0: the server's wallet values overwrite the sent values. GUESS: currency is stubs.
    stubs = load_state().get('profile', {}).get('stubs', 0)
    return ('<response><wallet currency="%d" currency_earned="%d" currency_platform="0" currency_other="0" '
            'faction_tickets="0" client_currency_wallet_purchased="0" client_currency_wallet_earned="%d" '
            'client_faction_tickets="0" stub_cap_reached="0"/></response>' % (stubs, stubs, stubs))


def params_of(params):
    try:
        return json.loads(params or '{}')
    except ValueError:
        return {}


def arena_team_create(params):
    # Reply read by 0xdf1270: child arena_team with attribute id.
    state = load_state()
    team = params_of(params)
    team.pop('arena_team_id', None)
    team['id'] = DD_TEAM_ID
    state['arena_team'] = team
    save_state(state)
    return '<response><arena_team id="%d"/></response>' % DD_TEAM_ID


def arena_team_update(params, custom=False):
    # The game's uniform editor (arena_team.update_uniform, arena_team.update_uniform_id) and any other
    # arena_team.update_* request: keep whatever it sends with the team, so the next arena_team.view can
    # give it back. SEEN in run 85: arena_team.update_uniform sends arena_team_id, home_uniform_id,
    # away_uniform_id, uniform_favorite_colors and the twenty lists uniform_<part>_home / _away
    # (cap, jersey, sleeve, namenum, pants, helmet, sockshoes, batting_gloves, jacket, catcher_gear),
    # each "v,v,v," with a trailing comma: the very names the team reply readers 0x9a7590 / 0x9b07b0 want.
    state = load_state()
    team = state.setdefault('arena_team', {'id': DD_TEAM_ID})
    query = params_of(params)
    old_ids = (LEGACY_DD_TEAM_ID, str(LEGACY_DD_TEAM_ID))
    for k, v in query.items():
        if k in ('arena_team_id', 'id'):
            continue
        if k in ('home_uniform_id', 'away_uniform_id'):
            if v in (-1, '-1'):
                continue    # a custom uniform save only selects the side it is for
            # Only a custom editor save means "my kit" (0xbf04d7). A kit picker can
            # explicitly send Boston home, even from a client with the old team cached.
            if custom and query.get('arena_team_id') in old_ids and v in old_ids:
                v = DD_TEAM_ID
        team[k] = ','.join(str(x) for x in v) if isinstance(v, (list, tuple)) else v
    save_state(state)
    # arena_team.update_uniform_id's reply is read by 0x9b4140: <uniforms home_uniform_id= away_uniform_id=/>
    team_id = team.get('id', DD_TEAM_ID)
    return ('<response><arena_team id="%s"/><uniforms home_uniform_id="%s" away_uniform_id="%s"/></response>'
            % (team_id, team.get('home_uniform_id', team_id), team.get('away_uniform_id', team_id)))


def arena_state(params):
    # Sent by the front-end scripts (UI\\FRONTEND\\FRONTEND.PS4), which keep the reply as TEAMSTATE
    # and read [ONLINE.TEAMSTATE.CONTAINER.HASH.<NAME>] for HAS_TEAM, NEEDS_DRAFT, SEASON_LOCKED,
    # NEW_SEASON, HAS_REWARDS, ONRAMP_DONE and show_content_szn_intro. Whether CONTAINER and HASH
    # are elements of the reply or the script's words for "this node's attributes" is not known,
    # nor the letter case of the names or how true is written, so the reply carries every reading:
    # the flags as attributes in both cases on <response>, on <container><hash/> and on <hash/>.
    has_team = 1 if load_state().get('arena_team') else 0
    flags = {'HAS_TEAM': has_team, 'NEEDS_DRAFT': 0, 'SEASON_LOCKED': 0, 'NEW_SEASON': 0, 'HAS_REWARDS': 0,
             'ONRAMP_DONE': has_team, 'show_content_szn_intro': 0}
    attrs = ' '.join('%s="%d"' % (k, v) for name, v in flags.items() for k in sorted({name.upper(), name.lower()}))
    return '<response %s><container %s><hash %s/></container><hash %s/></response>' % (attrs, attrs, attrs, attrs)


# ---------------------------------------------------------------- cards and the squad
# The disc provides the Live Series pool and player identities for imported special editions.
# The account's collection is every card that has a roster player ("all") or the user's real
# collection from the inventory snapshot ("mine"). FIRST ATTEMPT, NOT YET CONFIRMED BY THE GAME:
# the meaning of team_id, roster_player_id, position and new_position in a card entry is read
# from the handlers and the front-end script (see HANDOFF) but has not been seen working.
COLLECTION = 'all'
CARD_SOURCE = 'disc'
RARITY_ID = {'Common': 0, 'Bronze': 1, 'Silver': 2, 'Gold': 3, 'Diamond': 4}
FIELD_NUMBER = {'SP': 0, 'RP': 0, 'CP': 0, 'C': 1, '1B': 2, '2B': 3, '3B': 4, 'SS': 5, 'LF': 6, 'CF': 7, 'RF': 8, 'DH': 9}
RATINGS = ['ovr', 'stamina', 'pitching_clutch', 'hits_per_bf', 'k_per_bf', 'bb_per_bf', 'hr_per_bf', 'pitch_velocity',
           'pitch_control', 'pitch_movement', 'contact_left', 'contact_right', 'power_left', 'power_right',
           'plate_vision', 'plate_discipline', 'batting_clutch', 'bunting_ability', 'drag_bunting_ability',
           'hitting_durability', 'fielding_durability', 'fielding_ability', 'arm_strength', 'arm_accuracy',
           'reaction_time', 'blocking', 'speed', 'baserunning_ability', 'baserunning_aggression']
_cards = None
_all_cards = None


def roster_tables():
    """(players by name, team index by short name) of the roster source in use."""
    folder = ROSTER_DIRS[ROSTER_SOURCE]
    d = open(os.path.join(folder, 'PLAYERS.BIN'), 'rb').read()
    data = 8 + struct.unpack_from('<I', d, 4)[0]
    count, = struct.unpack_from('<I', d, data + 22)
    rec0 = data + 30
    for shift in range(-8, 9):
        r = d[rec0 + shift:rec0 + shift + 299]
        if r[36:37].isalpha() and r[52:53].isalpha() and r[51] == 0:
            rec0 += shift
            break
    players = {}
    for i in range(count):
        r = d[rec0 + i * 299:rec0 + (i + 1) * 299]
        if len(r) < 299:
            break
        first = r[36:52].split(b'\0')[0].decode('latin-1')
        last = r[52:68].split(b'\0')[0].decode('latin-1')
        if first or last:
            players.setdefault((first + ' ' + last).strip(), {'index': i, 'player_id': struct.unpack_from('<H', r, 32)[0],
                                                               'online_id': struct.unpack_from('<I', r, 80)[0]})
    t = open(os.path.join(folder, 'ROSTERS.BIN'), 'rb').read()
    tdata = 8 + struct.unpack_from('<I', t, 4)[0]
    tcount, = struct.unpack_from('<I', t, tdata + 22)
    teams = {}
    for i in range(tcount):
        r = t[tdata + 26 + i * 95:tdata + 26 + (i + 1) * 95]
        short = r[40:44].split(b'\0')[0].decode('latin-1')
        if short and short.isalnum():
            teams.setdefault(short, struct.unpack_from('<I', r, 46)[0])
    return players, teams


DISC_ROSTER_FILES = ('disc-cards.json', 'roster-records.json', 'appearance-fields.json',
                     'pitch-table.json', 'disc-art.json')
_disc_decoder = None


def disc_decoder():
    global _disc_decoder
    if _disc_decoder is None:
        _disc_decoder = load_adjacent('roster_decode')
    return _disc_decoder


_imported_cards_module = None


def imported_cards_module():
    global _imported_cards_module
    if _imported_cards_module is None:
        _imported_cards_module = load_adjacent('card_import')
    return _imported_cards_module


def derived_roster_path(name):
    folder = os.path.join(WORK, 'disc-roster') if CARD_SOURCE == 'disc' and not LAYOUT.install else WORK
    return os.path.join(folder, name)


def prepare_disc_roster(log=None):
    from pathlib import Path
    stamp_path = Path(derived_roster_path('disc-roster-stamp.json'))
    stamp = {'schema': 3, 'base': LAYOUT.base, 'update': LAYOUT.update,
             'executables': list(LAYOUT.executables), 'roster_source': ROSTER_SOURCE}
    if UPDATE_DIR != LAYOUT.update:
        stamp['update_art'] = False
    try:
        with stamp_path.open(encoding='utf-8') as file:
            current = json.load(file)
    except (OSError, ValueError):
        current = None
    if current == stamp and all(os.path.isfile(derived_roster_path(name)) for name in DISC_ROSTER_FILES):
        return
    decoder = disc_decoder()
    datasets = decoder.server_roster(Path(ROSTER_DIRS[ROSTER_SOURCE]), [club[0] for club in MLB_TEAMS])
    datasets['disc-art.json'] = decoder.disc_art_index(
        datasets['disc-cards.json'], LAYOUT.base, UPDATE_DIR)
    for name in DISC_ROSTER_FILES:
        decoder.write_json(Path(derived_roster_path(name)), datasets[name])
    decoder.write_json(stamp_path, stamp)
    if log is not None:
        log(f'disc roster: built {len(datasets["disc-cards.json"])} cards from {ROSTER_SOURCE}')


# Manage Squad lists long, four middle, two setup, closer. The playing roster
# lists closer, two setup, four middle, long. Keep the card's own RP/CP role.
_BULLPEN_ROLE_ORDER = (7, 5, 6, 1, 2, 3, 4, 0)


def legacy_bullpen(relief):
    return sorted(relief, key=lambda c: c['display_position'] != 'CP')


def bullpen_slots(relief):
    if len(relief) != 8:
        return relief
    ranked = legacy_bullpen(relief)
    if ranked[0]['display_position'] != 'CP':
        # Showdown and capped Events can select from a low-rated pool first.
        best = max(range(8), key=lambda i: ranked[i]['ovr'])
        ranked.insert(0, ranked.pop(best))
    return [ranked[i] for i in (7, 3, 4, 5, 6, 1, 2, 0)]


def showdown_bullpen(run, relief):
    # Draft slots refer to the original selection order. Keep it only while
    # a relief pick can still replace one of those cards.
    draft = run.get('draft', [])
    picks = run.get('picks', [])
    if (isinstance(draft, list) and isinstance(picks, list)
            and any(isinstance(entry, dict) and entry.get('group') == 'relief' for entry in draft[len(picks):])):
        run['draft_relief'] = [c['item_id'] for c in relief]
    else:
        run.pop('draft_relief', None)
    run['squad']['relief'] = [c['item_id'] for c in bullpen_slots(relief)]


def migrate_bullpens(state):
    """Recognize old starter and best-squad orders without changing the roster schema."""
    records = [state, state.get('deleted_squad')]
    saved = state.get('saved_squads')
    if isinstance(saved, dict) and isinstance(saved.get('slots'), list):
        records.extend(saved['slots'])
    if isinstance(state.get('deleted_squads'), list):
        records.extend(state['deleted_squads'])
    h2h = state.get('h2h')
    events = h2h.get('events') if isinstance(h2h, dict) else None
    if isinstance(events, dict):
        records.extend(events.values())
    account = state.get('showdown', {})
    if isinstance(account, dict):
        accounts = [account, account.get('wbc'), account.get('blue_test')]
        if isinstance(account.get('authored'), dict):
            accounts.extend(account['authored'].values())
        for entry in accounts:
            if isinstance(entry, dict):
                records.extend((entry.get('run'), entry.get('roster')))
    catalogue = None
    has_bullpen = False
    for record in records:
        if not isinstance(record, dict):
            continue
        for key in ('squad', 'unlocked_squad'):
            squad = record.get(key)
            if not isinstance(squad, dict) or not isinstance(squad.get('relief'), list) or len(squad['relief']) != 8:
                continue
            has_bullpen = True
            try:
                ids = squad_ids(squad)
            except (IndexError, TypeError):
                continue
            if any(type(item) is not int for item in ids):
                continue
            if catalogue is None:
                catalogue = {card['item_id']: card for card in all_cards()}
            if any(item not in catalogue for item in ids):
                continue
            relief = [catalogue[item] for item in squad['relief']]
            if any(card['display_position'] not in ('CP', 'RP') for card in relief):
                continue
            if legacy_bullpen(relief)[0] is relief[-1]:
                continue
            # Nobody has chosen a closer if the last slot still holds the starter squad's card there and its
            # natural closer is still first, or if a best-first order (Generate) is intact. A better pitcher
            # put last by the player breaks both, so his choice stays.
            starter = state.get('disc_starter')
            starter_order = (isinstance(starter, list) and len(starter) > 21
                             and [relief[0]['uuid'], relief[-1]['uuid']] == [starter[14], starter[21]])
            best_first = (all(a['ovr'] >= b['ovr'] for a, b in zip(relief, relief[1:]))
                          and relief[-1]['ovr'] < relief[0]['ovr'])
            if starter_order:
                # Only the two ends change places. What the player did with the six between them stays.
                squad['relief'] = [c['item_id'] for c in (relief[-1], *relief[1:-1], relief[0])]
            elif best_first:
                if 'draft' in record:
                    showdown_bullpen(record, relief)
                else:
                    squad['relief'] = [c['item_id'] for c in bullpen_slots(relief)]
    # A first run carries the marker into its first save. A read with no
    # complete pen should not otherwise write progress (e.g. a refused trade).
    return has_bullpen


def choose_disc_starter(pool):
    """Pick low-rated Commons and assign them to a complete starter squad.

    Players with a picture on the disc come first: in Show 24 the lowest Commons are mostly invented
    minor leaguers without one (a blank silhouette), some without defensive ratings."""
    try:
        with open(derived_roster_path('disc-art.json'), encoding='utf-8') as file:
            pictured = {int(key) for key in json.load(file)}
    except (OSError, ValueError):
        pictured = set()
    commons = sorted((c for c in pool if c['rarity'] == 'Common' and not c.get('imported_special')),
                     key=lambda c: (c['roster_player_id'] not in pictured, c['ovr'], c['roster_player_id']))
    chosen = []
    names = set()

    def add(card):
        names.add(card['name'])
        chosen.append(card['uuid'])
        return card

    def take(position, count):
        available = [c for c in commons if c['display_position'] == position]
        selected = []
        for card in available:
            if card['name'] not in names:
                selected.append(add(card))
                if len(selected) == count:
                    return selected
        raise ValueError(f'disc starter needs {count} Common {position} players')

    fields = ('C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF')
    lineup = [take(position, 1)[0] for position in fields]
    bench = take('C', 1)
    starters = take('SP', 5)
    relief = bullpen_slots(take('CP', 1) + take('RP', 7))
    needed = set(fields) - {'C'}

    def positions(card):
        return {card['display_position'], *card['display_secondary_positions'].split(',')}

    for _ in range(3):
        available = [c for c in commons if c['is_hitter'] and c['name'] not in names]
        if not available:
            raise ValueError('disc starter needs three flexible Common bench hitters')
        card = max(available, key=lambda c: len(needed & positions(c)))
        needed.difference_update(positions(card))
        bench.append(add(card))
    if needed:
        raise ValueError('disc starter lacks Common backups for ' + ', '.join(sorted(needed)))
    dh = next((c for c in commons if c['is_hitter'] and c['name'] not in names), None)
    if dh is None:
        raise ValueError('disc starter needs a Common designated hitter')
    lineup.append(add(dh))
    lineup.sort(key=lambda c: -(c['contact_right'] + c['power_right']))
    squad = {'lineup': [[c['item_id'], 9 if c is dh else FIELD_NUMBER[c['display_position']]] for c in lineup],
             'bench': [c['item_id'] for c in bench],
             'starters': [c['item_id'] for c in starters], 'relief': [c['item_id'] for c in relief]}
    return chosen, squad


def grant_starting_stubs(state):
    """Give a new player their opening Stubs once, with the starter squad."""
    profile = state.setdefault('profile', {})
    if not profile.get('starting_stubs_granted'):
        profile['stubs'] = profile.get('stubs', 0) + STARTING_STUBS
        profile['starting_stubs_granted'] = True


def load_disc_cards():
    prepare_disc_roster()
    with open(derived_roster_path('disc-cards.json'), encoding='utf-8') as file:
        pool = sorted(json.load(file), key=lambda c: (-c['ovr'], c['name'], c['roster_player_id']))
    starter = load_state(migrate_team=False).get('disc_starter')
    if starter is None:
        starter, _ = choose_disc_starter(pool)
    starter = set(starter)
    owned = [c for c in pool if c['uuid'] in starter]
    if os.path.isdir(CATALOGUE_DIR):
        add_imported_specials(pool)
    return owned, pool


_special_records = {}
_special_art = {}
_import_picture_dir = None


def add_imported_specials(pool):
    global _special_records, _special_art, _import_picture_dir
    module = imported_cards_module()
    catalogue = module.complete_catalogue(CATALOGUE_DIR)
    if catalogue is None:
        return
    folder, site = catalogue
    pictures = module.disc_pictures(LAYOUT.base, LAYOUT.update)
    imported, _special_records, dropped = module.special_cards(
        site, pictures, disc_decoder(), ROSTER_DIRS[ROSTER_SOURCE], LAYOUT.base, LAYOUT.update,
        [team[0] for team in MLB_TEAMS], pool, FIELD_NUMBER, RARITY_ID)
    # Update filenames can identify players even when their images are suppressed.
    available = pictures if UPDATE_DIR == LAYOUT.update else module.disc_pictures(LAYOUT.base, UPDATE_DIR)
    _special_art = {card['item_id']: available[card['item_id']]
                    for card in imported if card['item_id'] in available}
    _import_picture_dir = folder / 'art' / 'img'
    converted = module.convert_cached_pictures(_import_picture_dir)
    if converted:
        print(f'imported card art: converted {converted} cached pictures to WebP')
    pool.extend(imported)
    pool.sort(key=lambda c: (-c['ovr'], c['name'], c['roster_player_id']))
    reasons = ', '.join(f'{count} {reason}' for reason, count in sorted(dropped.items()))
    print(f'imported cards: {len(imported)} matched, {sum(dropped.values())} dropped'
          + (f' ({reasons})' if reasons else ''))


def base_cards():
    """The read-only snapshot collection, best overall first."""
    global _cards, _all_cards
    if _cards is not None:
        return _cards
    if CARD_SOURCE == 'disc':
        _cards, _all_cards = load_disc_cards()
        return _cards
    _cards, _all_cards = [], []
    snap = CATALOGUE_DIR
    days = sorted(os.listdir(snap)) if os.path.isdir(snap) else []
    if not days:
        return _cards
    catalogue = sorted(json.load(open(os.path.join(snap, days[-1], 'items-mlb_card.json'), encoding='utf-8')),
                       key=lambda c: c['uuid'])
    owned = None
    inv = os.path.join(snap, days[-1], 'inventory-owned.json')
    if COLLECTION == 'mine' and os.path.exists(inv):
        owned = {r['uuid']: int(r['qty']) for r in json.load(open(inv, encoding='utf-8'))['items']['mlb_card']}
    players, teams = roster_tables()
    for n, c in enumerate(catalogue):
        player = players.get(c['name'].strip())
        if not player:
            continue
        card = dict(c, item_id=100000 + n, roster_player_id=player['player_id'],
                    # the site writes WAS where the roster has WSH; free agents (FA) stay -1,
                    # which is also the site's own number for them
                    team_id=teams.get({'WAS': 'WSH'}.get(c.get('team_short_name', ''), c.get('team_short_name', '')), -1),
                    quantity=(owned or {}).get(c['uuid'], 1))
        _all_cards.append(card)
        if owned is None or c['uuid'] in owned:
            _cards.append(card)
    _cards.sort(key=lambda c: (-c['ovr'], c['name']))
    _all_cards.sort(key=lambda c: (-c['ovr'], c['name']))
    return _cards


def cards(state=None):
    """Apply local gains and exchange spends by UUID without modifying the snapshot cache."""
    owned = base_cards()
    if state is None:
        state = load_state()
    gains = state.get('pack_shop', {}).get('gained_cards', {})
    spent = state.get('exchanges', {}).get('spent_cards', {})
    if not gains and not spent:
        return owned
    owned_by_uuid = {c['uuid']: c for c in owned}
    merged = []
    for c in _all_cards:
        card = owned_by_uuid.get(c['uuid'])
        delta = gains.get(c['uuid'], 0) - spent.get(c['uuid'], 0)
        if delta:
            quantity = (card['quantity'] if card else 0) + delta
            if quantity > 0:
                merged.append(dict(c, quantity=quantity))
        elif card is not None:
            merged.append(card)
    return merged


def all_cards():
    base_cards()
    return _all_cards


@lru_cache(maxsize=8)
def read_unlock_setting(path):
    """Hold the profile setting for the lifetime of this Play server."""
    try:
        with open(path, 'rb') as file:
            raw = file.read(4097)
        if len(raw) > 4096:
            return False
        pairs = json.loads(raw.decode('utf-8'), object_pairs_hook=tuple)
    except (OSError, ValueError, RecursionError):
        return False
    return (isinstance(pairs, tuple) and len(pairs) == 1
            and pairs[0][0] == 'unlock_all_cards' and pairs[0][1] is True)


def unlock_all_cards_enabled():
    return read_unlock_setting(os.path.join(WORK, 'unlock-all-cards.json'))


_playable_cards_cache = None


def playable_cards(state=None):
    """Overlay one copy of each edition for play, preserving earned copy counts."""
    if not unlock_all_cards_enabled():
        return cards(state)
    global _playable_cards_cache
    state = load_state() if state is None else state
    catalogue = all_cards()
    earned = cards(state)
    quantities = {row['uuid']: row['quantity'] for row in earned}
    if _playable_cards_cache is not None:
        old_catalogue, old_quantities, rows = _playable_cards_cache
        if old_catalogue is catalogue and old_quantities == quantities:
            return rows
    rows = []
    for card in catalogue:
        quantity = max(1, quantities.get(card['uuid'], 0))
        rows.append(card if card['quantity'] == quantity else dict(card, quantity=quantity))
    _playable_cards_cache = catalogue, quantities, rows
    return rows


ACTIONSHOT_DIR = os.path.join(LAYOUT.base, 'PS4', 'UI', 'ART', 'ACTIONSHOTS')
# Programme pictures on the disc are <prefix>_<TEAM>_[n_]LAST_FIRST (GUESS from the badge names)
SERIES_SHOT = {'All-Star': 'AS', 'Rookie': 'RC', 'Veteran': 'V', 'Breakout': 'B', '2nd Half Heroes': '2H', 'Postseason': 'P'}
SHOT_TEAM = {'WAS': 'WSH', 'CHW': 'CWS'}
_actionshots = None


def _shot_part(text):
    # what the game does to a roster name for a file name: drop ' , - . ` and spaces, upper case (accents: GUESS)
    import unicodedata
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    return ''.join(ch for ch in text if ch not in " '.,-`").upper()


def actionshot_handle(c):
    """The disc picture for a card: its programme picture, else LAST_FIRST, else the generic one.

    The card template draws the picture with ONLINE.UTILS.PLAYER_TEXTURE[card] (case 7 of 0xa1a970): it wants
    BOTH actionshot_handle and actionshot_id on the card element and returns no texture without them (the blank
    pictures of runs 79 to 89). With them it looks in the downloaded-texture cache (empty here) and then loads
    <handle>.TEX from the disc's PS4\\UI\\ART\\ACTIONSHOTS (0xff3540, 0x8ce4d0; 20 slots keyed by actionshot_id;
    a missing file gives ActionGeneric). Study: reports\\online\\proposals\\card-images.md."""
    global _actionshots
    if _actionshots is None:
        try:
            _actionshots = {f[:-4].upper() for f in os.listdir(ACTIONSHOT_DIR) if f.upper().endswith('.TEX')}
        except OSError:
            _actionshots = set()
    first, _, last = c['name'].strip().partition(' ')
    base = _shot_part(last) + '_' + _shot_part(first)
    prefix = SERIES_SHOT.get(c.get('series'))
    if prefix:
        team = SHOT_TEAM.get(c.get('team_short_name', ''), c.get('team_short_name', ''))
        for cand in ['%s_%s_%s' % (prefix, team, base)] + ['%s_%s_%d_%s' % (prefix, team, n, base) for n in range(1, 6)]:
            if cand in _actionshots:
                return cand
    if base in _actionshots:
        return base
    head, _, tail = c['name'].strip().rpartition(' ')          # "Michael A. Taylor" is TAYLOR_MICHAELA on the disc
    alt = _shot_part(tail) + '_' + _shot_part(head)
    # Players the disc names differently (CASTILLO_LUISM ...) are in PS4\CHARACTERS\ASSETNAMES.CSV: for those the
    # game itself swaps the handle for its asset name (0xff3540), whatever is sent here.
    return alt if alt in _actionshots else 'ACTIONGENERIC'


def card_attrs(c, *, parallels=None, **extra):
    first, _, last = c['name'].strip().partition(' ')
    a = {'id': c['item_id'], 'item_id': c['item_id'], 'uuid': c['uuid'], 'team_id': c['team_id'],
         'roster_player_id': c['roster_player_id'], 'rarity_id': RARITY_ID.get(c['rarity'], 0),
         'rank': c['ovr'], 'original_rank': c['ovr'],          # the card reader 0x9c0900 calls the overall "rank"
         'first_name': first, 'last_name': last, 'name': c['name'].strip(), 'display_position': c['display_position'],
         'series': c.get('series', ''), 'quantity': c['quantity']}
    for k in RATINGS:
        a[k] = c[k] if c.get(k) is not None else 0     # always present: the squad screen subtracts them
    # the card picture: the update package's or the website's own art (card_art()), else the disc's action shot
    art = player_art()
    fallback = 'ACTIONGENERIC' if CARD_SOURCE == 'disc' else actionshot_handle(c)
    a['actionshot_handle'], a['actionshot_id'] = art['override'].get(c['item_id'], (fallback, c['item_id']))
    if c.get('imported_special'):
        a['series_texture_name'] = c.get('series_texture_name') or ''
        a['series_year'] = c.get('series_year') or 0
        a['series_name'] = c['series']
        a['set_name'] = c.get('set_name') or ''
    a.update(extra)
    level = parallels.get(c['uuid'], 0) if parallels else 0
    if level:
        a.update(seq_level=level, has_seq=1, sequence='1/1', my_seq_order=1, total_seq=1)
    a['border_style'] = 4 if c['item_id'] in art.get('full_art_ids', ()) else 0
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    return ' '.join('%s="%s"' % (k, esc(v)) for k, v in a.items())


def pick_squad(pool=None):
    """Best card per fielding position, then bench, five starters and eight relievers."""
    pool = playable_cards() if pool is None else pool
    used = set()
    players = set()

    def take(test, count=1):
        out = []
        for c in pool:
            if len(out) == count:
                break
            player = c.get('roster_player_id') or c['name']
            if c['name'] not in used and player not in players and test(c):
                used.add(c['name'])
                players.add(player)
                out.append(c)
        return out
    lineup = []
    for pos in ('C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF'):
        lineup += take(lambda c, pos=pos: c['display_position'] == pos)
    dh = take(lambda c: c.get('is_hitter'))
    starters = take(lambda c: c['display_position'] == 'SP', 5)
    relief = take(lambda c: c['display_position'] in ('RP', 'CP'), 8)
    bench = take(lambda c: c.get('is_hitter'), 4)      # 9 + 4 + 5 + 8 = 26 players
    return lineup, dh, bench, starters, relief


# THE SAVED SQUAD (state.json "squad"): four groups named as the game names them in its substitution
# requests (table at 0x243e588: starters, lineup, bench, relief). A lineup place is [card id, position
# code]; the other groups are card ids. Made once from pick_squad(), then changed by
# arena_squad.assign_player {item_mlb_player_id, slot, type}, arena_squad.swap_player {slot_from,
# slot_to, type1, type2} and arena_squad.swap_position {slot_from, slot_to}.
# slot is the place's index from 0 within its group, in the order we list it (seen in the game 2026-12-30).
GROUPS = ('starters', 'lineup', 'bench', 'relief')


def card_by_id(item_id):
    for c in all_cards():
        if c['item_id'] == item_id:
            return c
    return None


def squad_storage_key(key='squad'):
    return 'unlocked_' + key if unlock_all_cards_enabled() else key


def active_saved_squad(state):
    return state.get(squad_storage_key()) or state.get('squad')


def squad_state(state=None):
    state = load_state() if state is None else state
    sq = active_saved_squad(state)
    if not sq:
        sq = default_squad()
        if sq['lineup'] and not unlock_all_cards_enabled():
            state['squad'] = sq
            save_state(state)
    return sq


def default_squad(pool=None, *, mini=False):
    lineup, dh, bench, starters, relief = pick_squad(pool)
    if not mini:
        relief = bullpen_slots(relief)
    order = sorted(lineup + dh, key=lambda c: -(c.get('contact_right', 0) + c.get('power_right', 0)))
    return {'lineup': [[c['item_id'], 9 if c in dh else FIELD_NUMBER.get(c['display_position'], 0)] for c in order],
            'bench': [c['item_id'] for c in bench], 'starters': [c['item_id'] for c in starters],
            'relief': [c['item_id'] for c in relief]}


def current_squad(sq=None):
    """(lineup, dh, bench, starters, relief) as card records; lineup cards carry lineup_pos and come in batting order."""
    if sq is None:
        sq = squad_state()
    lineup, dh = [], []
    for item_id, pos in sq.get('lineup', []):
        c = card_by_id(item_id)
        if c:
            (dh if pos == 9 else lineup).append(dict(c, lineup_pos=pos, lineup_ord=len(lineup) + len(dh)))
    cards_of = lambda ids: [c for c in (card_by_id(i) for i in ids) if c]
    return lineup, dh, cards_of(sq.get('bench', [])), cards_of(sq.get('starters', [])), cards_of(sq.get('relief', []))


def squad_ids(sq):
    return [e[0] for e in sq.get('lineup', [])] + sq.get('bench', []) + sq.get('starters', []) + sq.get('relief', [])


def saved_squads(state, default=None):
    return dd_squads.Squads(state, default, dd_roster_ids)


def save_squad_change(state, changed=None):
    damaged = saved_squads(state).damaged
    if changed is None:
        changed = state
    if damaged:
        changed.setdefault('saved_squads_damaged', state['saved_squads'])
        if changed is state:
            del changed['saved_squads']
    save_state(changed)
    if damaged:
        progress_file._say('DD: damaged saved squads set aside. Recovered the active lineup.')


def squad_menu(state, squad):
    squads = saved_squads(state, squad)
    rows = ET.Element('squads', active=str(squads.active), has_curr_szn_squad='0')
    for index, slot in enumerate(squads.slots):
        roster = current_squad(active_saved_squad(slot))
        everyone = [card for group in roster for card in group]
        ovr = sum(card['ovr'] for card in everyone) // max(1, len(everyone))
        mini_node(rows, 'squad', id=index, index=index, name=squads.name(index), ovr=ovr,
                  is_active=int(index == squads.active), is_season_squad=0, season_name='')
    options = ET.Element('squad_options')
    existing = ET.SubElement(options, 'existing')
    new = ET.SubElement(options, 'new')
    # The game's own numbers, read off its page: 0 best season squad, 1 best squad, 2 copy, 3 rename, 4 delete
    # (at once, without a question), 5 new season squad, 6 new squad.
    room, several = len(squads.slots) < dd_squads.LIMIT, len(squads.slots) > 1
    for number, offered in ((1, True), (2, room), (3, True), (4, several)):
        if offered:
            mini_node(existing, 'opt', type=number)
    if room:
        mini_node(new, 'opt', type=6)
    return mini_xml(rows) + mini_xml(options)


def best_fielders(pool):
    """The nine with the highest ratings together, as (card, position), or None if a position stays empty.

    A second position costs three points and loses ties (the rule of Show 21), and nobody plays where he can't."""
    players, persons = {}, {}
    for card in pool:
        if not card.get('is_hitter'):
            continue
        person = persons.setdefault(card.get('roster_player_id') or card['name'], card['name'])     # same number or same name
        others = {text.strip() for text in str(card.get('display_secondary_positions') or '').split(',')}
        for position, text in SLOT_TEXT.items():
            primary = card['display_position'] == text
            if text != 'DH' and not primary and text not in others:
                continue
            # Equal in all: rather everybody in his main position, then rather the better player in the field than at DH.
            value = card['ovr'] * 100000
            if text != 'DH':
                value += card['ovr'] + (1000 if primary else -300000)
            places = players.setdefault(person, {})
            if position not in places or value > places[position][0]:
                places[position] = value, card
    # Nine places need no more than the nine best players of each.
    needed = {name for position in SLOT_TEXT for name in sorted(
        (name for name in players if position in players[name]), key=lambda name: -players[name][position][0])[:9]}
    chosen = {0: (0, ())}
    for name in (name for name in players if name in needed):
        for filled, (total, nine) in list(chosen.items()):
            for position, (value, card) in players[name].items():
                mask = 1 << position
                if not filled & mask and total + value > chosen.get(filled | mask, (-1,))[0]:
                    chosen[filled | mask] = total + value, (*nine, (card, position))
    return chosen.get(sum(1 << position for position in SLOT_TEXT), (0, None))[1]


def manage_squad(name, params):
    """A rejected action returns the current lineup with success status. The page uses bail_screen."""
    state = load_state()
    roster = active_saved_squad(state) or default_squad(playable_cards(state))

    def best(pool):
        pool = sorted(pool, key=lambda card: -card['ovr'])
        squad = default_squad(pool)
        fielders = best_fielders(pool)
        if fielders:
            # The nine first, then pitchers and bench as in pick_squad: nobody twice, not as batter and pitcher either.
            names, players = set(), set()

            def take(count, test, group=pool):
                chosen = []
                for card in group:
                    player = card.get('roster_player_id') or card['name']
                    if len(chosen) < count and test(card) and card['name'] not in names and player not in players:
                        names.add(card['name'])
                        players.add(player)
                        chosen.append(card)
                return chosen

            take(9, lambda card: True, [card for card, _ in fielders])
            squad['lineup'] = [[card['item_id'], position] for card, position in sorted(
                fielders, key=lambda row: -(row[0].get('contact_right', 0) + row[0].get('power_right', 0)))]
            for group, picked in (('starters', take(5, lambda card: card['display_position'] == 'SP')),
                                  ('relief', bullpen_slots(take(8, lambda card: card['display_position'] in ('RP', 'CP')))),
                                  ('bench', take(4, lambda card: card.get('is_hitter')))):
                squad[group] = [card['item_id'] for card in picked]
        dd_roster_ids(squad)
        return squad

    try:
        query = json.loads(params or '{}')
        if not isinstance(query, dict) or not state.get('arena_team'):
            raise ValueError('Missing squad or team')
        if 'arena_team_id' in query and str(query.pop('arena_team_id')) != str(DD_TEAM_ID):
            raise ValueError('Unknown team')
        squads = saved_squads(state, state.get('squad') or default_squad(cards(state)))
        changed = squads.apply(state, name.split('.')[1], query, lambda: best(cards(state)),
                               lambda: (squad_storage_key(), best(playable_cards(state))))
        # A squad with a hole is still the player's: a card can be gone, or from an import this PC doesn't have.
        reply = main_lineup_reply(changed, active_saved_squad(changed))
        if not reply:
            raise ValueError('Missing lineup')
        ET.fromstring(reply)
    except (KeyError, TypeError, ValueError, ET.ParseError):
        return envelope(main_lineup_reply(state, roster) or '<response><arena_lineups/></response>'), 'squad unchanged'
    if changed != state:
        save_squad_change(state, changed)
    return envelope(reply), 'squad saved'


def _place(sq, group, slot):
    places = sq.get(group, [])
    return places if 0 <= slot < len(places) else None


def assign_squad_slot(sq, q, *, owned_ids=None):
    group = q.get('type', 'lineup')
    try:
        slot, new_id = int(q.get('slot', -1)), int(q.get('item_mlb_player_id', -1))
    except (TypeError, ValueError):
        slot, new_id = -1, -1
    places = _place(sq, group, slot)
    if places is not None and (owned_ids is None or new_id in owned_ids) and card_by_id(new_id):
        old = places[slot][0] if group == 'lineup' else places[slot]
        # a card that already sits elsewhere in the squad changes places with the one it replaces
        for g in GROUPS:
            for i, e in enumerate(sq.get(g, [])):
                if (e[0] if g == 'lineup' else e) == new_id:
                    if g == 'lineup':
                        e[0] = old
                    else:
                        sq[g][i] = old
        if group == 'lineup':
            places[slot][0] = new_id
        else:
            places[slot] = new_id
        return True
    return False


def squad_assign(params):
    from copy import deepcopy
    state = load_state()
    sq = deepcopy(squad_state(state))
    owned_ids = {c['item_id'] for c in playable_cards(state) if c['quantity'] > 0}
    if assign_squad_slot(sq, params_of(params), owned_ids=owned_ids):
        state[squad_storage_key()] = sq
        save_squad_change(state)
    return view_lineup(params)


def swap_squad_slots(sq, q):
    g1, g2 = q.get('type1', 'lineup'), q.get('type2', q.get('type1', 'lineup'))
    try:
        a, b = int(q.get('slot_from', -1)), int(q.get('slot_to', -1))
    except (TypeError, ValueError):
        a, b = -1, -1
    p1, p2 = _place(sq, g1, a), _place(sq, g2, b)
    if p1 is not None and p2 is not None:
        get = lambda g, places, i: places[i][0] if g == 'lineup' else places[i]

        def put(g, places, i, v):
            if g == 'lineup':
                places[i][0] = v
            else:
                places[i] = v
        if g1 == g2 == 'lineup' and 'type1' not in q:      # swap_position, the page with the field: two positions trade
            p1[a][1], p1[b][1] = p1[b][1], p1[a][1]
        elif g1 == g2 == 'lineup':      # swap_player, the page with the batting order: two places in it trade
            p1[a], p1[b] = p1[b], p1[a]
        else:
            x, y = get(g1, p1, a), get(g2, p2, b)
            put(g1, p1, a, y)
            put(g2, p2, b, x)
        return True
    return False


def squad_swap(params):
    from copy import deepcopy
    state = load_state()
    sq = deepcopy(squad_state(state))
    if swap_squad_slots(sq, params_of(params)):
        state[squad_storage_key()] = sq
        save_squad_change(state)
    return view_lineup(params)


def filter_inventory(params, squad=None, *, state=None, inventory=None):
    # The substitution list of Manage Squad: arena_squad.filter_inventory {"filt_pos":N,"filt_role":R,
    # "filt_type":T,"page":P,"per_page":7} (handler 0xe93fd0: <arena_cards><arena_card .../>..., each card
    # kept as ARENACARD<n>). filt_type 0 = cards whose own position is N, 1 = N among their secondary
    # positions, 2 = out of position; for pitchers (N = 0) filt_role 0 is a starter, 1 a reliever.
    # GUESS: the element's count attributes and which card attributes the list shows.
    q = params_of(params)
    num = lambda k, d: int(q.get(k, d)) if str(q.get(k, d)).lstrip('-').isdigit() else d
    pos, role, kind, page, per_page = num('filt_pos', -1), num('filt_role', -1), num('filt_type', 0), num('page', 0), max(1, num('per_page', 7))
    in_squad = set(squad_ids(squad_state() if squad is None else squad))
    code_of = lambda c: FIELD_NUMBER.get(c['display_position'], 0)
    others_of = lambda c: set(FIELD_NUMBER.get(x.strip(), -1) for x in str(c.get('display_secondary_positions') or '').split(','))
    is_pitcher = lambda c: not c.get('is_hitter')

    def wanted(c):
        if c['item_id'] in in_squad:
            return False
        if pos < 0:
            return True
        if pos == 0:                                   # a pitching place
            if not is_pitcher(c):
                return False
            starter = c['display_position'] == 'SP'
            own = role < 0 or (role == 0) == starter
            return own if kind == 0 else (False if kind == 1 else not own)
        if is_pitcher(c):
            return False
        if pos == 9:                                   # designated hitter: any hitter
            return kind == 0
        own, second = code_of(c) == pos, pos in others_of(c)
        return own if kind == 0 else (second and not own if kind == 1 else not own and not second)
    seen, pool = set(), []
    state = load_state() if state is None else state
    owned = playable_cards(state) if inventory is None else inventory     # an event passes its eligible pool
    unlocked = unlock_all_cards_enabled()
    for c in owned:
        if wanted(c) and (unlocked or c['name'] not in seen):
            seen.add(c['name'])
            pool.append(c)
    # Page numbers (study of 2026-11-19, reports\online\proposals\manage-squad-polish.md): the REQUEST's page
    # counts from 0 and is left out when the script's FILT_PAGE is negative; the REPLY's cur_page counts from 1
    # and max_page is the number of pages. The script prints both as sent, enables the arrows with
    # QCOMP[cur_page,!=,1] / QCOMP[cur_page,!=,max_page], and sets FILT_PAGE = cur_page - 1 after every reply.
    # Run 89 sent cur_page 0, so FILT_PAGE became -1 and no page could be turned.
    pages = max(1, -(-len(pool) // per_page))
    page = min(max(page, 0), pages - 1)
    chosen = pool[page * per_page:(page + 1) * per_page]
    # The run 85 crash blamed on extra attributes here was the script's IF_Q_ELSE_INT (see compare_attrs and the
    # emulator fix d61abd60), so a card may carry more than a collection card.
    # IF_Q_ELSE_INT reads REPLACEMENT.OUT_OF_SEASON as an integer even for a non-season squad.
    parallels = owned_parallel_levels(state, chosen)
    items = ''.join('<arena_card %s/>' % card_attrs(c, parallels=parallels, position=code_of(c), new_position=max(pos, 0), type_id=0, out_of_season=0,
                                                    order=page * per_page + i + 1, display_order=page * per_page + i + 1,
                                                    **compare_attrs(c, pos), **squad_card_text(c, pos), **captain_flags(c))
                    for i, c in enumerate(chosen))
    return ('<response><arena_cards count="%d" total="%d">%s</arena_cards><page_stats cur_page="%d" max_page="%d" total="%d" per_page="%d"/></response>'
            % (len(chosen), len(pool), items, page + 1, pages, len(pool), per_page))


def view_item(params):
    # The card view: inventory.view_item {"game_mode_id":6,"item_id":N} (handler 0xb22a50). It wants a
    # <player> element, read by the same all-or-nothing player parser as a squad member (0x9bf200) and
    # the looks reader, with appearance_names / attribute_names on the element itself; kept as
    # DATA_ITEM_PLAYER for the screen. Empty reply: "Starting Pitcher", 0 overall, 100 lbs, Alaska.
    q = params_of(params)
    try:
        c = card_by_id(int(q.get('item_id', -1)))
    except (TypeError, ValueError):
        c = None
    if not c:
        return None
    fields = player_fields(c)
    fields.update(position=FIELD_NUMBER.get(c['display_position'], 0),
                  role={'SP': 0, 'RP': 1, 'CP': 2}.get(c['display_position'], 7), series_id=0, remaining_time=0,
                  appearance_names='|'.join(f['name'] for f in looks_fields()), attribute_names=RATING_NAMES,
                  stat_names='ENERGY', player_appearances=player_looks(c), player_attributes=player_ratings(c),
                  player_stats='255', is_active='true', type_id=0, has_actionshot='false')
    state = load_state(migrate_team=False)
    uuid = c['uuid']
    if not any(owned['uuid'] == uuid and owned['quantity'] > 0 for owned in playable_cards(state)):
        return '<response><player %s/></response>' % card_attrs(c, **fields)
    xp = mission_count(parallel_editions(state).get(uuid), 'xp')
    level = parallel_level(xp)
    attrs = card_attrs(c, parallels={uuid: level}, seq_level=level, **fields)
    return f'<response><player {attrs}/>{parallel_item_seq(xp, level)}</response>'


def compare_attrs(c, pos):
    """What the Manage Squad comparison panel reads from a card besides the ratings.

    The screen's script (FRONTEND.PS4) computes, for the card in the squad (stash ORIGINAL) and the card
    under the cursor (REPLACEMENT), things like
        [ONLINE.IF_Q_ELSE_INT[ONLINE.QCOMP[ONLINE.ORIGINAL.IS_OOP,==,1],ONLINE.ORIGINAL.OOP_ARM_ACCURACY,ONLINE.ORIGINAL.ARM_ACCURACY]]
        [ONLINE.SUBINT[ONLINE.ORIGINAL.CONTACT_LEFT,ONLINE.REPLACEMENT.CONTACT_LEFT]]
    and its arithmetic reads a missing operand as a handle: runs 85 and 86 crashed in 0xa3caf0 (cases
    0xc-0xf, the integer operations) as soon as the substitution list was drawn, because is_oop and the
    oop_ values were missing. is_oop is compared with the number 1."""
    own = FIELD_NUMBER.get(c['display_position'], 0)
    others = set(FIELD_NUMBER.get(x.strip(), -1) for x in str(c.get('display_secondary_positions') or '').split(','))
    oop = 0 if (pos in (own, 9) or pos in others or pos < 0 or (own == 0 and pos == 0)) else 1
    val = lambda k: int(c.get(k) or 0)
    worse = lambda k: val(k) * 6 // 10 if oop else val(k)          # GUESS at the out-of-position penalty
    return {'is_oop': oop, 'oop_arm_accuracy': worse('arm_accuracy'), 'oop_blocking': worse('blocking'),
            'oop_fielding_ability': worse('fielding_ability'), 'oop_reaction_time': worse('reaction_time'),
            'role': {'SP': 0, 'RP': 1, 'CP': 2}.get(c['display_position'], 7)}


SLOT_TEXT = {1: 'C', 2: '1B', 3: '2B', 4: '3B', 5: 'SS', 6: 'LF', 7: 'CF', 8: 'RF', 9: 'DH'}
POSAMT_ORDER = ('SP', 'RP', 'CP', 'C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF', 'DH')


def squad_card_text(c, slot_pos):
    """Text forms the Manage Squad script prints and the client's card routine 0x9e1fa0 reads.

    Only for arena_squad.filter_inventory cards and arena_squad.view_lineup positions. The script prints
    throw_hand / bat_hand raw ("Throws: R"), so they are LETTERS here, while the card view (inventory.view_item,
    0xb22a50) wants numbers and makes the letters itself. display_new_position is what the tabs print
    ("LF" / "Secondary LF"): its absence was the "0" / "Secondary 0" of run 89. sec_positions is a list of
    position codes the card routine uses for is_2nd and the out-of-position penalty."""
    a = {'throw_hand': c.get('throw_hand') if c.get('throw_hand') in ('L', 'R') else 'R',
         'bat_hand': c.get('bat_hand') if c.get('bat_hand') in ('L', 'R', 'S') else 'R',
         'display_new_position': SLOT_TEXT.get(slot_pos, c['display_position'])}
    sec = [FIELD_NUMBER[x.strip()] for x in str(c.get('display_secondary_positions') or '').split(',')
           if FIELD_NUMBER.get(x.strip(), 0) > 0]
    if sec:                                            # left out rather than sent empty
        a['sec_positions'] = ','.join(str(x) for x in sec)
    return a


def rarity_counts(params, squad=None, team=None, *, inventory=None):
    # arena_squad.rarity_counts (0xe964c0 keeps the whole reply as RARITY_COUNTS; the shape is the script's).
    # COUNTS.POSITION[POSAMTIDX].RARITY[0..4].AMOUNT (common ... diamond): the script sets POSAMTIDX 0 for a
    # starter's place, 1 for a reliever's, FILT_POS + 2 (3..11) for C ... DH; index 2 is taken to be the
    # closers (INFERENCE: the game's usual order SP, RP, CP, C ... DH). SQUADS: active (from 0),
    # has_curr_szn_squad, SQUAD rows with name, ovr, is_active, is_season_squad, season_name.
    # SQUAD_OPTIONS.EXISTING / NEW must both exist: an IF_Q_ELSE_INT reads OPT.VCOUNT of both.
    # Only regular DD has named slots. The other modes supply a roster and keep their own single row.
    rows = []
    pool = playable_cards() if inventory is None else inventory
    for i, pos in enumerate(POSAMT_ORDER):
        amounts = [0] * 5
        for c in pool:
            if (c.get('is_hitter') if pos == 'DH' else c['display_position'] == pos):
                amounts[RARITY_ID.get(c['rarity'], 0)] += 1
        rows.append('<position id="%d">%s</position>' % (i, ''.join('<rarity id="%d" amount="%d"/>' % (k, n) for k, n in enumerate(amounts))))
    if squad is None and team is None:
        query = params_of(params)
        state = load_state()
        if (isinstance(query, dict) and str(query.get('squad_type', 0)) == '0'
                and not mini_scoped(query) and 'mini_squad_id' not in query):
            return '<response><counts>%s</counts>%s</response>' % (
                ''.join(rows), squad_menu(state, squad_state(state)))
        team = state.get('arena_team', {})
    elif team is None:
        team = load_state().get('arena_team', {})
    everyone = [c for group in current_squad(squad) for c in group]
    ovr = sum(c['ovr'] for c in everyone) // max(1, len(everyone))
    return ('<response><counts>%s</counts><squads active="0" has_curr_szn_squad="0">'
            '<squad id="0" name="%s" ovr="%d" is_active="1" is_season_squad="0" season_name=""/></squads>'
            '<squad_options><existing/><new/></squad_options></response>' %
            (''.join(rows), team.get('name', 'Squad 1') if squad is None else escape_mini_attr(team.get('name', 'Squad 1')), ovr))


def squad_ratings(hitters, pitchers):
    # The squad header ("Squad Attributes": Contact, Power, Speed, Defense, Pitching) prints LINEUPS.STATS.CON / PWR /
    # SPD / DEF / PIT as sent; without them run 93 showed stray numbers. Averages of the squad's own ratings (our
    # choice of formula). The sixth number, "Rating Mod", reads a value not yet named.
    avg = lambda cs, *keys: int(sum(sum(c.get(k) or 0 for k in keys) / len(keys) for c in cs) / max(1, len(cs)))
    return dict(con=avg(hitters, 'contact_left', 'contact_right'), pwr=avg(hitters, 'power_left', 'power_right'),
                spd=avg(hitters, 'speed'), def_=avg(hitters, 'fielding_ability'), pit=avg(pitchers, 'ovr'))


def squad_stats(hitters, pitchers):
    ratings = squad_ratings(hitters, pitchers)
    return 'con="{con}" pwr="{pwr}" spd="{spd}" def="{def_}" pit="{pit}"'.format(**ratings)


def view_lineup(params):
    return main_lineup_reply(load_state())


def main_lineup_reply(state, saved=None):
    squad = current_squad(saved)
    slots = saved_squads(state)
    return lineup_reply(squad, {'name': slots.name(slots.active)}, captains=captain_report(squad, state),
                        parallels=owned_parallel_levels(state))


def lineup_reply(squad, team, *, mini=False, captains=None, parallels=None, partial=False):
    lineup, dh, bench, starters, relief = squad
    if not lineup and not partial:
        return None
    order = sorted(lineup + dh, key=lambda c: c.get('lineup_ord', 0))

    def rows(cards, group):
        # Battle Royale prints display_hand directly for the selected roster group.
        hand_field = 'throw_hand' if group in ('starters', 'relief') else 'bat_hand'
        result = []
        for i, card in enumerate(cards, 1):
            position = FIELD_NUMBER.get(card['display_position'], 0)
            slot = card.get('lineup_pos', 0)
            card_text = squad_card_text(card, slot)
            result.append('<position %s/>' % card_attrs(
                {k: v for k, v in card.items() if not k.startswith('lineup_')},
                parallels=parallels, new_rank=card['ovr'],  # Manage Squad column and OVR graph
                position=position, new_position=slot, order=i, display_order=i, group=group,
                display_hand=card_text[hand_field], **compare_attrs(card, card.get('lineup_pos', position)),
                **card_text, **captain_flags(card, captains)))
        return ''.join(result)

    everyone = lineup + dh + bench + starters + relief
    picked = captain_ids(captains)
    ovr = sum(c['ovr'] for c in everyone) // max(1, len(everyone))
    # curr_season_eligible picks the gold "Eligible" label instead of the red "Season ^d0^ Ineligible"; both print
    # season.short_name (run 90 showed "Season 925261104" without it). Study: proposals\home-screen.md section 5.
    # Show 24's Manage Squad reads LINEUPS.num_wild_cards and wild_cards_used (season wild-card slots, none yet).
    inner = ('<arena_lineups name="%s" is_dd="1" is_season_squad="0" has_ineligible_set="0" has_dh="%d" capt_pos="%d" capt_pit="%d" '
             'num_wild_cards="0" wild_cards_used="0" curr_season_eligible="1">'
             '<season name="Season 1" short_name="1"/><stats ovr="%d" %s/><lineup>%s</lineup><bench>%s</bench><starters>%s</starters><relief>%s</relief>'
             '</arena_lineups>' % (escape_mini_attr(team.get('name', 'Squad 1')),
                                   int(bool(dh) or not partial), picked['position'], picked['pitcher'], ovr,
                                   squad_stats(lineup + dh, starters + relief), rows(order, 'lineup'), rows(bench, 'bench'),
                                   rows(starters, 'starters'), rows(relief, 'relief')))
    if mini:
        inner = inner.replace(' curr_season_eligible="1">', ' curr_season_eligible="1" ovr_limit="99">', 1)
    return '<response>%s</response>' % inner


# ---------------------------------------------------------------- Captains
# Study: reports\online\proposals\captains.md. The client side is all requests and UI script:
#   arena_captains.info {is_pitcher, squad_type}   (0xe96c20)  -> CAPTINFO.CAPTAINS.CAPTAIN[i] (Manage Squad, Captains tab)
#   arena_captains.info2 {captain_id}              (0xb23f90)  -> CAPT, the Captain tab of the card view
#   arena_squad.assign_captain {squad_type, item_mlb_player_id = CAPTCARD.id or REPLACEMENT.id}  (0xe96fd0)
#   arena_squad.view_lineup arena_lineups@capt_pos / @capt_pit and arena_team.view arena_team@capt_pos / @capt_pit
#   (0x9d3fa0 parses both per side into the online logic object).
# The site catalogue has no captain rules, so the theme, tiers and boosts below are LOCAL CHOICES: a captain
# boosts the players of his own division, hitting captains the nine hitters of the lineup, pitching captains
# the thirteen pitchers of the staff; more qualifying players reach a higher tier. Boosts are applied by the
# server to the ratings the game plays with (arena_team.view player_attributes).
CAPTAIN_SERIES = 'Captain'
CAPTAIN_LISTS = True        # False: arena_captains.info / info2 answer empty again (the old replies), e.g. if the tab crashes
CAPTAIN_TIERS = {'position': (3, 5, 7), 'pitcher': (4, 7, 10)}     # qualifying players for tiers 1, 2, 3
CAPTAIN_BOOST = (3, 6, 10)                                          # rating points per tier
CAPTAIN_ATTRS = {'position': (('contact_left', 'Contact L'), ('contact_right', 'Contact R'),
                              ('power_left', 'Power L'), ('power_right', 'Power R')),
                 'pitcher': (('hits_per_bf', 'H/9'), ('k_per_bf', 'K/9'), ('bb_per_bf', 'BB/9'),
                             ('pitching_clutch', 'Clutch'))}
CAPTAIN_RATING_CAP = 125
# disc_pitch[6:12] holds stamina, clutch, H/9, HR/9, K/9, BB/9 (same order as the non-disc pitcher block)
CAPTAIN_DISC_PITCH = {'pitching_clutch': 7, 'hits_per_bf': 8, 'hr_per_bf': 9, 'k_per_bf': 10, 'bb_per_bf': 11}
CAPTAIN_DIVISIONS = {'AL East': ('BAL', 'BOS', 'NYY', 'TB', 'TOR'), 'AL Central': ('CHW', 'CWS', 'CLE', 'DET', 'KC', 'MIN'),
                     'AL West': ('HOU', 'LAA', 'OAK', 'SEA', 'TEX'), 'NL East': ('ATL', 'MIA', 'NYM', 'PHI', 'WAS', 'WSH'),
                     'NL Central': ('CHC', 'CIN', 'MIL', 'PIT', 'STL'), 'NL West': ('ARI', 'AZ', 'COL', 'LAD', 'SD', 'SF')}
CAPTAIN_DIVISION_OF = {team: name for name, teams in CAPTAIN_DIVISIONS.items() for team in teams}


def is_captain_card(c):
    return bool(c) and c.get('series') == CAPTAIN_SERIES


def captain_kind(c):
    return 'position' if c.get('is_hitter') else 'pitcher'


def captain_theme(c):
    return CAPTAIN_DIVISION_OF.get(c.get('team_short_name') or '')


def captain_description(c):
    kind, theme = captain_kind(c), captain_theme(c) or 'his division'
    group = 'hitters in your lineup' if kind == 'position' else 'pitchers on your staff'
    attrs = ', '.join(label for _, label in CAPTAIN_ATTRS[kind])
    tiers = '; '.join(f'Tier {i + 1}: {need} {theme} players, +{CAPTAIN_BOOST[i]}'
                      for i, need in enumerate(CAPTAIN_TIERS[kind]))
    return f'{"Hitting" if kind == "position" else "Pitching"} Captain. Boosts {attrs} of {theme} {group}. {tiers}.'


def captain_assignments(state=None):
    """{'position': card or None, 'pitcher': card or None} for the main squad; stale picks drop out."""
    state = load_state() if state is None else state
    saved = state.get(squad_storage_key('captains'), state.get('captains'))
    if not isinstance(saved, dict):
        saved = {}
    owned = {c['item_id']: c for c in playable_cards(state) if c['quantity'] > 0}
    picks = {}
    for kind in ('position', 'pitcher'):
        c = owned.get(saved.get(kind))
        picks[kind] = c if is_captain_card(c) and captain_kind(c) == kind else None
    return picks


def captain_side(squad, kind):
    lineup, dh, bench, starters, relief = squad
    return lineup + dh if kind == 'position' else starters + relief


def captain_status(c, squad):
    """How far captain c gets with this squad: qualifying ids, count, tier and whether he is in the squad."""
    kind, theme = captain_kind(c), captain_theme(c)
    side = captain_side(squad, kind)
    in_squad = any(m['item_id'] == c['item_id'] for group in squad for m in group)
    qualifying = [m['item_id'] for m in side if theme and captain_theme(m) == theme]
    count = len(qualifying) + (0 if c['item_id'] in qualifying else 1)     # the captain counts once
    tier = sum(count >= need for need in CAPTAIN_TIERS[kind])
    return {'kind': kind, 'theme': theme, 'qualifying': qualifying, 'count': count, 'tier': tier,
            'in_squad': in_squad, 'boost': CAPTAIN_BOOST[tier - 1] if tier else 0}


def captain_report(squad=None, state=None):
    """Active captains of the main squad: {kind: (card, status)}; a captain outside the squad gives no boost."""
    state = load_state() if state is None else state
    squad = current_squad(active_saved_squad(state)) if squad is None else squad
    report = {}
    for kind, c in captain_assignments(state).items():
        if c is not None:
            report[kind] = (c, captain_status(c, squad))
    return report


def captain_boosts(report):
    """{item_id: {rating: points}} for the players an active captain boosts."""
    boosts = {}
    for kind, (c, status) in (report or {}).items():
        if status['in_squad'] and status['tier']:
            for item_id in status['qualifying']:
                for key, _ in CAPTAIN_ATTRS[kind]:
                    boosts.setdefault(item_id, {})[key] = boosts.get(item_id, {}).get(key, 0) + status['boost']
    return boosts


def boosted_card(c, boost):
    """A copy of card c with captain points added to the ratings the game plays with."""
    if not boost:
        return c
    c = dict(c)
    native = list(c['disc_pitch']) if c.get('disc_pitch') is not None else None
    for key, points in boost.items():
        c[key] = min(CAPTAIN_RATING_CAP, int(c.get(key) or 0) + points)
        if native is not None and key in CAPTAIN_DISC_PITCH and len(native) > CAPTAIN_DISC_PITCH[key]:
            index = CAPTAIN_DISC_PITCH[key]
            native[index] = min(CAPTAIN_RATING_CAP, int(native[index] or 0) + points)
    if native is not None:
        c['disc_pitch'] = native
    return c


def captain_flags(c, report=None):
    """Card attributes for captain state. Empty for a card that is neither a captain nor boosted, so those rows
    stay exactly as before. captain = the card is a Captain card; captained = an active captain boosts it."""
    flags = {}
    if is_captain_card(c):
        flags.update(captain=1, cpt_name=f'{captain_theme(c) or "Captain"}', cpt_texture='')
    if c['item_id'] in captain_boosts(report):
        flags['captained'] = 1
    return flags


def captain_ids(report):
    pick = lambda kind: (report or {}).get(kind, (None,))[0]
    return {kind: pick(kind)['item_id'] if pick(kind) else 0 for kind in ('position', 'pitcher')}


def captain_tiers_xml(kind, status):
    # CaptainTierBoosts reads req_str[0] (UI hash 0xdf011103) for each tier's fraction and checkbox.
    # The checkbox marks a met requirement, including in an unassigned Captain's preview.
    count = status['count']
    tiers = ''.join(
        '<attr_boosts tier="%d" required="%d" boost="%d" is_active="%d">%s'
        '<req_str progress="%d" desc="%d" active="%d"/></attr_boosts>'
        % (i + 1, need, CAPTAIN_BOOST[i], int(status['tier'] == i + 1),
           ''.join('<attr_boost name="%s" value="%d"/>' % (label, CAPTAIN_BOOST[i]) for _, label in CAPTAIN_ATTRS[kind]),
           count, need, int(count >= need))
        for i, need in enumerate(CAPTAIN_TIERS[kind]))
    current = ''.join('<attr_boost name="%s" value="%d"/>' % (label, status['boost'] if status['tier'] else -1)
                      for _, label in CAPTAIN_ATTRS[kind])
    return '<boost_tiers>%s</boost_tiers><boosts>%s</boosts>' % (tiers, current)


def captain_row(tag, c, status, active, *, parallels=None):
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    kind = status['kind']
    pos = FIELD_NUMBER.get(c['display_position'], 0)
    attrs = card_attrs(c, parallels=parallels, type_id=0, position=pos, new_position=pos, is_live_set=0, captain=1, captained=0,
                       cpt_name=status['theme'] or 'Captain', cpt_texture='', is_active=int(active),
                       cur_boost=status['tier'], in_squad=int(status['in_squad']), is_pitcher=int(kind == 'pitcher'),
                       qualifying=status['count'], required=CAPTAIN_TIERS[kind][min(status['tier'], 2)],
                       boost=status['boost'], captain_type='Hitting' if kind == 'position' else 'Pitching',
                       has_rank_change=0, has_matchup=0, has_augment=0, seq_level=0,
                       **compare_attrs(c, pos), **squad_card_text(c, pos))
    return '<%s %s desc="%s">%s</%s>' % (tag, attrs, esc(captain_description(c)), captain_tiers_xml(kind, status), tag)


def captains_info(params):
    """arena_captains.info: the owned Captain cards of one kind for the Captains tab of Manage Squad."""
    q = params_of(params)
    if not isinstance(q, dict) or str(q.get('squad_type', 0)) != '0':
        return None
    kind = 'pitcher' if str(q.get('is_pitcher', 0)) == '1' else 'position'
    state = load_state()
    squad = current_squad(active_saved_squad(state))
    picked = captain_ids(captain_report(squad, state))[kind]
    seen, rows = set(), []
    owned = playable_cards(state)
    parallels = owned_parallel_levels(state, owned)
    for c in owned:
        if c['quantity'] > 0 and is_captain_card(c) and captain_kind(c) == kind and c['item_id'] not in seen:
            seen.add(c['item_id'])
            rows.append(captain_row('captain', c, captain_status(c, squad), c['item_id'] == picked,
                                    parallels=parallels))
    return '<response><captains>%s</captains></response>' % ''.join(rows) if rows else None


def captains_info2(params):
    """arena_captains.info2 {captain_id}: the Captain tab of the card view; nothing for other cards (as before)."""
    q = params_of(params)
    try:
        c = card_by_id(int(q.get('captain_id', -1)))
    except (AttributeError, TypeError, ValueError):
        c = None
    if not is_captain_card(c):
        return None
    state = load_state()
    squad = current_squad(active_saved_squad(state))
    picked = captain_ids(captain_report(squad, state))[captain_kind(c)]
    return '<response>%s</response>' % captain_row('captain', c, captain_status(c, squad), c['item_id'] == picked,
                                                     parallels=owned_parallel_levels(state))


def assign_captain(params):
    """arena_squad.assign_captain {squad_type, item_mlb_player_id}: assigns the card as captain of its kind;
    sending the current captain again unassigns him (the menu offers Assign / Unassign on the same card)."""
    q = params_of(params)
    if not isinstance(q, dict) or str(q.get('squad_type', 0)) != '0':
        return envelope(status=1, message='Captains can be set for the main squad only.'), 'refused'
    try:
        item_id = int(q.get('item_mlb_player_id', -1))
    except (TypeError, ValueError):
        item_id = -1
    state = load_state()
    picks = captain_assignments(state)
    saved = {kind: c['item_id'] if c else 0 for kind, c in picks.items()}
    if item_id <= 0:
        saved = {'position': 0, 'pitcher': 0}
    else:
        c = next((x for x in playable_cards(state) if x['item_id'] == item_id and x['quantity'] > 0), None)
        if not is_captain_card(c):
            return envelope(status=1, message='That card is not one of your Captains.'), 'refused'
        kind = captain_kind(c)
        saved[kind] = 0 if saved[kind] == item_id else item_id
    state[squad_storage_key('captains')] = saved
    save_squad_change(state)
    return envelope(view_lineup(params) or '<response/>'), 'made'


def captain_reply(name, params):
    if name.startswith('arena_captains.') and not CAPTAIN_LISTS:
        return None
    if name == 'arena_captains.info':
        inner = captains_info(params)
    elif name == 'arena_captains.info2':
        inner = captains_info2(params)
    elif name == 'arena_squad.assign_captain':
        return assign_captain(params)
    else:
        return None
    return (envelope(inner), 'made') if inner else None


def loading_captains(report):
    """captains_home / captains_away content for one side (the Captain_Boost_Panel of the loading screen)."""
    attrs, children = {}, []
    for kind, role in (('pitcher', 'pitcher'), ('position', 'position')):
        c, status = (report or {}).get(kind, (None, None))
        active = c is not None and status['in_squad']
        attrs['has_' + role] = int(active)
        if active:
            name = c['name'].strip().replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
            values = ''.join('<attr_boost name="%s" value="%d"/>' % (label, status['boost'] if status['tier'] else -1)
                             for _, label in CAPTAIN_ATTRS[kind])
            children.append(f'<{role} name="{name}" boost="{status["tier"]}"><boosts>{values}</boosts></{role}>')
        else:
            children.append(f'<{role} name="" boost="0"><boosts>' + '<attr_boost name="" value="-1"/>' * 4
                            + f'</boosts></{role}>')
    return attrs, ''.join(children)


# ---------------------------------------------------------------- Showdown
# Wire layouts and handler offsets: reports/online/proposals/showdown.md.
from contextvars import ContextVar

SHOWDOWN_RAID_ID = 7001
# The Blue Test is a diagnostic chase with no prizes. It stays off the select screen unless
# SHOW24_SHOWDOWN_BLUE_TEST=1 is set for a test session.
SHOWDOWN_BLUE_TEST = os.environ.get('SHOW24_SHOWDOWN_BLUE_TEST') == '1'
SHOWDOWN_BLUE_RAID_ID = 7002
SHOWDOWN_WBC_RAID_ID = 7003
SHOWDOWN_NAME = 'STARTER'
SHOWDOWN_DESCRIPTION = ('Draft a squad, win short rallies, and earn upgrades for the final score chase. '
                        'This introduction takes its inspiration from the 2022 Cy Young winners, '
                        'Justin Verlander and Sandy Alcantara.')
SHOWDOWN_FEE = 0
SHOWDOWN_CAPTION_ART_BASE = 521150  # Texture IDs of the captioned covers (showdown_caption_art).
SHOWDOWN_UPGRADES = True
SHOWDOWN_CHOICES = 4
SHOWDOWN_ROUNDS = (
    ('lineup', ('C',)),
    ('lineup', ('SS',)),
    ('starters', ('SP',)),
    ('relief', ('RP', 'CP')),
    ('lineup', ('CF',)),
    ('lineup', ('1B',)),
    ('lineup', ('2B',)),
    ('lineup', ('RF',)),
    ('perk', ()),
    ('perk', ()),
)
# Authored drafts may use any of these rounds, up to the retail 11. The DH round
# offers hitters passed over in the earlier rounds (see showdown_returning_offers).
SHOWDOWN_MAX_ROUNDS = 11
SHOWDOWN_ROUND_SLOTS = frozenset(SHOWDOWN_ROUNDS) | {
    ('lineup', ('3B',)), ('lineup', ('LF',)), ('lineup', ('DH',))}
SHOWDOWN_MAX_FEE = 100000


class ShowdownMoment(NamedTuple):
    identifier: int
    kind: int
    name: str
    art: str
    opponent: int
    cpu_score: int
    outs: int
    banked_runs: int
    difficulty: str
    ends_run_on_loss: bool
    stubs: int = 0
    xp: int = 0
    batter_upgrade: bool = False
    perk_rarity: str | None = None
    second_base: int | None = None
    # Since r16: a hitter-pick tier replaces batter_upgrade, and base_runners
    # (batting slots on first, second and third, or -1) replaces second_base.
    hitter_pick: str | None = None
    hitter_club: int | None = None
    base_runners: list | None = None


# Saved runs pin the definition they started with, so both node forms load.
SHOWDOWN_LEGACY_NODE_FIELDS = frozenset(ShowdownMoment._fields) - {'hitter_pick', 'hitter_club', 'base_runners'}
SHOWDOWN_NODE_FIELDS = frozenset(ShowdownMoment._fields) - {'batter_upgrade', 'second_base'}
SHOWDOWN_MAX_TILES = 7
SHOWDOWN_MAX_BANKED_RUNS = 13
# Hitter-pick tiers, each followed by its fallbacks when the local pool
# cannot fill a round. A club tier offers that club's Diamond hitters.
SHOWDOWN_HITTER_TIERS = {
    'gold_live': ('gold_live', 'diamond_live'),
    'diamond_live': ('diamond_live', 'gold_live'),
    'diamond_team_90': ('diamond_team_90', 'diamond_team', 'diamond_live'),
}


# Locally authored score chases. Types 3 and 4 use the native Showdown outs
# evaluator without depending on an unverified ordinary-Moments stat binder.
SHOWDOWN_DIFFICULTIES = ('Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend')
GAME_DIFFICULTIES = ('Beginner', 'Dynamic', 'Amateur', 'Minors', *SHOWDOWN_DIFFICULTIES)  # the game's own numbers
SHOWDOWN_LEGACY_MOMENTS = (
    ShowdownMoment(7101, 3, 'Opening Rally', 'MOM_STARTERPROGRAM_BKG', 0, 0, 3, 1,
                   difficulty='Rookie', ends_run_on_loss=True),
    ShowdownMoment(7102, 3, 'One Run Down', 'MOM_STARTERPROGRAM_BKG', 1, 1, 3, 1,
                   difficulty='Rookie', ends_run_on_loss=True),
    ShowdownMoment(7103, 3, 'Keep the Rally Going', 'MOM_STARTERPROGRAM_BKG', 2, 2, 6, 1,
                   difficulty='Rookie', ends_run_on_loss=True),
    ShowdownMoment(7104, 4, 'Final Showdown', 'BKG_SHOWDOWN_BOSS', 0, 4, 9, 0,
                   difficulty='Rookie', ends_run_on_loss=True, stubs=300, xp=500),
)
SHOWDOWN_NINTH_INNING_MOMENTS = (
    SHOWDOWN_LEGACY_MOMENTS[0]._replace(stubs=100, batter_upgrade=True, perk_rarity='Diamond'),
    SHOWDOWN_LEGACY_MOMENTS[1]._replace(stubs=75, batter_upgrade=True, perk_rarity='Gold'),
    SHOWDOWN_LEGACY_MOMENTS[3],
)
SHOWDOWN_MOMENTS = (
    SHOWDOWN_NINTH_INNING_MOMENTS[0]._replace(second_base=8),
    SHOWDOWN_NINTH_INNING_MOMENTS[1]._replace(second_base=8),
    SHOWDOWN_NINTH_INNING_MOMENTS[-1],
)
# The client recap asks for the previous tile after a nonterminal attempt.
# Keep that position backed by a valid, settled mission on every diagnostic.
SHOWDOWN_BLUE_RECAP = SHOWDOWN_NINTH_INNING_MOMENTS[0]._replace(
    identifier=7190, name='Recap marker', stubs=0, banked_runs=0,
    batter_upgrade=False, perk_rarity=None, ends_run_on_loss=False)
SHOWDOWN_BLUE_CASES = (
    # Batting WINS has no valid enum. Keep T0 on the same in-play run stat as T1.
    (0, 'R', 'team'),
    (1, 'R', 'team'),
    (2, 'R', 'leadoff'),
    (3, None, None),  # Known raid-outs control, with the shipped start situation.
)
SHOWDOWN_BLUE_MOMENTS = tuple(
    SHOWDOWN_BLUE_RECAP._replace(
        identifier=7191 + i, kind=kind,
        name=f'Blue Test {i + 1}/4 - T{kind} {field or "raid outs"}'
             + (' (leadoff)' if actor == 'leadoff' else ''))
    for i, (kind, field, actor) in enumerate(SHOWDOWN_BLUE_CASES)
)
# CRaidProgressView_StashRaidData (0xc83e6f) requires a type-4
# mission to populate the final panel even when the run is diagnostic.
SHOWDOWN_BLUE_FINAL = SHOWDOWN_MOMENTS[-1]._replace(
    identifier=7195, name='Final panel reference (locked)', stubs=0, xp=0)
# Local XML name with the exact hash the native Rewards reader compares
# at 0xa60952. The client sums it for completed moments at 0xa65faf.
SHOWDOWN_RUNS_ATTR = 'boss_runs3_mdORt'
# The native situation request has no team or mission identifiers. The
# asyncio service connection scopes it to the current Showdown screen flow.
SHOWDOWN_SITUATION_RUN = ContextVar('showdown_situation_run', default=None)
SHOWDOWN_OPPONENT = ContextVar('showdown_opponent', default=None)
SHOWDOWN_BLUE_GAME = ContextVar('showdown_blue_game', default=False)


class ShowdownRefusal(ValueError):
    pass


def validate_showdown_content(rows, programs, moments, revision, invalid, *, multiple=False):
    if not isinstance(rows, list) or not rows or (not multiple and len(rows) != 1):
        raise invalid('showdowns.json needs authored raids')
    raids = {}
    used = set(moments) | {node.identifier for node in (*SHOWDOWN_LEGACY_MOMENTS, *showdown_blue_order(0))}
    fields = {'id', 'name', 'description', 'cover', 'rounds', 'boss_roster_id', 'program_credit', 'moments'}
    for row in rows:
        # Since r20 a raid can name its Stubs entry fee.
        expected = fields | {'entry_fee'} if isinstance(row, dict) and 'entry_fee' in row else fields
        if (not content_record(row, expected) or not content_positive(row['id'])
                or row['id'] in raids or row['id'] in (SHOWDOWN_RAID_ID, SHOWDOWN_BLUE_RAID_ID)):
            raise invalid('showdowns.json needs complete fields and unique authored raid ids')
        if 'entry_fee' in row and (type(row['entry_fee']) is not int or not 0 <= row['entry_fee'] <= SHOWDOWN_MAX_FEE):
            raise invalid(f'showdowns.json entry fee must be 0 to {SHOWDOWN_MAX_FEE} Stubs')
        validate_showdown_definition(row, used, invalid)
        only_program = 732001 if row['id'] == SHOWDOWN_WBC_RAID_ID else None
        validate_linked_credit(row['program_credit'], programs, invalid, 'showdowns.json', only_program=only_program)
        raids[row['id']] = dict(row, revision=revision)
    if SHOWDOWN_WBC_RAID_ID not in raids:
        raise invalid('showdowns.json needs WBC raid id 7003')
    return raids


def validate_showdown_definition(row, used, invalid):
    if (not all(content_text(row[field]) for field in ('name', 'description'))
            or not isinstance(row['cover'], str) or not re.fullmatch(r'[A-Z0-9_]+', row['cover'])):
        raise invalid('showdowns.json needs XML-safe text and a bare cover texture key')
    if not content_positive(row['boss_roster_id']):
        raise invalid('showdowns.json needs a positive boss roster id')
    rounds = row['rounds']
    if not isinstance(rounds, list) or not 1 <= len(rounds) <= SHOWDOWN_MAX_ROUNDS:
        raise invalid(f'showdowns.json needs one to {SHOWDOWN_MAX_ROUNDS} draft rounds')
    for entry in rounds:
        if (not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str)
                or not isinstance(entry[1], list) or any(not isinstance(pos, str) for pos in entry[1])
                or (entry[0], tuple(entry[1])) not in SHOWDOWN_ROUND_SLOTS):
            raise invalid('showdowns.json draft round must use a supported roster or perk slot')
    slots = [tuple(positions) for group, positions in rounds if group == 'lineup']
    if len(slots) != len(set(slots)) or sum(group == 'perk' for group, _ in rounds) > 2:
        raise invalid('showdowns.json draft fills each lineup slot once and has at most two perk rounds')
    nodes = row['moments']
    # The native final panel needs a type-4 node at the end of every track.
    if not isinstance(nodes, list) or not 2 <= len(nodes) <= SHOWDOWN_MAX_TILES + 1:
        raise invalid(f'showdowns.json needs one to {SHOWDOWN_MAX_TILES} type-3 Moments and a type-4 final')
    kinds = [3] * (len(nodes) - 1) + [4]
    for kind, node in zip(kinds, nodes):
        if (not (content_record(node, SHOWDOWN_NODE_FIELDS) or content_record(node, SHOWDOWN_LEGACY_NODE_FIELDS))
                or type(node['kind']) is not int or node['kind'] != kind):
            raise invalid('showdowns.json needs complete type-3 Moments followed by one type-4 final')
        if not content_positive(node['identifier']) or node['identifier'] in used:
            raise invalid('showdowns.json Moment ids must be unique')
        used.add(node['identifier'])
        if (not content_text(node['name']) or not isinstance(node['art'], str)
                or not re.fullmatch(r'[A-Z0-9_]+', node['art']) or node['difficulty'] not in SHOWDOWN_DIFFICULTIES):
            raise invalid('showdowns.json Moment text, art or difficulty is invalid')
        bounds = {'opponent': (0, len(MLB_TEAMS) - 1), 'cpu_score': (0, 99), 'outs': (1, 27),
                  'banked_runs': (0, SHOWDOWN_MAX_BANKED_RUNS if kind == 3 else 0),
                  'stubs': (0, 0x7fffffff), 'xp': (0, 0x7fffffff)}
        for key, (low, high) in bounds.items():
            if type(node[key]) is not int or not low <= node[key] <= high:
                raise invalid(f'showdowns.json Moment {key} is out of bounds')
        if 'second_base' in node:
            second = node['second_base']
            runners_valid = second is None or type(second) is int and 1 <= second <= 8
            upgrade_valid = type(node['batter_upgrade']) is bool
        else:
            bases = node['base_runners']
            # The situation reply has runnerOnFirst/Second/Third and the game
            # options firstBase/secondBase/thirdBase (batting slots).
            runners_valid = bases is None or (
                isinstance(bases, list) and len(bases) == 3
                and all(type(slot) is int and slot in (-1, *range(1, 9)) for slot in bases)
                and len({slot for slot in bases if slot != -1}) == sum(slot != -1 for slot in bases))
            pick, club = node['hitter_pick'], node['hitter_club']
            upgrade_valid = (pick is None or pick in SHOWDOWN_HITTER_TIERS) and (
                club is None if pick != 'diamond_team_90'
                else type(club) is int and 0 <= club < len(MLB_TEAMS))
        if (not runners_valid or not upgrade_valid or type(node['ends_run_on_loss']) is not bool
                or (node['perk_rarity'] is not None and node['perk_rarity'] not in ('Bronze', 'Gold', 'Diamond'))):
            raise invalid('showdowns.json Moment runners, failure action or upgrade is invalid')


def showdown_is_blue(run):
    return bool(run and run.get('track') == 'blue_test')


def showdown_blue_order(candidate):
    others = SHOWDOWN_BLUE_MOMENTS[candidate:] + SHOWDOWN_BLUE_MOMENTS[:candidate]
    return (SHOWDOWN_BLUE_RECAP,) + others + (SHOWDOWN_BLUE_FINAL,)


def showdown_raid_id(run):
    if run and run.get('definition'):
        return run['definition']['id']
    return SHOWDOWN_BLUE_RAID_ID if showdown_is_blue(run) else SHOWDOWN_RAID_ID


def showdown_moments(run=None):
    if showdown_is_blue(run):
        return showdown_blue_order(run['candidate'])
    track = run.get('track') if run else 'starter_runner'
    if run and run.get('definition'):
        return tuple(ShowdownMoment(**node) for node in run['definition']['moments'])
    if track == 'starter_runner':
        return SHOWDOWN_MOMENTS
    if track == 'starter':
        return SHOWDOWN_NINTH_INNING_MOMENTS
    return SHOWDOWN_LEGACY_MOMENTS


def showdown_initial_rounds(run):
    # Runs created before the ten-round draft keep their persisted offers.
    return run.get('initial_rounds', 5) if run else len(SHOWDOWN_ROUNDS)


def showdown_ready(run):
    # Reward rounds stop entry to the next moment without hiding the hub.
    return bool(run and run['paid'] and len(run['picks']) >= showdown_initial_rounds(run))


def showdown_draft_pending(run):
    return bool(run and run['paid'] and len(run['picks']) < len(run['draft']))


def showdown_terminal(run):
    results = run.get('moment_results', []) if run else []
    if showdown_is_blue(run):
        return 3 if len(results) > 1 else None
    if run and run.get('eliminated'):
        return 4
    if len(results) == len(showdown_moments(run)):
        return 3 if results[-1] else 4
    return None


def showdown_progress(parent, run=None):
    ready = showdown_ready(run)
    terminal = showdown_terminal(run)
    state = terminal or (2 if ready else 1 if run else 0)
    perks = run.get('equipped_perks', [run['perk']] if run.get('perk') else []) if run else []
    progress = mini_node(parent, 'RaidProgress', State=state, TeamId=run['id'] if run else '',
                         PlayerIds=str(ACCOUNT_ID) if run else '', EquippedPerks=','.join(map(str, perks)))
    items = ET.SubElement(progress, 'items')
    for perk in perks:
        items.append(showdown_perk(perk))
    data = ET.SubElement(progress, 'Data')
    results = run.get('moment_results', []) if run else []
    for index, moment in enumerate(showdown_moments(run)):
        node_state = 4
        if index < len(results):
            node_state = int(results[index])
        elif index == len(results) and ready and terminal is None:
            # State 7 triggers an automatic loss on Continue. A pending
            # attempt from before the elimination rule can be retried first.
            # A blue Moment is never lost, so it reopens instead.
            unfinished = (run.get('pending_moment') == index and run.get('pending_loss_on_resume')
                          and moment.ends_run_on_loss)
            node_state = 7 if unfinished else 3
        mini_node(data, 'Node', State=node_state, MomentId=moment.identifier)


def showdown_catalogue(run=None, diagnostic=None, *, authored=None):
    response = ET.Element('response')
    available = ET.SubElement(response, 'AvailableRaids')
    in_progress = ET.SubElement(response, 'InProgressRaids')
    entries = [(run, SHOWDOWN_RAID_ID, SHOWDOWN_NAME, SHOWDOWN_DESCRIPTION, showdown_moments)]
    if SHOWDOWN_BLUE_TEST:
        diagnostic = diagnostic or {}
        case = diagnostic.get('next', 0)
        label = SHOWDOWN_BLUE_MOMENTS[case].name
        description = 'Practice a diagnostic chase. Forfeit to move on. This entry awards no prizes.'
        entries.append((diagnostic.get('run'), SHOWDOWN_BLUE_RAID_ID, label, description,
                        lambda run: showdown_blue_order(case)))
    for run, raid_id, label, description, moments in entries:
        active_run = run if showdown_terminal(run) is None else None
        # Continue is the progress screen. The available entry's Start Draft
        # flow can recover the saved offers and initial draft counter.
        resumable = showdown_ready(active_run)
        if showdown_is_blue(active_run):
            label = SHOWDOWN_BLUE_MOMENTS[active_run['candidate']].name
        showdown_catalogue_raid(in_progress if resumable else available, active_run, raid_id,
                               label, description, moments(active_run), include_progress=resumable)
    active_runs = {raid_id: saved['run'] for raid_id, saved in showdown_authored_accounts(authored or {})
                   if saved.get('run') and showdown_terminal(saved['run']) is None}
    definitions = dict(active_title_content().showdowns)
    definitions.update((raid_id, run['definition']) for raid_id, run in active_runs.items())
    for raid_id, definition in definitions.items():
        active_run = active_runs.get(raid_id)
        resumable = showdown_ready(active_run)
        moments = tuple(ShowdownMoment(**node) for node in definition['moments'])
        cover = showdown_cover(raid_id, definition)
        showdown_catalogue_raid(in_progress if resumable else available, active_run, raid_id,
                               definition['name'], definition['description'], moments,
                               include_progress=resumable, cover=cover,
                               entry_price=definition.get('entry_fee', SHOWDOWN_FEE))
    return mini_xml(response)


@lru_cache(maxsize=None)
def showdown_covers_module():
    return load_adjacent('showdown_covers')


def showdown_caption_requests(definitions):
    """(raid id, stock cover, boss, title) for each authored Showdown whose stock cover is in the game folder."""
    showdown_covers = showdown_covers_module()
    requests = []
    for raid_id, definition in sorted(definitions.items()):
        boss = showdown_covers.boss_name(definition)
        if boss and authored_texture(definition['cover']):
            requests.append((raid_id, definition['cover'], boss, definition['name']))
    return tuple(requests)


@lru_cache(maxsize=8)
def showdown_caption_art(folders, requests):
    """Captioned covers, built in memory and published as downloaded textures (see showdown_covers).

    A cover that cannot be built is left out, and its tile keeps the plain stock picture."""
    showdown_covers = showdown_covers_module()
    registry = {'entries': [], 'files': {}, 'names': {}}
    for index, (raid_id, cover, boss, title) in enumerate(requests):
        source = next((Path(folder, 'CROSS', 'LIVE', cover + '.WEBP') for folder in folders
                       if Path(folder, 'CROSS', 'LIVE', cover + '.WEBP').is_file()), None)
        data = showdown_covers.render(source, boss, title) if source else None
        name = showdown_covers.texture_name(raid_id)
        if data and register_picture(registry, name, SHOWDOWN_CAPTION_ART_BASE + index, f'showdown-caption-{index}', data):
            registry['names'][(raid_id, cover, boss, title)] = name
    return registry


def active_showdown_caption_art():
    folders = tuple(str(folder) for folder in (LAYOUT.update, LAYOUT.base) if folder)
    return showdown_caption_art(folders, showdown_caption_requests(active_title_content().showdowns))


def showdown_cover(raid_id, definition):
    """The captioned cover announced at sign-in, else the stock picture the definition names."""
    stock = authored_texture(definition['cover']) or 'BKG_SHOWDOWN_BOSS'
    request = showdown_caption_requests({raid_id: definition})
    if not request:
        return stock
    return active_showdown_caption_art()['names'].get(request[0], stock)


def showdown_catalogue_raid(parent, run, raid_id, label, description, moments, *, include_progress, cover=None,
                            entry_price=SHOWDOWN_FEE):
    # The diagnostic entry gets another stock cover: with the Starter's it was
    # taken for a duplicate on the select screen (run 114).
    if cover is None:
        cover = 'SHOWDOWN_TA1_EAST' if raid_id == SHOWDOWN_BLUE_RAID_ID else 'SHOWDOWN_STARTER'
        if raid_id == SHOWDOWN_BLUE_RAID_ID and active_title_content().schema_version >= 14:
            cover = 'DD_MAINMENU_SHOWDOWN'
    raid = mini_node(parent, 'Raid', Id=raid_id, Name=label, Description=description,
                     CoverTexture=cover, Timed='false', TimeText='', IsCoop='false',
                     EntryPrice=entry_price, DraftData='{}')
    for index, moment in enumerate(moments):
        node = mini_node(raid, 'Node', type=moment.kind,
                         fail='true' if moment.ends_run_on_loss else 'false')
        rewards = mini_node(node, 'Rewards', stubs=moment.stubs, xp=moment.xp, item_quantity=0,
                            **{SHOWDOWN_RUNS_ATTR: moment.banked_runs})
        ET.SubElement(rewards, 'PlayerItems')
        upgrades = ET.SubElement(rewards, 'RaidItems')
        for entry in showdown_upgrade_options(run, index, moment, moments):
            mini_node(upgrades, 'item', **entry['reward'])
    if include_progress:
        showdown_progress(raid, run)


def showdown_perk(perk_id):
    # Native progress needs the disc's benefit fields. Use the inventory
    # helper for text and art, and keep the disc ID stable across ownership changes.
    source = next((d for d in inventory_data()['perks'].values() if int(d['id']) == perk_id), None)
    if source is None:
        raise ShowdownRefusal('This Showdown perk is missing from the local inventory data.')
    item = inventory_item('Perk', dict(name=source['name'], item_id=perk_id,
                                       uuid=f'local-showdown-perk-{perk_id}', quantity=1, no_sell=1))
    if not item:
        raise ShowdownRefusal('Showdown perk art is unavailable.')
    row = ET.fromstring(item)
    row.attrib.update({k: str(v) for k, v in source.items() if k not in row.attrib})
    row.set('series_id', '0')
    row.set('is_discovered', '1')
    return row


def showdown_perk_pool():
    pool = {}
    for definition in inventory_data()['perks'].values():
        identifier = int(definition['id'])
        try:
            row = showdown_perk(identifier)
        except ShowdownRefusal:
            continue
        pool[identifier] = row.get('rarity_id')
    return pool


def showdown_hitter_tier(moment):
    if moment.hitter_pick:
        return moment.hitter_pick
    return 'legacy' if moment.batter_upgrade else None


def showdown_hitter_round(tier, club, eligible, needed):
    # eligible maps each free player to his cards that fit the lineup.
    def best(test):
        found = {}
        for player, rows in eligible.items():
            rows = sorted((card for card in rows if test(card)), key=lambda card: (-card['ovr'], card['item_id']))
            if rows:
                found[player] = rows[0]
        return found

    live = ('Live', 'Live Series')
    if tier == 'legacy':
        # The pre-r16 batter round: the first Diamond Live card of each player.
        found = {player: next(card for card in rows if card['series'] == 'Live' and card['rarity'] == 'Diamond')
                 for player, rows in eligible.items()
                 if any(card['series'] == 'Live' and card['rarity'] == 'Diamond' for card in rows)}
        return found, 4, 'Diamond Live Series Batter'
    nickname = MLB_TEAMS[club][2] if club is not None else ''
    if tier == 'gold_live':
        return best(lambda card: card['series'] in live and card['rarity'] == 'Gold'), 3, 'Gold Live Series Hitter'
    if tier == 'diamond_live':
        return (best(lambda card: card['series'] in live and card['rarity'] == 'Diamond'), 4,
                'Diamond Live Series Hitter')
    if tier == 'diamond_team_90':
        return (best(lambda card: card['rarity'] == 'Diamond' and card['team_id'] == club and card['ovr'] >= 90),
                4, f'Diamond {nickname} 90+ Hitter')
    # Fewer than four club hitters at 90+: the club's best Diamonds.
    found = best(lambda card: card['rarity'] == 'Diamond' and card['team_id'] == club)
    top = sorted(found.values(), key=lambda card: (-card['ovr'], card['item_id']))[:needed]
    return {card['roster_player_id']: card for card in top}, 4, f'Diamond {nickname} Hitter'


def showdown_upgrade_options(run, index, moment, moments=None):
    # Advertise only rounds that can yield all four entries. Completed nodes
    # keep the exact descriptors attached to their persisted draft rounds.
    tier = showdown_hitter_tier(moment)
    if not SHOWDOWN_UPGRADES or not (tier or moment.perk_rarity):
        return []
    if run and index < len(run.get('moment_results', [])):
        return [entry for entry in run['draft'] if entry.get('upgrade_node') == index]

    cards_by_id = {card['item_id']: card for card in all_cards()}
    squad = run['squad'] if run else {}
    used = {identifier for identifier, _ in squad.get('lineup', ())}
    for group in ('bench', 'starters', 'relief'):
        used.update(squad.get(group, ()))
    for entry in run['draft'] if run else ():
        if entry['group'] != 'perk':
            used.update(entry['offers'])
    used_players = {cards_by_id[identifier]['roster_player_id'] for identifier in used if identifier in cards_by_id}
    eligible = {}
    positions = {position for _, position in squad['lineup']} if run else set(range(1, 10))
    for card in cards_by_id.values():
        player = card['roster_player_id']
        if (player > 0 and player not in used_players and card['is_hitter']
                and FIELD_NUMBER.get(card['display_position']) in positions):
            eligible.setdefault(player, []).append(card)

    # Keep four choices available after each earlier draft consumes one perk.
    picks = run['picks'] if run else ()
    settled = len(run.get('moment_results', ())) if run else 0
    pending_perks = (sum(entry['group'] == 'perk' for entry in run['draft'][len(picks):])
                     if run else sum(group == 'perk' for group, _ in SHOWDOWN_ROUNDS))
    reserve = pending_perks + index - settled
    perk_pool = showdown_perk_pool()
    options = []
    if tier == 'legacy':
        chain, hitter_reserve = ('legacy',), index - settled
    elif tier:
        # Earlier open tiles with the same pick draw from the same cards first.
        moments = showdown_moments(run) if moments is None else moments
        key = (tier, moment.hitter_club)
        hitter_reserve = sum((showdown_hitter_tier(other), other.hitter_club) == key
                             for other in moments[settled:index])
        chain = SHOWDOWN_HITTER_TIERS[tier]
    else:
        chain, hitter_reserve = (), 0
    needed = SHOWDOWN_CHOICES * (1 + hitter_reserve)
    for candidate in chain:
        found, rarity_id, label = showdown_hitter_round(candidate, moment.hitter_club, eligible, needed)
        if len(found) >= needed:
            options.append({'group': 'lineup', 'offers': sorted(card['item_id'] for card in found.values()),
                            'upgrade_node': index,
                            'reward': {'id': 1, 'type_id': 4, 'rarity_id': rarity_id, 'short_description': label}})
            break
    for rarity in (moment.perk_rarity, 'Bronze') if moment.perk_rarity else ():
        offers = sorted(identifier for identifier, tier in perk_pool.items()
                        if tier == str(RARITY_ID[rarity]) and identifier not in picks)
        if len(offers) >= SHOWDOWN_CHOICES + reserve:
            options.append({'group': 'perk', 'offers': offers, 'upgrade_node': index,
                            'reward': {'id': 2, 'type_id': 6, 'rarity_id': RARITY_ID[rarity],
                                       'short_description': f'{rarity} Perk'}})
            break
    return options


def showdown_number(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch('[0-9]{1,20}', value):
        return int(value)
    return None


def showdown_id(value):
    if isinstance(value, str):
        value = value.lower().replace('-', '')
        if re.fullmatch('[a-f0-9]{32}', value):
            return value
    return None


def showdown_run_for(run, query, *, required=False):
    requested = query.get('raid_team_id', query.get('team_id'))
    parsed = showdown_id(requested)
    if run is not None:
        if parsed and parsed == showdown_id(run['id']):
            return run
        if not required and showdown_terminal(run) is None and (
                requested in (None, '', 0, '0') or parsed == '0' * 32):
            return run
    if required:
        raise ShowdownRefusal('This Showdown entry could not be found. Open Showdown Select again.')
    return None


def showdown_authored_accounts(account):
    # Keep the original WBC save location for in-progress drafts and results.
    yield SHOWDOWN_WBC_RAID_ID, account.get('wbc', {})
    for key, saved in account.get('authored', {}).items():
        yield int(key), saved


def showdown_entry_account(account, query):
    requested = showdown_id(query.get('raid_team_id', query.get('team_id')))
    raid_id = showdown_number(query.get('raid_id'))
    for authored_id, entry in showdown_authored_accounts(account):
        run = entry.get('run') or {}
        if requested and requested in (showdown_id(run.get('id')), showdown_id(entry.get('last_abandoned'))):
            return entry
        if requested in (None, '0' * 32) and raid_id == authored_id:
            return entry
    if requested in (None, '0' * 32) and raid_id in active_title_content().showdowns:
        return {}
    if SHOWDOWN_BLUE_TEST:
        diagnostic = account.get('blue_test', {})
        run = diagnostic.get('run') or {}
        if requested and requested in (showdown_id(run.get('id')), showdown_id(diagnostic.get('last_abandoned'))):
            return diagnostic
        if not requested and showdown_number(query.get('raid_id')) == SHOWDOWN_BLUE_RAID_ID:
            return diagnostic
    return account


def showdown_blue_rotate(account, run):
    account['next'] = (run['candidate'] + 1) % len(SHOWDOWN_BLUE_CASES)
    if showdown_ready(run):
        account['roster'] = {key: run[key] for key in
                             ('squad', 'draft', 'picks', 'initial_rounds', 'perk', 'equipped_perks')}


def showdown_blue_log(moment):
    route = 'ordinary' if moment.kind < 3 else 'raid_outs'
    return f'{moment.name} type={moment.kind} route={route} node=1'


def showdown_create(state, account, query):
    raid_id = showdown_number(query.get('raid_id'))
    blue = SHOWDOWN_BLUE_TEST and raid_id == SHOWDOWN_BLUE_RAID_ID
    wbc = raid_id == SHOWDOWN_WBC_RAID_ID
    definition = active_title_content().showdowns.get(raid_id)
    if not blue and not definition and raid_id != SHOWDOWN_RAID_ID:
        raise ShowdownRefusal('This Showdown is unavailable.')
    state['showdown'] = account
    if blue:
        account = account.setdefault('blue_test', {})
    if wbc:
        account = account.setdefault('wbc', {})
    elif definition:
        account = account.setdefault('authored', {}).setdefault(str(raid_id), {})
    existing = account.get('run')
    if existing is not None and showdown_terminal(existing) is None:
        if not existing['paid']:
            showdown_pay(state, existing, query)
        return existing
    if blue and account.get('roster'):
        run = dict(account['roster'], id=str(uuid4()), track='blue_test', candidate=account.get('next', 0),
                   fee=0, paid=True, moment_results=[False])
        account['run'] = run
        save_state(state)
        return run
    rounds = definition['rounds'] if definition else SHOWDOWN_ROUNDS[:2] if blue else SHOWDOWN_ROUNDS
    fee = definition.get('entry_fee', SHOWDOWN_FEE) if definition else SHOWDOWN_FEE
    profile = state.setdefault('profile', {})
    if profile.get('stubs', 0) < fee:
        raise ShowdownRefusal(f'This Showdown needs {fee:,} Stubs to enter.')
    # Draft loans are drawn from the catalogue. The owner's held variants
    # carry the usual display data. Never change either source inventory.
    pool = {c['item_id']: c for c in all_cards()}
    pool.update((c['item_id'], c) for c in cards(state))
    eligible = sorted((c for c in pool.values() if c['roster_player_id'] > 0
                       and c['display_position'] in FIELD_NUMBER), key=lambda c: (c['ovr'], c['item_id']))
    lineup, dh, bench, starters, relief = pick_squad(eligible)
    starter = lineup + dh + bench + starters + relief
    used = {c['roster_player_id'] for c in starter}
    if tuple(map(len, (lineup, dh, bench, starters, relief))) != (8, 1, 4, 5, 8) or len(used) != 26:
        raise ShowdownRefusal('The local catalogue cannot make a complete Showdown squad.')
    squad = {'lineup': [[c['item_id'], FIELD_NUMBER[c['display_position']]] for c in lineup]
                       + [[dh[0]['item_id'], 9]], 'bench': [c['item_id'] for c in bench],
             'starters': [c['item_id'] for c in starters], 'relief': [c['item_id'] for c in relief]}
    draft = []
    rng = random.SystemRandom()
    remaining_perk_rounds = sum(group == 'perk' for group, _ in rounds)
    perk_ids = sorted(showdown_perk_pool()) if remaining_perk_rounds else []
    if remaining_perk_rounds and len(perk_ids) < SHOWDOWN_CHOICES + remaining_perk_rounds - 1:
        raise ShowdownRefusal('The local catalogue needs five Showdown perks with art.')
    for group, positions in rounds:
        if group == 'perk':
            # Later perk offers are sampled after the previous pick, so
            # both rounds have four different cards and cannot repeat a pick.
            offers = perk_ids if draft and draft[-1]['group'] == 'perk' else rng.sample(perk_ids, SHOWDOWN_CHOICES)
            draft.append({'group': group, 'offers': offers})
            continue
        slot = next(i for i, (_, pos) in enumerate(squad['lineup']) if pos == FIELD_NUMBER[positions[0]]) if group == 'lineup' else 0
        designated = tuple(positions) == ('DH',)
        returning = showdown_returning_offers(draft, ()) if designated else []
        # One pick per earlier round still leaves four passed-over hitters.
        if len(returning) >= SHOWDOWN_CHOICES + len(draft):
            # Placeholder offers; the round is drawn again from the passed-over hitters
            # when the previous pick is made (showdown_pick).
            draft.append({'group': group, 'slot': slot, 'returns': True,
                          'offers': rng.sample(returning, SHOWDOWN_CHOICES)})
            continue
        # Use distinct people across the roster and all player offers,
        # including alternate card versions. A DH round without earlier hitters takes any hitter.
        choices = {c['roster_player_id']: c['item_id'] for c in eligible
                   if (c['display_position'] in positions or designated and FIELD_NUMBER[c['display_position']])
                   and c['roster_player_id'] not in used}
        if len(choices) < SHOWDOWN_CHOICES:
            labels = '/'.join(positions)
            raise ShowdownRefusal(f'The local catalogue needs more {labels} cards for this draft.')
        draw = rng.sample(list(choices), SHOWDOWN_CHOICES)
        used.update(draw)
        draft.append({'group': group, 'slot': slot, 'offers': [choices[i] for i in draw]})
    # The fee is charged once, when the run is created (the retail balance drops by the fee on entry).
    profile['stubs'] = profile.get('stubs', 0) - fee
    run = {'id': str(uuid4()), 'track': 'starter_runner', 'fee': fee, 'paid': True, 'squad': squad,
           'draft': draft, 'initial_rounds': len(draft), 'picks': [], 'perk': None, 'equipped_perks': []}
    showdown_bullpen(run, relief)
    if blue:
        run.update(track='blue_test', candidate=account.get('next', 0), moment_results=[False])
    if definition:
        boss = select_showdown_boss(pool.values(), definition)
        run.update(track='wbc' if wbc else 'authored', definition=definition,
                   boss_item_id=boss['item_id'] if boss else None)
    account['run'] = run
    save_state(state)
    return run


def select_showdown_boss(cards, definition):
    candidates = [card for card in cards if card['roster_player_id'] == definition['boss_roster_id']
                  and card['display_position'] in ('SP', 'RP', 'CP')]
    series = 'World Baseball Classic' if definition['id'] == SHOWDOWN_WBC_RAID_ID else 'Awards'
    return max(candidates, key=lambda card: (card['series'] == series,
                                             card['series'] in ('Live', 'Live Series'), card['ovr'],
                                             -card['item_id']), default=None)


def showdown_returning_offers(draft, picks):
    """Hitters offered in the earlier lineup rounds of the initial draft and not picked."""
    return [identifier for entry in draft if entry['group'] == 'lineup' and 'upgrade_node' not in entry
            and not entry.get('returns') for identifier in entry['offers'] if identifier not in picks]


def showdown_pay(state, run, query):
    if showdown_number(query.get('raid_id')) != showdown_raid_id(run):
        raise ShowdownRefusal('The entry fee does not match this Showdown.')
    if not run['paid']:
        run.update(fee=run.get('fee', SHOWDOWN_FEE), paid=True)
        save_state(state)
    return '<response><StateId>1</StateId></response>'


def showdown_pick(state, run, query):
    selected = showdown_number(query.get('item_mlb_player_id'))
    if selected in run['picks']:
        return True
    if not showdown_draft_pending(run) or showdown_terminal(run) is not None:
        return False
    entry = run['draft'][len(run['picks'])]
    if selected not in entry['offers']:
        return False
    group = entry['group']
    if group == 'perk':
        run['perk'] = selected
        if 'equipped_perks' in run:
            run['equipped_perks'] = (run['equipped_perks'] + [selected])[-3:]
        next_index = len(run['picks']) + 1
        if next_index < showdown_initial_rounds(run) and run['draft'][next_index]['group'] == 'perk':
            next_entry = run['draft'][next_index]
            remaining = [identifier for identifier in next_entry['offers'] if identifier != selected]
            next_entry['offers'] = random.SystemRandom().sample(remaining, SHOWDOWN_CHOICES)
    elif group == 'lineup':
        lineup = run['squad']['lineup']
        if 'upgrade_node' in entry:
            position = FIELD_NUMBER[card_by_id(selected)['display_position']]
            slot = next(i for i, (_, pos) in enumerate(lineup) if pos == position)
        else:
            slot = entry['slot']
        lineup[slot][0] = selected
    elif group == 'relief':
        ids = list(run.get('draft_relief', run['squad']['relief']))
        ids[entry['slot']] = selected
        relief = [card_by_id(item) for item in ids]
        if any(card is None for card in relief):
            return False
    else:
        run['squad'][group][entry['slot']] = selected
    run['picks'].append(selected)
    if group == 'relief':
        showdown_bullpen(run, relief)
    following = len(run['picks'])
    if following < showdown_initial_rounds(run) and run['draft'][following].get('returns'):
        # Cards passed over may come back: the DH round offers four of them.
        returning = showdown_returning_offers(run['draft'][:following], run['picks'])
        if len(returning) >= SHOWDOWN_CHOICES:
            run['draft'][following]['offers'] = random.SystemRandom().sample(returning, SHOWDOWN_CHOICES)
    save_state(state)
    return True


def showdown_picks(run=None):
    response = ET.Element('response')
    index = len(run['picks']) if run else 0
    total = len(run['draft']) if run and run['paid'] else 0
    pending = index < total
    mini_node(response, 'draft_state', round=min(index + 1, total) if total else 1,
              max_round=total, is_first_draft=int(pending and index < showdown_initial_rounds(run)))
    count = SHOWDOWN_CHOICES if pending else 0
    offers = mini_node(response, 'arena_cards', count=count, total=count)
    rewards = ET.SubElement(response, 'rewards')
    if pending:
        entry = run['draft'][index]
        for identifier in entry['offers']:
            if entry['group'] == 'perk':
                row = showdown_perk(identifier)
                row.attrib.update(dict.fromkeys(RATINGS, '0'))
                row.attrib.update(position='0', new_position='0', role='0', roster_player_id='0', rank='0',
                                  is_oop='0', oop_arm_accuracy='0', oop_fielding_ability='0',
                                  oop_reaction_time='0', oop_blocking='0')
            else:
                card = card_by_id(identifier)
                position = FIELD_NUMBER[card['display_position']]
                row = ET.fromstring('<arena_card %s/>' % card_attrs(
                    card, position=position, new_position=position, type_id=0,
                    **compare_attrs(card, position), **squad_card_text(card, position)))
            row.attrib.update(pick0='0', pick1='0', quantity='1', is_live_set='0',
                              captained='0', marketplace_best_buy='0', quick_sell_value='0')
            row.tag = 'arena_card'
            offers.append(row)
            mini_node(rewards, 'card', **row.attrib)
    return mini_xml(response)


def showdown_lineup(run):
    body = lineup_reply(current_squad(run['squad']), {'name': run.get('definition', {}).get('name', SHOWDOWN_NAME)},
                        mini=True)
    response = ET.fromstring(body or showdown_neutral('raids.view_lineup'))
    lineups = response.find('arena_lineups')
    lineups.attrib.update(draft_state=str(len(run['picks'])),
                          draft_max=str(len(run['draft']) if run['paid'] else 0))
    for row in lineups.findall('.//position'):
        row.attrib.update(type_id='0', is_live_set='0', captained='0')
    return mini_xml(response)


def singles_options(opponent, user_team, situation_id, outs, difficulty_name, bases=None, *, stadium=None,
                    duration_type='outs'):
    # 0xae2699–0xae2bc9 immediately dereferences several of these lookups.
    # The game takes this number as its own setting, without converting it (0xa6ab51 to 0xa6abd4, used at 0xa64d1f).
    # Its table (0x20f1cd0): 0 Beginner, 1 Dynamic, 2 Amateur, 3 Minors, 4 Rookie, 5 Veteran, 6 All-Star, 7 Hall of Fame,
    # 8 Legend.
    difficulty = str(GAME_DIFFICULTIES.index(difficulty_name))
    gameplay = dict(Balks='Off', Ejections='Off', GuessPitch='Off', HittingDifficulty=difficulty,
                    PitchingDifficulty=difficulty, Injuries='Off', NumInnings=9, PresMode='Fast Play',
                    QuickCounts='Off', Stadium=str(opponent if stadium is None else stadium), Time='1100',
                    UmpireClosePlays='On', UmpiringAccuracy='Perfect', Weather='0',
                    BlackAndWhiteMode=False, VideoName='', StrikeZone='On', HotZones='Off')
    option = dict(GameplaySetupData=gameplay,
                  OpponentTeamData=dict(TeamType='mlb_team', TeamId=opponent),
                  UsersTeamData=dict(**user_team, allowLineupEditing=False),  # Required at 0xae3433.
                  StartingSituationData=dict(situationId=situation_id, userCurrentBatter=0,
                                             cpuCurrentBatter=0, cpuCurrentPitcher=0,
                                             userCurrentPitcher=0, cpuCurrentPitcherIsStarter=True,
                                             userCurrentPitcherIsStarter=True),
                  DurationData=dict(Type=duration_type, Value=outs))
    if bases is not None:
        option['StartingSituationData'].update(zip(('firstBase', 'secondBase', 'thirdBase'), bases))
    return json.dumps({'OptionsList': [option]})


def showdown_bases(moment):
    # Batting slots on first, second and third (-1 for an empty base).
    if moment.base_runners is not None:
        return tuple(moment.base_runners)
    return None if moment.second_base is None else (-1, moment.second_base, -1)


def showdown_runner_text(bases):
    occupied = [name for name, slot in zip(('first', 'second', 'third'), bases or ()) if slot != -1]
    if len(occupied) == 3:
        return 'bases loaded'
    if not occupied:
        return ''
    return ('runner on ' if len(occupied) == 1 else 'runners on ') + ' and '.join(occupied)


def showdown_options(moment):
    bases = showdown_bases(moment)
    return singles_options(moment.opponent, {'TeamType': 'user_dd_team', 'TeamId': DD_TEAM_ID},
                           moment.identifier, moment.outs, moment.difficulty, bases)


def showdown_banked_runs(run):
    return sum(moment.banked_runs for moment, won in zip(showdown_moments(run), run.get('moment_results', ())) if won)


def showdown_blue_criteria(field, threshold, actor=-1, *, mode='batting'):
    # The native sender copies this id into the result row (0x9eaa30).
    # The ordinary evaluator selects team or player stats separately (0xa7d8f6).
    row = dict(mode=mode, field=field, condition='>=', value=threshold, id=actor,
               pre='Reach ', post=f' {field}', post_singular=f' {field}')
    return json.dumps(dict(stat_binder=0, stat_conditions=[row]))


def showdown_mission_definitions(ids, run=None, *, blue=False, definition=None):
    response = ET.Element('response')
    mission_set = ET.SubElement(response, 'SinglesMissionSet')
    if run and run.get('definition'):
        definition = run['definition']
    ready = showdown_ready(run)
    results = run.get('moment_results', []) if ready else []
    banked = showdown_banked_runs(run) if ready else 0
    moments = (tuple(ShowdownMoment(**node) for node in definition['moments']) if definition and not run
               else showdown_moments(run) if run or not blue else showdown_blue_order(0))
    for index, moment in enumerate(moments):
        if moment.identifier in ids:
            name = moment.name
            if moment.kind == 4 and definition:
                if run:
                    boss = pinned_showdown_boss(run['boss_item_id'], definition['boss_roster_id'])
                else:
                    boss = select_showdown_boss(all_cards(), definition)
                if boss is None:
                    name = f'Local {MLB_TEAMS[moment.opponent][1]} Final'
            # The native recap focuses the previous node (0xc84e70). Label
            # it as settled while keeping the active node's wire state intact.
            if index < len(results):
                result = 'won' if results[index] else 'lost'
                name = f'Played and {result} - {name}'
            elif ready and index == len(results) and showdown_terminal(run) is None:
                name = f'Next - {name}'
            user_score = banked if moment.kind == 4 else 0
            runners = showdown_runner_text(showdown_bases(moment))
            runners = f', {runners}' if runners else ''
            desc = f'Start {user_score}-{moment.cpu_score}{runners}. Take the lead before making {moment.outs} outs.'
            if moment.second_base is not None:
                goal = 'Take the lead' if moment.cpu_score else 'Score'
                desc = (f'Start 0-{moment.cpu_score}. Top of the 10th, runner on second. '
                        f'{goal} before making three outs.')
            win = json.dumps({'outs_remaining': moment.outs})
            lose = '{"stat_conditions":[]}'
            raid_id = definition['id'] if definition else SHOWDOWN_BLUE_RAID_ID if blue else SHOWDOWN_RAID_ID
            if blue and moment.kind < 3:
                _, field, actor = SHOWDOWN_BLUE_CASES[moment.kind]
                player = card_by_id(run['squad']['lineup'][0][0]) if run and actor == 'leadoff' else None
                win = showdown_blue_criteria(field, 1, player['roster_player_id'] if player else -1)
                lose = showdown_blue_criteria('OUTS', 3)
                desc = 'Take the lead in the top of the tenth before making three outs.'
                if actor == 'leadoff':
                    desc += ' The tested condition targets the leadoff batter.'
            art = moment.art
            if definition and active_title_content().schema_version >= 14:
                art = authored_texture(art) or ('BKG_SHOWDOWN_BOSS' if moment.kind == 4 else 'BKG_SHOWDOWN')
            mini_node(mission_set, 'SinglesMission', Id=moment.identifier,
                      GroupId=raid_id, SetsId=raid_id,
                      Name=name, Description=desc, Large_Texture=art, Order=index, StartDate=0,
                      EndDate=0, Timed='false', Repeatable='false', RewardsXp=moment.xp, RewardsStubs=moment.stubs,
                      RewardsItem=0, NumGames=1,
                      UnlockCriteriaType=0, UnlockCriteriaDesc='', UnlockCriteriaDetail='{}',
                      WinningCriteriaType=0, WinningCriteriaDetail=win,
                      LosingCriteriaType=0, LosingCriteriaDetail=lose,
                      PerGameOptions=showdown_options(moment), UserJerseyTeamId=0,
                      OppJerseyTeamId=moment.opponent, UserAbbreviation='LOC',
                      OppAbbreviation=MLB_TEAMS[moment.opponent][0])
    return mini_xml(response)


def showdown_situations(run):
    response = ET.Element('response')
    for moment in showdown_moments(run):
        # The final boss adds the accrued runs locally at 0x124b66f/0x124b739.
        # The pre-r16 second_base runner starts the top of the 10th. Since r16
        # runners use the bottom of the 9th, as ordinary Moments do.
        runner_on_second = moment.second_base is not None
        top = runner_on_second or (showdown_is_blue(run) and moment.kind < 3)
        first, second, third = (slot != -1 for slot in showdown_bases(moment) or (-1, -1, -1))
        situation = dict(version=1, name=moment.name, inning=10 if top else 9, inningIsTop=top,
                         scoreCPU=moment.cpu_score, scoreUser=0, userIsHome=not top, balls=0, strikes=0, outs=0,
                         runnerOnFirst=first, runnerOnSecond=second, runnerOnThird=third)
        mini_node(response, 'Situation', id=moment.identifier, data=json.dumps(situation))
    return mini_xml(response)


def showdown_team_reply(state, run):
    team = dict(_cpu_team(0, 'LOC', '', SHOWDOWN_NAME), **state.get('arena_team', {}))
    squad = current_squad(run['squad'])
    if tuple(map(len, squad)) != (8, 1, 4, 5, 8):
        raise ShowdownRefusal('The saved Showdown roster needs 26 players.')
    return singles_team_reply(squad, team)


def singles_team_reply(squad, team, *, jersey_team_id=None):
    response = ET.fromstring(team_reply(squad, team))
    # The Singles callback reads this in addition to the shared builder's
    # has_dh bit (0xb68cd2 and 0x9d3fa0).
    roster = response.find('arena_team')
    roster.set('use_dh', 'true')
    if jersey_team_id is not None:
        # 01.00 reads jersey_team_id, jersey_index and jersey_index_away here (0xaa3310, into +0x18, +0x1c
        # and +0x20 of the Moment's own team record), not home_uniform_team_id. NOT SOLVED: with only the
        # first one sent, the team wears Baltimore's home jersey, and with all three as well, the index
        # as the kit's own number or its place in the catalogue (both seen 2026-12-28). The addresses that
        # stood here before (0xb68fa2, 0xb698e6) are other code in this version.
        roster.set('jersey_team_id', str(jersey_team_id))
    return mini_xml(response)


PROGRAM_MOMENT_CONTEXT = ContextVar('program_moment_context', default=None)
PROGRAM_MOMENT_OPPONENT = ContextVar('program_moment_opponent', default=None)
PROGRAM_MOMENT_LAUNCH = ContextVar('program_moment_launch', default=None)
BROWSER_MOMENT_CONTEXT = ContextVar('browser_moment_context', default=())
MOMENT_RESULT_OPERAND = 'result_bzyyv77'  # XML hash 0x3ed28744 at 0x9e8c1d.
MOMENT_EMPTY_TOTALS = '{"winning_totals":[],"losing_totals":[]}'


def moment_criteria(field, threshold, *, mode, recorded):
    if not recorded:
        return showdown_blue_criteria(field, threshold, mode=mode)
    pre, post, singular = MOMENT_GOAL_TEXT[mode, field]
    row = dict(mode=mode, field=field, condition='>=', value=threshold, id=-1,
               pre=pre, post=post, post_singular=singular)
    return json.dumps(dict(stat_binder=0, stat_conditions=[row]))


def program_moment_definition(parent, moment, situation, *, order=0, recorded=False, paid=False):
    # recorded (schema 19): the length and goal text of the recorded screen. paid: the
    # Moment's reward was earned, so the row lists none ("All rewards earned.").
    kind, duration, outs = moment_length(moment, situation)
    opponent = moment['opponent_club']
    user_club = moment['user_club']
    options = singles_options(opponent, {'TeamType': 'custom_team', 'TeamId': moment['team_id']},
                              situation['id'], duration, moment['difficulty'], situation['base_runners'],
                              stadium=user_club, duration_type=kind)
    objective = moment.get('objective', 'walk_off')
    mode, field, target = MOMENT_OBJECTIVES[objective]
    losing = (moment_criteria('RUNS', 1, mode='pitching', recorded=recorded) if mode == 'pitching'
              else moment_criteria('OUTS', outs, mode='batting', recorded=recorded))
    mini_node(parent, 'SinglesMission', Id=moment['id'], GroupId=moment['group_id'], SetsId=moment['set_id'],
              Name=moment['name'], Description=moment['description'], Large_Texture=authored_texture(moment['texture_name']),
              Order=order, StartDate=0, EndDate=0, Timed='false', TimeText='', Repeatable='true', NumGames=1,
              RewardsXp=0, RewardsStubs=0 if paid else moment['stubs'], RewardsItem=0,
              UnlockCriteriaInitialState=2, UnlockCriteriaType=0, UnlockCriteriaDesc='', UnlockCriteriaDetail='{}',
              WinningCriteriaType=0, WinningCriteriaDetail=moment_criteria(field, target, mode=mode, recorded=recorded),
              LosingCriteriaType=0, LosingCriteriaDetail=losing,
              PerGameOptions=options, UserJerseyTeamId=user_club, OppJerseyTeamId=opponent,
              UserAbbreviation=MLB_TEAMS[user_club][0], OppAbbreviation=MLB_TEAMS[opponent][0])


def program_moment_situation(parent, moment, situation):
    first, second, third = situation['base_runners']
    data = dict(version=1, name=moment['name'], inning=situation['inning'],
                inningIsTop=situation.get('inning_is_top', False),
                scoreCPU=situation['cpu_runs'], scoreUser=situation['user_runs'], userIsHome=True,
                balls=situation['balls'], strikes=situation['strikes'], outs=situation['outs'],
                runnerOnFirst=first != -1, runnerOnSecond=second != -1, runnerOnThird=third != -1)
    mini_node(parent, 'Situation', id=situation['id'], data=json.dumps(data, ensure_ascii=False))


def program_moment_launch(moment):
    club = moment['user_club']
    squad = cpu_squad(club)
    if tuple(map(len, squad)) != (8, 1, 4, 5, 8):
        return envelope(status=1, message='The local Moment roster needs 26 players.'), 'refused'
    team = dict(cpu_team(club), id=moment['team_id'])
    inner = singles_team_reply(squad, team, jersey_team_id=club)
    state = load_state(migrate_team=False)
    progress = state.setdefault('ordinary_moments', {}).setdefault(str(moment['id']),
                                                                  {'attempt': 0, 'receipts': {}})
    attempt = progress['attempt']
    if attempt == 0 or f'{attempt}:0' in progress['receipts']:
        # The native team request is part of the launch queue. Reads on the
        # program and duplicate roster requests during setup arm no extra attempt.
        progress['attempt'] += 1
        save_state(state)
    PROGRAM_MOMENT_CONTEXT.set((moment['id'],))
    PROGRAM_MOMENT_OPPONENT.set(moment['opponent_club'])
    PROGRAM_MOMENT_LAUNCH.set(moment['id'])
    return envelope(inner), 'moment roster'


def program_moment_start(params):
    moment_id = PROGRAM_MOMENT_LAUNCH.get()
    if moment_id is None:
        return None
    try:
        if json.loads(params) != {}:
            return None
    except ValueError:
        return None
    state = load_state(migrate_team=False)
    progress = state.get('ordinary_moments', {}).get(str(moment_id))
    if not progress or not progress['attempt']:
        return None
    # An ordinary single-game loss restarts from this empty request without
    # fetching its roster again. The original start already has an armed slot.
    prior = progress['receipts'].get(f'{progress["attempt"]}:0')
    if prior and not prior['won']:
        progress['attempt'] += 1
        save_state(state)
    return envelope('<response><raid started="1"/></response>'), 'moment start'


def moment_criteria_hint(raw):
    flag = str(raw).lower()
    if flag in ('', 'false', '0'):
        return False
    if flag == 'true':
        return True
    # 0x9eaa30 emits a %d ID for each achieved criterion, joined by commas.
    # Keep the boolean spellings used by the older local requests as well.
    ids = flag.split(',')
    if len(ids) > 16 or any(not re.fullmatch(r'-?(?:0|[1-9][0-9]{0,9})', key)
                            or not -0x80000000 <= int(key) <= 0x7fffffff for key in ids):
        raise ValueError('invalid criteria flags')
    return True


def parse_moment_score(query, *, win_target=1):
    if showdown_number(query.get('game_id')) != 0:  # The sole OptionsList index.
        raise ValueError('invalid Moment game index')
    win_hint = moment_criteria_hint(query.get('winning_criteria_achieved'))
    loss_hint = moment_criteria_hint(query.get('losing_criteria_achieved'))
    data = query.get('data')
    if isinstance(data, str) and len(data) <= 8192:
        data = json.loads(data)
    # Show 24 also sends bonus_totals (seen live 2026-11-29: a won Team Affinity Moment was refused without it).
    if not (content_record(data, {'winning_totals', 'losing_totals'})
            or content_record(data, {'winning_totals', 'losing_totals', 'bonus_totals'})):
        raise ValueError('invalid criteria totals')
    for rows in data.values():
        if not isinstance(rows, list) or len(rows) > 16:
            raise ValueError('invalid criteria rows')
        for row in rows:
            if (not content_record(row, {'id', 'value', 'success'})
                    or type(row['id']) is not int or not -1 <= row['id'] <= 0x7fffffff
                    or type(row['value']) is not int or not 0 <= row['value'] <= 0x7fffffff
                    or type(row['success']) not in (bool, int) or row['success'] not in (0, 1)):
                raise ValueError('invalid criteria row')
    winning = data['winning_totals']
    losing = data['losing_totals']
    won = any(row['success'] for row in winning)
    lost = any(row['success'] for row in losing) if losing else loss_hint
    if won and lost:
        raise ValueError('conflicting criteria totals')
    if (won and not any(row['success'] and row['value'] >= win_target for row in winning)
            or not winning and win_hint and not lost):
        raise ValueError('win criteria total is missing')
    return won, json.dumps(data, separators=(',', ':'))


def program_moment_score(moment, query):
    try:
        won, data = parse_moment_score(query, win_target=MOMENT_OBJECTIVES[moment.get('objective', 'walk_off')][2])
    except (ValueError, RecursionError):
        return envelope(status=1, message='The local Moment result could not be read.'), 'refused'
    state = load_state(migrate_team=False)
    progress = state.get('ordinary_moments', {}).get(str(moment['id']))
    if not progress or not progress['attempt']:
        return envelope(status=1, message='Launch the local Moment before submitting a result.'), 'refused'
    # game_id is games_completed when the client sends the score (0x9eaa30,
    # +0x194). One-game retries all send 0; the persisted launch scopes it.
    key = f'{progress["attempt"]}:0'
    receipt = progress['receipts'].get(key)
    if receipt is None:
        receipt = {'won': won, 'data': data}
        progress['receipts'][key] = receipt
        clear_parallel_xp_result(state)
        if won:
            # Since schema 19 a Moment's own Stubs pay once, however often it is replayed or reset.
            # Its program credit follows the program row (TA Moment rows once, program goals per cycle).
            once = active_title_content().schema_version >= MOMENT_SCREEN_SCHEMA
            if not (once and moment_reward_paid(progress, exclude=key)):
                profile = state.setdefault('profile', {})
                profile['stubs'] = profile.get('stubs', 0) + moment['stubs']
            if once:
                progress['paid'] = True
            settle_program_moment(state, moment['id'])
        save_state(state)
    PROGRAM_MOMENT_OPPONENT.set(None)
    if receipt['won']:
        PROGRAM_MOMENT_LAUNCH.set(None)
    response = ET.Element('response')
    mini_node(response, 'SinglesMissionProgress', state=4 if receipt['won'] else 0,
              games_completed=int(receipt['won']), data=receipt['data'], **{MOMENT_RESULT_OPERAND: 0})
    return envelope(mini_xml(response)), 'moment score'


def moment_reward_paid(progress, *, exclude=None):
    # Saves from r20 and earlier carry no flag: a won receipt there was paid.
    return bool(progress and (progress.get('paid') or any(
        receipt['won'] for key, receipt in progress.get('receipts', {}).items() if key != exclude)))


def settle_program_moment(state, moment_id):
    affinity_complete_rows(state, 'moment', 'moment_id', moment_id)  # A chapter Moment row counts once.
    for program in active_title_content().programs.values():
        for stage in program['stages']:
            link = stage.get('moment_goal')
            if link is None or moment_id not in (link['moment_id'], *link.get('extra_moment_ids', ())):
                continue
            # The linked one-unit goal can be reached through either route.
            # This awards the ordinary program tiers without touching dailies or TA.
            settle_authored_programs(state, {str(link['credit_mission_id']): 1}, program_id=program['id'])
            saved = authored_program_state(state['profile'], program)
            if saved:
                wins = saved.setdefault('moment_wins', [])
                if moment_id not in wins:
                    wins.append(moment_id)
            return


def moment_browser_complete(state, mid):
    progress = state.get('ordinary_moments', {}).get(str(mid), {})
    reset_after = progress.get('reset_after', 0)
    return any(receipt['won'] and int(key.partition(':')[0]) > reset_after
               for key, receipt in reversed(progress.get('receipts', {}).items()))


def moment_browser_reset(mid):
    state = load_state(migrate_team=False)
    progress = state.get('ordinary_moments', {}).get(str(mid))
    if progress and progress['attempt'] > progress.get('reset_after', 0):
        attempt = progress['attempt']
        progress['reset_after'] = attempt
        # Consume an unfinished attempt too, so a delayed score cannot pay it.
        progress['receipts'].setdefault(f'{attempt}:0', {'won': False, 'data': MOMENT_EMPTY_TOTALS})
        save_state(state)
    if PROGRAM_MOMENT_LAUNCH.get() == mid:
        PROGRAM_MOMENT_LAUNCH.set(None)
        PROGRAM_MOMENT_OPPONENT.set(None)


def moment_browser_index(index, query, field):
    if field not in query:
        return list(index.values())
    ids = dict.fromkeys(showdown_number(part.strip()) for part in str(query[field]).split(','))
    return [index[mid] for mid in ids if mid in index]


MOMENT_BROWSER_METHODS = ('get_checksum', 'get_groups_list', 'view_groups', 'view_sets', 'view_missions',
                          'view_group_progress', 'view_set_progress')


def moment_browser_reply(method, query, content):
    groups = content.moment_groups
    if not groups:
        return None
    recorded = content.schema_version >= MOMENT_SCREEN_SCHEMA
    response = ET.Element('response')
    if method == 'get_checksum':
        definitions = (groups, content.moments, content.situations)
        checksum = hashlib.sha256(json.dumps(definitions, sort_keys=True).encode()).hexdigest()
        mini_node(response, 'Checksum', value=checksum)
    elif method == 'get_groups_list':
        mini_node(response, 'SinglesMissionGroups', ids=','.join(map(str, groups)))
    elif method == 'view_groups':
        container = ET.SubElement(response, 'SinglesMissionGroups')
        for group in moment_browser_index(groups, query, 'group_ids'):
            texture = authored_texture(group['texture_name'])
            # Schema 19 orders the screen as recorded (the eboot reads 'order' and 'Order').
            order = {'order': list(groups).index(group['id'])} if recorded else {}
            mini_node(container, 'Group', id=group['id'], name=group['name'], Description=group['description'],
                      textureLarge=texture, textureSmall=texture, unlockCriteriaInitialState=2, unlockCriteriaType=0, unlockCriteriaDesc='', unlockCriteriaDetail='{}',
                      TimeText='', EndDate=0, **order)
    elif method == 'view_sets':
        for group in moment_browser_index(groups, query, 'group_ids'):
            container = ET.SubElement(response, 'SinglesMissionGroup')
            for index, row in enumerate(group['sets'].values()):
                texture = authored_texture(row['texture_name'])
                order = {'Order': index} if recorded else {}
                mini_node(container, 'Set', Id=row['id'], GroupId=group['id'], Name=row['name'],
                          Description=row['description'], TextureLarge=texture, TextureSmall=texture,
                          UnlockCriteriaInitialState=2, UnlockCriteriaType=0, NumGames=len(row['moment_ids']),
                          UnlockCriteriaDesc='', UnlockCriteriaDetail='{}', TimeText='', EndDate=0, **order)
    else:
        sets = {sid: row for group in groups.values() for sid, row in group['sets'].items()}
        if method == 'view_missions':
            selected = moment_browser_index(sets, query, 'set_ids')
            ids = tuple(mid for row in selected for mid in row['moment_ids'])
            BROWSER_MOMENT_CONTEXT.set(ids)
            PROGRAM_MOMENT_CONTEXT.set(ids or None)
            PROGRAM_MOMENT_LAUNCH.set(None)
            saved = load_state(migrate_team=False).get('ordinary_moments', {}) if recorded else {}
            for row in selected:
                container = mini_node(response, 'SinglesMissionSet', set_id=row['id'])
                for order, mid in enumerate(row['moment_ids']):
                    moment = content.moments[mid]
                    program_moment_definition(container, moment, content.situations[moment['situation_id']],
                                              order=order, recorded=recorded,
                                              paid=moment_reward_paid(saved.get(str(mid))))
        else:
            state = load_state(migrate_team=False)
            if method == 'view_group_progress':
                container = ET.SubElement(response, 'SinglesGroupProgress')
                for group in moment_browser_index(groups, query, 'group_ids'):
                    done = all(moment_browser_complete(state, mid)
                               for row in group['sets'].values() for mid in row['moment_ids'])
                    mini_node(container, 'Group', group_id=group['id'], state=4 if done else 2)
            else:
                container = ET.SubElement(response, 'SinglesSetProgress')
                for row in moment_browser_index(sets, query, 'set_ids'):
                    done = all(moment_browser_complete(state, mid) for mid in row['moment_ids'])
                    mini_node(container, 'Set', set_id=row['id'], state=4 if done else 2)
    return envelope(mini_xml(response)), 'moment browser'


def program_moment_reply(name, params):
    relevant = ('singles_mission.view_missions_by_ids', 'singles_mission.view_situations',
                'arena_tutorial.singles_mission.view_situations', 'singles_mission.view_progress',
                'singles_mission.view_teams', 'singles_mission.score_post', 'singles_mission.reset_mission',
                'arena_team.view', 'textures.screen')
    namespace, _, method = name.rpartition('.')
    browser = namespace == 'singles_mission' and method in MOMENT_BROWSER_METHODS
    if name not in relevant and not browser:
        return None
    query = params_of(params)
    if not isinstance(query, dict):
        return None
    if name == 'textures.screen':
        if str(query.get('screen', '')).lower() == 'dd_navdiamonddynasty':
            PROGRAM_MOMENT_CONTEXT.set(None)
            PROGRAM_MOMENT_OPPONENT.set(None)
            PROGRAM_MOMENT_LAUNCH.set(None)
            BROWSER_MOMENT_CONTEXT.set(())
        return None
    if name == 'arena_team.view':
        opponent = PROGRAM_MOMENT_OPPONENT.get()
        if (opponent is not None and 'player_id' not in query and 'mini_run_id' not in query
                and showdown_number(query.get('team_id')) == opponent
                and showdown_number(query.get('squad_type', 0)) in (0, 4)):
            body = view_by_team(params)
            if body:
                return envelope(body), 'moment opponent'
        return None
    content = active_title_content()
    if browser:
        return moment_browser_reply(method, query, content)
    if name == 'singles_mission.view_teams':
        if 'raid_team_id' in query:
            return None
        team = showdown_number(query.get('team_ids'))
        for moment in content.moments.values():
            if moment['team_id'] == team:
                return program_moment_launch(moment)
        return None
    if name in ('singles_mission.score_post', 'singles_mission.reset_mission'):
        moment = content.moments.get(showdown_number(query.get('mission_id')))
        if moment is None:
            return None
        if name == 'singles_mission.score_post':
            return program_moment_score(moment, query)
        if moment['id'] in BROWSER_MOMENT_CONTEXT.get():
            moment_browser_reset(moment['id'])
        return envelope('<response/>'), 'moment reset'

    if name.endswith('view_missions_by_ids'):
        key = 'moment_ids'
    elif name.endswith('view_progress'):
        key = 'mission_ids'
    else:
        key = 'situation_ids'
    if key in query:
        ids = [showdown_number(part.strip()) for part in str(query[key]).split(',')]
        if key == 'situation_ids':
            ids = [m['id'] for m in content.moments.values() if m['situation_id'] in ids]
    else:
        ids = PROGRAM_MOMENT_CONTEXT.get() or ()
    selected = [content.moments[mid] for mid in dict.fromkeys(ids) if mid in content.moments]
    if name.endswith('view_missions_by_ids'):
        PROGRAM_MOMENT_CONTEXT.set(tuple(row['id'] for row in selected) or None)
    if not selected:
        return None
    response = ET.Element('response')
    if name.endswith('view_missions_by_ids'):
        parent = ET.SubElement(response, 'SinglesMissionSet')
        recorded = content.schema_version >= MOMENT_SCREEN_SCHEMA
        saved = load_state(migrate_team=False).get('ordinary_moments', {}) if recorded else {}
        for row in selected:
            program_moment_definition(parent, row, content.situations[row['situation_id']], recorded=recorded,
                                      paid=moment_reward_paid(saved.get(str(row['id']))))
    elif name.endswith('view_progress'):
        parent = ET.SubElement(response, 'SinglesMissionProgress')
        browser_ids = BROWSER_MOMENT_CONTEXT.get()
        state = load_state(migrate_team=False) if browser_ids else {}
        # State 4 displays completion (0xbe1be1), but games_completed indexes
        # OptionsList (0xc83f2a). Every replay needs index zero and fresh criteria.
        for row in selected:
            won = row['id'] in browser_ids and moment_browser_complete(state, row['id'])
            mini_node(parent, 'Mission', mission_id=row['id'], state=4 if won else (2 if row['id'] in browser_ids else 0), games_completed=0,
                      data=MOMENT_EMPTY_TOTALS)
    else:
        for row in selected:
            program_moment_situation(response, row, content.situations[row['situation_id']])
    return envelope(mini_xml(response)), 'moment content'


def showdown_start_node(state, run, query):
    index = showdown_number(query.get('node_index'))
    if not (showdown_ready(run) and showdown_terminal(run) is None
            and not showdown_draft_pending(run) and index == len(run.get('moment_results', []))):
        return False
    if run.get('pending_moment') != index or not run.get('pending_loss_on_resume'):
        run['pending_moment'] = index
        run['pending_loss_on_resume'] = True
        save_state(state)
    return True


def showdown_record_result(state, run, query):
    if (not showdown_ready(run) or showdown_terminal(run) is not None
            or showdown_number(query.get('raid_id')) != showdown_raid_id(run)
            or showdown_number(query.get('player_id')) != ACCOUNT_ID):
        return None
    index = showdown_number(query.get('node_index'))
    if index is None or index != run.get('pending_moment') or index != len(run.get('moment_results', [])):
        return
    raw = query.get('raid_success')
    if type(raw) not in (bool, int, str) or raw not in (True, False, 'true', 'false', '0', '1'):
        return
    won = raw in (True, 'true', '1')
    moment = showdown_moments(run)[index]
    clear_parallel_xp_result(state)
    if showdown_is_blue(run):
        del run['pending_moment']
        run.pop('pending_loss_on_resume', None)
        account = state['showdown']['blue_test']
        counters = account.setdefault('results', {}).setdefault(str(run['candidate']), {})
        result = 'wins' if won else 'losses'
        counters[result] = counters.get(result, 0) + 1
        if won:
            run['moment_results'].append(True)
            showdown_blue_rotate(account, run)
        save_state(state)
        return won
    if not won and not moment.ends_run_on_loss:
        # A blue Moment: a loss (or an abandoned attempt) leaves the tile open
        # for another try, as in the real game. Nothing is recorded or paid.
        del run['pending_moment']
        run.pop('pending_loss_on_resume', None)
        run['moment_retries'] = run.get('moment_retries', 0) + 1
        save_state(state)
        return 'retry'
    rounds = showdown_upgrade_options(run, index, moment) if won else ()
    rng = random.SystemRandom()
    for entry in rounds:
        entry['offers'] = rng.sample(entry['offers'], SHOWDOWN_CHOICES)
        run['draft'].append(entry)
    run.setdefault('moment_results', []).append(won)
    del run['pending_moment']
    run.pop('pending_loss_on_resume', None)
    if not won and moment.ends_run_on_loss:
        run['eliminated'] = True
    if won and (moment.stubs or moment.xp):
        profile = state.setdefault('profile', {})
        profile['stubs'] = profile.get('stubs', 0) + moment.stubs
        profile['xp'] = min(0xffffffff, profile.get('xp', 0) + moment.xp)
    if won:  # The hub can also send false to close an unfinished attempt (0xc870e2).
        affinity_record_game(state, f'showdown:{run["id"]}:{index}',
                             affinity_squad_clubs(current_squad(run['squad'])), True)
        if run.get('definition') and moment.kind == 4:
            settle_linked_program_goal(state, run['definition']['program_credit'])
    # Store the result and wallet change together. The consumed index and the
    # terminal state reject retries, including after a reload.
    save_state(state)


def pinned_showdown_boss(item, roster):
    card = card_by_id(item) if item is not None else None
    if card and card['roster_player_id'] == roster and card['display_position'] in ('SP', 'RP', 'CP'):
        return card
    return None


def showdown_bind_opponent(run, cursor):
    moments = showdown_moments(run)
    if cursor >= len(moments):
        SHOWDOWN_OPPONENT.set(None)
        return
    moment = moments[cursor]
    if run.get('definition') and moment.kind == 4:
        SHOWDOWN_OPPONENT.set((moment.opponent, run['boss_item_id'], run['definition']['boss_roster_id']))
    else:
        SHOWDOWN_OPPONENT.set(moment.opponent)


def showdown_cpu_squad(index):
    squad = cpu_squad(index)
    binding = SHOWDOWN_OPPONENT.get()
    if not isinstance(binding, tuple) or binding[0] != index:
        return squad
    _, item, roster = binding
    boss = pinned_showdown_boss(item, roster)
    if boss is None or not squad[3]:
        return squad
    starters, relief = list(squad[3]), list(squad[4])
    first = starters[0]
    # Slot 0 is the starter selected by PerGameOptions. When another Doval
    # variant was already on the Giants roster, exchange its slot with the
    # displaced starter to keep 26 distinct players and all pitching slots.
    starters[0] = boss
    for group, start in ((starters, 1), (relief, 0)):
        for slot in range(start, len(group)):
            if group[slot]['roster_player_id'] == roster:
                group[slot] = first
                return (*squad[:3], starters, relief)
    return (*squad[:3], starters, relief)


def showdown_shared(name, params):
    tutorial = 'arena_tutorial.singles_mission.'
    relevant = ('singles_mission.view_missions_by_ids', 'singles_mission.view_teams',
                tutorial + 'view_situations', 'textures.screen', 'arena_team.view')
    if name not in relevant:
        if name.startswith(tutorial):
            SHOWDOWN_SITUATION_RUN.set(None)
            SHOWDOWN_OPPONENT.set(None)
        return None
    query = params_of(params)
    if not isinstance(query, dict):
        return None
    if name == 'textures.screen':
        screen = str(query.get('screen', '')).lower()
        if screen == 'dd_navdiamonddynasty':
            SHOWDOWN_BLUE_GAME.set(False)
        if screen not in ('r_progress', 'r_startnew', 'r_draft', 'r_perks'):
            SHOWDOWN_SITUATION_RUN.set(None)
            SHOWDOWN_OPPONENT.set(None)
        return None
    if name == 'arena_team.view':
        # The Singles queue can choose the generic team view module for the
        # CPU (0xb57a68). A preceding raid roster request scopes this lookup.
        # The by-team route already serves clubs.
        opponent = SHOWDOWN_OPPONENT.get()
        if isinstance(opponent, tuple):
            opponent = opponent[0]
        if (opponent is not None and 'player_id' not in query and 'mini_run_id' not in query
                and showdown_number(query.get('team_id')) == opponent
                and showdown_number(query.get('squad_type')) in (0, 4)):
            try:
                inner = view_by_team(params)
                if inner:
                    return envelope(inner), 'showdown opponent'
            except Exception as error:
                print(f'Showdown opponent failed ({type(error).__name__})', file=sys.stderr)
            return envelope(status=1, message='The local Showdown opponent could not be prepared.'), 'refused'
        return None
    if name == 'singles_mission.view_missions_by_ids':
        ids = {showdown_number(part.strip()) for part in str(query.get('moment_ids', '')).split(',')}
        blue = SHOWDOWN_BLUE_TEST and ids <= {moment.identifier for moment in showdown_blue_order(0)}
        if blue or ids <= {moment.identifier for moment in SHOWDOWN_LEGACY_MOMENTS}:
            try:
                account = load_state().get('showdown', {})
                run = (account.get('blue_test', {}) if blue else account).get('run')
                return envelope(showdown_mission_definitions(ids, run, blue=blue)), 'showdown definitions'
            except Exception as error:
                print(f'Showdown definitions failed ({type(error).__name__})', file=sys.stderr)
                return envelope(showdown_mission_definitions(ids, blue=blue)), 'showdown neutral'
        if None not in ids:
            account = load_state(migrate_team=False).get('showdown', {})
            runs = {raid_id: entry['run'] for raid_id, entry in showdown_authored_accounts(account) if entry.get('run')}
            definitions = dict(active_title_content().showdowns)
            definitions.update((raid_id, run['definition']) for raid_id, run in runs.items())
            for raid_id, definition in definitions.items():
                if ids <= {node['identifier'] for node in definition['moments']}:
                    run = runs.get(raid_id)
                    return envelope(showdown_mission_definitions(ids, run, definition=definition)), 'showdown definitions'
        SHOWDOWN_SITUATION_RUN.set(None)
        SHOWDOWN_OPPONENT.set(None)
        return None
    situations = name == tutorial + 'view_situations'
    identifier = SHOWDOWN_SITUATION_RUN.get() if situations else query.get('raid_team_id')
    if not showdown_id(identifier) or showdown_id(identifier) == '0' * 32:
        return None
    try:
        state = load_state()
        team_query = {'team_id': identifier}
        account = showdown_entry_account(state.get('showdown', {}), team_query)
        run = showdown_run_for(account.get('run'), team_query)
        if not showdown_ready(run):
            body = '<response><Situations/></response>' if situations else showdown_neutral('raids.view_team')
            return envelope(body), 'showdown neutral'
        if situations:
            return envelope(showdown_situations(run)), 'showdown situations'
        body = showdown_team_reply(state, run)
        cursor = len(run.get('moment_results', []))
        showdown_bind_opponent(run, cursor)
        return envelope(body), 'showdown drafted roster'
    except Exception as error:
        print(f'Showdown {name} failed ({type(error).__name__})', file=sys.stderr)
        if situations:
            return envelope('<response><Situations/></response>'), 'showdown neutral'
        return envelope(status=1, message='The local Showdown roster could not be prepared.'), 'refused'


def showdown_neutral(name, run=None):
    if name == 'raids.enter':
        return showdown_catalogue()
    if name == 'raids.get_picks':
        return showdown_picks()
    if name == 'raids.pick_card':
        return '<response><raid pick_accepted="0"/></response>'
    if name in ('raids.get_progress', 'raids.update_progress', 'raids.join_team'):
        response = ET.Element('response')
        if name == 'raids.update_progress':
            ET.SubElement(ET.SubElement(response, 'NodeRewards'), 'PlayerItems')
        if name == 'raids.join_team':
            ET.SubElement(response, 'TeamId').text = run['id'] if run else ''
        showdown_progress(response, run)
        return mini_xml(response)
    if name == 'raids.view_lineup':
        return ('<response><arena_lineups name="STARTER" draft_state="0" draft_max="0" '
                'is_dd="1" is_season_squad="0" has_ineligible_set="0" has_dh="1" capt_pos="0" capt_pit="0" '
                'curr_season_eligible="1" ovr_limit="99"><season short_name="1" name="Season 1"/>'
                '<stats ovr="0" con="0" pwr="0" spd="0" def="0" pit="0"/>'
                '<lineup/><bench/><starters/><relief/></arena_lineups></response>')
    if name == 'raids.view_team':
        response = ET.Element('response')
        mini_node(response, 'arena_team', id=DD_TEAM_ID, name=SHOWDOWN_NAME, location='', abbreviation='LOC',
                  has_dh=1, is_logo_approved='true', mini_cpu=0, wins=0, losses=0, draft_state=0, capt_pos=0,
                  capt_pit=0, home_uniform_team_id=0, away_uniform_team_id=0)
        mini_node(response, 'arena_players', total=0, appearance_names='', attribute_names=RATING_NAMES,
                  stat_names='ENERGY')
        return mini_xml(response)
    if name == 'raids.rarity_counts':
        response = ET.Element('response')
        counts = ET.SubElement(response, 'counts')
        for index, _ in enumerate(POSAMT_ORDER):
            position = mini_node(counts, 'position', id=index)
            for rarity in range(5):
                mini_node(position, 'rarity', id=rarity, amount=0)
        squads = mini_node(response, 'squads', active=0, has_curr_szn_squad=0)
        mini_node(squads, 'squad', id=0, name=SHOWDOWN_NAME, ovr=0, is_active=1, is_season_squad=0, season_name='')
        options = ET.SubElement(response, 'squad_options')
        ET.SubElement(options, 'existing')
        ET.SubElement(options, 'new')
        return mini_xml(response)
    return {
        'raids.start_node': '<response><raid started="0"/></response>',
        'raids.check_for_draft': '<response><raid needs_draft="0"/></response>',
        'raids.get_filter': '<response><search_filters/></response>',
        'raids.filter_inventory': '<response><arena_cards count="0" total="0"/>'
                                  '<page_stats cur_page="1" max_page="1" total="0" per_page="4"/></response>',
        'raids.captain_info': '<response><captain active="0" enabled="0"/></response>',
    }.get(name)


def showdown_reply(name, params):
    if not name.startswith('raids.'):
        return showdown_shared(name, params)
    if name in ('raids.enter', 'raids.create_team', 'raids.start_node'):
        PROGRAM_MOMENT_LAUNCH.set(None)
    try:
        query = params_of(params)
        if not isinstance(query, dict):
            raise ShowdownRefusal('Invalid Showdown request.')
        state = load_state()
        account = state.get('showdown', {'version': 1})
        if account.get('version') != 1:
            raise ShowdownRefusal('This Showdown save version is unavailable.')
        root_account = account
        account = showdown_entry_account(account, query)
        run = account.get('run')
        kind = 'made'
        if name == 'raids.enter':
            SHOWDOWN_SITUATION_RUN.set(None)
            SHOWDOWN_OPPONENT.set(None)
            SHOWDOWN_BLUE_GAME.set(False)
            inner = showdown_catalogue(root_account.get('run'), root_account.get('blue_test'), authored=root_account)
        elif name == 'raids.create_team':
            created = showdown_create(state, root_account, query)
            inner = f'<response><TeamId>{created["id"]}</TeamId></response>'
        elif name == 'raids.pick_card':
            requested = showdown_id(query.get('raid_team_id', query.get('team_id')))
            matched = run and requested == showdown_id(run['id'])
            accepted = bool(matched and showdown_pick(state, run, query))
            if accepted and showdown_ready(run):
                SHOWDOWN_SITUATION_RUN.set(run['id'])
            inner = f'<response><raid pick_accepted="{int(accepted)}"/></response>'
        elif name in ('raids.pay_entry_fees', 'raids.abandon'):
            abandoned = showdown_id(account.get('last_abandoned'))
            if name == 'raids.abandon' and abandoned and showdown_id(query.get('team_id')) == abandoned:
                return envelope('<response><raid abandoned="1"/></response>'), 'made'
            run = showdown_run_for(run, query, required=True)
            if name == 'raids.pay_entry_fees':
                inner = showdown_pay(state, run, query)
            else:
                if showdown_is_blue(run):
                    showdown_blue_rotate(account, run)
                    SHOWDOWN_BLUE_GAME.set(False)
                account.update(run=None, last_abandoned=run['id'])
                save_state(state)
                SHOWDOWN_SITUATION_RUN.set(None)
                SHOWDOWN_OPPONENT.set(None)
                inner = '<response><raid abandoned="1"/></response>'
        else:
            run = showdown_run_for(run, query)
            if name == 'raids.start_node':
                SHOWDOWN_SITUATION_RUN.set(None)
                SHOWDOWN_OPPONENT.set(None)
                if not showdown_id(query.get('team_id')):
                    run = None
                if showdown_start_node(state, run, query):
                    # This native ACK has no response-body reader (0x9e8460).
                    inner = '<response><raid started="1"/></response>'
                    diagnostic = showdown_is_blue(run)
                    SHOWDOWN_BLUE_GAME.set(diagnostic)
                    if run.get('definition'):
                        showdown_bind_opponent(run, run['pending_moment'])
                    if diagnostic:
                        moment = showdown_moments(run)[run['pending_moment']]
                        kind = f'blue test started {showdown_blue_log(moment)} success=pending'
                    else:
                        kind = f'showdown started node={run["pending_moment"]}'
                else:
                    inner = showdown_neutral(name)
                    kind = 'showdown neutral'
                    index = showdown_number(query.get('node_index'))
                    if run and index is not None and 0 <= index < len(run.get('moment_results', [])):
                        kind = f'showdown ignored settled node={index}'
            elif name == 'raids.update_progress':
                if not showdown_id(query.get('team_id')):
                    run = None
                previous = len(run.get('moment_results', [])) if run else 0
                diagnostic_result = showdown_record_result(state, run, query)
                results = run.get('moment_results', []) if run else []
                kind = 'showdown neutral'
                if showdown_is_blue(run) and diagnostic_result is not None:
                    moment = showdown_moments(run)[previous]
                    disposition = 'advance' if diagnostic_result else 'retry'
                    kind = (f'blue test result {showdown_blue_log(moment)} '
                            f'success={int(diagnostic_result)} {disposition}')
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                elif diagnostic_result == 'retry':
                    kind = f'showdown result node={previous} success=0 retry'
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                elif len(results) > previous:
                    banked = showdown_banked_runs(run)
                    kind = f'showdown result node={previous} success={int(results[-1])} banked={banked}'
                    terminal = showdown_terminal(run)
                    if terminal is not None:
                        kind += ' completed' if terminal == 3 else ' defeated'
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                    if run.get('definition'):
                        SHOWDOWN_OPPONENT.set(None)
                inner = showdown_neutral(name, run)
            elif name == 'raids.get_picks':
                inner = showdown_picks(run)
                if showdown_draft_pending(run) and showdown_ready(run):
                    kind = f'showdown upgrade round={len(run["picks"]) + 1}/{len(run["draft"])}'
            elif name == 'raids.view_lineup' and run:
                inner = showdown_lineup(run)
            elif name == 'raids.check_for_draft':
                needs_draft = int(showdown_draft_pending(run))
                if showdown_ready(run):
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                inner = f'<response><raid needs_draft="{needs_draft}"/></response>'
                kind = f'showdown needs_draft={needs_draft}'
            elif name == 'raids.view_team' and run:
                inner = showdown_team_reply(state, run)
            elif name == 'raids.rarity_counts':
                squad = run['squad'] if run else {}
                inner = rarity_counts(params, squad, {'name': SHOWDOWN_NAME})
            else:
                if name == 'raids.get_progress' and showdown_ready(run):
                    if showdown_is_blue(run) and 'pending_moment' not in run:
                        SHOWDOWN_BLUE_GAME.set(False)
                    SHOWDOWN_SITUATION_RUN.set(run['id'])
                    results = run.get('moment_results', [])
                    cursor = len(results)
                    next_node = (f'{cursor} moment={showdown_moments(run)[cursor].identifier}'
                                 if showdown_terminal(run) is None else 'none')
                    kind = f'showdown progress next_node={next_node} banked={showdown_banked_runs(run)}'
                inner = showdown_neutral(name, run)
        if not inner:
            if name == 'raids.skip_ahead':
                raise ShowdownRefusal('Play each rally before entering the final boss.')
            raise ShowdownRefusal('This Showdown action is not available on the local server.')
        return envelope(inner), kind
    except Exception as error:
        if not isinstance(error, ShowdownRefusal):
            print(f'Showdown {name} failed ({type(error).__name__})', file=sys.stderr)
        neutral = showdown_neutral(name)
        if neutral is not None:
            return envelope(neutral), 'showdown neutral'
        message = str(error) if isinstance(error, ShowdownRefusal) else 'The local Showdown request could not be completed.'
        return envelope(status=1, message=escape_mini_attr(message)), 'refused'


# ---------------------------------------------------------------- My Inventory: items that are not player cards
# Study: reports\online\proposals\inventory-numbering.md (2026-11-19). type_id: 0 MLB player,
# 1 stadium, 2 equipment, 3 sponsorship, 4 card pack, 5 souvenir, 6 choice pack, 7 unlockable, 8 perk, 9 archetype,
# 10 stadium prop, 11 pitch. Every item is drawn by the same card template. Operands that MUST be numbers on a row:
# type_id, is_live_set, captained; slot_type_id on equipment; sub_category_id on unlockables (10000-10008 choose
# the layout; 10005 profile icon reads texture_name_lg, 10006 banner reads texture_name_sm). Pictures are names
# looked up among the disc's CROSS\LIVE\*.WEBP stems and the front-end texture bank; a sponsorship draws its
# brand's logo from brand_id instead. Records come from the catalogue snapshot (and the disc's own item table for
# perks); which pictures exist is checked against the disc, with a generic picture of the kind as the fallback.
ITEM_TYPE = {'Stadium': 1, 'Equipment': 2, 'Sponsorship': 3, 'Unlockable': 7, 'Perk': 8}
ITEM_FILE = {'Stadium': 'stadium', 'Equipment': 'equipment', 'Sponsorship': 'sponsorship', 'Unlockable': 'unlockable', 'Perk': 'perk'}
ITEM_ID_BASE = {'Stadium': 200000, 'Equipment': 210000, 'Sponsorship': 220000, 'Unlockable': 230000, 'Perk': 240000}
STADIUM_ART = {'HUBERT_H_HUMPHREY_METRODOME': 'STADIUM_HUBERT_H_HUMPHREY', 'SOUTH_SIDE_PARK_NLB': 'STADIUM_SOUTHSIDE_PARK_NLB',
               'YANKEE_STADIUM_1976_2008': 'STADIUM_YANKEE_STADIUM_OLD', 'SPORTSMAN_S_PARK': 'STADIUM_SPORTSMANS_PARK'}
SLOT_ART = {0: 'COLLECT_EQUIPMENT_BATS', 1: 'COLLECT_EQUIPMENT_BATTINGGLOVES', 2: 'COLLECT_EQUIPMENT_FIELDINGGLOVES',
            3: 'COLLECT_EQUIPMENT_CLEATS', 4: 'COLLECT_EQUIPMENT_CATCHERMASKS', 5: 'COLLECT_EQUIPMENT_CHESTPROTECTORS',
            6: 'COLLECT_EQUIPMENT_LEGGUARDS', 7: 'COLLECT_EQUIPMENT_ELBOWGUARDS', 8: 'COLLECT_EQUIPMENT_SHINGUARDS',
            9: 'COLLECT_EQUIPMENT_WRISTGUARDS', 10: 'COLLECT_EQUIPMENT_COMPRESSIONSLEEVES', 11: 'COLLECT_EQUIPMENT_BATGRIPS',
            12: 'COLLECT_EQUIPMENT_EYEWEAR', 13: 'COLLECT_EQUIPMENT_RITUALS', 14: 'COLLECT_EQUIPMENT_SOCKS'}
UNLOCKABLE_ART = {10000: 'COLLECT_UNLOCKABLES_ANIMATIONS', 10004: 'COLLECT_UNLOCKABLES_ANIMATIONS', 10001: 'COLLECT_UNLOCKABLES_STADIUMSOUNDS',
                  10002: 'COLLECT_UNLOCKABLES_AUDIOCALLS', 10003: 'COLLECT_UNLOCKABLES_AUDIOCALLS', 10007: 'COLLECT_UNIFORMS',
                  10008: 'COLLECT_UNIFORMS'}
PERK_CATEGORY = {'power': 0, 'contact': 0, 'vision': 0, 'clutch': 0, 'discipline': 0, 'bunt': 0, 'fielding': 1, 'arm': 1,
                 'reaction': 1, 'blocking': 1, 'speed': 2, 'steal': 2, 'baserunning': 2, 'break': 3, 'control': 3, 'velocity': 3,
                 'stamina': 3, 'k/9': 3, 'h/9': 3, 'bb/9': 3, 'hr/9': 3}      # GUESS from the perk's name: 0 hitting, 1 fielding, 2 baserunning, 3 pitching
_inventory = None


def _item_key(value):
    import html, re as _re
    text = html.unescape(str(value)).lower().replace('^r^', '').replace('^t^', '').replace('®', '').replace('™', '')
    return _re.sub(r'[^a-z0-9]', '', text)


def _item_slug(value):
    import html, re as _re
    text = html.unescape(str(value)).replace('®', '').replace('™', '').replace('&reg;', '').replace('&trade;', '')
    return _re.sub(r'[^A-Z0-9]+', '_', text.upper()).strip('_')


def inventory_data():
    """Disc indexes and catalogue records for the non-card item kinds (built once)."""
    global _inventory
    if _inventory is not None:
        return _inventory
    import ast
    import xml.etree.ElementTree as _ET
    disc = LAYOUT.base
    inv = {'brands': {}, 'slots': {}, 'stems': set(), 'perks': {}, 'records': {}, 'catalogue': {}}
    try:
        defs = _ET.parse(os.path.join(disc, 'FRONTEND', 'RTTS', 'INVENTORYDATA.XML'))
        inv['brands'] = {_item_key(x.get('name')): int(x.get('id')) for x in defs.findall('./brands/brand')}
        inv['brands'].update({'underarmour': 7, 'lizardskins': 16, 'lizardskin': 16, '100eyewear': 31, '100percent': 31, 'ariagear': 36,
                              'aria': 36, 'absolutelyridiculous': 36, 'cooperstown': 37, 'cooperstownbatco': 37, 'blast': 38,
                              'blastmotion': 38, 'newera': 39, 'force3': 40, 'force3progear': 40})
        for short, full in (('birdman', 'birdmanbats'), ('chandler', 'chandlerbats'), ('axe', 'axebat')):
            if full in inv['brands']:
                inv['brands'].setdefault(short, inv['brands'][full])
        inv['slots'] = {_item_key(x.get('name')): int(x.get('id')) for x in defs.findall('./slot_types/slot_type')}
        inv['slots'].update({'catchermask': 4, 'catchersmask': 4, 'batgrip': 11, 'batgrips': 11, 'legguard': 6, 'wristguard': 9,
                             'sock': 14, 'cleat': 3})
        for x in defs.findall("./items/item[@type_id='8']"):
            inv['perks'][_item_key(x.get('name'))] = dict(x.attrib)
        inv['stems'] = {f[:-5].upper() for f in os.listdir(os.path.join(disc, 'CROSS', 'LIVE')) if f.upper().endswith('.WEBP')}
        with open(os.path.join(disc, 'PS4', 'UI', 'FRONTEND', 'FRONTEND.TEX'), 'rb') as f:
            head = f.read(0x30)
            # Show 23: IFF0TX00 with 0xa0-byte entries. Show 24: TXSTPS4 (version 8) with 0xd0-byte
            # entries; without them the perk icons were unknown and Showdown refused its draft.
            stride = {b'IFF0TX00': 0xa0, b'TXSTPS4\0': 0xd0}.get(head[:8])
            if stride:
                for _ in range(struct.unpack_from('<I', head, 0x14)[0]):
                    inv['stems'].add(f.read(stride).split(b'\0', 1)[0].decode('ascii', 'replace').upper())
    except Exception as e:
        print('inventory: disc indexes incomplete (%r)' % (e,))
    if CARD_SOURCE == 'disc' or (LAYOUT.install and not os.path.isdir(CATALOGUE_DIR)):
        _inventory = inv
        return inv
    try:
        snap = CATALOGUE_DIR
        day = os.path.join(snap, sorted(os.listdir(snap))[-1])
        owned = {}
        ownfile = os.path.join(day, 'inventory-owned.json')
        if COLLECTION == 'mine' and os.path.exists(ownfile):
            owned = json.load(open(ownfile, encoding='utf-8'))['items']
        inv['equip_ownership_known'] = COLLECTION != 'mine' or bool(owned)
        for kind, short in ITEM_FILE.items():
            have = {r['uuid']: r for r in owned.get(short, [])} if owned else None
            rows = []
            catalogue = []
            path = os.path.join(day, 'items-%s.json' % short)
            if os.path.exists(path):
                for n, r in enumerate(sorted(json.load(open(path, encoding='utf-8')), key=lambda r: r['uuid'])):
                    item = dict(r, item_id=ITEM_ID_BASE[kind] + n, quantity=1, no_sell=0)
                    if kind == 'Equipment':
                        owned_record = have.get(r['uuid'], {}) if have is not None else {}
                        item['equip_no_sell'] = owned_record.get('no_sell', r.get('no_sell'))
                    catalogue.append(item)
                    if have is None or r['uuid'] in have:
                        qty = int(have[r['uuid']].get('qty', 1)) if have is not None else 1
                        rows.append(dict(item, quantity=qty,
                                         no_sell=1 if have is not None and str(have[r['uuid']].get('no_sell')) == 'True' else 0))
            elif have is not None:                       # perks: no catalogue file; the owned row's first cell is the name
                for n, r in enumerate(sorted(have.values(), key=lambda r: r['uuid'])):
                    cells = r.get('cells')
                    cells = ast.literal_eval(cells) if isinstance(cells, str) else (cells or [])
                    if cells:
                        rows.append({'uuid': r['uuid'], 'name': cells[0], 'rarity': 'Common', 'item_id': ITEM_ID_BASE[kind] + n,
                                     'quantity': int(r.get('qty', 1)), 'no_sell': 1 if str(r.get('no_sell')) == 'True' else 0})
            inv['records'][kind] = rows
            inv['catalogue'][kind] = catalogue or rows
    except Exception as e:
        print('inventory: catalogue records incomplete (%r)' % (e,))
    _inventory = inv
    return inv


def inventory_item(kind, r, **extra):
    """One <item .../> of a non-card kind, or None when a required operand cannot be given."""
    import ast, html
    inv = inventory_data()
    stems = inv['stems']
    name = html.unescape(str(r['name'])).replace('®', '').replace('™', '')
    a = {'id': r['item_id'], 'item_id': r['item_id'], 'uuid': r['uuid'], 'type_id': ITEM_TYPE[kind], 'name': name,
         'rarity_id': RARITY_ID.get(str(r.get('rarity', 'Common')).title(), 0), 'quantity': r['quantity'], 'no_sell': r.get('no_sell', 0),
         'is_live_set': 0, 'captained': 0, 'captain': 0, 'is_discovered': 0, 'has_rank_change': 0, 'in_squad': 0}
    if r.get('description'):
        a['description'] = html.unescape(str(r['description']))
    slug = _item_slug(r['name'])
    field, candidates = 'texture_name', []
    if kind in ('Equipment', 'Sponsorship'):
        brand = html.unescape(str(r.get('brand', ''))).replace('®', '').strip()
        a['brand_name'] = brand
        brand_id = inv['brands'].get(_item_key(brand))
        if brand_id is not None:
            a['brand_id'] = brand_id
    if kind == 'Stadium':
        for src, dst in (('built', 'built'), ('surface', 'display_grass'), ('elevation', 'display_elevation'), ('capacity', 'display_capacity')):
            if r.get(src) not in (None, ''):
                a[dst] = r[src]
        nlb = slug[4:] + '_NLB' if slug.startswith('NLB_') else slug
        candidates = [STADIUM_ART.get(nlb), 'STADIUM_' + nlb, 'COLLECT_STADIUMS_CLASSIC']
    elif kind == 'Equipment':
        slot = inv['slots'].get(_item_key(r.get('slot', '')))
        if slot is None:
            return None                                  # slot_type_id is an operand of the card template
        a['slot_type_id'], a['slot_type_name'], a['is_official'] = slot, r.get('slot', ''), 0
        lists = []
        for k in ('attribute_names', 'attribute_values'):
            v = r.get(k)
            try:
                v = ast.literal_eval(v) if isinstance(v, str) and v.strip().startswith('[') else (v or [])
            except (ValueError, SyntaxError):
                v = []
            lists.append(list(v) if isinstance(v, (list, tuple)) else [])
        pairs = list(zip(*lists))
        a['total_attributes'] = len(pairs)
        for i, (label, value) in enumerate(pairs):
            # The value must be a bare NUMBER: the panel formats it with COLOR_NEG (0xa1b0b3 inside 0xa1a970) and adds
            # the sign itself. The catalogue writes "+9"; sent as it was, that crashed Team Equipment in run 94.
            try:
                number = int(str(value).replace('+', '').strip())
            except ValueError:
                number = 0
            a['attribute_%d_short_name' % i], a['attribute_%d_value' % i] = label, number
        prefix = {0: 'BATSKIN_', 13: 'RITUAL_', 14: 'SOCK_'}.get(slot)
        candidates = [slug, prefix + slug if prefix else None, 'BAT3_' + slug if slot == 0 else None, SLOT_ART.get(slot),
                      'COLLECT_STARTER_EQUIPMENT']
    elif kind == 'Sponsorship':
        if r.get('bonus'):
            a['bonus_0_name'] = r['bonus']
        if 'brand_id' not in a:
            return None                                  # the face is the brand's logo; without it there is nothing to draw
    elif kind == 'Unlockable':
        try:
            sub = int(r['sub_category_id'])
        except (KeyError, TypeError, ValueError):
            return None                                  # sub_category_id is the SUBINT operand
        a['sub_category_id'] = sub
        a.update(equip_vanity(r, inv))
        if str(r.get('category_id', '')).lstrip('-').isdigit():
            a['category_id'] = int(r['category_id'])
        if sub == 10005:
            field, candidates = 'texture_name_lg', ['ICON_' + slug + '_LG', 'ICON_8BIT_LG']
        elif sub == 10006:
            field, candidates = 'texture_name_sm', ['PROFILEBANNER_' + slug + '_SM', 'PROFILEBANNER_80S_RETRO_SM']
        else:
            candidates = ['UNI_' + slug if sub in (10007, 10008) else None, slug, UNLOCKABLE_ART.get(sub), 'COLLECT_STARTER_UNLOCKABLE']
    else:                                                # a perk: the disc's own definition supplies picture and text
        d = inv['perks'].get(_item_key(r['name']), {})
        if d.get('description') and 'description' not in a:
            a['description'] = d['description']
        if d.get('rarity_id', '').isdigit():
            a['rarity_id'] = int(d['rarity_id'])
        words = _item_key(a.get('description', '') + ' ' + name)
        a['attribute_category'] = next((v for k, v in PERK_CATEGORY.items() if _item_key(k) in _item_key(name)),
                                       next((v for k, v in PERK_CATEGORY.items() if _item_key(k) in words), 0))
        import re as _re
        plain = _re.sub(r'_(I|II|III|IV|V)$', '', slug)                # "Break III" uses the picture perk_icon_break
        level = {'I': 1, 'II': 2, 'III': 3}.get(slug[len(plain) + 1:])  # GUESS: level I bronze, II silver, III gold
        if level and not d.get('rarity_id', '').isdigit():
            a['rarity_id'] = level
        candidates = [d.get('texture_name'), 'PERK_ICON_' + slug, 'PERK_ICON_' + plain, 'COLLECT_UTILITY_PERKS']
    if candidates:
        pick = extra.get(field) or a.get(field) or next((s for s in candidates if s and s.upper() in stems), None)
        if pick is None:
            return None
        a[field] = pick
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    a.update(extra)
    return '<item %s/>' % ' '.join('%s="%s"' % (k, esc(v)) for k, v in a.items())


def owned_inventory_rows(kind, state=None):
    inventory = inventory_data()
    base = inventory['records'].get(kind, [])
    if state is None:
        state = load_state()
    gains = state.get('pack_shop', {}).get('gained_items', {}).get(kind, {})
    if not gains:
        return base
    by_uuid = {row['uuid']: row for row in base}
    for row in inventory['catalogue'].get(kind, []):
        card_id = row['uuid']
        gained = gains.get(card_id, 0)
        if gained:
            original = by_uuid.get(card_id)
            by_uuid[card_id] = dict(original or row, quantity=(original['quantity'] if original else 0) + gained,
                                    no_sell=original.get('no_sell', 0) if original else 1)
    return list(by_uuid.values())


# Definition-backed equipment. These are JSON model types, not inventory slot IDs.
EQUIP_MODEL_TYPE = (0, 1, 3, 2, 10, 11, 15, 9, 12, 14, 13, 8, 7, None, None)
EQUIP_ALLOW_NEUTRAL = True
EQUIP_STOCK = os.path.join(LAYOUT.base, 'FRONTEND')


class Wearable(NamedTuple):
    slot: int
    fields: dict
    stats: list
    matched: bool


def equip_values(record, attr_ids):
    """Pair real display labels with the native stat IDs and signed integer values."""
    import ast
    def sequence(k):
        value = record.get(k, [])
        if isinstance(value, str):
            value = ast.literal_eval(value) if value.strip() else []
        if not isinstance(value, (list, tuple)):
            raise ValueError('invalid equipment attribute list')
        return value

    if 'attribute_names' not in record or 'attribute_values' not in record:
        return None
    try:
        labels, values = sequence('attribute_names'), sequence('attribute_values')
        if len(labels) != len(values) or len(values) > 5:
            return None
        stats = []
        for label, value in zip(labels, values):
            if not re.fullmatch(r'[+-]?[0-9]+', str(value).strip()):
                return None
            number = int(value)
            # The team-slot copy sign-extends the low byte of each attribute value.
            if not -128 <= number <= 127:
                return None
            idx = attr_ids.get(_item_key(label))
            if idx is None:
                return None
            stats.append((idx, str(label), number))
        return stats
    except (SyntaxError, ValueError, TypeError):
        return None


def equip_registry():
    inv = inventory_data()
    cache_key = ('equip_registry', EQUIP_ALLOW_NEUTRAL)
    if cache_key in inv:
        return inv[cache_key]
    empty = {'equipment':{}, 'uniforms':{}, 'stock_perks':{}, 'native_ids':set(),
             'version':None, 'xml':'<response/>', 'hidden':{}}
    if not (inv.get('catalogue', {}).get('Equipment') or inv['records'].get('Equipment')):
        return empty
    try:
        info = build_equip_registry(inv)
    except (OSError, ET.ParseError, ValueError, KeyError, TypeError) as error:
        print(f'equipment definitions unavailable ({type(error).__name__})', file=sys.stderr)
        return empty
    inv[cache_key] = info
    return info


# The .PS4 option rows link a native appearance property/style to a named TEX
# descriptor. The equipment inventory slot enum is different from both.
FACE_PROPERTIES = (278, 293, 266, 379, 397, 407, 412, 304, 313, 341, 346, 284, 325)
FACE_GENERICS = ('GENERIC_BAT_1','GENERIC_BG_1','GENERIC_FG_1','GENERIC_CLEAT_1',
                 'GENERIC_CM_TRADITIONAL','GENERIC_CP_1','GENERIC_LG_1','GENERIC_EG_SMALL',
                 'GENERIC_SHING_1','GENERIC_WG_1','GENERIC_CS_1','GENERIC_GRIP_1',
                 'GENERIC_SG_1','RITUAL_COIN','SOCK_STANCE_THESHOW23')


def face_key(value):
    import html
    return _item_key(re.sub(r'\^[A-Za-z]\^', '', html.unescape(str(value))))


def face_hash(text):
    h = 0
    for ch in text.lower():
        h = ((h << 8 | h >> 24) & 0xffffffff) ^ ord(ch)
    return h | 0x80000000


def face_model_codes(text):
    return {w.lower() for w in re.findall(r'[A-Za-z0-9]+',str(text))
            if len(w) >= 3 and any(c.isdigit() for c in w) and any(c.isalpha() for c in w)}


def face_model_key(text):
    # Only strip a colour suffix. A different model with the same brand stays distinct.
    return face_key(re.sub(r'(?:[\s(/,\-]+(?:black|white|navy|blue|red|grey|gray|green|yellow|pink|purple|orange|tan|brown)\b[)\s]*)+$',
                           '', str(text), flags=re.I))


class FaceFile(NamedTuple):
    path: str
    descriptor: bytes
    surface: bytes
    header: bytes
    offset: int
    size: int


def face_bank(path):
    """Index the v7 PS4 one-surface-per-image layout used by CreatePlayerOptions."""
    with open(path, 'rb') as f:
        head = f.read(48)
        if len(head) != 48 or head[:8] != b'IFF0TX00' or head[16:20] != b'PS4\0':
            raise ValueError('unexpected equipment texture bank')
        version, = struct.unpack_from('<I', head, 8)
        count, reserved, surfaces, packed, raw = struct.unpack_from('<5I', head, 20)
        data_start = 48 + 200 * count
        if version != 7 or reserved or surfaces != count or not 0 < count < 8192 or data_start + packed != os.fstat(f.fileno()).st_size:
            raise ValueError('unsupported equipment bank layout')
        descriptors = [f.read(160) for _ in range(count)]
        result = {}
        for desc in descriptors:
            surf = f.read(40)
            name = desc[:64].split(b'\0')[0].decode('ascii').upper()
            size, pos, raw_pos, raw_size = struct.unpack_from('<4I', desc, 0x50)
            if (pos + size > packed or raw_pos + raw_size > raw or size == 0
                    or struct.unpack_from('<I',desc,0x74)[0] != 1
                    or struct.unpack_from('<II',surf) != (0, raw_size)):
                raise ValueError('inconsistent equipment texture descriptor')
            result[name] = FaceFile(path, desc, surf, head, data_start + pos, size)
    return result


def face_payload(src):
    if not 0 < src.size <= 512*1024:
        raise ValueError('outside equipment picture budget')
    with open(src.path, 'rb') as f:
        f.seek(src.offset)
        body = f.read(src.size)
    if len(body) != src.size:
        raise ValueError('incomplete equipment picture')
    if not src.descriptor:
        if body[:4] != b'RIFF' or body[8:12] != b'WEBP':
            raise ValueError('invalid equipment WebP')
        return body, '.webp'
    # Rebase the two bank-relative payload offsets. Preserve the original native
    # descriptor, surface format, swizzle, and compressed pixels.
    head, desc = bytearray(src.header), bytearray(src.descriptor)
    pad = (-len(body)) % 16
    raw_size, = struct.unpack_from('<I', desc, 0x5c)
    struct.pack_into('<5I', head, 20, 1, 0, 1, len(body) + pad, raw_size)
    struct.pack_into('<II', desc, 0x54, 0, 0)
    return bytes(head + desc + src.surface + body + bytes(pad)), '.tex'


def face_options(path, stems):
    """Yield slot, style, original option label and its actual texture stem."""
    with open(path, 'rb') as f:
        data = f.read()
    base = data.index(b'VOIDASS0') + 16
    def ptr(at):
        return struct.unpack_from('<Q',data,at)[0]
    props = base + ptr(base+16)
    start, end = base + ptr(base+64), base + ptr(base+72)
    if not (props < start <= end <= len(data)) or (end-start) % 16:
        raise ValueError('unexpected equipment option table')
    hashes = {face_hash(s):s for s in stems}
    for tex, pair in struct.iter_unpack('<QQ',data[start:end]):
        prop, style = pair & 0xffff, pair >> 16
        if prop not in FACE_PROPERTIES or tex not in hashes:
            continue
        node = props + prop*88
        table = node + struct.unpack_from('<q',data,node+48)[0]
        pos = base + ptr(table+8*style)
        label = data[pos:data.index(b'\0',pos)].decode('utf-8', errors='replace')
        yield FACE_PROPERTIES.index(prop), style, label, hashes[tex]


def equipment_face_index(disc, update):
    sources, exact, variants, codes, brands = {}, {}, {}, {}, {}
    aliases = {'ls':'louisvilleslugger','rawling':'rawlings',
               'ua':'underarmour','underarmor':'underarmour','cooperstownbatco':'cooperstown',
               'cooperstownbat':'cooperstown','birdmanbats':'birdman','chandlerbats':'chandler',
               'dingerbats':'dinger','axebat':'axe','p100':'100percent','100eyewear':'100percent'}
    def brand(name):
        k = face_key(name)
        return aliases.get(k,k)
    def add(table, key, stem):
        table.setdefault(key, []).append(stem)
    def label(slot, maker, text, stem):
        k = face_key(text)
        if not k or k.startswith('tba') or 'placeholder' in k or stem.startswith('GENERIC_'):
            return
        for word in {k,k.removeprefix(maker) if maker else k,k.removeprefix('batskin')} - {''}:
            add(exact, (slot, maker, word), stem)
            add(exact, (slot, '', word), stem)
        if maker:
            add(variants, (slot,maker,face_model_key(text).removeprefix(maker)), stem)
            for code in face_model_codes(text):
                add(codes,(slot,maker,code),stem)
            add(brands, (slot,maker), stem)

    # Sources are discovered under fixed package paths. The request never supplies a path.
    editions = []
    for is_update, root in ((False,disc),(True,update)):
        if root is None:
            continue
        folder = os.path.join(root,'CROSS','LIVE')
        try:
            filenames = sorted(os.listdir(folder))
        except OSError:
            filenames = []
        loose = set()
        for filename in filenames:
            stem, ext = os.path.splitext(filename.upper())
            if ext != '.WEBP' or not stem.startswith(('BATSKIN_', 'BAT3_', 'SOCK_', 'RITUAL_')):
                continue
            slot = 14 if stem.startswith('SOCK_') else 13 if stem.startswith('RITUAL_') else 0
            loose.add(stem)
            path = os.path.join(folder,filename)
            sources.setdefault(stem,(slot, is_update, path if is_update else None))
        ui = os.path.join(root,'PS4','UI','CREATEPLAYEROPTIONS')
        try:
            bank = face_bank(ui+'.TEX')
            opts = list(face_options(ui+'.PS4', bank))
        except (OSError, ValueError, struct.error):
            bank, opts = {}, []
        try:
            with open(os.path.join(root,'FRONTEND','EQUIPMENT','MLBEQUIPMENT.JSON'), encoding='utf-8-sig') as f:
                models = json.load(f)
        except (OSError,ValueError):
            models = {}
        makers = {r['id']:brand(r['name']) for r in models.get('makers',[])}
        rows = {(r['type'],r['style']):r for r in models.get('eqlist',[]) if r.get('enb')}
        for slot, style, title, stem in opts:
            sources.setdefault(stem,(slot, is_update, bank[stem]))
            row = rows.get((EQUIP_MODEL_TYPE[slot],style))
            maker = makers.get(row['brand'],'') if row else ''
            label(slot,maker,title,stem)
            if row and face_key(row['name']) != 'tbd':
                label(slot,maker,row['name'],stem)
        editions.append(loose)
    # Loose skin names are their own item pictures, even when the create-player
    # model table points several skins to the same generic thumbnail.
    loose_names = {}
    for stem in sorted(set.union(*editions)):
        slot = sources[stem][0]
        tail = stem.split('_',1)[1]
        key = face_key(tail)
        loose_names[slot,key] = stem
        if stem.startswith('SOCK_STANCE_'):
            loose_names[slot,key.removeprefix('stance')] = stem
            add(brands,(slot,'stance'),stem)
        for token in ('louisvilleslugger','victus','rawlings','cooperstown','dinger','ls'):
            if key.startswith(token):
                maker = brand(token)
                shortened = key[len(token):]
                if shortened:
                    add(exact,(slot,maker,shortened),stem)
                    add(brands,(slot,maker),stem)
                break
    return sources, loose_names, exact, variants, codes, brands, brand


def equipment_face_choices(row, index, slot):
    sources, loose, exact, variants, codes, brands, brand_key = index
    name = row['name']
    key = face_key(name).removeprefix('batskin')
    maker = brand_key(row.get('brand',''))
    if maker in ('', 'batskin', 'batskins'):
        # Some skins list "Bat Skin" as their brand; use a spelled-out maker
        # only when the item name actually starts with that brand.
        candidates = [b for s,b in brands if s == slot and key.startswith(b)]
        if candidates:
            maker = max(candidates, key=len)
    def own(stem):
        return 'own_update' if sources[stem][1] else 'own_disc'
    for field in ('texture_name','feimage'):
        stem = str(row.get(field,'')).strip().upper().removesuffix('.WEBP').removesuffix('.TEX')
        if stem in sources and sources[stem][0] == slot:
            yield stem, own(stem)
    keys = [key, key.removeprefix(maker) if maker else key]
    if slot == 0 and 'cityconnect' in key:
        tail = key.replace('cityconnect','').removeprefix('nike').removesuffix('nike')
        for abbr,city,team in MLB_TEAMS:
            short = {'ARI':'AZ','CHW':'CWS','WAS':'WSH'}.get(abbr,abbr)
            if tail in (face_key(city+team),face_key(team),face_key(abbr)):
                keys.insert(0,'cityconnect'+short.lower())
    if slot == 13 and key == 'goodlucktiki':
        keys.insert(0,'tiki')
    for k in keys:
        stem = loose.get((slot,k))
        if stem:
            yield stem, own(stem)
    ambiguous = []
    for k in keys:
        matches = list(dict.fromkeys(exact.get((slot,maker,k), []))) if maker else []
        if not matches:
            possible = set(exact.get((slot,'',k), []))
            if maker and (slot,maker) in brands:
                possible.intersection_update(brands[slot,maker])
            matches = sorted(possible) if len(possible) == 1 else []
        if len(matches) == 1:
            yield matches[0], own(matches[0])
        else:
            ambiguous.extend(matches)
    for stem in dict.fromkeys(ambiguous):
        yield stem, 'model_variant'
    model = face_model_key(name).removeprefix(maker)
    if maker and model:
        for stem in sorted(set(variants.get((slot,maker,model), []))):
            yield stem, 'model_variant'
        code_sets = [set(codes[slot,maker,c]) for c in face_model_codes(name) if (slot,maker,c) in codes]
        if code_sets:
            for stem in sorted(set.intersection(*code_sets)):
                yield stem, 'model_variant'
    if maker:
        for stem in sorted(set(brands.get((slot,maker), []))):
            yield stem, 'same_brand'
    generic = FACE_GENERICS[slot]
    if generic in sources:
        yield generic, 'slot_generic'


def equipment_faces():
    inv = inventory_data()
    if 'equipment_faces' in inv:
        return inv['equipment_faces']
    index = equipment_face_index(os.path.dirname(EQUIP_STOCK), UPDATE_DIR)
    sources = index[0]
    registry = {'entries':[], 'files':{}, 'choices':{}}
    records = {r['uuid']:r for r in inv.get('catalogue',{}).get('Equipment',[])}
    records.update((r['uuid'],r) for r in inv['records'].get('Equipment',[]))
    ids = {stem:61000000+i for i,stem in enumerate(sorted(sources))}
    ready, failed = set(), set()
    for uid, row in sorted(records.items()):
        raw_slot = _item_key(row.get('slot',''))
        slot = 0 if raw_slot in ('batskin','batskins') else inv['slots'].get(raw_slot)
        if slot not in range(15):
            continue
        for stem, reason in equipment_face_choices(row,index,slot):
            if stem in failed:
                continue
            source = sources[stem][2]
            if source is not None and stem not in ready:
                try:
                    if isinstance(source,str):
                        size = os.path.getsize(source)
                        if size > 512*1024:
                            raise ValueError('outside art ZIP budget')
                        source = FaceFile(source,b'',b'',b'',0,size)
                    payload, ext = face_payload(source)
                    if not register_picture(registry,stem,ids[stem],f'equip-{ids[stem]}',payload,ext):
                        raise ValueError('outside art ZIP budget')
                except (OSError,ValueError):
                    failed.add(stem)
                    continue
                ready.add(stem)
            registry['choices'][uid] = (stem, reason, slot)
            break
    inv['equipment_faces'] = registry
    return registry


def equipment_face_coverage():
    """Slot counts over owned identities and all catalogue faces; no persistent writes."""
    inv = inventory_data()
    try:
        state = load_state(migrate_team=False)
    except StateUnreadable:
        state = {}
    owned = {r['uuid'] for r in equip_owned_rows('Equipment',state if isinstance(state,dict) else {})
             if r['quantity'] > 0}
    choices = equipment_faces()['choices']
    records = {r['uuid']:r for r in inv.get('catalogue',{}).get('Equipment',[])}
    records.update((r['uuid'],r) for r in inv['records'].get('Equipment',[]))
    result = {}
    for uid,r in records.items():
        _, reason, slot = choices.get(uid, ('','unavailable',inv['slots'].get(_item_key(r.get('slot','')),-1)))
        counts = result.setdefault(slot, {'catalogue':{}, 'owned':{}})
        for scope in ('catalogue','owned') if uid in owned else ('catalogue',):
            counts[scope][reason] = counts[scope].get(reason,0) + 1
    return dict(sorted(result.items()))


def equip_description(text):
    import html
    clean = re.sub(r'\s*(?:<br\s*/?>|</p>\s*<p[^>]*>|[\r\n]+)\s*', ' ', html.unescape(text), flags=re.I)
    clean = re.sub(r'</?p(?:\s[^>]*)?>', '', clean, flags=re.I)
    return re.sub(r'(warm[- ]up partner)\s*(?=Happy Father)', r'\1. ', clean, flags=re.I).strip()


def equip_face(kind, record, **fields):
    try:
        if kind == 'Equipment':
            choice = equipment_faces()['choices'].get(record['uuid'])
            if choice is None:
                return None
            fields['texture_name'] = choice[0]
        xml = inventory_item(kind, record, **fields)
        return ET.fromstring(xml) if xml else None
    except (ValueError, ET.ParseError):
        return None


def build_equip_registry(inv):
    stock = ET.parse(os.path.join(EQUIP_STOCK, 'RTTS', 'INVENTORYDATA.XML')).getroot()
    with open(os.path.join(EQUIP_STOCK, 'EQUIPMENT', 'MLBEQUIPMENT.JSON'), encoding='utf-8') as f:
        models = json.load(f)
    art_types = stock.find('attribute_types')
    stat_labels = {int(e.get('id')):(e.get('name'),e.get('short_name')) for e in art_types}
    attrs = {_item_key(e.get(k)): int(e.get('id')) for e in art_types for k in ('name','short_name')
             if e.get(k) and int(e.get('id')) >= 0}
    attrs.update({'clutch':5, 'clt':5, 'bcl':5, 'pcl':21, 'vis':8, 'vision':8, 'platevis':8,
                  'battingcontact':1, 'battingpower':3, 'discipline':9, 'battingdiscipline':9,
                  'baserunningaggressiveness':14, 'bragg':14, 'aggressiveness':14,
                  'stealing':13, 'steal':13, 'fielding':17, 'reaction':18,
                  'dragbunt':7, 'bunt':6, 'accuracy':16, 'armacc':16, 'armstr':15})
    def brand_key(name):
        key = _item_key(name)
        return inv['brands'].get(key, key)
    makers = {r['id']: brand_key(r['name']) for r in models['makers']}
    by_model = {}
    neutral_types = set()
    for model in models['eqlist']:
        if not model['enb']:
            continue
        if model['brand'] == 0 and model['style'] == 0:
            neutral_types.add(model['type'])
        name = _item_key(model['name'])
        if name and name != 'tbd':
            k = model['type'], makers.get(model['brand']), name
            by_model.setdefault(k, set()).add(model['style'])

    info = {'equipment': {}, 'uniforms': {}, 'native_ids': set(), 'hidden': {},
            'items': stock.find('items')}
    all_rows = inv.get('catalogue', {})
    # Definitions include potentially grantable pack items. Owning a new pack item
    # changes the quantity response, never the meaning of a cached definition.
    records = {r['uuid']:r for r in all_rows.get('Equipment', [])}
    records.update((r['uuid'], r) for r in inv['records'].get('Equipment', []))
    for record in sorted(records.values(), key=lambda r: r['item_id']):
        is_bat_skin = _item_key(record.get('slot', '')) in ('batskin', 'batskins')
        slot = 0 if is_bat_skin else inv['slots'].get(_item_key(record.get('slot', '')))
        stats = equip_values(record, attrs)
        if slot is None or stats is None:
            info['hidden'][record['uuid']] = 'slot' if slot is None else 'stats'
            continue
        typ = EQUIP_MODEL_TYPE[slot]
        candidate = _item_key(record['name'])
        brand = _item_key(record.get('brand', ''))
        styles = by_model.get((typ, brand_key(brand), candidate), set())
        if not styles and brand and candidate.startswith(brand):
            styles = by_model.get((typ, brand_key(brand), candidate[len(brand):]), set())
        matched = len(styles) == 1
        sock = record.get('sock_type_id')
        if slot == 14 and str(sock).isascii() and str(sock).isdigit() and int(sock) in range(18):
            matched, style, sock = True, 0, int(sock)
        else:
            style = next(iter(styles)) if matched else 0
            sock = 0
        if not matched and not (EQUIP_ALLOW_NEUTRAL and (typ in neutral_types or slot == 14)):
            # Ritual has no drawable neutral model. Do not guess one.
            info['hidden'][record['uuid']] = 'model'
            continue
        face_record = dict(record, slot='Bat') if is_bat_skin else record
        face = equip_face('Equipment', face_record)
        if face is None:
            info['hidden'][record['uuid']] = 'face'
            continue
        fields = dict(slot_type_id=str(slot), servoy_equipment_id=str(style), sock_type_id=str(sock),
                      total_attributes=str(len(stats)))
        fields['description'] = equip_description(face.get('description', ''))
        fields['slot_type_name'] = face.get('slot_type_name')
        fields['style_name'] = record.get('style_name') or record['name']
        skin_label = any(_item_key(record.get(k,'')) in ('batskin','batskins')
                         for k in ('equipment_type','sub_category_name','type'))
        exact_skin = (face.get('texture_name','').upper().startswith('BATSKIN_')
                      and equipment_faces()['choices'][record['uuid']][1] in ('own_disc','own_update'))
        if slot == 0 and (is_bat_skin or skin_label or face.get('brand_id') == '19' or exact_skin):
            fields['brand_name'] = 'Bat Skin'
        else:
            fields['brand_name'] = face.get('brand_name', '')
        for i in range(5):
            idx, label, number = stats[i] if i < len(stats) else (-1, '', 0)
            full, short = stat_labels[idx] if idx >= 0 else ('', '')
            fields.update({f'attribute_{i}_id':str(idx), f'attribute_{i}_value':str(number),
                           f'attribute_{i}_name':full or label, f'attribute_{i}_short_name':short or label})
        iid = int(record['item_id'])
        native = {k:face.get(k,'') for k in ('id','type_id','rarity_id','name','description',
                                             'texture_name','is_official')}
        native.update(brand_id=face.get('brand_id','-1'), style_name=record['name'], is_new='0')
        native.update(fields)
        ET.SubElement(info['items'], 'item', native)
        info['equipment'][record['uuid']] = Wearable(slot, fields, stats, matched)
        info['native_ids'].add(iid)
    equip_other_definitions(info, inv, stock)
    stock.find('info').set('version', '')
    info['version'] = hashlib.sha256(ET.tostring(stock, encoding='utf-8')).hexdigest()
    stock.find('info').set('version', info['version'])
    info['xml'] = ET.tostring(stock, encoding='unicode')
    del info['items']
    return info


def equip_uniform_indexes():
    with open(MLB_UNIS, encoding='utf-8') as f:
        kits = json.load(f)['uniforms']
    by_pair, by_name = {}, {}
    for kit in kits:
        if kit['hideInFE'] or kit['caponly']:
            continue
        pair = kit['gameid'], kit['id']
        stem = ('UNI_' + kit['teamabb'] + '-' + kit['assetname']).upper()
        by_pair[pair] = stem
        keys = [stem]
        for club in (kit['teamabb'], kit['teamname']):
            for kit_name in (kit['dpy_name'], kit['assetname']):
                keys.extend((club + kit_name, club + str(kit['year']) + kit_name,
                             club + kit_name + str(kit['year'])))
        for k in keys:
            by_name.setdefault(_item_key(k), set()).add(pair)
    return by_pair, by_name


def equip_uniform(record, indexes):
    by_pair, by_name = indexes
    try:
        sub = int(record['sub_category_id'])
    except (KeyError, ValueError, TypeError):
        return None
    if sub not in (10007, 10008) and _item_key(record.get('sub_category_name','')) not in ('uniform','uniforms'):
        return None
    if 'unlock_id' in record and 'unlock_id2' in record:
        try:
            pair = int(record['unlock_id']), int(record['unlock_id2'])
        except (ValueError, TypeError):
            return None
        return (pair, by_pair[pair]) if pair in by_pair else None
    pair_set = None
    for text in (record.get('texture_name',''), record['name'],
                 str(record.get('team','')) + record['name']):
        hits = by_name.get(_item_key(text))
        if hits:
            pair_set = hits if pair_set is None else pair_set & hits
    if not pair_set or len(pair_set) != 1:
        return None
    pair, = pair_set
    return pair, by_pair[pair]


def equip_vanity(record, inv):
    sub = str(record.get('sub_category_id', ''))
    if sub not in ('10005', '10006'):
        return {}
    if '_vanity_art' not in inv:
        stems = inv['stems']
        by_name = {}
        for prefix, suffix in (('ICON_', '_LG'), ('PROFILEBANNER_', '_SM')):
            for stem in stems:
                if stem.startswith(prefix) and stem + suffix in stems:
                    k = prefix, _item_key(stem[len(prefix):])
                    by_name[k] = stem if k not in by_name else None
        inv['_vanity_art'] = by_name
    prefix, suffix, label, field = (('ICON_', '_LG', 'Icons', 'texture_name_lg') if sub == '10005'
                                    else ('PROFILEBANNER_', '_SM', 'Banners', 'texture_name_sm'))
    raw = str(record.get('texture_name') or record.get(field) or '').upper()
    stem = raw.removesuffix(suffix)
    if not (stem.startswith(prefix) and stem in inv['stems'] and stem + suffix in inv['stems']):
        name = _item_key(record['name'])
        names = (name, name.removesuffix('icon' if sub == '10005' else 'banner'))
        stem = next((inv['_vanity_art'][prefix, n] for n in names if inv['_vanity_art'].get((prefix,n))), None)
    if not stem:
        return {}
    return {'texture_name':stem, field:stem+suffix, 'sub_category_name':label}


def equip_other_definitions(info, inv, stock):
    try:
        kits = equip_uniform_indexes()
    except (OSError, ValueError, KeyError):
        kits = {}, {}
    bonuses = {_item_key(e.get(k)):e.get('id') for e in stock.findall('./partnership_bonuses/partnership_bonus')
               for k in ('name','short_name') if e.get(k)}
    perks = {_item_key(e.get('name')):e.get('id') for e in stock.findall("./items/item[@type_id='8']")}
    info['stock_perks'] = {}
    for kind in ('Unlockable','Sponsorship','Perk'):
        rows = {r['uuid']:r for r in inv.get('catalogue', {}).get(kind, [])}
        rows.update((r['uuid'],r) for r in inv['records'].get(kind, []))
        for row in sorted(rows.values(), key=lambda r: r['item_id']):
            if kind == 'Perk':
                perk_id = perks.get(_item_key(row['name']))
                if perk_id:
                    info['stock_perks'][row['uuid']] = perk_id
                continue
            if kind == 'Sponsorship':
                bonus_id = bonuses.get(_item_key(row.get('bonus','')))
                if not bonus_id:
                    continue
                extra = {'bonus_ids':bonus_id}
            else:
                kit = equip_uniform(row, kits)
                if kit is None:
                    continue
                (club, asset), stem = kit
                extra = {'unlock_id':str(club), 'unlock_id2':str(asset), 'sub_texture_name':stem}
                if stem in inv['stems']:
                    extra['texture_name'] = stem
            face = equip_face(kind, row, **extra)
            if face is not None:
                if kind == 'Unlockable':
                    info['uniforms'][row['uuid']] = extra
                    if not str(row.get('category_id','')).isdigit():
                        # Wardrobe resolves the row itself. Only install complete type-7 definitions.
                        continue
                info['items'].append(face)
                info['native_ids'].add(row['item_id'])


def equip_templates(params):
    query = params_of(params)
    if not isinstance(query, dict) or query.get('mode') != 'templates':
        return '<response/>'
    if 'Equipment' not in inventory_data()['records']:
        return '<response/>'
    reg = equip_registry()
    return '<response/>' if query.get('version') == reg['version'] else reg['xml']


def equip_owned_rows(kind, state):
    inv = inventory_data()
    if inv.get('equip_ownership_known', True):
        return owned_inventory_rows(kind, state)
    # In personal mode the legacy browse path falls back to a catalogue if its
    # ownership capture is unavailable. Only newly earned grants prove ownership here.
    gains = state.get('pack_shop', {}).get('gained_items', {}).get(kind, {})
    return [dict(r, quantity=gains[r['uuid']], no_sell=1) for r in inv['catalogue'].get(kind, [])
            if gains.get(r['uuid'], 0) > 0]


def equip_quantities(params):
    if 'Equipment' not in inventory_data()['records']:
        return '<response/>'
    reg = equip_registry()
    if reg['version'] is None:
        return '<response/>'
    try:
        root = ET.parse(os.path.join(EQUIP_STOCK, 'RTTS', 'INVQUANTITYDATA.XML')).getroot()
    except (OSError, ET.ParseError):
        return '<response/>'
    items = root.find('items')
    stock_rows = {e.get('id'):e for e in items.findall('item')}
    state = load_state()
    for kind in ('Equipment','Unlockable','Perk','Sponsorship'):
        for row in equip_owned_rows(kind, state):
            perk_id = reg['stock_perks'].get(row['uuid']) if kind == 'Perk' else None
            if perk_id and perk_id in stock_rows:
                existing = stock_rows[perk_id]
                existing.set('quantity', str(max(int(existing.get('quantity', '0')), row['quantity'])))
            elif row['quantity'] > 0 and row['item_id'] in reg['native_ids']:
                ET.SubElement(items, 'item', id=str(row['item_id']), quantity=str(row['quantity']), is_new='0')
    return ET.tostring(root, encoding='unicode')


def equip_owned(state):
    reg = equip_registry()['equipment']
    rows = [(r, reg[r['uuid']]) for r in equip_owned_rows('Equipment', state)
            if r['quantity'] > 0 and r['uuid'] in reg]
    if not LAYOUT.install and os.environ.get('SHAD_SCOUT_EQUIP_ONE_BAT') == '1':
        bats = [pair for pair in rows if pair[1].slot == 0]
        return sorted(bats, key=lambda p: (not p[1].matched, p[0]['item_id']))[:1]
    return rows


def equip_coverage():
    """Aggregate owned equipment identities, including pack gains, without names or UUIDs."""
    reg = equip_registry()
    inv = inventory_data()
    counts = {slot:dict(resolved=0, neutral=0, hidden=0) for slot in sorted(set(inv['slots'].values()))}
    try:
        state = load_state(migrate_team=False)
    except StateUnreadable:
        state = {}
    for row in equip_owned_rows('Equipment', state if isinstance(state, dict) else {}):
        if row['quantity'] <= 0:
            continue
        entry = reg['equipment'].get(row['uuid'])
        slot = entry.slot if entry else inv['slots'].get(_item_key(row.get('slot', '')), -1)
        bucket = counts.setdefault(slot, dict(resolved=0, neutral=0, hidden=0))
        status = ('resolved' if entry.matched else 'neutral') if entry else 'hidden'
        bucket[status] += 1
    return dict(sorted(counts.items()))


def equip_picker(query):
    root = ET.Element('response')
    items = ET.SubElement(root, 'items')
    state = load_state()
    kind, special = query.get('filter_type'), query.get('filter_special')
    if kind == 'Equipment':
        inv = inventory_data()
        slot = inv['slots'].get(_item_key(special))
        owned = equip_owned(state)
        selection = {row['uuid']:row for row, _ in owned}
        if LAYOUT.install or os.environ.get('SHAD_SCOUT_EQUIP_ONE_BAT') != '1':
            for record in inv.get('catalogue', {}).get(kind, []):
                if record['uuid'] not in selection:
                    selection[record['uuid']] = dict(record, quantity=0)
        registry = equip_registry()['equipment']
        for row in sorted(selection.values(), key=lambda r:(r['quantity'] <= 0, r['item_id'])):
            entry = registry.get(row['uuid'])
            if entry and entry.slot == slot:
                quantity = row['quantity']
                unsellable = quantity > 0 and any(str(row.get(k,'')).strip().casefold() in ('1','true')
                                                   for k in ('no_sell','equip_no_sell'))
                # These are presentation selectors on the DD picker only. The NO SELL
                # sprite is at index zero. The client uses INT_MAX to skip set/captain tabs.
                face = equip_face(kind, dict(row, slot=entry.fields['slot_type_name']),
                                 **entry.fields, has_item=min(quantity, 2), shade_tab_index=int(quantity <= 0),
                                 quantity_tab_index=1, no_sell=0 if unsellable else 1, is_live_set=2147483647,
                                 captained=2147483647, set_name='')
                if face is not None:
                    items.append(face)
    elif kind == 'Unlockable' and special in ('Uniforms','Icons','Banners'):
        inv = inventory_data()
        for row in equip_owned_rows(kind, state):
            if row['quantity'] <= 0:
                continue
            if special == 'Uniforms':
                extra = equip_registry()['uniforms'].get(row['uuid'])
            else:
                extra = equip_vanity(row, inv)
                if extra.get('sub_category_name') != special:
                    continue
            if extra:
                face = equip_face(kind, row, **extra)
                if face is not None:
                    items.append(face)
    count = str(len(items))
    collected = sum(int(item.get('quantity', '0')) > 0 for item in items)
    items.attrib.update(count=count, items_total=count, items_collected=str(collected))
    return ET.tostring(root, encoding='unicode')


def equip_team(params, change=False):
    state = load_state()
    team = state.get('arena_team', {})
    slots = dict(team.get('equipment_slots', {}))
    eligible = {r['item_id']:(r, spec) for r,spec in equip_owned(state)}
    if change:
        q = params_of(params)
        if not isinstance(q, dict):
            q = {}
        try:
            slot, iid = int(str(q.get('item_slot'))), int(str(q.get('item_id')))
        except (ValueError, TypeError):
            slot, iid = -1, -1
        if slot in range(15):
            if iid == 0:
                slots.pop(str(slot), None)
            elif iid in eligible:
                row, (actual, fields, stats, _) = eligible[iid]
                if actual == slot:
                    slots[str(slot)] = dict(uuid=row['uuid'], item_id=iid, stats=[list(stat) for stat in stats],
                                            style=int(fields['servoy_equipment_id']),
                                            sock_type=int(fields['sock_type_id']))
            if slots != team.get('equipment_slots', {}):
                state.setdefault('arena_team', {'id':DD_TEAM_ID})['equipment_slots'] = slots
                save_state(state)
    # Resolve by UUID on every read, including after a catalogue reorder.
    by_uuid = {(r['uuid'], spec.slot):iid for iid,(r,spec) in eligible.items()}
    root = ET.Element('response')
    ET.SubElement(root, 'items', {f'item_id_{s}':str(by_uuid.get(
        (slots.get(str(s), {}).get('uuid'), s), -1)) for s in range(15)})
    return ET.tostring(root, encoding='unicode')


def view_item_collection(kind):
    """inventory.view_collection for a non-card kind: the WHOLE category (the browse request has no page; the
    footer prints items_collected and items_total of <items>)."""
    rows = [x for x in (inventory_item(kind, r) for r in owned_inventory_rows(kind)) if x]
    return '<response><items count="%d" items_total="%d" items_collected="%d">%s</items></response>' % (
        len(rows), len(rows), len(rows), ''.join(rows))


COLLECTION_PAGE_SIZE = 25
COLLECTION_ALL_PLAYERS = 'All Players'


def collection_series():
    return ['Live Series'] + sorted({c['series'] for c in all_cards()
                                    if c.get('series') and c['series'] not in ('Live', 'Live Series')})


def collection_filter(parent, name, label, values, selected, *, tag='search_filter', read_only=False):
    choices = ','.join(values)
    ET.SubElement(parent, tag, opt_type='enum', name=name, display_name=label,
                  values=choices, display_values=choices, tool_tip='', min_length='0', max_length='0',
                  step='1', default_value=selected, read_only='true' if read_only else 'false')


def get_collection_filter(params):
    # 0xdbc800 reads search_filters/search_filter and clears the active flag on each enum.
    response = ET.Element('response')
    filters = ET.SubElement(response, 'search_filters')
    collection_filter(filters, 'filter_series', 'Series', ['All Series', *collection_series()], 'All Series')
    return ET.tostring(response, encoding='unicode')


def player_collection(query, *, search=False):
    series = collection_series()
    default = 'All Series' if search else 'Live Series'
    selected = query.get('filter_series') or default
    if selected == 'Default Series':
        selected = default
    wanted = 'Live' if selected == 'Live Series' else selected
    if isinstance(wanted, str) and wanted not in series and wanted.endswith(' Series') and wanted != 'All Series':
        wanted = wanted[:-7]                       # accept the retail suffixed form as well
    supported = query.get('filter_type', 'Mlb Player') == 'Mlb Player'
    if search and str(query.get('role', -1)) != '-1':
        supported = False                         # role-scoped picker ABI is unverified
    match = lambda c: supported and ((search and wanted == 'All Series') or c.get('series') == wanted)
    catalogue_count = sum(match(c) for c in all_cards())
    state = load_state()
    owned = [c for c in cards(state) if c['quantity'] > 0 and match(c)]
    collected = len(owned)
    page, pages = 0, 1
    if search:
        pages = max(1, (collected + COLLECTION_PAGE_SIZE - 1) // COLLECTION_PAGE_SIZE)
        try:
            page = max(0, min(int(query.get('page', 0)), pages - 1))
        except (TypeError, ValueError, OverflowError):
            page = 0
        start = page * COLLECTION_PAGE_SIZE
        owned = owned[start:start + COLLECTION_PAGE_SIZE]
    parallels = owned_parallel_levels(state, owned)
    used = regular_squad_cards(state)
    items = ''.join('<item %s/>' % card_attrs(c, parallels=parallels, type_id=0, order=i + 1, seq_level=0,
                                             in_squad=int(c['item_id'] in used),
                                             is_live_set=0, **{'captain': 0, 'captained': 0, **captain_flags(c)})
                    for i, c in enumerate(owned))
    body = '<items count="%d" total="%d" page="%d" pages="%d" items_collected="%d" items_total="%d">%s</items>' % (
        len(owned), collected, page + 1, pages, collected, catalogue_count, items)
    if search:
        body += '<page_stats cur_page="%d" max_page="%d" total="%d" per_page="%d"/>' % (
            page + 1, pages, collected, COLLECTION_PAGE_SIZE)
    else:
        # Browse has no page request. The dynamic series enum describes the active series.
        active = 'Live Series' if wanted == 'Live' else wanted
        if active in series and query.get('filter_special') in (None, '', COLLECTION_ALL_PLAYERS):
            filters = ET.Element('dynamic_filters')
            # 0xdbbb83-0xdbbba1 parse the three named children directly in this order.
            # CC_FILTER.VALUE[0] and [2] display the first and third options.
            collection_filter(filters, 'filter_special', 'Special', [COLLECTION_ALL_PLAYERS],
                              COLLECTION_ALL_PLAYERS, tag='filter_special', read_only=True)
            collection_filter(filters, 'filter_type', 'Type', ['Mlb Player'], 'Mlb Player',
                              tag='filter_type', read_only=True)
            collection_filter(filters, 'filter_series', 'Series', series, active, tag='filter_series')
            body += ET.tostring(filters, encoding='unicode')
    return '<response>%s</response>' % body


def view_collection(params):
    query = params_of(params)
    kind = query.get('filter_type', 'Mlb Player')
    if kind == 'Mlb Player':
        return player_collection(query)
    # Non-player equipment and uniform pickers use a different definition contract.
    if query.get('filter_special'):
        return equip_picker(query)
    return view_item_collection(kind) if kind in ITEM_TYPE else None


# The team the game PLAYS with comes from arena_team.view (handler 0x9c8f60, team builder
# 0x9d3fa0): <arena_team ...><arena_players total= appearance_names= attribute_names= stat_names=>
# with one <arena_player> per squad member. A player's ratings come as player_attributes="v|v|..."
# in the order of attribute_names, where a name is a FIELD of the game's rating block and a value
# may be a list "a,b,c" (see player_ratings below). Lineup slots: <who>_pos is the position code (pitcher 0 ... right field 8,
# designated hitter 9) and <who>_ord the batting order from 0, for rwdh (against a right-hander,
# with DH), rwodh (without DH), lwdh and lwodh.
# EVERY active player must carry BOTH pitching_role and pitching_position, or the builder never
# puts him on the roster (run 80: all 26 parsed, none placed, "ten position players" box).
# pitching_role is the roster role: 1 rotation (pitching_position 0-4), 2 closer (0), 3 setup
# (0-1), 4 middle relief (0-3), 5 long relief (0-2), 6 further pitchers (0-14). Any other value
# (we send 0) lets the game place the player itself: a position player (position code not 0) goes
# to the 40 position-player places, which is what the "ready to play" check counts.
# The player parser 0x9bf200 writes NOTHING into the player's record (not even his position) unless
# every one of these attributes is present: id, roster_player_id, first_name, last_name,
# first_name_id, last_name_id, age, then the list below in one all-or-nothing chain. Run 80, second
# try: with the list missing all 26 players reached the roster with position 0, so the game took
# every one for a pitcher and the 40 position-player places stayed empty.
# Numbers we do not know yet (looks, stances, announcer names) are sent as 0: the players will
# look and stand alike until the real values are read from the game's own roster records.
# true/false attributes are compared with the word "true" (reader 0xacd700).
HAND = {'R': 0, 'L': 1, 'S': 2}                       # R and L confirmed against real records (run 82)
PLAYER_ZERO_FIELDS = ['ethnicity', 'player_icon', 'birthplace', 'anim_walkup', 'anim_take_pitch_strike', 'anim_practice_swing',
                      'anim_stride', 'anim_take_pitch', 'anim_miss', 'anim_follow_through', 'anim_batting_style',
                      'anim_home_run_celeb', 'anim_pitching_style', 'anim_homerun_left', 'anim_homerun_right',
                      'bs_hand_offset_x', 'bs_hand_offset_y', 'bs_hand_offset_z', 'bs_hand_rot_z', 'bs_hand_waggle_rot_z',
                      'bs_back_elbow_offset_y', 'bs_front_elbow_offset_y', 'bs_hips_offset_x', 'bs_hips_offset_y',
                      'bs_hips_offset_z', 'bs_forward_foot_offset_x', 'bs_forward_foot_offset_z', 'years_pro',
                      'mlb_service_years', 'mlb_service_days', 'first_name_id', 'last_name_id']
SECONDARY = {'SP': 'sp', 'RP': 'rp', 'CP': 'cp', 'C': 'c', '1B': '1b', '2B': '2b', '3B': '3b', 'SS': 'ss', 'LF': 'lf', 'CF': 'cf', 'RF': 'rf'}


# THE REAL PLAYER. tools\roster-dump.py copies every roster player's record and looks block out of
# the running game (probes\olserver\roster-records.json, local). From them we send back what the
# reply would otherwise wipe: looks and body shape (player_appearances), stance, animations,
# announcer name, birthplace. The record's layout is the inverse of the parser 0x9bf200.
_roster_records = None
_looks_fields = None


def roster_record(c):
    global _roster_records
    if c.get('imported_special'):
        return _special_records.get(c['roster_player_id'])
    if _roster_records is None:
        try:
            _roster_records = json.load(open(derived_roster_path('roster-records.json'), encoding='utf-8'))
        except (OSError, ValueError):
            _roster_records = {}
    return _roster_records.get(c.get('roster_record_key', c['name'].strip()))


def looks_fields():
    global _looks_fields
    if _looks_fields is None:
        try:
            fields = json.load(open(derived_roster_path('appearance-fields.json'), encoding='utf-8'))
            _looks_fields = sorted((f for f in fields if f.get('offset') is not None), key=lambda f: f['offset'])
        except (OSError, ValueError):
            _looks_fields = []
    return _looks_fields


def player_looks(c):
    """Value text for appearance_names: the real player's looks block, field by field."""
    import base64
    rec = roster_record(c)
    if not rec or not looks_fields():
        return ''
    block = base64.b64decode(rec['looks'])
    out = []
    for f in looks_fields():
        raw = block[f['offset']:f['offset'] + f['bytes']]
        if f['elem'] == 4:
            vals = struct.unpack('<%dI' % f['count'], raw)
        elif f['type'] == 5:                                    # signed bytes
            vals = struct.unpack('<%db' % f['count'], raw)
        else:
            vals = raw
        out.append(','.join(str(v) for v in vals))
    return '|'.join(out)


def player_fields(c):
    import base64
    import re

    def number(text, default):
        m = re.search(r'\d+', str(text or ''))
        return int(m.group()) if m else default
    feet = re.match(r"\s*(\d+)'\s*(\d+)", str(c.get('height') or ''))
    a = {k: 0 for k in PLAYER_ZERO_FIELDS}
    jersey = number(c.get('jersey_number'), 0)
    # Show 24 stores the XML weight directly in a nine-bit field (01.00 getter 0x97e060).
    a.update(age=number(c.get('age'), 27), throw_hand=HAND.get(c.get('throw_hand'), 0), bat_hand=HAND.get(c.get('bat_hand'), 0),
             weight=max(0, min(511, number(c.get('weight'), 200))),
             height=(int(feet.group(1)) * 12 + int(feet.group(2))) if feet else 73,
             jersey_number=jersey, original_jersey_number=jersey, has_actionshot='false', i_am_legend='false', audio_data='')
    others = set(x.strip() for x in str(c.get('display_secondary_positions') or '').split(','))
    for code, tail in SECONDARY.items():
        a['secondary_pos_' + tail] = 'true' if code in others else 'false'
    rec = roster_record(c)
    if rec:
        r = base64.b64decode(rec['record'])
        w94, w9c, wa4 = struct.unpack_from('<QQQ', r, 0x94)
        wac, = struct.unpack_from('<I', r, 0xac)
        flags, = struct.unpack_from('<I', r, 0x4c)
        a.update(anim_batting_style=struct.unpack_from('<H', r, 0)[0], anim_home_run_celeb=struct.unpack_from('<H', r, 2)[0],
                 anim_pitching_style=struct.unpack_from('<H', r, 4)[0], anim_homerun_left=r[6], anim_homerun_right=r[7],
                 anim_walkup=(wa4 >> 32) & 15, anim_take_pitch_strike=(wa4 >> 36) & 15, anim_practice_swing=(wa4 >> 40) & 15,
                 anim_stride=(wa4 >> 44) & 15, anim_take_pitch=(wa4 >> 48) & 15, anim_miss=(wa4 >> 52) & 15,
                 anim_follow_through=(w9c >> 13) & 15, ethnicity=(w94 >> 25) & 7, mlb_service_years=(w94 >> 42) & 63,
                 years_pro=(w9c >> 26) & 63, player_icon=(w9c >> 37) & 31, birthplace=(wac >> 14) & 127, mlb_service_days=r[0xc5],
                 has_actionshot='true' if (w9c >> 7) & 1 else 'false', i_am_legend='true' if (flags >> 18) & 1 else 'false',
                 audio_data=','.join(str(v) for v in struct.unpack_from('<4I', r, 8)))
        for n, key in enumerate(('bs_hand_offset_x', 'bs_hand_offset_y', 'bs_hand_offset_z', 'bs_hand_rot_z', 'bs_hand_waggle_rot_z',
                                 'bs_back_elbow_offset_y', 'bs_front_elbow_offset_y', 'bs_hips_offset_x', 'bs_hips_offset_y',
                                 'bs_hips_offset_z', 'bs_forward_foot_offset_x', 'bs_forward_foot_offset_z')):
            a[key] = r[0x54 + n]
    return a


# RATINGS. The reader 0x9ae2b0 knows only these names (hash table at 0x2dcfba0 and 0x2dcd030):
# PLR_ATTRIBUTES, PITCH_TYPES, PITCHER_ATTS, HIT_ZONES, BAT_PRC_FLY_GB, BAT_PRC_L_FIELD,
# BAT_PRC_R_FIELD, WAR_MOD_RANK, MORALE (and "ovr"). One name per rating (CON_L, POW_R ...) is
# NOT understood: with those every rating but the overall stayed 0 (run 81: "CON R 0, POW R 0").
# PLR_ATTRIBUTES is 20 numbers separated by commas, in the order below (worked out by reading real
# players' blocks in the running game and comparing with their cards: Cole, Judge, Realmuto ...).
# PITCH_TYPES is 6 pitch type codes (255 = none); PITCHER_ATTS is 24 numbers: stamina, clutch,
# H/BF, HR/BF, K/BF, BB/BF, then control, velocity rating and movement for each of the 6 pitches.
# Type codes and the velocity rating (the site only gives mph) come from tools\pitch-table.py,
# which pairs 956 pitchers of the game's own roster with their cards (probes\olserver, local).
PLR_ATTRIBUTES = ['ovr', 'contact_left', 'contact_right', 'power_left', 'power_right', 'batting_clutch', 'bunting_ability',
                  'drag_bunting_ability', 'plate_vision', 'plate_discipline', 'ovr',      # the 11th is the potential
                  'durability', 'speed', 'baserunning_ability', 'baserunning_aggression', 'arm_strength', 'arm_accuracy',
                  'fielding_ability', 'reaction_time', 'blocking']
RATING_NAMES = 'PLR_ATTRIBUTES|PITCH_TYPES|PITCHER_ATTS'
_pitch_table = None


def pitch_table():
    global _pitch_table
    if _pitch_table is None:
        try:
            _pitch_table = json.load(open(derived_roster_path('pitch-table.json'), encoding='utf-8'))
        except (OSError, ValueError):       # without the table: the common pitches by their codes, flat velocity
            _pitch_table = {'types': {'4-Seam Fastball': 0, 'Sinker': 1, 'Curveball': 2, 'Slider': 3, 'Changeup': 6,
                                      '2-Seam Fastball': 8, 'Cutter': 9, 'Circle Change': 10}, 'velocity': {}}
    return _pitch_table


def player_ratings(c):
    """The value text for RATING_NAMES."""
    byte = lambda v: max(0, min(255, int(v or 0)))
    get = lambda k: (c.get('hitting_durability') or c.get('fielding_durability')) if k == 'durability' else c.get(k)
    ratings = [byte(get(k)) for k in PLR_ATTRIBUTES]
    native = c.get('disc_pitch')
    if native is not None:
        ratings[10] = byte(c.get('potential', c['ovr']))
        return '|'.join(','.join(map(str, group)) for group in (ratings, native[:6], native[6:30]))
    main = ','.join(map(str, ratings))
    table = pitch_table()
    pitches = [x for x in (c.get('pitches') or []) if x.get('name') in table['types']][:6] if not c.get('is_hitter') else []
    if not pitches:                         # what the game's own roster holds for a position player
        return main + '|0,1,2,255,255,255|0,0,0,0,0,0,10,10,10,0,0,0,0,0,0,0,0,0,10,10,10,0,0,0'
    codes, control, velocity, movement = [], [], [], []
    for x in pitches:
        code = table['types'][x['name']]
        slope, intercept = (table['velocity'].get(str(code)) or [0, 70])[:2]
        codes.append(code)
        control.append(byte(x.get('control')))
        velocity.append(max(1, min(99, int(round(slope * (x.get('speed') or 0) + intercept)))))
        movement.append(byte(x.get('movement')))
    pad = 6 - len(pitches)
    text = lambda vals, fill: ','.join(str(v) for v in vals + [fill] * pad)
    head = ','.join(str(byte(c.get(k))) for k in ('stamina', 'pitching_clutch', 'hits_per_bf', 'hr_per_bf', 'k_per_bf', 'bb_per_bf'))
    return '%s|%s|%s,%s,%s,%s' % (main, text(codes, 255), head, text(control, 0), text(velocity, 0), text(movement, 0))


MLB_TEAMS = [('BAL', 'Baltimore', 'Orioles'), ('BOS', 'Boston', 'Red Sox'), ('NYY', 'New York', 'Yankees'), ('TB', 'Tampa Bay', 'Rays'),
             ('TOR', 'Toronto', 'Blue Jays'), ('CWS', 'Chicago', 'White Sox'), ('CLE', 'Cleveland', 'Guardians'), ('DET', 'Detroit', 'Tigers'),
             ('KC', 'Kansas City', 'Royals'), ('MIN', 'Minnesota', 'Twins'), ('HOU', 'Houston', 'Astros'), ('LAA', 'Los Angeles', 'Angels'),
             ('OAK', 'Oakland', 'Athletics'), ('SEA', 'Seattle', 'Mariners'), ('TEX', 'Texas', 'Rangers'), ('ATL', 'Atlanta', 'Braves'),
             ('MIA', 'Miami', 'Marlins'), ('NYM', 'New York', 'Mets'), ('PHI', 'Philadelphia', 'Phillies'), ('WSH', 'Washington', 'Nationals'),
             ('CHC', 'Chicago', 'Cubs'), ('CIN', 'Cincinnati', 'Reds'), ('MIL', 'Milwaukee', 'Brewers'), ('PIT', 'Pittsburgh', 'Pirates'),
             ('STL', 'St. Louis', 'Cardinals'), ('ARI', 'Arizona', 'Diamondbacks'), ('COL', 'Colorado', 'Rockies'), ('LAD', 'Los Angeles', 'Dodgers'),
             ('SD', 'San Diego', 'Padres'), ('SF', 'San Francisco', 'Giants')]       # the roster's team order (D_TEAM_PROF 0-29)
LEGACY_CPU_TEAM_BASE = 101    # older captures and any in-flight requests can carry index + 101
MLB_UNIS = os.path.join(LAYOUT.base, 'FRONTEND', 'UNIFORMS', 'MLBUNIS.JSON')
_mlb_uniforms = None


def cpu_squad(index):
    """The CPU opponent: the Live Series cards of one MLB team, filled up from the rest of the series."""
    live = [c for c in all_cards() if c.get('series') == 'Live']
    own = [c for c in live if c['team_id'] == index]
    return pick_squad(own + [c for c in live if c['team_id'] != index and c['ovr'] < 75])


def cpu_team(index):
    global _mlb_uniforms
    if _mlb_uniforms is None:
        with open(MLB_UNIS, encoding='utf-8') as f:
            rows = json.load(f)['uniforms']
        _mlb_uniforms = {}
        for row in rows:
            _mlb_uniforms.setdefault(row['gameid'], []).append(row)
    team = _cpu_team(index, *MLB_TEAMS[index])
    for side in ('home', 'away'):
        ordinal, = [i for i, row in enumerate(_mlb_uniforms[index]) if row['assetname'] == side]
        # VERIFIED picker layout (0xdb8a18, 0xdb7499): club in the low 16 bits,
        # club-relative uniform ordinal in each of the three high lanes.
        team[f'{side}_uniform_id'] = index | (ordinal * 0x0001000100010000)
    return team


def _cpu_team(index, short, city, name):
    return {'id': index, 'name': name, 'location': city, 'abbreviation': short, 'mini_cpu': 0,
            'primary_hue': 0, 'primary_saturation': 0, 'primary_brightness': 60, 'secondary_hue': 0, 'secondary_saturation': 0,
            'secondary_brightness': 255, 'tertiary_hue': 0, 'tertiary_saturation': 0, 'tertiary_brightness': 0,
            'audio_comm_location': 0, 'audio_comm_name': 0}


def view_team(params):
    # our own team: arena_team.view {"player_id":<account>,"squad_type":0}
    squad = current_squad()
    state = load_state()
    xml = team_reply(squad, state.get('arena_team'), captains=captain_report(squad, state),
                     parallels=owned_parallel_levels(state))
    br = active_br()
    if xml and br is not None:
        # The Battle Royale screen reads ARENA_MY_TEAM.br_free (br-draft-re.md 2.1; Show 23 sends it here).
        xml = xml.replace('<arena_team ', f'<arena_team br_free="{int(br.entry_stubs == 0)}" ', 1)
    return xml


def view_by_team(params):
    # THE OPPONENT (Play vs. CPU asks arena_team.view_by_team {"squad_type":0,"team_id":N} after the
    # home/away choice; the reply goes through the same builder 0x9d3fa0 into team record 1, and
    # 0xb70dc0 then wants 5 starters and 8 relievers there or says "Your Opponent has an invalid
    # roster"). team_id 0 is what the game sends while the team list is empty.
    # VERIFIED: the reply id replaces the chosen club index at logic+0x5d8 (0xea7f72, 0x9d44a6).
    # Echo 0-29 for the real uniform (0x1997313) and logo (0x9e7885) loaders.
    q = params_of(params)
    try:
        index = int(q.get('team_id', 0))
    except (TypeError, ValueError):
        index = 0
    if index >= LEGACY_CPU_TEAM_BASE:
        index -= LEGACY_CPU_TEAM_BASE
    index = index if 0 <= index < len(MLB_TEAMS) else 0
    return team_reply(showdown_cpu_squad(index), cpu_team(index))


def collections_reply(name, params):
    """Collect > Collections (study: reports\\online\\proposals\\collections.md, 2026-11-19).

    collection.view_groups (0xeff5d0) stashes response/collection_groups as DATA_CGS; view_collections
    (0xeff670) stashes response/collections as DATA_CS; collection.view (0xeff730) stashes response/collection
    and each collection/items/item as CARD<n>, reads rewards.progress_max and, with one reward holding an item,
    the reward item. Tiles draw UTILS.TEXTURE[texture_name] from the disc's CROSS\\LIVE\\COLLECT_*.WEBP (bare
    stem). An item's collection_index is a STATE: 0 not collected, 1 collected, 2 picked locally; quantity > 0
    lets it be picked. collection.advance (lock-in) is refused in reply_body. Ids, membership and rewards are
    our choice: one group "Live Series" (id 1), one collection per MLB club (id 101 + club number)."""
    q = params_of(params)
    stem = lambda i: 'COLLECT_' + MLB_TEAMS[i][2].upper().replace(' ', '').replace('.', '')
    if name == 'collection.view_groups':
        return ('<response><collection_groups><collection_group id="1" name="Live Series" texture_name="COLLECT_LIVESERIES"/>'
                '</collection_groups></response>')
    if name == 'collection.view_collections':
        if str(q.get('collection_group_id')) != '1':
            return '<response><collections/></response>'
        return '<response><collections>%s</collections></response>' % ''.join(
            '<collection id="%d" name="%s %s" texture_name="%s" is_complete="false"/>' % (101 + i, city, nick, stem(i))
            for i, (short, city, nick) in enumerate(MLB_TEAMS))
    if name == 'collection.view':
        try:
            i = int(q.get('collection_id', 0)) - 101
        except (TypeError, ValueError):
            return None
        if not 0 <= i < len(MLB_TEAMS):
            return None
        team = [c for c in all_cards() if c.get('series') == 'Live' and c['team_id'] == i]
        if not team:
            return None
        state = load_state()
        inventory = cards(state)
        owned = {c['item_id']: c['quantity'] for c in inventory}
        parallels = owned_parallel_levels(state, inventory)
        def item(c, levels=None):
            return '<item %s/>' % card_attrs(c, parallels=levels, quantity=owned.get(c['item_id'], 0),
                                              collection_index=0, type_id=0, slot_type_id=0, sub_category_id=0,
                                              seq_level=0, short_description='Player card')
        top = max(team, key=lambda c: c['ovr'])
        n = len(team)
        return ('<response><collection id="%d" name="%s %s" description="Live Series %s. Collecting is view-only on the local server.">'
                '<items>%s</items><rewards progress_current="0" progress_max="%d">'
                '<reward item_id="%d" qty_required="%d" has_collected="false" xp="0" stubs="0">%s</reward></rewards></collection></response>'
                % (101 + i, MLB_TEAMS[i][1], MLB_TEAMS[i][2], MLB_TEAMS[i][2], ''.join(item(c, parallels) for c in team), n,
                   top['item_id'], n, item(top)))
    return None


def home_panels(params, *, ranked=False):
    """arena_home.panels (0xe203a0 -> 0xe1e770, stash ARENA_PANELS); study proposals\\home-screen.md.

    <roster><position/> x10 become BADGE0..BADGE9 in XML order: the ten squad cards on the Home field diagram
    (order P, C, 1B, 2B, 3B, SS, LF, CF, RF, DH is INFERRED from the field coordinates; the pitcher is the first
    starter). <curr_season><season short_name= time_remaining= all_sets_eligible=><sets/></season> fills the
    "Season Squad Set Requirements" box (short_name 1 shows "S1"). Other panels (best, program, packs...) are
    optional and left out."""
    lineup, dh, bench, starters, relief = current_squad()
    slots = {c.get('lineup_pos'): c for c in lineup + dh}
    if starters:
        slots[0] = starters[0]
    # The season box prints curr_season time_remaining as a plain count ("N Remaining"), so it stays 0.
    season = ('<curr_season><season name="Season 1" short_name="1" time_remaining="0" all_sets_eligible="1"><sets/></season>'
              '</curr_season>')
    # Show 24's hub reads ARENA_PANELS.program.id / remaining_time (seconds) for the Programs menu's
    # "Ends In" (EXPIRED when the panel is missing): the season's rolling duration, as program.view.
    try:
        remaining = effective_season_path().duration_days * 86400
    except Exception:   # no content: no countdown
        remaining = 0
    season += '<program id="%d" remaining_time="%d"/>' % (PROGRAM_ID, remaining)
    state = load_state()
    extras = affinity_home_panel(state)
    if ranked:
        # ARENA_PANELS.ranked_seasons.item_exclusive -> CARD_20_%d (01.21, 0xd38b2c).
        featured = ET.Element('ranked_seasons')
        for pack_id in RANKED_FEATURED_PACKS:
            if ranked_grantable(pack_id):
                mini_node(featured, 'item_exclusive', **program_pack_fields(pack_id))
        extras += mini_xml(featured)
    if (br := active_br()) is not None:
        # dd_NavDiamondDynasty reads ARENA_PANELS.br_exclusives.price and .item_exclusive
        # (01.00 frontend offsets 0x441060 and 0x4410e8).
        featured = ET.Element('br_exclusives', price=str(br.entry_stubs))
        br_add_flawless_cards(featured, br, limit=5)
        extras += mini_xml(featured)
    if any(i not in slots for i in range(10)):
        return '<response>%s%s</response>' % (season, extras)
    report = captain_report(state=state)
    parallels = owned_parallel_levels(state)
    rows = ''.join('<position %s/>' % card_attrs(slots[i], parallels=parallels, position=i, new_position=i,
                                                 **{'captain': 0, 'captained': 0, **captain_flags(slots[i], report)},
                                                 is_oop=0, is_2nd=0, has_rank_change=0, has_matchup=0, has_augment=0)
                   for i in range(10))
    return '<response><roster>%s</roster>%s%s</response>' % (rows, season, extras)


CARD_ART_HOST = 's3.amazonaws.com'
CARD_ART_PATH = '/mlb24-production-2024/scout-card-art/'
PLAYER_ART_DOWNLOAD_LIMIT = 3500  # Leave room in the 4,000-entry client cache.
_card_art = None

# THE GAME'S OWN UPDATE PACKAGE (v1.21, unpacked beside the base game) carries the real art of the special cards:
# CROSS\LIVE\AS_<handle>_<id>.WEBP, 2,674 files, named exactly like the download cache key as_<handle>_<id>, and
# 457 more action shots under PS4\UI\ART\ACTIONSHOTS. The v1.00 game does not see that folder, so the server
# hands the files over through the same download route as the website art. <handle> is [series code]_[team]_
# LAST_FIRST; the series codes below are the dominant code among each series' cards (counted 2026-11-19).
UPDATE_DIR = None if LAYOUT.install and os.environ.get('SHOW23_NO_UPDATE_ART') == '1' else LAYOUT.update
SERIES_ART = {'Captain': 'CPT', 'Topps Now': 'TN', '2023 Finest': 'F23', 'Monthly Awards': 'MA', 'Kaiju': 'KAI',
              'World Baseball Classic': 'WBC', 'Future Stars': 'FS', 'Finest': 'F', 'Charisma': 'CAR', 'Snapshot': 'SNP',
              '2023 All-Star': 'AS23', '2023 Postseason': 'P23', 'Awards': 'AW', 'Milestone': 'MS', 'All-Star Game': 'ASG',
              'Home Run Derby': 'HRD', "Great Race of '98": 'GR98', 'Postseason': 'P', 'Signature': 'S', 'Prime': 'PR',
              '2023 Home Run Derby': 'HR23', 'Jin Kim': 'WTR', 'Sanford Greene': 'SG', 'London': 'LON', 'Mexico City': 'MXS',
              '2023 Draft': 'DRFT', 'Incognito': 'IC', '2nd Half Heroes': '2H', 'All-Star': 'AS', 'Rookie': 'RC',
              'Veteran': 'V', 'Breakout': 'B'}                    # GUESS for the last five and for Jin Kim / Sanford Greene
_update_art = None


def update_art(c):
    """(handle, id, file path, 'webp' | 'tex') of a card's own picture in the update package, or None."""
    global _update_art
    if UPDATE_DIR is None:
        return None
    if _update_art is None:
        import re as _re
        _update_art = {'live': {}, 'tex': {}}
        try:
            for f in os.listdir(os.path.join(UPDATE_DIR, 'CROSS', 'LIVE')):
                m = _re.match(r'^AS_(.+)_(\d+)\.WEBP$', f.upper())
                if m:
                    tail = '_'.join(m.group(1).split('_')[-2:])
                    _update_art['live'].setdefault(tail, []).append((m.group(1), int(m.group(2)), os.path.join(UPDATE_DIR, 'CROSS', 'LIVE', f)))
            shots = os.path.join(UPDATE_DIR, 'PS4', 'UI', 'ART', 'ACTIONSHOTS')
            for f in os.listdir(shots):
                if f.upper().endswith('.TEX'):
                    _update_art['tex'][f[:-4].upper()] = os.path.join(shots, f)
        except OSError:
            pass
    first, _, last = c['name'].strip().partition(' ')
    base = _shot_part(last) + '_' + _shot_part(first)
    cands = _update_art['live'].get(base, [])
    series = c.get('series')
    if series == 'Live':
        plain = sorted(x for x in cands if x[0] == base)
        if plain:
            return plain[-1] + ('webp',)                       # the newest plain picture
    else:
        code = SERIES_ART.get(series)
        if code:
            team = SHOT_TEAM.get(c.get('team_short_name', ''), c.get('team_short_name', ''))
            mine = sorted(x for x in cands if x[0].startswith(code + '_'))
            exact = [x for x in mine if x[0] == '%s_%s_%s' % (code, team, base)]
            if exact or mine:
                return (exact or mine)[0] + ('webp',)          # several cards of one series and player: the first
    if actionshot_handle(c) == 'ACTIONGENERIC' and base in _update_art['tex']:
        return (base, c['item_id'], _update_art['tex'][base], 'tex')
    return None


def register_picture(registry, name, art_id, url_id, data, extension='.webp'):
    """Publish one texture ZIP using the existing manifest and HTTP routes."""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_STORED, allowZip64=False) as z:
        z.writestr(zipfile.ZipInfo(name + extension), data)
    body = buf.getvalue()
    if len(body) > 512 * 1024:
        return False
    digest = hashlib.md5(body).hexdigest()
    path = '%s%s-%s.zip' % (CARD_ART_PATH, url_id, digest)
    registry['entries'].append((name, art_id, digest, 'https://%s%s' % (CARD_ART_HOST, path)))
    registry['files']['/__host/' + CARD_ART_HOST + path] = body
    return True


def walkup_player_handle(card):
    first, _, last = card['name'].strip().partition(' ')
    # 0x9bf200 copies at most 15 bytes per name. 0x9c5360 joins last_first,
    # removes the listed delimiters and folds ASCII case.
    raw = b'_'.join(part.encode('utf-8')[:15] for part in (last, first))
    try:
        name = raw.translate(None, b" \\.,`-'").lower().decode('utf-8')
    except UnicodeDecodeError:
        return None
    return name if all(char.isalnum() or char == '_' for char in name) else None


def texture_cache_hash(name):
    value = 0
    for byte in name.encode('utf-8').lower():
        value = (((value << 8) | (value >> 24)) ^ (byte if byte < 128 else byte - 256)) & 0xffffffff
    return value | 0x80000000  # Native 0x1ae47d0.


def prepare_walkup_art(registry, pool):
    """Point each in-game edition at its existing picture or a cache alias."""
    import io

    published = {name: url for name, _, _, url in registry['entries']}
    if not published:
        return
    prefixes = registry['walkup_prefixes']
    occupied = {texture_cache_hash(name) for name in published}
    for card in pool:
        item_id = card['item_id']
        art = registry['override'].get(item_id)
        if not art or card.get('series') in (None, '', 'Live', 'Live Series'):
            continue
        handle, art_id = art
        if item_id not in registry['full_art_ids'] and not (card.get('imported_special') and item_id == art_id):
            continue  # The override can be a plain photo borrowed from a different edition.
        source = f'as_{handle}_{art_id}'
        url = published.get(source)
        player_handle = walkup_player_handle(card)
        if not url or not player_handle:
            continue
        # The in-game getter uses the roster item_id as the suffix. If the
        # existing key matches, it only needs the part before last_first.
        if art_id == item_id and handle.lower().endswith(player_handle):
            prefix = handle[:-len(player_handle)]
            if re.fullmatch(r'[A-Za-z0-9_]{0,14}', prefix):
                prefixes[item_id] = prefix
                continue
        alias = f'as_ig_{player_handle}_{item_id}'
        key = texture_cache_hash(alias)
        if len(registry['entries']) >= PLAYER_ART_DOWNLOAD_LIMIT or key in occupied:
            continue
        try:
            archive = registry['files']['/__host/' + url.removeprefix('https://')]
            with zipfile.ZipFile(io.BytesIO(archive)) as file:
                picture = file.read(source + '.webp')
        except (KeyError, zipfile.BadZipFile):
            continue
        if register_picture(registry, alias, item_id, f'walkup-{item_id}', picture):
            occupied.add(key)
            prefixes[item_id] = 'ig_'


def designed_card_series(card):
    return card.get('series') not in (None, '', 'Live', 'Live Series', 'Captain')


def publish_special_art(registry, card):
    item_id = card['item_id']
    source = _special_art.get(item_id)
    if source:
        handle, path = source
        kind = 'disc'
    else:
        handle = 'SITE'
        path = _import_picture_dir / (card['uuid'] + '.webp')
        kind = 'site'
    try:
        with path.open('rb') as file:
            data = file.read(512 * 1024 + 1)
    except OSError:
        return None
    if imported_cards_module().picture_suffix(data) != '.webp':
        return None
    name = f'as_{handle}_{item_id}'
    if register_picture(registry, name, item_id, item_id, data):
        registry['override'][item_id] = (handle, item_id)
        if designed_card_series(card):
            registry['full_art_ids'].add(item_id)
        return kind
    return None


def publish_disc_art(registry):
    pool = all_cards()
    if not pool:
        return
    with open(derived_roster_path('disc-art.json'), encoding='utf-8') as file:
        index = json.load(file)
    plain = [card for card in pool if not card.get('imported_special')]
    special = [card for card in pool if card.get('imported_special')]
    for card in plain:
        source = index.get(str(card['roster_player_id']))
        if not source:
            continue
        handle = source['handle']
        item_id = card['item_id']
        art_id = source['art_id'] or item_id
        if source['edition'] == 'base' and source['kind'] != 'mug':
            # The base bank and its plain WebPs are mounted by the client.
            registry['override'][item_id] = (handle, art_id)
            continue
        root = LAYOUT.base if source['edition'] == 'base' else UPDATE_DIR
        if root is None:
            continue
        path = os.path.abspath(os.path.join(root, source['path']))
        if os.path.commonpath((root, path)) != root:
            continue
        try:
            with open(path, 'rb') as file:
                data = file.read(512 * 1024 + 1)
        except OSError:
            continue
        extension = '.webp' if source['kind'] == 'webp' else '.tex'
        if register_picture(registry, 'as_%s_%d' % (handle, art_id), art_id, item_id, data, extension):
            registry['override'][item_id] = (handle, art_id)
    print('disc card art: %d matches, %d downloads' % (len(registry['override']), len(registry['entries'])))
    if special:
        counts = Counter()
        plain_by_player = {card['roster_player_id']: registry['override'][card['item_id']]
                           for card in plain if card['item_id'] in registry['override']}
        for card in special:
            kind = publish_special_art(registry, card) if len(registry['entries']) < PLAYER_ART_DOWNLOAD_LIMIT else None
            if kind is None:
                fallback = plain_by_player.get(card['roster_player_id'])
                if fallback:
                    registry['override'][card['item_id']] = fallback
                kind = 'photo' if fallback else 'generic'
            counts[kind] += 1
        print('imported card art: %d disc, %d site, %d plain photo, %d generic'
              % tuple(counts[kind] for kind in ('disc', 'site', 'photo', 'generic')))
        prepare_walkup_art(registry, special)


def player_art():
    """Special cards' own art, served as downloads (study: reports\\online\\proposals\\card-art-download.md).

    The card picture function (case 7 of 0xa1a970) looks in the downloaded-texture cache for the key
    as_<actionshot_handle>_<actionshot_id> before the disc. The cache is announced by <textures><texture name= id=
    md5= content_url=/> in the mlb_login.post_update reply (0x1d41740 -> 0xa88c10); the game GETs content_url and
    wants a ZIP holding <name>.webp (0xa87019; md5 = lowercase md5 of the whole ZIP, compared with strcmp). Disc
    action shots are 256 x 256, so the art is padded onto a 256 x 256 canvas. The pictures are the site's `img` of
    the user's special cards (tools\\theshow-cardart.py; downloaded with his approval, 2026-11-19). Returns
    the texture entries, ZIP files, card picture overrides and IDs with a complete designed face."""
    global _card_art
    if _card_art is not None:
        return _card_art
    _card_art = {'entries': [], 'files': {}, 'override': {}, 'full_art_ids': set(), 'walkup_prefixes': {}}
    if CARD_SOURCE == 'disc':
        publish_disc_art(_card_art)
        return _card_art
    import io
    files = {}
    if CARD_SOURCE == 'site':
        try:
            snap = CATALOGUE_DIR
            folder = os.path.join(snap, sorted(os.listdir(snap))[-1], 'art', 'img')
            files = {f.split('.')[0]: os.path.join(folder, f) for f in os.listdir(folder) if not f.endswith(('.json', '.part'))}
        except Exception:
            pass
    counts = {'update': 0, 'update_tex': 0, 'site': 0}

    def publish(c, handle, art_id, member_ext, data, kind):
        name = 'as_%s_%d' % (handle, art_id)
        if register_picture(_card_art, name, art_id, c['item_id'], data, member_ext):
            _card_art['override'][c['item_id']] = (handle, art_id)
            # Research item IDs are local. The site's UUID identifies the real card.
            if designed_card_series(c) and (
                kind == 'site' or (
                    kind == 'update' and
                    hashlib.md5(str(art_id).encode('ascii'), usedforsecurity=False).hexdigest() == c['uuid']
                )
            ):
                _card_art['full_art_ids'].add(c['item_id'])
            counts[kind] += 1
    seen = set()
    pool = cards()
    for c in pool:
        try:
            # 1. A candidate from the update package (a WebP or a plain .tex action shot).
            own = update_art(c)
            if own and (own[0], own[1]) not in seen:
                seen.add((own[0], own[1]))
                publish(c, own[0], own[1], '.' + own[3], open(own[2], 'rb').read(), 'update' if own[3] == 'webp' else 'update_tex')
                continue
            if own:
                _card_art['override'][c['item_id']] = (own[0], own[1])
                continue
            # 2. The website's picture of a special card; preserve the whole design.
            src = files.get(c['uuid'])
            if not src or c.get('series') == 'Live':
                continue
            from PIL import Image, ImageOps
            with Image.open(src) as pic:
                rgba = ImageOps.exif_transpose(pic).convert('RGBA')
            canvas = ImageOps.pad(rgba, (256, 256), Image.Resampling.LANCZOS, color=(0, 0, 0, 0))
            webp = io.BytesIO()
            canvas.save(webp, 'WEBP', quality=90, method=4)
            publish(c, actionshot_handle(c), c['item_id'], '.webp', webp.getvalue(), 'site')
        except Exception as e:
            print('card art: %s skipped (%r)' % (c['name'], e))
    print('card art: %d from the update package (+%d action shots), %d from the website download'
          % (counts['update'], counts['update_tex'], counts['site']))
    prepare_walkup_art(_card_art, pool)
    return _card_art


@lru_cache(maxsize=8)
def authored_preview_art(update_dir, previews, namespace, art_base):
    """Expose update-only covers through the existing texture registry."""
    registry = {'entries': [], 'files': {}}
    if update_dir:
        for index, name in enumerate(previews):
            try:
                with open(Path(update_dir, 'CROSS', 'LIVE', name + '.WEBP'), 'rb') as source:
                    data = source.read(512 * 1024 + 1)
            except OSError:
                continue
            if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
                register_picture(registry, name, art_base + index, f'{namespace}-{index}', data)
    return registry


def card_art():
    """Combined registry used by post_update and the HTTP handler, including after hot reload."""
    players = player_art()
    packs = shop_pack_art(UPDATE_DIR)
    affinity = affinity_tile_art(UPDATE_DIR)
    previews = tuple(dict.fromkeys(row['preview_texture'] for row in conquest_maps().values()
                                  if row['id'] != CQ_CHALLENGE))
    conquest = authored_preview_art(UPDATE_DIR, previews, 'conquest', 521000)
    content = active_title_content()
    covers = tuple(row['cover'] for row in content.showdowns.values())
    showdown = authored_preview_art(UPDATE_DIR, covers, 'showdown', 521100)
    captions = active_showdown_caption_art()
    mini = active_mini_caption_art()
    program_textures = tuple(dict.fromkeys(
        row[field] for row in content.programs.values() for field in ('texture_name', 'texture_name_bkg')
        if row[field] and not Path(LAYOUT.base, 'CROSS', 'LIVE', row[field] + '.WEBP').is_file()))
    program = authored_preview_art(UPDATE_DIR, program_textures, 'program', 521200)
    gear = equipment_faces()
    weekly = active_weekly_art()
    return {'entries': (players['entries'] + packs['entries'] + affinity['entries'] + conquest['entries']
                        + showdown['entries'] + captions['entries'] + gear['entries'] + program['entries']
                        + mini['entries'] + weekly['entries']),
            'files': ChainMap(players['files'], packs['files'], affinity['files'], conquest['files'],
                              showdown['files'], captions['files'], gear['files'], program['files'], mini['files'],
                              weekly['files']),
            'override': players['override']}


def post_update(params):
    # mlb_login.post_update: the reply file, plus the <textures> list of downloadable card art (see card_art()).
    with open(os.path.join(REPLIES_DIR, 'mlb_login.post_update.xml'), encoding='utf-8') as f:
        text = f.read()
    text = (text.replace('{now}', str(int(time.time()))).replace('{account_id}', str(ACCOUNT_ID)).replace('{user_name}', USER_NAME))
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    entries = card_art()['entries']
    if entries:
        textures = '<textures>%s</textures>' % ''.join('<texture name="%s" id="%d" md5="%s" content_url="%s"/>' % (esc(n), i, d, esc(u))
                                                      for n, i, d, u in entries)
        text = text.replace('</response>', textures + '</response>')
    return text.strip()


def unlocked_stadiums(params):
    # arena_buy_stadiums.unlocked_stadiums / unlocked_stadiums2 (0x9c9790, 0xcd8500): both walk
    # response/stadiums/stadium and mark each numeric id unlocked. Ids 0-29 are the thirty MLB parks (table
    # 0x249d010); 77 is the park the saved stadium choice of run 84 named. Our choice of what is unlocked.
    return '<response><stadiums>%s</stadiums></response>' % ''.join('<stadium id="%d"/>' % i for i in list(range(30)) + [77])


def view_cpu_teams(params):
    # The list behind the Play vs. CPU team select (stash VS_CPU; the screen code 0xea87b0 walks
    # VSCPU_VALUE.SKILL_LEVEL[difficulty].TEAM[index] and 0xea7980 uses the index as the MLB team
    # number). Names from the study reports\online\proposals\vs-cpu-setup.md (script hashes matched):
    # the screen reads VS_DIFFICULTY.NAME and, of the chosen TEAM, TEAM_ID (name and logo come from the
    # game's own team table), DIVISION, OVR_VAL / CON_VAL / PWR_VAL / PIT_VAL / DEF_VAL / SPD_VAL (the
    # bars), RECORD / TEAM_AVG / TEAM_ERA, and the reward chances COMMON ... DIAMOND (numbers; it adds
    # the percent sign). The row index must equal team_id. Counts come from the repeated children.
    levels = ['Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend']
    divisions = ['AL East', 'AL Central', 'AL West', 'NL East', 'NL Central', 'NL West']
    avg = lambda cs, *keys: int(sum(sum(c.get(k) or 0 for k in keys) / len(keys) for c in cs) / max(1, len(cs)))
    teams = []
    for i in range(len(MLB_TEAMS)):
        lineup, dh, bench, starters, relief = cpu_squad(i)
        hit, pit = lineup + dh, starters + relief
        teams.append('<team team_id="%d" division="%s" ovr_val="%d" con_val="%d" pwr_val="%d" pit_val="%d" def_val="%d" spd_val="%d" '
                     'record="0-0" team_avg=".000" team_era="0.00" common="0" bronze="0" silver="0" gold="0" diamond="0"/>'
                     % (i, divisions[i // 5], avg(hit + pit, 'ovr'), avg(hit, 'contact_left', 'contact_right'),
                        avg(hit, 'power_left', 'power_right'), avg(pit, 'ovr'), avg(hit, 'fielding_ability'), avg(hit, 'speed')))
    rows = ''.join(teams)
    return '<response><vscpu_value>%s</vscpu_value></response>' % ''.join('<skill_level name="%s">%s</skill_level>' % (level, rows)
                                                                           for level in levels)


FALLBACK_UNIFORM_CLUB = 126       # Combine Gray (EXTRA/CMB2) in both Show 24 MLBUNIS.JSON catalogues.
FALLBACK_UNIFORM_KITS = {'home': 552, 'away': 554}


def worn_uniform(value, side):
    """Resolve one side's on-field selector without changing the saved editor or picker selection."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = -1
    if (value & 0xffff) < 10000 or (value >= 0 and os.environ.get('BB_SHOW_UNIFORM_READBACK') != '0'):
        return value
    # 01.00 / 01.21 look up each high lane by the catalogue's global kit id
    # (0x7a5b10 / 0x7b3020). Use the same kit for all three uniform pieces.
    return FALLBACK_UNIFORM_CLUB | (FALLBACK_UNIFORM_KITS[side] * 0x0001000100010000)


def team_reply(squad, team, captains=None, *, parallels=None, mini=False):
    lineup, dh, bench, starters, relief = squad
    boosts = captain_boosts(captains)
    picked = captain_ids(captains)
    if not lineup or not team:
        return None
    if any('lineup_ord' in c for c in lineup + dh):       # a saved squad: its own batting order and positions
        order = sorted(lineup + dh, key=lambda c: c.get('lineup_ord', 0))
    else:
        order = sorted(lineup + dh, key=lambda c: -(c.get('contact_right', 0) + c.get('power_right', 0)))
    order_nodh = [c for c in order if c not in dh]
    players = []
    team_id = team.get('id', DD_TEAM_ID)
    walkup = (player_art().get('walkup_prefixes', {})
              if team_id >= len(MLB_TEAMS) and not team.get('mini_cpu') else {})

    def add(c, **slots):
        slots.update(player_fields(c))
        if c['item_id'] in walkup:
            slots['actionshot_small'] = walkup[c['item_id']]
        slots.setdefault('pitching_role', 0)
        slots.setdefault('pitching_position', 0)
        slots.setdefault('role', {'SP': 0, 'RP': 1, 'CP': 2}.get(c['display_position'], 7))   # 0 starter, 1 reliever, 2 closer, 7 position player (seen in the game's own team records)
        ratings = player_ratings(boosted_card(c, boosts.get(c['item_id'])))
        # is_active is compared with the word "true" (0x9d3fa0); "1" made the builder skip every player
        # player_stats follows stat_names (reader 0x9aebf0). The one name that matters to play is
        # ENERGY: it goes into the player's record (+0xc0); without it every pitcher starts at 0
        # ("pitcher out of energy" before the first pitch, run 81). 255 asks for the game's own
        # default by pitcher kind (tables at 0x2018c5c / 0x2018c68).
        c = {k: v for k, v in c.items() if not k.startswith('lineup_')}
        players.append('<arena_player %s/>' % card_attrs(c, parallels=parallels, is_active='true', player_attributes=ratings,
                                                         player_appearances=player_looks(c), player_stats='255', **slots))
    for c in order:
        code = c.get('lineup_pos', 9 if c in dh else FIELD_NUMBER.get(c['display_position'], 0))
        slots = {'position': FIELD_NUMBER.get(c['display_position'], 0), 'rwdh_pos': code, 'rwdh_ord': order.index(c),
                 'lwdh_pos': code, 'lwdh_ord': order.index(c)}
        if c in order_nodh:
            slots.update(rwodh_pos=code, rwodh_ord=order_nodh.index(c), lwodh_pos=code, lwodh_ord=order_nodh.index(c))
        add(c, **slots)
    for c in bench:
        add(c, position=FIELD_NUMBER.get(c['display_position'], 0))
    for i, c in enumerate(starters):
        slots = {'position': 0, 'pitching_role': 1, 'pitching_position': i}
        if i == 0:       # without a DH the first starter bats ninth
            slots.update(rwodh_pos=0, rwodh_ord=8, lwodh_pos=0, lwodh_ord=8)
        add(c, **slots)
    roles = [(2, 0), (3, 0), (3, 1), (4, 0), (4, 1), (4, 2), (4, 3), (5, 0)]     # closer, 2 setup, 4 middle, 1 long
    if team_id == DD_TEAM_ID and len(relief) == 8 and not mini:
        bullpen = [relief[i] for i in _BULLPEN_ROLE_ORDER]
    else:
        bullpen = legacy_bullpen(relief)
    for c, (role, slot) in zip(bullpen, roles):
        add(c, position=0, pitching_role=role, pitching_position=slot)
    esc = lambda v: str(v).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')
    colours = ' '.join('%s="%s"' % (k, esc(v)) for k, v in team.items() if k.endswith(('_hue', '_saturation', '_brightness'))
                       or k in ('audio_comm_location', 'audio_comm_name') or (k.startswith('uniform_') and k != 'uniform_id'))
    names = RATING_NAMES
    # onramp_step: the tutorial counts as finished when this is the number of tasks in
    # replies/arena_tutorial.get_user_progress.xml (0x8eb800, 0x920ba2). The game takes it from every team answer.
    return ('<response><arena_team id="%d" name="%s" location="%s" abbreviation="%s" mini_cpu="%d" tier="" trophy_data="" is_logo_approved="true" '
            'draft_state="0" has_dh="1" wins="%d" losses="%d" rating="0" rating_coop="0" logo_version="0" br_wins="0" br_losses="0" '
            'capt_pit="%d" capt_pos="%d" onramp_step="1" home_uniform_team_id="%d" away_uniform_team_id="%d" %s/>'
            # arena_players is a SIBLING of arena_team (0x9d3fa0 looks both up under <response>);
            # nested inside the team it was ignored and the game's roster stayed empty.
            '<arena_players total="%d" appearance_names="%s" attribute_names="%s" stat_names="ENERGY">%s</arena_players>'
            '</response>'
            % (team_id, esc(team.get('name', 'Squad')), esc(team.get('location', '')), esc(team.get('abbreviation', '')),
               team.get('mini_cpu', 0), team.get('casual_wins', team.get('mini_wins', 0)),
               team.get('casual_losses', team.get('mini_losses', 0)),
               picked['pitcher'], picked['position'],
               # Both Show 24 builds read home/away into logic+0x880/+0x878. A low word >= 10000
               # selects the generated kit (01.00 VA 0x18f7c98, 01.21 VA 0x192b73f).
               worn_uniform(team.get('home_uniform_id', team_id), 'home'), worn_uniform(team.get('away_uniform_id', team_id), 'away'),
               colours, len(players), '|'.join(f['name'] for f in looks_fields()), names, ''.join(players)))


def loading_screen(params):
    global _affinity_lineup
    _affinity_lineup = None
    query = params_of(params)
    try:
        team_ids = [int(query[f'{side}_team_id']) for side in ('home', 'away')]
    except (KeyError, TypeError, ValueError):
        return None
    if team_ids.count(DD_TEAM_ID) != 1:
        return None
    club, = (team_id for team_id in team_ids if team_id != DD_TEAM_ID)
    if not 0 <= club < len(MLB_TEAMS):
        return None

    squads = {DD_TEAM_ID: current_squad(), club: showdown_cpu_squad(club)}
    state = load_state()
    report = captain_report(squads[DD_TEAM_ID], state)
    levels = owned_parallel_levels(state)
    body = loading_cards(*(squads[team_id] for team_id in team_ids),
                         captains=tuple(report if team_id == DD_TEAM_ID else None for team_id in team_ids),
                         parallels=tuple(levels if team_id == DD_TEAM_ID else None for team_id in team_ids))
    if body is not None:
        local = squads[DD_TEAM_ID]
        _affinity_lineup = (team_ids, affinity_squad_clubs(local),
                            tuple(card['item_id'] for group in local for card in group))
    return body


def loading_cards(home, away, captains=(None, None), *, parallels=(None, None)):
    rows = []
    for roster, report, levels in zip((home, away), captains, parallels):
        squad = [card for group in roster for card in group]
        # VERIFIED 0x9c7ef0: the lookup uses rows 0–25 for home and the rest for away.
        if len(squad) != 26:
            return None
        for card in squad:
            rows.append('<player %s/>' % card_attrs(
                card, parallels=levels, bat_hand=HAND.get(card.get('bat_hand'), 0),
                throw_hand=HAND.get(card.get('throw_hand'), 0),
                is_live_set=int(card.get('series') == 'Live'),
                **{'captain': 0, 'captained': 0, **captain_flags(card, report)}, set_name=card.get('set_name') or ''))

    sides = []
    for side, report in zip(('home', 'away'), captains):
        attrs, captain_slots = loading_captains(report)
        sides.append(f'<captains_{side} has_pitcher="{attrs["has_pitcher"]}" has_position="{attrs["has_position"]}">'
                     f'{captain_slots}</captains_{side}>')
    captains = ''.join(sides)
    # VERIFIED 0xb602f0: the callback stashes this response as arena_ls_stash.
    return (f'<response><tourncheck home="0" away="0"/><cards>{"".join(rows)}</cards>'
            f'{captains}</response>')


# DD Casual exchanges the inputs to the native team builders. The LE77 cards
# and their ratings, appearances and art handles are resolved on each server.
DD_SNAPSHOT_MAX_BYTES = 4096
_DD_ROSTER_SIZES = {'lineup': 9, 'bench': 4, 'starters': 5, 'relief': 8}
_DD_LABELS = {'name': 40, 'location': 40, 'abbreviation': 8}
_DD_COLOURS = {f'{colour}_{part}' for colour in ('primary', 'secondary', 'tertiary')
               for part in ('hue', 'saturation', 'brightness')}
_DD_NUMBERS = _DD_COLOURS | {'audio_comm_location', 'audio_comm_name'}
_DD_RECORDS = {'casual_wins', 'casual_losses'}
_DD_UNIFORMS = {'home_uniform_id', 'away_uniform_id'}
_DD_PALETTES = {f'uniform_{part}_{side}' for side in ('home', 'away')
                for part in ('cap', 'jersey', 'sleeve', 'namenum', 'pants', 'helmet', 'sockshoes',
                             'batting_gloves', 'jacket', 'catcher_gear')} | {'uniform_favorite_colors'}
_DD_TEAM_FIELDS = _DD_LABELS.keys() | _DD_NUMBERS | _DD_RECORDS | _DD_UNIFORMS | _DD_PALETTES
_DD_STOCK_PRESENTATION = {key: value for key, value in _cpu_team(0, '', '', '').items() if key in _DD_NUMBERS}


class DDPlayingSquad(NamedTuple):
    view: str
    roster: tuple
    captains: dict
    parallels: dict
    team: dict


class DDMatch(NamedTuple):
    peer_id: int
    own_view: str
    peer_view: str
    loading: str
    teams: dict
    stadium_id: int
    own_card_ids: tuple


def dd_view_digest(view):
    return hashlib.sha256(ET.canonicalize(view).encode('utf-8')).hexdigest()


def dd_roster_ids(saved):
    if not isinstance(saved, dict) or saved.keys() != _DD_ROSTER_SIZES.keys():
        raise ValueError('invalid DD roster groups')
    for group, size in _DD_ROSTER_SIZES.items():
        if not isinstance(saved[group], list) or len(saved[group]) != size:
            raise ValueError('incomplete DD roster')
    if (any(not isinstance(row, list) or len(row) != 2 or type(row[1]) is not int
            for row in saved['lineup']) or {row[1] for row in saved['lineup']} != set(range(1, 10))):
        raise ValueError('invalid DD field positions')
    ids = squad_ids(saved)
    if any(type(item) is not int or not 1 <= item <= 0xffffffff for item in ids) or len(set(ids)) != 26:
        raise ValueError('invalid DD card IDs')
    return ids


def dd_team_field_ok(key, value):
    if key in _DD_LABELS:
        return isinstance(value, str) and len(value) <= _DD_LABELS[key] and (not value or value.isprintable())
    if key in _DD_UNIFORMS:
        if type(value) is not int and not (isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,20}', value)):
            return False
        value = int(value)
        # Show 24 uses 16-bit kit lanes. The fallback alone uses kits 552 and 554.
        return value == -1 or 10000 <= value <= 0xffff or (
            0 <= value <= 0xffffffffffffffff and (value & 0xffff) <= 999)
    if key in _DD_RECORDS:
        return type(value) is int and 0 <= value <= 0xffffffff
    if key in _DD_NUMBERS:
        numeric = type(value) is int or isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,10}', value)
        return numeric and -(2**31) <= int(value) <= 0xffffffff
    return (isinstance(value, str) and len(value) <= 512 and re.fullmatch(r'(?:-?[0-9]{1,5},)*', value)
            and all(-1 <= int(part) <= 255 for part in value.split(',')[:-1]))


def freeze_dd_squad(*, squad=None, record=None, captains=True, max_parallel=None, parallels=True):
    """The active DD squad (or ``squad``, an event or drafted squad) as a snapshot and its playing view.
    ``record`` gives the wins and losses the view shows (the run's); event and drafted squads have no
    captains, and drafted Battle Royale cards (not owned) no parallel levels (``parallels=False``).
    ``max_parallel`` caps the parallel levels the squad plays with (an event's rule; None: as owned)."""
    try:
        state = load_state(migrate_team=False)
        migrate_local_team(state)  # Work on the copy, including when an older save needs migration.
        team = state.get('arena_team')
        if not isinstance(team, dict) or not team:
            raise ValueError('create a DD team before searching')
        saved = squad or state.get('squad') or default_squad(cards(state))
    except StateUnreadable as error:
        raise ValueError('DD progress could not be read') from error
    if isinstance(saved, dict):
        saved = {group: saved.get(group, []) for group in _DD_ROSTER_SIZES}
    ids = dd_roster_ids(saved)
    roster = current_squad(saved)
    by_id = {card['item_id']: card['uuid'] for group in roster for card in group}
    if len(by_id) != len(ids):
        raise ValueError('a DD card is missing from the local catalogue')
    captains = captain_report(roster, state) if captains else {}
    levels = owned_parallel_levels(state) if parallels else {}
    if max_parallel is not None:
        levels = {uuid: min(level, max_parallel) for uuid, level in levels.items() if min(level, max_parallel)}
    fields = _DD_STOCK_PRESENTATION | {key: value for key, value in team.items() if key in _DD_TEAM_FIELDS}
    record = state.get('h2h', {}).get('dd_casual', {}) if record is None else record
    fields.update(casual_wins=record.get('wins', 0), casual_losses=record.get('losses', 0))
    view = team_reply(roster, {'id': DD_TEAM_ID, **fields}, captains, parallels=levels)
    picks = captain_ids(captains)
    snapshot = dict(version=1, roster=saved, team=fields,
                    captains=[picks['position'], picks['pitcher']],
                    levels=[levels.get(by_id[item_id], 0) for item_id in ids],
                    view_sha256=dd_view_digest(view))
    return snapshot, restore_dd_squad(snapshot)


def restore_dd_squad(snapshot):
    fields = {'version', 'roster', 'team', 'captains', 'levels', 'view_sha256'}
    if (not isinstance(snapshot, dict) or snapshot.keys() != fields
            or type(snapshot['version']) is not int or snapshot['version'] != 1
            or len(json.dumps(snapshot).encode('utf-8')) > DD_SNAPSHOT_MAX_BYTES):
        raise ValueError('invalid DD squad snapshot')
    ids = dd_roster_ids(snapshot['roster'])
    levels, picks = snapshot['levels'], snapshot['captains']
    for values, count, highest in ((levels, 26, 5), (picks, 2, 0xffffffff)):
        if (not isinstance(values, list) or len(values) != count
                or any(type(item) is not int or not 0 <= item <= highest for item in values)):
            raise ValueError('invalid DD parallel levels or captain IDs')
    team = snapshot['team']
    if (not isinstance(team, dict) or team.keys() - _DD_TEAM_FIELDS
            or any(not dd_team_field_ok(key, value) for key, value in team.items())):
        raise ValueError('invalid DD team presentation')
    digest = snapshot['view_sha256']
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('invalid DD playing view digest')

    roster = current_squad(snapshot['roster'])
    by_id = {card['item_id']: card['uuid'] for group in roster for card in group}
    if len(by_id) != len(ids):
        raise ValueError('a DD card is missing from the local catalogue')
    captains = {}
    for kind, item in zip(('position', 'pitcher'), picks):
        if item:
            card = card_by_id(item)
            if not is_captain_card(card) or captain_kind(card) != kind:
                raise ValueError('a DD captain is missing from the local catalogue')
            captains[kind] = (card, captain_status(card, roster))
    parallels = {by_id[item]: level for item, level in zip(ids, levels) if level}
    view = team_reply(roster, {'id': DD_TEAM_ID, **team}, captains, parallels=parallels)
    if view is None or dd_view_digest(view) != digest:
        raise ValueError('DD playing views differ between card catalogues')
    return DDPlayingSquad(view, roster, captains, parallels, team)


def bind_dd_squads(own, peer, role, peer_id, stadium_id):
    home, away = (own, peer) if role == 'host' else (peer, own)
    loading = loading_cards(home.roster, away.roster, (home.captains, away.captains),
                            parallels=(home.parallels, away.parallels))
    if loading is None:
        raise ValueError('could not build both DD loading sides')
    teams = {}
    for side, squad in (('home', home), ('away', away)):
        local = squad is own
        team = squad.team
        teams[side] = dict(id=DD_TEAM_ID, name=team.get('name', 'Squad'), location=team.get('location', ''),
                           owner_id=ACCOUNT_ID if local else peer_id,
                           squad_attributes=ranked_squad_attributes(squad.roster),
                           **{key: team.get(key, 0) for key in _DD_COLOURS})
    own_card_ids = tuple(card['item_id'] for group in own.roster for card in group)
    return DDMatch(peer_id, own.view, peer.view, loading, teams, stadium_id, own_card_ids)


def h2h_dd_reply(name, q, session):
    match = session.dd
    if match is None:
        return None
    event = getattr(session, 'event', None)
    br = getattr(session, 'br', None)
    squad_types = (0, EVENT_SQUAD_TYPE) if event else (0, BR_SQUAD_TYPE) if br else (0,)
    if br and name == 'game_option.view' and q.get('game_type') in ('ARENA', 'ARENAGAUNT'):
        # Show 23 sends ARENAGAUNT for Battle Royale (the executable holds it); ARENA is answered the same way.
        response = ET.Element('response')
        mini_node(response, 'game_options', innings=br['innings'], stadium_id=match.stadium_id,
                  hitting_difficulty=br['difficulty'], pitching_difficulty=br['difficulty'],
                  guess_pitch='Off', quick_counts='Off', strike_zone='On', hot_zones='On',
                  balks='Off', umpire_accuracy='Personalized', umpire_close_plays='Average',
                  ejections='Off', injuries='Off', presentation_mode='Hybrid', extra_innings_runner='On')
        return envelope(mini_xml(response)), f'DD Battle Royale: {br["innings"]} innings, {br["difficulty"]}'
    if event and name == 'game_option.view' and q.get('game_type') in ('ARENA', 'ARENAEVENT'):
        # The executable holds ARENAEVENT next to ARENA (Show 23 sends it for Events); which one Show 24's
        # Events pregame sends is open, so both are answered with the event's own options.
        response = ET.Element('response')
        mini_node(response, 'game_options', innings=event['innings'], stadium_id=match.stadium_id,
                  hitting_difficulty=event['difficulty'], pitching_difficulty=event['difficulty'],
                  guess_pitch='Off', quick_counts='Off', strike_zone='On', hot_zones='On',
                  balks='Off', umpire_accuracy='Personalized', umpire_close_plays='Average',
                  ejections='Off', injuries='Off', presentation_mode='Hybrid', extra_innings_runner='On')
        return envelope(mini_xml(response)), f'DD Events: {event["innings"]} innings, {event["difficulty"]}'
    if name == 'arena_team.view' and q.get('squad_type') in squad_types and q.get('is_cpu_game') is not True:
        if q.get('player_id') == ACCOUNT_ID:
            return envelope(match.own_view), 'DD Casual: own squad'
        if q.get('player_id') == match.peer_id:
            return envelope(match.peer_view), 'DD Casual: peer squad'
        return envelope(status=1, message='Unknown DD Casual player.'), 'DD Casual: refused'
    if (name == 'arena_squad.get_loading_screen' and q.get('home_team_id') == q.get('away_team_id') == DD_TEAM_ID
            and q.get('home_squad_type') == q.get('away__squad_type', q.get('away_squad_type'))
            and q.get('home_squad_type') in squad_types):
        return envelope(match.loading), 'DD Casual: loading squads'
    if name == 'game_option.view' and q.get('game_type') == 'ARENA':
        # SHOW24_PVP_INNINGS for DD Casual (and Ranked); a friend match answers its challenge's innings.
        response = ET.Element('response')
        mini_node(response, 'game_options', innings=session.innings, stadium_id=match.stadium_id,
                  hitting_difficulty='All-Star', pitching_difficulty='All-Star',
                  guess_pitch='Off', quick_counts='Off', strike_zone='On', hot_zones='On',
                  balks='Off', umpire_accuracy='Personalized', umpire_close_plays='Average',
                  ejections='Off', injuries='On', presentation_mode='Hybrid', extra_innings_runner='On')
        return envelope(mini_xml(response)), 'DD Casual: home park'
    return None


# ---------------------------------------------------------------- Play vs. CPU postgame summary
SUMMARY_SIDES = ('home', 'away')
INNING_HEADER = re.compile(r'(?:\^c\d+\^)?Inning (\d+):(?:\^c\d+\^)?')
BATTING_HEADER = re.compile(r'(?:^|\^n\^)([^^\r\n]+?) batting\.\s')
HALF_TOTALS = re.compile(r'\^n\^Runs:\s*(\d+)\s+Hits:\s*(\d+)\s+Walks:\s*\d+'
                         r'\s+Errors:\s*(\d+)\s+Pitches:\s*\d+')
_summary_setup = None


# Show 24 aggregate writer 0x9e3a00 (01.00), 0x9f1960 (01.21).
# Compact card indices are relative to the batting or pitching block.
TEAM_STAT_WORDS = {
    'hits': 0, 'at_bats': 1, 'total_bases': 2, 'home_runs': 3, 'doubles': 4, 'triples': 5,
    'rbi': 6, 'runs': 7, 'walks': 8, 'batting_strikeouts': 12, 'stolen_bases': 13, 'errors': 17,
    'hits_allowed': 23, 'runs_allowed': 24, 'earned_runs_allowed': 25, 'walks_allowed': 26,
    'pitching_strikeouts': 27,
}
CARD_BATTING_WORDS = {
    'hits': 5, 'at_bats': 0, 'total_bases': 11, 'home_runs': 24, 'doubles': 22, 'triples': 23,
    'rbi': 9, 'runs': 8, 'walks': 36, 'batting_strikeouts': 10, 'stolen_bases': 44, 'errors': 42,
    'plate_appearances': 13,  # B+0x1a, includes walks and sacrifices.
}
CARD_PITCHING_WORDS = {
    'pitching_outs': 19, 'hits_allowed': 4, 'runs_allowed': 8, 'earned_runs_allowed': 9,
    'walks_allowed': 41, 'pitching_strikeouts': 12,
}
# Single-game flags from the compact card collector (01.00 0x9ee02c–0x9ee20e).
# The named box builder identifies selectors 0x1f (W), 0x2b (S) and 0x35 (H).
CARD_PITCHING_FLAGS = {
    'complete_games': 26, 'shutouts': 27, 'quality_starts': 28,
    'pitching_wins': 29, 'saves': 35, 'holds': 39,
}


def stat_array(r, count):
    if r.u8() != count:
        raise ValueError('unexpected game stat array count')
    r.take(count * 4)


def stat_vector_count(r):
    count = r.u32()
    if count > 64:  # Observed player vectors have 26 rows; leave room for display notes/substitutions.
        raise ValueError('game stat vector exceeds 64 entries')
    return count


GAME_STAT_DIAGNOSTICS = ContextVar('game_stat_diagnostics', default=None)


def read_stat_box(r, side, team_id, words, diagnostics):
    # 0x9e6600 / 0x9f4560: the inning display has nine slots. Full-game named totals
    # include extra innings, so reconcile those instead of summing the slots.
    r.string(check_length=True)
    display_team = r.u32()
    if display_team != team_id:
        diagnostics.append(f'{side} display team {display_team} vs report {team_id}')
    r.take(8)
    for _ in range(3):
        stat_array(r, 9)
    # The name-based batter rows independently corroborate aggregate
    # doubles, triples, HR, steals and errors when every batter is displayed.
    batting_lanes = ((0, 1), (1, 7), (2, 0), (3, 6), (4, 8), (5, 12),
                     (7, 4), (8, 5), (9, 3), (13, 17), (16, 13))
    named_batting = [0] * len(batting_lanes)
    for _ in range(stat_vector_count(r)):
        r.string(check_length=True)
        values = struct.unpack('<25I', r.take(25 * 4))
        for i, (field, _) in enumerate(batting_lanes):
            named_batting[i] += values[field]
    batting = struct.unpack('<6I', r.take(24))
    for _ in range(2):
        for _ in range(stat_vector_count(r)):
            r.string(check_length=True)
    named_pitching = [0] * 5
    for _ in range(stat_vector_count(r)):
        r.string(check_length=True)
        r.string(check_length=True)
        values = struct.unpack('<18I', r.take(18 * 4))
        for i, value in enumerate(values[:5]):
            named_pitching[i] += value
    r.string(check_length=True)
    pitching = struct.unpack('<5I', r.take(20))
    for _ in range(stat_vector_count(r)):
        r.string(check_length=True)
        r.string(check_length=True)
    # Presentation can omit a card, e.g. a pitcher's fielding error in a DH game.
    fields = {index: field for field, index in TEAM_STAT_WORDS.items()}
    for label, values, indices in (
        ('display batting totals', batting, (1, 7, 0, 6, 8, 12)),
        ('display pitching totals', pitching, (23, 24, 25, 26, 27)),
        ('named batting rows', named_batting, [i for _, i in batting_lanes]),
        ('named pitching rows', named_pitching, (23, 24, 25, 26, 27)),
    ):
        for value, index in zip(values, indices):
            if value != words[index]:
                diagnostics.append(f'{side} {label} {fields[index]}={value} vs aggregate={words[index]}')


def read_card_game_stats(r, team_id, *, v11, project=True):
    # Show 24 row writers 0x9e9b50 / 0x9f7ab0. The injury and trailing
    # strings can vary in length even on players with no game activity.
    cards = {}
    players = stat_vector_count(r)
    outs = 0 if players else None
    for _ in range(players):
        item, _, team, lookup = struct.unpack('<iiQi', r.take(20))
        r.take(32)  # eight more i32
        r.take(4 if v11 else 3)  # one more flag precedes the injury string in v11
        r.string(check_length=True)
        batting_bytes, pitching_bytes = r.take(63), r.take(66)
        r.string(check_length=True)
        if not project:
            count, = struct.unpack_from('<h', pitching_bytes, 2 * CARD_PITCHING_WORDS['pitching_outs'])
            outs = outs + count if outs is not None and count >= 0 else None
            continue
        if item <= 0 or item != lookup or team != team_id or item in cards:
            raise ValueError('ambiguous game stat card or team')
        batting = struct.unpack('<17h29B', batting_bytes)
        pitching = struct.unpack('<22h22B', pitching_bytes)
        bat = {field: batting[index] for field, index in CARD_BATTING_WORDS.items()}
        pitch = {field: pitching[index] for field, index in CARD_PITCHING_WORDS.items()}
        pitch.update((field, pitching[index]) for field, index in CARD_PITCHING_FLAGS.items()
                     if pitching[index] in (0, 1))
        cards[item] = {'batting': bat, 'pitching': pitch}
    if project and not cards:
        raise ValueError('empty game stat card vector')
    return cards if project else outs


def decode_game_stats(r, aggregates, ids, record, *, v11=False, validate_only=False, strict=False):
    """Validate the optional tail independently of the accepted result header."""
    diagnostics = GAME_STAT_DIAGNOSTICS.get()
    if diagnostics is None:
        diagnostics = []
    try:
        if not 0 < r.left() <= 1 << 20:
            raise ValueError('missing or oversized stat tail')
        for _ in SUMMARY_SIDES:  # pitcher slots
            r.take(8)
            stat_array(r, 5)
            stat_array(r, 7)
            r.take(4)
        for _ in range(3):      # pitcher decisions
            r.string(check_length=True)
            r.take(12)
        for side in SUMMARY_SIDES:
            read_stat_box(r, side, ids[side], aggregates[side], diagnostics)
        r.take(37)              # game metadata
        challenge = r.u32()     # final word, interpreted as challenge ID for Conquest
        if not validate_only and record['game_type'] == 'ARENA' and record['sub_mode'] == 8:
            record['conquest_challenge_id'] = challenge
        sides = {}
        pitching_outs = {}
        for side in SUMMARY_SIDES:
            cards = read_card_game_stats(r, ids[side], v11=v11, project=not validate_only)
            words = aggregates[side]
            if validate_only:
                # Word 22 counts whole innings. The pitcher rows also count partial
                # innings, without requiring a usable card ID for result reporting.
                if cards is not None and cards // 3 == words[22]:
                    pitching_outs[side] = cards
                continue
            team = {field: words[index] for field, index in TEAM_STAT_WORDS.items()}
            totals = dict(team, pitching_outs=words[22])
            for field, total in totals.items():
                lane = 'batting' if field in CARD_BATTING_WORDS else 'pitching'
                values = [card[lane][field] for card in cards.values()]
                compact = sum(values)
                comparable = compact // 3 if field == 'pitching_outs' else compact
                if comparable != total or min(values) < 0:
                    diagnostics.append(f'{side} dropped {field}: compact={compact}, aggregate={total}'
                                       + (' innings' if field == 'pitching_outs' else '')
                                       + (' (negative card value)' if min(values) < 0 else ''))
                    team.pop(field, None)
                    for card in cards.values():
                        del card[lane][field]
                else:
                    team[field] = compact
            sides[side] = {'team': team, 'cards': cards}
        if r.left():
            raise ValueError('unexpected bytes after game stat records')
        if validate_only:
            record['pitching_outs'] = pitching_outs
        return sides
    except (ValueError, struct.error) as error:
        if strict:
            raise
        diagnostics.append(f'dropped stat tail: {error}')
        return None


# The game log names the fixed difficulty, for example "Hitting Difficulty is Veteran." in
# Show 24 and "Pitching Difficulty is Rookie." in Show 23. Dynamic difficulty is written as
# "Dynamic Pitching difficulty is Beginner. ..." and has no fixed level.
LOG_DIFFICULTY = re.compile(r'(?<!Dynamic )\b(Hitting|Pitching) Difficulty is ([A-Za-z -]+?)\.')


def decode_log_difficulty(log):
    """The fixed difficulty in a game log as an index into AFFINITY_DIFFICULTIES, or None.
    If the log names hitting and pitching levels, the lower one counts."""
    levels = {name.casefold(): index for index, name in enumerate(AFFINITY_DIFFICULTIES)}
    found = [levels.get(name.strip().casefold()) for _, name in LOG_DIFFICULTY.findall(log or '')]
    if not found or None in found:
        return None
    return min(found)


def decode_summary_record(data, *, include_stats=False, record_version=None, require_complete=False):
    # Uploads write version 11 as 0x16 (01.00 0x9f1cac / 01.21 0x9ffc0c).
    # ScoreInfo writes the same v11 record directly after its session ID.
    # Archived uploads without the version byte retain the legacy layout.
    r = Reader(data)
    if record_version is None:
        v11 = data[:1] == b'\x16'
    elif record_version == 11:
        v11 = True
    else:
        raise ValueError('unsupported game record version')
    if v11 and record_version is None:
        r.u8()
    game_type, outcome, uuid = (r.string(check_length=True) for _ in range(3))
    r.u32()
    sub_mode = r.u32()
    r.u64()
    r.string(check_length=True)
    r.take(32 if v11 else 28)  # u32, 16 bytes, then three u32 in v11
    players = {}
    for side in SUMMARY_SIDES:
        if r.u8() != 3:
            raise ValueError('unexpected player ID count')
        players[side] = r.u64()
        r.take(16)
    if v11:
        for _ in SUMMARY_SIDES:
            stat_array(r, 3)  # two additional counted triples of u32
    ids = {side: r.u32() for side in SUMMARY_SIDES}
    r.take(8)           # eight flags
    scheduled = r.u32()
    r.take(8)
    totals, aggregates = {}, {}
    for side in SUMMARY_SIDES:
        stats = struct.unpack('<35I', r.take(35 * 4))
        # Word 6 is RBI. A fielding error can produce a run without an RBI.
        totals[side] = {'runs': stats[7], 'hits': stats[0]}
        aggregates[side] = stats
    stat_array(r, 26)  # counters are unrelated to innings
    record = dict(game_type=game_type, outcome=outcome, uuid=uuid, sub_mode=sub_mode,
                  players=players, ids=ids, scheduled=scheduled, totals=totals,
                  fielding_errors={side: stats[TEAM_STAT_WORDS['errors']]
                                   for side, stats in aggregates.items()},
                  log=r.string(check_length=True))
    record['difficulty'] = decode_log_difficulty(record['log'])
    if include_stats or require_complete:
        stats = decode_game_stats(r, aggregates, ids, record, v11=v11,
                                  validate_only=not include_stats, strict=require_complete)
        if include_stats:
            record['stats'] = stats
    outs = record.get('pitching_outs', {})
    if 'home' in outs and outs['home'] == outs.get('away') and totals['away']['runs'] > totals['home']['runs']:
        record['full_line_score_innings'] = full_line_score_innings(record)
    return record


def full_line_score_innings(record):
    """Corroborate both completed halves by batting order, even for identical club names."""
    sections = INNING_HEADER.split(record['log'])
    score = {side: [0, 0] for side in SUMMARY_SIDES}
    innings = list(zip(sections[1::2], sections[2::2]))
    for inning, (label, section) in enumerate(innings, 1):
        halves = BATTING_HEADER.split(section)[2::2]
        if int(label) != inning or len(halves) != 2:
            return None
        for side, half in zip(('away', 'home'), halves):
            rows = HALF_TOTALS.findall(half)
            if len(rows) != 1:
                return None
            for i in range(2):
                score[side][i] += int(rows[0][i])
    if all(score[side] == [record['totals'][side][field] for field in ('runs', 'hits')]
           for side in SUMMARY_SIDES):
        return len(innings)
    return None


def decode_line_score(record, teams):
    by_name = {}
    for side, team in teams.items():
        for name in (team['name'], f'{team["location"]} {team["name"]}'):
            name = name.strip().casefold()
            if by_name.setdefault(name, side) != side:
                by_name[name] = 'order'  # Both sides have it (two default "Labs"): the visitors bat first.
    scores = {side: {} for side in SUMMARY_SIDES}
    hits = dict.fromkeys(SUMMARY_SIDES, 0)
    errors = dict.fromkeys(SUMMARY_SIDES, 0)
    sections = INNING_HEADER.split(record['log'])
    innings = list(zip(sections[1::2], sections[2::2]))
    last = 0
    for label, section in innings:
        inning = int(label)
        halves = BATTING_HEADER.split(section)
        if inning != last + 1 or (last and last not in scores['home']):
            raise ValueError('missing inning log')
        for order, (name, half) in enumerate(zip(halves[1::2], halves[2::2])):
            side = by_name.get(name.strip().casefold())
            if side == 'order':
                side = ('away', 'home')[order] if order < 2 else None
            totals = HALF_TOTALS.findall(half)
            if side is None or inning in scores[side] or len(totals) > 1:
                raise ValueError('unknown, repeated or incomplete half-inning')
            if totals:
                runs, half_hits, field_errors = map(int, totals[0])
            else:
                if (side != 'home' or inning != len(innings) or inning not in scores['away']
                        or record['outcome'] != 'FINISHED' or inning < record['scheduled']):
                    raise ValueError('missing half-inning totals')
                # Inferred from completed Show 24 logs: a walk-off that omits its last
                # totals row can still be reconciled against the final aggregate.
                plays, footer, _ = half.partition('^n^Game Log Legend^n^')
                if not footer or not plays.removesuffix('^n^').strip() or '^n^Runs:' in plays:
                    raise ValueError('missing or malformed walk-off play-by-play')
                home = record['totals']['home']
                home_before = sum(scores['home'].values())
                away = sum(scores['away'].values())
                if (not home_before <= away < home['runs']
                        or inning > record['scheduled'] and home_before != away - scores['away'][inning]):
                    raise ValueError('missing totals for a half-inning without a walk-off')
                runs = home['runs'] - home_before
                half_hits = home['hits'] - hits['home']
                field_errors = record.get('fielding_errors', {}).get('away', errors['away']) - errors['away']
                if min(half_hits, field_errors) < 0:
                    raise ValueError('line score disagrees with aggregate')
            scores[side][inning] = runs
            hits[side] += half_hits
            # The batting half reports errors committed by the fielding side.
            errors['home' if side == 'away' else 'away'] += field_errors
        if inning not in scores['away']:
            raise ValueError('missing top half')
        last = inning
    if not last:
        raise ValueError('missing inning log')
    for side in SUMMARY_SIDES:
        aggregate = record['totals'][side]
        if (sum(scores[side].values()), hits[side]) != (aggregate['runs'], aggregate['hits']):
            raise ValueError('line score disagrees with aggregate')
    if record['outcome'] == 'FINISHED':
        home_ahead = record['totals']['home']['runs'] > record['totals']['away']['runs']
        if last < record['scheduled'] or (last not in scores['home'] and not home_ahead):
            raise ValueError('finished game log ends early')
    return last, scores, errors


def fallback_innings(record):
    # Used when the line score cannot be decoded: the innings the log shows, else the scheduled length for a
    # finished game, else 0. Only the summary's inning count uses it; runs and errors stay empty.
    sections = INNING_HEADER.split(record.get('log') or '')
    labels = [int(label) for label in sections[1::2] if str(label).strip().isdigit()]
    if labels:
        return max(labels)
    return (record.get('scheduled') or 0) if record.get('outcome') == 'FINISHED' else 0


# VERIFIED script aliases (FRONTEND.PS4 chunks 0x3daae0, 0x1d0720). Values are GUESS defaults.
SUMMARY_DEFAULTS = {
    's_____99z7rvf5xb__': 0,   # 0xec726f5d
    's_____99z94war_a_9': 0,   # 0x8d706872
    's_____9z99alst9_z9': 0,   # 0xbe161c74
    's_____9999vvrves9d': '',  # 0xf5635e2b
    's_____9999rsfvyz1m': '',  # 0xed6f4222
    's_____99yzyvcc_rz_': 0,   # 0xc0624c46
}
SUMMARY_TEAM_DEFAULTS = {
    's_____779z018c____': '',  # 0x87067246
    's_____79991vfv_b5z': '',  # 0x86724635
    's_____79991vfw_b5z': '',  # 0x86724634
    's_____79993war_a9y': '',  # 0x84704d32
    's_____79993war_a9x': '',  # 0x84704d33
}


def summary_is_local(team):
    """The player's own team in a summary: marked when it was saved (summary_local_team), or one
    whose owner is this run's account id. A saved owner_id is never compared alone, because the
    account id changes with friend play (BB_LOCAL_ACCOUNT_ID) and is not kept in the save."""
    return team.get('local') is True or team.get('owner_id') == ACCOUNT_ID


def summary_teams(record, mine):
    # VERIFIED 0xa78a92-0xa78ae2: the first player on each side identifies the local account.
    local, = [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID]
    cpu = 'home' if local == 'away' else 'away'
    if record['ids'][local] not in (mine['id'], LEGACY_DD_TEAM_ID):
        raise ValueError('unknown local team')
    club = record['ids'][cpu]
    if club >= LEGACY_CPU_TEAM_BASE:  # Convert only the CPU side of an older upload (run 91).
        club -= LEGACY_CPU_TEAM_BASE
    if not 0 <= club < len(MLB_TEAMS):
        raise ValueError('unknown MLB opponent')
    opponent = _cpu_team(club, *MLB_TEAMS[club])
    return {local: mine, cpu: dict(opponent, owner_id=0, owner_name='CPU')}


def summary_local_team(state):
    team = state.get('arena_team')
    if not isinstance(team, dict):
        team = {}
    mine = dict(id=DD_TEAM_ID, name=team.get('name') or 'Squad', location=team.get('location') or '',
                owner_id=ACCOUNT_ID, owner_name=USER_NAME, local=True)
    for part in ('hue', 'saturation', 'brightness'):
        key = 'primary_' + part
        try:
            mine[key] = int(team.get(key, 0))
        except (TypeError, ValueError):
            mine[key] = 0
    return mine


def remember_summary_setup(params):
    # Run 91 loading request #109 gives both wire IDs, before the upload has a UUID.
    global _summary_setup
    _summary_setup = None
    query = params_of(params)
    try:
        ids = {side: int(query[f'{side}_team_id']) for side in SUMMARY_SIDES}
    except (KeyError, ValueError, TypeError):
        return
    _summary_setup = (ids, summary_local_team(load_state()))


def remember_summary_upload(state, record):
    global _summary_setup
    setup, _summary_setup = _summary_setup, None
    try:
        if record['game_type'] != 'ARENA' or not record['uuid']:
            return False
        if state.get('last_game_summary', {}).get('uuid') == record['uuid']:
            return False  # Reused UUID: retain the original setup and capture time.
        mine = setup[1] if setup and setup[0] == record['ids'] else summary_local_team(state)
        summary_teams(record, mine)  # Validate sides before committing metadata (game_create saves).
    except ValueError:
        return False
    state['last_game_summary'] = dict(uuid=record['uuid'], local_team=mine, created_at=int(time.time()))
    return True


def summary_response(teams, record=None, innings=0, scores=None, errors=None, created_at=0):
    # VERIFIED native children and colour triplets (0xb5a440, 0xbfd560). See
    # reports/online/proposals/game-summary.md for the script operands and their aliases.
    def node(parent, tag, fields):
        return ET.SubElement(parent, tag, {k: str(v) for k, v in fields.items()})

    scores = scores or {}
    errors = errors or {}
    winner = loser = None
    if record and record['outcome'] == 'FINISHED':
        home, away = (record['totals'][side]['runs'] for side in SUMMARY_SIDES)
        if home != away:
            winner, loser = SUMMARY_SIDES if home > away else SUMMARY_SIDES[::-1]
    # GUESS: only a decisive FINISHED game shows a result. A QUIT has an observed
    # line score, but run 91 cannot establish the winner or any reward changes.
    won = bool(winner and summary_is_local(teams[winner]))
    lost = bool(loser and summary_is_local(teams[loser]))
    attrs = dict(SUMMARY_DEFAULTS, game_type='Play vs. CPU', created_at=created_at,
                 sub_mode=record['sub_mode'] if record else 0, home_won=int(winner == 'home'),
                 is_ai_game='true', is_winning_team=str(won).lower(),
                 winning_team=teams[winner]['name'] if winner else '', display_index=0, tickets_earned=0,
                 wins=int(won), losses=int(lost), cum_wins=int(won),
                 skill_level_id=0, skill_level_name='Rookie' if record else '')  # GUESS difficulty default
    # GUESS: hold all reward thresholds above the single-match win counter on a decoded game.
    for prefix, count in (('reward', 5), ('cum_reward', 4)):
        attrs.update({f'{prefix}{i}': i + 1 if record else 0 for i in range(1, count + 1)})
    for label, side in (('home', 'home'), ('away', 'away'), ('win', winner), ('lose', loser)):
        for part in ('hue', 'saturation', 'brightness'):
            key = 'primary_' + part
            attrs[f'{label}_{key}'] = teams.get(side, {}).get(key, 0) if record else 0

    response = ET.Element('response')
    summary = node(response, 'arena_game_summary', attrs)
    game = {'innings': innings, 's_____99z9vvcviz_3': ''}  # 0xf96a6a7c, GUESS blank result detail
    inning_columns = range(1, max(9, innings) + 1)
    game.update({f'inning_{i}': i for i in inning_columns})
    for side in SUMMARY_SIDES:
        team = teams[side]
        totals = record['totals'][side] if record else {}
        game.update({f'{side}_name': team['name'], f'{side}_full_id': team['owner_name'],
                     f'{side}_player_id': record['players'][side] if record else 0,
                     f'{side}_runs': totals.get('runs', 0), f'{side}_hits': totals.get('hits', 0),
                     f'{side}_errors': errors.get(side, 0)})
        for i in inning_columns:
            game[f'{side}_runs_{i}'] = scores.get(side, {}).get(i, '-' if record else 0)
    node(summary, 'game', game)
    for side in SUMMARY_SIDES:
        team = teams[side]
        fields = dict(SUMMARY_TEAM_DEFAULTS, **{k: team[k] for k in ('id', 'name', 'location', 'owner_id', 'owner_name')})
        if team.get('local') is True:
            fields['owner_id'] = ACCOUNT_ID     # the account this run signs in with, not a saved one
        for suffix in ('', '2', '3'):
            for part in ('init', 'change', 'end'):
                fields[f'rating_{part}{suffix}'] = 0  # GUESS: no local rating change.
        node(summary, f'{side}_team', fields)
    return ET.tostring(response, encoding='unicode')


def arena_game_summary(params):
    state = load_state()
    mine = summary_local_team(state)
    # GUESS fallback presentation when the attachment cannot establish sides.
    teams = {'away': mine, 'home': dict(id=0, name='CPU', location='', owner_id=0, owner_name='CPU')}
    query = params_of(params)
    if not isinstance(query, dict) or not query.get('uuid'):
        return summary_response(teams)
    try:
        with open(os.path.join(WORK, 'last-game_data.bin'), 'rb') as f:
            record = decode_summary_record(f.read())
            created_at = int(os.fstat(f.fileno()).st_mtime)  # GUESS: capture time as Unix seconds
        if record['game_type'] != 'ARENA' or record['uuid'] != query['uuid']:
            raise ValueError('no matching ARENA attachment')
        saved = state.get('last_game_summary', {})
        if saved.get('uuid') == record['uuid']:
            mine = saved['local_team']
            created_at = saved['created_at']
        teams = summary_teams(record, mine)
        innings, scores, errors = decode_line_score(record, teams)
    except (OSError, ValueError):
        return summary_response(teams)
    return summary_response(teams, record, innings, scores, errors, created_at)


# ---------------------------------------------------------------- Mini Seasons Classic
# Wire contract and offsets: reports/online/proposals/mini-seasons.md.
MINI_PREFIX = 'arena_mini_season.'
MINI_CLUBS = (3, 7, 11, 15, 19, 23, 27)  # Local roster sources in league-slot order.
MINI_THEMES = (
    ('Cairo', 'Cats', 'CAI'), ('Lichtenstein', 'Whales', 'LIW'), ('Lima', 'Lemurs', 'LIM'),
    ('London', 'Lords', 'LON'), ('New Orleans', 'Pinheads', 'NOP'), ('Seoul', 'Singers', 'SS'),
    ('Tokyo', 'Kaiju', 'TOK'),
)
MINI_OWNERS = (ACCOUNT_ID, *range(21001, 21008))
MINI_TYPES = frozenset(str(value) for value in range(6, 14))
MINI_STATS = (
    'b_h b_hr b_bb b_hbp b_sf b_double b_triple b_ab b_avg b_ops b_rbi b_runs b_sb '
    'b_risp_h b_risp_rbi b_risp_ab b_risp_avg b_fielding_pct b_putout b_iso b_games '
    'p_k p_sv p_er p_ip p_era p_whip p_avg_vs_lhb p_avg_vs_rhb p_k_per_9 p_wins p_losses '
    'p_bb p_games p_blown_sv p_hr p_so p_hit_batter'
).split()  # VERIFIED consumers 0xb67282–0xb68062.
MINI_STAT_REPORT = (
    'id,b_h,b_hr,b_bb,b_hbp,b_sf,b_double,b_triple,b_ab,b_avg,b_ops,b_rbi,b_runs,b_sb,b_risp_h,b_risp_rbi,'
    'b_risp_ab,b_fielding_pct,b_putout,b_iso,b_games,b_risp_avg,p_k,p_sv,p_er,p_ip,p_era,p_whip,p_avg_vs_lhb,'
    'p_avg_vs_rhb,p_k_per_9,p_bb_per_9,p_hr_per_9,p_wins,p_losses,p_bb,p_games,p_blown_sv,p_hr,p_so,'
    'p_hit_batter,b_lhp_ab,b_rhp_ab,b_lhp_h,b_rhp_h,b_assist,b_error,energy,pos,role,used'
)  # Run 96 request #69 has pipe-delimited rows and comma-delimited columns.
MINI_STAT_COUNTS = tuple(
    name for name in MINI_STAT_REPORT.split(',')
    if name not in ('id', 'b_avg', 'b_ops', 'b_fielding_pct', 'b_iso', 'b_risp_avg', 'p_era', 'p_whip',
                    'p_avg_vs_lhb', 'p_avg_vs_rhb', 'p_k_per_9', 'p_bb_per_9', 'p_hr_per_9', 'energy', 'pos', 'role', 'used')
)
MINI_MISSIONS = (
    ('wins', 1, 'First Win', 'Win one game in this Mini Season.', 250, 100),
    ('wins', 10, 'Ten Wins', 'Win ten games in this Mini Season.', 1000, 400),
    ('games', 28, 'Complete Classic', 'Finish all 28 regular-season games.', 1500, 500),
    ('qualified', 1, 'Playoff Bound', 'Finish in the top four.', 1000, 400),
)  # Local award amounts. No cards. Since r19 they serve only runs saved before the content goals.
MINI_AL_CLUBS = frozenset('BAL BOS NYY TB TOR CHW CLE DET KC MIN HOU LAA OAK SEA TEX'.split())
MINI_RULE_TEXT = '28 Regular Season Games | 3 Inning Games'


class MiniSeasonRefusal(ValueError):
    pass


def mini_node(parent, tag, /, **attrs):
    return ET.SubElement(parent, tag, {key: str(value) for key, value in attrs.items()})


def mini_xml(response):
    return ET.tostring(response, encoding='unicode')


def escape_mini_attr(value):
    return str(value).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')


def mini_ack(run, **fields):
    response = ET.Element('response')
    mini_node(response, 'mini_season', run_id=run['id'], **fields)
    return mini_xml(response)


def mini_days():
    ring = list(range(8))
    rounds = []
    for _ in range(7):
        rounds.append([(ring[i], ring[7 - i]) for i in range(4)])
        ring[1:] = ring[-1:] + ring[1:-1]
    return [[pair if (cycle + day) % 2 == 0 else pair[::-1] for pair in fixtures]
            for cycle in range(4) for day, fixtures in enumerate(rounds)]


def mini_catalogue():
    """The content tiles by goal ID (schema 17 and later), or None for the single code-built Classic tile."""
    return active_title_content().mini_seasons


MINI_COVER_ACCENTS = {3: '#24caca', 4: '#ffbd45', 5: '#ab85ff', 7: '#ff375d'}


@lru_cache(maxsize=8)
def mini_caption_art(folders, requests):
    registry = {'entries': [], 'files': {}, 'names': {}}
    sources = (Path(folder, 'CROSS', 'LIVE', 'MINISEASONS_CLASSIC.WEBP') for folder in folders)
    source = next((path for path in sources if path.is_file()), None)
    if source:
        for goal, title, accent in requests:
            data = showdown_covers_module().render_mini(source, title, accent)
            key = f'MINI_CAPTION_{goal}'
            if data and register_picture(registry, key, 521300 + goal, f'mini-caption-{goal}', data):
                registry['names'][goal] = key
    return registry


def active_mini_caption_art():
    folders = tuple(str(folder) for folder in (LAYOUT.update, LAYOUT.base) if folder)
    requests = tuple((goal, tile['name'], MINI_COVER_ACCENTS[goal])
                     for goal, tile in (mini_catalogue() or {}).items()
                     if goal in MINI_COVER_ACCENTS and not tile['classic'] and tile['texture'] == 'MINISEASONS_CLASSIC')
    return mini_caption_art(folders, requests)


def mini_goal_id(run):
    # Runs saved before r19 are Classic runs without a goal ID.
    return run.get('goal_id', 1) if isinstance(run, dict) else 1


def mini_season_def(run):
    """The content season of a run started under r19 or later. A run saved earlier keeps the code goals."""
    catalogue = mini_catalogue()
    if not isinstance(run, dict) or not run.get('content_goals') or not catalogue:
        return None
    return catalogue.get(mini_goal_id(run))


def mini_next_id(state):
    runs = (state.get('mini_season'), *state.get('mini_season_parked', {}).values(),
            *state.get('mini_season_archive', {}).values())
    return 1 + max((run['id'] for run in runs if isinstance(run, dict) and type(run.get('id')) is int), default=0)


def mini_select(state, goal_id):
    """Make the goal's run the active one. Every other season stays parked with its progress."""
    active = state.get('mini_season')
    if active is not None and mini_goal_id(active) == goal_id:
        return False
    parked = state.setdefault('mini_season_parked', {})
    run = parked.pop(str(goal_id), None)
    if active is None and run is None:
        return False
    if active is not None:
        parked[str(mini_goal_id(active))] = active
    if run is None:
        state.pop('mini_season', None)
    else:
        state['mini_season'] = run
    return True


def mini_card_allowed(card, rule):
    if not rule:
        return True
    if 'series' in rule and card.get('series') not in rule['series']:
        return False
    return card.get('is_hitter') or 'pitcher_rarity' not in rule or card.get('rarity') in rule['pitcher_rarity']


def mini_generate_squad(state, season):
    """Copy the Diamond Dynasty squad, or build the best squad that meets the season's enforced roster rule."""
    from copy import deepcopy
    rule = season and season['squad_filter']
    if not rule:
        return deepcopy(state.get('squad') or default_squad(cards(state), mini=True))
    owned = [card for card in cards(state) if mini_card_allowed(card, rule)]
    have = {card['uuid'] for card in owned}
    # Cards the collection lacks fill the remaining places, best overall first.
    fill = sorted((card for card in all_cards() if card['uuid'] not in have and mini_card_allowed(card, rule)),
                  key=lambda card: -card['ovr'])
    return default_squad(owned + fill, mini=True)


def mini_cpu_squad(index, rule):
    live = [card for card in all_cards() if card.get('series') == 'Live' and mini_card_allowed(card, rule)]
    own = [card for card in live if card['team_id'] == index]
    return pick_squad(own + [card for card in live if card['team_id'] != index and card['ovr'] < 75])


def mini_new_run(state, goal_id, run_id, *, squad=None, clubs=MINI_CLUBS):
    season = (mini_catalogue() or {}).get(goal_id)
    run = {'version': 1, 'id': run_id, 'clubs': list(clubs), 'days': mini_days(),
           'squad': mini_generate_squad(state, season) if squad is None else squad,
           'results': [], 'uploads': {}, 'pending': None, 'seconds': 0}
    if season is not None:
        run.update(goal_id=goal_id, content_goals=1)
    if squad is None and state.get('unlocked_squad') and not (season and season['squad_filter']):
        from copy import deepcopy
        run['unlocked_squad'] = deepcopy(state['unlocked_squad'])
    return run


def mini_run(state, query, *, allow_create=False, goal_id=None):
    run = state.get('mini_season')
    # INFERRED: the client can continue sending 0 for logic+0xf54. Scope that alias to this local run.
    ids = [int(query[key]) for key in ('run_id', 'mini_run_id') if key in query]
    if run is None and allow_create and not any(ids):
        run = mini_new_run(state, goal_id or 1, mini_next_id(state))
        state['mini_season'] = run
        return run, True
    if run is None:
        raise MiniSeasonRefusal('Start Mini Seasons Classic before requesting a run.')
    if not isinstance(run, dict) or run.get('version') != 1:
        raise MiniSeasonRefusal('This local Mini Seasons save uses an unsupported format.')
    if any(run_id not in (0, run['id']) for run_id in ids):
        raise MiniSeasonRefusal('Unknown Mini Seasons run.')
    return run, False


def mini_roster(run, slot):
    rule = (mini_season_def(run) or {}).get('squad_filter')
    if slot == 0:
        squad = current_squad(active_saved_squad(run))
    else:  # Opposing squads follow an enforced theme too.
        squad = mini_cpu_squad(run['clubs'][slot - 1], rule) if rule else cpu_squad(run['clubs'][slot - 1])
    lineup, dh, bench, starters, relief = squad
    batters, pitchers = lineup + dh + bench, starters + relief
    if (tuple(map(len, squad)) != (8, 1, 4, 5, 8)
            or len({card['roster_player_id'] for card in batters + pitchers}) != 26
            or not all(card.get('is_hitter') for card in batters)
            or any(card.get('is_hitter') for card in pitchers)):
        raise MiniSeasonRefusal('Mini Seasons requires a complete 26-player squad for each side.')
    return squad


def mini_team(state, run, slot):
    if slot == 0:
        team = dict(_cpu_team(0, 'DD', '', 'Squad'), **state.get('arena_team', {}))
        team.update(id=DD_TEAM_ID, mini_cpu=0)
        return team
    city, name, short = MINI_THEMES[slot - 1]
    return dict(cpu_team(run['clubs'][slot - 1]), name=name, location=city, abbreviation=short, mini_cpu=1)


def mini_fixture(run):
    day = len(run['results'])
    if day >= len(run['days']):
        raise MiniSeasonRefusal('This regular season is complete. Local playoffs are unavailable.')
    return day, dict(zip(SUMMARY_SIDES, run['days'][day][0]))


def mini_standings(run, through=None):
    records = [[0, 0] for _ in MINI_OWNERS]
    versus = [[[0, 0] for _ in MINI_OWNERS] for _ in MINI_OWNERS]
    streaks = [0] * 8
    if run:
        peers = run.get('cpu_results', [])
        for day, result in enumerate(run['results'][:through]):
            home_wins = [result['home_won']]
            if day < len(peers):
                home_wins.extend(home > away for home, away in peers[day])
            for (home, away), home_won in zip(run['days'][day], home_wins):
                winner, loser = (home, away) if home_won else (away, home)
                records[winner][0] += 1
                records[loser][1] += 1
                versus[winner][loser][0] += 1
                versus[loser][winner][1] += 1
                streaks[winner] = max(0, streaks[winner]) + 1
                streaks[loser] = min(0, streaks[loser]) - 1
    pct = [wins / max(1, wins + losses) for wins, losses in records]
    order = sorted(range(8), key=lambda slot: (-pct[slot], -records[slot][0], records[slot][1], slot))
    return records, versus, streaks, pct, order


def mini_batting_pxp(count):
    # Batting PXP at the server's rates, from the season box score (PA = AB + BB + HBP + SF).
    events = {'plate_appearances': count['b_ab'] + count['b_bb'] + count['b_hbp'] + count['b_sf'],
              'singles': max(0, count['b_h'] - count['b_double'] - count['b_triple'] - count['b_hr']),
              'doubles': count['b_double'], 'triples': count['b_triple'], 'home_runs': count['b_hr'],
              'runs': count['b_runs'], 'rbi': count['b_rbi'], 'stolen_bases': count['b_sb'], 'walks': count['b_bb']}
    return sum(events[field] * rate for field, rate, *_ in PXP_BATTING_RATES)


MINI_GOAL_STATS = {
    'hits': lambda c: c['b_h'], 'home_runs': lambda c: c['b_hr'], 'rbi': lambda c: c['b_rbi'],
    'runs': lambda c: c['b_runs'], 'stolen_bases': lambda c: c['b_sb'], 'strikeouts': lambda c: c['p_k'],
    'saves': lambda c: c['p_sv'], 'innings': lambda c: c['p_ip'],  # outs; whole innings are counted
    'on_base': lambda c: c['b_h'] + c['b_bb'] + c['b_hbp'],
    'extra_base_hits': lambda c: c['b_double'] + c['b_triple'] + c['b_hr'],
    'total_bases': lambda c: c['b_h'] + c['b_double'] + 2 * c['b_triple'] + 3 * c['b_hr'],
    'pxp': mini_batting_pxp,
}


def mini_bosses():
    """The Team Affinity Season 1 bosses (the r18 stand-in cards) by role."""
    roles = {'hitter': set(), 'pitcher': set()}
    for division in (active_title_content().affinity or {}).get('divisions', {}).values():
        for boss in division['bosses']:
            roles[boss['role']].add(boss['item_id'])
    roles['any'] = roles['hitter'] | roles['pitcher']
    return roles


def mini_goal_card(goal_filter, card, bosses):
    if not goal_filter:
        return True
    position = card.get('display_position')
    return not (('series' in goal_filter and card.get('series') != goal_filter['series'])
                or (goal_filter.get('role') == 'starter' and position != 'SP')
                or (goal_filter.get('role') == 'reliever' and position not in ('RP', 'CP'))
                or ('league' in goal_filter
                    and (card.get('team_short_name') in MINI_AL_CLUBS) != (goal_filter['league'] == 'AL'))
                or ('rarity' in goal_filter and card.get('rarity') not in goal_filter['rarity'])
                or ('bosses' in goal_filter and card['item_id'] not in bosses[goal_filter['bosses']]))


def mini_result_meets(result, floor):
    """Whether a finished game counts for a difficulty floor. Since r20 a result stores the
    difficulty read from its upload (None for dynamic or unknown); older results count as before."""
    if floor is None or 'difficulty' not in result:
        return True
    return result['difficulty'] is not None and result['difficulty'] >= floor


def mini_level_counts(run, item, counts, floor):
    """One card's season counts from games at the floor difficulty or higher. Box scores
    recorded before r20 have no difficulty bucket and count as before."""
    known, eligible = Counter(), Counter()
    for level, players in run.get('level_totals', {}).items():
        row = players.get(item)
        if row:
            known.update(row)
            if level != 'none' and int(level) >= floor:
                eligible.update(row)
    return (Counter(counts) - known) + eligible


def mini_goal_value(run, goal, catalogue, bosses):
    """A goal's count in this season. Stat goals use the season box score of the player's team."""
    metric = goal['metric']
    post = run.get('postseason') or {}
    floor = AFFINITY_DIFFICULTIES.index(goal['min_difficulty']) if 'min_difficulty' in goal else None
    if metric == 'wins':
        return sum(bool(result.get('user_won')) and mini_result_meets(result, floor)
                   for result in run.get('results', ()))
    if metric == 'playoffs':
        return int(0 in post.get('seeds', ()))
    if metric == 'semifinal':
        return int(any(series['name'].startswith('semifinal') and series['winner'] == 0
                       for series in post.get('series', ())))
    if metric == 'champion':
        return int(post.get('champion') == 0)
    total = 0
    for item, counts in run.get('player_totals', {}).get('0', {}).items():
        card = catalogue.get(int(item))
        if card is not None and mini_goal_card(goal.get('filter'), card, bosses):
            if floor is not None:
                counts = mini_level_counts(run, item, counts, floor)
            total += MINI_GOAL_STATS[metric](Counter(counts))
    return total // 3 if metric == 'innings' else total


def mini_goal_values(run, season):
    catalogue = {card['item_id']: card for card in all_cards()} if run.get('player_totals') else {}
    bosses = mini_bosses()
    return [(goal, mini_goal_value(run, goal, catalogue, bosses)) for goal in season['goals']]


def mini_goals(run, wins, state=None, season=None):
    run = run or {}
    if season is None:  # Code goals: Classic before r19, and runs saved before r19.
        values = {'wins': wins, 'games': len(run.get('results', ())),
                  'qualified': int(0 in run.get('postseason', {}).get('seeds', ()))}
        return [dict(id=index, name=name, description=description, current_progress=min(target, values[metric]),
                     max_progress=target, is_complete=int(values[metric] >= target), xp_amount=xp,
                     stubs_amount=stubs)
                for index, (metric, target, name, description, xp, stubs) in enumerate(MINI_MISSIONS, 1)]
    once = set((state or {}).get('mini_season_once', ()))
    rows = []
    for goal, value in mini_goal_values(run, season):
        target, reward = goal['target'], goal['reward']
        stubs = reward.get('stubs', 0)
        if 'card' in reward and mini_goal_item_fields(reward) is MINI_GOAL_NO_ITEM:
            stubs += reward['fallback']  # A missing player card pays Stubs; show them on the row.
        if goal['repeat'] == 'each':  # Pays again at every multiple; progress counts toward the next one.
            current, complete = value % target, False
        else:
            complete = value >= target or (goal['repeat'] == 'once' and f'{season["id"]}:{goal["id"]}' in once)
            current = target if complete else value
        rows.append(dict(id=goal['id'], name=goal['name'], description=goal['description'],
                         current_progress=current, max_progress=target, is_complete=int(complete),
                         xp_amount=reward.get('xp', 0), stubs_amount=stubs))
    return rows


def mini_goal_item(reward):
    if 'pack' in reward:
        name, quantity = SHOP_PACKS[reward['pack']].name, reward['quantity']
        return name if quantity == 1 else f'{quantity} {name}s'
    if 'card' in reward:
        card = next((card for card in all_cards() if card['uuid'] == reward['uuid']), None)
        return card['name'] if card else f'{reward["fallback"]:,} Stubs'
    return f'{reward["stand_in"]} (Stubs)'


MINI_GOAL_NO_ITEM = dict(id=0, type_id=0, name='', short_description='', texture_name='')


def mini_goal_item_fields(reward):
    """The goal row's item child. dd_MiniSeasons_Goal switches on item type_id: 0 shows the card the
    screen builds from item id (REWARD_CARD), the other cases show the picture named by texture_name
    (the picker binds it directly, the hub copies it to REWARD_TEX). The picker labels the item with
    name and the hub with short_description. Stand-ins have no item and keep the code-goal shape, so
    the row shows only its XP and Stubs, as the code goals did."""
    if 'pack' in reward:
        fields = program_pack_fields(reward['pack'])
        label = mini_goal_item(reward)
        return dict(id=fields['id'], type_id=fields['type_id'], name=label, short_description=label,
                    texture_name=fields['texture_name'])
    if 'card' in reward:
        card = next((card for card in all_cards() if card['uuid'] == reward['uuid']), None)
        if card is not None:
            return dict(id=card['item_id'], type_id=0, name=card['name'], short_description=card['name'],
                        texture_name='')
    return MINI_GOAL_NO_ITEM


def mini_grant(state, reward, times):
    profile = state.setdefault('profile', {})
    if reward.get('xp'):
        queue_profile_xp(profile, reward['xp'] * times)
    stubs = reward.get('stubs', 0) * times
    if 'pack' in reward:
        for _ in range(reward['quantity'] * times):
            grant_owned_pack(state.setdefault('pack_shop', {}), reward['pack'])
    elif 'card' in reward:
        card = next((card for card in all_cards() if card['uuid'] == reward['uuid']), None)
        if card is None:
            stubs += reward['fallback'] * times
        else:
            grant_card_copies(state, card, times)
    profile['stubs'] = profile.get('stubs', 0) + stubs


def mini_pay_goals(state, run, season):
    """Pay each reached goal: once per season, once per account, or at every multiple of an 'each' goal."""
    once = state.setdefault('mini_season_once', [])
    claims = run.setdefault('mission_claims', [])
    cycles = run.setdefault('mission_cycles', {})
    changed = False
    for goal, value in mini_goal_values(run, season):
        times = 0
        if goal['repeat'] == 'each':
            earned = value // goal['target']
            times = earned - cycles.get(str(goal['id']), 0)
            if times > 0:
                cycles[str(goal['id'])] = earned
        elif value >= goal['target'] and goal['id'] not in claims:
            claims.append(goal['id'])
            changed = True
            key = f'{season["id"]}:{goal["id"]}'
            if goal['repeat'] == 'once':
                if key in once:
                    continue
                once.append(key)
            times = 1
        if times > 0:
            mini_grant(state, goal['reward'], times)
            changed = True
    return changed


def mini_missions(parent, run, wins, state=None, season=None):
    goals = mini_goals(run, wins, state, season)
    missions = mini_node(parent, 'missions', num_complete=sum(goal['is_complete'] for goal in goals),
                         total_xp=sum(goal['xp_amount'] for goal in goals),
                         total_items=season['reward_packs'] if season else 0,  # tile "AND <P> REWARD PACKS"
                         earned_xp=sum(goal['xp_amount'] for goal in goals if goal['is_complete']),  # 0x3114c8
                         ms__aadabexac__p=len(goals))  # script hash 0x8d281c2f
    for goal in goals:
        item = mini_goal_item_fields(season['goals'][goal['id'] - 1]['reward']) if season else MINI_GOAL_NO_ITEM
        # ms__aaaaasafi_78 is has_reward (script hash 0x843e6860): 0 hid every goal's reward on the card.
        has_reward = int(bool(goal.get('xp_amount') or goal.get('stubs_amount') or int(item.get('id', 0) or 0)))
        mission = mini_node(missions, 'mission', ms__aaaaasafi_78=has_reward, **goal)
        mini_node(mission, 'item', **item)


def mini_challenge_row(response, state, run, goal_id, tile, cover=None):
    records, _, _, _, order = mini_standings(run)
    wins, losses = records[0]
    if tile is None:
        name, description, texture, classic = 'Classic', 'Play a season with your Diamond Dynasty squad.', \
            'MINISEASONS_CLASSIC', True
    else:
        name, texture, classic = tile['name'], cover or tile['texture'], tile['classic']
        description = ' | '.join(filter(None, (MINI_RULE_TEXT, tile['roster_rule'])))
    if run and run.get('postseason'):
        champion = mini_team(state, run, run['postseason']['champion'])['name']
        description = f'Season complete. Finished #{order.index(0) + 1}. Champion: {champion}.'
    # Native 0xcf2a58 loops challenge.vcount; selection 0xcf260d bounds challenge[i] by the row count and
    # 0xcf263d sends that row's mission_id as enter's goal_id. The client composes "<name> never expires!".
    row = mini_node(response, 'challenge', mission_id=goal_id, run_id=run['id'] if run else 0,
                    start=int(run is not None), classic=int(classic), cur_game=wins + losses, wins=wins, losses=losses,
                    rank=order.index(0) + 1, seconds_played=run['seconds'] if run else 0,
                    name=name, description=description, texture=texture, time_left='', time_colour=0)
    season = mini_season_def(run) if run is not None else tile
    mini_missions(row, run, wins, state, season)


def mini_challenges(state):
    active = state.get('mini_season')
    if active is not None:
        active, _ = mini_run(state, {})
    response = ET.Element('response')
    catalogue = mini_catalogue()
    if not catalogue:
        mini_challenge_row(response, state, active, 1, None)
        return mini_xml(response)
    parked = state.get('mini_season_parked', {})
    covers = active_mini_caption_art()['names']
    for goal_id, tile in catalogue.items():
        run = active if active is not None and mini_goal_id(active) == goal_id else parked.get(str(goal_id))
        mini_challenge_row(response, state, run, goal_id, tile, covers.get(goal_id))
    return mini_xml(response)


def mini_overall(squad):
    everyone = [card for group in squad for card in group]
    return sum(card['ovr'] for card in everyone) // max(1, len(everyone))


def mini_sim_game(run, home, away, key):
    rng = random.Random(f"{run['id']}:{key}:{home}:{away}")
    difference = run['strengths'][home] - run['strengths'][away]
    home_rate = max(.08, min(.65, .29 + difference * .006))
    away_rate = max(.08, min(.65, .27 - difference * .006))
    hs = sum(rng.random() < home_rate for _ in range(10))
    aws = sum(rng.random() < away_rate for _ in range(10))
    if hs == aws:
        home_won = rng.random() < max(.1, min(.9, .52 + difference * .015))
        hs += int(home_won)
        aws += int(not home_won)
    return [hs, aws]


def mini_sim_series(run, seed_a, seed_b, name):
    # Local best-of-five fallback. The interactive state-3/4 series contract is unverified.
    wins = dict.fromkeys((seed_a, seed_b), 0)
    games = []
    for game in range(5):
        home, away = (seed_a, seed_b) if game in (0, 1, 4) else (seed_b, seed_a)
        hs, aws = mini_sim_game(run, home, away, f'{name}:{game}')
        winner = home if hs > aws else away
        wins[winner] += 1
        games.append({'home': home, 'away': away, 'home_runs': hs, 'away_runs': aws})
        if wins[winner] == 3:
            return {'name': name, 'teams': [seed_a, seed_b], 'games': games, 'winner': winner}


def mini_advance_league(state, run, rosters=None):
    """Backfill saved stage-2 runs and commit peer results and goal grants with each player result."""
    changed = False
    if 'strengths' not in run:
        if rosters is None:
            rosters = [mini_roster(run, slot) for slot in range(8)]
        run['strengths'] = [mini_overall(squad) for squad in rosters]
        changed = True
    peers = run.setdefault('cpu_results', [])
    for day in range(len(peers), len(run['results'])):
        peers.append([mini_sim_game(run, home, away, f'regular:{day}:{slot}')
                      for slot, (home, away) in enumerate(run['days'][day][1:], 1)])
        changed = True
    records, _, _, _, order = mini_standings(run)
    if len(run['results']) == len(run['days']) and 'postseason' not in run:
        first = mini_sim_series(run, order[0], order[3], 'semifinal-1')
        second = mini_sim_series(run, order[1], order[2], 'semifinal-2')
        final = mini_sim_series(run, first['winner'], second['winner'], 'final')
        run['postseason'] = {'seeds': order[:4], 'series': [first, second, final], 'champion': final['winner']}
        changed = True
    season = mini_season_def(run)
    if season is not None:
        return mini_pay_goals(state, run, season) or changed
    claims = run.setdefault('mission_claims', [])
    for goal in mini_goals(run, records[0][0]):
        if goal['is_complete'] and goal['id'] not in claims:
            profile = state.setdefault('profile', {})
            old_xp = profile.get('xp', 0)
            profile['xp'] = min(0xffffffff, old_xp + goal['xp_amount'])
            profile['pending_xp'] = profile.get('pending_xp', 0) + profile['xp'] - old_xp
            profile['stubs'] = profile.get('stubs', 0) + goal['stubs_amount']
            claims.append(goal['id'])
            changed = True
    return changed


def mini_restart(state, old):
    """Archive a finished season and start the next one of the same tile. Its goals reset; the squad carries over.
    A Classic run saved before r19 continues into a season with the content goals."""
    from copy import deepcopy
    state.setdefault('mini_season_archive', {})[str(old['id'])] = old
    run = mini_new_run(state, mini_goal_id(old), mini_next_id(state), squad=deepcopy(old['squad']), clubs=old['clubs'])
    if 'unlocked_squad' in old:
        run['unlocked_squad'] = deepcopy(old['unlocked_squad'])
    state['mini_season'] = run
    return run


def mini_preview(parent, team, squad):
    lineup, dh, _, starters, relief = squad
    batters = sorted(lineup + dh, key=lambda card: card.get('lineup_ord', 0))
    stats = squad_ratings(batters, starters + relief)
    row = mini_node(parent, 'squad', name=team['name'], overall=mini_overall(squad), pitching=stats['pit'],
                    contact=stats['con'], power=stats['pwr'], speed=stats['spd'], defense=stats['def_'],
                    ms__aaaaadxaxz_7=0)  # script hash 0x950c1968
    for name, cards_in_group in (('lineup', batters), ('rotation', starters)):
        group = mini_node(row, name)
        for card in cards_in_group:
            group.append(ET.fromstring('<item %s/>' % card_attrs(
                card, bat_hand=HAND.get(card.get('bat_hand'), 0), type_id=0)))


def mini_empty_stats(parent):
    return mini_node(parent, 'stats', avg_show=0, era_show=0, ops_show=0, hr_show=0, k_show=0,
                     sv_show=0, mvp_show=0, ms__aaataap9mo3_=0)  # script hash 0x801c7d4d


def mini_stat_fields(counts):
    count = Counter(counts)
    result = {key: count[key] for key in MINI_STATS}
    hits, ab, bb, hbp, sf = (count[key] for key in ('b_h', 'b_ab', 'b_bb', 'b_hbp', 'b_sf'))
    extra = count['b_double'] + 2 * count['b_triple'] + 3 * count['b_hr']
    chances = count['b_putout'] + count['b_assist']
    result.update(
        b_avg=hits / max(1, ab), b_iso=extra / max(1, ab),
        b_ops=(hits + bb + hbp) / max(1, ab + bb + hbp + sf) + (hits + extra) / max(1, ab),
        b_risp_avg=count['b_risp_h'] / max(1, count['b_risp_ab']),
        b_fielding_pct=chances / max(1, chances + count['b_error']),
        # Run 96 reports 9 outs for a complete three-inning pitcher.
        p_era=27 * count['p_er'] / max(1, count['p_ip']),
        p_k_per_9=27 * count['p_k'] / max(1, count['p_ip']),
    )
    return result


def mini_leaders(parent, run):
    stats = mini_empty_stats(parent)
    totals = run.get('player_totals', {})
    if not totals:
        return
    catalogue = {card['item_id']: card for card in all_cards()}
    players = [(int(slot), catalogue[int(item)], counts, mini_stat_fields(counts))
               for slot, rows in totals.items() for item, counts in rows.items() if int(item) in catalogue]
    categories = (
        ('avg', 'b_avg', 'b_ab', False), ('era', 'p_era', 'p_ip', True), ('ops', 'b_ops', 'b_ab', False),
        ('hr', 'b_hr', 'b_hr', False), ('k', 'p_k', 'p_k', False), ('sv', 'p_sv', 'p_sv', False),
    )
    for name, metric, qualifier, ascending in categories:
        qualified = [player for player in players if player[2].get(qualifier, 0) > 0]
        qualified.sort(key=lambda p: (p[3][metric] if ascending else -p[3][metric], p[0], p[1]['item_id']))
        leaders = qualified[:5]
        stats.set(f'{name}_show', str(len(leaders)))
        for slot, card, _, fields in leaders:
            value = fields[metric]
            attrs = card_attrs(card, team_idx=slot, type_id=0, value=f'{value:.3f}' if isinstance(value, float) else value)
            stats.append(ET.fromstring(f'<{name}_leader {attrs}/>'))


def mini_enter(state, query):
    goal_id = int(query.get('goal_id', 0))
    catalogue = mini_catalogue()
    switched = False
    if not catalogue:
        if goal_id not in (0, 1):
            raise MiniSeasonRefusal('Only Mini Seasons Classic is available.')
    elif goal_id:
        if goal_id not in catalogue:
            raise MiniSeasonRefusal('Unknown Mini Season.')
        # The picker sends the chosen tile's mission_id. Goal 0 keeps the active season.
        switched = mini_select(state, goal_id)
    run, created = mini_run(state, query, allow_create=True, goal_id=goal_id)
    start_new = int(query.get('start_new', 0))
    if start_new not in (0, 1, 2):
        raise MiniSeasonRefusal('Invalid Mini Seasons start selection.')
    # 0x9e09eb writes start_new=2 on Yes from the native season-complete dialog.
    complete = len(run['results']) == len(run['days'])
    if complete and start_new:
        mini_advance_league(state, run)
        run = mini_restart(state, run)
        created, complete = True, False
    day = len(run['results'])
    rosters = [mini_roster(run, slot) for slot in range(8)]
    advanced = mini_advance_league(state, run, rosters)
    teams = [mini_team(state, run, slot) for slot in range(8)]
    records, versus, streaks, pct, order = mini_standings(run)
    response = ET.Element('response')
    # 0x9cd8c0 remaps state 5 to 7, the completion branch in dd_MiniSeasonMain.
    mini = mini_node(response, 'mini_season', run_id=run['id'], state=5 if complete else 0,
                     is_new=int(created), cur_game=day,
                     name=(catalogue or {}).get(mini_goal_id(run), {}).get('name', 'Classic'),
                     time_played=run['seconds'], cpu_sim_day=-1, cpu_sim_game=-1,
                     pitcher_energy='', results=','.join(str(int(row['user_won'])) for row in run['results']))
    next_slots = {side: other for home, away in ([] if complete else run['days'][day])
                  for side, other in ((home, away), (away, home))}
    leader_wins, leader_losses = records[order[0]]
    for slot in order:
        wins, losses = records[slot]
        streak = streaks[slot]
        row = mini_node(mini, 'team', index=slot, name=teams[slot]['name'], abbrev=teams[slot]['abbreviation'],
                        overall=mini_overall(rosters[slot]), wins=wins, losses=losses, win_percent=f'{pct[slot]:.3f}',
                        games_back=f'{((leader_wins - wins) + (losses - leader_losses)) / 2:g}',
                        streak=(f'W{streak}' if streak > 0 else f'L{-streak}') if streak else '-',
                        next_opp='-' if complete else teams[next_slots[slot]]['abbreviation'], known=1,
                        eliminated=int(complete and slot not in run['postseason']['seeds']),
                        ms_rxm8cf=MINI_OWNERS[slot], ms_aerqklm=0)  # native account and park hashes
        for other, (head_wins, head_losses) in enumerate(versus[slot], 1):
            row.set(f'team{other}Record', f'{head_wins}-{head_losses}')
    schedule = mini_node(mini, 'schedule')
    for fixtures in run['days']:
        schedule_day = mini_node(schedule, 'day')
        for home, away in fixtures:
            mini_node(schedule_day, 'game', home_team=home, away_team=away)
    mini_leaders(mini, run)
    mini_missions(response, run, records[0][0], state, mini_season_def(run))
    previews = mini_node(response, 'squads')
    for team, squad in zip(teams, rosters):
        mini_preview(previews, team, squad)
    reply = mini_xml(response)
    if created or advanced or switched:
        save_state(state)
    return reply


def mini_team_slot(query):
    if 'mini_cpu_idx' in query:
        index = int(query['mini_cpu_idx'])
        if not 1 <= index <= 7:
            raise MiniSeasonRefusal('Unknown Mini Seasons opponent.')
        return index
    if 'player_id' in query:
        owner = int(query['player_id'])
        if owner not in MINI_OWNERS:
            raise MiniSeasonRefusal('Unknown Mini Seasons team owner.')
        return MINI_OWNERS.index(owner)
    slot = int(query.get('squad_type', 6)) - 6
    if not 0 <= slot <= 7:
        raise MiniSeasonRefusal('Unknown Mini Seasons squad type.')
    return slot


def mini_team_reply(state, run, slot):
    records, _, _, _, _ = mini_standings(run)
    team = mini_team(state, run, slot)
    team['mini_wins'], team['mini_losses'] = records[slot]
    return team_reply(mini_roster(run, slot), team, parallels=owned_parallel_levels(state) if slot == 0 else None,
                      mini=True)


def mini_side_slots(query, type_suffix, id_suffix=None):
    slots = {}
    for side in SUMMARY_SIDES:
        side_type = query.get(f'{side}_{type_suffix}')
        if side_type is None:
            raise MiniSeasonRefusal('The Mini Seasons request must name both squads.')
        slot = mini_team_slot({'squad_type': side_type})
        if id_suffix is not None and int(query.get(f'{side}_{id_suffix}', -1)) != MINI_OWNERS[slot]:
            raise MiniSeasonRefusal('Mini Seasons sides do not match the requested squads.')
        slots[side] = slot
    if slots['home'] == slots['away']:
        raise MiniSeasonRefusal('Choose two distinct Mini Seasons squads.')
    return slots


def mini_cpu_teams(state, run, query):
    # 0x9d00b0 reads repeated arena_team and a nested arena_players per side.
    slots = mini_side_slots(query, 'squad_type', 'team')
    response = ET.Element('response')
    for side, label in enumerate(SUMMARY_SIDES):
        team = ET.fromstring(mini_team_reply(state, run, slots[label]))
        row = team.find('arena_team')
        row.set('home_away', str(side))  # INFERRED convention from builder order at 0x9d0235.
        row.append(team.find('arena_players'))
        response.append(row)
    return mini_xml(response)


def mini_stats_reply(run, query):
    slots = mini_side_slots(query, 'squad')
    response = ET.Element('response')
    for side in SUMMARY_SIDES:
        group = mini_node(response, f'{side}_stats')
        for cards_in_group in mini_roster(run, slots[side]):
            for card in cards_in_group:
                card_id = card['item_id']
                totals = run.get('player_totals', {}).get(str(slots[side]), {})
                # Report #69 uses catalogue item IDs. The receiver compares player ID at +0xb4.
                mini_node(group, 'player', id=card_id, energy=255,
                          **mini_stat_fields(totals.get(str(card_id), {})))
    return mini_xml(response)


def mini_awards(run):
    response = ET.Element('response')
    awards = mini_node(response, 'awards')
    mini_leaders(awards, run)
    for group in ('mvp', 'cy', 'hank', 'roty', 'wacky', 'allstar'):
        mini_node(awards, group)
    return mini_xml(response)


def mini_start_game(state, run):
    day, slots = mini_fixture(run)
    unlocked = unlock_all_cards_enabled()
    if run['pending'] is None or run['pending'].get('unlock_all_cards', False) != unlocked:
        teams, card_ids = {}, {}
        for side, slot in slots.items():
            card_ids[side] = [card['item_id'] for group in mini_roster(run, slot) for card in group]
            if slot:
                teams[side] = dict(mini_team(state, run, slot), owner_id=MINI_OWNERS[slot], owner_name='CPU')
            else:
                teams[side] = summary_local_team(state)
        run['pending'] = {'day': day, 'teams': teams, 'card_ids': card_ids, 'started_at': int(time.time())}
        if unlocked:
            run['pending']['unlock_all_cards'] = True
        save_state(state)
    return mini_ack(run, cur_game=day)


def mini_loading(state, run, query):
    # VERIFIED 0xb604be: both wire side IDs can be the local account. The fixture owns side placement.
    _, slots = mini_fixture(run)
    wire = tuple(int(query.get(f'{side}_team_id', -1)) for side in SUMMARY_SIDES)
    owners = tuple(MINI_OWNERS[slots[side]] for side in SUMMARY_SIDES)
    teams = tuple(mini_team(state, run, slots[side])['id'] for side in SUMMARY_SIDES)
    if wire not in ((ACCOUNT_ID, ACCOUNT_ID), owners, teams):
        raise MiniSeasonRefusal('The loading request does not match the scheduled Mini Seasons sides.')
    levels = owned_parallel_levels(state)
    return loading_cards(*(mini_roster(run, slots[side]) for side in SUMMARY_SIDES),
                         parallels=tuple(levels if slots[side] == 0 else None for side in SUMMARY_SIDES))


def mini_game_mode(data):
    if data is not None:
        reader = Reader(data)
        if data[:1] == b'\x16':     # Show 24 writes version 11 first (decode_summary_record)
            reader.u8()
        if reader.string(check_length=True) == 'ARENA':
            reader.string(check_length=True)  # outcome
            reader.string(check_length=True)  # UUID
            reader.u32()
            return reader.u32()
    return None


def mini_saved_upload(state, key, digest=None):
    runs = (state.get('mini_season'), *state.get('mini_season_parked', {}).values(),
            *reversed(tuple(state.get('mini_season_archive', {}).values())))
    for run in runs:
        if not isinstance(run, dict):
            continue
        uploads = run.get('uploads', {})
        saved = uploads.get(key) if digest is None else next(
            (game for game in uploads.values() if game.get('digest') == digest), None)
        if saved is not None:
            return run, saved
    return None, None


def mini_finish(state, run, data):
    record = decode_summary_record(data, include_stats=True)
    key = record['uuid']
    if not key or len(key) > 128:
        raise MiniSeasonRefusal('The Mini Seasons upload needs a valid game ID.')
    digest = hashlib.sha256(data).hexdigest()
    # The game reuses ONE id for every game (the same uuid in runs 91, 92 and 96), so the id alone cannot tell a
    # repeated upload from the next game: the report's own bytes do. A report already recorded is acknowledged
    # again; a different report under the same id is the next game, and the earlier one is kept under id#n.
    prior_run, prior = mini_saved_upload(state, key, digest)
    if prior is not None:
        return mini_ack(prior_run, cur_game=prior['cur_game'])
    if key in run['uploads']:
        run['uploads']['%s#%d' % (key, len(run['uploads']))] = run['uploads'].pop(key)
    pending = run['pending']
    day, slots = mini_fixture(run)
    if pending is None or pending['day'] != day:
        raise MiniSeasonRefusal('No matching Mini Seasons game has been started.')
    teams = pending['teams']
    # Slot 0 is the player's own club; a pending game saved under an earlier account id still matches.
    local = next((side for side in SUMMARY_SIDES if not slots[side]), None)
    if local is None:
        raise MiniSeasonRefusal('No matching Mini Seasons game has been started.')
    if (record['scheduled'] != 3
            or record['ids'] != {side: team['id'] for side, team in teams.items()}
            or [side for side in SUMMARY_SIDES if record['players'][side] == ACCOUNT_ID] != [local]):
        raise MiniSeasonRefusal('The upload does not match the scheduled three-inning Mini Seasons game.')
    home, away = (record['totals'][side]['runs'] for side in SUMMARY_SIDES)
    finished = record['outcome'] == 'FINISHED'
    if finished and home == away:
        raise MiniSeasonRefusal('A finished Mini Seasons game needs a winner.')
    if record['outcome'] not in ('FINISHED', 'QUIT', 'QUIT_ON'):
        raise MiniSeasonRefusal('Unsupported Mini Seasons game outcome.')
    try:
        innings, scores, errors = decode_line_score(record, teams)
    except ValueError:
        # INFERRED: the validated aggregate survives even when the optional inning log is incomplete.
        innings, scores, errors = (record['scheduled'] if finished else 0), {}, {}
    record.pop('log')
    now = int(time.time())
    # GUESS: a quit leaves the fixture replayable. Only a finished upload advances the season.
    if finished:
        won = (home > away) == (local == 'home')
        run['results'].append({'uuid': key, 'home_won': home > away, 'user_won': won,
                               'difficulty': record['difficulty']})
        run['seconds'] += max(0, now - pending['started_at'])
        profile = state.setdefault('profile', {})
        profile['games'] = profile.get('games', 0) + 1
        profile['stubs'] = profile.get('stubs', 0) + STUBS_PER_GAME
        cards = pending.get('card_ids', {}).get(local, ())
        match_ids = cards or squad_ids(run['squad'])
        pxp = settle_batting_pxp(state, record, won, digest, card_ids=match_ids)
        units = affinity_game_units(state, record, card_ids=match_ids, pxp=pxp)
        clubs = (affinity_card_clubs(card_by_id(item_id) for item_id in cards[:9] + cards[13:18])
                 if len(cards) == 26 else affinity_squad_clubs(current_squad(active_saved_squad(run))))
        affinity_record_game(state, digest, clubs, won, units, record['difficulty'])
        settle_game_missions(state, mission_game_credits(state, record, won, card_ids=match_ids))
        mini_advance_league(state, run)
    else:
        clear_parallel_xp_result(state)
    record.pop('stats')
    run['uploads'][key] = {'teams': teams, 'record': record, 'innings': innings, 'scores': scores, 'errors': errors,
                           'created_at': now, 'cur_game': len(run['results']), 'digest': digest, 'day': day,
                           'card_ids': pending.get('card_ids', {})}
    run['pending'] = None
    save_state(state)
    return mini_ack(run, cur_game=len(run['results']))


def mini_stat_rows(text):
    columns = MINI_STAT_REPORT.split(',')
    rows = {}
    for row in text.split('|'):
        values = row.split(',')
        if len(values) != len(columns):
            raise MiniSeasonRefusal('The Mini Seasons player stat row has the wrong width.')
        fields = dict(zip(columns, values))
        item_id = int(fields['id'])
        counts = {key: int(fields[key]) for key in MINI_STAT_COUNTS}
        if item_id in rows or item_id <= 0 or any(not 0 <= n <= 100000 for n in counts.values()):
            raise MiniSeasonRefusal('Invalid Mini Seasons player statistics.')
        rows[item_id] = counts
    if len(rows) > 26:
        raise MiniSeasonRefusal('Too many Mini Seasons stat rows for one team.')
    return rows


def mini_apply_stats(state, run, query, slots):
    day = len(run['results'])
    # Request #69 in run 96 followed mlb_game.create. The report has no UUID, so only associate
    # the immediately preceding confirmed fixture while no newer game is pending.
    if (not day or run['pending'] is not None or
            [slots[side] for side in SUMMARY_SIDES] != run['days'][day - 1][0]):
        return
    result = run['results'][-1]
    saved = next((game for game in run['uploads'].values() if
                  game['cur_game'] == day and game['record']['outcome'] == 'FINISHED'), None)
    if saved is None or 'stat_digest' in saved:
        return
    if query.get('stat_names') != MINI_STAT_REPORT or int(query['winner']) != int(result['home_won']):
        raise MiniSeasonRefusal('The Mini Seasons stats do not match the uploaded game.')
    sides = {side: mini_stat_rows(query[f'{side}_stats']) for side in SUMMARY_SIDES}
    for side, rows in sides.items():
        roster = saved.get('card_ids', {}).get(side)
        totals = saved['record']['totals'][side]
        actual = tuple(sum(values[key] for values in rows.values()) for key in ('b_runs', 'b_h'))
        if (roster is not None and not rows.keys() <= set(roster)) or actual != (totals['runs'], totals['hits']):
            raise MiniSeasonRefusal('The Mini Seasons stat roster or totals disagree with the game upload.')
    payload = '|'.join(query[f'{side}_stats'] for side in SUMMARY_SIDES)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    if any(game.get('stat_digest') == digest for game in run['uploads'].values()):
        return
    totals = run.setdefault('player_totals', {})
    # Since r20 the player's box score is also kept by the upload's difficulty for difficulty goals.
    record = saved['record']
    level = None
    if 'difficulty' in record:
        level = 'none' if record['difficulty'] is None else str(record['difficulty'])
    for side, rows in sides.items():
        players = totals.setdefault(str(slots[side]), {})
        buckets = [players]
        if level is not None and slots[side] == 0:
            buckets.append(run.setdefault('level_totals', {}).setdefault(level, {}))
        for bucket in buckets:
            for item_id, counts in rows.items():
                key = str(item_id)
                previous = Counter(bucket.get(key, {}))
                previous.update(counts)
                bucket[key] = dict(previous)
    saved['stat_digest'] = digest
    mini_advance_league(state, run)  # Stat goals count this box score, which arrives after the upload.
    save_state(state)


def mini_score_ack(state, run, query):
    # CPU fixtures are generated on the server. Accept only the verified gameplay report.
    if int(query.get('sim_game', 0)) != -1:
        raise MiniSeasonRefusal('CPU league simulation is unavailable.')
    slots = mini_side_slots(query, 'squad', 'id')
    day = len(run['results'])
    reported = tuple(slots[side] for side in SUMMARY_SIDES)
    if not any(reported == tuple(fixtures[0]) for fixtures in run['days'][max(0, day - 1):day + 1]):
        raise MiniSeasonRefusal('The score report does not match a recent Mini Seasons fixture.')
    if any(f'{side}_stats' in query for side in SUMMARY_SIDES):
        mini_apply_stats(state, run, query, slots)
    response = ET.Element('response')
    mini_node(response, 'cpu_stat', cpu_sim_day=-1, cpu_sim_game=-1)
    return mini_xml(response)


def mini_summary(run, saved):
    scores = {side: {int(inning): runs for inning, runs in rows.items()} for side, rows in saved['scores'].items()}
    response = ET.fromstring(summary_response(saved['teams'], saved['record'], saved['innings'], scores,
                                              saved['errors'], saved['created_at']))
    summary = response.find('arena_game_summary')
    summary.set('game_type', 'Mini Seasons')
    # FRONTEND 0x3e2854 passes created_at directly to the text renderer.
    created = datetime.datetime.fromtimestamp(saved['created_at'], datetime.timezone.utc)
    summary.set('created_at', created.date().isoformat())
    finished = saved['record']['outcome'] == 'FINISHED'
    day = saved.get('day', saved['cur_game'] - int(finished))
    records, _, _, _, _ = mini_standings(run, through=day)
    home_won = summary.get('home_won') == '1'
    for side, slot in zip(SUMMARY_SIDES, run['days'][day][0]):
        wins, losses = records[slot]
        before = 1000 + 10 * (wins - losses)  # Local season rating.
        delta = (10 if home_won == (side == 'home') else -10) if finished else 0
        team = summary.find(f'{side}_team')
        for suffix in ('', '2', '3'):
            team.set(f'rating_init{suffix}', str(before))
            team.set(f'rating_change{suffix}', str(delta))
            team.set(f'rating_end{suffix}', str(before + delta))
    return mini_xml(response)


MINI_SERVICES = {
    'load': lambda state, run, q: mini_ack(run),
    'view_cpu_teams': mini_cpu_teams,
    'view_stats': lambda state, run, q: mini_stats_reply(run, q),
    'awards': lambda state, run, q: mini_awards(run),
    'start_game': lambda state, run, q: mini_start_game(state, run),
    'score_cpu_game': mini_score_ack,
}


def mini_scoped(query):
    types = ('squad_type', 'home_squad_type', 'away__squad_type', 'away_squad_type')
    return ('mini_run_id' in query or 'mini_cpu_idx' in query
            or any(str(query.get(name)) in MINI_TYPES for name in types))


def mini_shared(name, state, run, query, params):
    if name == 'arena_team.view':
        return mini_team_reply(state, run, mini_team_slot(query))
    if name == 'arena_squad.get_loading_screen':
        return mini_loading(state, run, query)
    if int(query.get('squad_type', 6)) != 6:
        raise MiniSeasonRefusal('Only the player squad is editable in Mini Seasons.')
    if name in ('arena_squad.view_inventory', 'arena_squad.generate_lineup'):
        return mini_ack(run)
    squad = active_saved_squad(run)
    if name in ('arena_squad.filter_inventory', MINI_PREFIX + 'filtered_players'):
        # An empty list (count 0) is what main DD and Events send; the game shows it. A refusal (status 1)
        # here makes the game leave Diamond Dynasty (seen in a beta.4 game, 2026-12-11).
        return filter_inventory(params, squad, state=state)
    team = mini_team(state, run, 0)
    if name == 'arena_squad.rarity_counts':
        return rarity_counts(params, squad, team)
    if name == 'arena_squad.view_lineup':
        return lineup_reply(mini_roster(run, 0), team, mini=True, parallels=owned_parallel_levels(state))
    if name in ('arena_squad.assign_player', 'arena_squad.swap_player', 'arena_squad.swap_position'):
        if run['pending'] is not None:
            raise MiniSeasonRefusal('Finish the current Mini Seasons game before editing its squad.')
        from copy import deepcopy
        squad = deepcopy(squad)
        if name.endswith('assign_player'):
            # The mode can lend roster-rule fillers even with the switch off.
            owned_ids = {c['item_id'] for c in playable_cards(state) if c['quantity'] > 0}
            changed = assign_squad_slot(squad, query, owned_ids=owned_ids | set(squad_ids(squad)))
        else:
            changed = swap_squad_slots(squad, query)
        if not changed:
            raise MiniSeasonRefusal('Invalid Mini Seasons lineup change.')
        rule = (mini_season_def(run) or {}).get('squad_filter')
        if rule and not all(mini_card_allowed(card, rule) for group in current_squad(squad) for card in group):
            raise MiniSeasonRefusal('That player does not meet the roster rule of this Mini Season.')
        key = squad_storage_key()
        reply = lineup_reply(mini_roster(dict(run, **{key: squad}), 0), team, mini=True)
        run[key] = squad
        save_state(state)
        return reply
    raise MiniSeasonRefusal('This Mini Seasons request is unavailable on the local server.')


def mini_reply(name, params, game_data):
    # None delegates an ordinary request to its original route.
    if (not name.startswith((MINI_PREFIX, 'arena_squad.'))
            and name not in ('arena_team.view', 'online.universal_profile_stats', 'mlb_game.create', 'arena_game.summary')):
        return None
    try:
        query = params_of(params)
        if not isinstance(query, dict):
            if name.startswith(MINI_PREFIX):
                raise MiniSeasonRefusal('Invalid Mini Seasons request parameters.')
            return None
        if name == 'mlb_game.create':
            try:
                mode = mini_game_mode(game_data)
            except (ValueError, struct.error):
                season = load_state().get('mini_season')
                if isinstance(season, dict) and season.get('pending') is not None:
                    raise MiniSeasonRefusal('The Mini Seasons game report is unreadable.') from None
                return None
            if mode != 6:
                return None
            state = load_state()
            run, _ = mini_run(state, query)
            inner = mini_finish(state, run, game_data)
        elif name == 'arena_game.summary':
            run, saved = mini_saved_upload(load_state(), query.get('uuid'))
            if saved is None:
                return None
            inner = mini_summary(run, saved)
        elif name == 'online.universal_profile_stats':
            if str(query.get('player_id')) != str(ACCOUNT_ID):
                return None
            response = ET.Element('response')
            mini_node(response, 'squad_stats', ovr=mini_overall(current_squad()))
            inner = mini_xml(response)
        elif name.startswith(MINI_PREFIX):
            service = name[len(MINI_PREFIX):]
            state = load_state()
            if service == 'view_challenges':
                inner = mini_challenges(state)
            elif service == 'enter':
                inner = mini_enter(state, query)
            elif service == 'filtered_players' or service in MINI_SERVICES:
                run, _ = mini_run(state, query)
                if service == 'filtered_players':
                    inner = mini_shared(name, state, run, query, params)
                else:
                    inner = MINI_SERVICES[service](state, run, query)
            else:
                raise MiniSeasonRefusal('This Mini Seasons request is unavailable on the local server.')
        elif mini_scoped(query):
            state = load_state()
            run, _ = mini_run(state, query)
            inner = mini_shared(name, state, run, query, params)
        else:
            return None
        if not inner:
            raise MiniSeasonRefusal('The local server could not construct the Mini Seasons reply.')
        return envelope(inner), 'made'
    except MiniSeasonRefusal as error:
        return envelope(status=1, message=escape_mini_attr(error)), 'refused'
    except Exception as error:
        print(f'Mini Seasons {name} failed ({type(error).__name__})', file=sys.stderr)
        return envelope(status=1, message='The local Mini Seasons reply could not be prepared.'), 'refused'


DYNAMIC = {'content_update.latest': content_update_reply, 'arena_team.create': arena_team_create,
           'arena_team.check_arena_state': arena_state, 'arena_squad.view_lineup': view_lineup,
           'inventory.view_collection': view_collection, 'arena_team.view': view_team,
           'inventory.client': equip_templates, 'inventory.view': equip_quantities, 'inventory.view2': equip_quantities,
           'arena_team.team_items': equip_team, 'arena_team.equip': lambda p: equip_team(p, change=True),
           'inventory.search_collection': lambda p: player_collection(params_of(p), search=True),
           'inventory.get_filter': get_collection_filter,
           'arena_team.view_by_team': view_by_team, 'arena_team.view_cpu_teams': view_cpu_teams,
           'arena_team.update_uniform': lambda p: arena_team_update(p, custom=True),
           'arena_team.update_uniform_id': arena_team_update,
           'arena_home.panels': home_panels, 'mlb_login.post_update': post_update,
           'collection.view_groups': lambda p: collections_reply('collection.view_groups', p),
           'collection.view_collections': lambda p: collections_reply('collection.view_collections', p),
           'collection.view': lambda p: collections_reply('collection.view', p),
           'arena_buy_stadiums.unlocked_stadiums': unlocked_stadiums, 'arena_buy_stadiums.unlocked_stadiums2': unlocked_stadiums,
           'arena_squad.filter_inventory': filter_inventory, 'inventory.view_item': view_item,
           'arena_squad.rarity_counts': rarity_counts,
           'arena_squad.assign_player': squad_assign, 'arena_squad.swap_player': squad_swap,
           'arena_squad.swap_position': squad_swap,
           'mlb_game.create': game_create, 'mlb_game.view_post_game': view_post_game,
           'arena_game.summary': arena_game_summary, 'arena_team.get_levelups': parallel_levelups,
           'program.all_progress': all_progress, 'program.list': program_list, 'program.view': program_view,
           'mission.view_slots': mission_slots, 'reward_game.add_bonus_xp': add_bonus_xp,
           'universal_profile.update_currency': update_currency}


# ---------------------------------------------------------------- Challenge of the Week (weekly_challenge.py)
WEEKLY_CONTENT = os.path.join(HERE, 'content', TITLE_ID, 'weekly', 'challenges.json')
WEEKLY_NAMES = ('challenge.current', 'challenge.view_leaderboard', 'challenge.post_stats', 'leaderboard.view_challenge')


def weekly_today():
    return datetime.date.today()


@lru_cache(maxsize=2)
def weekly_entries(path, stamp):
    return weekly_challenge.read_content(path, lambda text: print(text, file=sys.stderr))


@lru_cache(maxsize=2)
def weekly_players(path, stamp):
    """{roster number: card} of the loaded disc roster; read once, because the game sends its numbers during play."""
    with open(path, encoding='utf-8') as file:
        return {card['roster_player_id']: card for card in json.load(file)}


def weekly_matchup(day=None):
    """The matchup of this week, or of the week of `day`, and its two players, or None."""
    entries = weekly_entries(WEEKLY_CONTENT, os.stat(WEEKLY_CONTENT).st_mtime_ns)
    prepare_disc_roster()
    path = derived_roster_path('disc-cards.json')
    return weekly_challenge.matchup(entries, day or weekly_today(), weekly_players(path, os.stat(path).st_mtime_ns))


WEEKLY_ART_BASE = 521400


@lru_cache(maxsize=8)
def weekly_art(folders, requests):
    """The pictures for the box in front of the challenge, made on this PC from the disc's own picture."""
    registry = {'entries': [], 'files': {}, 'names': set()}
    source = next((path for path in (Path(folder, 'CROSS', 'LIVE', 'PROFILEBANNER_COTW.WEBP') for folder in folders)
                   if path.is_file()), None)
    for index, (name, *texts) in enumerate(requests if source else ()):
        data = showdown_covers_module().render_matchup(source, *texts)
        if data and register_picture(registry, name, WEEKLY_ART_BASE + index, f'weekly-matchup-{index}', data):
            registry['names'].add(name)
    return registry


def active_weekly_art():
    """This week's picture and the next one's: the game takes its list of pictures only when it signs in."""
    requests = []
    try:
        for day in (weekly_today(), weekly_today() + datetime.timedelta(days=7)):
            chosen = weekly_matchup(day)
            if chosen:
                entry, batter, pitcher = chosen
                requests.append((weekly_challenge.picture_name(day), weekly_challenge.last_name(pitcher),
                                 weekly_challenge.last_name(batter), tuple((b['name'], b['points']) for b in entry['bonuses'])))
        return weekly_art(tuple(str(folder) for folder in (LAYOUT.update, LAYOUT.base) if folder), tuple(requests))
    except Exception as error:      # the list of pictures belongs to the sign-in and to the roster download, too
        print(f'weekly challenge: no pictures ({type(error).__name__}: {error})', file=sys.stderr)
        return {'entries': [], 'files': {}, 'names': set()}


def weekly_name():
    """The name in the lists: the online name, else the one the game shows, if this server was told it."""
    for key in ('SHOW24_PVP_NAME', 'BB_USER_NAME'):
        name = os.environ.get(key, '').strip()
        if 0 < len(name) <= 32 and name.isprintable():
            return name
    return 'Player'         # as the launcher does without a name


def weekly_reply(name, params):
    """The four requests of the Challenge of the Week. Without a usable matchup they stay as empty as before."""
    if name not in WEEKLY_NAMES:
        return None
    try:
        chosen, day = weekly_matchup(), weekly_today()
        if chosen is None:
            return None
        state = load_state()
        if name == 'challenge.post_stats':
            what = weekly_challenge.take_upload(state, day, chosen[1]['roster_player_id'], params_of(params))
            if what is None:
                return EMPTY_XML, 'weekly challenge: not this week\'s'
            save_state(state)
            return EMPTY_XML, f'weekly challenge: {what}'
        if name == 'challenge.current':
            picture = weekly_challenge.picture_name(day)
            return envelope(weekly_challenge.current(state, day, chosen, weekly_name(),
                                                     picture if picture in active_weekly_art()['names'] else '')), 'weekly challenge'
        if name == 'challenge.view_leaderboard':
            return envelope(weekly_challenge.board(state, day, weekly_name())), 'weekly challenge'
        return envelope(weekly_challenge.page(state, day, weekly_name(), ACCOUNT_ID)), 'weekly challenge'
    except Exception as error:
        print(f'weekly challenge {name} failed ({type(error).__name__}: {error})', file=sys.stderr)
        return None


# Replies are remade from this file whenever it changes, WITHOUT restarting the server: a restart
# drops the game's connection and sends the player back to the main menu. Only the reply code is
# taken from the new copy; the connection handling keeps running as started.
_reload = {'mtime': None, 'module': None, 'note': None}


def live_module():
    if globals().get('_IS_RELOAD'):
        return None
    try:
        mtime = os.path.getmtime(os.path.abspath(__file__))
    except OSError:
        return _reload['module']
    if _reload['mtime'] is None:
        _reload['mtime'] = mtime
    if mtime != _reload['mtime']:
        _reload['mtime'] = mtime
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location('olserver_live', os.path.abspath(__file__))
            module = importlib.util.module_from_spec(spec)
            module._IS_RELOAD = True
            module._INHERITED_LAYOUT = LAYOUT
            module._INHERITED_PROGRESS = progress_file
            spec.loader.exec_module(module)
            module.read_unlock_setting = read_unlock_setting
            module.GAME_STAT_DIAGNOSTICS = GAME_STAT_DIAGNOSTICS
            module.active_title_content()
            module.COLLECTION, module.ROSTER_SOURCE = COLLECTION, ROSTER_SOURCE
            module.CARD_SOURCE = CARD_SOURCE
            if LAYOUT.install or CARD_SOURCE == 'disc':
                module.STATE_FILE = STATE_FILE
            if LAYOUT.install:
                module._content_info = _content_info
            _reload['module'], _reload['note'] = module, 'reply code reloaded'
        except Exception as e:                      # a broken edit keeps the last good copy
            _reload['note'] = 'reply code NOT reloaded: %r' % (e,)
    return _reload['module']


# Modes whose screens lock up on empty replies get a refusal instead (status id 1 and a text), and the
# game shows the text and leaves the screen (confirmed for Conquest in run 83; it then also shows
# a "NETWORK ERROR" box with the same text). Conquest (arena_quests.*) asked view / view_challenges / content_season_check /
# skip_phase in an endless loop on empty replies and could not be left (run 82).
# Owner's decisions of 2026-11-20: the Community Market stays off for good; Stubs cannot be bought, they are earned
# by playing; packs are bought with Stubs.
EARN_STUBS_TEXT = 'Stubs cannot be bought on the local server. Play games to earn Stubs.'
EMPTY_MARKET_REPLIES = {
    'marketplace.view': ('<response><items page="1" total_pages="1" count="0" '
                         'has_newly_completed_orders="false"/><search_filters/></response>'),
    'marketplace.view_my_orders': '<response><orders page="1" total_pages="1" count="0"/></response>',
    'marketplace.view_completed_orders': '<response><orders page="1" total_pages="1" count="0"/></response>',
    'marketplace.view_listing': '<response><marketplace owned="0" sellable="0"/></response>',
}
DISABLED = (('marketplace.', 'The Community Market is not part of the local server.'),
            ('arena_tutorial.marketplace.', 'The Community Market is not part of the local server.'))
# An empty arena_matchups.list reply crashes the matchup screen. Storylines and Jeter screens also
# read missing reply data, and their requests use bail_screen to leave the screen on a refusal.
NOT_OFFERED = ('arena_matchups.', 'storylines.', 'storylines_', 'jeter_')

# These hooks dereference missing XML nodes if there is no implemented reply (docs/network-24.md).
CRASH_ON_EMPTY = frozenset(('lobby_channel.show', 'league_player.view_card', 'league.trade_block_create'))


class PackDraw(NamedTuple):
    count: int
    series: tuple = ('Live',)
    rarity: str = ''
    teams: tuple = ()
    kind: str = 'Player'
    item_id: int = 0
    minimum_rarity: str = ''
    minimum_ovr: int = 0


class ShopPack(NamedTuple):
    name: str
    texture: str
    source: str
    cost: int
    draws: tuple
    featured_uuids: tuple = ()
    featured_chance: float = 0
    featured_slot: int = -1
    description: str = ''
    legacy_chase: bool = False
    allow_partial_features: bool = False
    # Since schema 18: recorded pack odds as (minimum OVR, N) for "1:N", the chance that the
    # pack holds at least one such player, and the draws they replace (see shop_odds_tiers).
    odds: tuple = ()
    odds_draws: tuple = ()


# Names, prices and contents are local inventions except where the disc supplies a label.
# The shared pack face uses the listed art independently of these type-4 reward rules.
SHOP_PACKS = {
    # Zero cost marks reward-only packs. They are granted directly and use the regular opener.
    510060: ShopPack('Bronze Exchange Player Pack', 'PACK_EXCHANGE_BRONZE', 'base', 0, (PackDraw(1, rarity='Bronze'),)),
    510061: ShopPack('Silver Exchange Player Pack', 'PACK_EXCHANGE_SILVER', 'base', 0, (PackDraw(1, rarity='Silver'),)),
    510062: ShopPack('Gold Exchange Player Pack', 'PACK_EXCHANGE_GOLD', 'base', 0, (PackDraw(1, rarity='Gold'),)),
    # Younger Live Series pitchers stand in for retail Rookie editions.
    510071: ShopPack('Season 1 Moonshot', 'PACK_THESHOW', 'base', 0, tuple(
        PackDraw(1, rarity='Common', item_id=item)
        for item in (1019909, 1019830, 1019919, 1019708, 1019382, 1021081))),
    510072: ShopPack('Season 2 Moonshot', 'PACK_THESHOW', 'base', 0, tuple(
        PackDraw(1, rarity='Common', item_id=item)
        for item in (1019317, 1019316, 1018888, 1017167, 1016320))),
    510073: ShopPack('Season 3 Moonshot', 'PACK_THESHOW', 'base', 0, tuple(
        PackDraw(1, rarity='Common', item_id=item)
        for item in (1019869, 1019637, 1020590, 1021960, 1017914, 1018607))),
    510001: ShopPack('Standard Player Pack', 'PACK_THESHOW', 'base', 200, (PackDraw(4),),
                     odds=((85, 8), (80, 5), (75, 3))),  # The Show Pack
    510002: ShopPack('Player Pack Bundle', 'PACK_SCOUTINGREPORT', 'base', 350, (PackDraw(8),)),
    510003: ShopPack('Diamond Headliner Pack', 'PACK_HEADLINERS_01', 'base', 900,
                     (PackDraw(3), PackDraw(1, rarity='Diamond')),
                     odds=((90, 20), (85, 8), (80, 3)), odds_draws=(PackDraw(4),)),  # one Headliners Pack
    510004: ShopPack('Bronze Player Pack', 'PACK_THESHOW', 'base', 250, (PackDraw(2), PackDraw(1, rarity='Bronze'))),
    510005: ShopPack('Silver Player Pack', 'PACK_BALLINHABIT', 'base', 350, (PackDraw(2), PackDraw(1, rarity='Silver'))),
    510006: ShopPack('Gold Player Pack', 'PACK_BALLINCONTROL', 'base', 500, (PackDraw(2), PackDraw(1, rarity='Gold'))),
    510010: ShopPack('AL East Live Pack', 'PACK_ALEAST_LIVE', 'base', 250, (PackDraw(4, teams=('BAL', 'BOS', 'NYY', 'TB', 'TOR')),)),
    510011: ShopPack('AL Central Live Pack', 'PACK_ALCENTRAL_LIVE', 'base', 250, (PackDraw(4, teams=('CHW', 'CLE', 'DET', 'KC', 'MIN')),)),
    510012: ShopPack('AL West Live Pack', 'PACK_ALWEST_LIVE', 'base', 250, (PackDraw(4, teams=('HOU', 'LAA', 'OAK', 'SEA', 'TEX')),)),
    510013: ShopPack('NL East Live Pack', 'PACK_NLEAST_LIVE', 'base', 250, (PackDraw(4, teams=('ATL', 'MIA', 'NYM', 'PHI', 'WAS')),)),
    510014: ShopPack('NL Central Live Pack', 'PACK_NLCENTRAL_LIVE', 'base', 250, (PackDraw(4, teams=('CHC', 'CIN', 'MIL', 'PIT', 'STL')),)),
    510015: ShopPack('NL West Live Pack', 'PACK_NLWEST_LIVE', 'base', 250, (PackDraw(4, teams=('ARI', 'COL', 'LAD', 'SD', 'SF')),)),
    510020: ShopPack('All-Star Pack', 'PACK_RANKEDSEASON_AS', 'base', 450,
                     (PackDraw(2, ('All-Star', 'All-Star Game', '2023 All-Star', '2024 All-Star')),)),
    510021: ShopPack('Awards Pack', 'PACK_CAREERTRIBUTE', 'update', 450, (PackDraw(2, ('Awards', 'Season Awards')),)),
    510022: ShopPack('Milestone Pack', 'PACK_DIAMONDDREAM', 'base', 450, (PackDraw(2, ('Milestone',)),)),
    510023: ShopPack('Signature Pack', 'PACK_HEADLINERS_01', 'base', 450, (PackDraw(2, ('Signature',)),)),
    510024: ShopPack('Topps Now Pack', 'PACK_SCOUTINGREPORT', 'base', 450, (PackDraw(2, ('Topps Now',)),)),
    510025: ShopPack('Finest Pack', 'PACK_THESHOW', 'base', 450, (PackDraw(2, ('Finest', '2023 Finest', '2024 Finest')),)),
    510026: ShopPack('Future Stars Pack', 'PACK_SCOUTINGREPORT', 'base', 450, (PackDraw(2, ('Future Stars',)),)),
    510027: ShopPack('Monthly Awards Pack', 'PACK_SCOUTINGREPORT_SEPTEMBER', 'update', 450, (PackDraw(2, ('Monthly Awards',)),)),
    510028: ShopPack('Postseason Pack', 'PACK_PENNANTCHASE', 'update', 450,
                     (PackDraw(2, ('Postseason', '2023 Postseason', '2024 Postseason')),)),
    510029: ShopPack('Captain Pack', 'PACK_THESHOW', 'base', 250, (PackDraw(1, ('Captain',)),),
                     description='One random Diamond Captain. Assign him in My Squad, Captains, to boost players of his division.'),
    510030: ShopPack('Kaiju Pack', 'PACK_THESHOW_KAIJUTAKEOVER', 'update', 450, (PackDraw(2, ('Kaiju',)),)),
    510031: ShopPack('Home Run Derby Pack', 'PACK_BALLINCONTROL', 'base', 450, (PackDraw(2, ('Home Run Derby', '2023 Home Run Derby')),)),
    510040: ShopPack('Diamond Duos Pack', 'PACK_DIAMONDDUOS_01', 'update', 1200, (PackDraw(2, rarity='Diamond'),)),
    510041: ShopPack('Chase Pack', 'PACK_CHASE01', 'base', 450, (PackDraw(4),),
                     featured_chance=.05, legacy_chase=True),
    510042: ShopPack('Equipment Pack', 'PACK_EQUIPMENT', 'base', 200, (PackDraw(2, kind='Equipment'),)),
    510043: ShopPack('Unlockables Pack', 'PACK_UNLOCKABLE', 'base', 200, (PackDraw(2, kind='Unlockable'),)),
    510044: ShopPack('Jumbo Player Bundle', 'PACK_THESHOW_JUMBO', 'update', 500, (PackDraw(12),)),
}

# Featured UUIDs and pack art are from the event-pack study. The odds and
# quantities below are the local shop rules.
_CHASE_UUIDS = (
    '198271ab5e4be000a01629484af17363',
    '2eca337b20ca8d8a80df64d82747d7fb',
    'b426c5f3840b91f8672101501fbe3d37',
    '5fd56c1fa3e5c045ac028e4eab875eb0',
    '67d6e2e2005aba18289fbf1680da1c53',
    '647a924986a26860d4813818f03672f5',
    'd1f1195d8fcaeb9d00b328f9adb46fdf',
    '155dd30defc13bf436cfbb1b274b6ed2',
    '6708d004c4cc52b1a3f1947c75b76395',
    'b2433c612c78aa10cd60cb777b144b7f',
)
_DUOS_UUIDS = (
    ('f4206cef9f9d1e29b398f6c7609e4554', '00595c0d01d488a33a068852a0c6b2b8'),
    ('31d08e66ac5b3a4f66a9f76a340169b8', '20107e53de721e12455287303a3e30ec'),
    ('a4713247c553519f3d5df34d190cd021', '06829d625cc05b1654af8bcd004469aa'),
    ('aa91f2906006ff1a8c611fa382ff3a57', 'c88094947db574f3615db340e88ae839'),
    ('85661ed56b052a83a3f03ed7844be0bc', 'b47922d24ff79d93ab05c564dd032604'),
    ('b846c46807b0807662828f26b4671bab', '1e84b99d808422f0b2db6d84ee7fe24f'),
    ('4eef81afcca65a2bec89409a35bc237d', 'ae0e61a84d697474e48f631ccb0cfc97'),
    ('fc1f2fc90d6a8d4da9d43ddb9a1c67e8', 'aa4d2cc997ef93ea84cd37bebe087dd8'),
    ('817c46f0490bf236f3c30f7fdd6e5df3', 'a325bb461e4691cc10f03b999efbab24'),
    ('3f8b41ca55adc5ad0b56522aed203f7f', '6b7171488140901d29a8139235d430b8'),
    ('f43886c531b689e61b79974a4bed99b0', 'a3afb61ac96b7786cfd31e7db5900307'),
    ('76400c750e76ddba4118ee7c6eeefb99', '7344044c1efdb52cf7f286dd8e3abaab'),
    ('533e37db0ee49552dd0717509513d61a', 'f6f0bb7deeb1f63423324e2d462f710e'),
    ('54896249c59acd568ee071229d0883c9', '4ecbcd40187fe5abe6ab91aeb1a53205'),
    ('0ca7431c23779c0d3af61359b69ba86d', '5aad2871f5c1d9f44b8ba2bc3e480b7c'),
    ('802d6a1fb8903d131d0771140f5e6225', 'c22cceb041eb7130216c3870cec9a3dd'),
    ('dbfb50185782142df7a88143aebb8bf3', '67154ec1f669ac6533e2d145c6420ed9'),
    ('ae4ca10cb9d1368a32a2355376dac75a', '89d29b60192d1138df19ad3521fe5a29'),
    ('942713fd837ce3fad7c9439c61faf89c', 'd918bcf224a77f0ee73952e03283cdbd'),
    ('710c4bc13d50ebdc72c005ec9a78ef9a', '60f84107a8b3ddfdf8c67365b18e7c5e'),
    ('ebf76e113d5506e0b532903328160b3a', 'eae273cfbc56e933377183feacf616f2'),
    ('04beb026201ce4b3261d8d6f182e1e9a', '7f74350fdf72467eab97e3fbf19d849c'),
    ('7c7b7bb2543be27ea5152979a9fbe9d5', '6dc1db86de91d7b72dd07106bf78a073'),
    ('af9ce95313c86da5870c00e2bf90a39c', 'e30589c912b2b6539832534734f766a3'),
    ('542219354765613eb520924f6a7527cc', '0d3ab194e0a62a333949db2b544cd1da'),
    ('bbe700a29f7d4a49b6f06eaf059bdf5d', '3b113a77cbe79d8428a27a2cf66cfa13'),
    ('08b0ad8c2bba3a3b53abe73c7d5a797a', '3348719c1f28a34c5d7b201bd0d07662'),
    ('62ead42398363f326ebad6142bf4cfd6', 'ee9af505f187a867352db5787c4689d1'),
    ('7faa7ab718e8975c774d43ef3a2f047e', '14529fad4175c31fdadb320e8fcd5c83'),
    ('d93b3d7650696d5b93f3da79f57afe5f', 'eb6fa05facc89d3a26ec8698ca58a1ae'),
    ('1effd2a7004fba1258c87c7b3aee3513', '3d9ca21c6f428bafd84442926c4f7e9c'),
    ('20f9389d9d20f60602788f9d1238b253', '0278edddd8a644613430170b1e9ad893'),
    ('829553a543bd6c9dd8e4e2b0ea16e9be', '0c2dff1526d796ce7c01c4aa836222d3'),
    ('cd8719a80f2e8f78c3cd052feee7abe7', '8fd5c456b112ba4623f5add706d799c2'),
    ('5bc77550bd2d3265945662749b9a144b', 'c06047423e2b2352c776abe49c5b8fee'),
    ('91ab82a786bdbccd20aa63772937bfc0', 'bb729a240f58ad88d4e91fad8a78226c'),
    ('1e1b9769dc6e463eb0b4fcc1bd5c7274', 'caa79d56bc14b4991f2958bc5561c49c'),
    ('e5f15cc640c8a7408103dd190ced966c', 'f00dad3140cc39380413ec130bab9a6f'),
    ('a222168483af36c9ad47e59b0370953c', 'e28d769e2c0bb6971976edb08af27812'),
    ('eaaa7e83b88d2f65720030da315db525', '16b04751929f5cdd7c6d96751d0c525c'),
)
_KAIJU_UUIDS = (
    'b7c32810c4b4ae54b11da418e4932bc6',
    'c4c6a5e8daae7e254e5e76c8b7317ac7',
    'ab5287fbe0de1b6305981037a40fe221',
    '93c699d6bce54df63333db97f881844e',
    '2f7d1ea39ab845adeb9b283ce20faed7',
    'c1e0628c9308cd5456ad679ec647ed70',
    'd07f3d227bb2eaeaa9575eef6ea74931',
    'd571a56e0ed10b01d720ea67e9de7bea',
    'b7b832a91ff6acb7171f8319febe11aa',
    '3c89308f7c344de64ddbf085405a0192',
    '83daf814c3f89387be1f449166d6f38f',
    'c79064de09fa06c44fd35fd23fd1bcb8',
    'c117284e1408d0f1065bf45d3882de8e',
)
_PENNANT_UUIDS = (
    'dc6bc5e7146357185ee1ac6b5933ff28',
    'a88fed17c7e74dc17e021116d25a50a2',
    'ac3e5ff830f0473531f8d849251da188',
    '19918b29fe1c625ce856529cf8c33735',
    '770aab654c3e3ba01b062bb49c223c1a',
)

for _number, _uuid in enumerate(_CHASE_UUIDS, 1):
    _minimum = 'Gold' if _number == 2 else 'Diamond'
    SHOP_PACKS[511000 + _number] = ShopPack(
        f'Chase Pack {_number}', f'PACK_CHASE{_number:02d}', 'base' if _number <= 6 else 'update', 1000,
        (PackDraw(2), PackDraw(1, minimum_rarity=_minimum), PackDraw(1)),
        (_uuid,), .05,
        description=f'Four players, including a guaranteed {_minimum} or better. '
                    '5% chance the last player is {featured}.',
    )
for _number, _pair in enumerate(_DUOS_UUIDS, 1):
    SHOP_PACKS[512000 + _number] = ShopPack(
        f'Diamond Duos {_number:02d}', f'PACK_DIAMONDDUOS_{_number:02d}', 'update', 1500,
        (PackDraw(3), PackDraw(1, rarity='Diamond')), _pair, .10,
        description='Three players plus a Diamond. 10% chance the Diamond is {featured}.',
        allow_partial_features=True,
    )
SHOP_PACKS.update({
    513001: ShopPack('Kaiju Takeover Show Pack', 'PACK_THESHOW_KAIJUTAKEOVER', 'update', 450,
                     (PackDraw(4), PackDraw(1, kind='Equipment')), _KAIJU_UUIDS, .01, -2,
                     'Four players and one equipment item. 1% chance the last player is a featured Kaiju card.',
                     allow_partial_features=True),
    513002: ShopPack('Jumbo Kaiju Takeover Pack', 'PACK_JUMBO_THESHOW_KAIJUTAKEOVER', 'update', 1250,
                     (PackDraw(40), PackDraw(1, minimum_rarity='Gold')), _KAIJU_UUIDS, 1/6,
                     description='Forty players plus a Gold or better. One in six chance the last player is a featured Kaiju card.',
                     allow_partial_features=True),
    513003: ShopPack('Pennant Chase Pack', 'PACK_PENNANTCHASE', 'update', 450,
                     (PackDraw(1),), _PENNANT_UUIDS, 1/6,
                     description='One player. One in six chance of a featured Awards card.'),
    513004: ShopPack('Lou Gehrig Day Pack', 'PACK_GEHRIG', 'update', 450,
                     (PackDraw(1),), ('b6bffc020e2140d7ea2a41cb95f6f195',), 1,
                     description='One guaranteed Incognito Lou Gehrig (The Iron Horse).'),
    # Six published Career Tribute headliners, using the local Diamond Headliner draw layout and price.
    513005: ShopPack('Career Tribute Pack', 'PACK_CAREERTRIBUTE', 'update', 900,
                     (PackDraw(3), PackDraw(1, rarity='Diamond')),
                     ('19a4516a42ef71c7f399b2af7f839188', 'f4f2bdc71b9cb4bc59f2e15e910568a3',
                      'b395da6a793cdd8e9e8d9b3aa5921ace', '6e0b4ddb9f9bea023d5e1074b1d1ca82',
                      '14258a58715128abae1cb7d513da1ef4', '68c65932168bf9c9824ce31801b6596c'), 1,
                     description='Local Career Tribute pack. Three Live Series players and one of six '
                                 'equally likely 99 OVR headliners: {featured}.'),
    513006: ShopPack('Diamond Topper', 'PACK_DIAMOND_TOPPER', 'update', 900,
                     (PackDraw(1, rarity='Diamond'),),
                     description='Local Diamond Topper. One random Live Series Diamond.'),
    513007: ShopPack('90+ Live Series Pack', 'PACK_LIVE_DIAMOND_90+', 'update', 1000,
                     (PackDraw(1, rarity='Diamond', minimum_ovr=90),),
                     description='Local 90+ pack. One random Live Series Diamond rated 90 OVR or higher.'),
})

for _number, (_item, _name) in enumerate(
        ((60736, 'Wade Boggs'), (60737, 'Bill Mazeroski'), (60738, 'Lee Smith')), 1):
    _uuid = hashlib.md5(str(_item).encode('ascii'), usedforsecurity=False).hexdigest()
    SHOP_PACKS[513007 + _number] = ShopPack(
        f'Finders Keepers Pack {_number}', 'PACK_DIAMONDDREAM', 'base', 1000, (PackDraw(1),), (_uuid,), 1,
        description=f'Local Finders Keepers pack with one guaranteed 99 OVR Finest {_name}.',
    )

PACK_WEIGHTS = {'Common': 45, 'Bronze': 32, 'Silver': 16, 'Gold': 6, 'Diamond': 1}
PACK_RANDOM = random.SystemRandom()  # tests replace this with a seeded random.Random
SHOP_RECEIPT_WINDOW = 32
LEGACY_EVENT_PRODUCTS = {510040, 510041}
LIVE_OHTANI_UUIDS = {'disc-player-16578', 'f1105c2f23b2c673114e6c8a16b135b2'}


def imported_pack_cards():
    if CARD_SOURCE != 'disc' or not os.path.isdir(CATALOGUE_DIR):
        return {}
    return {card['uuid']: card for card in all_cards() if card.get('imported_special')}


def pack_featured_cards(pack, imported):
    available = tuple(imported[uuid] for uuid in pack.featured_uuids if uuid in imported)
    if len(available) == len(pack.featured_uuids) or (available and pack.allow_partial_features):
        return available
    return None


def choice_pack_products():
    return active_title_content().choice_packs or {}


def choice_card_catalogue(item_ids, *, allow_live=False):
    """A choice is available only with its playable edition and its own card picture."""
    candidates = {card['item_id']: card for card in all_cards() if card['item_id'] in item_ids}
    art = player_art()['override'] if candidates else {}
    resolved = {}
    for item_id, card in candidates.items():
        handle, art_id = art.get(item_id, ('', 0))
        uuid = card.get('uuid')
        imported = (art_id == item_id
                    and uuid == hashlib.md5(str(item_id).encode('ascii'), usedforsecurity=False).hexdigest())
        disc = (art_id > 0 and uuid is not None and uuid == disc_card_uuid(item_id)
                and item_id == 1_000_000 + card.get('roster_player_id', 0))
        live = allow_live and card.get('series') in ('Live', 'Live Series')
        if ((imported or disc or live) and card.get('roster_player_id', 0) > 0
                and card.get('display_position') in FIELD_NUMBER
                and handle and handle != 'ACTIONGENERIC'):
            resolved[item_id] = card
    return resolved


def choice_pack_options(pack):
    return {item_id for row in pack['rounds'] for item_id in row['options']}


CHOICE_IMPORT_REQUIRED = 'No cards from this program pool are installed. Import the card catalogue and art to open it. This pack remains owned.'


def reward_choice_description(pack):
    description = pack['description']
    if not pack.get('partial_pool'):
        return description
    options = choice_pack_options(pack)
    available = choice_card_catalogue(options)
    if any(available.keys().isdisjoint(row['options']) for row in pack['rounds']):
        return f'{description} {CHOICE_IMPORT_REQUIRED}'
    if options - available.keys():
        return f'{description} This install offers fewer program cards. Live Series substitutes may be offered to fill the selection.'
    return description


def resolve_reward_choice_rounds(pack, catalogue):
    """Keep the authored program choices that work here, with playable Live fillers if needed."""
    rounds = []
    live = None
    for row in pack['rounds']:
        options = [item for item in row['options'] if item in catalogue]
        if not options:
            raise ShopRefusal(CHOICE_IMPORT_REQUIRED)
        desired = min(len(row['options']), row['picks'] + 1)
        if len(options) < desired:
            if live is None:
                live_ids = {card['item_id'] for card in all_cards() if card.get('series') in ('Live', 'Live Series')}
                live = choice_card_catalogue(live_ids, allow_live=True)
            clubs = {catalogue[item]['team_id'] for item in options}
            fillers = sorted(live.keys() - set(options),
                             key=lambda item: (live[item]['team_id'] not in clubs, -live[item]['ovr'], item))
            fillers = fillers[:desired - len(options)]
            options.extend(fillers)
            catalogue.update((item, live[item]) for item in fillers)
        rounds.append({'picks': min(row['picks'], len(options)), 'options': options})
    return rounds


@lru_cache(maxsize=2)
def shop_pack_art(update_dir):
    registry = {'entries': [], 'files': {}, 'names': set()}
    imported = imported_pack_cards()
    for pid, pack in SHOP_PACKS.items():
        if pack.featured_uuids:
            if pack_featured_cards(pack, imported) is None:
                continue
        elif pack.source != 'update':
            continue  # ordinary base pictures are already mounted by the client
        source_root = update_dir if pack.source == 'update' else LAYOUT.base
        if source_root is None or pack.texture in registry['names']:
            continue
        try:
            with open(os.path.join(source_root, 'CROSS', 'LIVE', pack.texture + '.WEBP'), 'rb') as source:
                data = source.read(512 * 1024 + 1)
        except OSError:
            continue
        if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
            if register_picture(registry, pack.texture, pid, f'pack-{pid}', data):
                registry['names'].add(pack.texture)
    choices = choice_pack_products()
    if choices:
        options = {item for pack in choices.values() for item in choice_pack_options(pack)}
        catalogue = choice_card_catalogue(options)
        for pid, pack in choices.items():
            texture = pack['texture']
            if texture in registry['names'] or (not pack.get('partial_pool')
                                                 and not choice_pack_options(pack) <= catalogue.keys()):
                continue
            root = update_dir if pack['source'] == 'update' else LAYOUT.base
            if root is None:
                continue
            try:
                with open(Path(root, 'CROSS', 'LIVE', texture + '.WEBP'), 'rb') as source:
                    data = source.read(512 * 1024 + 1)
            except OSError:
                continue
            if (data[:4] == b'RIFF' and data[8:12] == b'WEBP'
                    and register_picture(registry, texture, pid, f'pack-{pid}', data)):
                registry['names'].add(texture)
    return registry


class ShopRefusal(ValueError):
    pass


def shop_number(query, key):
    raw = str(query.get(key, ''))
    if not re.fullmatch(r'[0-9]{1,10}', raw):
        raise ShopRefusal('The pack request has an invalid item, product, or quantity.')
    return int(raw)


def shop_description(pack, rewards):
    if pack.description:
        featured = rewards[1] if rewards else ()
        label = ' or '.join(card['name'].strip() for card in featured) or 'a featured player'
        description = pack.description.format(featured=label)
        if featured and pack.allow_partial_features and len(featured) < len(pack.featured_uuids):
            description += f' Local pool: {len(featured)} of {len(pack.featured_uuids)} featured editions available.'
        return description
    draws, odds = shop_pack_draws(pack), shop_pack_odds(pack)
    first = draws[0]
    count = sum(draw.count for draw in draws)
    if first.kind != 'Player':
        return f'{count} random {first.kind.lower()} items.'
    series = 'Live Series' if first.series == ('Live',) else first.series[0]
    description = f'{count} {series} players'
    if first.teams:
        description += f' from the {pack.name.split(" Live")[0]}'
    description += '.'
    if odds:
        return description + ' Pack odds: ' + ', '.join(f'1:{n} {ovr}+' for ovr, n in odds) + '.'
    for draw in draws:
        if draw.rarity:
            distinct = ' distinct' if draw.count > 1 else ''
            players = 'player' if draw.count == 1 else 'players'
            description += f' Includes {draw.count}{distinct} guaranteed {draw.rarity} {players}.'
    if pack.legacy_chase:
        return description + ' 5% chance to pull Live Series Shohei Ohtani.'
    if rewards and not first.rarity:
        tiers = {card['rarity'] for card in rewards[0][0]}
        if tiers == {'Diamond'}:
            description += ' All are Diamond.'
        elif 'Diamond' in tiers:
            odds = 100 * PACK_WEIGHTS['Diamond'] / sum(PACK_WEIGHTS[tier] for tier in tiers)
            description += f' {odds:.2g}% Diamond chance per random player.'
    return description


def shop_pack_texture(pack):
    # Keep the old revision wire data loadable while using the equivalent mounted Show 24 faces.
    replacement = {'PACK_SCOUTINGREPORT': 'PACK_SCOUTINGREPORT_APRIL',
                   'PACK_HEADLINERS_01': 'PACK_TOPPERS_DIAMOND'}.get(pack.texture)
    if replacement and active_title_content().schema_version >= 14:
        return replacement
    return pack.texture


def shop_picture_available(pack):
    if pack.source == 'update' or pack.featured_uuids:
        return pack.texture in shop_pack_art(UPDATE_DIR)['names']
    return os.path.isfile(os.path.join(LAYOUT.base, 'CROSS', 'LIVE', shop_pack_texture(pack) + '.WEBP'))


def owned_shop_pack(product_id):
    # An r14 Conquest save can own this pack even without the old Awards cards.
    if product_id == 513003 and active_title_content().schema_version >= 14:
        product_id = 510003
    # Cards read from the disc come without an equipment list, so an Equipment Pack a player already owns
    # could never be opened. It opens as the pack its Ranked stop pays now.
    if product_id == 510042 and shop_reward_pools(SHOP_PACKS[product_id]) is None:
        product_id = 510006
    return SHOP_PACKS.get(product_id)


def shop_product(parent, product_id, name, description, texture, cost):
    product = mini_node(parent, 'product', id=product_id, name=name, description=description,
                        texture_name=texture, cost=cost, display_cost=cost,
                        time_remaining=0, purchase_limit=0, purchase_limit_used=0,
                        purchase_limit_tab=0, quantity_remaining=2147483647, odds_valid=0)
    ET.SubElement(product, 'item_exclusives')
    return product


def shop_shelf(product_id=0):
    response = ET.Element('response')
    products = ET.SubElement(response, 'products')
    imported = imported_pack_cards()
    for pid, pack in SHOP_PACKS.items():
        if pack.cost <= 0 or (product_id and pid != product_id):
            continue
        if imported and pid in LEGACY_EVENT_PRODUCTS:
            continue
        if not shop_picture_available(pack):
            continue
        rewards = shop_reward_pools(pack, imported)
        if rewards is None:
            continue
        shop_product(products, pid, pack.name, shop_description(pack, rewards), shop_pack_texture(pack), pack.cost)
    choices = [pack for pid, pack in choice_pack_products().items()
               if pack['cost'] > 0 and (not product_id or pid == product_id)]
    if choices:
        faces = shop_pack_art(UPDATE_DIR)['names']
        options = {item for pack in choices for item in choice_pack_options(pack)}
        available = choice_card_catalogue(options)
        for pack in choices:
            if pack['texture'] in faces and choice_pack_options(pack) <= available.keys():
                shop_product(products, pack['id'], pack['name'], pack['description'], pack['texture'],
                             pack['cost']).set('item_type_id', '6')
    return ET.tostring(response, encoding='unicode')


def shop_owned_packs(shop):
    response = ET.Element('response')
    items = ET.SubElement(response, 'items')
    descriptions = {}
    choices = choice_pack_products()
    for item_id, product_id in shop.get('owned_packs', {}).items():
        choice = choices.get(product_id)
        if choice is not None:
            texture = choice['texture'] if choice['texture'] in shop_pack_art(UPDATE_DIR)['names'] else 'PACK_THESHOW'
            if product_id not in descriptions:
                descriptions[product_id] = reward_choice_description(choice)
            item = mini_node(items, 'item', id=item_id, item_id=item_id, type_id=6, quantity=1,
                             rarity_id=RARITY_ID['Diamond'], anim_index=0, item_draft_pack_id=item_id,
                             name=choice['name'], texture_name=texture, description=descriptions[product_id],
                             odds_valid=0, no_sell=1, quantity_tab_index=0, is_live_set=0, captain=0,
                             captained=0, has_rank_change=0, in_squad=0, set_name='')
            ET.SubElement(item, 'item_exclusives')
            continue
        pack = owned_shop_pack(product_id)
        if pack is None:
            # From a newer version. It stays in the save, and the other packs stay visible.
            print(f'packs: pack {item_id} (number {product_id}) is not known to this version, kept in the save', flush=True)
            continue
        if product_id not in descriptions:
            descriptions[product_id] = shop_description(pack, shop_reward_pools(pack))
        item = ET.SubElement(
            items, 'item', id=item_id, item_id=item_id, type_id='4', quantity='1',
            rarity_id=str(max(RARITY_ID.get(draw.rarity or draw.minimum_rarity, 0) for draw in pack.draws)),
            anim_index='0', item_draft_pack_id='0', name=pack.name,
            texture_name=shop_pack_texture(pack) if shop_picture_available(pack) else 'PACK_THESHOW',
            description=descriptions[product_id], odds_valid='0', no_sell='1', quantity_tab_index='0',
            is_live_set='0', captain='0', captained='0', has_rank_change='0', in_squad='0', set_name='',
        )
        ET.SubElement(item, 'item_exclusives')
    return ET.tostring(response, encoding='unicode')


def shop_reward_pools(pack, imported=None):
    pools = []
    featured = ()
    if pack.featured_uuids:
        featured = pack_featured_cards(pack, imported_pack_cards() if imported is None else imported)
        if featured is None:
            return None
    aliases = {'CWS': 'CHW', 'WSH': 'WAS'}
    draws, odds = shop_pack_draws(pack), shop_pack_odds(pack)
    for draw in draws:
        if draw.kind == 'Player':
            pool = [
                card for card in all_cards()
                if card.get('series') in draw.series and card['rarity'] in PACK_WEIGHTS
                and card['roster_player_id'] > 0 and card['team_id'] >= 0 and card['display_position'] in FIELD_NUMBER
                and (not draw.rarity or card['rarity'] == draw.rarity)
                and (not draw.minimum_rarity or RARITY_ID[card['rarity']] >= RARITY_ID[draw.minimum_rarity])
                and (not draw.minimum_ovr or card['ovr'] >= draw.minimum_ovr)
                and (not draw.item_id or card['item_id'] == draw.item_id)
                and (not draw.teams or aliases.get(card.get('team_short_name'), card.get('team_short_name')) in draw.teams)
            ]
            if pack.legacy_chase:
                featured = tuple(c for c in pool if c['uuid'] in LIVE_OHTANI_UUIDS and c['rarity'] == 'Diamond')
                if not featured:
                    return None
                pool = [c for c in pool if c['uuid'] not in LIVE_OHTANI_UUIDS]
        else:
            inv = inventory_data()
            pool = []
            for item in inv['catalogue'].get(draw.kind, []):
                if draw.kind == 'Equipment' and _item_key(item.get('brand', '')) not in inv['brands']:
                    continue
                if draw.kind == 'Unlockable' and str(item.get('sub_category_id')) not in {
                    '10000', '10001', '10002', '10003', '10004', '10005', '10006', '10007', '10008'
                }:
                    continue
                if inventory_item(draw.kind, item) is not None:
                    pool.append(item)
        if len(pool) < (draw.count if draw.rarity else 1):
            return None
        if odds and draw.kind == 'Player' and not draw.rarity and shop_odds_tiers(pool, odds, 1) is None:
            return None
        pools.append(pool)
    return pools, featured


def shop_pack_draws(pack):
    if pack.odds and active_title_content().schema_version >= RECORDED_RULES_SCHEMA:
        return pack.odds_draws or pack.draws
    return pack.draws


def shop_pack_odds(pack):
    return pack.odds if pack.odds and active_title_content().schema_version >= RECORDED_RULES_SCHEMA else ()


def shop_odds_tiers(pool, odds, picks):
    """Weighted card tiers for packs with recorded odds. Each "1:N X+" line is the chance
    that a pack of `picks` random players holds at least one player rated X or more, so each
    player independently reaches X with 1 - (1 - 1/N) ** (1 / picks). Players below the lowest
    line keep the rarity weights. Returns None when a tier that can be drawn has no card."""
    tiers, reached, ceiling = [], 0.0, None
    for ovr, n in sorted(odds, reverse=True):
        chance = 1 - (1 - 1 / n) ** (1 / picks)
        band = [card for card in pool if card['ovr'] >= ovr and (ceiling is None or card['ovr'] < ceiling)]
        tiers.append((chance - reached, band))
        reached, ceiling = chance, ovr
    below = {}
    for card in pool:
        if card['ovr'] < ceiling:
            below.setdefault(card['rarity'], []).append(card)
    weights = sum(PACK_WEIGHTS[rarity] for rarity in below)
    for rarity, band in below.items():
        tiers.append(((1 - reached) * PACK_WEIGHTS[rarity] / weights, band))
    if reached < 1 and not below or any(weight > 0 and not band for weight, band in tiers):
        return None
    return [(weight, band) for weight, band in tiers if weight > 0]


def shop_odds_sample(tiers, count, rng=None):
    rng = rng or PACK_RANDOM
    chosen = rng.choices([band for _, band in tiers], [weight for weight, _ in tiers], k=count)
    return [rng.choice(band) for band in chosen]


def shop_draw_rewards(pack, pools, featured):
    rewards = []
    draws, odds = shop_pack_draws(pack), shop_pack_odds(pack)
    picks = sum(draw.count for draw in draws if draw.kind == 'Player' and not draw.rarity)
    for draw, pool in zip(draws, pools):
        if draw.rarity:
            selection = PACK_RANDOM.sample(pool, draw.count)
        elif draw.kind == 'Player' and odds:
            selection = shop_odds_sample(shop_odds_tiers(pool, odds, picks), draw.count)
        elif draw.kind == 'Player':
            by_rarity = {}
            for card in pool:
                by_rarity.setdefault(card['rarity'], []).append(card)
            tiers = PACK_RANDOM.choices(list(by_rarity), [PACK_WEIGHTS[r] for r in by_rarity], k=draw.count)
            selection = [PACK_RANDOM.choice(by_rarity[tier]) for tier in tiers]
        else:
            selection = PACK_RANDOM.choices(pool, k=draw.count)
        rewards.extend((draw.kind, item) for item in selection)
    if featured and (pack.featured_chance == 1 or PACK_RANDOM.random() < pack.featured_chance):
        card = featured[0] if len(featured) == 1 else PACK_RANDOM.choice(featured)
        rewards[pack.featured_slot] = ('Player', card)
    return rewards


def shop_purchase_receipt(receipt_id, item_type=4):
    return f'<response><purchase uuid="{receipt_id}" item_type_id="{item_type}"/></response>'


def save_shop_state(state, shop):
    # Keep a finite replay window. Consumed instance IDs are never reused, so an
    # expired open cannot grant cards again.
    for key in ('purchases', 'opened_packs'):
        receipts = shop.get(key)
        if receipts is not None:
            while len(receipts) > SHOP_RECEIPT_WINDOW:
                del receipts[next(iter(receipts))]
    save_state(state)


def grant_owned_pack(shop, product_id):
    item_id = shop.get('next_pack_id', 610001)
    shop['next_pack_id'] = item_id + 1
    shop.setdefault('owned_packs', {})[str(item_id)] = product_id


def shop_buy(state, shop, query):
    pid = shop_number(query, 'product_id')
    pack = SHOP_PACKS.get(pid)
    choice = None if pack else choice_pack_products().get(pid)
    cost = pack.cost if pack else choice['cost'] if choice else 0
    if cost <= 0 or (pid in LEGACY_EVENT_PRODUCTS and imported_pack_cards()):
        raise ShopRefusal('That pack is unavailable on the local server.')
    if shop_number(query, 'quantity') != 1:
        raise ShopRefusal('Buy one pack at a time.')
    profile = state.setdefault('profile', {})
    balance = profile.get('stubs', 0)
    if balance < cost:
        raise ShopRefusal('Not enough Stubs for this pack. Play games to earn Stubs.')
    if choice:
        options = choice_pack_options(choice)
        available = (choice['texture'] in shop_pack_art(UPDATE_DIR)['names']
                     and options <= choice_card_catalogue(options).keys())
    else:
        available = shop_picture_available(pack) and shop_reward_pools(pack) is not None
    if not available:
        raise ShopRefusal('That pack is unavailable with the local catalogue or pack art.')
    receipt_id = str(uuid4())
    grant_owned_pack(shop, pid)
    shop.setdefault('purchases', {})[receipt_id] = 6 if choice else None
    profile['stubs'] = balance - cost
    save_shop_state(state, shop)
    return shop_purchase_receipt(receipt_id, 6 if choice else 4)


def shop_revealed_card(card, quantity, *, is_new):
    pos = FIELD_NUMBER[card['display_position']]
    special = card if card.get('imported_special') else {}
    title_year = 2024 if card['uuid'] == disc_card_uuid(card['item_id']) else 2023
    return '<item %s/>' % card_attrs(
        card, type_id=0, quantity=quantity, is_new=int(is_new), position=pos,
        anim_index=0, no_sell=1, quick_sell_value=0, marketplace_best_buy=0, quantity_tab_index=0,
        legend=0, series_year=special.get('series_year') or title_year,
        series_name='Live Series' if card['series'] == 'Live' else card['series'],
        long_position=card['display_position'],
        league_logo='', series_texture_name=special.get('series_texture_name') or '',
        has_augment=0, has_matchup=0, has_rank_change=0,
        sequence=0, seq_level=0, stars=0, new_rank=card['ovr'], in_squad=0,
        **{'captain': 0, 'captained': 0, **captain_flags(card)}, is_live_set=0, set_name=special.get('set_name') or '',
        **compare_attrs(card, pos), **squad_card_text(card, pos),
    )


def shop_open(state, shop, query):
    item_id = str(shop_number(query, 'item_id'))
    opened = shop.get('opened_packs', {})
    if item_id in opened:
        return opened[item_id]
    owned = shop.get('owned_packs', {})
    if item_id not in owned:
        raise ShopRefusal('That pack is not in your inventory.')
    if owned[item_id] in choice_pack_products():
        raise ShopRefusal('Open that choice pack from the choice screen.')
    pack = owned_shop_pack(owned[item_id])
    if pack is None:
        raise ShopRefusal('That pack needs a newer version. It stays in your inventory.')
    pack_pools = shop_reward_pools(pack)
    if pack_pools is None:
        raise ShopRefusal('The local reward pool for this pack is unavailable.')
    draws = shop_draw_rewards(pack, *pack_pools)
    gained = Counter((kind, item['uuid']) for kind, item in draws)
    old_quantities = {}
    for kind in {kind for kind, _ in draws}:
        owned_rows = cards(state) if kind == 'Player' else owned_inventory_rows(kind, state)
        old_quantities.update({(kind, item['uuid']): item['quantity'] for item in owned_rows})
    rows = []
    for kind, item in draws:
        key = (kind, item['uuid'])
        previous = old_quantities.get(key, 0)
        quantity = previous + gained[key]
        if kind == 'Player':
            row = shop_revealed_card(item, quantity, is_new=not previous)
        else:
            row = inventory_item(kind, item, quantity=quantity, is_new=int(not previous),
                                 no_sell=1, quick_sell_value=0, marketplace_best_buy=0, anim_index=0,
                                 quantity_tab_index=0, set_name='', position=0, role=0,
                                 roster_player_id=0, team_id=0, rank=0, original_rank=0,
                                 series_year=0, legend=0)
        rows.append(row)
    reply = '<response><items>%s</items></response>' % ''.join(rows)
    for (kind, card_id), count in gained.items():
        if kind == 'Player':
            gains = shop.setdefault('gained_cards', {})
        else:
            gains = shop.setdefault('gained_items', {}).setdefault(kind, {})
        gains[card_id] = gains.get(card_id, 0) + count
    del owned[item_id]
    # A recent repeat returns the exact same reveal without adding ownership again.
    shop.setdefault('opened_packs', {})[item_id] = reply
    save_shop_state(state, shop)
    return reply


def choice_draft_xml(state, rounds, previous, catalogue, round_index):
    complete = round_index == len(rounds)
    response = ET.Element('response')
    draft = mini_node(response, 'draft', round_current=min(round_index + 1, len(rounds)), round_total=len(rounds),
                      picks_total=0 if complete else rounds[round_index]['picks'])
    current = ET.SubElement(draft, 'picks_current')
    awarded = ET.SubElement(draft, 'picks_previous')
    quantities = {card['item_id']: card['quantity'] for card in cards(state)}
    pending = Counter(previous)

    def add(parent, item_id, n, selected):
        quantity = quantities.get(item_id, 0)
        row = ET.fromstring(shop_revealed_card(catalogue[item_id], quantity + n, is_new=not quantity))
        row.set('pick_index', str(int(selected)))
        row.set('slot_type_name', 'Player')  # DP_DATA_PICK_CURRENT is the selected item at UI 0x6449d0.
        parent.append(row)

    if not complete:
        for item_id in rounds[round_index]['options']:
            add(current, item_id, pending[item_id], False)
    for item_id in previous:
        add(awarded, item_id, pending[item_id], True)
    return mini_xml(response)


def choice_offer_outdated(product, draft):
    """An offer that was seen stays as it was, with one exception before the first pick: a program pack was
    opened while some of its cards were not installed, and more of them are here now."""
    if product is None or not product.get('partial_pool') or 'rounds' not in draft or draft['receipts']:
        return False
    if len(draft['rounds']) != len(product['rounds']):
        return False
    installed = choice_card_catalogue(choice_pack_options(product)).keys()
    offered = [(set(saved['options']) & set(row['options']), set(row['options']) & installed)
               for saved, row in zip(draft['rounds'], product['rounds'])]
    return all(seen <= now for seen, now in offered) and any(seen < now for seen, now in offered)


def shop_choice_open(state, shop, query):
    item_id = str(shop_number(query, 'item_id'))
    drafts = shop.get('choice_drafts', {})
    product = choice_pack_products().get(shop.get('owned_packs', {}).get(item_id))
    if item_id in drafts:
        saved = drafts[item_id]
        if not choice_offer_outdated(product, saved):
            return saved['open_reply'] if 'rounds' in saved else saved['receipts'][-1]['reply']
        del drafts[item_id]         # made anew below and saved together with it
    if product is None:
        raise ShopRefusal('That choice pack is not in your inventory.')
    options = choice_pack_options(product)
    catalogue = choice_card_catalogue(options)
    partial = product.get('partial_pool', False)
    if partial:
        rounds = resolve_reward_choice_rounds(product, catalogue)
    elif not options <= catalogue.keys():
        raise ShopRefusal('Install the required card catalogue and art to open this choice pack.')
    else:
        rounds = product['rounds']
    reply = choice_draft_xml(state, rounds, [], catalogue, 0)
    draft = {'rounds': rounds, 'receipts': [], 'open_reply': reply}
    if partial:
        draft['allow_live'] = True
    shop.setdefault('choice_drafts', {})[item_id] = draft
    save_shop_state(state, shop)
    return reply


def shop_choice_submit(state, shop, query):
    item_id = str(shop_number(query, 'item_draft_pack_id'))
    round_index = shop_number(query, 'current_round')  # Native reply reader subtracts 1 from round_current.
    raw = query.get('item_pick_ids')
    if not isinstance(raw, str) or not re.fullmatch(r'[0-9]{1,10}(?:,[0-9]{1,10}){0,11}', raw):
        raise ShopRefusal('The choice pack needs a comma-separated list of selected cards.')
    picked = sorted(map(int, raw.split(',')))
    draft = shop.get('choice_drafts', {}).get(item_id)
    if draft is None:
        raise ShopRefusal('Open this choice pack before submitting picks.')
    receipts = draft['receipts']
    if round_index < len(receipts):
        receipt = receipts[round_index]
        if picked == receipt['picks']:
            return receipt['reply']
        raise ShopRefusal('Picks for that round have already been saved.')
    rounds = draft.get('rounds')
    owned = shop.get('owned_packs', {})
    if item_id not in owned or not rounds or round_index != len(receipts):
        raise ShopRefusal('Select cards for the current round of your choice pack.')
    options = rounds[round_index]['options']
    if len(picked) != rounds[round_index]['picks'] or len(set(picked)) != len(picked) or not set(picked) <= set(options):
        raise ShopRefusal('Choose the required number of distinct cards offered in this round.')
    # Retain the offer order for display. Receipt comparison accepts any ordering of the same picks.
    selected = [item for receipt in receipts for item in receipt['selected']]
    round_picks = [item for item in options if item in picked]
    selected.extend(round_picks)
    next_round = round_index + 1
    required = set(selected)
    complete = next_round == len(rounds)
    if not complete:
        required.update(rounds[next_round]['options'])
    catalogue = choice_card_catalogue(required, allow_live=draft.get('allow_live', False))
    if not required <= catalogue.keys():
        raise ShopRefusal('Install the required card catalogue and art to continue this choice pack.')
    # Both open and submit use 0xe5b0f0. At completion, 0xe5bd20 tests
    # picks_total == 0 and the completed screen draws picks_previous.
    reply = choice_draft_xml(state, rounds, selected, catalogue, next_round)
    receipts.append({'picks': picked, 'selected': round_picks, 'reply': reply})
    if complete:
        for card_id, count in Counter(selected).items():
            grant_card_copies(state, catalogue[card_id], count)
        del owned[item_id]
        shop['choice_drafts'][item_id] = {'receipts': receipts}
    else:
        draft['open_reply'] = reply
    save_shop_state(state, shop)
    return reply


def shop_reply(name, params):
    if name == 'show_shop_product.view_platform_products':
        return envelope('<response><products/><redeemables/></response>'), 'made'
    if name == 'inventory.check_for_rewards':
        return envelope('<response><items/></response>'), 'made'
    # A new player's first game puts the Open Packs screen into the game's new-player flow, where it
    # asks through arena_tutorial.*. The packs are the same ones: answered empty, the screen showed
    # no pack although one was owned.
    if name in ('inventory.view_packs', 'arena_tutorial.inventory.view_packs'):
        return envelope(shop_owned_packs(load_state().get('pack_shop', {}))), 'made'
    if name == 'inventory.quick_sell':
        return envelope(status=1, message='This inventory action is unavailable on the local server.'), 'refused'
    if not (name.startswith('show_shop_product.')
            or name in ('inventory.open_pack', 'arena_tutorial.inventory.open_pack',
                        'inventory.draft_pack_open', 'inventory.draft_pack_submit_picks')):
        return None
    try:
        query = params_of(params)
        if not isinstance(query, dict):
            raise ShopRefusal('Invalid pack request.')
        state = load_state()
        shop = state.setdefault('pack_shop', {})
        if name == 'show_shop_product.view':
            if query.get('filter') == 'STUBS':
                return envelope('<response><products/></response>'), 'made'
            if query.get('filter', 'PACKS') != 'PACKS':
                raise ShopRefusal(EARN_STUBS_TEXT)
            product_id = shop_number(query, 'filter_id') if 'filter_id' in query else 0
            inner = shop_shelf(product_id)
        elif name == 'show_shop_product.buy':
            inner = shop_buy(state, shop, query)
        elif name in ('inventory.open_pack', 'arena_tutorial.inventory.open_pack'):
            inner = shop_open(state, shop, query)
        elif name == 'inventory.draft_pack_open':
            inner = shop_choice_open(state, shop, query)
        elif name == 'inventory.draft_pack_submit_picks':
            inner = shop_choice_submit(state, shop, query)
        elif name == 'show_shop_product.purchase_complete':
            receipt_id = query.get('purchase_uuid')
            if not isinstance(receipt_id, str) or receipt_id not in shop.get('purchases', {}):
                raise ShopRefusal(EARN_STUBS_TEXT)
            inner = shop_purchase_receipt(receipt_id, shop['purchases'][receipt_id] or 4)
        elif name == 'show_shop_product.redeem_all':
            # Sign-in checks for pending platform grants. Local packs are credited during buy.
            inner = '<response><purchases/></response>'
        elif name == 'show_shop_product.redeem':
            raise ShopRefusal('Platform entitlements cannot be redeemed on the local server.')
        else:
            raise ShopRefusal('This shop request is unavailable on the local server.')
        return envelope(inner), 'made'
    except ShopRefusal as error:
        return envelope(status=1, message=escape_mini_attr(error)), 'refused'
    except OSError:
        return envelope(status=1, message='The local pack request could not be saved or read.'), 'refused'



# ---------------------------------------------------------------- Player exchanges
EXCHANGE_GROUP_ID = 720001
# Group Select has four compiled slots, each bound to the matching vector index.
EXCHANGE_GROUPS = {
    EXCHANGE_GROUP_ID: ('Players', 'EXCHANGE_PLAYERS'),
    720002: ('BATTLE ROYALE', 'EXCHANGE_BR'),
    720003: ('MY BALLPLAYER', 'EXCHANGE_BALLPLAYER'),
    720004: ('ITEMS', 'EXCHANGE_ITEMS'),
}
EXCHANGE_PAGE_SIZE = 24
EXCHANGE_DESCRIPTION = 'description_aaaa819e____'  # script hash 0xf96c6a13
EXCHANGE_SHOW_POINTS = 'show_feed_value_aaadajazg_x_'  # ItemCard visibility, script hash 0xc370616d
EXCHANGE_LIMIT_TAB = 'repeat_limit_tab_aaaa6iaa__y8'  # script hash 0x80706642
EXCHANGE_REPEAT_COUNT = 'repeats_afaaa8tty_98'  # script hash 0xea102f17


class ExchangeRule(NamedTuple):
    rarity: str
    reward_rarity: str
    points: int
    target: int
    pack_id: int
    by_ovr: bool = False
    clubs: tuple = ()   # Team Affinity: any rarity from these clubs, paid in TA instead of a pack.
    title: str = ''
    text: str = ''
    ta: int = 0

    @property
    def description(self):
        return self.text or f'Exchange {self.rarity} Players and Receive a {self.reward_rarity} Player Pack'


# Tier values and the last two targets are local. Every feed visit opens a reusable tier.
EXCHANGE_RULES = {
    720101: ExchangeRule('Common', 'Bronze', 100, 250, 510060),
    720102: ExchangeRule('Bronze', 'Silver', 150, 400, 510061),
    720103: ExchangeRule('Silver', 'Gold', 200, 550, 510062),
}
# Since schema 15 (r17): the retail goals of the three Players rows, with each card worth its
# retail exchange value by OVR (the same for every series).
RETAIL_EXCHANGE_RULES = {
    720101: ExchangeRule('Common', 'Bronze', 0, 2250, 510060, True),
    720102: ExchangeRule('Bronze', 'Silver', 0, 9000, 510061, True),
    720103: ExchangeRule('Silver', 'Gold', 0, 18000, 510062, True),
}
# Retail exchange values at the OVRs seen on the trade-in screens: 60 and below are worth 100,
# 91 and above 100,000. exchange_value interpolates the OVRs between two anchors geometrically
# (an equal ratio per OVR, as the seen values grow), rounded to the nearest Stub.
EXCHANGE_VALUE_ANCHORS = (
    (60, 100), (64, 191), (65, 233), (68, 429), (72, 997), (75, 1922), (76, 2404), (77, 3013),
    (78, 3788), (79, 4775), (81, 7655), (82, 9737), (87, 34130), (88, 44363), (89, 57909), (91, 100000),
)


def exchange_value(ovr):
    (low, low_value), *_, (high, high_value) = EXCHANGE_VALUE_ANCHORS
    if ovr <= low:
        return low_value
    if ovr >= high:
        return high_value
    for (low, low_value), (high, high_value) in zip(EXCHANGE_VALUE_ANCHORS, EXCHANGE_VALUE_ANCHORS[1:]):
        if ovr <= high:
            return round(low_value * (high_value / low_value) ** ((ovr - low) / (high - low)))


def exchange_rules():
    content = active_title_content()
    if content.schema_version < RETAIL_PATH_SCHEMA:
        return EXCHANGE_RULES
    if not content.affinity:
        return RETAIL_EXCHANGE_RULES
    return {**RETAIL_EXCHANGE_RULES, **affinity_exchange_rules(content.affinity)}


def affinity_exchange_rules(chapter):
    """The chapter's Player Exchanges I-V rows. They open from their Team Affinity program rows, not from
    Collect > Exchanges > Players, and keep their mission IDs, so saved progress and receipts carry over."""
    rules = {}
    for row in chapter['rows'].values():
        if row['evaluator'] != 'exchange':
            continue
        program = f'{AFFINITY_DIVISIONS[row["division"]]} S{chapter["season"]}: Chapter {chapter["chapter"]}'
        text = f'{row["description"]} Earn {row["ta"]:,} TA in the {program} program, once.'
        rules[row['id']] = ExchangeRule('', 'Team Affinity', 0, row['target'], 0, True, clubs=tuple(row['clubs']),
                                        title=row['name'], text=text, ta=row['ta'])
    return rules


def exchange_once_done(state, rule, mission_id):
    """A Team Affinity exchange row is one-time, as in the retail program."""
    chapter = affinity_chapter() if rule.ta else None
    row = chapter['rows'].get(mission_id) if chapter else None
    return bool(row) and not row['repeatable'] and affinity_row_cycles(
        affinity_chapter_progress(state, chapter).get('units', {}), row) == 1


def exchange_card_value(rule, card):
    return exchange_value(card['ovr']) if rule.by_ovr else rule.points


def exchange_progress(state, mission_id, rule):
    """The value already traded in towards the goal. At least one more card always finishes it, also when
    a later revision lowers the goal."""
    return min(mission_count(state.get('exchanges', {}).get('progress'), str(mission_id)), rule.target - 1)


def exchange_reward_available(rule):
    if not rule.pack_id:
        return bool(rule.ta)
    pack = SHOP_PACKS[rule.pack_id]
    return shop_picture_available(pack) and shop_reward_pools(pack) is not None


def exchange_groups():
    response = ET.Element('response')
    groups = ET.SubElement(response, 'mission_groups')
    for group_id, (name, texture) in EXCHANGE_GROUPS.items():
        mini_node(groups, 'mission_group', id=group_id, name=name, texture_name=texture)
    return mini_xml(response)


def exchange_missions(group_id):
    response = ET.Element('response')
    missions = ET.SubElement(response, 'missions')
    if group_id != EXCHANGE_GROUP_ID:
        name, _ = EXCHANGE_GROUPS[group_id]
        notice = mini_node(missions, 'mission', id=group_id, name='Nothing to exchange yet',
                           description=f'{name} exchanges are unavailable on the local server.',
                           criteria_id=0, is_complete='true', time_remaining=0, repeatable_tab=0,
                           **{EXCHANGE_LIMIT_TAB: 0, EXCHANGE_REPEAT_COUNT: 0})
        # The extras layout takes a zero-row vector and has no item preview.
        ET.SubElement(mini_node(notice, 'reward', display_index=3), 'extras')
        return mini_xml(response)
    for mission_id, rule in exchange_rules().items():
        # Team Affinity exchanges open from their program rows (affinity_chapter_goals).
        if rule.ta or not exchange_reward_available(rule):
            continue
        name = f'Exchange^n^{rule.rarity} Players for a {rule.reward_rarity} Player'
        mission = mini_node(missions, 'mission', id=mission_id, name=name, description=rule.description,
                            criteria_id=2, is_complete='false',
                            time_remaining=0, repeatable_tab=0,
                            **{EXCHANGE_LIMIT_TAB: 0, EXCHANGE_REPEAT_COUNT: 0})
        reward = mini_node(mission, 'reward', display_index=reward_item_tab())
        preview = mini_node(reward, 'item', **program_pack_fields(rule.pack_id),
                            quantity_tab_index=0, in_squad=0, has_rank_change=0)
        ET.SubElement(preview, 'item_exclusives')
        ET.SubElement(reward, 'extras')
    return mini_xml(response)


def exchange_card_number(value):
    text = str(value)
    return int(text) if re.fullmatch(r'[0-9]{1,10}', text) else 0


def regular_squad_cards(state):
    slots = saved_squads(state)
    used = {exchange_card_number(item) for item in squad_ids(state.get('squad') or default_squad(cards(state)))}
    for roster in slots.inactive_rosters():
        used.update(squad_ids(roster))
    if 'saved_squads' in state:
        used.update(squad_ids(state.get('unlocked_squad') or {}))
    return used


def exchange_protected_cards(state):
    protected = regular_squad_cards(state)

    def visit(node):
        if isinstance(node, dict):
            protected.update(exchange_card_number(slot[0]) for slot in node.get('lineup', ())
                             if isinstance(slot, (list, tuple)) and slot)
            for name in ('bench', 'starters', 'relief', 'rotation', 'bullpen'):
                protected.update(exchange_card_number(card) for card in node.get(name, ())
                                 if isinstance(card, (int, str)))
            # Showdown saves player offers alongside the assembled squad.
            for entry in node.get('draft', ()):
                if isinstance(entry, dict) and entry.get('group') != 'perk':
                    protected.update(exchange_card_number(card) for card in entry.get('offers', ()))
            for key, child in node.items():
                if key != 'unlocked_squad':
                    visit(child)
        elif isinstance(node, (tuple, list)):
            for child in node:
                visit(child)

    for key in ('mini_season', 'mini_season_parked', 'mini_season_archive', 'conquest', 'showdown'):
        visit(state.get(key))
    return protected


def event_squad_cards(state):
    """Cards in the saved Events squads. Matchmaking checks them against the inventory."""
    ids = set()
    for saved in state.get('h2h', {}).get('events', {}).values():
        squad = saved.get('squad') if isinstance(saved, dict) else None
        if isinstance(squad, dict):
            ids.update(slot[0] for slot in squad.get('lineup', ()))
            for group in ('bench', 'starters', 'relief'):
                ids.update(squad.get(group, ()))
    return ids


def exchange_spare(card, reserved=()):
    # The research collection keeps one copy of every card; with cards from the game folder a
    # player can trade any card that is not in a squad, as in the original game. A card in a saved
    # Events squad (reserved) keeps one copy too.
    return card['quantity'] - (0 if CARD_SOURCE == 'disc' and card['item_id'] not in reserved else 1)


def exchange_eligible(state, rule):
    protected = exchange_protected_cards(state)
    reserved = event_squad_cards(state)
    return {card['item_id']: card for card in cards(state)
            if (card['rarity'] == rule.rarity if rule.rarity else card.get('team_id') in rule.clubs)
            and exchange_spare(card, reserved) > 0
            and card['item_id'] not in protected and card['display_position'] in FIELD_NUMBER}


def exchange_feed(state, mission_id, page):
    rule = exchange_rules().get(mission_id)
    available = rule and exchange_reward_available(rule)
    eligible = list(exchange_eligible(state, rule).values()) if available else []
    pages = max(1, -(-len(eligible) // EXCHANGE_PAGE_SIZE))
    page = min(pages, max(1, page))
    start = (page - 1) * EXCHANGE_PAGE_SIZE
    visible = eligible[start:start + EXCHANGE_PAGE_SIZE]
    description = rule.description if rule else 'Exchange unavailable'
    target = rule.target if rule else 1
    # A finished one-time Team Affinity exchange shows as full when reopened from its program row.
    if rule and rule.ta and exchange_once_done(state, rule, mission_id):
        progress = target
    else:
        progress = exchange_progress(state, mission_id, rule) if rule else 0
    items = []
    reserved = event_squad_cards(state)
    for card in visible:
        row = ET.fromstring(shop_revealed_card(card, exchange_spare(card, reserved), is_new=False))
        row.set('feed_value', str(exchange_card_value(rule, card)))
        row.set(EXCHANGE_SHOW_POINTS, '1')
        row.set('is_feed', '0')
        items.append(row)
    response = ET.Element('response')
    feed = mini_node(response, 'feed', page=page, total_pages=pages)
    mini_node(feed, 'mission', id=mission_id, display_type=0, max_progress=target,
              current_progress=progress, description=description,
              **{EXCHANGE_DESCRIPTION: description})
    mini_node(feed, 'items', count=len(visible), total=len(eligible)).extend(items)
    reply = mini_xml(response)
    exchange = state.get('exchanges', {})
    completed = exchange.get('completed', {})
    key = str(mission_id)
    if key in completed:
        # Receipts from the one-time implementation represent one prior completion.
        exchange.setdefault('completion_counts', {}).setdefault(key, 1)
        del completed[key]
        save_state(state)
    if key in exchange.get('partial', {}):
        del exchange['partial'][key]
        save_state(state)
    return reply


def exchange_selection(query):
    ids = query.get('item_ids')
    qtys = query.get('item_qtys')
    if not isinstance(ids, str) or not isinstance(qtys, str):
        return None
    ids = ids.removesuffix(',').split(',')
    qtys = qtys.removesuffix(',').split(',')
    if not 1 <= len(ids) == len(qtys) <= 99:
        return None
    rows = sorted([exchange_card_number(i), exchange_card_number(q)] for i, q in zip(ids, qtys))
    if len({i for i, _ in rows}) != len(rows) or any(not i or not qty for i, qty in rows):
        return None
    return rows


def exchange_advance(state, mission_id, query):
    """Trade in the selected cards. True once the goal is reached: the game then says that the exchange is
    complete. As in the original game, a smaller trade keeps its value for the next one. It returns False,
    and the game shows the new progress without a message, as its script reloads the feed after every trade."""
    selection = exchange_selection(query)
    if selection is None:
        return False
    exchange = state.setdefault('exchanges', {})
    completed = exchange.setdefault('completed', {})
    key = str(mission_id)
    if key in completed:
        return selection == completed[key]
    partial = exchange.setdefault('partial', {})
    if partial.get(key) == selection:
        return False   # The same request again, before the feed was reloaded: its cards are already traded.
    rule = exchange_rules()[mission_id]
    if not exchange_reward_available(rule) or exchange_once_done(state, rule, mission_id):
        return False
    eligible = exchange_eligible(state, rule)
    reserved = event_squad_cards(state)
    if any(i not in eligible or qty > exchange_spare(eligible[i], reserved) for i, qty in selection):
        return False
    values = [exchange_card_value(rule, eligible[i]) for i, _ in selection]
    points = sum(value * qty for value, (_, qty) in zip(values, selection))
    progress = exchange_progress(state, mission_id, rule)
    # A trade may go over the goal with its last card, whichever that was. More than that is a mistake:
    # the goal would be reached even without the most valuable copy.
    if progress + points - max(values) >= rule.target:
        return False
    spent = exchange.setdefault('spent_cards', {})
    for i, qty in selection:
        card_id = eligible[i]['uuid']
        spent[card_id] = spent.get(card_id, 0) + qty
    if progress + points < rule.target:
        exchange.setdefault('progress', {})[key] = progress + points
        partial[key] = selection
        save_state(state)
        return False
    exchange.get('progress', {}).pop(key, None)
    partial.pop(key, None)
    completed[key] = selection
    counts = exchange.setdefault('completion_counts', {})
    counts[key] = counts.get(key, 0) + 1
    if rule.pack_id:
        grant_owned_pack(state.setdefault('pack_shop', {}), rule.pack_id)
    else:
        affinity_complete_rows(state, 'exchange', 'id', mission_id)
    save_state(state)
    return True


def exchange_reply(name, params):
    if name not in ('mission.view_groups', 'mission.view_group', 'mission.view_exchange', 'mission.advance'):
        return None
    q = params_of(params)
    if not isinstance(q, dict):
        return None
    if name == 'mission.view_groups' and q.get('mission_group_category') == 'exchange':
        return exchange_groups()
    if name == 'mission.view_group':
        group_id = exchange_card_number(q.get('mission_group_id'))
        if group_id in EXCHANGE_GROUPS:
            return exchange_missions(group_id)
    mission_id = exchange_card_number(q.get('mission_id'))
    if name == 'mission.view_exchange':
        return exchange_feed(load_state(), mission_id, exchange_card_number(q.get('page')))
    if name == 'mission.advance' and mission_id in exchange_rules():
        advanced = exchange_advance(load_state(), mission_id, q)
        return '<response><advancement_results state_id="%d"/></response>' % int(advanced)
    return None


# ---------------------------------------------------------------- Conquest, Batter Up 1
# v1.00 fixed sprite grid and reply readers: reports/online/proposals/conquest.md.
# Only the active positions are saved. The other 360 still occupy words on the wire.
from contextvars import ContextVar

CQ_CHALLENGE = 101  # Save migration and the legacy default selection.
CQ_MINE, CQ_EMPTY = 30, 63
CQ_GRID_SIZE = 387
# Resident native grid, 19 MSB-first masks at 0x201a570. IDs enumerate row/column.
CQ_GRID_MASKS = (
    0x08000000, 0x3fc000c6, 0x1ffff0fb, 0x3ffffefe, 0x3ffffffe, 0x7ffffffe,
    0x7ffffffc, 0x7ffffff8, 0x3ffffff8, 0x3ffffff8, 0x3ffffff8, 0x3ffffff0,
    0x0ffffff0, 0x07ffffe0, 0x00ffffe0, 0x001fffe0, 0x000bcc70, 0x00038030, 0x00018010,
)
CQ_LEVELS = ('Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend')
CQ_NO_STORY = '<response><stories/></response>'
CQ_MUTATIONS = frozenset('attack_empty reinforce move skip_phase restart update_active fight sim'.split())
CQ_CHOOSER = ContextVar('conquest_chooser_eligibility', default=False)
CQ_STEAL_PICKER = ContextVar('conquest_steal_picker', default=False)


class ConquestGoal(NamedTuple):
    id: int
    description: str
    target: int
    stubs: int
    xp: int
    pack: int
    metric: str

class ConquestRefusal(ValueError):
    pass


@lru_cache(maxsize=1)
def conquest_grid():
    positions = [(x, y) for y, mask in enumerate(CQ_GRID_MASKS) for x in range(32)
                 if mask & (1 << (31 - x))]
    grid = {position: i for i, position in enumerate(positions)}
    neighbors = {}
    for (x, y), tile in grid.items():
        left = x + (y % 2) - 1
        around = ((x-1, y), (x+1, y), (left, y-1), (left+1, y-1),
                  (left, y+1), (left+1, y+1))
        neighbors[tile] = tuple(grid[p] for p in around if p in grid)
    return neighbors


def validate_conquest_content(rows, programs, invalid, *, multi_club=False):
    if not isinstance(rows, list) or not rows:
        raise invalid('conquest.json needs authored maps')
    grid = conquest_grid()
    if len(grid) != CQ_GRID_SIZE:
        raise invalid('native Conquest grid must contain 387 hexes')
    maps = {}
    fields = {'id', 'name', 'description', 'preview_texture', 'start', 'cells', 'goals', 'program_credit'}
    for row in rows:
        expanded = multi_club and isinstance(row, dict) and 'strongholds' in row
        layout_fields = {'strongholds', 'board_revision'} if expanded else {'enemy_stronghold', 'enemy_club', 'garrison'}
        if (not content_record(row, fields | layout_fields) or not content_positive(row['id']) or row['id'] in maps):
            raise invalid('conquest.json maps need complete fields and unique positive ids')
        label = f'conquest.json map {row["id"]}'
        if not all(content_text(row[field]) for field in ('name', 'description')):
            raise invalid(f'{label} needs an XML-safe name and description')
        if not isinstance(row['preview_texture'], str) or not re.fullmatch(r'[A-Z0-9_]+', row['preview_texture']):
            raise invalid(f'{label} preview_texture needs a bare texture key')
        revision = row.get('board_revision', 1)
        if not content_positive(revision):
            raise invalid(f'{label} needs a positive board revision')
        declarations = (row['strongholds'] if expanded
                        else [[row['enemy_stronghold'], row['enemy_club'], row['garrison']]])
        if not isinstance(declarations, list) or not 1 <= len(declarations) <= len(MLB_TEAMS):
            raise invalid(f'{label} needs defending strongholds')
        strongholds, clubs = {}, set()
        for entry in declarations:
            if not isinstance(entry, list) or len(entry) != 3 or any(type(value) is not int for value in entry):
                raise invalid(f'{label} stronghold needs integer hex id, club and garrison')
            capital, club, garrison = entry
            if capital not in grid or capital in strongholds or club in clubs or not 0 <= club < len(MLB_TEAMS):
                raise invalid(f'{label} strongholds need distinct active hexes and real enemy clubs')
            if not 1 <= garrison <= 127:
                raise invalid(f'{label} garrison must fit the seven-bit fan lane')
            strongholds[capital] = (club, garrison)
            clubs.add(club)
        if not isinstance(row['cells'], list) or not row['cells']:
            raise invalid(f'{label} needs active hexes')
        cells = {}
        for cell in row['cells']:
            if not isinstance(cell, list) or len(cell) != 3 or any(type(value) is not int for value in cell):
                raise invalid(f'{label} hex needs integer id, owner and fans')
            tile, owner, fans = cell
            if tile not in grid or tile in cells:
                raise invalid(f'{label} hex ids must be distinct and between 0 and 386')
            if owner not in (CQ_MINE, CQ_EMPTY) and owner not in clubs:
                raise invalid(f'{label} hex owner must be local, neutral, or a defending club')
            low, high = (0, 0) if owner == CQ_EMPTY else (1, 127)
            if not low <= fans <= high:
                raise invalid(f'{label} hex fan count cannot be encoded')
            cells[tile] = [owner, fans]
        start = row['start']
        if (type(start) is not int or start not in cells or cells[start][0] != CQ_MINE
                or cells[start][1] < 2 or not any(n in cells and cells[n][0] != CQ_MINE for n in grid[start])):
            raise invalid(f'{label} needs an owned start with two fans and an attack target')
        if any(capital not in cells or cells[capital][0] != club
               for capital, (club, _) in strongholds.items()):
            raise invalid(f'{label} needs each enemy stronghold on a hex owned by its club')
        neighbors = {tile: tuple(n for n in grid[tile] if n in cells) for tile in sorted(cells)}
        reached, todo = {start}, [start]
        while todo:
            new = set(neighbors[todo.pop()]) - reached
            reached.update(new)
            todo.extend(new)
        if reached != cells.keys():
            raise invalid(f'{label} active hexes and capitals must be connected')

        if not isinstance(row['goals'], list) or not row['goals']:
            raise invalid(f'{label} needs numbered goals')
        goals = []
        # Since r20 stolen_fans counts the fans taken from enemy strongholds in won Steal Fans
        # games since the last restart.
        metrics = {'territories': len(cells), 'fans': len(cells) * 127, 'strongholds': 1 + len(strongholds),
                   'stolen_fans': 127}
        for goal in row['goals']:
            if (not content_record(goal, set(ConquestGoal._fields))
                    or not content_positive(goal['id']) or any(other.id == goal['id'] for other in goals)
                    or not content_text(goal['description']) or not content_positive(goal['target'])):
                raise invalid(f'{label} goals need unique ids, descriptions and positive targets')
            if (not isinstance(goal['metric'], str) or goal['metric'] not in metrics
                    or goal['target'] > metrics[goal['metric']]):
                raise invalid(f'{label} goal metric or target is unreachable')
            if (any(type(goal[key]) is not int or not 0 <= goal[key] <= 0x7fffffff
                    for key in ('stubs', 'xp', 'pack'))
                    or not any(goal[key] for key in ('stubs', 'xp', 'pack'))
                    or (goal['pack'] and goal['pack'] not in SHOP_PACKS)):
                raise invalid(f'{label} goal rewards need valid amounts and known packs')
            goals.append(ConquestGoal(**goal))
        completion = [goal for goal in goals if goal.metric == 'strongholds']
        if len(completion) != 1 or completion[0].target != metrics['strongholds']:
            raise invalid(f'{label} needs one goal for all strongholds')
        if row['program_credit'] is not None:
            validate_linked_credit(row['program_credit'], programs, invalid, label,
                                   only_program=None if multi_club else 732001)
        maps[row['id']] = dict(row, cells=cells, neighbors=neighbors, goals=tuple(goals),
                               completion=completion[0].id, strongholds=strongholds, clubs=clubs,
                               board_revision=revision)
    if CQ_CHALLENGE not in maps:
        raise invalid('conquest.json needs legacy campaign 101')
    return maps


def validate_linked_credit(link, programs, invalid, label, *, only_program=None):
    if (not content_record(link, {'program_id', 'mission_ids'}) or not content_positive(link['program_id'])
            or only_program is not None and link['program_id'] != only_program):
        target = 'WBC' if only_program == 732001 else 'an authored program'
        raise invalid(f'{label} program credit must reference {target}')
    program = programs.get(link['program_id'])
    expected = [g['mission_id'] for stage in program['stages'] for g in stage['goals']] if program else None
    if not expected or link['mission_ids'] != expected:
        name = 'WBC' if only_program == 732001 else program['name'] if program else 'authored program'
        raise invalid(f'{label} program credit must list the {name} objectives in stage order')


def conquest_maps():
    return active_title_content().conquest


@lru_cache(maxsize=1)
def conquest_legacy_wbc():
    # Revision 1 was shipped through r7. Keep the authored snapshot available
    # for any active or parked run until the user explicitly restarts it.
    return load_title_content(Path(HERE) / 'content' / TITLE_ID / 'r7').conquest[102]


@lru_cache(maxsize=1)
def conquest_legacy_opening_series():
    # Board revision 2 of map 102 was shipped from r8 through r19. Runs saved on it
    # keep that board and its goals until the user restarts the map.
    return load_title_content(Path(HERE) / 'content' / TITLE_ID / 'r19').conquest[102]


def conquest_map(run):
    key = run['challenge_id']
    revision = run.get('board_revision', 1)
    board = conquest_maps().get(key)
    if board is not None and revision == board['board_revision']:
        return board
    if key == 102 and revision == 1:
        return conquest_legacy_wbc()
    if key == 102 and revision == 2:
        return conquest_legacy_opening_series()
    raise ConquestRefusal('This Conquest save has an unsupported board revision.')


def conquest_neighbors(run):
    return conquest_map(run)['neighbors']


def conquest_capitals(run):
    board = conquest_map(run)
    return board['start'], *board['strongholds']


def conquest_fresh(state=None, challenge_id=CQ_CHALLENGE, *, prior_claims=()):
    board = conquest_maps()[challenge_id]
    cells = {str(tile): owner_fans.copy() for tile, owner_fans in board['cells'].items()}
    run = dict(challenge_id=challenge_id, board_revision=board['board_revision'],
               cells=cells, turn=1, phase=0, pool=0, revision=0, shown=-1,
               last=None, pending=None, receipts={}, latest=None)
    conquest_init_campaign(run, prior_claims)
    conquest_progress({} if state is None else state, run)
    return run


def conquest_init_campaign(run, prior_claims=()):
    run.update(version=3, cycle=1, claimed=list(prior_claims), seed=uuid4().int >> 64,
               completed=False, progress={}, prior_claims=list(prior_claims),
               notices=[], presented=[], last_cpu=None)


def conquest_check(run):
    board = conquest_map(run)
    if (run['version'] not in (1, 2, 3)
            or run['phase'] not in (0, 3, 4, 5, 8) or run['turn'] < 1
            or not 0 <= run['pool'] <= 127 or set(run['cells']) != {str(i) for i in board['cells']}):
        raise ConquestRefusal('This Conquest save has an unsupported board.')
    for tile, (owner, fans) in run['cells'].items():
        # An enemy stronghold can retain just its separately encoded garrison.
        floor = 0 if owner == CQ_EMPTY or conquest_garrison(run, int(tile), owner) else 1
        if (type(owner) is not int or (owner not in (CQ_MINE, CQ_EMPTY) and owner not in board['clubs'])
                or type(fans) is not int
                or not floor <= fans <= 127 or (owner == CQ_EMPTY and fans != 0)):
            raise ConquestRefusal('This Conquest territory has an invalid fan count or owner.')
    if run['version'] >= 2 and not isinstance(run['seed'], int):
        raise ConquestRefusal('This Conquest campaign has an invalid turn seed.')
    if run['version'] == 3 and (
            not content_positive(run['cycle']) or not isinstance(run['claimed'], list)
            or any(type(goal) is not int or goal not in {row.id for row in board['goals']}
                   for goal in run['claimed'])):
        raise ConquestRefusal('This Conquest campaign has invalid reward claims.')


def conquest_number(query, key):
    raw = str(query.get(key, ''))
    if not re.fullmatch(r'(?:0|[1-9][0-9]{0,8})', raw):
        raise ConquestRefusal('The Conquest request contains an invalid number.')
    return int(raw)


def conquest_cell(run, tile):
    board = conquest_map(run)
    if tile not in board['cells']:
        name = board['name'].removesuffix(' (local)')
        raise ConquestRefusal(f'That territory is outside the {name} map.')
    return run['cells'][str(tile)]


def conquest_component(run, source):
    if conquest_cell(run, source)[0] != CQ_MINE:
        return set()
    reached, todo = {source}, [source]
    while todo:
        for tile in conquest_neighbors(run)[todo.pop()]:
            if tile not in reached and conquest_cell(run, tile)[0] == CQ_MINE:
                reached.add(tile)
                todo.append(tile)
    return reached


def conquest_reconcile_completion(run, claims):
    """Derive completion from the board without altering payouts."""
    capitals = conquest_capitals(run)
    goal = conquest_map(run)['completion']
    caps = sum(conquest_cell(run, tile)[0] == CQ_MINE for tile in capitals)
    won = caps == len(capitals)
    changed = run.get('completed') != won or run['progress'].get(str(goal)) != caps
    run['completed'] = won
    run['progress'][str(goal)] = caps
    if won or run['phase'] == 8:
        phase = 8 if won else 0
        if phase != run['phase'] or run['pool'] != 0:
            run.update(phase=phase, pool=0, last=None)
            changed = True
    if not won:
        for key in ('notices', 'presented'):
            if goal in run[key]:
                run[key] = [notice for notice in run[key] if notice != goal]
                changed = True
        if goal in claims and goal not in run['prior_claims']:
            run['prior_claims'].append(goal)
            changed = True
    return changed


def settle_linked_program_goal(state, link):
    if link is None:
        return
    content = active_title_content()
    program = content.programs.get(link['program_id'])
    if program is None:
        return
    saved = authored_program_state(state.setdefault('profile', {}), program)
    _, current = authored_program_status(program, saved, content.missions)
    if current == len(program['stages']):
        current, saved = 0, {}
    units = saved.get('units')
    candidates = {goal['mission_id'] for goal in program['stages'][current]['goals']}
    for mid in link['mission_ids']:
        if mid not in candidates:
            continue
        target = content.missions[mid]['target']
        if mission_count(units, str(mid)) < target:
            settle_authored_programs(state, {str(mid): target}, program_id=program['id'])
            return


def conquest_progress(state, run):
    owned = [fans for owner, fans in run['cells'].values() if owner == CQ_MINE]
    profile = state.setdefault('profile', {})
    board = conquest_map(run)
    claims = run['claimed']
    conquest_reconcile_completion(run, claims)
    metrics = {'territories': len(owned), 'fans': sum(owned),
               'strongholds': run['progress'][str(board['completion'])],
               'stolen_fans': sum(receipt.get('stolen', 0) for receipt in run['receipts'].values()
                                  if receipt.get('cycle') == run.get('cycle'))}
    for goal in board['goals']:
        key = str(goal.id)
        value = max(run['progress'].get(key, 0), min(goal.target, metrics[goal.metric]))
        run['progress'][key] = value
        if value < goal.target or goal.id in claims:
            continue
        if goal.xp:
            xp = profile.get('xp', 0)
            added = max(0, min(goal.xp, 0xffffffff - xp))
            profile['xp'] = xp + added
            profile['pending_xp'] = profile.get('pending_xp', 0) + added
        if goal.stubs:
            profile['stubs'] = profile.get('stubs', 0) + goal.stubs
        if goal.pack:
            grant_owned_pack(state.setdefault('pack_shop', {}), goal.pack)
        if goal.id == board['completion']:
            settle_linked_program_goal(state, board['program_credit'])
        claims.append(goal.id)
        run['notices'].append(goal.id)
    if {goal.id for goal in board['goals']} <= set(claims):
        # Every goal on the map is claimed: the chapter Conquest rows for this map count once.
        affinity_complete_rows(state, 'conquest', 'map_id', run['challenge_id'])


def conquest_goal(parent, run, rule, number):
    value = run['progress'][str(rule.id)]
    already_paid = rule.id in run['prior_claims']
    text = rule.description
    if already_paid:
        text += ' Reward already claimed.'
    goal = mini_node(parent, 'goal', id=rule.id, number=number, description=text,
                     complete=int(value == rule.target), is_repeatable=0, display_index=0, has_progress=1,
                     progress_cur=value, progress_max=rule.target, stubs_amount=0 if already_paid else rule.stubs,
                     xp_amount=0 if already_paid else rule.xp, item_id=0)
    mini_node(goal, 'item', id=0, type_id=0, rarity_id=0, rank=0, name='', texture_name='')


def conquest_chooser(*runs):
    response = ET.Element('response')
    group = mini_node(response, 'challenges', auto_load=-1)
    for run in runs:
        board = conquest_map(run)
        preview = board['preview_texture']
        row = mini_node(group, 'challenge', id=board['id'], name=board['name'],
                        description=board['description'],
                        preview_texture=preview if board['id'] == CQ_CHALLENGE else authored_texture(preview),
                        requires_szn=0, timed=0, time_text='')
        count = sum(run['progress'][str(goal.id)] == goal.target for goal in board['goals'])
        goals = mini_node(row, 'goals', num_complete=count)
        for number, rule in enumerate(board['goals'], 1):
            conquest_goal(goals, run, rule, number)
    return mini_xml(response)


def conquest_move_targets(run, source):
    # The Move dialog increments the displayed destination total only below 99 (0x4e4158).
    return sorted(i for i in conquest_component(run, source) if i != source and conquest_cell(run, i)[1] < 99)


def conquest_move_sources(run):
    return [i for i in conquest_neighbors(run) if conquest_cell(run, i)[0] == CQ_MINE and conquest_cell(run, i)[1] >= 2
            and conquest_move_targets(run, i)]


def conquest_start_hex(run):
    board = conquest_map(run)
    start = board['start']
    if run['phase'] == 5:
        return max(conquest_move_sources(run), key=lambda i: conquest_cell(run, i)[1], default=start)
    if run['phase'] != 0:
        return start
    # ArenaQuest_GenSelList (0xe06d7a) arms a friendly stack first; only its
    # neighbors can then reach challenge_team_view. START_HEX positions the cursor.
    selected = start
    best = (False, 0, False)
    for tile, adjacent in conquest_neighbors(run).items():
        owner, fans = conquest_cell(run, tile)
        if owner != CQ_MINE or fans < 2:
            continue
        owners = {conquest_cell(run, other)[0] for other in adjacent}
        if not owners - {CQ_MINE}:
            continue
        rank = (bool(board['clubs'] & owners), fans, tile == start)
        if rank > best:
            selected, best = tile, rank
    return selected


def conquest_garrison(run, tile, owner):
    defender, fans = conquest_map(run)['strongholds'].get(tile, (None, 0))
    return fans if owner == defender else 0


def conquest_board(run):
    board = conquest_map(run)
    start, *enemy_capitals = conquest_capitals(run)
    capitals = {start, *enemy_capitals}
    words = [CQ_EMPTY << 14] * CQ_GRID_SIZE
    count = fans = 0
    for tile in conquest_neighbors(run):
        owner, mobile = conquest_cell(run, tile)
        cap = tile in capitals
        garrison = conquest_garrison(run, tile, owner)
        words[tile] = (1 << 21) | (int(cap) << 20) | (owner << 14) | (mobile << 7) | garrison
        if owner == CQ_MINE:
            count += 1
            fans += mobile
    response = ET.Element('response')
    group = mini_node(response, 'quests')
    q = mini_node(group, 'quest', chal_id=run['challenge_id'], turn=run['turn'], phase=run['phase'],
                  start_hex=conquest_start_hex(run),
                  cap_tally=count, fan_tally=fans, skip=0, get_story=0, reinforce=run['pool'],
                  reinforcements=run['pool'], team_lookup=','.join(map(str, range(31))),
                  bits=','.join(map(str, words)))
    q.set('cq___a_a_d_pyxl4', board['name'])  # hidden-reward title slot, hash 9a0c337a
    mini_node(mini_node(group, 'container', empty=1), 'hash', terr_id_them=enemy_capitals[0],
              terr_id_me=start, difficulty=0, difficulty_name='Rookie')
    teams = mini_node(group, 'teams')
    for i in range(31):
        mini_node(teams, 'team', team_id=DD_TEAM_ID if i == CQ_MINE else i)
    goals = mini_node(group, 'completed_goals')
    for number, rule in enumerate(board['goals'], 1):
        if rule.id in run['notices']:
            conquest_goal(goals, run, rule, number)
    return mini_xml(response)


def conquest_connected(ids, tag):
    response = ET.Element('response')
    group = mini_node(response, 'connected')
    for tile in sorted(ids):
        mini_node(group, tag, id=tile)
    return mini_xml(response)


def conquest_matchup():
    response = ET.Element('response')
    row = mini_node(response, 'challenge', bar_pos=4, cq________a_6cvl='Local matchup')
    # Local difficulty policy: offer every named level, including Rookie.
    for name in CQ_LEVELS:
        mini_node(row, 'skill_level', name=name, locked=0)
    return mini_xml(response)


def conquest_steal_award(run, tile, skill):
    owner, mobile = conquest_cell(run, tile)
    if run['phase'] != 3 or not conquest_garrison(run, tile, owner):
        return 0
    # Rookie through Legend offer 1..5M. Leave the permanent garrison and
    # sufficient space in the next Reinforce pool for its normal growth.
    return min(skill + 1, mobile, 127 - conquest_growth(run, CQ_MINE))


def conquest_opponent(run, source, target):
    if source == -1:
        if not conquest_steal_award(run, target, 0):
            raise ConquestRefusal('Choose an enemy stronghold with available fans in the Steal Fans phase.')
        return conquest_cell(run, target)[0]
    _, dst = conquest_edge(run, source, target)
    clubs = conquest_map(run)['clubs']
    if dst[0] not in clubs:
        if len(clubs) == 1:
            city = MLB_TEAMS[next(iter(clubs))][1]
            raise ConquestRefusal(f'Select a territory occupied by {city}.')
        raise ConquestRefusal('Select a territory occupied by an enemy club.')
    return dst[0]


def conquest_steal_target(run, club):
    for tile, (defender, _) in conquest_map(run)['strongholds'].items():
        if defender == club and conquest_steal_award(run, tile, 0):
            return tile
    return None


def conquest_steal_teams(run):
    response = ET.Element('response')
    teams = mini_node(mini_node(response, 'steal_fans'), 'teams')
    for tile, (club, garrison) in conquest_map(run)['strongholds'].items():
        owner, mobile = conquest_cell(run, tile)
        if owner != club:
            continue
        _, city, name = MLB_TEAMS[owner]
        team = mini_node(teams, 'team', team_id=owner, team_name=f'{city} {name}', aux=mobile + garrison)
        # Keep a defending team listed even when its last fan is the garrison.
        for skill, label in enumerate(CQ_LEVELS):
            mini_node(team, 'skill', skill_name=label, value=conquest_steal_award(run, tile, skill), terr_id=tile)
    return mini_xml(response)


def conquest_options():
    # ARENACONQ requires the two text attributes before setup proceeds. The
    # client applies the selected dialog row + 4 to BOTH gameplay settings
    # (0x9dde59, 0xb7391e/32). The row is only sent later, with fight.
    response = ET.Element('response')
    mini_node(response, 'game_options', innings=3, hitting_difficulty='Rookie', pitching_difficulty='Rookie',
              guess_pitch='Off', quick_counts='Off', strike_zone='On', hot_zones='Off', balks='Off',
              umpire_accuracy='Perfect', umpire_close_plays='Perfect', ejections='Off', injuries='Off',
              presentation_mode='Broadcast', extra_innings_runner='On')
    return mini_xml(response)


def conquest_ack(run):
    return f'<response><quest_ack revision="{run["revision"]}"/></response>'


def conquest_edge(run, a, d):
    src, dst = conquest_cell(run, a), conquest_cell(run, d)
    if (run['phase'] != 0 or d not in conquest_neighbors(run)[a] or src[0] != CQ_MINE or src[1] < 2):
        raise ConquestRefusal('Select an owned territory with at least two fans and an adjacent target.')
    return src, dst


def conquest_growth(run, owner):
    return max(1, sum(cell[0] == owner for cell in run['cells'].values()) // 3)


def conquest_cpu_turn(run):
    """Resolve one CPU attack, grow fans, then redeploy to a frontier."""
    board = conquest_map(run)
    capitals = conquest_capitals(run)
    result = dict(turn=run['turn'], attack=None, reinforcements=[], move=None)
    run['last_cpu'] = result
    active = [(tile, club) for tile, (club, _) in board['strongholds'].items()
              if conquest_cell(run, tile)[0] == club]
    if not active:
        return
    # The native story applies one attack. Let a different surviving club act
    # each turn and keep rival clubs from taking each other's strongholds.
    capital, club = active[(run['turn'] - 1) % len(active)]
    rng = random.Random(f"{run['seed']}:{run['turn']}:{MLB_TEAMS[club][2].lower()}")
    neighbors = conquest_neighbors(run)
    cells = {tile: conquest_cell(run, tile) for tile in neighbors}

    def enemy_neighbors(tile):
        return sum(cells[n][0] == CQ_MINE for n in neighbors[tile])

    attacks = []
    for a, (owner, fans) in cells.items():
        if owner != club or fans <= 1:
            continue
        for d in neighbors[a]:
            defender, strength = cells[d]
            # The human stronghold defense prompt has no confirmed wire sequence.
            if defender not in (CQ_MINE, CQ_EMPTY) or d in capitals:
                continue
            priority = 2 if defender == CQ_MINE and fans - 1 > strength else int(defender == CQ_EMPTY)
            attacks.append((priority, enemy_neighbors(d), fans-1-strength, rng.random(), a, d))
    if attacks:
        *_, a, d = max(attacks)
        src, dst = cells[a], cells[d]
        attackers, defenders = src[1] - 1, dst[1]
        # Each duel removes one fan. The larger remaining force has better odds.
        while attackers and defenders:
            if rng.randrange(attackers + defenders) < attackers:
                defenders -= 1
            else:
                attackers -= 1
        src[1] = 1
        if attackers:
            dst[:] = [club, attackers]
        else:
            dst[1] = defenders
        result['attack'] = dict(att_hex_id=a, def_hex_id=d, att_hex_result=1,
                                def_hex_result=dst[1], def_owner_res=dst[0])

    owned = [i for i in cells if cells[i][0] == club]
    available = conquest_growth(run, club)
    for tile in sorted(owned, key=lambda i: (i != capital, -enemy_neighbors(i), i)):
        amount = min(127 - cells[tile][1], available)
        if amount:
            cells[tile][1] += amount
            result['reinforcements'].append([tile, amount])
            available -= amount
        if not available:
            break

    moves = []
    for a in owned:
        if cells[a][1] < 2:
            continue
        for d in neighbors[a]:
            if cells[d][0] != club or cells[d][1] == 127 or d == capital:
                continue
            frontier = sum(cells[n][0] != club for n in neighbors[d])
            if frontier and (a == capital or enemy_neighbors(d) > enemy_neighbors(a)):
                moves.append((enemy_neighbors(d), frontier, rng.random(), a, d))
    if moves:
        *_, a, d = max(moves)
        amount = min(cells[a][1] - 1, 127 - cells[d][1])
        cells[a][1] -= amount
        cells[d][1] += amount
        result['move'] = [a, d, amount]


def conquest_cpu_story(run):
    turn = run['last_cpu']
    if not turn or not turn['attack']:
        return CQ_NO_STORY
    response = ET.Element('response')
    # ApplyStory writes absolute populations. A later reinforcement or friendly
    # move this turn may have changed either endpoint after the CPU battle.
    story = turn['attack'].copy()
    if story['def_hex_id'] not in conquest_neighbors(run).get(story['att_hex_id'], ()):
        raise ConquestRefusal('The saved Conquest story has invalid hexes.')
    story['att_hex_result'] = conquest_cell(run, story['att_hex_id'])[1]
    story['def_owner_res'], story['def_hex_result'] = conquest_cell(run, story['def_hex_id'])
    mini_node(mini_node(response, 'stories'), 'story', **story)
    return mini_xml(response)


def conquest_mutate(state, run, service, query):
    fields = {'attack_empty': ('hex_id_from', 'hex_id_to'), 'reinforce': ('terr_id', 'amount'),
              'move': ('terr_from_id', 'terr_to_id', 'amount'),
              'sim': ('attacker_id', 'defender_id', 'attacker_score', 'defender_score')}
    values = [conquest_number(query, k) for k in fields.get(service, ())]
    last = [service, *values]
    story = service in ('attack_empty', 'skip_phase', 'sim')
    repeated = run['last'] == last
    # A board refresh arms the next skip. For move/reinforce, the eligibility query
    # for the next selection arms another identical allocation.
    if repeated and (service != 'skip_phase' or run['shown'] != run['revision']):
        if service == 'skip_phase' and run['phase'] == 0:
            return conquest_cpu_story(run)
        return CQ_NO_STORY if story else conquest_ack(run)
    pending = run['pending']
    if service != 'restart' and pending and (pending.get('options') or pending.get('uuid') or pending.get('upload')):
        raise ConquestRefusal('Finish the pending Conquest game or restart the map.')
    if service == 'restart':
        fresh = conquest_fresh(state, run['challenge_id'])
        fresh.update(revision=run['revision'], receipts=run['receipts'], latest=run['latest'], cycle=run['cycle'] + 1)
        state['conquest'] = run = fresh
    elif service == 'skip_phase':
        old = run['phase']
        if old == 8:
            return CQ_NO_STORY
        run['phase'] = {0:3, 3:4, 4:5, 5:0}[old]
        if old == 3:
            run['pool'] = conquest_growth(run, CQ_MINE)
        else:
            run['pool'] = 0
        if old == 5:
            conquest_cpu_turn(run)
            run['turn'] += 1
    elif service == 'attack_empty':
        src, dst = conquest_edge(run, *values)
        if dst[0] != CQ_EMPTY:
            raise ConquestRefusal('This territory is occupied.')
        dst[:] = [CQ_MINE, src[1]-1]
        src[1] = 1
    elif service == 'sim':
        a, d, attackers, defenders = values
        src, dst = conquest_edge(run, a, d)
        if (d in conquest_capitals(run) or dst[0] not in conquest_map(run)['clubs'] or
                not pending or (pending['from'], pending['to'], pending['revision']) != (a, d, run['revision']) or
                attackers >= src[1] or defenders > dst[1] or bool(attackers) == bool(defenders)):
            raise ConquestRefusal('The simulation must match the selected ordinary territory and its available fans.')
        # 0xe09126/38 sends survivors; 0xe09365-a7 leaves one fan at the source.
        # The client has already animated the player battle, so do not replay it as a CPU story.
        src[1] = 1
        if defenders:
            dst[1] = defenders
        else:
            dst[:] = [CQ_MINE, attackers]
    elif service == 'reinforce':
        tile, amount = values
        dst = conquest_cell(run, tile)
        if (run['phase'] != 4 or tile not in conquest_component(run, conquest_map(run)['start'])
                or not 1 <= amount <= min(run['pool'], 127-dst[1])):
            raise ConquestRefusal('This territory cannot receive that many reinforcements.')
        dst[1] += amount
        run['pool'] -= amount
    else:  # move
        a, d, amount = values
        src, dst = conquest_cell(run, a), conquest_cell(run, d)
        if (run['phase'] != 5 or a == d or d not in conquest_component(run, a)
                or not 1 <= amount <= min(src[1]-1, 99-dst[1])):
            raise ConquestRefusal('Move fans between connected, owned territories and leave one behind.')
        src[1] -= amount
        dst[1] += amount
    run['pending'] = None
    run['revision'] += 1
    run['last'] = last
    conquest_progress(state, run)
    save_state(state)
    if service == 'skip_phase' and run['phase'] == 0:
        return conquest_cpu_story(run)
    return CQ_NO_STORY if story else conquest_ack(run)


def conquest_settle(state, run):
    battle = run['pending']
    saved = battle.get('upload')
    if not (saved and battle.get('uuid')):
        return
    record = saved['record']
    if record['uuid'] != battle['uuid'] or record.get('conquest_challenge_id') != run['challenge_id']:
        raise ConquestRefusal('The result does not match the selected Conquest game.')
    club = conquest_opponent(run, battle['from'], battle['to'])
    if record['ids'] != {'home': club, 'away': DD_TEAM_ID}:
        raise ConquestRefusal('The report clubs do not match the selected Conquest game.')
    dst = conquest_cell(run, battle['to'])
    if battle['revision'] != run['revision']:
        raise ConquestRefusal('The Conquest board changed before the game finished.')
    clear_parallel_xp_result(state)
    stolen = 0
    if record['outcome'] == 'FINISHED':
        won = record['totals']['away']['runs'] > record['totals']['home']['runs']
        if battle['from'] == -1:
            if won:
                stolen = conquest_steal_award(run, battle['to'], battle['skill_level'])
                dst[1] -= stolen
            run['pool'] = conquest_growth(run, CQ_MINE) + stolen
            run['phase'] = 4
        else:
            src = conquest_cell(run, battle['from'])
            if won:
                dst[:] = [CQ_MINE, src[1]-1]
            src[1] = 1
        profile = state.setdefault('profile', {})
        profile['games'] = profile.get('games', 0) + 1
        profile['stubs'] = profile.get('stubs', 0) + STUBS_PER_GAME
        clubs = saved.get('affinity_clubs')
        if clubs is None:  # Battle staged before the affinity patch.
            clubs = affinity_upload_clubs(state, record)
        units = saved.pop('affinity_units', {})
        pxp_cards = saved.pop('pxp_cards', ())
        pxp_squad = saved.pop('pxp_squad', ())
        if pxp_cards and pxp_squad:
            lines = {'away': {'cards': dict(pxp_cards)}}
            pxp = settle_batting_pxp(state, {**record, 'stats': lines}, won, saved['digest'],
                                     card_ids=pxp_squad)
            for key, amount in affinity_game_units(state, record, pxp=pxp).items():
                units[key] = units.get(key, 0) + amount
        # The upload names the difficulty; a report saved before r20 falls back to the chosen skill level.
        skill = record.get('difficulty')
        affinity_record_game(state, saved['digest'], clubs, won, units,
                             battle.get('skill_level') if skill is None else skill)
        settle_game_missions(state, saved.pop('mission_credits', {}))
    conquest_progress(state, run)
    run['receipts'][saved['digest']] = dict(uuid=battle['uuid'], source=battle['from'],
                                            target=battle['to'], turn=run['turn'], skill_level=battle.get('skill_level', 0),
                                            cycle=run['cycle'], outcome=record['outcome'], stolen=stolen,
                                            home=record['totals']['home']['runs'], away=record['totals']['away']['runs'])
    run['latest'] = saved
    run['pending'] = None
    run['last'] = None
    run['revision'] += 1


def conquest_upload(state, run, data):
    record = decode_summary_record(data, include_stats=True)
    if record.get('conquest_challenge_id') != run['challenge_id']:
        raise ConquestRefusal('This Conquest upload does not identify the selected campaign.')
    digest = hashlib.sha256(data).hexdigest()
    if digest in run['receipts']:
        return conquest_ack(run)
    battle = run['pending']
    if not battle or not (battle.get('options') or battle.get('uuid')):
        raise ConquestRefusal('No matching Conquest game has started.')
    if battle.get('upload'):
        if battle['upload']['digest'] != digest:
            raise ConquestRefusal('A different result is already waiting for this Conquest fight.')
        return conquest_ack(run)
    target = battle['to']
    if battle['from'] == -1 and target is None:
        # Steal Fans can send options first, then upload before fight. In that
        # ordering only the defending club in the report identifies the target.
        target = conquest_steal_target(run, record['ids']['home'])
    if target is None:
        raise ConquestRefusal('This report does not name an eligible Conquest opponent.')
    club = conquest_opponent(run, battle['from'], target)
    if (not isinstance(record['uuid'], str) or not 0 < len(record['uuid']) <= 128
            or record['scheduled'] != 3 or record['sub_mode'] != 8 or record['game_type'] != 'ARENA'
            or record['ids'] != {'home': club, 'away': DD_TEAM_ID}
            or record['players']['away'] != ACCOUNT_ID or record['players']['home'] == ACCOUNT_ID
            or record['outcome'] not in ('FINISHED', 'QUIT', 'QUIT_ON')
            or (record['outcome'] == 'FINISHED' and record['totals']['home']['runs'] == record['totals']['away']['runs'])):
        city = MLB_TEAMS[club][1]
        raise ConquestRefusal(f'This report does not match a three-inning Conquest game at {city}.')
    teams = summary_teams(record, summary_local_team(state))
    try:
        innings, scores, errors = decode_line_score(record, teams)
    except ValueError:  # Same aggregate-score fallback as Mini Seasons.
        innings, scores, errors = (3 if record['outcome'] == 'FINISHED' else 0), {}, {}
    card_ids = match_stat_card_ids(state, record)  # Before affinity consumes the setup roster.
    credits = mission_game_credits(state, record, record['totals']['away']['runs'] > record['totals']['home']['runs'],
                                   card_ids=card_ids)
    units = affinity_game_units(state, record, card_ids=card_ids)
    record.pop('log')
    stats = record.pop('stats')
    battle['to'] = target
    battle['upload'] = dict(record=record, teams=teams, innings=innings, scores=scores, errors=errors,
                            digest=digest, created_at=int(time.time()))
    if record['outcome'] == 'FINISHED':
        if stats and card_ids:
            # A fight request may arrive later. Keep local lines and the match
            # squad through the save, with numeric IDs preserved as pairs.
            battle['upload'].update(pxp_cards=list(stats['away']['cards'].items()), pxp_squad=list(card_ids))
        battle['upload']['affinity_clubs'] = affinity_upload_clubs(state, record)
        if credits:
            battle['upload']['mission_credits'] = credits
        if units:
            battle['upload']['affinity_units'] = units
    conquest_settle(state, run)
    save_state(state)
    return conquest_ack(run)


def conquest_service(state, run, service, query):
    if service == 'view':
        pending = run['pending']
        cancelled = pending and pending.get('options') and not (pending.get('uuid') or pending.get('upload'))
        if cancelled:
            run['pending'] = None
        if cancelled or run['shown'] != run['revision'] or run['presented'] != run['notices']:
            run['shown'] = run['revision']
            run['presented'] = list(run['notices'])
            save_state(state)
        return conquest_board(run)
    if service in ('skip_phase','attack_empty','reinforce','move','restart','sim'):
        return conquest_mutate(state, run, service, query)
    if service == 'steal_fans_view':
        return conquest_steal_teams(run)
    if service == 'get_connected_capital':
        ids = conquest_component(run, conquest_map(run)['start'])
        if run['pool'] and run['last'] and run['last'][0] == 'reinforce':
            run['last'] = None
            save_state(state)
        return conquest_connected((i for i in ids if conquest_cell(run, i)[1] < 127), 'con')
    if service == 'get_connected_terr':
        a = conquest_number(query, 'terr_id')
        ids = conquest_move_targets(run, a) if a in conquest_move_sources(run) else []
        if ids and run['last'] and run['last'][0] == 'move':
            run['last'] = None
            save_state(state)
        return conquest_connected(ids, 'con')
    if service == 'move_fans_sources':
        return conquest_connected(conquest_move_sources(run), 'owned')
    if service == 'challenge_team_view':
        a = -1 if str(query.get('terr_id_from')) == '-1' else conquest_number(query, 'terr_id_from')
        d = conquest_number(query, 'terr_id_to')
        conquest_opponent(run, a, d)
        battle = run['pending']
        if not battle or (battle['from'],battle['to']) != (a,d):
            if battle and (battle.get('options') or battle.get('uuid') or battle.get('upload')):
                raise ConquestRefusal('A different Conquest game is already pending.')
            run['pending'] = {'from':a,'to':d,'revision':run['revision']}
            save_state(state)
        return conquest_matchup()
    if service == 'fight':
        a = -1 if str(query.get('terr_from')) == '-1' else conquest_number(query, 'terr_from')
        d = conquest_number(query, 'terr_id')
        key = query.get('uuid')
        skill = conquest_number(query, 'skill_level')
        if (not isinstance(key,str) or not 0 < len(key) <= 128 or
                conquest_number(query,'action') != 1 or skill >= len(CQ_LEVELS)):
            raise ConquestRefusal('Select an available Conquest difficulty and matchup.')
        battle = run['pending']
        if not battle and any((r['uuid'], r['source'], r['target']) == (key, a, d)
                              for r in run['receipts'].values()):
            return conquest_ack(run)
        if (battle and battle.get('uuid') not in (None, key) and not battle.get('upload')
                and battle['from'] == a and battle['to'] in (None, d)):
            # The bound game never delivered an accepted result (a crash, a quit, or a refused
            # upload), so nothing was settled for it: a new game for the same matchup replaces it.
            battle.pop('uuid', None)
            battle.pop('skill_level', None)
        if (not battle or battle['from'] != a or battle['to'] not in (None, d)
                or battle.get('uuid', key) != key):
            raise ConquestRefusal('Select the Conquest matchup before starting the game.')
        conquest_opponent(run, a, d)
        if battle.get('skill_level', skill) != skill:
            raise ConquestRefusal('This game already has a different difficulty.')
        battle.update(to=d, uuid=key, skill_level=skill)
        conquest_settle(state, run)
        save_state(state)
        return conquest_ack(run)
    if service in ('def_cards', 'def_pick'):
        if len(conquest_map(run)['clubs']) == 1:
            raise ConquestRefusal('Defender assignments are unavailable on this single-stronghold map.')
        raise ConquestRefusal('Defender assignments are unavailable on this local map.')
    name = conquest_map(run)['name'].removesuffix(' (local)')
    raise ConquestRefusal(f'This action is unavailable in the local {name} campaign.')


def conquest_legacy_claims(state):
    old = state.setdefault('profile', {}).pop('conquest_batter_up_1_claims', [])
    allowed = {goal.id for goal in conquest_maps()[CQ_CHALLENGE]['goals']}
    return [goal for goal in old if type(goal) is int and goal in allowed]


def conquest_upgrade(state, run):
    if run['version'] == 3:
        return False
    # The legacy account only tracked lifetime claims for 101. Conservatively
    # attach them to this campaign until its first explicit restart.
    prior = conquest_legacy_claims(state)
    if run['version'] == 1:
        conquest_init_campaign(run, prior)
        conquest_progress(state, run)
    else:
        claims = list(dict.fromkeys([*run['prior_claims'], *prior]))
        run.update(version=3, cycle=1, claimed=claims)
        conquest_reconcile_completion(run, claims)
    for saved in (run.get('latest'), (run.get('pending') or {}).get('upload')):
        if saved:
            # This attachment was already validated against the only legacy map.
            saved['record'].setdefault('conquest_challenge_id', CQ_CHALLENGE)
    return True


def conquest_selection(state, service, query):
    active = state.get('conquest')
    current_id = active['challenge_id'] if active else CQ_CHALLENGE
    wanted = conquest_number(query, 'challenge_id') if 'challenge_id' in query else 0
    wanted = wanted or current_id  # Uninitialized v1.00 chooser can send 0.
    if wanted not in conquest_maps():
        raise ConquestRefusal('That Conquest campaign is unavailable.')
    changed = False
    if active is None:
        active = state['conquest'] = conquest_fresh(state, prior_claims=conquest_legacy_claims(state))
        changed = True
    conquest_check(active)
    changed = conquest_upgrade(state, active) or changed
    parked = state.get('conquest_inactive', {})
    if service == 'update_active':
        if wanted != active['challenge_id']:
            target = parked.get(str(wanted))
            if target is None:
                target = conquest_fresh(state, wanted)
            conquest_check(target)
            conquest_upgrade(state, target)
            parked[str(active['challenge_id'])] = active
            parked.pop(str(wanted), None)
            state['conquest_inactive'] = parked
            active = state['conquest'] = target
            changed = True
        if changed:
            save_state(state)
        return conquest_ack(active)
    if service == 'view':
        changed = conquest_reconcile_completion(active, active['claimed']) or changed
        if changed:
            save_state(state)
        return conquest_service(state, active, service, query)

    # A filtered chooser refresh acknowledges the notices displayed on this map.
    ids = (wanted,) if 'challenge_id' in query else conquest_maps()
    choices = []
    for challenge in ids:
        if challenge == active['challenge_id']:
            run = active
            if 'challenge_id' in query and run['presented']:
                run['notices'] = [i for i in run['notices'] if i not in run['presented']]
                run['presented'] = []
                changed = True
        else:
            run = parked.get(str(challenge))
            if run is None:
                run = conquest_fresh(challenge_id=challenge)
            else:
                conquest_check(run)
        choices.append(run)
    if changed:
        save_state(state)
    CQ_CHOOSER.set(True)
    return conquest_chooser(*choices)


def conquest_reply(name, params, game_data):
    prefix = 'arena_quests.'
    steal_picker = CQ_STEAL_PICKER.get()
    if steal_picker:
        CQ_STEAL_PICKER.set(False)
    # Scout 82: the chooser's eligibility query follows view_challenges on the same
    # service connection. Each connection runs in a separate asyncio task.
    if name == 'arena_squad.content_season_check':
        if not CQ_CHOOSER.get():
            return None
    elif CQ_CHOOSER.get():
        CQ_CHOOSER.set(False)
    shared = ('arena_squad.content_season_check','arena_team.view','game_option.view',
              'mlb_game.create','arena_game.summary')
    if not name.startswith(prefix) and name not in shared:
        return None
    try:
        q = json.loads(params or '{}') if name.startswith(prefix) else params_of(params)
        if not isinstance(q, dict):
            if not name.startswith(prefix):
                return None
            raise ValueError('params')
        if name == 'arena_team.view' and ('team_id' not in q or 'player_id' in q or mini_scoped(q)):
            return None
        if name == 'game_option.view' and q.get('game_type') != 'ARENACONQ':
            return None
        if name == 'mlb_game.create':
            try:
                if game_data is None:
                    pending = (load_state().get('conquest') or {}).get('pending')
                    if pending and (pending.get('uuid') or pending.get('options')):
                        raise ValueError('missing attachment')
                if mini_game_mode(game_data) != 8:
                    return None
            except (ValueError, struct.error):
                if not (load_state().get('conquest') or {}).get('pending'):
                    return None
                raise ConquestRefusal('The pending Conquest game report is unreadable.') from None
        state = load_state()
        if name in (prefix+'view_challenges', prefix+'view', prefix+'update_active'):
            inner = conquest_selection(state, name[len(prefix):], q)
            kind = 'conquest'
            if name == prefix + 'view':
                run = state['conquest']
                goals = conquest_map(run)['goals']
                mine = [fans for owner, fans in run['cells'].values() if owner == CQ_MINE]
                done = sum(run['progress'][str(g.id)] == g.target for g in goals)
                kind += f' map turn={run["turn"]} phase={run["phase"]} territories={len(mine)} fans={sum(mine)}'
                kind += f' goals={done}/{len(goals)} complete={int(run["completed"])} challenge={run["challenge_id"]}'
            return envelope(inner), kind
        completion_repaired = False
        run = state.get('conquest')
        if run is None:
            if name.startswith(prefix) or name in ('game_option.view', 'mlb_game.create'):
                raise ConquestRefusal('Open a Conquest campaign before starting a game.')
            return None
        board = conquest_map(run)
        battle = run['pending']
        if name == 'arena_team.view':
            club = showdown_number(q.get('team_id'))
            if club not in board['clubs'] or str(q.get('squad_type', 0)) != '0':
                return None
            if battle and battle['to'] is not None:
                if conquest_cell(run, battle['to'])[0] != club:
                    return None
            elif not battle and not (steal_picker and run['phase'] == 3):
                return None
        if name == 'arena_game.summary':
            # UUIDs repeat across modes. The normal transport captures the latest attachment
            # before dispatch. Never substitute a Conquest result for another mode's UUID.
            latest = (battle or {}).get('upload') or run['latest']
            if not latest or latest['record']['uuid'] != q.get('uuid'):
                return None
            try:
                with open(os.path.join(WORK,'last-game_data.bin'),'rb') as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
                    if digest != latest['digest']:
                        return None
            except FileNotFoundError:
                return None
            scores = {side:{int(i):v for i,v in rows.items()} for side,rows in latest['scores'].items()}
            root = ET.fromstring(summary_response(latest['teams'],latest['record'],latest['innings'],
                                                  scores,latest['errors'],latest['created_at']))
            summary = root.find('arena_game_summary')
            summary.set('game_type','Conquest')
            summary.set('created_at',datetime.datetime.fromtimestamp(latest['created_at'],datetime.timezone.utc).date().isoformat())
            inner = mini_xml(root)
        elif name == 'arena_team.view':
            inner = view_by_team(params)
            if inner and battle and battle['from'] == -1 and battle['to'] is None:
                target = conquest_steal_target(run, club)
                if target is not None:
                    battle['to'] = target
                    save_state(state)
        elif name == 'arena_squad.content_season_check':
            if mini_scoped(q):
                return None
            inner = squad_check_xml(state, 1, 1)
        else:
            conquest_check(run)
            if conquest_upgrade(state, run) or conquest_reconcile_completion(run, run['claimed']):
                save_state(state)
                completion_repaired = True
            prior_claims = set(run['claimed'])
            if name == 'mlb_game.create':
                inner = conquest_upload(state,run,game_data)
            elif name == 'game_option.view':
                if run['phase'] == 3 and not battle:
                    # The steal picker jumps straight to setup without a native
                    # challenge_team_view. The roster or fight identifies the
                    # choice when more than one stronghold can be selected.
                    targets = [tile for tile in board['strongholds'] if conquest_steal_award(run, tile, 0)]
                    if not targets:
                        raise ConquestRefusal('No opposing stronghold has fans left to steal.')
                    battle = run['pending'] = {'from': -1, 'to': targets[0] if len(targets) == 1 else None,
                                               'revision': run['revision']}
                if not battle:
                    raise ConquestRefusal('Select an enemy-held territory before choosing Play Game.')
                if battle['to'] is not None:
                    conquest_opponent(run, battle['from'], battle['to'])
                if battle['revision'] != run['revision']:
                    raise ConquestRefusal('The selected Conquest matchup has changed.')
                if not battle.get('options'):
                    battle['options'] = True
                    save_state(state)
                inner = conquest_options()
            else:
                inner = conquest_service(state,run,name[len(prefix):],q)
        kind = 'conquest'
        if name == prefix + 'steal_fans_view' and run['phase'] == 3:
            CQ_STEAL_PICKER.set(True)
        elif name == prefix + 'skip_phase' and run['phase'] == 0 and run['last_cpu']:
            cpu = run['last_cpu']
            attack = cpu['attack']
            pair = f'{attack["att_hex_id"]}>{attack["def_hex_id"]}' if attack else 'none'
            move = cpu['move']
            move_text = f'{move[0]}>{move[1]}' if move else 'none'
            growth = sum(n for _, n in cpu['reinforcements'])
            kind += f' cpu turn={cpu["turn"]} attack={pair} growth={growth} move={move_text}'
        elif name == prefix + 'sim':
            tile = conquest_number(q, 'defender_id')
            kind += f' sim hex={tile} owner={conquest_cell(run, tile)[0]}'
        elif name in (prefix + 'fight', 'mlb_game.create'):
            kind += ' awaiting companion' if run['pending'] else ' recorded'
            if name == prefix + 'fight':
                skill = conquest_number(q, 'skill_level')
                kind += f' skill={skill} ({CQ_LEVELS[skill]})'
            elif game_data:
                receipt = run['receipts'].get(hashlib.sha256(game_data).hexdigest())
                if receipt:
                    kind += f' {receipt["outcome"]} away={receipt["away"]} home={receipt["home"]}'
                    if receipt.get('source') == -1:
                        kind += f' stolen={receipt.get("stolen", 0)}M'
        if completion_repaired:
            kind += ' completion-reconciled'
        if name.startswith(prefix) or name == 'mlb_game.create':
            grants = set(state['conquest']['claimed']) - prior_claims
            if grants:
                kind += ' granted_goals=' + ','.join(str(i) for i in sorted(grants))
        return envelope(inner), kind
    except ConquestRefusal as exc:
        return envelope(status=1,message=escape_mini_attr(exc)), 'refused'
    except Exception as exc:
        print(f'Conquest {name} failed ({type(exc).__name__})',file=sys.stderr)
        return envelope(status=1,message='The local Conquest reply could not be prepared.'), 'refused'


def conquest_transport_reply(cache, req, mode, game_data):
    # IDs are scoped to the service connection. Preserve the original ACK even when
    # a retry arrives after the next view (and the next legal mutation is identical).
    name = req['name']
    previous = cache.pop('last_delete', None)
    if name in dd_squads.EDITS:
        key = (req['id'], name, req['params'])
        if key in cache:
            if name == 'arena_squad.delete' and previous:
                cache['last_delete'] = previous
            return cache[key]
        # Some retries get a new service number. Only collapse adjacent deletes, and
        # only briefly: two deliberate presses of a tab arrow must still move twice.
        if name == 'arena_squad.delete':
            query = params_of(req['params'])
            index = str(query.get('squad_index')) if isinstance(query, dict) else None
            if previous and previous[0] == index and time.monotonic() - previous[1] < 4:
                cache['last_delete'] = previous
                cache[key] = previous[2]
                return previous[2]
        result = reply_body(name, mode, req['params'], game_data)
        cache[key] = result
        if name == 'arena_squad.delete' and result[1] == 'squad saved':
            cache['last_delete'] = (index, time.monotonic(), result)
        return result
    if name in ('singles_mission.view_teams', 'singles_mission.score_post', 'raids.start_node'):
        key = (req['id'], name, req['params'])
        if key in cache:
            return cache[key]
        result = reply_body(name, mode, req['params'], game_data)
        if result[1] in ('moment roster', 'moment score', 'moment start'):
            cache[key] = result
        return result
    if not name.startswith('arena_quests.'):
        return reply_body(name, mode, req['params'], game_data)
    try:
        if name.split('.', 1)[1] not in CQ_MUTATIONS:
            return reply_body(name, mode, req['params'], game_data)
        key = (req['id'], name, req['params'])
        if key not in cache:
            result = reply_body(name, mode, req['params'], game_data)
            if result[1] == 'refused':
                return result
            cache[key] = result
        return cache[key]
    except Exception as exc:
        print(f'Conquest transport failed ({type(exc).__name__})', file=sys.stderr)
        return envelope(status=1, message='The local Conquest request could not be completed.'), 'refused'


def reply_body(name, mode, params='', game_data=None):
    """The reply text for a request name: replies\\<name>.xml if it exists, else the empty reply.

    A file that starts with <response is put into the envelope; anything else is sent as it is.
    Place holders: {now} seconds since 1970, {account_id}, {user_name}."""
    live = live_module()
    if live is not None:
        return live.reply_body(name, mode, params, game_data)
    conquest = conquest_reply(name, params, game_data)
    if conquest is not None:
        return conquest
    mini = mini_reply(name, params, game_data)
    if mini is not None:
        return mini
    if name in dd_squads.ACTIONS:
        query = params_of(params)
        if not isinstance(query, dict) or str(query.get('squad_type', 0)) == '0':       # other modes as before
            return manage_squad(name, params)
    if name == 'raids.start_node':
        moment_start = program_moment_start(params)
        if moment_start is not None:
            return moment_start
    showdown = showdown_reply(name, params)
    if showdown is not None:
        return showdown
    moment = program_moment_reply(name, params)
    if moment is not None:
        return moment
    if name == 'arena_squad.get_loading_screen':
        remember_summary_setup(params)
        if not LAYOUT.install and os.environ.get('SHAD_SCOUT_CAPTURE_ARM'):
            # a match is about to load: let the emulator's marker capture go (launcher -CaptureMarker)
            try:
                open(os.environ['SHAD_SCOUT_CAPTURE_ARM'], 'a').close()
            except OSError:
                pass
        inner = loading_screen(params)
        if inner is not None:
            return envelope(inner), 'made'
        return envelope(status=1, message='The local loading screen requires two complete Play vs. CPU squads.'), 'refused'
    captain = captain_reply(name, params)
    if captain is not None:
        return captain
    weekly = weekly_reply(name, params)
    if weekly is not None:
        return weekly
    if name in EMPTY_MARKET_REPLIES:
        return envelope(EMPTY_MARKET_REPLIES[name]), 'made'
    exchange = exchange_reply(name, params)
    if exchange is not None:
        return envelope(exchange), 'made'
    for prefix, message in DISABLED:          # parts the owner decided the local server will not offer
        if name.startswith(prefix):
            return envelope(status=1, message=message), 'refused'
    shop = shop_reply(name, params)
    if shop is not None:
        return shop
    if name.startswith(NOT_OFFERED):
        return envelope(status=1, message='This mode is not available on the local server yet.'), 'refused'
    if name == 'collection.advance':     # sent with error mode "ignore": the message shows, the screen stays
        return envelope(status=1, message='Collections are view-only on the local server.'), 'refused'
    if name in DYNAMIC:
        kwargs = {'game_data': game_data} if name == 'mlb_game.create' else {}
        inner = DYNAMIC[name](params, **kwargs)
        if inner:
            return envelope(inner), 'made'
    path = os.path.join(REPLIES_DIR, name + '.xml')
    if os.path.exists(path):
        text = open(path, encoding='utf-8').read().strip()
        text = (text.replace('{now}', str(int(time.time()))).replace('{account_id}', str(ACCOUNT_ID))
                .replace('{user_name}', USER_NAME))
        return (envelope(text) if text.startswith('<response') else text), 'file'
    if name == 'mlb_game.view_post_game':
        return POST_GAME_FALLBACK, 'required post_game fallback'
    if name == 'mlb_players.player_changes':
        return envelope(status=1, message='Player updates are unavailable on the local server.'), 'refused'
    if name in CRASH_ON_EMPTY:
        return envelope(status=1, message='This part of the game is not available on the local server.'), 'refused'
    if mode == 'none':
        return None, 'none'
    return EMPTY_XML, 'empty'


# ---------------------------------------------------------------- DD Ranked Seasons (1v1)
# Owner decisions: 2026-12-06 03:55 "Copy Show 23's" Ranked Seasons, replaced 2026-12-06 ~21:10 by
# "Follow Show 24": the season facts, ladder rewards and the Ranked Forever Program follow the owner's PS5
# captures (work/pvp-ranked/captures-2026-12-06.md); where Show 24 data is still missing (the rating
# change per game, the search and squad-check screens) Show 23's behaviour stays as an inferred stand-in.
# Ranking stays basic: a rating that moves RANKED_RATING_STEP per decided game, the division ladder paid
# once per stop per season, Season XP / PXP like a CPU game. Everything is paid only from a settlement
# the pairing service confirms (agreed, or a final single report), never from the local score alone.
# The reply layouts are Show 23's and GUESSED for Show 24 (work/pvp-ranked/design.md, G1 to G9).
# 1 vs 1 (Solo) only. Opt-in: SHOW24_PVP_DD_RANKED=1.
RANKED_MODE = 'ranked_seasons'
RANKED_START_RATING = 0            # PS5 capture: a new season shows Current Rating 0, Highest Rating 0
# UNCONFIRMED (G9): the rating change per decided game. The game shows no rating change outside a played
# game (capture item 7: no history screen), so Show 23's +-25 is the inferred stand-in. The Standings
# captures (0-3 records at 199, 7-0 at 599, a Best Season above the current rating) do not fit a fixed
# +-25 from 0, so the real rule is something else; ratings do go down.
RANKED_RATING_STEP = 25
RANKED_MIN_REWARD_INNINGS = 1      # Show 23: a win that ended early pays after one complete inning
RANKED_PENDING_LIMIT = 32          # held XP of matches whose settlement never arrived
# Season end (G3). The PS5 shows "Season ends: 3/14 @ 2:00 PM" (no year) with a green S4 badge, and
# the Ranked Forever Program's "Ends In: 4115 days 17 hours", read at 19:45 UTC-6 on 2026-12-06 (01:45
# UTC Dec 7), puts the end between 18:45 and 19:45 UTC on 3/14/2038, i.e. 2:00 PM US Central daylight
# time (UTC-5). Rule used here (documented guess): a season ends every March 14 at 19:00 UTC and the next
# one starts; the season id is the year it ends. The end text is the game's own string, shown as is in
# every timezone.
RANKED_SEASON_END_MONTH_DAY = (3, 14)
RANKED_SEASON_END_HOUR_UTC = 19
RANKED_SEASON_END_TEXT = '3/14 @ 2:00 PM'
# The squad rule (G6, capture item 4): Ranked has no squad screen (PLAY 1V1 RANKED goes straight to the
# stadium picker); the main screen shows "S4 SQUAD REQUIRED" ticked, and the DD hub and Manage Squad say
# Season 4 is "ALL CARDS ELIGIBLE" (squads carry an S3 / S4 / Non Season tag, all "Season 4 Eligible").
# So any complete local DD squad passes; the season number fields say 4. This is the Ranked season's tag
# only: the DD season (S4, to 2037-12-31 on the hub) is a separate clock.
RANKED_SEASON_TAG = 4
# The rewards track as the PS5 shows it (capture item 3, G4 and G5): division, rating needed (stop 1 needs
# one decided game), Stubs (exact), the packs paid as (product, quantity), whether the stop also gives that
# division's Universal Profile Banner + Icon, and the stop's own "EXCLUSIVE REWARDS" line. The packs are
# the closest content this server can grant; the retail packs it lacks have named stand-ins (see
# RANKED_STAND_INS). Owner 2026-12-06: costs stay free, the payouts follow the recording.
RANKED_LADDER = (
    ('Spring Training', 0, 100, ((510001, 1),), False,
     'Spring Training Reward Pack.'),
    ('Regular Season', 200, 500, ((510061, 1),), False,
     'Contains 1 Silver Live Series Player.'),
    ('All-Star', 400, 750, ((510001, 1),), True,
     'Contains 1 The Show Pack and All-Star Unlockable Banner + Icon.'),
    ('Pennant Race', 500, 1000, ((510003, 1),), True,
     'Contains 1 Random Headliners Pack and Pennant Race Unlockable Banner + Icon.'),
    ('Wild Card', 600, 1500, ((510006, 1), (510005, 1)), True,
     "Contains Wild Card Series Choice Pack, 1 Ballin' is a Habit Pack, and Wild Card Series Unlockable "
     'Banner + Icon.'),
    ('Division Series', 700, 2000, ((514004, 4),), True,
     'Contains Season 4 Vault Pack and Division Series Unlockable Banner + Icon.'),
    ('Championship Series', 800, 3000, ((511001, 1),), True,
     'Contains The Chase Pack and Championship Series Unlockable Banner + Icon.'),
    ('World Series', 900, 5000, ((514006, 1),), True,
     'Contains Diamond Player Choice Pack and World Series Unlockable Banner + Icon.'),
    ('Bonus', 1000, 10000, (), False, '10,000 Stubs.'),
    ('Bonus', 1100, 15000, ((510001, 20), (510062, 1)), False,
     'Contains 20 The Show Packs plus 1 Gold or better player item.'),
    ('Bonus', 1200, 20000, ((510001, 50), (511001, 1)), False,
     'Contains 50 The Show Packs plus a Chase Pack which guarantees 1 Diamond player item with the chance to '
     'find previously featured Chase Pack players.'),
)
# What each retail reward is served as (shown in design.md). The banners and icons have no grantable
# item on this server: a reached stop records them under h2h.ranked_seasons.cosmetics instead.
RANKED_STAND_INS = {
    'Spring Training Reward Pack (not opened on the PS5)': '510001 Standard Player Pack (The Show pack)',
    '1 Silver Live Series Player': '510061 Silver Exchange Player Pack (one Silver Live Series player)',
    'Random Headliners Pack': '510003 Diamond Headliner Pack (the Headliners art and odds)',
    'Wild Card Series Choice Pack (choose 1 bat skin)': '510006 Gold Player Pack (no bat skins on this server)',
    "Ballin' is a Habit Pack": "510005 Silver Player Pack (PACK_BALLINHABIT, the Ballin' is a Habit art)",
    'Season 4 Vault Pack (choose 4 players)': '4 x 514004 Live Series Diamond Choice Pack',
    'The Chase Pack': '511001 Chase Pack 1 (a Diamond or better guaranteed)',
    'Diamond Player Choice Pack (Ranked Rewind, 1 of 18 S1-S3 Diamonds)':
        '514006 90+ Live Series Choice Pack (1 of 8)',
    '1 Gold or better player item': '510062 Gold Exchange Player Pack (one Gold)',
    'Chase Pack (1 Diamond guaranteed)': '511001 Chase Pack 1',
    'Unlockable / Universal Profile Banner + Icon': 'recorded under h2h.ranked_seasons.cosmetics, not granted',
}
RANKED_DIVISIONS = 8               # the first eight rows are divisions; the rest are bonus stops
RANKED_PAGE_SIZE = 9
RANKED_FEATURED_PACKS = (514006, 514004)  # Ranked Rewind, then Ranked Program Rewind (local stand-ins)
RANKED_STANDINGS_COLUMNS = (
    ('rank', 'RANK'), ('team', 'TEAM'), ('rating', 'RATING'), ('g', 'G'), ('w', 'W'), ('l', 'L'),
    ('inn', 'INN'), ('r', 'R'), ('avg', 'AVG'), ('obp', 'OBP'), ('slg', 'SLG %'), ('ops', 'OPS'),
)

# The Ranked Forever Program (G2), opened from VIEW RANKED PROGRAM on the Ranked main screen (captures
# A 106-239 s and B). The id is GUESSED: Show 24's own id is not known, so Show 23's 20090 is used (no
# other program here uses it). Progress is kept for ever (not per season); only settled, credited and
# finished Ranked games count, the same rule as Ranked's PXP.
RANKED_PROGRAM_ID = 20090
RANKED_PROGRAM_NAME = 'Ranked Forever Program'
RANKED_PROGRAM_TASKS = 'Ranked Forever Tasks'
RANKED_PROGRAM_POINTS = 300
# "Ends In: 4115 days 17 hours" on 2026-12-06 = 3/14/2038 2 PM: the season end rule's instant.
RANKED_PROGRAM_END = int(datetime.datetime(2038, 3, 14, RANKED_SEASON_END_HOUR_UTC, tzinfo=datetime.UTC).timestamp())
RANKED_PROGRAM_WHERE = '1 vs 1, 2 vs 2, and 3 vs 3 Ranked'     # "Where to Play" (only 1 vs 1 is served)
RANKED_PROGRAM_GROUPS = (
    (20091, 'Series-Based Missions',
     'Complete Series-Based Missions in both Solo and Co-Op Ranked to earn progress in this program.'),
    (20092, 'Stat Missions',
     'Complete Stat Missions in both Solo and Co-Op Ranked to earn progress in this program.'),
)
# Series missions: the row's short name, the series as the description names it, and the card series
# that count. The series names of imported cards are matched without case and without a trailing
# " Series"; the plain names ("Finest", "Postseason", "Draft", ...) are accepted too (inferred: the
# catalogue does not always carry the year).
RANKED_PROGRAM_SERIES = (
    ('2024 Finest Series', '2024 Finest Series', ('2024 Finest', 'Finest')),
    ('2024 Postseason Series', '2024 Postseason Series', ('2024 Postseason', 'Postseason')),
    ('Hall of Fame Series', 'Hall of Fame Series', ('Hall of Fame',)),
    ('Out of Position Series', 'Out of Position Series', ('Out of Position',)),
    ('Action Figure Series', 'Action Figure Series', ('Action Figure',)),
    ('2024 Draft, HRD, AS Series', '2024 Draft, 2024 Home Run Derby, and 2024 All-Star Series',
     ('2024 Draft', 'Draft', '2024 Home Run Derby', 'Home Run Derby', '2024 All-Star', 'All-Star')),
    ('Hyper Series', 'Hyper Series', ('Hyper',)),
    ('Season Awards & Topps Now Series', 'Season Awards and Topps Now Series',
     ('Season Awards', 'Awards', 'Topps Now')),
)


def ranked_program_task_rows():
    """(group index, goal id, unit key, name, description, unit, target, points, repeatable): the 34 rows
    exactly as the PS5 lists them (video B)."""
    rows = []
    for index, (short, long, _) in enumerate(RANKED_PROGRAM_SERIES):
        rows.append((0, 2009100 + 2 * index, f'series_hits_{index}', f'Hits w/{short}',
                     f'Tally 25 hits with {long} in Solo and/or Co-Op Ranked.', 'HITS', 25, 10, False))
        # The game's own text of the last row says "strikeoutss".
        ks = 'strikeoutss' if index == len(RANKED_PROGRAM_SERIES) - 1 else 'strikeouts'
        rows.append((0, 2009101 + 2 * index, f'series_ks_{index}', f'Ks w/{short}',
                     f'Tally 25 {ks} with {long} in Solo and/or Co-Op Ranked.', 'K', 25, 10, False))
    stats = [('hits', 'REPEATABLE: Hits in Ranked', 'REPEATABLE: Tally 15 hits in Solo Ranked.', 'HITS', 15, 5, True)]
    for key, unit, label, text, steps in (
            ('home_runs', 'HR', 'HRs', 'Tally {n} home runs', ((25, 10), (50, 25), (100, 50))),
            ('walks', 'BB', 'Walks', 'Tally {n} walks', ((15, 5), (25, 10), (50, 25))),
            ('stolen_bases', 'SB', 'SBs', 'Steal {n} bases', ((10, 5), (25, 10), (50, 25))),
            ('pitching_strikeouts', 'K', 'Ks', 'Tally {n} strikeouts', ((25, 10), (50, 15), (100, 25), (200, 50))),
            ('runs', 'RUNS', 'Runs', 'Score {n} runs', ((25, 10), (50, 15), (100, 25), (150, 50)))):
        for n, points in steps:
            stats.append((key, f'{n} {label} in Ranked', text.format(n=n) + ' in Solo and/or Co-Op Ranked.',
                          unit, n, points, False))
    for index, (key, name, description, unit, target, points, repeatable) in enumerate(stats):
        rows.append((1, 2009200 + index, key, name, description, unit, target, points, repeatable))
    return tuple(rows)


# The 40-stop track (5 points a stop to 100, then 10 a stop to 300): kind, product or amount, quantity,
# the blue XP badge some rewards carry (paid as Season XP with the stop, inferred like Team Affinity's
# chapter badges), and what the PS5 shows. Stand-ins (design.md): "Now & Later" pack -> 510001; player
# items -> 513006 Diamond Topper (85 and 89 OVR) and 513007 90+ Live Series Pack (93 OVR); "Millionaire"
# pack -> 513006; Ranked Program Rewind (1 of 9 S1-S3 Diamonds) -> 514004 Live Series Diamond Choice
# Pack; Ranked Rewind (1 of 18) -> 514006 90+ Live Series Choice Pack; "N THE SHOW PACKS" -> N x 510001.
RANKED_PROGRAM_REWIND = 514004
RANKED_REWIND = 514006
RANKED_PROGRAM_TRACK = (
    ('pack', 510001, 1, 1500, '"Now & Later" pack'),
    ('stubs', 1500, 1, 0, '1500 Stubs'),
    ('pack', 510001, 1, 2000, '"Now & Later" pack'),
    ('pack', 513006, 1, 0, '85 OVR Breakout relief pitcher (S1)'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 2500, 'Ranked Program Rewind'),
    ('stubs', 1500, 1, 0, '1500 Stubs'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 3000, 'Ranked Program Rewind'),
    ('pack', 513006, 1, 0, '89 OVR All-Star third baseman (S1)'),
    ('xp', 3000, 1, 0, '3000 XP'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 0, 'Ranked Program Rewind'),
    ('stubs', 1500, 1, 0, '1500 Stubs'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 3500, 'Ranked Program Rewind'),
    ('pack', 513007, 1, 0, '93 OVR Standout pitcher (S1)'),
    ('xp', 3500, 1, 0, '3500 XP'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 0, 'Ranked Program Rewind'),
    ('pack', 513006, 1, 0, '"Millionaire" pack'),
    ('xp', 7500, 1, 0, '7500 XP'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 0, 'Ranked Program Rewind'),
    ('xp', 7500, 1, 0, '7500 XP'),
    ('pack', RANKED_REWIND, 1, 20000, 'Ranked Rewind'),
    ('pack', 510001, 10, 0, '10 The Show Packs'),
    ('pack', RANKED_REWIND, 1, 0, 'Ranked Rewind'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 0, 'Ranked Program Rewind'),
    ('stubs', 10000, 1, 0, '10000 Stubs'),
    ('pack', 510001, 20, 0, '20 The Show Packs'),
    ('pack', RANKED_REWIND, 1, 0, 'Ranked Rewind'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 0, 'Ranked Program Rewind'),
    ('pack', RANKED_PROGRAM_REWIND, 1, 0, 'Ranked Program Rewind'),
    *(('pack', RANKED_REWIND, 1, 0, 'Ranked Rewind'),) * 12,
)


def ranked_season(now=None):
    """(season id, end time). A season ends every March 14 at 19:00 UTC (RANKED_SEASON_END_TEXT on
    screen) and the next one starts; the id is the year the season ends."""
    now = time.time() if now is None else now
    year = datetime.datetime.fromtimestamp(now, datetime.UTC).year
    month, day = RANKED_SEASON_END_MONTH_DAY
    end = datetime.datetime(year, month, day, RANKED_SEASON_END_HOUR_UTC, tzinfo=datetime.UTC)
    if now >= end.timestamp():
        end = end.replace(year=year + 1)
    return end.year, int(end.timestamp())


def ranked_record(state, season):
    return state.get('h2h', {}).get(RANKED_MODE, {}).get('seasons', {}).get(str(season), {})


def ranked_division(rating):
    return max(i for i, (_, threshold, *_rest) in enumerate(RANKED_LADDER[:RANKED_DIVISIONS])
               if rating >= threshold)


def ranked_squad_attributes(squad):
    lineup, dh, _, starters, relief = squad
    ratings = squad_ratings(lineup + dh, starters + relief)
    return dict(ovr=mini_overall(squad), **ratings)


def ranked_standings_stats(stats):
    # ScoreInfo has AB/H/TB/BB and pitching outs, but no HBP, SF or assists. The local
    # stand-ins use (H+BB)/(AB+BB) and estimate fielding percentage from outs and errors.
    hits, ab, bases, walks = (stats.get(field, 0) for field in ('hits', 'at_bats', 'total_bases', 'walks'))
    outs, errors, earned, hits_allowed, walks_allowed = (
        stats.get(field, 0) for field in
        ('pitching_outs', 'errors', 'earned_runs_allowed', 'hits_allowed', 'walks_allowed'))
    avg, obp, slg = hits / max(1, ab), (hits + walks) / max(1, ab + walks), bases / max(1, ab)
    full, third = divmod(outs, 3)
    fielding_outs = stats.get('fielding_outs', outs)
    fielding = fielding_outs / max(1, fielding_outs + errors)
    era = 27 * earned / max(1, stats.get('era_outs', outs))
    whip = 3 * (hits_allowed + walks_allowed) / max(1, stats.get('whip_outs', outs))
    return dict(inn=f'{full}.{third}', r=stats.get('runs', 0),
                avg=f'{avg:.3f}', obp=f'{obp:.3f}', slg=f'{slg:.3f}', ops=f'{obp + slg:.3f}',
                tokbavg=f'{avg:.3f}', tokbobp=f'{obp:.3f}', tokbslugging=f'{slg:.3f}',
                fielding_taaa9daa_yz1=f'{fielding:.3f}',  # selected-row Fielding binding, hash 0x9277716c
                pera=f'{era:.2f}', pwhip=f'{whip:.2f}')


def ranked_standings_peer_order(ranked):
    order = dict.fromkeys(ranked.get('standings_peer_order', ()))
    for season in ranked.get('seasons', {}).values():
        order.update(dict.fromkeys(season.get('opponents', {})))
    return order


def ranked_standings_peer_ids(ranked, own_id):
    # Use the saved player key because the match pseudonym changes with each pairing.
    # Reserve IDs before filtering, sorting or paging so those views all use the same IDs.
    ids = {}
    used = {own_id}
    for key in ranked_standings_peer_order(ranked):
        digest = hashlib.sha256(f'ranked-standings:{key}'.encode()).digest()
        team_id = (int.from_bytes(digest[:4], 'little') & 0x7fffffff) or 1
        while team_id in used:
            team_id = ((team_id + 1) & 0x7fffffff) or 1
        ids[key] = team_id
        used.add(team_id)
    return ids


def ranked_standings_row(record, previous, history, team_id):
    rating = record.get('rating', RANKED_START_RATING)
    best = max((row.get('highest_rating', row.get('rating', 0)) for row in history), default=0)
    squad = record.get('squad_attributes', {})
    name, location = record.get('name', 'Squad'), record.get('location', '')
    return dict(username=record['username'], name=name, location=location,
                team=' '.join(filter(None, (location, name))), arena_team_id=team_id,
                hue=record.get('hue', 0), saturation=record.get('saturation', 0), brightness=record.get('brightness', 0),
                rating=rating, g=record.get('games', 0), w=record.get('wins', 0), l=record.get('losses', 0),
                best_season=best, last_season=previous.get('rating', 0),
                ovr=squad.get('ovr', 0), con=squad.get('con', 0), pwr=squad.get('pwr', 0),
                pit=squad.get('pit', 0), spd=squad.get('spd', 0), **{'def': squad.get('def_', 0)},
                **ranked_standings_stats(record.get('standings_stats', {})))


def ranked_standings_view(state, name, q, *, search=False):
    """ARENA_STATSD: season tier = CURRENT_FILTER + 1, page is one-based (01.21 0xd30680).

    Name Entry and Friends List both use the stock Search filter and send just the username.
    A matching row keeps its division rank and is the only row in the Search view.
    """
    season_id, _ = ranked_season()
    ranked = state.get('h2h', {}).get(RANKED_MODE, {})
    seasons = ranked.get('seasons', {})
    season = seasons.get(str(season_id), {})
    previous = seasons.get(str(season_id - 1), {})
    history = [row for year, row in seasons.items() if year.isdecimal() and int(year) <= season_id]
    # The selected-player frame sends arena_team_id to UI.TEAM_CLR, which takes a signed int.
    own_id = (ACCOUNT_ID & 0x7fffffff) or 1
    peer_ids = ranked_standings_peer_ids(ranked, own_id)
    divisions = [[] for _ in range(RANKED_DIVISIONS)]
    for key, peer in season.get('opponents', {}).items():
        peer_history = [row.get('opponents', {}).get(key, {}) for row in history]
        last = previous.get('opponents', {}).get(key, {})
        row = ranked_standings_row(peer, last, peer_history, peer_ids[key])
        divisions[ranked_division(row['rating'])].append(row)
    own = None
    if state.get('arena_team') or season.get('games') or 'rating' in season:
        team = summary_local_team(state)
        saved = active_saved_squad(state) or (default_squad(cards(state)) if state.get('arena_team') else {})
        local = dict(season, username=name, name=team['name'], location=team['location'],
                     squad_attributes=ranked_squad_attributes(current_squad(saved)),
                     **{part: team['primary_' + part] for part in ('hue', 'saturation', 'brightness')})
        own = ranked_standings_row(local, previous, history, own_id)
        divisions[ranked_division(own['rating'])].append(own)
    for rows in divisions:
        rows.sort(key=lambda row: (-row['rating'], row['username'].casefold(), row['arena_team_id']))
        for rank, row in enumerate(rows, 1):
            row['rank'] = rank

    tier = showdown_number(q.get('tier')) or 1
    page = showdown_number(q.get('page')) or 1
    if search:
        username = q.get('username')
        key = username.strip().casefold() if isinstance(username, str) else ''
        match = own if key == name.casefold() else next(
            (row for rows in divisions for row in rows if row['username'].casefold() == key), None)
        if match is None:
            # The name-search callback checks for leaderboard before switching to the Search filter.
            return '<response/>'
        rows, tier, page = [match], ranked_division(match['rating']) + 1, 1
    else:
        rows = divisions[tier - 1] if 1 <= tier <= RANKED_DIVISIONS else []
    total_pages = max(1, (len(rows) + RANKED_PAGE_SIZE - 1) // RANKED_PAGE_SIZE)
    page = min(max(1, page), total_pages)
    start = (page - 1) * RANKED_PAGE_SIZE
    response = ET.Element('response')
    board = mini_node(response, 'leaderboard', tier=tier, page=page, total_pages=total_pages, total=len(rows))
    for row in rows[start:start + RANKED_PAGE_SIZE]:
        mini_node(board, 'player', **row)
    columns = ET.SubElement(response, 'leaderboard_columns')
    for key, label in RANKED_STANDINGS_COLUMNS:
        mini_node(columns, 'column', name=key, display_name=label)
    mini_node(response, 'my_stats', has_stats=int(bool(season.get('games'))), **(own or {}))
    return mini_xml(response)


def ranked_grantable(product_id):
    return product_id in SHOP_PACKS or product_id in choice_pack_products()


def ranked_stop_packs(level):
    """The (product, quantity) pairs a stop pays; a pack this server cannot grant is left out."""
    return tuple((product, quantity) for product, quantity in RANKED_LADDER[level - 1][3]
                 if ranked_grantable(product))


def ranked_cosmetics(level):
    name, _, _, _, banner, _ = RANKED_LADDER[level - 1]
    return (f'{name} Universal Profile Banner', f'{name} Universal Profile Icon') if banner else ()


def ranked_tiers():
    """The ladder as reward tiers: the Stubs and the stop's first pack (the card on the track)."""
    for level, (_, threshold, stubs, *_rest) in enumerate(RANKED_LADDER, 1):
        packs = ranked_stop_packs(level)
        product, quantity = packs[0] if packs else (0, 1)
        yield PathTier(level, threshold, stubs, product, quantity=quantity)


def ranked_prepare():
    """Admission of one Ranked search: the season it belongs to and the squad frozen now."""
    season, _ = ranked_season()
    return season, freeze_dd_squad()


def ranked_squad_check():
    """arena_squad.content_season_check after the solo season view (stash SQUADCHECK: info
    .is_squad_eligible, squads.squad[i].index; the script then sends arena_squad.change with that
    index). The game asks for an S4 squad (RANKED_SEASON_TAG); Season 4 is ALL CARDS ELIGIBLE, so every
    complete local DD squad passes. A missing team or card answers not eligible."""
    try:
        freeze_dd_squad()
    except ValueError:
        eligible = 0
    else:
        eligible = 1
    return squad_check_xml(load_state() if eligible else {}, RANKED_SEASON_TAG, eligible)


def squad_check_xml(state, season, eligible):
    response = ET.Element('response')
    mini_node(response, 'info', current_szn=season, is_squad_eligible=eligible)
    squads = ET.SubElement(response, 'squads')
    if eligible:
        slots = saved_squads(state)
        index = slots.active
        name = slots.name(index) if 'saved_squads' in state else 'My Squad'
        mini_node(squads, 'squad', index=index, name=name, is_szn_squad=1)
    return mini_xml(response)


def ranked_reward_previews(item, level):
    # The ladder opens the parent pack's item_exclusives directly. A choice pack preview
    # needs its ordered cards here, not another copy of the unopened pack.
    exclusives = item.find('item_exclusives')
    for product, quantity in ranked_stop_packs(level):
        choice = choice_pack_products().get(product)
        if choice:
            options = choice_pack_options(choice)
            catalogue = choice_card_catalogue(options)
            if options and options <= catalogue.keys():
                for group in choice['rounds']:
                    for option in group['options']:
                        exclusives.append(program_card_item(catalogue[option], 1, tag='item_exclusive'))
                continue
        mini_node(exclusives, 'item_exclusive', **dict(program_pack_fields(product), quantity=quantity))

    # Local display IDs only. These never enter the inventory or the settlement table.
    stems = {3: 'ALLSTAR', 4: 'PENNANT', 5: 'WILDCARD', 6: 'DIVISIONAL', 7: 'CHAMPIONSHIP', 8: 'WORLDSERIES'}
    if level in stems:
        # The popup keeps the parent description visible while scrolling through the list.
        item.set('description', item.get('description') + ' Banner and icon are previews only.')
        banner, icon = ranked_cosmetics(level)
        stem = stems[level]
        for sub, name, texture, field, suffix in (
                (10006, banner, 'PROFILEBANNER_RS_' + stem, 'texture_name_sm', '_SM'),
                (10005, icon, 'ICON_RS_' + stem, 'texture_name_lg', '_LG')):
            ref = 250000 + 2 * level + (sub == 10005)
            mini_node(exclusives, 'item_exclusive', id=ref, item_id=ref, type_id=ITEM_TYPE['Unlockable'],
                      sub_category_id=sub, name=name, description=name,
                      texture_name=texture, quantity=1, rarity_id=0, no_sell=1,
                      is_live_set=0, captain=0, captained=0, set_name='', **{field: texture + suffix})


def ranked_ladder_view(state):
    """arena_season.view {is_coop:0} (stash SEASONINFO). The script reads info.program_id and
    rewards.reward[i].item (type_id, item_exclusives); the rest is Show 23's layout, guessed here."""
    season, end = ranked_season()
    record = ranked_record(state, season)
    rating = record.get('rating', RANKED_START_RATING)
    peak = record.get('highest_rating', rating)
    division = ranked_division(rating)
    response = ET.Element('response')
    mini_node(response, 'info', id=season, season_id=season, end_time=end, season_end=end,
              end_date=RANKED_SEASON_END_TEXT, content_season_name=RANKED_SEASON_TAG,
              program_id=RANKED_PROGRAM_ID,
              rating=rating, current_rating=rating, highest_rating=peak,
              division=division, division_name=RANKED_LADDER[division][0], games=record.get('games', 0),
              wins=record.get('wins', 0), losses=record.get('losses', 0),
              current_szn=RANKED_SEASON_TAG, requires_szn=1, is_coop=0)
    mini_node(response, 'ratings', rating=rating, highest_rating=peak)
    rewards = ET.SubElement(response, 'rewards')
    claims = record.get('ladder_claims', ())
    for tier in ranked_tiers():
        name, *_rest, line = RANKED_LADDER[tier.level - 1]
        row = program_tier_row(rewards, tier, rating, tier.level in claims)
        row.attrib.update(division=str(tier.level - 1), division_name=name, rating=str(tier.threshold),
                          games_required=str(int(tier.level == 1)), stubs=str(tier.stubs), xp='0',
                          description=line)
        ranked_reward_previews(row.find('item'), tier.level)
    return mini_xml(response)


def ranked_program_tiers():
    """(PathTier, kind, badge XP) for the 40 stops."""
    for level, (kind, value, quantity, badge, _label) in enumerate(RANKED_PROGRAM_TRACK, 1):
        threshold = 5 * level if level <= 20 else 100 + 10 * (level - 20)
        if kind == 'pack' and ranked_grantable(value):
            tier = PathTier(level, threshold, 0, value, quantity=quantity)
        else:
            tier = PathTier(level, threshold, value if kind == 'stubs' else 0, 0)
        yield tier, kind, value if kind == 'xp' else 0, badge


def ranked_program_progress(state):
    return state.get('h2h', {}).get(RANKED_MODE, {}).get('forever', {})


def ranked_program_points(units):
    """Program points from the task units: one-time rows once, the repeatable row every time; the track
    stops at RANKED_PROGRAM_POINTS."""
    total = 0
    for _, _, key, _, _, _, target, points, repeatable in ranked_program_task_rows():
        value = mission_count(units, key)
        total += (value // target if repeatable else int(value >= target)) * points
    return min(total, RANKED_PROGRAM_POINTS)


def ranked_program_view(state):
    """program.view {program_id: RANKED_PROGRAM_ID}: the Ranked Forever Program's track and task list.
    The field set is the one this server's other programs use; the two task groups share stage 0
    (the PS5 shows them in one RANKED FOREVER TASKS panel)."""
    PROGRAM_MOMENT_CONTEXT.set(None)
    PROGRAM_MOMENT_LAUNCH.set(None)
    BROWSER_MOMENT_CONTEXT.set(())
    progress = ranked_program_progress(state)
    units = progress.get('units', {})
    points = ranked_program_points(units)
    tiers = list(ranked_program_tiers())
    reached = sum(tier.threshold <= points for tier, *_ in tiers)
    next_level = min(len(tiers), reached + 1)
    total = RANKED_PROGRAM_POINTS
    fields = program_fields({})
    fields.update(id=RANKED_PROGRAM_ID, name=RANKED_PROGRAM_NAME, name_short=RANKED_PROGRAM_NAME,
                  subtitle=RANKED_PROGRAM_TASKS, description=RANKED_PROGRAM_TASKS,
                  tickets_earned=points, total_program_tickets=total, max_program_tickets=total, max_tickets=total,
                  percent_complete=points * 100 // total, is_complete=int(points == total), current_stage=0,
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=tiers[next_level - 1][0].threshold - points if points < total else 0,
                  xp_earned=points, xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached,
                  unlimited_tickets_earned=0, bonus_xp_aaaaaaavtey_=0,
                  remaining_time=max(0, RANKED_PROGRAM_END - int(time.time())),
                  has_unlimited_reward='False', just_completed_program='False', max_bonus_tickets=total)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    groups = [mini_node(stage, 'goals', id=group_id, name=name, description=description, type=2, is_group=1,
                        is_complete=1, type_tab=0, tickets=0, mode_name=RANKED_PROGRAM_WHERE)
              for group_id, name, description in RANKED_PROGRAM_GROUPS]
    for group, goal_id, key, name, description, unit, target, award, repeatable in ranked_program_task_rows():
        value = mission_count(units, key)
        current = value % target if repeatable else min(target, value)
        complete = int(not repeatable and current == target)
        row = mini_node(groups[group], 'goal', id=goal_id, type=2, type_tab=0, mode_name=RANKED_PROGRAM_WHERE,
                        name=name, description=description, is_complete=complete, tickets=award,
                        repeatable=int(repeatable), progress_current=current, progress_max=target,
                        mission_criteria_id=0, preview_count=0, stat=unit)
        ET.SubElement(row, 'items')
        if not complete:
            groups[group].set('is_complete', '0')
    rewards = ET.SubElement(program, 'rewards')
    claims = set(progress.get('claims', ()))
    xp_type = '0' if reward_item_tab() else '1'
    choices = choice_pack_products()
    choice_ids = {option for tier, *_ in tiers if tier.pack_id in choices
                  for option in choice_pack_options(choices[tier.pack_id])}
    catalogue = choice_card_catalogue(choice_ids)
    for tier, kind, xp, badge in tiers:
        row = program_tier_row(rewards, tier, points, tier.level in claims)
        if kind == 'xp':
            row.set('name', 'XP')
            row.find('item').set('item_label_aaadeb49z9__', 'XP')
            row.find('extras/extra').attrib.update(amount=str(xp), type_index=xp_type, label='XP')
        elif badge:
            mini_node(row.find('extras'), 'extra', amount=badge, type_index=xp_type, label='XP')
        if pack := choices.get(tier.pack_id):
            exclusives = row.find('item/item_exclusives')
            for choice in pack['rounds']:
                for option in choice['options']:
                    if option in catalogue:
                        exclusives.append(program_card_item(catalogue[option], 1, tag='item_exclusive'))
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def ranked_series_index(card):
    """The series missions a card counts for (RANKED_PROGRAM_SERIES indexes)."""
    series = str(card.get('series') or '').strip().lower().removesuffix(' series')
    return [index for index, (_, _, names) in enumerate(RANKED_PROGRAM_SERIES)
            if series in {name.lower() for name in names}]


def ranked_program_units(state, record, side, card_ids):
    """The task units one finished game adds: the side's team totals and, per card of the frozen squad,
    hits and strikeouts by series."""
    stats = (record.get('stats') or {}).get(side)
    if not stats:
        return {}
    units = {}
    team = stats.get('team', {})
    for key in ('hits', 'home_runs', 'walks', 'stolen_bases', 'pitching_strikeouts', 'runs'):
        value = team.get(key)
        if type(value) is int and value > 0:
            units[key] = value
    cards = match_stat_cards(state, record, card_ids) if card_ids else {}
    for item, line in stats.get('cards', {}).items():
        card = cards.get(item)
        if not card:
            continue
        for index in ranked_series_index(card):
            for key, lane, field in ((f'series_hits_{index}', 'batting', 'hits'),
                                     (f'series_ks_{index}', 'pitching', 'pitching_strikeouts')):
                value = line.get(lane, {}).get(field)
                if type(value) is int and value > 0:
                    units[key] = units.get(key, 0) + value
    return units


def settle_ranked_program(state, view, receipt, record):
    """Add one credited, finished Ranked game to the program and pay the stops it reaches, once each."""
    forever = state['h2h'].setdefault(RANKED_MODE, {}).setdefault('forever', {})
    units = forever.setdefault('units', {})
    for key, value in ranked_program_units(state, record, view['side'], view.get('card_ids')).items():
        units[key] = mission_count(units, key) + value
    before = forever.get('points', 0)
    points = forever['points'] = ranked_program_points(units)
    claims = forever.setdefault('claims', [])
    paid = []
    profile = state.setdefault('profile', {})
    for tier, kind, xp, badge in ranked_program_tiers():
        if tier.threshold > points or tier.level in claims:
            continue
        if tier.pack_id:
            for _ in range(tier.quantity):
                grant_owned_pack(state.setdefault('pack_shop', {}), tier.pack_id)
        profile['stubs'] = profile.get('stubs', 0) + tier.stubs
        ranked_season_xp(state, xp + badge)
        claims.append(tier.level)
        paid.append(tier.level)
    receipt.update(ranked_program_points=points - before, ranked_program_claims=paid)


def ranked_reply(name, q, matcher):
    """The Ranked hub replies, only with SHOW24_PVP_DD_RANKED=1. Co-op (is_coop 1) stays empty."""
    menu = matcher.arena_menu
    if matcher.cfg.ranked_prepare is None or menu is None:
        return None
    if name == 'arena_season.view':
        flag = q.get('is_coop')
        if type(flag) in (int, str) and flag in (0, '0'):
            return envelope(ranked_ladder_view(load_state(migrate_team=False))), 'DD Ranked: season ladder'
    elif name == 'arena_home.panels':
        return envelope(home_panels(q, ranked=True)), 'DD Ranked: hub panels'
    elif name in ('arena_team_stats.view', 'arena_team_stats.view_by_username') and q.get('lb_type') == 'season':
        search = name == 'arena_team_stats.view_by_username'
        board = ranked_standings_view(load_state(migrate_team=False), matcher.name, q, search=search)
        return envelope(board), 'DD Ranked: player search' if search else 'DD Ranked: standings'
    elif name == 'arena_squad.content_season_check' and menu.ranked_view_pending() and not mini_scoped(q):
        return envelope(ranked_squad_check()), 'DD Ranked: squad check'
    elif name == 'program.view' and str(q.get('program_id')) == str(RANKED_PROGRAM_ID):
        return envelope(ranked_program_view(load_state(migrate_team=False))), 'DD Ranked: Ranked Forever Program'
    return None


def ranked_completed_innings(record, teams):
    """Innings with both halves in the game log; 0 when the log cannot be read."""
    try:
        last, scores, _ = decode_line_score(record, teams)
    except (ValueError, KeyError, TypeError, AttributeError):
        return 0
    return sum(1 for inning in range(1, last + 1) if inning in scores['home'] and inning in scores['away'])


def ranked_season_xp(state, amount):
    """Credit Season XP like a CPU game's postgame: profile XP and the season path tickets. Returns
    the XP moved."""
    if not amount:
        return 0
    profile = state.setdefault('profile', {})
    before = profile.get('xp', 0)
    profile['xp'] = max(0, min(0xffffffff, before + amount))
    moved = profile['xp'] - before
    # Same rule as a postgame: a net loss is queued as a debt that later XP repays first.
    earned = redeem_pending_xp(profile, moved)
    if earned:
        profile['program_tickets'] = program_tickets(profile) + earned
        grant_program_tiers(state, profile['program_tickets'], effective_season_path())
    return moved


def ranked_apply_xp(state, receipt, amount):
    """Credit held Season XP and note it on the match receipt."""
    moved = ranked_season_xp(state, amount)
    if moved:
        receipt['gameplay_xp'] = receipt.get('gameplay_xp', 0) + moved


def ranked_hold_xp(state, match_id, amount):
    """Settlement-gated Season XP (Show 23): XP the game grants in a Ranked postgame waits for the
    match's settlement; it is paid when the match earns game credit and dropped otherwise."""
    h2h = state.setdefault('h2h', {})
    receipt = h2h.get('matches', {}).get(match_id)
    if receipt is not None:
        if receipt.get('ranked_game_credit'):
            ranked_apply_xp(state, receipt, amount)
        return
    if match_id in h2h.get('receipts', ()):
        return      # settled long ago and out of the history: nothing more is paid
    pending = h2h.setdefault(RANKED_MODE, {}).setdefault('pending_xp', {})
    pending[match_id] = pending.get(match_id, 0) + amount
    for old in list(pending)[:-RANKED_PENDING_LIMIT]:
        del pending[old]


def ranked_grant_tier(state, tier, season_id):
    """Pay one ladder stop: its exact Stubs, every pack it holds, and a record of its banner + icon."""
    profile = state.setdefault('profile', {})
    profile['stubs'] = profile.get('stubs', 0) + tier.stubs
    shop = state.setdefault('pack_shop', {})
    for product, quantity in ranked_stop_packs(tier.level):
        for _ in range(quantity):
            grant_owned_pack(shop, product)
    cosmetics = state['h2h'].setdefault(RANKED_MODE, {}).setdefault('cosmetics', {})
    for name in ranked_cosmetics(tier.level):
        cosmetics.setdefault(name, season_id)


def ranked_count_decision(row, won):
    key = 'wins' if won else 'losses'
    row[key] = row.get(key, 0) + 1
    row['games'] = row.get('games', 0) + 1
    before = row.get('rating', RANKED_START_RATING)
    after = row['rating'] = max(0, before + (RANKED_RATING_STEP if won else -RANKED_RATING_STEP))
    row['highest_rating'] = max(row.get('highest_rating', before), after)
    return before, after


def ranked_add_box_score(row, record, side):
    team = (record.get('stats') or {}).get(side, {}).get('team', {})
    runs = record.get('totals', {}).get(side, {}).get('runs')
    totals = row.setdefault('standings_stats', {})
    # The separately accepted result header supplies runs even if the optional stat tail was dropped.
    if type(runs) is int and runs >= 0:
        totals['runs'] = totals.get('runs', 0) + runs
    # The decoder can drop an individual counter. Only combine rates from matched
    # numerators and denominators, so a missing counter does not count as zero.
    groups = (
        (None, ('hits', 'at_bats', 'total_bases', 'walks')),
        (None, ('pitching_outs',)),
        ('fielding_outs', ('errors',)),
        ('era_outs', ('earned_runs_allowed',)),
        ('whip_outs', ('hits_allowed', 'walks_allowed')),
    )
    for outs_key, fields in groups:
        values = {field: team.get(field) for field in fields}
        if outs_key is not None:
            values[outs_key] = team.get('pitching_outs')
        if all(type(value) is int and value >= 0 for value in values.values()):
            for field, value in values.items():
                totals[field] = totals.get(field, 0) + value


def ranked_record_standings_game(ranked, season, view, won, record):
    own_side = view['side']
    if own_side not in SUMMARY_SIDES:
        return
    ranked_add_box_score(season, record, own_side)
    peer_side = 'away' if own_side == 'home' else 'home'
    team = (view.get('teams') or {}).get(peer_side, {})
    username = team.get('owner_name')
    if not username:
        return
    # Ranked's peer ID is a pseudonym per match, so use its pairing name for local season history.
    key = username.casefold()
    # Append newcomers even when an older season settles after a newer one.
    # On existing saves, seed the order from the rows already on disk.
    order = ranked_standings_peer_order(ranked)
    order.setdefault(key)
    ranked['standings_peer_order'] = list(order)
    peer = season.setdefault('opponents', {}).setdefault(key, {})
    peer.update(username=username, arena_team_id=team['owner_id'], name=team['name'], location=team['location'],
                squad_attributes=team.get('squad_attributes', {}),
                **{part: team.get('primary_' + part, 0) for part in ('hue', 'saturation', 'brightness')})
    ranked_count_decision(peer, not won)
    ranked_add_box_score(peer, record, peer_side)


def settle_ranked(state, view, receipt, outcome, record):
    """Show 23's settle_ranked_rewards: a decided win or loss moves the rating and pays newly reached
    ladder stops once per season; a finished game, or a win after a complete inning, pays the held
    Season XP and (finished games only) the Ranked Forever Program and card PXP. A disputed result
    changes nothing."""
    season_id = view.get('season')
    h2h = state['h2h']
    ranked = h2h.setdefault(RANKED_MODE, {})
    held = ranked.get('pending_xp', {}).pop(view['match_id'], 0)
    receipt.update(season=season_id, ranked_game_credit=False)
    if outcome not in ('win', 'loss') or type(season_id) is not int:
        return
    won = outcome == 'win'
    season = ranked.setdefault('seasons', {}).setdefault(str(season_id), {})
    before, after = ranked_count_decision(season, won)
    ranked_record_standings_game(ranked, season, view, won, record)
    claims = season.setdefault('ladder_claims', [])
    paid_levels, stubs = [], 0
    for tier in ranked_tiers():
        if tier.threshold <= after and tier.level not in claims:
            ranked_grant_tier(state, tier, season_id)
            claims.append(tier.level)
            paid_levels.append(tier.level)
            stubs += tier.stubs
    finished = (view['settlement'].get('decided_by') == 'score' and record.get('outcome') == 'FINISHED')
    completed = ranked_completed_innings(record, view['teams']) if view.get('teams') else 0
    credit = finished or (won and completed >= RANKED_MIN_REWARD_INNINGS)
    receipt.update(rating_before=before, rating_after=after, ladder_claims=paid_levels, ladder_stubs=stubs,
                   completed_innings=completed, ranked_game_credit=credit)
    if not credit:
        return
    ranked_apply_xp(state, receipt, held)
    if finished and view['side'] in SUMMARY_SIDES:
        settle_ranked_program(state, view, receipt, record)
    if finished and view['side'] in SUMMARY_SIDES and view.get('card_ids'):
        settle_batting_pxp(state, record, won, view['match_id'],
                           card_ids=view['card_ids'], local_side=view['side'])


# ---------------------------------------------------------------- Diamond Dynasty Events (1v1, local)
# Design: work/pvp-events/design-events.md. Static evidence (01.00): dd_Events asks arena_events.view
# (stash EVENT_STASH: events.has_event, events.event.{ovr_limit, program_id, stadium_id, cumu_num_1..4},
# events.reg.state, events.over.over, events.squad.{wins, losses, cum_wins}, events.rewards.card[]),
# arena_squad.delete_event and arena_squad.view_lineup {squad_type 0} (the reward-assign list); dd_MySquad
# registers with arena_events.register and edits a second squad with squad_type 2 (swap_player /
# swap_position). Show 23's local server answers the same requests (release/show23-pc, events_reply)
# and its layout is reused here; every reply layout is still to be confirmed live.
# The event itself is a local, customizable definition: SHOW24_PVP_EVENTS_FILE or WORK/pvp-events.json,
# else DEFAULT_EVENTS. Its rules hash keys the pairing queue, so only copies with the same rules meet.
weekly_challenge = load_adjacent('weekly_challenge')
from pvp_match import DD_EVENT_STADIUM_IDS, DD_STADIUM_IDS, SHIELD_WOODS_PARK

EVENT_SQUAD_TYPE = 2
EVENT_FILE_NAME = 'pvp-events.json'
EVENT_FILE_MAX = 64 * 1024
EVENT_MAX_COUNT = 16
EVENT_REWARD_MAX = 40
EVENT_ID_TEXT = re.compile('[a-z0-9][a-z0-9-]{0,39}')
EVENT_DIFFICULTIES = ('Rookie', 'Veteran', 'All-Star', 'Hall of Fame', 'Legend')
EVENT_RARITIES = tuple(RARITY_ID)
EVENT_KEYS = {'id', 'title', 'description', 'innings', 'difficulty', 'stadium_id', 'rules', 'run',
              'streak_rewards', 'cumulative_rewards'}
EVENT_RULE_DEFAULTS = {'team_max_ovr': 99, 'player_min_ovr': 0, 'player_max_ovr': 99, 'hitter_max_ovr': 99,
                       'pitcher_max_ovr': 99, 'series': [], 'rarities': [], 'pitcher_rarities': [], 'teams': [],
                       'max_parallel_level': 0}
EVENT_PARALLEL_MAX = 5          # the highest parallel level a card reaches (restore_dd_squad)
# Stubs an events file may grant: no economy cap (owner decision 2026-12-06: "There's no point in
# capping it. We can't buy stubs." The v7 to v9 caps of 10,000 per row, 10,000 per run's streak and
# 25,000 per event id are gone). What stays is technical: a row pays a whole number from 1 to
# STUBS_MAX, the largest value the game's 32-bit Stubs fields hold, and a grant never lifts the
# balance past it (grant_stubs). Claims stay keyed by the milestone table (claim_hash), so an
# edited file does not pay the same milestone twice.
STUBS_MAX = 0x7fffffff
EVENT_STUBS_ROW_MAX = STUBS_MAX
EVENT_CUMULATIVE_KEEP = 64      # milestone tables whose cumulative progress is kept per event id
EVENT_RUN_DEFAULTS = {'max_wins': 12, 'max_losses': 2}
EVENT_REWARD_FLOORS = ((85, 'Diamond'), (80, 'Gold'), (75, 'Silver'), (65, 'Bronze'))
MOONSHOT_EVENT_ID = 'moonshot-forever'
MOONSHOT_PROGRAM_ID = 20093
MOONSHOT_PACK_LABELS = {510001: 'The Show Pack', 510005: "Ballin' is a Habit"}
MOONSHOT_TRACK = [
    {'wins': 1, 'pack': 510071},
    {'wins': 2, 'pack': 510072, 'xp': 2000},
    {'wins': 3, 'pack': 510073},
    {'wins': 4, 'pack': 514021},
    {'wins': 5, 'pack': 514022, 'quantity': 2, 'stubs': 1000},
    {'wins': 6, 'pack': 514023},
    {'wins': 7, 'pack': 514021, 'quantity': 2, 'stubs': 1000},
    {'wins': 8, 'xp': 2000},
    {'wins': 9, 'pack': 514022, 'quantity': 2},
    {'wins': 10, 'pack': 514023, 'xp': 2000},  # Inferred: the S3 pack count was not focused.
    {'wins': 11, 'pack': 514021, 'quantity': 2},
    {'wins': 12, 'xp': 2000},
    {'wins': 13, 'pack': 510005},
    {'wins': 14, 'pack': 514022, 'quantity': 2, 'stubs': 1000},
    {'wins': 15, 'pack': 514023, 'xp': 2000},  # Inferred: the S3 pack count was not focused.
    {'wins': 16, 'pack': 514021, 'quantity': 2},
    {'wins': 17, 'pack': 510005},
    {'wins': 18, 'pack': 514022, 'quantity': 2},
    {'wins': 19, 'pack': 514023, 'quantity': 2, 'xp': 2000},
    {'wins': 20, 'pack': 514021, 'quantity': 2, 'stubs': 1000},
    {'wins': 22, 'xp': 2500},
    {'wins': 25, 'pack': 514022, 'quantity': 2},
    {'wins': 28, 'pack': 510001, 'quantity': 5},
    {'wins': 30, 'pack': 510005, 'quantity': 5, 'xp': 2500},
    {'wins': 32, 'xp': 3000},
    {'wins': 35, 'pack': 514023, 'quantity': 2},
    {'wins': 38, 'xp': 4000},  # Inferred from the nearby XP stops.
    {'wins': 40, 'pack': 510001, 'quantity': 5, 'stubs': 2000},
    {'wins': 42, 'pack': 514021, 'quantity': 2},
    {'wins': 45, 'pack': 514022, 'quantity': 2},
    {'wins': 48, 'pack': 510001, 'quantity': 5, 'stubs': 4000},
    {'wins': 50, 'pack': 514023, 'quantity': 2, 'xp': 5000},
]
DEFAULT_EVENTS = {'version': 1, 'events': [{
    'id': MOONSHOT_EVENT_ID, 'title': 'Moonshot: Forever Event',
    'description': 'Never ends!',
    'innings': 3, 'difficulty': 'All-Star', 'stadium_id': SHIELD_WOODS_PARK,
    'rules': {'team_max_ovr': None, 'pitcher_rarities': ['Common']},
    'run': {'max_wins': 0, 'max_losses': 2},
    'streak_rewards': [{'wins': 2, 'ovr': [65, 74]}, {'wins': 5, 'ovr': [75, 79]},
                       {'wins': 8, 'ovr': [80, 84]}, {'wins': 10, 'ovr': [85, 89]}],
    'cumulative_rewards': MOONSHOT_TRACK,
}]}


class DDEvent(NamedTuple):
    id: str
    title: str
    description: str
    innings: int
    difficulty: str
    stadium_id: int | None
    rules: dict
    max_wins: int
    max_losses: int
    streak: tuple
    cumulative: tuple
    rules_hash: str
    #: Keys the cumulative progress and claims: the id and the milestone table only (v7 review F3).
    claim_hash: str = ''
    #: The rules hash before F3 (title and description included); its v7 progress is folded in once.
    legacy_hash: str = ''

    def match_info(self):
        """What the pairing search carries about the event (pvp_match.search_settings, identity)."""
        return dict(id=self.id, rules_hash=self.rules_hash, innings=self.innings, difficulty=self.difficulty,
                    stadium_id=self.stadium_id)


def event_text(value, limit, what, *, required=True):
    if value is None and not required:
        return ''
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable() or '^' in value:
        raise ValueError(f'{what} must be 1 to {limit} printable characters without ^')
    return value


def event_int(value, low, high, what):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{what} must be a whole number from {low} to {high}')
    return value


def event_band_rarity(ovr):
    return next(rarity for floor, rarity in EVENT_REWARD_FLOORS if ovr >= floor)


def event_rewards(rows, what, *, allow_bands=False, allow_badges=False):
    if not isinstance(rows, list) or len(rows) > EVENT_REWARD_MAX:
        raise ValueError(f'{what} must be a list of at most {EVENT_REWARD_MAX} rewards')
    out, seen = [], set()
    packs = set(SHOP_PACKS) | set(choice_pack_products())
    kinds_allowed = {'stubs', 'pack', 'card'}
    if allow_bands:
        kinds_allowed.add('ovr')
    if allow_badges:
        kinds_allowed.add('xp')
    for row in rows:
        if not isinstance(row, dict) or not row.keys() <= {'wins', 'quantity', *kinds_allowed}:
            raise ValueError(f'{what}: each reward has wins and reward fields from ' + ', '.join(sorted(kinds_allowed)))
        wins = event_int(row.get('wins'), 1, 999, f'{what} wins')
        kinds = row.keys() & kinds_allowed
        items = kinds & {'pack', 'card'}
        if (not kinds or wins in seen or len(items) > 1 or (not allow_badges and len(kinds) != 1)
                or ('quantity' in row and not items)):
            raise ValueError(f'{what}: each win count needs a unique row with valid rewards')
        seen.add(wins)
        reward = {'wins': wins}
        for kind, limit in (('stubs', EVENT_STUBS_ROW_MAX), ('xp', 0xffffffff)):
            if kind in kinds:
                reward[kind] = event_int(row[kind], 1, limit, f'{what} {kind}')
        if 'ovr' in kinds:
            band = row['ovr']
            if not isinstance(band, list) or len(band) != 2:
                raise ValueError(f'{what}: ovr must be [low, high]')
            low = event_int(band[0], 65, 99, f'{what} minimum ovr')
            high = event_int(band[1], low, 99, f'{what} maximum ovr')
            if event_band_rarity(low) != event_band_rarity(high):
                raise ValueError(f'{what}: an ovr band must be within a single rarity')
            reward['ovr'] = [low, high]
        if items:
            kind, = items
            item = event_int(row[kind], 1, 0xffffffff, f'{what} {kind}')
            if kind == 'pack' and item not in packs:
                raise ValueError(f'{what}: pack {item} is not a pack of this server')
            if kind == 'card' and card_by_id(item) is None:
                raise ValueError(f'{what}: card {item} is not in the card catalogue')
            reward.update({kind: item, 'quantity': event_int(row.get('quantity', 1), 1, 10, f'{what} quantity')})
        out.append(reward)
    return tuple(sorted(out, key=lambda reward: reward['wins']))


def event_series_key(text):
    name = re.sub(r'[^a-z0-9]+', '', str(text or '').lower())
    return 'liveseries' if name in ('live', 'liveseries') else name


def validate_event_definition(raw):
    if not isinstance(raw, dict) or not raw.keys() <= EVENT_KEYS or not {'id', 'title'} <= raw.keys():
        raise ValueError('an event needs id and title, and only the documented fields')
    event_id = raw['id']
    if not isinstance(event_id, str) or not EVENT_ID_TEXT.fullmatch(event_id):
        raise ValueError('event id: 1 to 40 lower-case letters, digits or hyphens')
    title = event_text(raw['title'], 40, 'event title')
    description = event_text(raw.get('description'), 400, 'event description', required=False)
    innings = event_int(raw.get('innings', 3), 1, 9, 'event innings')
    difficulty = raw.get('difficulty', 'All-Star')
    if difficulty not in EVENT_DIFFICULTIES:
        raise ValueError('event difficulty must be one of ' + ', '.join(EVENT_DIFFICULTIES))
    stadium = raw.get('stadium_id')
    if stadium is not None and (type(stadium) is not int or stadium not in DD_EVENT_STADIUM_IDS):
        raise ValueError('event stadium_id must be 0 to 29, 77 or 99 (Shield Woods Park)')
    rules_raw = raw.get('rules', {})
    if not isinstance(rules_raw, dict) or not rules_raw.keys() <= EVENT_RULE_DEFAULTS.keys():
        raise ValueError('event rules take only ' + ', '.join(sorted(EVENT_RULE_DEFAULTS)))
    rules = {**EVENT_RULE_DEFAULTS, **rules_raw}
    if rules['team_max_ovr'] is not None:
        event_int(rules['team_max_ovr'], 0, 99, 'rules.team_max_ovr')
    for key in ('player_min_ovr', 'player_max_ovr', 'hitter_max_ovr', 'pitcher_max_ovr'):
        event_int(rules[key], 0, 99, f'rules.{key}')
    if rules['player_min_ovr'] > rules['player_max_ovr']:
        raise ValueError('rules.player_min_ovr is above rules.player_max_ovr')
    # Parallel levels boost a card's ratings: an event plays without them unless its rules allow
    # them (v6 combined review N7). Both squads are frozen and checked with this cap.
    event_int(rules['max_parallel_level'], 0, EVENT_PARALLEL_MAX, 'rules.max_parallel_level')
    for key in ('series', 'rarities', 'pitcher_rarities', 'teams'):
        if not isinstance(rules[key], list) or len(rules[key]) > 40:
            raise ValueError(f'rules.{key} must be a list of at most 40 entries')
    if any(not isinstance(name, str) or not 0 < len(name) <= 40 for name in rules['series']):
        raise ValueError('rules.series entries are series names')
    for key in ('rarities', 'pitcher_rarities'):
        if any(name not in EVENT_RARITIES for name in rules[key]):
            raise ValueError(f'rules.{key} entries must be ' + ', '.join(EVENT_RARITIES))
    for team in rules['teams']:
        if not (type(team) is int and 0 <= team <= 29 or isinstance(team, str) and re.fullmatch('[A-Z]{2,3}', team)):
            raise ValueError('rules.teams entries are MLB team ids (0 to 29) or short names such as NYY')
    rules = {**rules, 'series': sorted({event_series_key(name) for name in rules['series']}),
             'rarities': sorted(set(rules['rarities'])), 'pitcher_rarities': sorted(set(rules['pitcher_rarities'])),
             'teams': sorted(set(rules['teams']), key=str)}
    run_raw = raw.get('run', {})
    if not isinstance(run_raw, dict) or not run_raw.keys() <= EVENT_RUN_DEFAULTS.keys():
        raise ValueError('event run takes only max_wins and max_losses')
    run = {**EVENT_RUN_DEFAULTS, **run_raw}
    max_wins = event_int(run['max_wins'], 0, 30, 'run.max_wins')
    max_losses = event_int(run['max_losses'], 1, 5, 'run.max_losses')
    streak = event_rewards(raw.get('streak_rewards', []), 'streak_rewards', allow_bands=True)
    if max_wins and any(reward['wins'] > max_wins for reward in streak):
        raise ValueError('a streak reward needs more wins than a run allows')
    cumulative = event_rewards(raw.get('cumulative_rewards', []), 'cumulative_rewards', allow_badges=True)
    canonical = dict(id=event_id, title=title, description=description, innings=innings, difficulty=difficulty,
                     stadium_id=stadium, rules=rules, max_wins=max_wins, max_losses=max_losses,
                     streak=streak, cumulative=cumulative)
    # The rules hash (queue key, run binding) covers what plays and pays, not the shown text: editing
    # the title or description neither splits the queue nor ends an entry (v7 review F3).
    played = {key: value for key, value in canonical.items() if key not in ('title', 'description')}
    return DDEvent(**canonical, rules_hash=canonical_hash(played),
                   claim_hash=canonical_hash(dict(id=event_id, cumulative=cumulative)),
                   legacy_hash=canonical_hash(canonical))


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def load_event_definitions(raw):
    if not isinstance(raw, dict) or raw.get('version') != 1 or not raw.keys() <= {'version', 'active', 'events'}:
        raise ValueError('the events file needs "version": 1, "events": [...] and optionally "active"')
    rows = raw.get('events')
    if not isinstance(rows, list) or not 1 <= len(rows) <= EVENT_MAX_COUNT:
        raise ValueError(f'the events file lists 1 to {EVENT_MAX_COUNT} events')
    events = {}
    for row in rows:
        event = validate_event_definition(row)
        if event.id in events:
            raise ValueError(f'event id {event.id} is listed twice')
        events[event.id] = event
    active = raw.get('active', next(iter(events)))
    if active not in events:
        raise ValueError('"active" must name one of the listed events')
    return events, active


def read_event_file(path, what='events file'):
    """The bytes of an events file (or the Battle Royale rules file, ``what`` names it in the
    messages), at most EVENT_FILE_MAX of them (v6 combined review N5): opened once (non-blocking, so
    a FIFO cannot hang the start), refused unless it is a regular file, and read only up to one byte
    past the limit before anything parses it."""
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ValueError(f'the {what} could not be read ({error.strerror or error})') from None
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f'the {what} is not a regular file')
        try:
            data = handle.read(EVENT_FILE_MAX + 1)
        except OSError as error:
            raise ValueError(f'the {what} could not be read ({error.strerror or error})') from None
    if len(data) > EVENT_FILE_MAX:
        raise ValueError(f'the {what} is larger than {EVENT_FILE_MAX} bytes')
    return data


def events_configuration(env):
    """(events by id, active id) from SHOW24_PVP_EVENTS_FILE, WORK/pvp-events.json or the default."""
    named = env.get('SHOW24_PVP_EVENTS_FILE', '').strip()
    path = Path(named) if named else Path(WORK) / EVENT_FILE_NAME
    raw = DEFAULT_EVENTS
    if named or path.exists():
        data = read_event_file(path)
        try:
            raw = json.loads(data.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
            raise ValueError(f'the events file is not valid JSON ({error})') from None
    events, active = load_event_definitions(raw)
    chosen = env.get('SHOW24_PVP_EVENT', '').strip()
    if chosen:
        if chosen not in events:
            raise ValueError('SHOW24_PVP_EVENT must name an event of the events file')
        active = chosen
    return events, active


EVENTS_SETUP = {}       # 'events': {id: DDEvent}, 'active': id; filled when SHOW24_PVP_DD_EVENTS=1


def active_event():
    events = EVENTS_SETUP.get('events')
    return events[EVENTS_SETUP['active']] if events else None


def event_data(state, event, *, create=False):
    if not create:
        return state.get('h2h', {}).get('events', {}).get(event.id, {})
    return state.setdefault('h2h', {}).setdefault('events', {}).setdefault(event.id, {})


def event_saved_progress(data, event):
    """{wins, claims} of the event's current milestone table, with the progress a save made before
    claim keys (v7 review F3) folded in: the v7 entry under the old rules hash (title and description
    included) and the older per-id fields ``cumulative_wins`` / ``cumulative_claims``. Read only."""
    entry = data.get('cumulative', {}).get(event.claim_hash)
    sources = [entry]
    if 'cumulative_stubs' not in data:          # not folded in yet
        sources += [data.get('cumulative', {}).get(event.legacy_hash),
                    {'wins': data.get('cumulative_wins'), 'claims': data.get('cumulative_claims')}]
    wins, claims = 0, set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        if type(source.get('wins')) is int and source['wins'] > 0:
            wins = max(wins, source['wins'])
        if isinstance(source.get('claims'), list):
            claims.update(win for win in source['claims'] if type(win) is int and 0 < win < 1000)
    return {'wins': wins, 'claims': sorted(claims)}


def event_cumulative(data, event, *, create=False):
    """The cumulative wins and claimed milestones of an event's current milestone table. They are
    keyed by the claim hash (the id and the milestone table, v7 review F3): editing the title, the
    description or the rules keeps them, and a file with another milestone table starts its own
    count, which cannot pay again for wins already rewarded (v6 combined review N6). The Stubs its
    cumulative rewards paid are tallied per id (``cumulative_stubs``; no cap since the owner decision of
    2026-12-06; the field also marks a save whose older progress is folded in). The first write folds
    in a save's older progress, so the built-in event's milestones never pay twice. The newest
    EVENT_CUMULATIVE_KEEP tables are kept."""
    if not create:
        return event_saved_progress(data, event)
    versions = data.setdefault('cumulative', {})
    if 'cumulative_stubs' not in data:
        merged = event_saved_progress(data, event)
        versions.pop(event.legacy_hash, None)
        data.pop('cumulative_wins', None)
        data.pop('cumulative_claims', None)
        versions[event.claim_hash] = merged
        # Stubs already paid: the claimed rows of this table (exact for the built-in event; the tables
        # of other saved versions are unknown and count nothing).
        data['cumulative_stubs'] = sum(reward.get('stubs', 0) for reward in event.cumulative
                                       if reward['wins'] in merged['claims'])
    entry = versions.setdefault(event.claim_hash, {'wins': 0, 'claims': []})
    while len(versions) > EVENT_CUMULATIVE_KEEP:
        del versions[next(key for key in versions if key != event.claim_hash)]
    return entry


def event_card_allowed(event, card):
    rules = event.rules
    ovr = card['ovr']
    hitter = bool(card.get('is_hitter'))
    if not rules['player_min_ovr'] <= ovr <= rules['player_max_ovr']:
        return False
    if ovr > (rules['hitter_max_ovr'] if hitter else rules['pitcher_max_ovr']):
        return False
    if rules['series'] and event_series_key(card.get('series')) not in rules['series']:
        return False
    rarities = rules['pitcher_rarities'] if not hitter and rules['pitcher_rarities'] else rules['rarities']
    if rarities and card.get('rarity') not in rarities:
        return False
    if rules['teams'] and card.get('team_id') not in rules['teams'] and card.get('team_short_name') not in rules['teams']:
        return False
    return True


def event_pool(state, event):
    return [card for card in playable_cards(state) if card['quantity'] > 0 and event_card_allowed(event, card)]


def event_squad_ovr(squad):
    everyone = [card for group in current_squad(squad) for card in group]
    return sum(card['ovr'] for card in everyone) // max(1, len(everyone))


def generate_event_squad(event, pool):
    """The best complete eligible squad within the team overall cap: card overalls are capped
    step by step until the squad's average meets it."""
    best = sorted(pool, key=lambda card: (-card['ovr'], card['item_id']))
    squad = None
    for cap in range(99, -1, -1):
        capped = [card for card in best if card['ovr'] <= cap]
        if squad is not None and len(capped) == len(best) and cap < 99:
            continue
        squad = fill_event_squad(capped, best)
        try:
            validate_event_squad(event, squad, pool)
            return squad
        except ValueError:
            pass
    return squad


def fill_event_squad(pool, everyone):
    squad = default_squad(pool)
    positions = {position for _, position in squad['lineup']}
    used = set(squad_ids(squad))
    players = {card.get('roster_player_id') for card in everyone if card['item_id'] in used}
    for position in sorted(set(SLOT_TEXT) - positions):
        candidates = [card for card in pool if card.get('is_hitter') and card['item_id'] not in used
                      and card.get('roster_player_id') not in players]
        if not candidates:
            break
        card = next((card for card in candidates if SLOT_TEXT[position] in
                     {text.strip() for text in str(card.get('display_secondary_positions') or '').split(',')}),
                    candidates[0])
        squad['lineup'].append([card['item_id'], position])
        used.add(card['item_id'])
        players.add(card.get('roster_player_id'))
    return squad


def validate_event_squad(event, squad, inventory):
    """Raise ValueError with the player's message unless ``squad`` is a complete eligible event squad."""
    if isinstance(squad, dict):
        squad = {group: squad.get(group, []) for group in _DD_ROSTER_SIZES}
    try:
        ids = dd_roster_ids(squad)
    except ValueError:
        raise ValueError('Fill every slot in your Event squad.') from None
    eligible = {card['item_id']: card for card in inventory if event_card_allowed(event, card)}
    if any(item not in eligible for item in ids):
        raise ValueError('Use eligible players in every Event squad slot.')
    if len({eligible[item]['roster_player_id'] for item in ids}) != 26:
        raise ValueError('Use only one card per player in your Event squad.')
    if (any(not eligible[item].get('is_hitter') for item in ids[:13])
            or any(eligible[item]['display_position'] != 'SP' for item in squad['starters'])
            or any(eligible[item]['display_position'] not in ('RP', 'CP') for item in squad['relief'])):
        raise ValueError('Use eligible hitters, starters and relievers in their roster groups.')
    cap = event.rules['team_max_ovr']
    if cap is not None and sum(eligible[item]['ovr'] for item in ids) // len(ids) > cap:
        raise ValueError(f'Your team exceeds the Event limit of {cap} OVR.')
    return squad


def edit_event_squad(squad, query, name, pool):
    from copy import deepcopy
    editable = deepcopy(squad)
    used = {position for _, position in editable['lineup']}
    editable['lineup'].extend([0, position] for position in sorted(set(SLOT_TEXT) - used))
    for group in ('bench', 'starters', 'relief'):
        editable[group].extend([0] * (_DD_ROSTER_SIZES[group] - len(editable[group])))
    if name == 'arena_squad.assign_player':
        changed = assign_squad_slot(editable, query, owned_ids={card['item_id'] for card in pool})
    else:
        changed = swap_squad_slots(editable, query)
    if not changed:
        return None
    editable['lineup'] = [row for row in editable['lineup'] if row[0]]
    for group in ('bench', 'starters', 'relief'):
        editable[group] = [item for item in editable[group] if item]
    return editable


def event_streak_cards(event, *, preview=False):
    """Draw cards for a new entry or deterministic representatives for the dashboard."""
    bands = [(row['wins'], row['ovr']) for row in event.streak if 'ovr' in row]
    if not bands:
        return {}
    live = [card for card in all_cards() if card.get('roster_player_id', 0) > 0
            and event_series_key(card.get('series')) == 'liveseries']
    # Inferred: each band can show a stable representative before the entry has drawn its cards.
    seed = f'dashboard-preview:{event.id}' if preview else secrets.token_hex(16)
    draws = {}
    for wins, (low, high) in bands:
        rarity = event_band_rarity(low)
        pool = sorted(card['item_id'] for card in live if low <= card['ovr'] <= high and card['rarity'] == rarity)
        if not pool:
            if preview:
                continue
            raise ValueError(f'The card catalogue has no {low}-{high} OVR Live Series {rarity} reward.')
        draw = int(canonical_hash((seed, wins)), 16) % len(pool)
        draws[str(wins)] = pool[draw]
    return draws


def event_reward_text(reward):
    if 'ovr' in reward:
        low, high = reward['ovr']
        return f'{low}-{high} Live Series {event_band_rarity(low)}'
    parts = []
    quantity = reward.get('quantity', 1)
    suffix = f' x{quantity}' if quantity > 1 else ''
    if 'card' in reward:
        card = card_by_id(reward['card'])
        name = f'{card["ovr"]} {card["name"]}' if card else f'card {reward["card"]}'
        parts.append(name + suffix)
    if 'pack' in reward:
        pack = SHOP_PACKS.get(reward['pack'])
        name = pack.name if pack else choice_pack_products().get(reward['pack'], {}).get('name', 'Pack')
        parts.append(name + suffix)
    parts.extend(f'{reward[key]:,} {label}' for key, label in (('stubs', 'Stubs'), ('xp', 'XP')) if key in reward)
    return ' + '.join(parts)


def event_description(event):
    rules = event.rules
    lines = [event.description] if event.description else []
    if rules['series']:
        lines.append('Series: ' + ', '.join(rules['series']))
    if rules['teams']:
        lines.append('Teams: ' + ', '.join(str(team) for team in rules['teams']))
    if rules['rarities']:
        lines.append('Rarities: ' + ', '.join(rules['rarities']))
    if rules['pitcher_rarities']:
        if (not any(rules[key] for key in ('series', 'teams', 'rarities', 'player_min_ovr'))
                and rules['player_max_ovr'] == rules['hitter_max_ovr'] == 99):
            lines.append('Batters: Any Batters')
        lines.append('Pitchers: ' + ', '.join(rules['pitcher_rarities']) + ' Pitchers Only')
    if event.stadium_id == SHIELD_WOODS_PARK:
        lines.append('Stadium: Shield Woods Park')
    if rules['player_min_ovr']:
        lines.append(f'Min Player Overall: {rules["player_min_ovr"]} OVR')
    if rules['player_max_ovr'] < 99 or rules['team_max_ovr'] is not None:
        lines.append(f'Max Player Overall: {rules["player_max_ovr"]} OVR')
    if rules['team_max_ovr'] is not None:
        lines.append(f'Max Team Overall: {rules["team_max_ovr"]} OVR')
    run_end = f'{event.max_losses} losses end a run'
    if event.max_wins:
        run_end += f'; {event.max_wins} wins complete it'
    lines.extend((f'{event.innings}-Inning Games', f'Difficulty: {event.difficulty}',
                  (f'Parallel levels up to {rules["max_parallel_level"]}' if rules['max_parallel_level']
                   else 'No parallel boosts'), run_end, 'Free Entries'))
    return '^n^'.join(lines)


def event_dashboard(state, event):
    """arena_events.view, read into EVENT_STASH (Show 23 layout; inferred for Show 24)."""
    response = ET.Element('response')
    events = mini_node(response, 'events', has_event=int(event is not None))
    if event is None:
        return mini_xml(response)
    data = event_data(state, event)
    run = data.get('runs', {}).get(str(data.get('active_run')), {})
    cumulative = event_cumulative(data, event)
    wins = cumulative.get('wins', 0)
    preview = [reward['wins'] for reward in event.cumulative if reward['wins'] > wins][:4]
    last = event.cumulative[-1]['wins'] if event.cumulative else 0
    preview.extend([last] * (4 - len(preview)))
    mini_node(events, 'reg', state=2 if run else 1)
    mini_node(events, 'over', over=0)
    squad = mini_node(events, 'squad', cum_wins=wins)
    if run:
        squad.attrib.update(wins=str(run.get('wins', 0)), losses=str(run.get('losses', 0)))
    ET.SubElement(events, 'rewards')
    # dd_Events stashes this value for dd_MySquad's numeric squad OVR comparison.
    # Use the maximum OVR for uncapped Events so the client always has a numeric operand.
    cap = event.rules['team_max_ovr']
    detail = mini_node(events, 'event', name=event.title, id=event.id, description=event_description(event),
                       texture='EVENT_FORMAT24',
                       stadium_id=event.stadium_id or 0, program_id=event_program_id(event),
                       ovr_limit=99 if cap is None else cap,
                       end_time=0, innings=event.innings,
                       difficulty=event.difficulty, tickets_earned=wins,
                       **{f'cumu_num_{index}': count for index, count in enumerate(preview, 1)})
    streaks = ET.SubElement(detail, 'streak_rewards')
    draws = run.get('streak_cards', {}) if run else event_streak_cards(event, preview=True)
    for reward in event.streak:
        wins_num = reward['wins']
        # 01.00 dd_Events indexes this streak row for the tile (FRONTEND.PS4 0x1340f8).
        item = draws.get(str(wins_num)) if 'ovr' in reward else None
        card = card_by_id(item) if item else None
        rarity_id = RARITY_ID[event_band_rarity(reward['ovr'][0])] if 'ovr' in reward else 0
        row = program_card_item(card, 1, tag='streak') if card is not None else ET.Element('streak')
        row.attrib.update(wins=str(wins_num), wins_num=str(wins_num), rarity_id=str(rarity_id),
                          short_description=event_reward_text(reward))
        streaks.append(row)
    totals = ET.SubElement(detail, 'cumulative_rewards')
    for reward in event.cumulative:
        mini_node(totals, 'cumulative', wins=reward['wins'], claimed=int(reward['wins'] in cumulative.get('claims', ())),
                  short_description=event_reward_text(reward))
    return mini_xml(response)


def event_program_id(event):
    return MOONSHOT_PROGRAM_ID if event and event.id == MOONSHOT_EVENT_ID and event.cumulative else 0


def moonshot_program_view(state, event):
    """The stock Program screen, with cumulative wins as the tickets."""
    PROGRAM_MOMENT_CONTEXT.set(None)
    PROGRAM_MOMENT_LAUNCH.set(None)
    BROWSER_MOMENT_CONTEXT.set(())
    progress = event_cumulative(event_data(state, event), event)
    total = event.cumulative[-1]['wins']
    wins = progress['wins']
    reached = sum(reward['wins'] <= wins for reward in event.cumulative)
    next_level = min(len(event.cumulative), reached + 1)
    fields = program_fields({})
    description = 'Win games in Moonshot to earn cumulative rewards.'
    fields.update(id=MOONSHOT_PROGRAM_ID, name=event.title, name_short=event.title,
                  subtitle=description, description=description, progress_subtitle='Wins',
                  ui_type=4,  # 01.00 Programs_RewardList_Content: threshold format 4 is "WINS".
                  tickets_earned=wins, total_program_tickets=total, max_program_tickets=total, max_tickets=total,
                  percent_complete=min(wins, total) * 100 // total, is_complete=int(wins >= total),
                  current_level=max(1, reached), next_level=next_level,
                  xp_to_next_level=max(0, event.cumulative[next_level - 1]['wins'] - wins),
                  xp_earned=wins, xp_earned_apao34n_=wins, reward_unlocks_aaaa0aaa_yvx=reached,
                  has_unlimited_reward='False', just_completed_program='False', max_bonus_tickets=total)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    program_goal(program, min(wins, total), maximum=total, goal_name='Win Moonshot Games', show_xp_tier=False)
    rewards = ET.SubElement(program, 'rewards')
    choices = choice_pack_products()
    choice_ids = {option for reward in event.cumulative if reward.get('pack') in choices
                  for option in choice_pack_options(choices[reward['pack']])}
    catalogue = choice_card_catalogue(choice_ids)
    claims = set(progress['claims'])
    xp_type = '0' if reward_item_tab() else '1'
    for level, reward in enumerate(event.cumulative, 1):
        threshold = reward['wins']
        pack_id = reward.get('pack', 0)
        quantity = reward.get('quantity', 1)
        stubs = reward.get('stubs', 0)
        card = card_by_id(reward['card']) if 'card' in reward else None
        row = program_tier_row(rewards, PathTier(level, threshold, stubs, pack_id, card, quantity=quantity),
                               wins, threshold in claims)
        item = row.find('item')
        if card:
            item.set('quantity', str(quantity))
        if label := MOONSHOT_PACK_LABELS.get(pack_id):
            row.set('name', label)
            item.attrib.update(name=label, item_label_aaadeb49z9__=label)
        if 'xp' in reward:
            extras = row.find('extras')
            if not (pack_id or card or stubs):
                row.set('name', 'XP')
                item.attrib.update(name='XP', item_label_aaadeb49z9__='XP',
                                   description='XP earned for winning Moonshot games.')
                extra = extras.find('extra')
                extra.attrib.update(amount=str(reward['xp']), type_index=xp_type, label='XP')
            else:
                mini_node(extras, 'extra', amount=reward['xp'], type_index=xp_type, label='XP')
        if pack_id in choices:
            previews = (catalogue[option] for group in choices[pack_id]['rounds'] for option in group['options']
                        if option in catalogue)
        elif pack_id in (510071, 510072, 510073):
            previews = (card_by_id(draw.item_id) for draw in SHOP_PACKS[pack_id].draws)
        else:
            continue
        for preview in previews:
            if preview is not None:
                item.find('item_exclusives').append(program_card_item(preview, 1, tag='item_exclusive'))
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


MOONSHOT_INFO_TITLE = 'Detailed Event Info'
MOONSHOT_INFO = (
    'Events let you build a team around a theme and earn rewards for winning games.',
    'Moonshot: Forever Event',
    'Never ends!',
    'Use any batters and Common pitchers only. Games are 3 innings on All-Star at Shield Woods Park. Entry is free.',
    'Cumulative Wins Rewards (Earn Once)',
    'Every win counts toward View Rewards. You keep your cumulative wins and claimed rewards when an entry ends.',
    'Streak Rewards (Repeatable)',
    'Earn a Live Series player at 2, 5, 8, and 10 wins in each entry.',
    'Themed Event Progress',
    'Moonshot is the active local event. Its cumulative rewards carry over between Moonshot entries.',
    'FAQ',
    'Do I need to win every game in a row? No. A 10-1 record earns all four streak rewards.',
    'Where can I see my rewards? Open View Rewards for cumulative rewards or look at Win Rewards for entry rewards.',
    'Can I sell the pitchers from the Moonshot packs? Those cards stay in your collection.',
    'Double Elimination',
    'Two losses end your entry. Enter again for free with any eligible squad. Your new entry starts at 0-0.',
)


EVENT_STANDINGS_REQUESTS = ('arena_events.view_stats', 'arena_events.view_stats_friends')
EVENT_STANDINGS_PAGE_SIZE = 18
EVENT_PROFILE_REQUESTS = ('universal_profile.view', 'online.universal_profile_stats')


def event_standings_accounts(waiting, friend_rows):
    """Display-only name matches. The v10 service does not bind open games to presence tags."""
    from pvp_match import name_key

    friend_names = Counter(name_key(row['listed_name']) for row in friend_rows)
    queue_names = Counter(name_key(row['name']) for row in waiting)
    accounts = {}
    for row in friend_rows:
        key = name_key(row['listed_name'])
        if friend_names[key] == queue_names[key] == 1 and not (row.get('contested') or row.get('new_tag')):
            accounts[key] = row['account']
    return accounts


def event_standings_row(name, player_id, entries, wins, losses):
    games = wins + losses
    # Inferred from the Show 23-based local board: wins as rating; the retail formula is unknown.
    return dict(username=name, player_id=player_id, rating=wins, entries=entries, g=games, w=wins, l=losses,
                winpct=f'{(100 * wins / games if games else 0):.5f}')


def event_queue_profile_ids(waiting, accounts, excluded):
    """Local IDs for rows without a friend account, within the client's signed 32-bit selection."""
    from pvp_match import name_key

    ids = {}
    for row in sorted(waiting, key=lambda row: row['game_id']):
        if name_key(row['name']) in accounts:
            continue
        game_id = row['game_id']
        number = int(game_id[-8:], 16)
        account = (1 << 30) | (number & 0x3fffffff)
        while account in excluded:
            account = (1 << 30) | ((account + 1) & 0x3fffffff)
        ids[game_id] = account
        excluded.add(account)
    return ids


def event_standings(data, name, query, waiting, friend_rows, *, friends_only, profile_rows=None):
    """Current queue, oldest first, followed by the local player's accumulated record."""
    from pvp_match import name_key

    def positive_int(key, default):
        value = query.get(key)
        return value if type(value) is int and value > 0 else default

    response = ET.Element('response')
    runs = data.get('runs', {})
    accounts = event_standings_accounts(waiting, friend_rows)
    queue_ids = {} if friends_only else event_queue_profile_ids(
        waiting, accounts, {ACCOUNT_ID & 0xffffffff, *(row['account'] & 0xffffffff for row in friend_rows)})
    rows = []
    for row in waiting:
        account = accounts.get(name_key(row['name']))
        if account is None:
            if friends_only:
                continue
            account = queue_ids[row['game_id']]
        rows.append(event_standings_row(row['name'], account, 1, row['wins'], row['losses']))
    own_slots = 1 if runs else 0
    limit = positive_int('limit', len(rows) + own_slots)
    rows = rows[:limit - own_slots]
    waiting_count = len(rows)
    own = None
    if runs:
        wins = sum(run.get('wins', 0) for run in runs.values())
        losses = sum(run.get('losses', 0) for run in runs.values())
        own = event_standings_row(name, ACCOUNT_ID, len(runs), wins, losses)
        rows.append(own)
    # Both native PS4 request hooks send 15; the PS5 capture shows 18.
    per_page = min(positive_int('per_page', EVENT_STANDINGS_PAGE_SIZE), EVENT_STANDINGS_PAGE_SIZE)
    total_pages = max(1, (len(rows) + per_page - 1) // per_page)
    page = min(positive_int('page', 1), total_pages)
    start = (page - 1) * per_page
    visible = rows[start:start + per_page]
    leaderboard = mini_node(response, 'leaderboard', total=len(visible), page=page, total_pages=total_pages)
    columns = ET.SubElement(response, 'leaderboard_columns')
    for column in ('rank', 'username', 'rating', 'entries', 'g', 'w', 'l', 'winpct'):
        mini_node(columns, 'column', name=column, display_name='ONLINE ID' if column == 'username' else column.upper())
    mine = ET.SubElement(response, 'my_stats')
    for rank, row in enumerate(visible, start + 1):
        mini_node(leaderboard, 'player', rank=rank, **row)
        if profile_rows is not None and row is not own:
            # Both profile hooks write the remote selection from a 32-bit field.
            profile_rows[row['player_id'] & 0x7fffffff] = row
    if own is not None:
        mini_node(mine, 'player', rank=len(rows), **own)
    kind = f'DD Events: standings, {"Friends" if friends_only else "All"} page {page}/{total_pages}, '
    return envelope(mini_xml(response)), f'{kind}{len(visible)} rows, {waiting_count} waiting'


def event_leaderboard_profile(name, row):
    """Only fields already sent to this connection in the selected leaderboard page."""
    response = ET.Element('response')
    username, player_id = row['username'], row['player_id']
    if name == 'universal_profile.view':
        # Native profile reader 0xa11c00 normalizes these inputs for ol_UniversalProfile.
        mini_node(response, 'universal_profile', username=username)
        mini_node(response, 'player_stats', games_played=row['g'])
        mini_node(response, 'player_profile', rating=row['rating'], wins=row['w'], losses=row['l'])
        kind = 'DD Events: leaderboard profile'
    else:
        # DD_TEAM_INFO.arena_team displays name/location and rating. Use the Online ID as the
        # display name in this panel, since the board carries no opponent team metadata.
        mini_node(response, 'arena_team', name=username, rating=row['rating'], acctId=player_id)
        kind = 'DD Events: leaderboard profile stats'
    return envelope(mini_xml(response)), kind


def event_lineup(state, event, squad):
    xml = lineup_reply(current_squad(squad), {**state.get('arena_team', {}), 'name': 'Event Squad'}, mini=True,
                       parallels=owned_parallel_levels(state))
    root = ET.fromstring(xml or '<response><arena_lineups><stats ovr="0"/><lineup/><bench/><starters/><relief/>'
                                '</arena_lineups></response>')
    lineup = root.find('arena_lineups')
    cap = event.rules['team_max_ovr']
    if cap is None:
        lineup.attrib.pop('ovr_limit', None)
    else:
        lineup.set('ovr_limit', str(cap))
    return mini_xml(root)


def event_refuse(message):
    return envelope(status=1, message=escape_mini_attr(message)), 'DD Events: refused'


EVENT_SQUAD_REQUESTS = ('arena_squad.view_lineup', 'arena_squad.get_filter', 'arena_squad.generate_lineup',
                        'arena_squad.filter_inventory', 'arena_squad.view_inventory', 'arena_squad.rarity_counts',
                        'arena_squad.assign_player', 'arena_squad.swap_player', 'arena_squad.swap_position')


def events_reply(name, q, player_name, waiting=(), friend_rows=(), *, profile_rows=None, pending=()):
    """The Events hub and the event squad (squad_type 2), or None for other requests. ``waiting``:
    the players waiting in the event's queue (pvp_match.events_waiting_rows), for the leaderboard.
    ``pending``: the (event id, run) of results still settling."""
    event = active_event()
    if name == 'program.view' and event_program_id(event) and str(q.get('program_id')) == str(MOONSHOT_PROGRAM_ID):
        return envelope(moonshot_program_view(load_state(migrate_team=False), event)), 'DD Events: Moonshot Rewards'
    if (name == 'document.view_by_title' and event_program_id(event)
            and str(q.get('document_category', '')).casefold() == 'dd_event'
            and str(q.get('title', '')).casefold() == MOONSHOT_INFO_TITLE.casefold()):
        # ol_Handbook (01.00 0x3360f0) passes DD_EVENT / Detailed Event Info. The
        # native reply hook at 0xd4bc4c reads the document element's text for the scrollable page.
        response = ET.Element('response')
        ET.SubElement(response, 'document').text = '^n^'.join(MOONSHOT_INFO)
        return envelope(mini_xml(response)), 'DD Events: Moonshot Event Info'
    event_rpc = name.startswith('arena_events.') or name == 'arena_squad.delete_event'
    if not event_rpc and not (name in EVENT_SQUAD_REQUESTS and str(q.get('squad_type')) == str(EVENT_SQUAD_TYPE)):
        return None
    if name == 'arena_events.view':
        state = load_state(migrate_team=False) if event else {}
        return envelope(event_dashboard(state, event)), 'DD Events: dashboard'
    if event is None:
        return event_refuse('There is no active local Event.')
    state = load_state()
    data = event_data(state, event, create=True)
    if name in EVENT_STANDINGS_REQUESTS:
        return event_standings(data, player_name, q, waiting, friend_rows, profile_rows=profile_rows,
                               friends_only=name == 'arena_events.view_stats_friends' or q.get('friends_only') is True)
    if name == 'arena_squad.delete_event':
        if (event.id, data.get('active_run')) in pending:
            # Like Battle Royale: a closed entry would not count the win that is still being confirmed.
            return event_refuse('Wait for the previous Event result before ending this entry.')
        if data.get('active_run') is not None:
            forfeit_event_run(data)
            save_state(state)
        return envelope('<response/>'), 'DD Events: entry ended'
    pool = event_pool(state, event)
    squad = data.get('squad')
    if squad is None or name == 'arena_squad.generate_lineup' and data.get('active_run') is None:
        squad = data['squad'] = generate_event_squad(event, pool)
        save_state(state)
    if name == 'arena_events.register':
        try:
            validate_event_squad(event, squad, pool)
            new_entry = data.get('active_run') is None
            draws = event_streak_cards(event) if new_entry else {}
        except ValueError as error:
            return event_refuse(str(error))
        if new_entry:
            run = data['next_run'] = data.get('next_run', 0) + 1
            data['active_run'] = run
            record = data.setdefault('runs', {})[str(run)] = {'wins': 0, 'losses': 0, 'rules': event.rules_hash}
            if draws:
                record['streak_cards'] = draws
            save_state(state)
        return envelope(event_dashboard(state, event)), 'DD Events: registered'
    if name.startswith('arena_events.'):
        return event_refuse('This Event request is unavailable.')
    if name in ('arena_squad.filter_inventory', 'arena_squad.view_inventory'):
        return envelope(filter_inventory(q, squad, state=state, inventory=pool)), 'DD Events: inventory'
    if name == 'arena_squad.rarity_counts':
        return envelope(rarity_counts(q, squad, state.get('arena_team', {}), inventory=pool)), 'DD Events: counts'
    if name in ('arena_squad.get_filter', 'arena_squad.generate_lineup', 'arena_squad.view_lineup'):
        return envelope(event_lineup(state, event, squad)), 'DD Events: squad'
    if data.get('active_run') is not None:
        return event_refuse('End your current Event entry before changing its squad.')
    edited = edit_event_squad(squad, q, name, pool)
    if edited is None:
        return event_refuse('Choose an eligible Event player and roster slot.')
    data['squad'] = edited
    save_state(state)
    return envelope(event_lineup(state, event, edited)), 'DD Events: squad edited'


def forfeit_event_run(data):
    run_id = data['active_run']
    data['runs'][str(run_id)]['closed'] = 'forfeit'
    data['active_run'] = None


class EventsHooks:
    """What pvp_match.Matcher asks of this server for an Events search (Config.events)."""

    @staticmethod
    def active():
        """The active event's match info (id, rules hash, ...), or None."""
        event = active_event()
        return event.match_info() if event is not None else None

    @staticmethod
    def prepare():
        event = active_event()
        if event is None:
            raise ValueError('There is no active local Event.')
        try:
            state = load_state(migrate_team=False)
        except StateUnreadable:
            raise ValueError('Event progress could not be read.') from None
        data = event_data(state, event)
        run = data.get('active_run')
        if run is None:
            raise ValueError('Register a complete eligible squad for the active Event.')
        if data['runs'][str(run)].get('rules') != event.rules_hash:
            raise ValueError('The Event rules changed since this entry began; end the entry and enter again.')
        squad = validate_event_squad(event, data.get('squad'), event_pool(state, event))
        record = data['runs'][str(run)]
        return dict(event=event.match_info(), run=run,
                    record={'wins': record.get('wins', 0), 'losses': record.get('losses', 0)},
                    frozen=freeze_dd_squad(squad=squad, record=record, captains=False,
                                           max_parallel=event.rules['max_parallel_level']))

    @staticmethod
    def validate_peer(event_id, snapshot):
        event = active_event()
        if event is None or event.id != event_id:
            raise ValueError('the peer squad is for another event')
        roster = snapshot.get('roster') if isinstance(snapshot, dict) else None
        validate_event_squad(event, roster, all_cards())
        if any(snapshot.get('captains') or ()):
            raise ValueError('event squads carry no captains')
        levels = snapshot.get('levels')
        allowed = event.rules['max_parallel_level']
        if not isinstance(levels, list) or any(type(level) is not int or not 0 <= level <= allowed for level in levels):
            raise ValueError(f'the peer squad plays parallel levels above the event rule ({allowed})')


def settle_event_record(state, receipt, view, local):
    """The run record and the event's rewards for one paid Events match (inside h2h_record_result)."""
    events = EVENTS_SETUP.get('events') or {}
    event = events.get(view.get('event_id'))
    data = event_data(state, event) if event else {}
    run = data.get('runs', {}).get(str(view.get('event_run')))
    receipt.update(event_id=view.get('event_id'), event_run=view.get('event_run'))
    if (event is None or run is None or run.get('closed') or run.get('rules') != view.get('event_rules')
            or run.get('rules') != event.rules_hash or local not in ('win', 'loss')):
        receipt['event_record'] = 'not counted'
        return
    if local == 'loss':
        run['losses'] = run.get('losses', 0) + 1
        if run['losses'] >= event.max_losses:
            run['closed'] = 'eliminated'
    else:
        run['wins'] = run.get('wins', 0) + 1
        cumulative = event_cumulative(data, event, create=True)
        cumulative['wins'] += 1
        awarded = receipt['event_rewards'] = []
        streak_claims = run.setdefault('streak_claims', [])
        for reward in event.streak:
            wins = reward['wins']
            if run['wins'] < wins or wins in streak_claims:
                continue
            if 'ovr' in reward:
                item = run.get('streak_cards', {}).get(str(wins))
                if not item or card_by_id(item) is None:
                    continue
                reward = {'wins': wins, 'card': item, 'quantity': 1}
            grant_event_reward(state, reward)
            streak_claims.append(wins)
            awarded.append({'streak': wins, **reward})
        claims = cumulative['claims']
        for reward in event.cumulative:
            if cumulative['wins'] >= reward['wins'] and reward['wins'] not in claims:
                claims.append(reward['wins'])
                if 'stubs' in reward:       # tallied per id, all tables together (no cap, 2026-12-06)
                    data['cumulative_stubs'] = data.get('cumulative_stubs', 0) + reward['stubs']
                grant_event_reward(state, reward)
                awarded.append({'cumulative': reward['wins'], **reward})
        if event.max_wins and run['wins'] >= event.max_wins:
            run['closed'] = 'completed'
    if run.get('closed') and data.get('active_run') == view.get('event_run'):
        data['active_run'] = None
    receipt['event_record'] = {'wins': run.get('wins', 0), 'losses': run.get('losses', 0),
                               'closed': run.get('closed')}


def grant_stubs(profile, amount):
    """Add Stubs from an events or Battle Royale file. No economy cap; the balance never passes
    STUBS_MAX, the largest value the game's 32-bit Stubs fields hold (a larger one would wrap)."""
    balance = profile.get('stubs', 0)
    balance = balance if type(balance) is int else 0
    profile['stubs'] = max(balance, min(STUBS_MAX, balance + amount))


def grant_event_reward(state, reward):
    if 'stubs' in reward:
        grant_stubs(state.setdefault('profile', {}), reward['stubs'])
    if 'card' in reward:
        card = card_by_id(reward['card'])
        if card is not None:
            grant_card_copies(state, card, reward['quantity'])
    if 'pack' in reward:
        shop = state.setdefault('pack_shop', {})
        for _ in range(reward['quantity']):
            grant_owned_pack(shop, reward['pack'])
    if 'xp' in reward:
        ranked_season_xp(state, reward['xp'])


# ---------------------------------------------------------------- Diamond Dynasty Battle Royale (1v1, local)
# Design: work/pvp-events/design-battle-royale.md and br-draft-re.md (static, 01.00). dd_GauntletDraft asks
# arena_gauntlet.entry / get_gauntlet_price / pay_gauntlet, arena_squad.view_picks (DD_MS_DATA: the four
# arena_card offers and <br_rarity_apepb_z093 current_quality> = 0 Diamond .. 4 Common, the only round
# header Show 24 reads), pick_card {item_mlb_player_id}, view_rewards (rewards.card[i].is_earned, over),
# view_lineup {squad_type 1} (arena_lineups@draft_state: -1 no run, 0..25 drafting, 26 drafted; wins,
# losses 0..2), the squad edits with squad_type 1 and delete_gauntlet. Show 23's local server (release/show23-pc,
# br_reply) answers the same requests; its draft rules are ported here: 26 rounds (C, 2B, LF, 1B, 3B, SS,
# CF, RF, DH, 5 SP, 8 RP, 4 bench), four offers per round from the card catalogue (not owned cards), no
# athlete twice, picks only from the current offer, rewards per win level paid once when the run ends.
# Local additions: every round has a quality (its shield), drawn per run from the rules' rarity weights.
# The rules are a local, customizable file (SHOW24_PVP_BR_FILE or WORK/pvp-battle-royale.json, else
# DEFAULT_BR); their hash keys the pairing queue, so only copies with the same rules meet.
import br_draft

BR_MODE = 'battle_royale'
BR_SQUAD_TYPE = 1
BR_FILE_NAME = 'pvp-battle-royale.json'
BR_ROUNDS = (*[('lineup', pos) for pos in br_draft.FIELD], ('lineup', 'DH'),
             *[('starters', 'SP')] * 5, *[('relief', 'RP')] * 8, *[('bench', 'DH')] * 4)
BR_LEGACY_DRAFT = 1
BR_RULES_VERSION = 2
BR_TAG = 'br_rarity_apepb_z093'     # hashes to 0xe51f0c1a, the script's name (br-draft-re.md 2.3)
BR_MAX_LOSSES = 2                   # the run page's losses selector has three states (0..2)
BR_FLAWLESS_PACK = 514020           # shared with the entry preview, hub and BR Forever track
BR_PROGRAM_ID = 20094              # inferred local id, following the Moonshot program
BR_PROGRAM_POINTS = 200
# Inferred UTC deadline: capture A was recorded the evening of 2026-12-06 local time, with 3752d 17h left.
BR_PROGRAM_END = int(datetime.datetime(2037, 3, 16, 19, tzinfo=datetime.UTC).timestamp())
BR_PROGRAM_SILVER, BR_PROGRAM_GOLD, BR_PROGRAM_DIAMOND = 514024, 514025, 514026
BR_PROGRAM_TRACK = (               # pack product, quantity, XP, Stubs
    (BR_PROGRAM_SILVER, 2, 3000, 0),
    (BR_PROGRAM_GOLD, 2, 0, 0),
    (BR_PROGRAM_DIAMOND, 1, 3000, 0),
    (510001, 1, 0, 500),
    (BR_PROGRAM_SILVER, 2, 3000, 0),
    (BR_PROGRAM_GOLD, 1, 0, 0),
    (BR_PROGRAM_DIAMOND, 2, 3000, 0),
    (510005, 1, 0, 0),
    (BR_PROGRAM_SILVER, 2, 5000, 0),
    (BR_PROGRAM_GOLD, 1, 0, 0),
    (BR_PROGRAM_DIAMOND, 1, 5000, 0),
    (513006, 5, 0, 0),
    (510005, 5, 5000, 0),
    (BR_PROGRAM_SILVER, 1, 0, 0),
    (BR_PROGRAM_GOLD, 1, 5000, 0),
    (BR_PROGRAM_DIAMOND, 2, 0, 0),
    (BR_PROGRAM_SILVER, 1, 5000, 0),   # inferred stop 17 rarity
    (BR_PROGRAM_GOLD, 2, 0, 0),       # inferred stop 18 rarity
    (510001, 10, 7000, 0),
    (BR_FLAWLESS_PACK, 1, 0, 0),
    (510005, 10, 8500, 0),
    (510001, 20, 0, 2500),
    (BR_FLAWLESS_PACK, 1, 8500, 0),
    (510001, 20, 0, 3000),
    (BR_FLAWLESS_PACK, 1, 9000, 0),
    (510001, 20, 0, 4000),
    (BR_FLAWLESS_PACK, 1, 9000, 0),
    (510001, 50, 0, 0),
    (BR_FLAWLESS_PACK, 1, 10000, 0),
    (BR_FLAWLESS_PACK, 1, 10000, 0),
)
BR_PROGRAM_PACK_LABELS = {
    510001: 'The Show 24 Pack', 510005: "Ballin' Is a Habit", 513006: 'Millionaire',
    BR_FLAWLESS_PACK: 'BR Flawless Program Rewind',
}
# key, name, description, progress unit, threshold (IP in outs), points, once per entry
BR_PROGRAM_TASKS = (
    ('wins', 'Win 1 BR Game', 'Win 1 Battle Royale Game.', 'WIN', 1, 1, False),
    ('flawless', 'Go 10-0', 'Go 10-0 in One Battle Royale Entry.', 'WIN', 10, 20, True),
    ('entry_wins', 'Win 7+ Games in an Entry', 'Win 7+ Games in one Battle Royale Entry.', 'WIN', 7, 10, True),
    ('entry_pxp', '4,000 PXP in a Single BR Entry', 'Tally 4,000 Parallel XP in a Single Battle Royale Entry.',
     '', 4000, 10, True),
    ('pxp', '15,000 PXP in BR Games', 'Tally 15,000 Parallel XP in Battle Royale games.', '', 15000, 15, False),
    ('xbh', '30 XBH in BR Games', 'Tally 30 Extra-Base Hits in Battle Royale games.', 'XBH', 30, 5, False),
    ('k', '15 Ks in BR Games', 'Tally 15 Strikeouts in Battle Royale games.', 'K', 15, 5, False),
    ('hr', '15 Home Runs in BR Games', 'Tally 15 Home Runs in Battle Royale games.', 'HR', 15, 5, False),
    ('outs', '10 IP in BR Games', 'Tally 10 Innings Pitched in Battle Royale games.', 'IP', 30, 5, False),
    ('saves', '1 Save in BR Games', 'Tally 1 Save in Battle Royale games.', 'SAVE', 1, 3, False),
)
# Stubs a rules file may grant: no economy cap, as for an events file (owner decision 2026-12-06; the
# v7 to v9 cap of 10,000 per row and per run is gone). A row pays 1 to EVENT_STUBS_ROW_MAX (event_rewards,
# a technical bound) and grants never lift the balance past STUBS_MAX. The default pays none.
BR_KEYS = {'id', 'title', 'innings', 'difficulty', 'stadium_id', 'entry_stubs', 'draft', 'run',
           'win_rewards', 'draft_reward', 'flawless_reward'}
BR_DRAFT_DEFAULTS = {'series': [], 'rarity_weights': {'Diamond': 2, 'Gold': 2, 'Silver': 1}}
# The old bundled rules are kept to resolve existing saves and their original matchmaking key.
LEGACY_BR_RULES = {
    'id': 'br-local', 'title': 'Battle Royale', 'innings': 3, 'difficulty': 'All-Star', 'entry_stubs': 0,
    'draft': {'series': ['Live'], 'rarity_weights': {'Diamond': 2, 'Gold': 2, 'Silver': 1}},
    'run': {'max_wins': 12, 'max_losses': 2},
    'win_rewards': [{'wins': 3, 'ovr': [75, 79]}, {'wins': 6, 'ovr': [80, 84]}, {'wins': 9, 'ovr': [85, 89]},
                    {'wins': 12, 'ovr': [90, 99]}],
    'draft_reward': {'pack': 510001},       # Standard Player Pack (The Show pack) for any complete draft
    'flawless_reward': {'pack': 510003},    # Diamond Headliner Pack for a run without a loss
}
DEFAULT_BR = {'version': BR_RULES_VERSION, 'battle_royale': {
    **LEGACY_BR_RULES,
    # 01.00 pins the 3/6/9/12 and 12-0 labels. The OVR bands are from the PS5 capture.
    'win_rewards': [{'wins': 3, 'ovr': [75, 79]}, {'wins': 6, 'ovr': [80, 84]}, {'wins': 9, 'ovr': [85, 86]},
                    {'wins': 12, 'ovr': [87, 99]}],
    'flawless_reward': {'pack': BR_FLAWLESS_PACK},
}}


class DDBattleRoyale(NamedTuple):
    id: str
    title: str
    innings: int
    difficulty: str
    stadium_id: int | None
    entry_stubs: int
    series: tuple
    rarity_weights: tuple       # ((rarity, weight), ...) best rarity first, weights > 0 only
    max_wins: int
    max_losses: int
    win_rewards: tuple
    draft_reward: dict | None
    flawless_reward: dict | None
    rules_hash: str
    legacy_rules_hash: str

    def match_info(self, draft_version=br_draft.VERSION):
        """What the pairing search carries about the rules (pvp_match.search_settings, identity)."""
        rules_hash = self.rules_hash if draft_version == br_draft.VERSION else canonical_hash(
            {'draft_version': BR_LEGACY_DRAFT, 'saved_rules': self.legacy_rules_hash, 'protocol': br_draft.VERSION})
        return dict(id=self.id, rules_hash=rules_hash, innings=self.innings, difficulty=self.difficulty,
                    stadium_id=self.stadium_id)


def br_single_reward(raw, what):
    if raw is None:
        return None
    if not isinstance(raw, dict) or 'wins' in raw:
        raise ValueError(f'{what} is one of stubs, pack or card (with quantity), or null')
    reward, = event_rewards([{**raw, 'wins': 1}], what)
    return {key: value for key, value in reward.items() if key != 'wins'}


def br_win_rewards(rows, max_wins):
    if not isinstance(rows, list) or len(rows) > EVENT_REWARD_MAX:
        raise ValueError(f'win_rewards must be a list of at most {EVENT_REWARD_MAX} rewards')
    bands, fixed = [], []
    for row in rows:
        if isinstance(row, dict) and 'ovr' in row:
            if row.keys() != {'wins', 'ovr'}:
                raise ValueError('win_rewards: a card band row has only wins and ovr [low, high]')
            band = row['ovr']
            if (not isinstance(band, list) or len(band) != 2
                    or any(type(value) is not int or not 40 <= value <= 99 for value in band) or band[0] > band[1]):
                raise ValueError('win_rewards: ovr is [low, high] within 40 to 99')
            bands.append({'wins': event_int(row['wins'], 1, 999, 'win_rewards wins'), 'ovr': list(band)})
        else:
            fixed.append(row)
    rewards = sorted([*bands, *event_rewards(fixed, 'win_rewards')], key=lambda reward: reward['wins'])
    if len({reward['wins'] for reward in rewards}) != len(rewards):
        raise ValueError('win_rewards: one row per win count')
    if any(reward['wins'] > max_wins for reward in rewards):
        raise ValueError('a win reward needs more wins than a run allows')
    return tuple(rewards)


def validate_br_definition(raw):
    if not isinstance(raw, dict) or not raw.keys() <= BR_KEYS or not {'id', 'title'} <= raw.keys():
        raise ValueError('the Battle Royale rules need id and title, and only the documented fields')
    br_id = raw['id']
    if not isinstance(br_id, str) or not EVENT_ID_TEXT.fullmatch(br_id):
        raise ValueError('Battle Royale id: 1 to 40 lower-case letters, digits or hyphens')
    title = event_text(raw['title'], 40, 'Battle Royale title')
    innings = event_int(raw.get('innings', 3), 1, 9, 'Battle Royale innings')
    difficulty = raw.get('difficulty', 'All-Star')
    if difficulty not in EVENT_DIFFICULTIES:
        raise ValueError('Battle Royale difficulty must be one of ' + ', '.join(EVENT_DIFFICULTIES))
    stadium = raw.get('stadium_id')
    if stadium is not None and (type(stadium) is not int or stadium not in DD_STADIUM_IDS):
        raise ValueError('Battle Royale stadium_id must be a stock park id (0 to 29 or 77)')
    # Read existing v1 files that carry a price. Owner exception: every local entry is free.
    event_int(raw.get('entry_stubs', 0), 0, 1_000_000, 'entry_stubs')
    draft_raw = raw.get('draft', {})
    if not isinstance(draft_raw, dict) or not draft_raw.keys() <= BR_DRAFT_DEFAULTS.keys():
        raise ValueError('draft takes only series and rarity_weights')
    draft = {**BR_DRAFT_DEFAULTS, **draft_raw}
    series = draft['series']
    if (not isinstance(series, list) or len(series) > 40
            or any(not isinstance(name, str) or not 0 < len(name) <= 40 for name in series)):
        raise ValueError('draft.series is a list of series names')
    # Keep reading the v1 draft fields to recognize completed legacy runs. New
    # drafts use the captured fixed mix, and series still applies to band rewards.
    weights = draft['rarity_weights']
    if (not isinstance(weights, dict) or not weights.keys() <= set(RARITY_ID)
            or any(type(value) is not int or not 0 <= value <= 100 for value in weights.values())
            or not any(weights.values())):
        raise ValueError('draft.rarity_weights gives whole weights 0 to 100 by rarity ('
                         + ', '.join(RARITY_ID) + '), at least one above 0')
    rarity_weights = tuple((rarity, weights[rarity]) for rarity in sorted(weights, key=lambda r: -RARITY_ID[r])
                           if weights[rarity])
    run_raw = raw.get('run', {})
    if not isinstance(run_raw, dict) or not run_raw.keys() <= EVENT_RUN_DEFAULTS.keys():
        raise ValueError('run takes only max_wins and max_losses')
    run = {**EVENT_RUN_DEFAULTS, **run_raw}
    max_wins = event_int(run['max_wins'], 1, 30, 'run.max_wins')
    max_losses = event_int(run['max_losses'], 1, BR_MAX_LOSSES, 'run.max_losses')
    win_rewards = br_win_rewards(raw.get('win_rewards', []), max_wins)
    draft_reward = br_single_reward(raw.get('draft_reward'), 'draft_reward')
    flawless_reward = br_single_reward(raw.get('flawless_reward'), 'flawless_reward')
    canonical = dict(id=br_id, title=title, innings=innings, difficulty=difficulty, stadium_id=stadium,
                     entry_stubs=0, series=tuple(sorted({event_series_key(name) for name in series})),
                     rarity_weights=rarity_weights, max_wins=max_wins, max_losses=max_losses,
                     win_rewards=win_rewards, draft_reward=draft_reward, flawless_reward=flawless_reward)
    # Like an event's (v7 review F3): the hash covers what drafts, plays and pays, not the title, so a
    # retitled file keeps the queue and an open entry. Run rewards stay claims of the run's version.
    fingerprint = {key: value for key, value in canonical.items() if key != 'title'}
    if flawless_reward and flawless_reward.get('pack') == BR_FLAWLESS_PACK:
        fingerprint['flawless_pool'] = choice_pack_products()[BR_FLAWLESS_PACK]['rounds']
    legacy_hash = canonical_hash(fingerprint)
    fingerprint.pop('rarity_weights')
    fingerprint.update(rules_version=BR_RULES_VERSION, draft_version=br_draft.VERSION, rarity_counts=br_draft.RARITY_COUNTS,
                       diamond_seasons=br_draft.DIAMOND_SEASONS)
    return DDBattleRoyale(**canonical, rules_hash=canonical_hash(fingerprint), legacy_rules_hash=legacy_hash)


def load_br_definition(raw):
    # Both file versions use the same schema. The active rules hash always uses the current version.
    if (not isinstance(raw, dict) or type(raw.get('version')) is not int
            or raw['version'] not in (1, BR_RULES_VERSION) or raw.keys() != {'version', 'battle_royale'}):
        raise ValueError(f'the Battle Royale file needs "version": {BR_RULES_VERSION} and "battle_royale": {{...}}')
    return validate_br_definition(raw['battle_royale'])


def br_configuration(env):
    """The Battle Royale rules from SHOW24_PVP_BR_FILE, WORK/pvp-battle-royale.json or the default."""
    named = env.get('SHOW24_PVP_BR_FILE', '').strip()
    path = Path(named) if named else Path(WORK) / BR_FILE_NAME
    raw = DEFAULT_BR
    if named or path.exists():
        # The same bounded read as the events file: one open, a regular file only, at most 64 KiB + 1.
        data = read_event_file(path, 'Battle Royale file')
        try:
            raw = json.loads(data.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
            raise ValueError(f'the Battle Royale file is not valid JSON ({error})') from None
    br = load_br_definition(raw)
    br_check_pool()
    return br


def br_check_pool():
    catalogue = br_catalogue()
    if not catalogue.can_finish(catalogue.pools, br_draft.RARITY_COUNTS, br_draft.SLOTS):
        raise ValueError('The card catalogue cannot support four choices throughout a Battle Royale draft.')


def _br_deepcopy(value):
    from copy import deepcopy
    return deepcopy(value)


BR_SETUP = {}       # 'br': DDBattleRoyale; filled when SHOW24_PVP_DD_BR=1
_BR_CATALOGUE = None


def active_br():
    return BR_SETUP.get('br')


@lru_cache(maxsize=2)
def bundled_br_rules(legacy=False):
    return validate_br_definition(LEGACY_BR_RULES if legacy else DEFAULT_BR['battle_royale'])


def br_rules_for_run(br, run):
    """During the bundled upgrade, honor the exact prior default identified by the saved hash."""
    if (br.legacy_rules_hash == bundled_br_rules().legacy_rules_hash
            and run.get('rules') == bundled_br_rules(legacy=True).legacy_rules_hash):
        return bundled_br_rules(legacy=True)
    return br


def br_draft_version(run):
    return run.get('draft_version', BR_LEGACY_DRAFT)


def br_run_rules_match(br, run):
    return run.get('rules') == {
        BR_LEGACY_DRAFT: br.legacy_rules_hash, br_draft.VERSION: br.rules_hash,
    }.get(br_draft_version(run), '')


def br_data(state, *, create=False):
    if create:
        return state.setdefault('h2h', {}).setdefault(BR_MODE, {})
    return state.get('h2h', {}).get(BR_MODE, {})


def br_program_tiers():
    for level, (pack, quantity, xp, stubs) in enumerate(BR_PROGRAM_TRACK, 1):
        threshold = 5 * level if level <= 20 else 100 + 10 * (level - 20)
        yield PathTier(level, threshold, stubs, pack, quantity=quantity), xp


def br_program_points(progress):
    units = progress.get('units', {})
    entries = progress.get('entries', {})
    total = sum((mission_count(entries, key) if per_entry else mission_count(units, key) // target) * points
                for key, _, _, _, target, points, per_entry in BR_PROGRAM_TASKS)
    return min(total, BR_PROGRAM_POINTS)


def br_program_view(state):
    PROGRAM_MOMENT_CONTEXT.set(None)
    PROGRAM_MOMENT_LAUNCH.set(None)
    BROWSER_MOMENT_CONTEXT.set(())
    data = br_data(state)
    run = data.get('runs', {}).get(str(data.get('active_run')), {})
    progress = data.get('forever', {})
    units = progress.get('units', {})
    points, total = br_program_points(progress), BR_PROGRAM_POINTS
    tiers = list(br_program_tiers())
    reached = sum(tier.threshold <= points for tier, _ in tiers)
    next_level = min(len(tiers), reached + 1)
    fields = program_fields({})
    name, tasks = 'BR Forever Program', 'BR Forever Tasks'
    fields.update(id=BR_PROGRAM_ID, name=name, name_short=name, subtitle=tasks, description=tasks,
                  progress_subtitle='BR Points', ui_type=3,  # 01.00 threshold format 3 uses the BR glyph.
                  tickets_earned=points, total_program_tickets=total,
                  max_program_tickets=total, max_tickets=total, percent_complete=100 * points // total,
                  is_complete=int(points == total), current_stage=0, current_level=max(1, reached),
                  next_level=next_level, xp_to_next_level=tiers[next_level - 1][0].threshold - points,
                  xp_earned=points, xp_earned_apao34n_=points, reward_unlocks_aaaa0aaa_yvx=reached,
                  remaining_time=max(0, BR_PROGRAM_END - int(time.time())), unlimited_tickets_earned=0,
                  bonus_xp_aaaaaaavtey_=0, has_unlimited_reward='False', just_completed_program='False',
                  max_bonus_tickets=total)
    response = ET.Element('response')
    program = mini_node(response, 'program', **fields)
    stage = mini_node(ET.SubElement(program, 'stages'), 'stage', stage=0, is_unlocked=1)
    group = mini_node(stage, 'goals', id=200940, name='BR Missions', type=2, is_group=1,
                      description='Complete Missions to earn progress in this program. Missions range from '
                                  'tallying stats with players to winning games!',
                      is_complete=0, type_tab=0, tickets=0, mode_name='Battle Royale')
    wins = mission_count(run, 'wins')
    entry_claims = set(run.get('mission_claims', ()))
    entry = {'flawless': 10 if 'flawless' in entry_claims else wins if not run.get('losses') else 0,
             'entry_wins': wins, 'entry_pxp': mission_count(run, 'mission_pxp')}
    for index, (key, label, description, unit, target, award, per_entry) in enumerate(BR_PROGRAM_TASKS):
        current = min(entry[key], target) if per_entry else mission_count(units, key) % target
        if unit == 'IP':
            current, target = current // 3, target // 3
        row = mini_node(group, 'goal', id=2009400 + index, type=2, type_tab=0, mode_name='Battle Royale',
                        name=label, description=description, is_complete=int(key in entry_claims),
                        tickets=award, repeatable=1, progress_current=current, progress_max=target,
                        mission_criteria_id=0, preview_count=0, stat=unit)
        ET.SubElement(row, 'items')
    rewards = ET.SubElement(program, 'rewards')
    choices = choice_pack_products()
    choice_ids = {option for tier, _ in tiers if tier.pack_id in choices
                  for option in choice_pack_options(choices[tier.pack_id])}
    catalogue = choice_card_catalogue(choice_ids)
    claims = set(progress.get('claims', ()))
    xp_type = '0' if reward_item_tab() else '1'
    for tier, xp in tiers:
        row = program_tier_row(rewards, tier, points, tier.level in claims)
        item = row.find('item')
        if label := BR_PROGRAM_PACK_LABELS.get(tier.pack_id):
            row.set('name', label)
            item.attrib.update(name=label, item_label_aaadeb49z9__=label)
        if xp:
            row.find('extras/extra').attrib.update(amount=str(xp), type_index=xp_type, label='XP')
        if xp or tier.stubs:
            # Programs_RewardList_Type tab 3 draws the card and its extra together (01.00 0x75ec80).
            row.set('display_index', '3')
        if tier.pack_id in (BR_PROGRAM_SILVER, BR_PROGRAM_GOLD):
            rarity = 'Silver' if tier.pack_id == BR_PROGRAM_SILVER else 'Gold'
            item.set('rarity_id', str(RARITY_ID[rarity]))
        if tier.pack_id == BR_FLAWLESS_PACK:
            item.set('texture_name', 'CPACK_BR_PRO_FLAWLESS')
        if pack := choices.get(tier.pack_id):
            exclusives = item.find('item_exclusives')
            for choice in pack['rounds']:
                for option in choice['options']:
                    if option in catalogue:
                        exclusives.append(program_card_item(catalogue[option], 1, tag='item_exclusive'))
    unlimited = ET.SubElement(program, 'unlimited_rewards')
    for _ in range(6):
        mini_node(unlimited, 'unlimited_reward', texture_name='')
    return mini_xml(response)


def br_program_game_stats(state, view, record):
    """Credit decoded stats for a finished game, with mission PXP for the full frozen BR squad."""
    stats = (record.get('stats') or {}).get(view.get('side')) if record.get('outcome') == 'FINISHED' else None
    if not stats:
        return {}
    team = stats.get('team', {})
    hr = mission_count(team, 'home_runs')
    units = {'xbh': mission_count(team, 'doubles') + mission_count(team, 'triples') + hr,
             'k': mission_count(team, 'pitching_strikeouts'), 'hr': hr, 'outs': mission_count(team, 'pitching_outs'),
             'pxp': 0, 'saves': 0}
    cards = match_stat_cards(state, record, view.get('card_ids') or ())
    for item, line in stats.get('cards', {}).items():
        if card := cards.get(item):
            # Inferred: the mission uses every drafted edition and the per-card BR rate, even for unowned
            # picks and short confirmed losses. Persistent card PXP keeps its own ownership and PA checks.
            earned, _ = card_game_pxp(card, line, 7)
            units['pxp'] += earned
            if card.get('display_position') in ('SP', 'RP', 'CP'):
                units['saves'] += mission_count(line.get('pitching'), 'saves')
    return units


def settle_br_program(state, data, run, receipt, view, local, record):
    progress = data.setdefault('forever', {})
    before = br_program_points(progress)
    career = progress.setdefault('units', {})
    entries = progress.setdefault('entries', {})
    units = br_program_game_stats(state, view, record)
    units['wins'] = int(local == 'win')
    for key, value in units.items():
        if value:
            career[key] = mission_count(career, key) + value
    # Entry tasks can pay once per run. Career thresholds retain leftover units across both games and entries.
    xp = units.get('pxp', 0)
    previous_pxp = mission_count(run, 'mission_pxp')
    if xp:
        run['mission_pxp'] = previous_pxp + xp
    # A confirmed win can also qualify an open entry with wins already saved before the program existed.
    entry_claims = run.setdefault('mission_claims', [])
    won = local == 'win'
    for key, completed in (('flawless', won and run['wins'] >= 10 and not run['losses']),
                           ('entry_wins', won and run['wins'] >= 7),
                           ('entry_pxp', previous_pxp < 4000 <= previous_pxp + xp)):
        if completed and key not in entry_claims:
            entry_claims.append(key)
            entries[key] = mission_count(entries, key) + 1
    points = br_program_points(progress)
    claims = progress.setdefault('claims', [])
    paid = []
    for tier, xp_badge in br_program_tiers():
        if tier.threshold <= points and tier.level not in claims:
            grant_event_reward(state, {'pack': tier.pack_id, 'quantity': tier.quantity,
                                       'xp': xp_badge, 'stubs': tier.stubs})
            claims.append(tier.level)
            paid.append(tier.level)
    receipt.update(br_program_points=points - before, br_program_claims=paid, br_mission_pxp=xp)


def br_catalogue():
    # A server uses the same all_cards list throughout its lifetime.
    global _BR_CATALOGUE
    source = all_cards()
    if _BR_CATALOGUE is None or _BR_CATALOGUE[0] is not source:
        cards = {card['item_id']: card for card in source if card.get('item_id', 0) > 0
                 and card.get('roster_player_id', 0) > 0 and card.get('display_position') in FIELD_NUMBER
                 and br_draft.eligible_card(card)}
        _BR_CATALOGUE = (source, br_draft.Catalogue(cards))
    return _BR_CATALOGUE[1]


def br_cards(br, draft_version=br_draft.VERSION):
    if draft_version == br_draft.VERSION:
        return br_catalogue().cards
    # The old series/weight filters still apply to completed legacy rosters.
    rarities = {rarity for rarity, _ in br.rarity_weights}
    return {c['item_id']: c for c in all_cards()
            if c.get('roster_player_id', 0) > 0 and c.get('display_position') in FIELD_NUMBER
            and c.get('rarity') in rarities and (not br.series or event_series_key(c.get('series')) in br.series)}


def br_fits(card, position):
    return position in br_draft.placements(card)


def br_draw(seed, context):
    return int.from_bytes(hashlib.sha256(f'{seed}:{context}'.encode('ascii')).digest()[:8], 'big')


def br_set_offer(run, catalogue):
    offers, fallback = catalogue.round(run['seed'], run['qualities'], run['picks'], run['placements'])
    run['offer'] = [item for item, _ in offers]
    run['offer_slots'] = [slot for _, slot in offers]
    return fallback


def br_draft_squad(run):
    """Keep batting order and all roster assignments in pick order."""
    squad = {group: [] for group in _DD_ROSTER_SIZES}
    positions = BR_ROUNDS
    if br_draft_version(run) == br_draft.VERSION:
        groups = {'SP': 'starters', 'RP': 'relief', 'bench': 'bench'}
        positions = [(groups.get(slot, 'lineup'), slot) for slot in run.get('placements', ())]
    for (group, pos), item in zip(positions, run.get('picks', ())):
        squad[group].append([item, FIELD_NUMBER[pos]] if group == 'lineup' else item)
    return squad


def br_squad(run):
    """The drafted squad as the player arranged it (the draft order until the first edit)."""
    saved = run.get('squad')
    return _br_deepcopy(saved) if saved else br_draft_squad(run)


def br_complete(run):
    return len(run.get('picks', ())) == len(BR_ROUNDS)


def validate_br_squad(saved, cards, draft_version=br_draft.VERSION):
    """Raise ValueError unless ``saved`` is a complete squad of 26 different draft-pool players in their
    roster groups (hitters in the lineup and on the bench, starters, relievers). A lineup player may play
    out of position after a lineup edit, as in the main squad."""
    if isinstance(saved, dict):
        saved = {group: saved.get(group, []) for group in _DD_ROSTER_SIZES}
    try:
        ids = dd_roster_ids(saved)
    except ValueError:
        raise ValueError('A Battle Royale squad needs all 26 roster places.') from None
    if any(item not in cards for item in ids):
        raise ValueError('A Battle Royale card is not in the draft pool of these rules.')
    if len({cards[item]['roster_player_id'] for item in ids}) != 26:
        raise ValueError('A Battle Royale squad must contain 26 different players.')
    if (draft_version == br_draft.VERSION
            and Counter(cards[item]['rarity'] for item in ids) != br_draft.RARITY_COUNTS):
        raise ValueError('A Battle Royale squad needs the full draft rarity mix.')
    if (any(not br_fits(cards[item], 'DH') for item in ids[:13])
            or any(not br_fits(cards[item], 'SP') for item in saved['starters'])
            or any(not br_fits(cards[item], 'RP') for item in saved['relief'])):
        raise ValueError('A Battle Royale player is in an ineligible roster group.')
    return saved


def br_reward_card(br, seed, wins, low, high):
    pool = (c for c in all_cards() if low <= c['ovr'] <= high and c.get('roster_player_id', 0) > 0
            and (not br.series or event_series_key(c.get('series')) in br.series))
    card = min(pool, key=lambda c: (br_draw(seed, f'reward-{wins}:{c["item_id"]}'), c['item_id']), default=None)
    if card is None:
        raise ValueError(f'The card catalogue has no {low}-{high} OVR run reward.')
    return card['item_id']


def br_start(br, data):
    br_check_pool()
    seed = secrets.token_hex(16)
    qualities = br_draft.rarity_plan(seed)
    rewards = {str(reward['wins']): br_reward_card(br, seed, reward['wins'], *reward['ovr'])
               for reward in br.win_rewards if 'ovr' in reward}
    run = {'rules': br.rules_hash, 'draft_version': br_draft.VERSION, 'seed': seed, 'qualities': qualities,
           'picks': [], 'placements': [], 'wins': 0, 'losses': 0, 'reward_cards': rewards}
    fallback = br_set_offer(run, br_catalogue())
    run_id = data['next_run'] = data.get('next_run', 0) + 1
    data['active_run'] = run_id
    data.setdefault('runs', {})[str(run_id)] = run
    return run_id, run, fallback


def br_lineup(run_id, run):
    """arena_squad.view_lineup {squad_type 1}: the drafted (or partly drafted) squad with the run record."""
    xml = lineup_reply(current_squad(br_squad(run)), {'name': 'Battle Royale'},
                       mini=True, partial=True) if run else None
    root = ET.fromstring(xml or '<response><arena_lineups name="Battle Royale"><stats ovr="0" con="0" pwr="0" '
                                'spd="0" def="0" pit="0"/><lineup/><bench/><starters/><relief/></arena_lineups>'
                                '</response>')
    lineup = root.find('arena_lineups')
    lineup.attrib.update(id=str(run_id or 0), arena_team_id=str(run_id or 0),
                         draft_state=str(len(run['picks']) if run else -1),
                         wins=str(run.get('wins', 0) if run else 0),
                         losses=str(min(BR_MAX_LOSSES, run.get('losses', 0)) if run else 0))
    mini_node(root, 'program', id=BR_PROGRAM_ID)
    return root


def br_offer_view(run, cards):
    """arena_squad.view_picks: the round's four offers and its quality shield (br-draft-re.md 4.1)."""
    root = ET.Element('response')
    items = ET.SubElement(root, 'arena_cards')
    for item in run.get('offer', ()):
        card = cards[item]
        position = card['display_position']
        items.append(ET.fromstring('<arena_card %s/>' % card_attrs(
            card, item_mlb_player_id=item, role={'SP': 0, 'RP': 1, 'CP': 2}.get(position, 7),
            is_hitter=int(br_fits(card, 'DH')))))
    if run.get('offer'):
        quality = run['qualities'][len(run['picks'])]
        mini_node(root, BR_TAG, current_quality=4 - RARITY_ID[quality])
    mini_node(root, 'program', id=BR_PROGRAM_ID)
    return root


def br_round_log(run_id, run, fallback=None):
    if not run['offer']:
        return f'entry {run_id} drafted'
    index = len(run['picks'])
    label = f'entry {run_id}, round {index + 1} {run["qualities"][index]}'
    if fallback:
        label += f' (Diamond OVR fallback {fallback[0]} -> {fallback[1]})'
    return label


def br_reward_node(reward, *, card=None):
    """One reward tile with real card or pack art, or Stubs."""
    if card is not None:
        return program_card_item(card, 1, tag='card')
    if 'card' in reward:
        fixed = card_by_id(reward['card'])
        if fixed is not None:
            return program_card_item(fixed, reward['quantity'], tag='card')
    if 'pack' in reward:
        return ET.Element('card', {key: str(value) for key, value in
                                   {**program_pack_fields(reward['pack']), 'quantity': reward['quantity']}.items()})
    return ET.Element('card', {key: str(value) for key, value in dict(
        id=0, item_id=0, type_id=-1, quantity=reward.get('stubs', 0), name=event_reward_text(reward),
        rarity_id=0).items()})


def br_reward_rows(br, run):
    """(wins, reward, card, earned, flawless) for the draft reward, each win level and the flawless run."""
    wins, losses = run.get('wins', 0), run.get('losses', 0)
    rows = []
    if br.draft_reward:
        rows.append((0, br.draft_reward, None, br_complete(run), False))
    for reward in br.win_rewards:
        item = run.get('reward_cards', {}).get(str(reward['wins']))
        rows.append((reward['wins'], reward, card_by_id(item) if item else None,
                     br_complete(run) and wins >= reward['wins'], False))
    if br.flawless_reward:
        rows.append((br.max_wins, br.flawless_reward, None,
                     br_complete(run) and wins >= br.max_wins and losses == 0, True))
    return rows


def br_add_flawless_cards(parent, br, *, limit=None):
    """Fill the BR previews from the pack the current rules actually award."""
    if (br.flawless_reward or {}).get('pack') != BR_FLAWLESS_PACK:
        return
    pack = choice_pack_products()[BR_FLAWLESS_PACK]
    round_, = pack['rounds']
    options = round_['options']
    cards = choice_card_catalogue(set(options))
    for item in options[:limit]:
        if item in cards:
            parent.append(program_card_item(cards[item], 1, tag='item_exclusive'))


def br_reward_view(br, run, *, entry=False):
    """arena_gauntlet.entry / arena_squad.view_rewards: the run's rewards with is_earned, the next one
    (upcoming) and whether the run is over (Show 23 layout; is_earned read per br-draft-re.md 2.1)."""
    root = ET.Element('response')
    rewards = ET.SubElement(root, 'rewards')
    upcoming = ET.SubElement(root, 'upcoming')
    has_next = br_complete(run) and not run.get('closed') and not entry
    for wins, reward, card, earned, flawless in br_reward_rows(br, run):
        if 'ovr' in reward and card is None and not run:
            # The 01.00 renderer draws an id-0 card with blank art and 0 OVR.
            card = card_by_id(br_reward_card(br, f'entry-preview:{br.id}', wins, *reward['ovr']))
        next_reward = has_next and not earned and wins > 0 and not flawless and not len(upcoming)
        node = br_reward_node(reward, card=card)
        node.attrib.update(wins_num=str(wins), is_earned=str(int(earned)), earned=str(int(earned)),
                           flawless=str(int(flawless)))
        rewards.append(node)
        if next_reward:
            upcoming.append(_br_deepcopy(node))
            upcoming.attrib.update(node.attrib)
    mini_node(root, 'over', over=int(bool(run.get('closed'))))
    mini_node(root, 'program', id=BR_PROGRAM_ID)
    if entry:
        # dd_GauntletDraft reads ENTRY.item_exclusives.item_exclusive (01.00, 0x2af0ac).
        br_add_flawless_cards(ET.SubElement(root, 'item_exclusives'), br)
    return root


def br_end_run(state, br, run, reason):
    """Close the run and pay what it earned, once (Show 23: the end of the run pays; a forfeit pays what
    was already earned). Returns the rewards paid. The rewards are claims of the rules version the run
    began under, keyed by its rules hash (v6 combined review N6): a run whose rules file was edited since
    (other rewards under the same id) closes without paying, so an edit cannot pay for wins already won."""
    if run.get('closed'):
        return []
    run['closed'] = reason
    paid = []
    if not br_run_rules_match(br, run):
        run['rewards'] = paid
        run['unpaid'] = 'rules changed'
        return paid
    for wins, reward, card, earned, _ in br_reward_rows(br, run):
        if not earned:
            continue
        grant = {'card': card['item_id'], 'quantity': 1} if card is not None else reward
        grant_event_reward(state, grant)
        paid.append({'wins': wins, **grant})
    run['rewards'] = paid
    return paid


def br_refuse(message):
    return envelope(status=1, message=escape_mini_attr(message)), 'DD Battle Royale: refused'


BR_RUN_REQUESTS = ('arena_squad.view_picks', 'arena_squad.pick_card', 'arena_squad.view_rewards',
                   'arena_squad.delete_gauntlet')
BR_SQUAD_REQUESTS = ('arena_squad.view_lineup', 'arena_squad.swap_player', 'arena_squad.swap_position',
                     'arena_squad.assign_player', 'arena_squad.generate_lineup', 'arena_team.view')


def br_item(value):
    if type(value) is str and value.isascii() and value.isdecimal() and len(value) <= 10:
        value = int(value)
    return value if type(value) is int else None


def edit_br_squad(squad, query, name, picks, cards):
    """A lineup edit of the drafted squad; assign_player names a drafted card by item_mlb_player_id or
    roster_id (the Battle Royale hook sends roster_id: a card id or the athlete's roster id)."""
    edited = _br_deepcopy(squad)
    if name == 'arena_squad.assign_player':
        item = br_item(query.get('item_mlb_player_id', query.get('roster_id')))
        if item not in picks:
            item = next((pick for pick in picks if cards.get(pick, {}).get('roster_player_id') == item), None)
        if item is None:
            return None
        changed = assign_squad_slot(edited, {**query, 'item_mlb_player_id': item}, owned_ids=set(picks))
    else:
        changed = swap_squad_slots(edited, query)
    return edited if changed else None


def br_reply(name, q, *, pending=(), in_match=False):
    """The Battle Royale screens and the drafted squad (squad_type 1), or None for other requests."""
    if name == 'program.view' and str(q.get('program_id')) == str(BR_PROGRAM_ID):
        if active_br() is not None:
            return envelope(br_program_view(load_state(migrate_team=False))), 'DD Battle Royale: BR Forever Program'
        return None
    run_rpc = name.startswith('arena_gauntlet.') or name in BR_RUN_REQUESTS
    if not run_rpc and not (name in BR_SQUAD_REQUESTS and str(q.get('squad_type')) == str(BR_SQUAD_TYPE)):
        return None
    if in_match and name == 'arena_team.view':
        return None         # the paired match answers with both frozen squads (h2h_dd_reply)
    configured = active_br()
    if configured is None:
        return br_refuse('Battle Royale is not enabled on this local server.')
    if name == 'arena_gauntlet.get_gauntlet_price':
        return envelope('<response><gauntlet_price price="0"/></response>'), 'DD Battle Royale: price'
    state = load_state()
    data = br_data(state)
    run_id = data.get('active_run')
    run = data.get('runs', {}).get(str(run_id), {}) if run_id is not None else {}
    br = br_rules_for_run(configured, run)
    version = br_draft_version(run)
    restart = run and version == BR_LEGACY_DRAFT and not br_complete(run)
    rules_changed = run and not br_run_rules_match(br, run)
    requested = q.get('arena_team_id')
    if (name in BR_RUN_REQUESTS and run
            and requested not in (None, 0, '0', DD_TEAM_ID, str(DD_TEAM_ID)) and str(requested) != str(run_id)):
        if name == 'arena_squad.delete_gauntlet':
            return envelope('<response/>'), 'DD Battle Royale: entry already ended'
        return br_refuse('This Battle Royale entry is no longer active.')
    if name == 'arena_squad.view_lineup':
        if rules_changed:
            return envelope(mini_xml(br_lineup(0, {}))), 'DD Battle Royale: rules changed, free entry available'
        if restart:
            return envelope(mini_xml(br_lineup(0, {}))), 'DD Battle Royale: legacy draft needs free restart'
        return envelope(mini_xml(br_lineup(run_id, run))), 'DD Battle Royale: squad'
    if name == 'arena_team.view':
        if q.get('player_id') not in (None, ACCOUNT_ID):
            return br_refuse('Unknown local Battle Royale player.')
        team = {**_DD_STOCK_PRESENTATION, **state.get('arena_team', {}), 'id': DD_TEAM_ID,
                'casual_wins': run.get('wins', 0), 'casual_losses': run.get('losses', 0)}
        visible_run = run if not (restart or rules_changed) else {}
        xml = team_reply(current_squad(br_squad(visible_run)), team) if visible_run else None
        xml = xml or (f'<response><arena_team id="{DD_TEAM_ID}" name="{escape_mini_attr(team.get("name", "Squad"))}" '
                      'draft_state="0" has_dh="1"/><arena_players total="0"/></response>')
        return envelope(br_team_flags(xml, br, visible_run)), 'DD Battle Royale: team'
    if name == 'arena_squad.delete_gauntlet':
        if run and (br.id, run_id) in pending:
            return br_refuse('Wait for the previous Battle Royale result before ending the entry.')
        if run:
            paid = br_end_run(state, br, run, 'forfeit')
            data['active_run'] = None
            save_state(state)
            return envelope('<response/>'), f'DD Battle Royale: entry {run_id} ended ({len(paid)} rewards)'
        return envelope('<response/>'), 'DD Battle Royale: no entry'
    if rules_changed and name not in ('arena_gauntlet.pay_gauntlet', 'arena_gauntlet.entry',
                                      'arena_squad.view_rewards'):
        return br_refuse('The Battle Royale rules changed since this entry began; end the entry and enter again.')
    try:
        if name == 'arena_gauntlet.pay_gauntlet':
            if run and not run.get('closed') and not restart and not rules_changed:
                return envelope('<response/>'), f'DD Battle Royale: entry {run_id} already open'
            if run and (br.id, run_id) in pending:
                return br_refuse('Wait for the previous Battle Royale result before starting a new entry.')
            new_id, new_run, fallback = br_start(configured, br_data(state, create=True))
            if run and not run.get('closed'):
                br_end_run(state, br, run, 'draft rebuilt' if restart else 'rules changed')
            save_state(state)
            return envelope('<response/>'), f'DD Battle Royale: {br_round_log(new_id, new_run, fallback)}'
        if name in ('arena_gauntlet.entry', 'arena_squad.view_rewards'):
            return (envelope(mini_xml(br_reward_view(br, run if not rules_changed else {},
                                                    entry=name == 'arena_gauntlet.entry'))),
                    'DD Battle Royale: rewards')
        if name.startswith('arena_gauntlet.'):
            return br_refuse('This Battle Royale request is unavailable.')
        cards = br_cards(br, version)
        if name == 'arena_squad.view_picks':
            if not run or run.get('closed'):
                return br_refuse('Start a Battle Royale entry first.')
            if restart:
                return br_refuse('This older Battle Royale draft needs a new free entry.')
            return (envelope(mini_xml(br_offer_view(run if version == br_draft.VERSION else {}, cards))),
                    f'DD Battle Royale: drafted entry {run_id}' if br_complete(run)
                    else f'DD Battle Royale: {br_round_log(run_id, run)} offers')
        if name == 'arena_squad.pick_card':
            item = br_item(q.get('item_mlb_player_id'))
            if not run or item is None:
                return br_refuse('Start a Battle Royale draft and select a card.')
            if restart:
                return br_refuse('This older Battle Royale draft needs a new free entry.')
            if run['picks'] and item == run['picks'][-1]:
                return envelope('<response/>'), 'DD Battle Royale: pick already made'
            if run.get('closed') or item not in run.get('offer', ()):
                return br_refuse('Select a card from the current Battle Royale offers.')
            slot = run['offer_slots'][run['offer'].index(item)]
            picked = {**run, 'picks': [*run['picks'], item], 'placements': [*run['placements'], slot]}
            fallback = br_set_offer(picked, br_catalogue())
            if br_complete(picked):
                picked['squad'] = validate_br_squad(br_draft_squad(picked), cards)
            run.update(picked)
            save_state(state)
            return (envelope('<response/>'), f'DD Battle Royale: pick {len(run["picks"])} of {len(BR_ROUNDS)}, '
                    f'{br_round_log(run_id, run, fallback)}')
        # The drafted squad's lineup edits (squad_type 1).
        if not run or not br_complete(run):
            return br_refuse('Finish the Battle Royale draft before changing its lineup.')
        if run.get('closed'):
            return br_refuse('This Battle Royale entry is over.')
        if name == 'arena_squad.generate_lineup':
            run['squad'] = br_draft_squad(run)
        else:
            edited = edit_br_squad(br_squad(run), q, name, run['picks'], cards)
            if edited is None:
                return br_refuse('Choose a drafted player and a roster slot.')
            validate_br_squad(edited, cards, version)
            run['squad'] = edited
        save_state(state)
        root = br_lineup(run_id, run)
        if name == 'arena_squad.generate_lineup':
            root.set('value', '1')
        return envelope(mini_xml(root)), 'DD Battle Royale: lineup edited'
    except (ValueError, KeyError) as error:
        return br_refuse(str(error) if isinstance(error, ValueError) else 'A drafted card left the card catalogue.')


BR_OFFLINE = 'Battle Royale needs online play, which is off.'


def br_offline_reply(name, q):
    """Battle Royale without online play, or None for other requests. The ordinary lineup has no draft_state;
    the game read that as round 0 of a draft and opened an empty draft page. -1 is "no entry": the game's own
    entry page. Everything after it is refused with a reason."""
    if not isinstance(q, dict):
        return None
    squad = name in BR_SQUAD_REQUESTS and str(q.get('squad_type')) == str(BR_SQUAD_TYPE)
    if squad and name == 'arena_squad.view_lineup':
        return envelope(mini_xml(br_lineup(0, {}))), 'DD Battle Royale: online play is off, no entry'
    if name.startswith('arena_gauntlet.') or name in BR_RUN_REQUESTS or squad and name != 'arena_team.view':
        return br_refuse(BR_OFFLINE)
    return None


def br_team_flags(xml, br, run):
    """Show 23 sends br_free="1" on the Battle Royale team (ARENA_MY_TEAM.br_free switches a 2-state widget)
    and the run record as br_wins / br_losses."""
    root = ET.fromstring(xml)
    team = root.find('arena_team')
    team.attrib.update(br_free=str(int(br.entry_stubs == 0)), br_wins=str(run.get('wins', 0)),
                       br_losses=str(min(BR_MAX_LOSSES, run.get('losses', 0))))
    return mini_xml(root)


class BattleRoyaleHooks:
    """What pvp_match.Matcher asks of this server for a Battle Royale search (Config.br)."""

    @staticmethod
    def prepare():
        configured = active_br()
        if configured is None:
            raise ValueError('Battle Royale is not enabled.')
        try:
            state = load_state(migrate_team=False)
        except StateUnreadable:
            raise ValueError('Battle Royale progress could not be read.') from None
        data = br_data(state)
        run_id = data.get('active_run')
        run = data.get('runs', {}).get(str(run_id), {}) if run_id is not None else {}
        if not run or run.get('closed') or not br_complete(run):
            raise ValueError('Finish a Battle Royale draft before searching.')
        br = br_rules_for_run(configured, run)
        if not br_run_rules_match(br, run):
            raise ValueError('The Battle Royale rules changed since this entry began; end the entry and enter again.')
        version = br_draft_version(run)
        squad = validate_br_squad(br_squad(run), br_cards(br, version), version)
        return dict(br=br.match_info(version), run=run_id,
                    frozen=freeze_dd_squad(squad=squad, record=run, captains=False, parallels=False))

    @staticmethod
    def validate_peer(match, snapshot):
        configured = active_br()
        if configured is None or configured.id != match['id']:
            raise ValueError('the peer squad is for other Battle Royale rules')
        version, br = br_draft.VERSION, configured
        if match['rules_hash'] != configured.rules_hash:
            version = BR_LEGACY_DRAFT
            if configured.legacy_rules_hash == bundled_br_rules().legacy_rules_hash:
                old = bundled_br_rules(legacy=True)
                if match['rules_hash'] == old.match_info(version)['rules_hash']:
                    br = old
            if match['rules_hash'] != br.match_info(version)['rules_hash']:
                raise ValueError('the peer squad is for other Battle Royale rules')
        roster = snapshot.get('roster') if isinstance(snapshot, dict) else None
        validate_br_squad(roster, br_cards(br, version), version)
        if any(snapshot.get('captains') or ()) or any(snapshot.get('levels') or ()):
            raise ValueError('Battle Royale squads carry no captains or parallel levels')


def settle_br_record(state, receipt, view, local):
    """The run record for one Battle Royale match (inside h2h_record_result, once per match id); the
    match that ends the run pays its rewards with this receipt."""
    configured = active_br()
    data = br_data(state)
    run = data.get('runs', {}).get(str(view.get('br_run')))
    br = br_rules_for_run(configured, run) if configured is not None and run is not None else None
    receipt.update(br_id=view.get('br_id'), br_run=view.get('br_run'))
    if (br is None or run is None or br.id != view.get('br_id') or run.get('closed') or not br_complete(run)
            or not br_run_rules_match(br, run) or br.match_info(br_draft_version(run))['rules_hash'] != view.get('br_rules')
            or local not in ('win', 'loss')):
        receipt['br_record'] = 'not counted'
        return
    if local == 'win':
        run['wins'] = run.get('wins', 0) + 1
    else:
        run['losses'] = run.get('losses', 0) + 1
    settle_br_program(state, data, run, receipt, view, local, view.get('summary') or {})
    if run['wins'] >= br.max_wins or run['losses'] >= br.max_losses:
        receipt['br_rewards'] = br_end_run(state, br, run, 'completed' if run['wins'] >= br.max_wins else 'eliminated')
    receipt['br_record'] = {'wins': run['wins'], 'losses': run['losses'], 'closed': run.get('closed')}


# ---------------------------------------------------------------- server
H2H_HISTORY = 100        # match rows kept for display and diagnosis
H2H_RECEIPTS = 4096      # match ids kept to refuse a second settlement of the same match
H2H_COUNTS = {'win': 'wins', 'loss': 'losses', 'tie': 'ties', 'no_contest': 'no_contest',
              'disputed': 'disputed', 'unconfirmed': 'unconfirmed'}


def h2h_result_kept(match_id):
    h2h = load_state(migrate_team=False).get('h2h', {})
    return match_id in h2h.get('matches', {}) or match_id in h2h.get('receipts', [])


def h2h_record_result(view):
    """Record one PvP match from this copy's own final ScoreInfo, once per match id.

    The pairing service's settlement only confirms the local result (pvp_match.corroborate): a
    match without a local final result records nothing, and a settlement that disagrees with it
    is counted as disputed. A DD Friend game this copy saw finish pays card PXP from the local
    score even when the peer disputes it or never confirms it, like a game against the CPU.
    DD Ranked records only a confirmed or disputed result and pays only a confirmed one
    (settle_ranked, Show 23's rule)."""
    import pvp_match
    mode = view['mode']
    bucket = {'online_rated': 'rated', 'dd_casual': 'dd_casual', 'dd_friend': 'dd_friend',
              RANKED_MODE: 'ranked', 'events': 'events_results', BR_MODE: 'br_results'}.get(mode)
    record = view['summary'] or {}
    settlement = pvp_match.clean_settlement(view['settlement'])
    outcome, local = pvp_match.corroborate(settlement, view['summary'], view['side'])
    finished = record.get('outcome') == 'FINISHED'
    if bucket is None or outcome is None or outcome == 'unconfirmed' and not (mode in PVP_PAID_MODES and finished):
        return False
    match_id = view['match_id']
    if not isinstance(match_id, str) or not re.fullmatch('[a-f0-9]{32}', match_id):
        return False
    state = load_state(migrate_team=False)
    h2h = state.setdefault('h2h', {})
    matches = h2h.setdefault('matches', {})
    receipts = h2h.setdefault('receipts', [])
    if match_id in matches or match_id in receipts:
        confirm_saved()
        if h2h_result_kept(match_id):
            return False
        return h2h_record_result(view)      # The file was changed by another program. Record it there.
    counts = h2h.setdefault(bucket, {})
    counts[H2H_COUNTS[outcome]] = counts.get(H2H_COUNTS[outcome], 0) + 1
    if (mode in PVP_PAID_MODES and local in ('win', 'loss') and finished
            and view['side'] in SUMMARY_SIDES and view.get('card_ids')):
        settle_batting_pxp(state, record, local == 'win', match_id,
                           card_ids=view['card_ids'], local_side=view['side'])
    report = view['report'] or {}
    innings = record.get('scheduled')
    if finished and view.get('teams'):
        try:
            innings, _, _ = decode_line_score(record, view['teams'])
        except ValueError:
            pass
    receipt = matches[match_id] = dict(
        at=int(time.time()), outcome=outcome, local_outcome=local, side=view['side'],
        role=view['role'], mode=mode, settlement=settlement,
        report={key: report.get(key) for key in ('home_score', 'away_score', 'innings', 'reason')},
        game=record.get('uuid'), teams=record.get('ids'), totals=record.get('totals'),
        innings=innings)
    if mode == RANKED_MODE:
        settle_ranked(state, {**view, 'settlement': settlement}, receipt, outcome, record)
    if mode == 'events' and outcome in ('unconfirmed', 'disputed'):
        # Owner decisions 2026-12-06 (Ranked's rule for the record): a finished Events game the peer never
        # confirmed, or one the two sides disagree on, pays Season XP and PXP from the local score (above,
        # like Casual) but does not count in the event record: no win or loss for the run, no streak or
        # cumulative progress, no rewards.
        receipt.update(event_id=view.get('event_id'), event_run=view.get('event_run'),
                       event_record=f'not counted: {outcome}')
    elif mode == 'events':
        # The run record and the event's rewards are saved with the receipt: paid once per match id.
        settle_event_record(state, receipt, view, local)
    if mode == BR_MODE and outcome in ('unconfirmed', 'disputed'):
        # Owner decision 2026-12-06: a finished Battle Royale game the peer never confirmed, or one the two
        # sides disagree on, pays Season XP and eligible card PXP but does not count in the run: no
        # win or loss, no run rewards or Forever task progress.
        receipt.update(br_id=view.get('br_id'), br_run=view.get('br_run'), br_record=f'not counted: {outcome}')
    elif mode == BR_MODE:
        # Run and Forever progression are saved with their rewards and the match receipt.
        settle_br_record(state, receipt, view, local)
    # Old rows leave the history; their ids stay in the receipts.
    receipts.extend([old for old in matches if old not in receipts])
    for old in list(matches)[:-H2H_HISTORY]:
        del matches[old]
    del receipts[:-H2H_RECEIPTS]
    if not save_state(state):
        confirm_saved()
        if not h2h_result_kept(match_id):
            return h2h_record_result(view)  # The file was changed by another program. Record it there.
    return True


def friend_configuration(env):
    import pvp_match
    platform = env.get('SHOW24_PVP_FRIEND_PLATFORM', pvp_match.FRIEND_PLATFORMS[0])
    if platform not in pvp_match.FRIEND_PLATFORMS:
        raise ValueError('SHOW24_PVP_FRIEND_PLATFORM must be one of ' + ', '.join(pvp_match.FRIEND_PLATFORMS))
    mode = env.get('SHOW24_PVP_FRIEND_ACCOUNT', '32')
    if mode not in ('0', '1', '32'):
        raise ValueError('SHOW24_PVP_FRIEND_ACCOUNT must be 32 (default), 1 (64-bit), or 0 (shared)')
    signal = env.get('SHOW24_PVP_FRIEND_SIGNAL', 'notes')
    if signal not in pvp_match.FRIEND_SIGNALS:
        raise ValueError('SHOW24_PVP_FRIEND_SIGNAL must be notes (default) or legacy')
    key = env.get('SHOW24_PVP_FRIEND_KEY') or None
    friend_id = env.get('SHOW24_PVP_FRIEND_ID') or None
    if friend_id is not None and signal == 'notes':
        raise ValueError('SHOW24_PVP_FRIEND_ID is an unauthenticated test id for legacy signalling; '
                         'use SHOW24_PVP_FRIEND_KEY')
    service_host = pvp_match.service_host_setting(env)
    if friend_id is None and service_host is None:
        # The friend id (and with it the account id) is made for one pairing service.
        raise ValueError('friend play needs SHOW24_PVP_SERVICE: the friend id is made for that service')
    if key is None and friend_id is None:
        key = pvp_match.persistent_friend_key(Path(WORK) / 'pvp-friend-key')
    # Players met are remembered per service next to the key (notes signalling only; v6 review N2).
    met_path = Path(WORK) / 'pvp-friend-met.json' if friend_id is None else None
    return pvp_match.FriendDesk(platform, friend_id, account_mode=mode, signal=signal, key=key,
                                service_host=service_host or '', met_path=met_path)


def friend_runtime_env(env):
    """The runtime variables that go with this server's friend settings: the account id the
    runtime signs in with, and the player name the game shows on its own lobby card (the
    runtime's user name). The other player sees SHOW24_PVP_NAME, so both use that name."""
    import pvp_match
    name = env.get('SHOW24_PVP_NAME', USER_NAME)
    if not pvp_match.PLAYER_NAME.fullmatch(name):
        raise ValueError('SHOW24_PVP_NAME must be 3–16 letters, digits, underscores or hyphens')
    return {'BB_LOCAL_ACCOUNT_ID': str(friend_configuration(env).login_account), 'BB_USER_NAME': name}


def pvp_configuration(env, *, rules=(), content_hashes=None, log=print):
    if not env.get('SHOW24_PVP_SERVICE', '').strip():
        return None
    import pvp_match
    enable_casual = env.get('SHOW24_PVP_DD_CASUAL', '0')
    if enable_casual not in ('0', '1'):
        raise ValueError('SHOW24_PVP_DD_CASUAL must be 0 or 1')
    roster_dir = Path(ROSTER_DIRS[ROSTER_SOURCE])
    overlay_budget = ROSTER_OVERLAY_TOTAL_BYTES

    def roster_hash(name):
        nonlocal overlay_budget
        if content_hashes is not None and name in content_hashes:
            return content_hashes[name]
        stock = roster_dir / name
        if not rules:
            return pvp_match.file_hash(stock)
        source, data = read_effective_roster(stock, name, rules, log, overlay_budget)
        if source != stock:
            overlay_budget -= len(data)
        return hashlib.sha256(data).hexdigest()

    config = pvp_match.Config.from_environment(
        env, ADDRESS, lambda name: bytes(session_ticket(Writer(), name).b), USER_NAME,
        [__file__, pvp_match.__file__, LAYOUT.messages], base=LAYOUT.base,
        roster_dir=roster_dir, build=GAME_BUILD, port=PORT, on_settled=h2h_record_result,
        roster_hash=roster_hash)
    if enable_casual == '1':
        # Hash the resolved card definitions too, including locally imported editions.
        catalogue = sorted(all_cards(), key=lambda card: card['item_id'])
        unis = pvp_match.file_hash(MLB_UNIS)

        def dd_hash(data_hash):
            content = (data_hash, unis, catalogue)
            return hashlib.sha256(json.dumps(content, sort_keys=True).encode('ascii')).hexdigest()
        config.dd_data_hash = dd_hash(config.identity['data_hash'])
        # The DD friend queues hash the same data without SHOW24_PVP_INNINGS: a friend match plays the
        # innings of its accepted challenge, so friends with other innings settings still meet.
        config.dd_friend_hash = dd_hash(config.friend_data_hash)
        config.dd_freeze, config.dd_restore, config.dd_bind = freeze_dd_squad, restore_dd_squad, bind_dd_squads
    enable_ranked = env.get('SHOW24_PVP_DD_RANKED', '0')
    if enable_ranked not in ('0', '1'):
        raise ValueError('SHOW24_PVP_DD_RANKED must be 0 or 1')
    if enable_ranked == '1':
        if enable_casual != '1':
            raise ValueError('SHOW24_PVP_DD_RANKED requires SHOW24_PVP_DD_CASUAL=1')
        config.ranked_prepare = ranked_prepare
    enable_friend = env.get('SHOW24_PVP_DD_FRIEND', '0')
    if enable_friend not in ('0', '1'):
        raise ValueError('SHOW24_PVP_DD_FRIEND must be 0 or 1')
    if enable_friend == '1':
        if enable_casual != '1':
            raise ValueError('SHOW24_PVP_DD_FRIEND requires SHOW24_PVP_DD_CASUAL=1')
        config.friend = friend_configuration(env)
        global ACCOUNT_ID, MINI_OWNERS
        ACCOUNT_ID = pvp_match.LOCAL_ACCOUNT_ID = config.friend.login_account
        MINI_OWNERS = (ACCOUNT_ID, *MINI_OWNERS[1:])
    enable_events = env.get('SHOW24_PVP_DD_EVENTS', '0')
    if enable_events not in ('0', '1'):
        raise ValueError('SHOW24_PVP_DD_EVENTS must be 0 or 1')
    EVENTS_SETUP.clear()
    if enable_events == '1':
        if enable_casual != '1':
            raise ValueError('SHOW24_PVP_DD_EVENTS requires SHOW24_PVP_DD_CASUAL=1')
        events, active = events_configuration(env)
        EVENTS_SETUP.update(events=events, active=active)
        config.events = EventsHooks()
    enable_br = env.get('SHOW24_PVP_DD_BR', '0')
    if enable_br not in ('0', '1'):
        raise ValueError('SHOW24_PVP_DD_BR must be 0 or 1')
    BR_SETUP.clear()
    if enable_br == '1':
        if enable_casual != '1':
            raise ValueError('SHOW24_PVP_DD_BR requires SHOW24_PVP_DD_CASUAL=1')
        BR_SETUP['br'] = br_configuration(env)
        config.br = BattleRoyaleHooks()
    return config


def friend_list_reply(desk, name, q):
    """The players waiting in the friend lobby. player.get_friend_list (reader 0x98f980) fills the
    Friends List tab at sign-in and after a push; player.mlbts_get_friend_list (hook 0xd3e670)
    fills the Requests and Blocked tabs, which stay empty.

    A friend who is searching or playing (its presence says in_game, v10) is listed with the line
    "In a game" under its name: DisplayString is that line (live: "In Diamond Dynasty", 2026-12-05
    run, 10-friends.png). Presence stays 1, the only value seen live (it keeps the Challenge entry);
    0 makes the game write "Offline" over the line (0x1666280), and the other values map to other
    internal card states (0xd3daf7: 2..9 and 11..16 -> 0, 10 -> 3, 0 and 1 -> 4) whose look and menu
    effect are untested. A challenge to a busy friend is answered "unavailable" by this server."""
    import pvp_match
    response = ET.Element('response')
    friends = ET.SubElement(response, 'Friends')
    rows = sorted(desk.rows.values(), key=lambda row: (row['name'].lower(), row['account']))
    if name == 'player.mlbts_get_friend_list' and q.get('include_friends') is not True:
        rows = []
    for row in rows:
        entry = mini_node(friends, 'FriendEntry', Username=row['name'], Icon='', IsInvite='false',
                          IsMyInvite='false', AreFriends='true', IsBlocked='false', AcctId=row['account'],
                          HasPenalty='false', Presence=1, Platform=desk.platform,
                          DisplayString=(pvp_match.FRIEND_SHOWN_IN_GAME if row.get('busy')
                                         else pvp_match.FRIEND_SHOWN_AVAILABLE), SkillLevel=0, NamePlate='', Level=1,
                          LevelProgress=0, Prestige=0)
        mini_node(ET.SubElement(entry, 'Platforms'), 'PlatformInfo', Platform=desk.platform,
                  PlatformId=row['account'], PlatformUsername=row['name'])
    return envelope(mini_xml(response)), f'DD Friend: {len(rows)} listed'


RATED_COEFFICIENTS = {
    f'coeff_f{index}{lane}': value
    for lane, coefficients in (('a', (3, 4, 67.307, 0.0436, 0, 45)),
                               ('b', (3, 4, 67.307, 0.0436, 5, 35)))
    for index, value in enumerate(coefficients, 1)
}


def pvp_service_reply(req, matcher, control):
    name = req['name']
    q = params_of(req['params'])
    if matcher.arena_menu is not None:
        matcher.arena_menu.observe(name, q)
    if not isinstance(q, dict):
        return None
    desk = matcher.friend_desk()
    if desk is not None and name in ('player.get_friend_list', 'player.mlbts_get_friend_list'):
        return friend_list_reply(desk, name, q)
    if (ranked := ranked_reply(name, q, matcher)) is not None:
        return ranked
    if matcher.cfg.events is not None:
        if control is None and name in EVENT_PROFILE_REQUESTS and type(q.get('player_id')) is int:
            row = getattr(matcher, 'event_profile_rows', {}).get(q['player_id'])
            if row is not None:
                return event_leaderboard_profile(name, row)
        friend_rows = desk.rows.values() if desk is not None else ()
        profile_rows = {} if control is None and name in EVENT_STANDINGS_REQUESTS else None
        if reply := events_reply(name, q, matcher.name, matcher.events_waiting, friend_rows,
                                 profile_rows=profile_rows, pending=matcher.cfg.events_pending):
            if profile_rows is not None:
                matcher.event_profile_rows = profile_rows
            return reply
    response = ET.Element('response')
    session = control or matcher.session
    if getattr(matcher.cfg, 'br', None) is not None:
        in_match = (session is not None and session.mode == BR_MODE and session.dd is not None
                    and not session.closed)
        if reply := br_reply(name, q, pending=matcher.cfg.br_pending, in_match=in_match):
            return reply
    if session is not None and session.mode in ('dd_casual', 'dd_friend', RANKED_MODE, 'events', BR_MODE):
        if name == 'arena_game.summary' and session.record and q.get('uuid') == session.record['uuid']:
            record, teams = session.record, session.dd_teams
            try:
                innings, runs, errors = decode_line_score(record, teams)
            except ValueError:
                innings, runs, errors = fallback_innings(record), {}, {}
            summary = ET.fromstring(summary_response(teams, record, innings, runs, errors))
            summary.find('arena_game_summary').attrib.update(
                game_type={'dd_friend': 'DD Friend', RANKED_MODE: 'DD Ranked', 'events': 'DD Events',
                           BR_MODE: 'DD Battle Royale'}.get(
                    session.mode, 'DD Casual'),
                is_ai_game='false')
            return envelope(mini_xml(summary)), 'DD Casual: paired summary'
        if not session.control_ended:
            if reply := h2h_dd_reply(name, q, session):
                return reply
        if name == 'mlb_game.view_post_game' and session.dd_postgame:
            friend = session.mode == 'dd_friend'
            # DD Ranked's XP waits for the settlement, so its postgame consumes nothing.
            return envelope(view_post_game(req['params'], consume=session.mode in PVP_PAID_MODES)), (
                'DD Friend: postgame' if friend else 'DD Ranked: postgame' if session.mode == RANKED_MODE
                else 'DD Casual: postgame')
        if name == 'game_option.view' and session.control_ended:
            session.dd_postgame = False
    if name == 'pitcher_rotation_energy.view' and str(q.get('player_id', ACCOUNT_ID)) == str(ACCOUNT_ID):
        matcher.menu_seen = True
        fresh = {f'{group}_slot_{n}': 100 for group, count in
                 (('sp', 5), ('releiver', 7), ('closer', 1)) for n in range(1, count + 1)}
        mini_node(response, 'pitcher_rotation', **fresh)
    elif name == 'player.info' and str(q.get('id')) == str(ACCOUNT_ID):
        matcher.menu_seen = True
        rated = load_state(migrate_team=False).get('h2h', {}).get('rated', {})
        mini_node(response, 'player', elo=max(0, 1500 + 10 * (rated.get('wins', 0) - rated.get('losses', 0))))
    elif name == 'playnow_settings.view' and q.get('type') == 'GLOBAL':
        matcher.menu_seen = True
        mini_node(response, 'playnow_settings', **RATED_COEFFICIENTS)
    elif session is None or session.closed or session.mode != 'online_rated':
        return None
    elif name == 'game_option.view' and q.get('game_type') == 'EXHIBITION':
        mini_node(response, 'game_options', innings=matcher.cfg.innings, hitting_difficulty='Veteran',
                  pitching_difficulty='Veteran', guess_pitch='Off', quick_counts='Off', strike_zone='On',
                  hot_zones='Off', balks='Off', umpire_accuracy='Perfect', umpire_close_plays='Perfect',
                  ejections='Off', injuries='Off', presentation_mode='Broadcast', extra_innings_runner='On')
    elif name == 'mlb_game.view_post_game':
        # Online Rated earns Season XP from the game's own XP grants like a CPU game (owner decision
        # 2026-12-06: "Keep it"): the grants are recorded as they arrive (never held or dropped) and
        # this postgame redeems them. Until v9 this postgame redeemed nothing and the XP waited for the
        # next CPU or DD postgame, which a postgame after the session closed already did.
        return envelope(view_post_game(req['params'])), 'Online Rated postgame'
    elif name != 'mlb_game.create':
        return None
    return envelope(mini_xml(response)), 'Online Rated'


class Log:
    def __init__(self, path=None):
        self.f = open(path, 'a', encoding='utf-8') if path else None
        self.t0 = time.time()

    def __call__(self, text):
        line = f'{time.time() - self.t0:9.3f} {text}'
        print(line, flush=True)
        if self.f:
            self.f.write(line + '\n')
            self.f.flush()


def hexdump(data, limit=256):
    return data[:limit].hex(' ') + (f' ... ({len(data)} bytes)' if len(data) > limit else '')


async def handle(reader, writer, log, opts, counter=[0]):
    counter[0] += 1
    cid = counter[0]
    OPEN_CONNECTIONS[asyncio.current_task()] = writer
    try:
        await _handle(reader, writer, log, opts, cid)
    finally:
        OPEN_CONNECTIONS.pop(asyncio.current_task(), None)


async def _handle(reader, writer, log, opts, cid):
    peer = writer.get_extra_info('peername')
    sslobj = writer.get_extra_info('ssl_object')
    log(f'[c{cid}] connected from {peer}, {sslobj.version() if sslobj else "no TLS"}, '
        f'{sslobj.cipher()[0] if sslobj else ""}')
    seen = {}
    conquest_receipts = {}
    pvp = opts.get('pvp')
    control = None

    async def send(data, what):
        writer.write(chunk(data))
        await writer.drain()
        log(f'[c{cid}] -> {what} ({len(data)} bytes)')

    matcher = None
    if pvp is not None:
        from pvp_match import Matcher

        async def send_pvp(name, body, what):
            await send(frame(name, body), what)

        matcher = Matcher(pvp, send_pvp, log)

    plain = bytearray()
    chunks = [0]

    async def read_frame():
        while True:
            if len(plain) >= 8:
                length, type_id = struct.unpack_from('<II', plain)
                if length < 8 or length > 16 * 1024 * 1024:
                    raise ValueError(f'bad frame length {length}: {bytes(plain[:32]).hex(" ")}')
                if len(plain) >= length:
                    body = bytes(plain[8:length])
                    del plain[:length]
                    return type_id, body
            flags, data = await read_chunk(reader)
            chunks[0] += 1
            if chunks[0] <= 4 or flags != 2:
                log(f'[c{cid}] chunk {chunks[0]}: flags {flags:#04x}, {len(data)} bytes'
                    + (' (was compressed)' if flags & 4 else ''))
            plain.extend(data)

    async def pinger():
        # Also the abandoned-match check of an open PvP match (pvp_match.PVP_ABANDON_SECONDS), which
        # runs even with pings off (--ping=0).
        try:
            while opts['ping'] > 0 or matcher is not None:
                period = opts['ping'] if opts['ping'] > 0 else None
                if control is not None or period is None:
                    import pvp_match
                    check = pvp_match.PVP_ABANDON_CHECK_SECONDS
                    period = min(period, check) if period else check
                await asyncio.sleep(period)
                if control is not None:
                    try:
                        control.check_progress()
                    except Exception as e:      # the check must never end the connection
                        log(f'[c{cid}] abandoned-match check failed: {e!r}')
                if opts['ping'] > 0:
                    await send(frame('olServerPing', Writer().u8(0)), 'olServerPing')
        except (ConnectionError, asyncio.CancelledError):
            pass

    ping_task = asyncio.create_task(pinger())
    try:
        while True:
            type_id, body = await read_frame()
            name = NAMES.get(type_id, f'unknown_{type_id:08x}')
            seen[name] = seen.get(name, 0) + 1
            if name == 'olServiceRequest':
                try:
                    req = parse_service_request(body)
                except Exception as e:  # keep the bytes if our reading of the layout is wrong
                    log(f'[c{cid}] <- olServiceRequest could not be read ({e}): {hexdump(body)}')
                    continue
                log(f'[c{cid}] <- request #{req["id"]} {req["name"]} {req["params"]}'
                    + (f' attachments {req["attachments"]}' if req['attachments'] else ''))
                game_data = req['blobs'].get('game_data')
                session = control or (matcher.session if matcher else None)
                dd_upload = False
                if matcher and matcher.arena_menu is not None and req['name'] == 'mlb_game.create':
                    from pvp_match import DD_SUBMODES
                    dd_upload = bool(session and session.dd_postgame and (not session.closed or game_data is None))
                    if not dd_upload:
                        try:
                            dd_upload = mini_game_mode(game_data) in DD_SUBMODES.values()
                        except (ValueError, struct.error):
                            pass
                if game_data is not None and not dd_upload:
                    try:
                        os.makedirs(WORK, exist_ok=True)
                        with open(os.path.join(WORK, 'last-game_data.bin'), 'wb') as f:
                            f.write(game_data)
                    except OSError as e:
                        log(f'[c{cid}] game_data capture failed: {e!r}')
                stat_diagnostics = []
                diagnostic_token = GAME_STAT_DIAGNOSTICS.set(stat_diagnostics)
                if matcher and control is None and pvp.friend is not None:
                    if req['name'] in ('player.get_friend_list', 'player.mlbts_get_friend_list'):
                        await matcher.friend_refresh()      # signing in lists the player
                if (matcher and control is None and pvp.events is not None
                        and req['name'] in EVENT_STANDINGS_REQUESTS):
                    await matcher.events_waiting_refresh()  # the Events leaderboard lists who waits
                try:
                    paired = ((envelope(), 'DD Casual: result via ScoreInfo') if dd_upload else
                              pvp_service_reply(req, matcher, control) if matcher else None)
                    if paired is None and (matcher is None or getattr(matcher.cfg, 'br', None) is None):
                        paired = br_offline_reply(req['name'], params_of(req['params']))
                    if paired is not None:
                        conquest_receipts.pop('last_delete', None)
                    text, kind = (paired if paired is not None
                                  else conquest_transport_reply(conquest_receipts, req, opts['reply'], game_data))
                except Exception as e:      # a reply that cannot be made must not end the connection
                    log(f'[c{cid}] reply for {req["name"]} failed: {e!r}')
                    if req['name'] == 'mlb_game.view_post_game':
                        text, kind = POST_GAME_FALLBACK, 'required post_game fallback'
                    elif type(e).__name__ == 'StateUnreadable':     # by name: the class is new after a code reload
                        text = envelope(status=1, message='Your progress file could not be read. Close the game '
                                                          'and check your progress after restarting.')
                        kind = 'refused: progress unreadable'
                    else:
                        text, kind = EMPTY_XML, 'empty after an error'
                finally:
                    GAME_STAT_DIAGNOSTICS.reset(diagnostic_token)
                if stat_diagnostics:
                    log(f'[c{cid}] game stats #{req["id"]}: ' + ' | '.join(stat_diagnostics))
                if _reload['note']:
                    log(_reload['note'])
                    _reload['note'] = None
                if text is not None:
                    if REPLY_LOG_PREFIXES and req['name'].startswith(REPLY_LOG_PREFIXES):
                        body_text = text.decode('utf-8', 'replace') if isinstance(text, bytes) else str(text)
                        log(f'[c{cid}] reply body #{req["id"]} {req["name"]}: {body_text[:2048]}')
                    await send(build_service_response(req['id'], req['name'], text),
                               f'reply #{req["id"]} {req["name"]} ({kind})')
            elif name.startswith('olAuthLogin') and not name.startswith('olAuthLoginResult'):
                log(f'[c{cid}] <- {name}: {hexdump(body)}')
                await send(build_auth_result(), 'olAuthLoginResultV3 (accepted)')
            elif name in ('olAccountLoginRequest', 'olAccountLoginWithFlagsRequest'):
                log(f'[c{cid}] <- {name}: {hexdump(body, 96)}')
                await send(build_account_response(pvp.name if pvp else USER_NAME), 'olAccountLoginResponse (accepted)')
            elif name == 'olQueryService':
                log(f'[c{cid}] <- olQueryService: {hexdump(body, 48)}')
                await send(build_service_answer(), f'olServiceAnswer ({ADDRESS}:{PORT})')
            elif name == 'olAsyncMatchListRequest':
                # Show 24 asks for its asynchronous match list at sign-in (sender 0x937a00 in 01.00) and
                # keeps a busy flag until the response arrives; the reader accepts a count of zero
                # (u32 count, then one 16-byte id per match). Names are descriptive: the class names are
                # not in the executable. Study: docs/cpu-challenge.md.
                log(f'[c{cid}] <- {name}: {len(body)} bytes')
                await send(frame('olAsyncMatchListResponse', Writer().u32(0)), 'olAsyncMatchListResponse (empty)')
            elif name == 'olClientPong':
                if seen[name] <= 3:
                    log(f'[c{cid}] <- olClientPong {body.hex()}')
            elif matcher and name == 'olChallengeRequestMatchH2H' and control is None:
                await matcher.on_request(body)
            elif matcher is None and name == 'olChallengeRequestMatchH2H':
                # Online play off. Unanswered, "Searching for opponent" stayed on the screen for good. The same
                # failed result ends a search that online play has to refuse.
                import pvp_match
                log(f'[c{cid}] <- {name}: {len(body)} bytes')
                await send(frame('olChallengeMatchResult', pvp_match.no_match(
                    ADDRESS, PORT, bytes(session_ticket(Writer()).b), GAME_BUILD)),
                           'olChallengeMatchResult (no opponent, online play is off)')
            elif matcher and name == 'olChallengeRequestMatchInvite' and control is None:
                await matcher.on_invite(body)
            elif matcher and name == 'olChatMessage' and control is None:
                await matcher.on_chat(body)
            elif matcher and name == 'olChallengeCancelRequest' and control is None:
                if len(body) == 1:
                    await matcher.on_cancel()
            elif matcher and name in ('olChallengeUdsInfo', 'olUniversalProfileChallengeOptionEvent'):
                if matcher.arena_menu is not None:
                    matcher.arena_menu.observe(name, None)
                log(f'[c{cid}] <- {name}: {len(body)} bytes')
            elif matcher and name == 'olGameRequestSession':
                session = pvp.game_control.accept(body) if control is None and matcher.session is None else None
                if session is None:
                    mode = 'PvP' if matcher.arena_menu is not None else 'Rated'
                    await send(frame('olGameSessionDenied', Writer().string(f'No active local {mode} session')),
                               'olGameSessionDenied')
                else:
                    control = session
                    for message, response in control.enter():
                        await send(frame(message, response), message)
            elif matcher and name == 'olGameScoreInfo':
                if control is not None:
                    try:
                        control.score(body, decode_summary_record)
                    except (ValueError, struct.error) as error:
                        log(f'[c{cid}] ignored ScoreInfo ({error})')
            elif name == 'olUniversalProfileXPGrantMultipleEvent':
                try:
                    session = control or (matcher.session if matcher else None)
                    live = live_module()
                    fn = live.xp_grant_answer if live is not None else xp_grant_answer
                    if session is not None and getattr(session, 'abandoned', None) is not None:
                        # An abandoned match pays nothing, a recovered game's postgame grants included.
                        answer, note = xp_grant_answer(body, record_grants=False)
                    elif session is not None and session.dd_postgame and session.mode == RANKED_MODE:
                        answer, note = fn(body, hold_for=session.match_id)
                    elif session is not None and session.dd_postgame and session.mode not in PVP_PAID_MODES:
                        answer, note = xp_grant_answer(body, record_grants=False)
                    else:
                        answer, note = fn(body)
                except Exception as e:
                    answer, note = None, f'xp grant answer failed: {e!r}'
                if _reload['note']:
                    log(_reload['note'])
                    _reload['note'] = None
                log(f'[c{cid}] <- {name}: {note}')
                if answer:
                    await send(answer, 'olUniversalProfileXPGrantEventResponse')
            else:
                if matcher and matcher.arena_menu is not None:
                    matcher.arena_menu.observe(name, None)
                log(f'[c{cid}] <- {name} (no answer known): {hexdump(body)}')
    except asyncio.IncompleteReadError as e:
        log(f'[c{cid}] ' + ('closed: the server is stopping' if STOPPING.is_set() else 'closed by the game')
            + (f'; {len(e.partial)} bytes of an unfinished chunk: {e.partial[:48].hex(" ")}' if e.partial else '')
            + (f'; {len(plain)} bytes of an unfinished frame: {bytes(plain[:48]).hex(" ")}' if plain else ''))
    except ValueError as e:
        log(f'[c{cid}] could not read the stream ({e}); closing')
    except ConnectionError as e:
        # A game that is closed or killed drops its sockets (Windows: WinError 64 or 10054). That is
        # an end of the connection like any other; an open match settles (or records nothing) below.
        log(f'[c{cid}] ' + ('closed: the server is stopping' if STOPPING.is_set()
                             else f'connection dropped by the game ({e})'))
    finally:
        ping_task.cancel()
        log(f'[c{cid}] summary: ' + ', '.join(f'{k} x{v}' for k, v in sorted(seen.items())))
        try:
            writer.close()
        except Exception:
            pass
        if control is not None:
            control.finish()
        if matcher is not None:
            await matcher.close()


def server_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(os.path.join(WORK, 'server.pem'), os.path.join(WORK, 'server.key'))
    return ctx  # the game's client certificate is neither asked for nor checked


async def serve(host, port, log, opts):
    return await asyncio.start_server(lambda r, w: handle(r, w, log, opts), host, port, ssl=server_context())


# ---------------------------------------------------------------- orderly stop
# A launcher stops the server by creating the --stop-file (or with Ctrl+C / Ctrl+Break / SIGTERM).
# The server then stops listening, closes the game connections (an open match without a local
# final records nothing), waits for PvP settlements already under way, and exits with code 0.
# TerminateProcess (Popen.terminate on Windows) cannot be caught and always leaves exit code 1.
OPEN_CONNECTIONS = {}          # handler task -> its stream writer
STOPPING = asyncio.Event()     # set once an orderly stop has begun (only read, never awaited)
STOP_FILE_POLL = 0.25
SHUTDOWN_CONNECTION_WAIT = 10.0
# The longest an orderly stop takes: the game connections (SHUTDOWN_CONNECTION_WAIT), the PvP
# settlements (pvp_match.SETTLE_STOP_WAIT, 45 s) and the listeners (SHUTDOWN_CONNECTION_WAIT) make
# 65 s. launcher-spec.md tells the launcher to wait this long before it terminates the server
# (2026-12-06 v5 review #7: the spec said 60 s); keep the two in step.
LAUNCHER_STOP_WAIT = 75.0


def settle_shutdown_wait():
    try:
        import pvp_match
        return pvp_match.SETTLE_STOP_WAIT
    except ImportError:
        return 45.0


async def watch_stop_file(path, stop, log):
    while not stop.is_set():
        if os.path.exists(path):
            log(f'stop requested ({path})')
            stop.set()
            return
        await asyncio.sleep(STOP_FILE_POLL)


def install_stop_signals(stop, log):
    """Ctrl+C, Ctrl+Break (Windows) and SIGTERM start an orderly stop."""
    import signal
    loop = asyncio.get_running_loop()

    def requested(number, _frame):
        loop.call_soon_threadsafe(log, f'stop requested (signal {number})')
        loop.call_soon_threadsafe(stop.set)
    for name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), requested)
            except (OSError, ValueError):
                pass


async def stop_service(listeners, log, opts):
    STOPPING.set()
    if hasattr(opts.get('pvp'), 'shutting_down'):
        opts['pvp'].shutting_down = True    # pairing calls from now on use the short shutdown timeout
    if getattr(opts.get('pvp'), 'abandoned', None) is not None:
        opts['pvp'].abandoned = None    # GET /__pvp/match: an orderly stop clears an abandoned match
    for listener in listeners:
        listener.close()
    handlers = list(OPEN_CONNECTIONS.items())
    for _task, writer in handlers:
        try:
            writer.close()
        except Exception:
            pass
    if handlers:
        _done, late = await asyncio.wait([task for task, _ in handlers], timeout=SHUTDOWN_CONNECTION_WAIT)
        for task in late:
            task.cancel()
        if late:
            log(f'stop: {len(late)} connection(s) did not close in time')
            await asyncio.gather(*late, return_exceptions=True)
    pvp = opts.get('pvp')
    stopping = getattr(pvp, 'stopping', None)
    if stopping is not None:
        stopping.set()          # settlements still polling take one last look and end
    settling = [task for task in getattr(pvp, 'settling', ()) if not task.done()]
    if settling:
        wait = settle_shutdown_wait()
        log(f'stop: waiting up to {wait:.0f} s for {len(settling)} PvP settlement(s)')
        _done, late = await asyncio.wait(settling, timeout=wait)
        for task in late:
            task.cancel()
        if late:
            log(f'stop: {len(late)} PvP settlement(s) still open; nothing more recorded for them')
            await asyncio.gather(*late, return_exceptions=True)
    for listener in listeners:
        close_clients = getattr(listener, 'close_clients', None)
        if close_clients is not None:
            close_clients()        # web keep-alive connections
        try:
            async with asyncio.timeout(SHUTDOWN_CONNECTION_WAIT):
                await listener.wait_closed()
        except TimeoutError:
            log('stop: a listener did not close in time')
    # Here and not only in main(): leftover threads can keep asyncio.run() going after this.
    progress_file.flush_all(wait=UNSAVED_LAST_WAIT, last=True)


async def serve_until_stopped(log, opts, stop, *, address=None, port=None, web_port=None, ready=None):
    """Serve the game and web ports until ``stop`` is set, then stop in order (stop_service)."""
    srv = await serve(address or ADDRESS, PORT if port is None else port, log, opts)
    try:
        web = await serve_web(address or ADDRESS, WEB_PORT if web_port is None else web_port, log, opts)
    except OSError:
        srv.close()
        await srv.wait_closed()
        raise
    log(f'{TITLE_ID} build {GAME_BUILD}: listening on {address or ADDRESS}:{srv.sockets[0].getsockname()[1]} '
        f'for {", ".join(HOSTS)}; ping every {opts["ping"]} s, replies: {opts["reply"]}; web API on '
        f'http://{address or ADDRESS}:{web.sockets[0].getsockname()[1]}')
    if ready is not None:
        ready(srv, web)
    serving = [asyncio.create_task(srv.serve_forever()), asyncio.create_task(web.serve_forever())]
    waiter = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait([*serving, waiter], return_when=asyncio.FIRST_COMPLETED)
        for task in serving:
            if task in done and not task.cancelled() and task.exception() is not None:
                raise task.exception()
    finally:
        waiter.cancel()
        await stop_service((srv, web), log, opts)
        for task in serving:
            task.cancel()
        await asyncio.gather(*serving, waiter, return_exceptions=True)
    log('stopped in order')


# ---------------------------------------------------------------- the account service's web API
# The game asks the console's web API layer for the block list, presence and the like. With
# SHAD_SCOUT_WEBAPI_URL the emulator sends those requests here as plain HTTP.
WEB_PORT = 10080


def web_answer(method, path):
    base, _, query = path.partition('?')
    if base == '/v1/users/me/blocks':
        return 200, {'blocks': [], 'nextOffset': None, 'totalItemCount': 0}
    if base == '/v1/users/basicPresences':
        ids = [x for part in query.split('&') if part.startswith('accountIds=') for x in part[11:].split(',') if x]
        return 200, {'basicPresences': [{'accountId': i, 'onlineStatus': 'online', 'inContext': False} for i in ids]}
    if base.startswith('/v2/profanity/filter'):
        return 200, {'message': ''}
    if base.startswith('/__host/') and method in ('GET', 'HEAD'):
        art = (live_module() or sys.modules[__name__]).card_art()['files'].get(base)
        if art is not None:
            return 200, art                 # a special card's art ZIP (card_art())
    if base.startswith('/__host/'):
        # A file the game fetches from an outside host (SHAD_SCOUT_HTTP_SINK). The maintenance
        # notice is read for these three keys (parser at image offset 0xbb99f0).
        if base.endswith('/maint/message.json'):
            return 200, {'currently_under_maintenance': False, 'start_time_epoch': 0, 'message': ''}
        if '/scout-content/' in base:
            name = os.path.basename(base)
            for kind, info in _content_info.items():
                if name in (info['name'], kind + '.zip'):
                    return 200, info['data']
        return 404, {}
    return 200, {}


async def handle_web(reader, writer, log, opts=None):
    try:
        while True:
            head = await reader.readuntil(b'\r\n\r\n')
            lines = head.decode('latin1').split('\r\n')
            method, path, _ = (lines[0].split(' ') + ['', ''])[:3]
            headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(':') for l in lines[1:] if l)}
            body = await reader.readexactly(int(headers.get('content-length', '0') or 0))
            pvp = opts.get('pvp') if opts else None
            route = path.partition('?')[0]
            pvp_route = method == 'GET' and route in ('/__pvp/status', '/__pvp/fixture', '/__pvp/match')
            cache_header = ''
            if pvp_route:
                status = 200
                if pvp is not None:
                    obj = pvp.web_reply(path)
                elif route == '/__pvp/status':
                    obj = b'disabled\n'
                else:
                    obj = {'state': 'none'} if route == '/__pvp/match' else {'fixture': None}
                cache_header = 'Cache-Control: no-store\r\n'
            else:
                status, obj = web_answer(method, path)
            if isinstance(obj, bytes):
                if not pvp_route:
                    log(f'[web] {method} {path} -> {status} file of {len(obj)} bytes' + (f' ({headers["range"]})' if 'range' in headers else ''))
                data, kind = obj, 'text/plain; charset=utf-8' if pvp_route else 'application/zip'
            else:
                if not pvp_route:
                    log(f'[web] {method} {path}' + (f' body {body[:300]!r}' if body else '')
                        + (f' -> {status} {json.dumps(obj)[:200]}' if obj != {} else f' -> {status} {{}} (no answer known)'))
                data, kind = json.dumps(obj).encode(), 'application/json; charset=utf-8'
            close = any(token.strip().lower() == 'close'
                        for token in headers.get('connection', '').split(','))
            connection = 'close' if close else 'keep-alive'
            head = (f'HTTP/1.1 {status} {"OK" if status == 200 else "Not Found"}\r\nContent-Type: {kind}\r\n'
                    f'Content-Length: {len(data)}\r\n{cache_header}Connection: {connection}\r\n\r\n').encode()
            writer.write(head if method == 'HEAD' else head + data)
            await writer.drain()
            if close:
                return
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def serve_web(host, port, log, opts):
    return await asyncio.start_server(lambda r, w: handle_web(r, w, log, opts), host, port)


# ---------------------------------------------------------------- certificates
RSA_BITS = 2048
RSA_EXPONENT = 65537
RSA_PRIME_ROUNDS = 64


@lru_cache(maxsize=1)
def small_primes():
    primes = []
    for candidate in range(2, 2000):
        if all(candidate % p for p in primes if p * p <= candidate):
            primes.append(candidate)
    return tuple(primes)


def probable_prime(candidate):
    if any(candidate % p == 0 for p in small_primes()):
        return False
    odd = candidate - 1
    shifts = (odd & -odd).bit_length() - 1
    odd >>= shifts
    for _ in range(RSA_PRIME_ROUNDS):
        witness = secrets.randbelow(candidate - 3) + 2
        value = pow(witness, odd, candidate)
        if value in (1, candidate - 1):
            continue
        for _ in range(shifts - 1):
            value = value * value % candidate
            if value == candidate - 1:
                break
        else:
            return False
    return True


def rsa_prime():
    bits = RSA_BITS // 2
    while True:
        # The high two bits guarantee a full-width modulus.
        candidate = secrets.randbits(bits) | (3 << (bits - 2)) | 1
        if math.gcd(candidate - 1, RSA_EXPONENT) == 1 and probable_prime(candidate):
            return candidate


def der(tag, payload):
    size = len(payload)
    if size < 128:
        length = bytes([size])
    else:
        raw = size.to_bytes((size.bit_length() + 7) // 8, 'big')
        length = bytes([128 | len(raw)]) + raw
    return bytes([tag]) + length + payload


def der_seq(*fields):
    return der(0x30, b''.join(fields))


def der_int(number):
    raw = number.to_bytes(max(1, (number.bit_length() + 7) // 8), 'big')
    return der(2, b'\0' + raw if raw[0] & 128 else raw)


def der_oid(*arcs):
    body = bytearray()
    for arc in (40 * arcs[0] + arcs[1], *arcs[2:]):
        groups = [arc & 127]
        arc >>= 7
        while arc:
            groups.append((arc & 127) | 128)
            arc >>= 7
        body.extend(reversed(groups))
    return der(6, bytes(body))


RSA_ALGORITHM = der_seq(der_oid(1, 2, 840, 113549, 1, 1, 1), der(5, b''))
CERT_SIGNATURE = der_seq(der_oid(1, 2, 840, 113549, 1, 1, 11), der(5, b''))
SHA256_ALGORITHM = der_seq(der_oid(2, 16, 840, 1, 101, 3, 4, 2, 1), der(5, b''))


class RsaKey(NamedTuple):
    modulus: int
    private: int
    p: int
    q: int

    def public_der(self):
        return der_seq(der_int(self.modulus), der_int(RSA_EXPONENT))

    def private_der(self):
        return der_seq(*(der_int(n) for n in (0, self.modulus, RSA_EXPONENT, self.private, self.p, self.q,
                                             self.private % (self.p - 1), self.private % (self.q - 1),
                                             pow(self.q, -1, self.p))))

    def sign(self, data):
        info = der_seq(SHA256_ALGORITHM, der(4, hashlib.sha256(data).digest()))
        width = (self.modulus.bit_length() + 7) // 8
        block = b'\x00\x01' + b'\xff' * (width - len(info) - 3) + b'\0' + info
        return pow(int.from_bytes(block, 'big'), self.private, self.modulus).to_bytes(width, 'big')


def rsa_key():
    p, q = rsa_prime(), rsa_prime()
    while p == q:
        q = rsa_prime()
    private = pow(RSA_EXPONENT, -1, math.lcm(p - 1, q - 1))
    return RsaKey(p * q, private, p, q)


def certificate_name(common_name):
    return der_seq(der(0x31, der_seq(der_oid(2, 5, 4, 3), der(0x0c, common_name.encode('utf-8')))))


def certificate_time(value):
    if 1950 <= value.year < 2050:
        return der(0x17, value.strftime('%y%m%d%H%M%SZ').encode('ascii'))
    return der(0x18, value.strftime('%Y%m%d%H%M%SZ').encode('ascii'))


def certificate_expiry(now, years):
    try:
        return now.replace(year=now.year + years)
    except ValueError:   # February 29 in a non-leap expiry year
        return now.replace(year=now.year + years, day=28)


def certificate_extension(oid, value, *, critical=False):
    flag = der(1, b'\xff') if critical else b''
    return der_seq(oid, flag, der(4, value))


def certificate(subject, issuer, key, signing_key, start, end, *, ca):
    ski = hashlib.sha1(key.public_der()).digest()
    aki = hashlib.sha1(signing_key.public_der()).digest()
    ext = [
        certificate_extension(der_oid(2, 5, 29, 19), der_seq(der(1, b'\xff') if ca else b''), critical=ca),
        certificate_extension(der_oid(2, 5, 29, 15), der(3, b'\x01\x06' if ca else b'\x05\xa0'), critical=ca),
        certificate_extension(der_oid(2, 5, 29, 14), der(4, ski)),
        certificate_extension(der_oid(2, 5, 29, 35), der_seq(der(0x80, aki))),
    ]
    if not ca:
        hosts = [der(0x82, h.encode('ascii')) for h in HOSTS + ['localhost']]
        hosts.append(der(0x87, bytes([127, 0, 0, 1])))
        hosts.append(der(0x87, bytes(int(part) for part in ADDRESS.split('.'))))
        ext.extend((
            certificate_extension(der_oid(2, 5, 29, 37), der_seq(der_oid(1, 3, 6, 1, 5, 5, 7, 3, 1))),
            certificate_extension(der_oid(2, 5, 29, 17), der_seq(*hosts)),
        ))
    serial = secrets.randbits(159) | (1 << 158)
    public = der_seq(RSA_ALGORITHM, der(3, b'\0' + key.public_der()))
    tbs = der_seq(der(0xa0, der_int(2)), der_int(serial), CERT_SIGNATURE, issuer,
                  der_seq(certificate_time(start), certificate_time(end)), subject,
                  public, der(0xa3, der_seq(*ext)))
    return der_seq(tbs, CERT_SIGNATURE, der(3, b'\0' + signing_key.sign(tbs)))


def pem(label, payload):
    text = base64.b64encode(payload)
    lines = b'\n'.join(text[i:i + 64] for i in range(0, len(text), 64))
    return b'-----BEGIN ' + label + b'-----\n' + lines + b'\n-----END ' + label + b'-----\n'


def gen_certs():
    ca_key, server_key = rsa_key(), rsa_key()
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    start = now - datetime.timedelta(days=1)
    issuer = certificate_name('Scout local online authority')
    ca = certificate(issuer, issuer, ca_key, ca_key, start, certificate_expiry(now, 10), ca=True)
    server = certificate(certificate_name(HOSTS[1]), issuer, server_key, ca_key,
                         start, certificate_expiry(now, 2), ca=False)
    files = {'ca.pem': pem(b'CERTIFICATE', ca), 'ca.key': pem(b'RSA PRIVATE KEY', ca_key.private_der()),
             'server.pem': pem(b'CERTIFICATE', server), 'server.key': pem(b'RSA PRIVATE KEY', server_key.private_der())}
    os.makedirs(WORK, exist_ok=True)
    staged = {}
    try:
        for name, payload in files.items():
            fd, path = tempfile.mkstemp(prefix='.local-tls-', dir=WORK)
            staged[name] = path
            with os.fdopen(fd, 'wb') as file:
                file.write(payload)
        for name, path in staged.items():
            os.replace(path, os.path.join(WORK, name))
    finally:
        for path in staged.values():
            if os.path.exists(path):
                os.unlink(path)
    print('Generated local CA and server certificates in ' + WORK)


# ---------------------------------------------------------------- self-test
async def selftest():
    if not os.path.exists(os.path.join(WORK, 'server.pem')):
        gen_certs()
    lines = []
    log = lambda t: lines.append(t)
    srv = await serve('127.0.0.1', 0, log, {'ping': 0, 'reply': 'empty'})
    port = srv.sockets[0].getsockname()[1]
    cctx = ssl.create_default_context(cafile=os.path.join(WORK, 'ca.pem'))
    r, w = await asyncio.open_connection('127.0.0.1', port, ssl=cctx, server_hostname=HOSTS[1])

    async def recv():
        flags, data = await read_chunk(r)
        length, type_id = struct.unpack_from('<II', data)
        assert flags == 2 and length == len(data)
        return NAMES[type_id], data[8:]

    send_plain = w.write
    w.write = lambda data: send_plain(chunk(data))
    # LZ4: 3 literals, a 12-byte match at distance 3, then 5 closing literals
    packed = bytes([0x38]) + b'abc' + b'\x03\x00' + bytes([0x50]) + b'xyz12'
    assert lz4_block_decode(packed) == b'abc' + b'abcabcabcabc' + b'xyz12'
    assert chunk(b'x' * (CHUNK_MAX + 1))[:6] == b'\xa5\x02' + struct.pack('<I', CHUNK_MAX)
    # the first message split over two chunks
    first = frame('olAuthLoginPS4V2', Writer().string('ScoutLocalAuthCode0001').u32(256).u8(0).u16(2023))
    send_plain(chunk(first[:10]) + chunk(first[10:]))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olAuthLoginResultV3' and rd.u8() == 1
    exp = rd.string(); rd.take(16); rd.blob(); rd.blob(); rd.u32(); rd.string(); rd.u64()
    assert rd.left() == 0 and len(exp) == 23 and exp[19] == '.' and exp.endswith('Z'), exp
    w.write(frame('olAccountLoginRequest', auth_ticket(Writer()).u8(0)))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olAccountLoginResponse' and rd.u8() == 0 and rd.u64() == ACCOUNT_ID
    rd.u64(); assert rd.string() == USER_NAME
    rd.string(); rd.take(16); rd.blob(); rd.blob()
    assert rd.left() == 0
    w.write(frame('olQueryService', session_ticket(Writer())))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olServiceAnswer' and rd.u8() == 1 and rd.take(16)[:6] == bytes(int(p) for p in ADDRESS.split('.')) + bytes([255, 255])
    assert rd.take(2) == struct.pack('>H', PORT) and len(rd.take(16)) == 16 and rd.u64() == 1 and rd.left() == 0
    long_params = json.dumps({'points': 12, 'note': 'x' * 300})
    w.write(frame('olServiceRequest', Writer().u32(7).string('challenge.post_stats').string(long_params).u32(0)))
    name, body = await recv()
    rd = Reader(body)
    assert name == 'olServiceResponse' and rd.u32() == 7 and rd.string() == 'challenge.post_stats'
    assert rd.string() == EMPTY_XML and rd.left() == 0
    w.write(frame('olUniversalProfileRegisterClient', b'\x01\x02\x03'))
    await w.drain()
    await asyncio.sleep(0.2)
    w.close()
    srv.close()
    await asyncio.sleep(0.1)
    text = '\n'.join(lines)
    assert long_params in text and 'olUniversalProfileRegisterClient (no answer known): 01 02 03' in text, text
    assert Reader(Writer().string('a' * 200).b).string() == 'a' * 200
    web = await asyncio.start_server(lambda r, w: handle_web(r, w, log), '127.0.0.1', 0)
    wr, ww = await asyncio.open_connection('127.0.0.1', web.sockets[0].getsockname()[1])
    for path, want in (('/v1/users/me/blocks?offset=0&limit=2000', b'"blocks": []'),
                       ('/__host/s3.amazonaws.com/mlb24-production-2024/maint/message.json', b'"currently_under_maintenance": false'),
                       ('/v1/users/basicPresences?accountIds=81985529216486895', b'"accountId": "81985529216486895"')):
        ww.write(f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n'.encode())
        head = await wr.readuntil(b'\r\n\r\n')
        n = int([l for l in head.split(b'\r\n') if l.lower().startswith(b'content-length')][0].split(b':')[1])
        assert head.startswith(b'HTTP/1.1 200') and want in await wr.readexactly(n), path
    ww.close()
    web.close()
    print('selftest passed: TLS with our authority, sign-in, account login, a service request and an unknown message')
    print('\n'.join(lines))


def log_missing_derived(log):
    limits = {
        'roster-records.json': 'using fallback player metadata, stances and appearances',
        'appearance-fields.json': 'real player appearance fields are unavailable',
        'pitch-table.json': 'using common pitch codes and fallback velocity',
    }
    for name, limitation in limits.items():
        if not os.path.isfile(os.path.join(WORK, name)):
            log(f'install: {name} missing. {limitation.capitalize()}.')


def main():
    global CARD_SOURCE, ROSTER_SOURCE, STATE_FILE
    args = _command_args if __name__ == '__main__' else sys.argv[1:]
    cmd = args[0] if args else 'run'
    options = args[1:]
    roster_option = None
    if LAYOUT.install and '--collection=mine' in options:
        sys.exit('--collection=mine is development-only')
    for option in options:
        if option.startswith('--cards='):
            source = option.split('=', 1)[1]
            if source not in ('disc', 'site'):
                sys.exit('--cards must be disc or site')
            if LAYOUT.install and source == 'site':
                sys.exit('--cards=site is development-only')
            CARD_SOURCE = source
    if LAYOUT.install or cmd == 'build-roster':
        for arg in options:
            if arg.startswith('--rosters='):
                roster_option = arg.split('=', 1)[1]
        if roster_option is not None:
            if roster_option == 'patch' and LAYOUT.update is None:
                sys.exit('install layout: --rosters=patch requires an update; game.json has no update')
            if roster_option not in ROSTER_DIRS:
                sys.exit(f'--rosters must be one of {", ".join(ROSTER_DIRS)}')
            ROSTER_SOURCE = roster_option
    if cmd == 'play':
        sys.exit(load_adjacent('manual_mode').play_cli(LAYOUT, __file__, options, (PORT, WEB_PORT)))
    elif cmd == 'friend-account-id':
        if options:
            sys.exit('usage: friend-account-id [--instance <address>] [--install <folder>]')
        try:
            print(friend_configuration(os.environ).login_account)
        except (OSError, ValueError) as error:
            sys.exit(f'cannot configure the friend account: {error}')
    elif cmd == 'friend-runtime-env':
        if options:
            sys.exit('usage: friend-runtime-env [--instance <address>] [--install <folder>]')
        try:
            values = friend_runtime_env(os.environ)
        except (OSError, ValueError) as error:
            sys.exit(f'cannot configure the friend runtime: {error}')
        for key, value in values.items():
            print(f'{key}={value}')
    elif cmd == 'import-cards':
        if not LAYOUT.install or any(option != '--pictures' for option in options):
            sys.exit('usage: import-cards --install <folder> [--pictures]')
        sys.exit(imported_cards_module().cli_import(
            CATALOGUE_DIR, LAYOUT.base, LAYOUT.update, '--pictures' in options))
    elif cmd == 'build-roster':
        if not LAYOUT.install:
            CARD_SOURCE = 'disc'
        try:
            prepare_disc_roster(print)
        except (OSError, ValueError, KeyError, struct.error) as error:
            sys.exit(f'cannot build disc roster: {error}')
    elif cmd == 'gen-certs':
        gen_certs()
    elif cmd == 'build-content':
        sources = (roster_option,) if roster_option is not None else ROSTER_DIRS
        for source in sources:
            ROSTER_SOURCE = source
            build_content()
    elif cmd == 'selftest':
        if LAYOUT.install:
            log_missing_derived(print)
        asyncio.run(selftest())
    elif cmd == 'run':
        try:
            active_title_content()
        except MissionContentInvalid as error:
            sys.exit(str(error))
        opts = {'ping': 20.0, 'reply': 'empty'}
        option_iter = iter(options)
        for a in option_iter:
            if a.startswith('--ping='):
                opts['ping'] = float(a.split('=')[1])
            elif a.startswith('--reply='):
                opts['reply'] = a.split('=')[1]
            elif a.startswith('--rosters='):
                globals()['ROSTER_SOURCE'] = a.split('=')[1]
                if ROSTER_SOURCE not in ROSTER_DIRS:
                    sys.exit(f'--rosters must be one of {", ".join(ROSTER_DIRS)}')
            elif a.startswith('--collection='):
                globals()['COLLECTION'] = a.split('=')[1]
                if COLLECTION not in ('all', 'mine'):
                    sys.exit('--collection must be all or mine')
            elif a.startswith('--log='):
                opts['log'] = a.split('=', 1)[1].strip('"')
            elif a.startswith('--stop-file='):
                opts['stop_file'] = a.split('=', 1)[1].strip('"')
                if not opts['stop_file']:
                    sys.exit('--stop-file requires a path')
            elif LAYOUT.install and a == '--log':
                opts['log'] = next(option_iter, '')
                if not opts['log'] or opts['log'].startswith('--'):
                    sys.exit('install layout: --log requires a path')
        if 'log' not in opts:
            os.makedirs(LOGDIR, exist_ok=True)
            pattern = 'server-%Y%m%d-%H%M%S.log' if LAYOUT.install else 'olserver-%Y%m%d-%H%M%S.log'
            # An install names its logs in UTC, like the launcher's own logs beside them.
            opts['log'] = os.path.join(LOGDIR, time.strftime(pattern, time.gmtime() if LAYOUT.install else time.localtime()))
        elif LAYOUT.install and not os.path.isabs(opts['log']):
            opts['log'] = os.path.join(LOGDIR, opts['log'])
            os.makedirs(os.path.dirname(os.path.abspath(opts['log'])), exist_ok=True)
        log = Log(opts['log'])
        progress_file.log_to(log)
        rules = load_roster_overlay(os.environ.get('BB_MODS_MANIFEST'), LAYOUT.base, log)
        content_hashes = build_content(log, rules=rules)
        try:
            opts['pvp'] = pvp_configuration(os.environ, rules=rules, content_hashes=content_hashes, log=log)
        except (OSError, ValueError) as error:
            sys.exit(f'cannot enable Online Rated: {error}')
        if not os.path.exists(os.path.join(WORK, 'server.pem')):
            gen_certs()
        if LAYOUT.install or CARD_SOURCE == 'disc':
            if not LAYOUT.install:
                STATE_FILE = derived_roster_path('state.json')
            try:
                progress_file.hold(STATE_FILE)
                prepare_disc_roster(log)
                state = load_state()
                if CARD_SOURCE == 'disc' and 'disc_starter' not in state:
                    state['disc_starter'], squad = choose_disc_starter(all_cards())
                    if not state.get('squad'):
                        state['squad'] = squad
                    grant_starting_stubs(state)
                    save_state(state)
                elif not os.path.exists(STATE_FILE):
                    save_state(state)
            except StateUnreadable as error:
                refuse_start(log, error)
            except (OSError, ValueError, KeyError, struct.error) as error:
                sys.exit(f'cannot prepare disc roster: {error}')
        try:
            progress_file.hold(STATE_FILE)
            load_state()                # before any listener: an unreadable progress file stops the start
        except StateUnreadable as error:
            refuse_start(log, error)
        try:
            log(f'cards: collection "{COLLECTION}", {len(cards())} cards with a roster player')
            if unlock_all_cards_enabled():
                log(f'cards: unlock mode active, {len(playable_cards())} playable editions')
        except StateUnreadable as error:
            refuse_start(log, error)
        except Exception as e:  # the snapshot or the roster may be absent; the server still runs
            log(f'cards: none ({type(e).__name__}: {e})')

        stop_file = opts.get('stop_file')
        if stop_file and os.path.exists(stop_file):
            os.remove(stop_file)       # a stop file left from an earlier run does not stop this one

        async def go():
            stop = asyncio.Event()
            install_stop_signals(stop, log)
            watcher = asyncio.create_task(watch_stop_file(stop_file, stop, log)) if stop_file else None
            retry = asyncio.create_task(retry_unsaved())
            try:
                await serve_until_stopped(log, opts, stop)
            finally:
                retry.cancel()
                if watcher is not None:
                    watcher.cancel()
        try:
            asyncio.run(go())
        except KeyboardInterrupt:
            pass
        finally:
            progress_file.flush_all(wait=UNSAVED_LAST_WAIT, last=True)
            progress_file.let_go()
    else:
        sys.exit(__doc__ or 'usage: setup | play | gen-certs | selftest | run')


if __name__ == '__main__':
    main()
