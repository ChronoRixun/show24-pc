"""Online Rated and DD Casual wire codecs and local pairing adapter for CUSA43942."""

import asyncio
import base64
import contextvars
import copy
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import struct
import tempfile
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID
from threading import BoundedSemaphore, Lock
from urllib.parse import parse_qs

RECORD_SIZE = 170
H2H_FIXED = 60
TEAM_AT, TEAM2_AT, PITCHER_AT, RATING_AT = 16, 52, 56, 3
MODE_FLAGS_AT, COOP_CONTEXT_AT = 11, 36
TITLE, VERSION, MODE = 'CUSA43942', '01.00', 'online_rated'
DD_CASUAL = 'dd_casual'
DD_FRIEND, DD_FRIEND_LOBBY = 'dd_friend', 'dd_friend_lobby'
# DD Events (Arena sub mode 9, SetupArenaEvent 0xa9cb21) and Battle Royale (sub mode 7, SetupArenaGauntlet
# 0xa9c691): work/pvp-events/design-events.md, design-battle-royale.md.
DD_EVENTS, DD_BR = 'events', 'battle_royale'
DD_EVENT_SUBMODE, DD_BR_SUBMODE = 9, 7
# Modes that pay Season XP and PXP like a game against the CPU, from the local score (owner's decision;
# Events pays the same way and adds its own run record and rewards; Battle Royale pays Season XP and its
# run rewards, with card PXP limited to drafted editions the player owns).
PAID_MODES = (DD_FRIEND, DD_CASUAL, DD_EVENTS, DD_BR)
# DD Ranked Seasons (Arena sub mode 0, NORMAL_RANKED). Show 23's rule: rating, ladder rewards, Season
# XP and PXP only from a settlement the pairing service confirms; never from the local score alone.
DD_RANKED = 'ranked_seasons'
SETTLED_PAID_MODES = (DD_RANKED,)
STATS_MODES = (*PAID_MODES, *SETTLED_PAID_MODES)
DD_SUBMODE = 1
DD_SUBMODES = {DD_CASUAL: DD_SUBMODE, DD_FRIEND: 2, DD_RANKED: 0, DD_EVENTS: DD_EVENT_SUBMODE,
               DD_BR: DD_BR_SUBMODE}
DD_STADIUM_IDS = (*range(30), 77)
# The 01.00 and 01.21 stadium records at VA 0x2c0a0e0 name id 99 MILB_SWP (Shield Woods Park).
SHIELD_WOODS_PARK = 99
DD_EVENT_STADIUM_IDS = (*DD_STADIUM_IDS, SHIELD_WOODS_PARK)
# The DD squad exchange (exchange_dd_squads) waits DD_EXCHANGE_WAIT for both squads and both ready
# marks. The upload is sent once; only an unanswered one (a timeout or a dropped connection), a rate
# limit (429) or a service error (5xx) is sent again, after DD_EXCHANGE_RETRY doubling to
# DD_EXCHANGE_RETRY_MAX: on a phone hotspot about one pairing call in three went unanswered. While it
# waits for the peer's squad or ready mark the exchange polls every DD_EXCHANGE_POLL, and every
# DD_EXCHANGE_POLL_MISSED after a poll that got no usable answer (each call is a new TCP and TLS
# connection, and a carrier path dropped new connections when they came every half second). 45 s
# fits three calls at their full timeout (PAIRING_CONNECT_TIMEOUT + PAIRING_READ_TIMEOUT); the 01.00
# server code is part of the pairing identity, so both copies of a match run these same values. The
# squad calls do not refresh the pairing game's idle timer (60 s on the service), so the exchange
# heartbeats the game every DD_EXCHANGE_HEARTBEAT.
DD_EXCHANGE_WAIT = 45.0
DD_EXCHANGE_POLL, DD_EXCHANGE_POLL_MISSED = 2.0, 4.0
DD_EXCHANGE_RETRY, DD_EXCHANGE_RETRY_MAX = 1.0, 4.0
DD_EXCHANGE_HEARTBEAT = 15.0
# The heartbeat that confirms the DD peer once the runtime took the fixture asks again for this long.
DD_CONFIRM_WAIT = 20.0
MODE_LABEL = {MODE: 'Online Rated', DD_CASUAL: 'DD Casual', DD_FRIEND: 'DD Friend', DD_RANKED: 'DD Ranked',
              DD_EVENTS: 'DD Events', DD_BR: 'DD Battle Royale'}
EVENT_MENU_WINDOW = 900     # an Events search must follow the Events screen (arena_events.*) within this
BR_MENU_WINDOW = 900        # a Battle Royale search must follow the Battle Royale screen within this
RECORD_VERSIONS = {'0100': 11, '0121': 11}
DESCRIPTOR_DEFAULTS = {build: (0xff, *([0xffffffff] * 4)) for build in RECORD_VERSIONS}
SHARED_ACCOUNT_ID = 0x0123456789abcdef
LOCAL_ACCOUNT_ID = SHARED_ACCOUNT_ID
H2H_PORT = 3450
VIRTUAL_PEER = '127.77.77.77'
# A searching host heartbeats its waiting pairing game every SEARCH_HEARTBEAT (the service drops a game
# after 60 s without one) and reads the open games of its queue every SEARCH_LIST, checked after each
# heartbeat, so in practice with every heartbeat (with the search backoff, SEARCH_BACKOFF_MAX, while
# the service does not answer). Each call is a new TCP and TLS connection; it was 1 s and 3 s.
# The cost is join latency: a player who joins a waiting host is seen by the host's next heartbeat,
# up to SEARCH_HEARTBEAT later (the joiner meanwhile waits in its squad exchange or for the relay),
# and two hosts that created games at the same moment see the older one up to SEARCH_LIST later.
SEARCH_HEARTBEAT, SEARCH_LIST = 5.0, 5.0
# Once a match is found each copy publishes its fixture and waits for its engine (the relay tunnel) to
# take it. The joiner's fixture is only taken after the host has heard of the join, published its own
# fixture and registered with the relay, which needs the host's next heartbeat (up to SEARCH_HEARTBEAT
# later) plus the relay setup on a phone link: FIXTURE_WAIT_JOIN. A host only waits on the fixture it
# already published, so FIXTURE_WAIT_HOST is shorter. The DD modes wait in their squad exchange first
# (DD_EXCHANGE_WAIT), so they may use these same waits; the fixture's own lifetime is unchanged.
FIXTURE_WAIT_JOIN = SEARCH_HEARTBEAT + 5.0
FIXTURE_WAIT_HOST = 8.0
FIXTURE_LIFETIME = 300
SEARCH_LIFETIME = 600
# Beta 1 abandoned-match rule (work/pvp-friend/beta1-open-items.md): an open match that receives no
# ScoreInfo of any kind (in-progress records included) for PVP_ABANDON_SECONDS, counted from the session's
# start, is abandoned: nothing is recorded or paid for it, a final that still comes later included, and
# GET /__pvp/match tells the launcher (launcher-spec.md "Abandoned match status"). Relay traffic is no sign
# of progress: in the rehearsal stall no ScoreInfo came for 17 minutes while relay heartbeats went on. The
# control connection checks every PVP_ABANDON_CHECK_SECONDS (olserver's pinger). Tests lower both here;
# there is no player setting.
PVP_ABANDON_SECONDS = 600
PVP_ABANDON_CHECK_SECONDS = 10.0
PVP_ABANDONED_MESSAGE = 'Your online game stopped responding. Press Stop to leave; nothing is recorded.'
BASE_EXECUTABLE = (45843193, '7f3bc0f8368e86a6bc2625639df60119f7e5442bd3859630693a362f3ea067d4')
CONTROL_STOCK = 'stock'
HOST_SLOT, JOIN_SLOT = 0, 1
ANNOUNCE_PLATFORM = 'PS4'


def u8(v):
    return struct.pack('<B', v & 0xff)


def u16(v):
    return struct.pack('<H', v & 0xffff)


def u32(v):
    return struct.pack('<I', v & 0xffffffff)


def u64(v):
    return struct.pack('<Q', v & 0xffffffffffffffff)


def string(text):
    """u32 length and, if not empty, the length again as a base-128 varint, then the bytes."""
    data = text.encode('utf-8') if isinstance(text, str) else bytes(text)
    out = bytearray(u32(len(data)))
    if data:
        n = len(data)
        while n > 0x7f:
            out.append((n & 0x7f) | 0x80)
            n >>= 7
        out.append(n)
        out += data
    return bytes(out)


def blob(data):
    return u32(len(data)) + bytes(data)


class _Reader:
    def __init__(self, data):
        self.d, self.p = data, 0

    def take(self, n):
        if len(self.d) - self.p < n:
            raise ValueError(f'short read at {self.p}: want {n}, have {len(self.d) - self.p}')
        out = self.d[self.p:self.p + n]
        self.p += n
        return out

    def u32(self):
        return struct.unpack('<I', self.take(4))[0]

    def u64(self):
        return struct.unpack('<Q', self.take(8))[0]

    def string(self):
        n = self.u32()
        if n == 0:
            return ''
        m, shift = 0, 0
        while True:
            c = self.take(1)[0]
            m |= (c & 0x7f) << shift
            shift += 7
            if not c & 0x80:
                break
            if shift >= 35:
                raise ValueError('unterminated string length')
        if m != n:
            raise ValueError('mismatched string lengths')
        return self.take(m).decode('utf-8', 'replace')

    def blob(self):
        return self.take(self.u32())

    def raw_string(self):
        """The encoded bytes of one string, unchanged."""
        start = self.p
        self.string()
        return self.d[start:self.p]


def record_ok(record):
    """The packed settings record as 0xad2890 writes it: count bytes 20, 20, 5, 7, a u32, 5, 7, a u32."""
    if len(record) != RECORD_SIZE:
        return False
    return (record[0] == 20 and record[41] == 20 and record[62] == 5 and record[83] == 7
            and record[116] == 5 and record[137] == 7)


def read_ticket(reader):
    ticket = {'ids': (reader.u64(), reader.u64()), 'name': reader.string(), 'expiry': reader.string()}
    reader.take(16)
    reader.blob()
    reader.blob()
    return ticket


def parse_h2h(body, *, casual_menu=False, invite=False, ranked_menu=False, event_menu=False, br_menu=False):
    """Read the common prefix at 0x1630710 before the H2H lanes at 0x1630ec0. An invite
    (writer 0x16316d0) is the same body followed by two ids and the challenge UUID as text."""
    if len(body) > 16384:
        raise ValueError('H2H search exceeds the size limit')
    reader = _Reader(body)
    ticket = read_ticket(reader)
    reader.take(2)
    for _ in range(reader.u32()):
        reader.string()
    reader.take(4 * reader.u32())

    fixed = reader.take(H2H_FIXED)
    record = reader.take(RECORD_SIZE)
    tail = reader.take(49)  # mode byte, then two sets of six u32 coefficients
    ids = key = None
    if invite:
        ids = (reader.u64(), reader.u64())
        key = uuid_key(reader.string())
    if reader.p != len(body) or not record_ok(record):
        raise ValueError('invalid H2H settings or trailer')
    team, = struct.unpack_from('<I', fixed, TEAM2_AT)
    team2, = struct.unpack_from('<I', fixed, TEAM_AT)
    pitcher, = struct.unpack_from('<I', fixed, PITCHER_AT)
    rating, = struct.unpack_from('<I', fixed, RATING_AT)
    rated = (fixed[MODE_FLAGS_AT:TEAM_AT] == bytes(5) and rating and tail[0] == 0
             and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT]) and team == team2 and 0 <= team < 30)
    # The Arena selector and park lane follow the Show 23 Casual capture.
    casual = (casual_menu and fixed[MODE_FLAGS_AT:TEAM_AT] == b'\x06\x01\0\0\0'
              and not rating and tail[0] == 3 and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT]))
    # A friend game is an Arena search (selector byte 6) sent as an invite; SetupArenaFriend
    # 0xa9c25d stores sub mode 2. The exact lanes are logged until a capture pins them.
    friend = invite and fixed[MODE_FLAGS_AT] == 6 and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT])
    # Ranked Seasons: sub mode 0 (SetupArena's default, NORMAL_RANKED), the same Arena trailer
    # marker, and only after a fresh Ranked squad check (inferred from Show 23 and the sub mode
    # table; the bytes are logged until a capture pins them).
    ranked = (ranked_menu and fixed[MODE_FLAGS_AT:TEAM_AT] == b'\x06\0\0\0\0'
              and not rating and tail[0] == 3 and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT]))
    # Events: Arena sub mode 9 (SetupArenaEvent 0xa9cb21) after the Events screen. DiscoverMatch 0xaa603b
    # fills the rating lane from two per-mode counters for sub modes 7 and 9, so the rating is not checked.
    # Selector bytes inferred from the Casual (06 01) and friend (06 02) captures; a live search confirms.
    event = (event_menu and not invite and fixed[MODE_FLAGS_AT:TEAM_AT] == b'\x06\x09\0\0\0'
             and tail[0] == 3 and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT]))
    # Battle Royale: Arena sub mode 7 (SetupArenaGauntlet 0xa9c691) after the Battle Royale screen; the
    # selector 06 07 is inferred the same way (Show 23 matched it live) and logged with each search.
    br = (br_menu and not invite and fixed[MODE_FLAGS_AT:TEAM_AT] == b'\x06\x07\0\0\0'
          and tail[0] == 3 and not any(fixed[COOP_CONTEXT_AT:TEAM2_AT]))
    mode = (DD_FRIEND if friend else 'unknown' if invite else MODE if rated else DD_CASUAL if casual
            else DD_RANKED if ranked else DD_EVENTS if event else DD_BR if br else 'unknown')
    return dict(ticket=ticket, fixed=fixed, team=team, team2=team2, pitcher=pitcher,
                rating=rating, record=record, tail=tail, ids=ids, key=key, mode=mode)


def uuid_key(text):
    """The 32 hex digits of a UUID written as text, lower case."""
    digits = re.sub('[^0-9a-fA-F]', '', text if isinstance(text, str) else '').lower()
    if len(digits) != 32 or len(text) > 48:
        raise ValueError('invite carries no challenge UUID')
    return digits


class ArenaMenuContext:
    """Per-connection evidence for a solo Casual search."""

    WINDOW = 120
    SEQUENCE = ('arena_team.view', 'arena_buy_stadiums.unlocked_stadiums2',
                'player.set_player_settings', 'olUniversalProfileChallengeOptionEvent',
                'playnow_settings.view', 'player.get_block_list')

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.reset()

    def reset(self):
        self.step = 0
        self.until = self.blocked_until = 0
        self.hub_return = False
        self.season_view_until = self.ranked_until = 0
        self.event_until = 0
        self.br_until = 0

    def observe_ranked(self, name, args, now):
        """Ranked Seasons admission, as on Show 23: the solo season view
        (`arena_season.view {is_coop:0}`) followed by the squad check arms one Ranked search for
        WINDOW seconds. Conquest, Events, Battle Royale and co-op requests disarm it."""
        if name == 'arena_season.view':
            flag = args.get('is_coop')
            solo = type(flag) in (int, str) and flag in (0, '0')
            self.season_view_until = now + self.WINDOW if solo else 0
            if not solo:
                self.ranked_until = 0
        elif name == 'arena_squad.content_season_check':
            if now < self.season_view_until:
                self.ranked_until = now + self.WINDOW
        elif (name.startswith(('arena_quests.', 'arena_events.', 'arena_gauntlet.', 'arena_coop.',
                               'olMatchSessionCoOp'))
              or name in ('olChallengeRequestMatchCoop', 'arena_squad.delete_event', 'arena_squad.pick_card')):
            self.season_view_until = self.ranked_until = 0

    def ranked_view_pending(self):
        """True while a solo season view is fresh: the squad check that follows is Ranked's."""
        return self.clock() < self.season_view_until

    def take_ranked(self):
        ready = self.clock() < self.ranked_until
        self.ranked_until = 0
        return ready

    def event_ready(self):
        """The Events screen asked for its dashboard or registration recently (an Events search)."""
        return self.clock() < self.event_until

    def br_ready(self):
        """The Battle Royale screen (dd_GauntletDraft) asked for its entry, draft, rewards or drafted
        squad recently (a Battle Royale search)."""
        return self.clock() < self.br_until

    def observe(self, name, args):
        args = args if isinstance(args, dict) else {}
        now = self.clock()
        self.observe_ranked(name, args, now)
        if name in ('arena_events.view', 'arena_events.register'):
            self.event_until = now + EVENT_MENU_WINDOW
        elif name.startswith(('arena_gauntlet.', 'arena_season.', 'arena_coop.')) or name == 'olChallengeRequestMatchCoop':
            self.event_until = 0
        if (name.startswith('arena_gauntlet.')
                or name in ('arena_squad.view_picks', 'arena_squad.pick_card', 'arena_squad.view_rewards')
                or name == 'arena_squad.view_lineup' and str(args.get('squad_type')) == '1'):
            self.br_until = now + BR_MENU_WINDOW
        elif (name.startswith(('arena_events.', 'arena_season.', 'arena_coop.'))
              or name in ('olChallengeRequestMatchCoop', 'arena_squad.delete_gauntlet')):
            self.br_until = 0
        if (name.startswith(('arena_events.', 'arena_gauntlet.', 'arena_season.', 'arena_coop.',
                             'olMatchSessionCoOp'))
                or name in ('arena_squad.delete_event', 'arena_squad.content_season_check',
                            'arena_squad.view_picks', 'arena_squad.pick_card', 'arena_squad.view_rewards',
                            'arena_squad.delete_gauntlet', 'olChallengeRequestMatchCoop')
                or (name == 'textures.screen' and args.get('screen') == 'CoOpLobby')):
            self.step = 0
            self.blocked_until = now + self.WINDOW
            self.hub_return = False
        if name == 'textures.screen' and args.get('screen') == 'dd_NavDiamondDynasty':
            self.hub_return = True
        elif name == 'arena_home.panels' and self.hub_return:
            self.hub_return = False
            self.blocked_until = 0
        if name not in self.SEQUENCE:
            return
        if name == self.SEQUENCE[0]:
            if (type(args.get('squad_type')) is int and args['squad_type'] == 0
                    and args.get('player_id') == LOCAL_ACCOUNT_ID and args.get('is_cpu_game') is not True):
                self.step = 1
                self.until = now + self.WINDOW
            else:
                self.step = 0
        elif (0 < self.step < len(self.SEQUENCE) and name == self.SEQUENCE[self.step]
              and now < self.until and (name != 'playnow_settings.view' or args.get('type') == 'GLOBAL')):
            self.step += 1
        # A friend-list refresh also reads the block list. Only the expected read advances the sequence.
        elif name != 'player.get_block_list':
            self.step = 0

    def take(self):
        now = self.clock()
        ready = self.step == len(self.SEQUENCE) and self.blocked_until <= now < self.until
        self.step = 0
        return ready

    def cancel(self):
        self.step = 0
        self.hub_return = False
        self.ranked_until = 0


def endpoint(address, port):
    """18 bytes: IPv4 in socket order, ff ff, ten zero bytes (two u64 words), port in network order."""
    octets = bytes(int(part) for part in address.split('.'))
    if len(octets) != 4:
        raise ValueError(f'not an IPv4 address: {address}')
    return octets + b'\xff\xff' + bytes(10) + struct.pack('>H', port)


def descriptor(end_point, session_id, ticket, value64=0, *, build='0100', lanes=None,
               second_id=bytes(16), pairs=(), third_id=bytes(16), raw=bytes(64)):
    """Packed wire descriptor (0x162fea0 / 0x165f560). ID2 starts at byte 59."""
    defaults = DESCRIPTOR_DEFAULTS[build]
    if lanes is None:
        lanes = defaults
    assert len(end_point) == 18 and len(session_id) == len(second_id) == len(third_id) == 16
    assert len(raw) == 64
    out = bytearray(end_point + session_id + u64(value64) + struct.pack('<B4I', *lanes)
                    + second_id + u32(len(pairs)))
    for key, value in pairs:
        out += string(key) + string(value)
    return bytes(out + third_id + ticket + raw)


def opponent_row(player_id, first, second, name, record):
    if not record_ok(record):
        raise ValueError('opponent row needs a 170-byte settings record')
    return u64(player_id) + u32(first) + u32(second) + string(name) + bytes(record)


def match_result(success, match_id, values, result_id, rows, session):
    """olChallengeMatchResult body (reader 0x1634200)."""
    assert len(values) == 5 and len(result_id) == 16
    out = bytearray(u8(1 if success else 0) + u64(match_id))
    for v in values:
        out += u32(v)
    out += result_id + u32(len(rows))
    for row in rows:
        out += row
    return bytes(out + session)


def no_match(address, port, ticket, build='0100'):
    """The failed olChallengeMatchResult that ends a search, for a server without online play."""
    empty = bytes(16)
    return match_result(False, 0, (0,) * 5, empty, (), descriptor(endpoint(address, port), empty, ticket, build=build))


def pseudonym(game_id, role):
    """A stable opponent id for the row, derived from the pairing game: never the shared local id."""
    value = int.from_bytes(hashlib.sha256(f'{game_id}:{role}'.encode()).digest()[:8], 'little')
    value &= 0x7fffffffffffffff
    return value ^ 1 if value in (0, LOCAL_ACCOUNT_ID) else value


def player_word(game_id, role):
    """The announced player id: the low 32 bits of the role's pseudonym (Start compares the
    participants with the MatchResult u64's low word), never 0."""
    return (pseudonym(game_id, role) & 0xffffffff) or 1


def game_session(end_point, value32=0, blobs=(b'', b'', b'', b'')):
    """olGameSession body (reader 0x162cdd0)."""
    assert len(end_point) == 18 and len(blobs) == 4
    return bytes(end_point + u32(value32) + b''.join(blob(b) for b in blobs))


def player_announce(session_id, slot, player, first='', second='', third='', operation=0):
    """olGameSessionPlayerAnnounce body (reader 0x162d6f0, writer 0x162d5f0)."""
    assert len(session_id) == 16
    return bytes(session_id + u32(slot) + u64(player) + string(first) + string(second)
                 + string(third) + u8(operation))


def parse_game_request(body, *, build='0100'):
    """Read the full returned descriptor before admitting a control stream."""
    if build not in DESCRIPTOR_DEFAULTS or len(body) > 16384:
        raise ValueError('unsupported game descriptor')
    reader = _Reader(body)
    end_point = reader.take(18)
    word0, word1, port = struct.unpack('<QQH', end_point)
    if word0 >> 32 != 0xffff or word1 != 0:
        raise ValueError('descriptor endpoint is not IPv4')
    address = socket.inet_ntoa(end_point[:4])
    session_id = reader.take(16)
    reader.take(8 + 17 + 16)
    for _ in range(reader.u32()):
        reader.string()
        reader.string()
    reader.take(16)
    read_ticket(reader)
    reader.take(64)
    if reader.p != len(body):
        raise ValueError('unexpected bytes after descriptor')
    return {'endpoint': (address, socket.ntohs(port)), 'session_id': session_id}


def decode_score_info(body, session_id, decode, *, build='0100', include_stats=False):
    """ScoreInfo has a session ID and the v11 record, with no upload version byte."""
    if len(session_id) != 16 or not 16 < len(body) <= 1024 * 1024 or body[:16] != session_id:
        raise ValueError('invalid or foreign ScoreInfo')
    payload, version = body[16:], RECORD_VERSIONS[build]
    record = decode(payload, record_version=version, require_complete=True)
    ended_by = record['outcome']
    # The other player can leave while the last play of a decided game is still shown. That game was
    # played to its end, so it is recorded and paid like any finished game.
    decided = END_REASONS.get(ended_by) in PEER_DEPARTURE_REASONS and completed_score(record)
    if include_stats and (decided or ended_by == 'FINISHED'):
        # Keep the structurally valid result when card attribution fails, as for CPU uploads.
        record = decode(payload, record_version=version, include_stats=True)
    if decided:
        record.update(outcome='FINISHED', ended_by=ended_by)
    return record


END_REASONS = {
    'FINISHED': 'finished', 'QUIT_ON': 'quit_on', 'QUIT': 'quit', 'DISCONNECTED_ON': 'disconnected_on',
    'DIVERGENCE': 'divergence', 'FORFEIT_ON': 'forfeit_on', 'FORFEIT': 'forfeit',
    'FRIENDLY_QUIT': 'friendly_quit', 'FRIENDLY_QUIT_ON': 'friendly_quit_on', 'CONCEDE': 'concede',
    'CONCEDE_ON': 'concede_on', 'SURRENDERED': 'surrendered',
}
# After its own final a copy polls the settlement until it is final or SETTLE_WAIT has passed,
# backing off from SETTLE_POLL to SETTLE_POLL_MAX seconds. The other copy may report minutes later
# (lan02r1: A's report came 62.6 s after B closed, past the old 60 s window, and B kept nothing).
SETTLE_WAIT = 600.0
SETTLE_POLL = 2.0
SETTLE_POLL_MAX = 15.0
SETTLE_BACKOFF = 1.5
SETTLE_STOP_POLLS = 3     # polls SETTLE_POLL apart after an orderly stop began
# A stop waits this long for settlements. Calls started once the stop began take at most
# PAIRING_SHUTDOWN_TIMEOUT (4 s); one call started before it may still run its normal budget
# (PAIRING_CONNECT_TIMEOUT + PAIRING_READ_TIMEOUT, 15 s). The worst case, that call as the first report,
# two more reports, the pauses between them and the last polls, takes 15 + 2 + 4 + 2 + 4 + 3 * 4 + 2 * 2
# = 43 s. The launcher waits olserver.LAUNCHER_STOP_WAIT (75 s) in all.
SETTLE_STOP_WAIT = 45.0
POSTGAME_LINGER = 45.0
PEER_DEPARTURE_REASONS = ('quit_on', 'forfeit_on', 'concede_on', 'disconnected_on')


def side_of(role):
    """The pairing host plays home (side 0), the joiner away (in-game-s3.md)."""
    return 'home' if role == 'host' else 'away'


def completed_score(record):
    """Require exact outs from both sides before trusting a departure as a played result."""
    scheduled = record.get('scheduled')
    outs = record.get('pitching_outs', {})
    top, bottom = outs.get('home'), outs.get('away')
    if (type(scheduled) is not int or not 1 <= scheduled <= 99
            or type(top) is not int or type(bottom) is not int):
        return False
    if top < scheduled * 3 or top % 3 or not top - 3 <= bottom <= top:
        return False
    # A home lead when the final top half is complete is decisive, including a
    # skipped bottom half or a walk-off. With an away lead and equal outs, the
    # score may instead have changed before the first out in the next top half.
    home, away = (record['totals'][s]['runs'] for s in ('home', 'away'))
    return home > away or (away > home and bottom == top
                           and record.get('full_line_score_innings') == top // 3)


def result_report(record, side):
    """The pairing service's result body for a decoded final record, or None when the record does
    not say how the match ended (an earlier record of a copy that vanished)."""
    if not record:
        return None
    reason = END_REASONS.get(record.get('outcome', ''))
    if reason is None:
        return None
    if reason in PEER_DEPARTURE_REASONS and completed_score(record):
        reason = 'finished'
    totals = record.get('totals', {})
    runs = {s: max(0, min(999, int(totals.get(s, {}).get('runs', 0)))) for s in ('home', 'away')}
    # Peers compare innings to corroborate a result. Keep the shared fixture length on the wire.
    return {'home_score': runs['home'], 'away_score': runs['away'],
            'innings': max(0, min(99, int(record.get('scheduled', 0)))), 'reason': reason, 'side': side}


def single_result_ready(settlement):
    """Whether a single report can affect local progression."""
    if settlement.get('decided_by') in PEER_DEPARTURE_REASONS:
        return settlement.get('final') is True and settlement.get('peer_inactive') is True
    return settlement.get('final') is True


def own_outcome(settlement, side):
    """win / loss / tie / no_contest for this side from a settled status, else the status."""
    status = settlement.get('status')
    if status in ('agreed', 'single'):
        winner = settlement.get('winner')
        if winner == 'tie':
            return 'tie'
        if winner == 'none':
            return 'no_contest'
        if winner in ('home', 'away'):
            return 'win' if winner == side else 'loss'
    return 'disputed' if status == 'disputed' else 'unconfirmed'


SETTLEMENT_STATUSES = ('pending', 'single', 'agreed', 'disputed')
SETTLEMENT_WINNERS = ('home', 'away', 'tie', 'none')
SETTLEMENT_DECIDERS = ('score', *END_REASONS.values())
LEAVER_REASONS = ('quit', 'forfeit', 'concede', 'surrendered')
NO_CONTEST_REASONS = ('friendly_quit', 'friendly_quit_on', 'divergence')


def clean_settlement(raw):
    """The settlement fields this server reads, each checked; nothing else is kept or saved."""
    status = raw.get('status') if isinstance(raw, dict) else None
    if not isinstance(status, str) or status not in SETTLEMENT_STATUSES:
        return {}
    winner, decided_by = raw.get('winner'), raw.get('decided_by')
    out = {'status': status, 'final': raw.get('final') is True,
           'winner': winner if isinstance(winner, str) and winner in SETTLEMENT_WINNERS else None,
           'decided_by': decided_by if isinstance(decided_by, str) and decided_by in SETTLEMENT_DECIDERS else None}
    if raw.get('peer_inactive') is True:
        out['peer_inactive'] = True
    return out


def report_winner(report):
    """The winner this server's own report implies, by the pairing service's rules: a side,
    ``tie``, ``none`` (no contest) or None when the report names no ending."""
    if not report:
        return None
    reason, side = report.get('reason'), report.get('side')
    other = 'away' if side == 'home' else 'home'
    if reason == 'finished':
        home, away = report['home_score'], report['away_score']
        return 'tie' if home == away else 'home' if home > away else 'away'
    if reason in LEAVER_REASONS:
        return other
    if reason in PEER_DEPARTURE_REASONS:
        return side
    if reason in NO_CONTEST_REASONS:
        return 'none'
    return None


def winner_outcome(winner, side):
    return {'tie': 'tie', 'none': 'no_contest'}.get(winner) or ('win' if winner == side else 'loss')


def corroborate(settlement, record, side):
    """(outcome to record, local outcome) for this side.

    The local ScoreInfo record is the evidence; the service's settlement only confirms it.
    * No local record that names an ending: (None, None). Nothing is recorded or paid, whatever
      the service says (a peer's lone report, such as its own quit, is never enough).
    * A final ``agreed`` or ``single`` settlement whose winner is the local winner: that outcome.
    * A final settlement that is disputed or names another winner: ``disputed``.
    * No final settlement yet: ``unconfirmed``.
    The local outcome is always the one the local record implies; progression that follows a
    locally finished game (DD Friend PXP) uses it and never the service's winner."""
    if side not in ('home', 'away'):
        return None, None
    local = report_winner(result_report(record, side))
    if local is None:
        return None, None
    mine = winner_outcome(local, side)
    settlement = clean_settlement(settlement)
    if not settlement.get('final'):
        return 'unconfirmed', mine
    if settlement['status'] in ('agreed', 'single') and settlement['winner'] == local:
        return mine, mine
    return 'disputed', mine


def search_settings(req):
    """Send stock settings in chunks that fit the existing pairing API."""
    record = req['record'].hex()
    settings = {'v': 1, 'mode': 'h2h', 'team': req['team'], 'pitcher': req['pitcher'],
                'record': [record[i:i + 128] for i in range(0, len(record), 128)]}
    if req['mode'] == DD_CASUAL:
        settings.update(mode=DD_CASUAL, stadium_id=req['team2'])
    elif req['mode'] == DD_FRIEND:
        settings.update(mode=DD_FRIEND, stadium_id=friend_park(req))
    elif req['mode'] == DD_RANKED:
        # The park lane is read as in Casual; a value outside the stock parks falls back
        # (inferred: no Ranked search has been captured).
        settings.update(mode=DD_RANKED, stadium_id=friend_park(req))
    elif req['mode'] == DD_EVENTS:
        # The event names its park when it has one; otherwise the host's park lane, as in a friend game.
        event = req.get('event') or {}
        park = event.get('stadium_id')
        settings.update(mode=DD_EVENTS, stadium_id=park if park in DD_EVENT_STADIUM_IDS else friend_park(req),
                        event=event.get('id', ''))
        # The run's record, for the other players' Events leaderboard (a v9 server ignores the keys).
        record = req.get('event_record') or {}
        for key in ('wins', 'losses'):
            value = record.get(key)
            if type(value) is int and 0 <= value <= EVENT_RECORD_MAX:
                settings[key] = value
    elif req['mode'] == DD_BR:
        # The rules name the park when they have one; otherwise the host's park lane, as in a friend game.
        rules = req.get('br') or {}
        park = rules.get('stadium_id')
        settings.update(mode=DD_BR, stadium_id=park if park in DD_STADIUM_IDS else friend_park(req),
                        br=rules.get('id', ''))
    return settings


def events_waiting_rows(games, event_id, own_game=None):
    """The players waiting in an Events queue, from a /v1/games answer, oldest first (the order a
    quick search joins them): [{game_id, name, wins, losses, age}]. Rows of another event, malformed rows
    and this copy's own waiting game are left out."""
    rows = []
    for game in games if isinstance(games, list) else ():
        if not isinstance(game, dict):
            continue
        settings, name, game_id = game.get('settings'), game.get('name'), game.get('game_id')
        if (not isinstance(settings, dict) or settings.get('v') != 1 or settings.get('mode') != DD_EVENTS
                or settings.get('event') != event_id or not isinstance(name, str) or not PLAYER_NAME.fullmatch(name)
                or not isinstance(game_id, str) or not PAIRING_ID.fullmatch(game_id) or game_id == own_game):
            continue
        record = [settings.get(key) for key in ('wins', 'losses')]
        wins, losses = (value if type(value) is int and 0 <= value <= EVENT_RECORD_MAX else 0 for value in record)
        rows.append(dict(game_id=game_id, name=name, wins=wins, losses=losses, age=listed_age(game.get('age'))))
    rows.sort(key=lambda row: -row['age'])
    return rows[:FRIEND_LIST_LIMIT]


EVENT_RECORD_MAX = 999      # a run's wins or losses as an open Events game shows them


def friend_park(req):
    """The park lane of a friend search when it names a stock park, else the first stock park."""
    return req['team2'] if req['team2'] in DD_STADIUM_IDS else DD_STADIUM_IDS[0]


def loopback_host(text):
    try:
        return ipaddress.IPv4Address(text).is_loopback
    except (ValueError, TypeError):
        return False


def ipv4_literal(text):
    """The four octets of a strict dotted quad (no signs, spaces or leading zeros), or None."""
    parts = text.split('.') if isinstance(text, str) else []
    if len(parts) != 4 or not all(p.isdigit() and p.isascii() and len(p) <= 3 and (p == '0' or p[0] != '0')
                                  for p in parts):
        return None
    octets = [int(p) for p in parts]
    return octets if all(o <= 255 for o in octets) else None


def relay_host_ok(text):
    """A relay the runtime's tunnel can use (S6): a single unicast IPv4 literal (not 0.x, multicast
    or reserved) other than the virtual peer. 127.x is a relay on this PC; any other address is
    reached from the tunnel's own relay leg."""
    octets = ipv4_literal(text)
    return octets is not None and 0 < octets[0] < 224 and text != VIRTUAL_PEER


RELAY_HOSTS_LIMIT = 8
HOST_LABEL = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'


def host_name_ok(text):
    return (isinstance(text, str) and len(text) <= 253
            and re.fullmatch(rf'{HOST_LABEL}(?:\.{HOST_LABEL})*', text) is not None)


def relay_hosts_setting(text):
    """SHOW24_PVP_RELAY_HOSTS: up to eight host names or IPv4 addresses, separated by commas."""
    hosts = tuple(part.strip() for part in (text or '').split(',') if part.strip())
    if len(hosts) > RELAY_HOSTS_LIMIT or not all(host_name_ok(host) for host in hosts):
        raise ValueError('SHOW24_PVP_RELAY_HOSTS must list up to 8 host names or IPv4 addresses, '
                         'separated by commas')
    return hosts


def peer_ipv4(text):
    """The IPv4 address of a socket peer (an IPv4-mapped IPv6 peer counts), or None."""
    try:
        address = ipaddress.ip_address(text)
    except (ValueError, TypeError):
        return None
    if address.version == 6:
        address = address.ipv4_mapped
    return str(address) if address is not None else None


def internal_ipv4(text):
    """Loopback, private, link-local, shared (100.64/10) or otherwise non-public IPv4."""
    try:
        address = ipaddress.IPv4Address(text)
    except (ValueError, TypeError):
        return True
    return (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
            or address.is_unspecified or address in ipaddress.IPv4Network('100.64.0.0/10'))


def relay_address(named, service_peer, service_name, relay_hosts, resolve):
    """The IPv4 address the runtime's tunnel may use for the relay a pairing service named.

    ``service_peer`` is the address the API answer came from (the API socket's peer), so the
    service's own host is that address, never a fresh DNS answer for its name. A relay is the
    service's own address (named, or None for "the host you reached the API on"), or one listed
    in SHOW24_PVP_RELAY_HOSTS. A configured host name may resolve to a private, loopback or
    link-local address only when the service itself is on such an address; a literal address
    listed in SHOW24_PVP_RELAY_HOSTS is taken as configured. ``resolve(name)`` returns the IPv4
    addresses of a configured host name. None when the relay is not allowed."""
    peer = peer_ipv4(service_peer)
    if named is None:
        named = peer
    if not isinstance(named, str) or not named:
        return None
    service_internal = peer is None or internal_ipv4(peer)

    def from_dns(address):
        return relay_host_ok(address) and (service_internal or not internal_ipv4(address))

    if ipv4_literal(named) is not None:
        if named == peer or named in relay_hosts:
            return named if relay_host_ok(named) else None
        resolved = {address for host in relay_hosts if ipv4_literal(host) is None for address in resolve(host)}
        return named if named in resolved and from_dns(named) else None
    if peer is not None and service_name is not None and named.lower() == service_name.lower():
        return peer if relay_host_ok(peer) else None
    if named in relay_hosts:
        found = [address for address in resolve(named) if from_dns(address)]
        return found[0] if found else None
    return None


def tls_context(ca=None, pin=None):
    """Client TLS for a pairing service off this PC: the certificate in ``ca`` is the only trust
    anchor (a self-signed test certificate works; X.509 strict mode is off for it), and ``pin``
    (SHA-256 of the service certificate, 64 hex digits) must match the certificate presented."""
    if not ca and not pin:
        return None
    if pin is not None and (len(pin) != 64 or any(c not in '0123456789abcdef' for c in pin)):
        raise ValueError('SHOW24_PVP_TLS_PIN must be 64 lower-case hex digits (SHA-256 of the certificate)')
    if ca:
        context = ssl.create_default_context(cafile=ca)
        context.verify_flags &= ~getattr(ssl, 'VERIFY_X509_STRICT', 0)
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE   # the pin below is then the whole check
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.pvp_pin = pin
    return context


def relay_of(answer, game_id, role):
    """{host, port, credential, service} for the runtime's tunnel from a create or join answer,
    or None. The service names its relay host, or none ("the host you reached the API on");
    ``service`` is the address the answer came from (PairingAnswer.peer)."""
    relay = answer.get('relay') if isinstance(answer, dict) else None
    credential = answer.get('relay_credential') if isinstance(answer, dict) else None
    if not isinstance(relay, dict) or not isinstance(credential, str) or not re.fullmatch('[A-Za-z0-9_-]{64}', credential):
        return None
    expected = bytes((3, 1 if role == 'host' else 2)) + bytes.fromhex(game_id)
    if not base64.urlsafe_b64decode(credential).startswith(expected):
        return None
    host = relay.get('host') or None
    port = relay.get('port')
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535 \
            or relay.get('protocol', 3) != 3:
        return None
    return {'host': host, 'port': port, 'credential': credential, 'service': getattr(answer, 'peer', None)}


def peer_from_settings(settings, mode=MODE):
    """Validate the peer's team lanes and exact packed settings."""
    if (not isinstance(settings, dict) or settings.get('v') != 1
            or settings.get('mode') != (mode if mode in DD_SUBMODES else 'h2h')):
        return None
    team, pitcher, chunks = (settings.get(k) for k in ('team', 'pitcher', 'record'))
    if (type(team) is not int or not 0 <= team <= (0xffffffff if mode in DD_SUBMODES else 29)
            or type(pitcher) is not int
            or not 0 <= pitcher <= 0xffffffff or not isinstance(chunks, list) or len(chunks) != 3
            or not all(isinstance(part, str) and len(part) <= 128 for part in chunks)):
        return None
    if mode in DD_SUBMODES:
        park = settings.get('stadium_id')
        allowed_parks = DD_EVENT_STADIUM_IDS if mode == DD_EVENTS else DD_STADIUM_IDS
        if type(park) is not int or park not in allowed_parks:
            return None
    try:
        record = bytes.fromhex(''.join(chunks))
    except ValueError:
        return None
    return (team, pitcher, record) if record_ok(record) else None


# ---------------------------------------------------------------- friend challenges
# A friend game is arranged with olChatMessage frames between the two accounts (dispatcher
# 0xa925b0) and joined with olChallengeRequestMatchInvite from both (work/pvp-friend/design.md).
CHAT_BASE = 0x75396bd4
CHAT_CHALLENGE, CHAT_WITHDRAW, CHAT_REVIEW, CHAT_REFUSE, CHAT_OTHER, CHAT_FULL, CHAT_ACCEPT = range(7)
CHAT_UNAVAILABLE = 8
CHAT_INVITEE_END = (CHAT_REFUSE, CHAT_OTHER, CHAT_FULL, 7, CHAT_UNAVAILABLE, 9)
CHAT_LIMIT = 0x800
FRIEND_PLATFORMS = ('NSW', 'PS4', 'PS5')      # names the executable compares (0x1683960, 0x1683e70)
FRIEND_GAME_KIND = 9                          # 0xcfa654: SetupArenaFriend
FRIEND_ID = re.compile('[a-f0-9]{16}')
PLAYER_NAME = re.compile(r'[A-Za-z0-9_-]{3,16}')
FRIEND_ENGAGED_LIFETIME = 600
# The friend task runs a round every FRIEND_LOBBY_POLL (every second while a challenge is in flight);
# a round only calls the service for what is due. In menus (Play online on, no search or match) the
# presence heartbeat (or, with legacy signals, the lobby game's) goes out every FRIEND_IDLE_HEARTBEAT,
# right away when it carries news (a status change or knocks to dismiss), and one round after a
# heartbeat that got no answer (then with the poll backoff); the friend list is read every
# FRIEND_ROSTER_POLL (rounds fall due 14-16 s apart), and at once when the game asks for it (sign-in,
# and after this server's "list changed" push). Each call is a new TCP and TLS connection, and on a
# phone the carrier path drops bursts of them: menus opened about 40 a minute with a 2 s heartbeat and
# a 6 s list, now about 7.
# Worst cases in menus (docs/pvp-24.md, "Friend timing"):
# - a knock (another player's challenge) is seen up to FRIEND_IDLE_HEARTBEAT plus one round after
#   it was sent. The service keeps a knock for 30 s (its KNOCK_TTL), so a heartbeat that gets no
#   answer in that window can lose it: the challenger's FRIEND_KNOCK_ANSWER then ends the challenge
#   as unavailable and its player can send it again;
# - a friend who came online (or whose status changed) is listed up to FRIEND_ROSTER_POLL later;
# - a friend who closed the game without deleting its presence stays listed up to the service's
#   60 s idle timeout plus FRIEND_ROSTER_POLL.
FRIEND_LOBBY_POLL = 2.0
FRIEND_IDLE_HEARTBEAT = 20.0
FRIEND_ROSTER_POLL = 14.0
# While this copy searches, exchanges squads or plays, the friend presence heartbeat (a service with
# statuses keeps the presence listed as in a game) and a challenge's signalling game once the match was
# found are asked only this often, not every FRIEND_LOBBY_POLL, and the list is not read: each call is
# a new connection, and the match's own calls must get through on a carrier path that drops new
# connections when they come too fast. The service drops a presence after 60 s without a heartbeat
# (its idle timeout) and asks for one every 20 s; a presence that lapsed anyway is registered again
# when the player is free (friend_register).
FRIEND_BUSY_HEARTBEAT = 20.0
PUSH_FRIENDS_CHANGED = 1                      # ClientInternalType: 0xae7d63 asks for the friend list again
FRIEND_LIST_LIMIT = 50
FRIEND_NOTE_LIMIT = 1400
FRIEND_KNOCK_LIFETIME = 180                   # the invited player's time to accept or refuse a challenge
FRIEND_JOIN_CONFIRM = 30                      # a joined signalling game must show matched within this
# An invited server holds a knock this long for its challenge, counted from the first heartbeat
# that shows the signalling game matched (a slow link delays the challenger's post, not this).
FRIEND_FIRST_NOTE_WAIT = 20
FRIEND_KNOCK_ANSWER = 45                      # a challenger waits this long for its knock to be taken
FRIEND_DISMISS_LIMIT = 8                      # knocks dismissed in one presence heartbeat (service cap)
FRIEND_SNUB = 120                             # knocks from a sender that sent none are ignored this long
FRIEND_SNUB_LIMIT = 64
# A sender whose knocks keep ending without a game (withdrawn, its signalling game ended, refused for
# its settings or by the player) FRIEND_STRIKES times in FRIEND_STRIKE_WINDOW seconds is snubbed and
# declined like a silent one (v6 combined review N4: junk knocks that withdraw in time dodged snubs).
# The count is kept per sender network when the service names it (the knock's opaque ``block``: the
# sender's IPv4 address or IPv6 /48, an id only this player's presence gets), so fresh presences or keys
# from one network share one count (2026-12-06 v7 review F1); per tag with a service that does not.
# Each tag keeps its own count too, and a tripped network declines only its tags with strikes of their
# own; refusals by the player and umpire values inside their old range count per tag only (v8 review
# N1/N2), so an honest neighbour sharing an address or /48 with a junk sender is not snubbed.
FRIEND_STRIKES = 3
FRIEND_STRIKE_WINDOW = 600
FRIEND_NAME_TAG = 8                           # tag digits shown after a name two listed players share
FRIEND_MET_LIMIT = 256                        # names of players met kept per pairing service
FRIEND_MET_MAX_BYTES = 256 * 1024
FRIEND_REPLY_GRACE = 15
FRIEND_KEY = re.compile('[a-f0-9]{32}')
PRESENCE_TAG_CONTEXT = b'pvp-presence-tag:'
PRESENCE_KEY_CONTEXT = b'pvp-presence:'
PAIRING_ID = re.compile('[a-f0-9]{32}')
FRIEND_CODE = re.compile('[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{6}')
PRESENCE_NAME = re.compile('[A-Za-z0-9_ -]{1,24}')
# Presence statuses (v10, owner decision 2026-12-06: a busy friend is shown "In a game", like a chat
# app's presence). A service that keeps them answers the presence create with "status"; this server
# then keeps its presence while its player searches or plays (heartbeats say in_game) instead of
# deleting it, and lists busy friends with their status. Against an older service nothing changes.
PRESENCE_AVAILABLE, PRESENCE_IN_GAME = 'available', 'in_game'
FRIEND_SHOWN_AVAILABLE = 'In Diamond Dynasty'     # FriendEntry@DisplayString: the line under the name (live)
FRIEND_SHOWN_IN_GAME = 'In a game'
# How friend invitations travel: 'notes' (presence list, knocks and notes; the default) or
# 'legacy' (waiting lobby games and join settings, for a pairing service without presence).
FRIEND_SIGNALS = ('notes', 'legacy')


def encode_friend_note(case, payload):
    if not 0 <= case <= 9 or len(payload) > CHAT_LIMIT:
        return None
    note = base64.urlsafe_b64encode(zlib.compress(bytes([case]) + payload, 9)).decode('ascii').rstrip('=')
    return note if len(note) <= FRIEND_NOTE_LIMIT else None


def decode_friend_note(note):
    if not isinstance(note, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,1400}', note):
        return None
    try:
        compressed = base64.b64decode(note + '=' * (-len(note) % 4), altchars=b'-_', validate=True)
        if base64.urlsafe_b64encode(compressed).decode('ascii').rstrip('=') != note:
            return None
        unpacker = zlib.decompressobj()
        data = unpacker.decompress(compressed, CHAT_LIMIT + 2)
    except (ValueError, zlib.error):
        return None
    if not data or len(data) > CHAT_LIMIT + 1 or not unpacker.eof or unpacker.unused_data or data[0] > 9:
        return None
    return data[0], data[1:]


def chat_message(sender, target, case, payload):
    """olChatMessage body (writer 0x16128e0): account to account, tag CHAT_BASE + case."""
    if len(payload) > CHAT_LIMIT:
        raise ValueError('chat payload exceeds the message limit')
    return (u8(0) + u64(sender) + u8(0) + u64(target) + u64(0) + u32(CHAT_BASE + case)
            + u32(len(payload)) + bytes(payload))


def parse_chat(body):
    if len(body) > CHAT_LIMIT + 64:
        raise ValueError('chat message exceeds the size limit')
    reader = _Reader(body)
    from_channel, sender = reader.take(1)[0], reader.u64()
    to_channel, target = reader.take(1)[0], reader.u64()
    reader.u64()
    tag, size = reader.u32(), reader.u32()
    payload = reader.take(size)
    if reader.p != len(body):
        raise ValueError('unexpected bytes after chat payload')
    return dict(from_channel=from_channel, sender=sender, to_channel=to_channel, target=target,
                tag=tag, case=tag - CHAT_BASE, payload=payload)


def push_notification(internal_type):
    """olPushNotificationMessage with one entry (reader 0x1641490, entry 0x1641280): two u32, a
    flag, three strings (the second is JSON read at 0xae7ce0) and a u32."""
    # Internal category -1 and a future Unix expiry are checked before ClientInternalType.
    return (u32(1) + u32(0) + u32(0xffffffff) + u8(0) + string('') + string(json.dumps({'ClientInternalType': internal_type}))
            + string('') + u32(int(time.time()) + 300))


def friend_account(friend_id, base=0):
    """The challenge list sign-extends its 32-bit selection before a 64-bit peer lookup."""
    value = int.from_bytes(hashlib.sha256(f'friend:{friend_id}'.encode()).digest()[:4], 'little') & 0x7fffffff
    return base | (value or 1)


def presence_tag(key):
    """The public friend id a secret key proves. The pairing service derives the same tag from the
    key at sign-in, so a player who copies the tag cannot be listed or knock under it."""
    return hashlib.sha256(PRESENCE_TAG_CONTEXT + key.encode('ascii')).hexdigest()[:16]


def presence_key(key, service_host):
    """The key this player sends one pairing service (as ``tag_key``): HMAC-SHA256 of the saved
    friend key over "pvp-presence:" + the service host, 64 hex digits. A service never sees the
    saved key, and what one service learns does not prove the player's tag on another."""
    return hmac.new(key.encode('ascii'), PRESENCE_KEY_CONTEXT + service_host.lower().encode('utf-8'),
                    hashlib.sha256).hexdigest()


def service_host_setting(env):
    """The host of SHOW24_PVP_SERVICE (lower case), or None when PvP has no service."""
    service = (env.get('SHOW24_PVP_SERVICE') or '').strip()
    if not service:
        return None
    host, _, port_text = service.rpartition(':')
    service_port = int(port_text) if re.fullmatch(r'[0-9]{1,5}', port_text) else 0
    if not 1 <= service_port <= 65535 or not host_name_ok(host):
        raise ValueError('SHOW24_PVP_SERVICE requires a host:port')
    return host.lower()


def persistent_friend_key(path):
    """Publish a complete random secret key once per installation or loopback instance."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as directory:
            candidate = Path(directory) / path.name
            # Owner-only on POSIX (Windows keeps the work folder's own access list).
            descriptor = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
            with os.fdopen(descriptor, 'w', encoding='ascii', newline='') as handle:
                handle.write(secrets.token_hex(16) + '\n')
            try:
                # Publish without replacing an identity created by a concurrent startup.
                if os.name == 'nt':
                    candidate.rename(path)
                else:
                    path.hardlink_to(candidate)
            except FileExistsError:
                pass
    if os.name != 'nt' and path.stat().st_mode & 0o077:
        path.chmod(0o600)               # an older copy may have been readable by others
    key = path.read_text(encoding='ascii').strip()
    if not FRIEND_KEY.fullmatch(key):
        raise ValueError(f'invalid saved friend key in {path}')    # the path only, never the content
    return key


def parse_challenge(payload):
    """The challenge a chat message carries (header 0xa92f20, base data 0xab9bb0). Strings are
    kept as their encoded bytes; ``rest`` is the address object and the subclass fields."""
    reader = _Reader(payload)
    out = dict(name=reader.raw_string(), sender=reader.u64(), platform=reader.raw_string(),
               kind_class=reader.take(1)[0], id_a=reader.u64(), word_a=reader.take(4),
               id_b=reader.u64(), word_b=reader.take(4), game_kind=reader.take(1)[0],
               flag=reader.take(1)[0], peer=reader.u64(), peer_name=reader.raw_string(),
               peer_platform=reader.raw_string(), third=reader.raw_string(), uuid=reader.take(16))
    if out['kind_class'] > 3:
        raise ValueError('unknown challenge class')
    out['rest'] = payload[reader.p:]
    return out


def build_challenge(c):
    return (c['name'] + u64(c['sender']) + c['platform'] + u8(c['kind_class']) + u64(c['id_a'])
            + c['word_a'] + u64(c['id_b']) + c['word_b'] + u8(c['game_kind']) + u8(c['flag'])
            + u64(c['peer']) + c['peer_name'] + c['peer_platform'] + c['third'] + c['uuid'] + c['rest'])


# The tail of a class 1 challenge (writer 0xabc7e0, after the base data 0xab9bb0): the 18-byte
# address object (+0xd0, zero in every live capture), a u32 option count (+0x258), 25 pairs of
# u32 (value +0x190, option id +0x1f4), a u32 (+0x25c, zero), then 0x10 and 16 bytes (+0x260).
CHALLENGE_CLASS = 1
CHALLENGE_ADDRESS = 18
CHALLENGE_SLOTS = 25
CHALLENGE_REST = CHALLENGE_ADDRESS + 4 + CHALLENGE_SLOTS * 8 + 4 + 17
# The values each option of the DD friend challenge may carry. The game writes the fourteen options
# in the order its SET OPTIONS screen (ol_ChallengeInviteRequest, "Game Type: DD") lists them, so
# each option id is named by its row (inferred from the order and the values every live challenge
# carried: runs 2 to 8, the 64-bit and 31-bit runs, lan01, lan02, lan02r1; confirmed for 84 by
# lan03, where Guess Pitch Default -> PCI turned option 84 from 1 into 2). The row order and every
# stock value were confirmed by the PS5 capture 2026-12-06 of the SET OPTIONS screen, which also
# showed the value lists of Hot Zones, both umpire rows, Guess Pitch and Balks. A friend who picks
# other settings on that screen must not be refused (lan03 live finding), so every row the screen
# lets a player change takes its in-game range; the two locked rows keep the one value they carry.
#   90 Game Mode            locked "Stats Tracked" (1)
#   83 Innings              1 to 9 (9 seen even with the servers set to one inning); the friend match
#                           expects the innings of its accepted challenge (challenge_innings), never
#                           SHOW24_PVP_INNINGS
#   81 Hitting Difficulty   Rookie, Veteran, All-Star, Hall of Fame, Legend: 0 to 4 (All-Star = 2)
#   82 Pitching Difficulty  the same five: 0 to 4 (All-Star = 2)
#   84 Guess Pitch          five modes (the screen lists Default, PCI, Classic, No Feedback, Off; the
#                           game's own list names Off, Quadrant, Classic, PCI, No Feedback; 1 is
#                           "Default", 2 "PCI"): 0 to 4
#  104 Quick Counts         Off / On: 0 to 1 (Off = 0)
#   85 Strike Zone          Off / On: 0 to 1 (On = 1)
#   86 Hot Zones            On, Off, Preview (PS5 capture 2026-12-06): 0 to 2 (On = 1)
#   91 Balks                Off / On: 0 to 1 (Off = 0)
#    9 Umpire Accuracy      Personalized, Average, Perfect (PS5 capture 2026-12-06): 0 to 2
#                           (Personalized = 2; which of 0 and 1 is Perfect is not yet seen live)
#   10 Umpire Close Plays   Average, Perfect (PS5 capture 2026-12-06): 0 to 1 (Average = 0)
#   87 Ejections            Off / On: 0 to 1 (Off = 0)
#   88 Injuries             Off / On: 0 to 1 (Off = 0)
#   89 Presentation Mode    locked "Fast Play" (1)
# The challenge is still rebuilt from the known class 1 layout (only the option pairs pass, as
# validated values) and a value above CHALLENGE_OPTION_MAX makes it unreadable. A readable value
# outside these ranges (a locked row changed, or a setting this table does not know, 2026-12-06 v5
# review #4) refuses the challenge with a note to the challenger and is logged with the option's row
# and value; its sender is not snubbed. Values outside the seen ones are logged when accepted, so a live
# run can confirm the meaning of each row.
# The two umpire rows (9, 10) took only the value every live challenge carried until the screen's real
# range was seen (2026-12-06 v7 review F5: a hostile peer could otherwise hand the native parser values
# no live challenge ever carried). The PS5 capture 2026-12-06 showed both lists (three and two values),
# so they now take exactly those ranges, like every other changeable row; a value past them is refused
# with a note like any other unseen value. CHALLENGE_OPTION_UNCONFIRMED is empty: no row is narrowed
# any more, so no refusal is an umpire-only one (an older invited server may still send the umpire
# reason note, which this server still logs).
CHALLENGE_OPTION_MAX = 0xff
CHALLENGE_OPTION_VALUES = {90: {1}, 83: set(range(1, 10)), 81: set(range(5)), 82: set(range(5)),
                           84: set(range(5)), 104: {0, 1}, 85: {0, 1}, 86: {0, 1, 2}, 91: {0, 1},
                           9: {0, 1, 2}, 10: {0, 1}, 87: {0, 1}, 88: {0, 1}, 89: {1}}
#: Rows narrowed to their live value until the screen confirms their range (F5); empty since the PS5
#: capture 2026-12-06 confirmed the umpire rows.
CHALLENGE_OPTION_UNCONFIRMED = frozenset()
#: The value each option carried in every live challenge before lan03 (the stock settings).
CHALLENGE_OPTION_STOCK = {90: 1, 83: 9, 81: 2, 82: 2, 84: 1, 104: 0, 85: 1, 86: 1, 91: 0, 9: 2, 10: 0,
                          87: 0, 88: 0, 89: 1}
CHALLENGE_OPTION_NAMES = {90: 'Game Mode', 83: 'Innings', 81: 'Hitting Difficulty', 82: 'Pitching Difficulty',
                          84: 'Guess Pitch', 104: 'Quick Counts', 85: 'Strike Zone', 86: 'Hot Zones',
                          91: 'Balks', 9: 'Umpire Accuracy', 10: 'Umpire Close Plays', 87: 'Ejections',
                          88: 'Injuries', 89: 'Presentation Mode'}
CHALLENGE_OPTIONS = frozenset(CHALLENGE_OPTION_VALUES)


#: The umpire rows' values before F5 narrowed them (0 to 2). While a row was narrowed, a refused value
#: in this range was no strike against the sender's network (v8 review N2); with no row narrowed
#: (CHALLENGE_OPTION_UNCONFIRMED empty) it no longer applies.
CHALLENGE_UMPIRE_OLD_RANGE = range(3)
#: Reason byte of the refusal reason note (see Matcher.friend_refuse_settings): the challenger's server
#: logs the matching text; no text from the peer is ever shown or logged.
REFUSE_REASON_UMPIRE, REFUSE_REASON_SETTINGS = 1, 2
REFUSE_REASONS = {REFUSE_REASON_UMPIRE: 'an umpire setting this version does not accept yet '
                                        '(keep Umpire Accuracy and Umpire Close Plays at their defaults)',
                  REFUSE_REASON_SETTINGS: 'a game setting this version does not accept'}


class ChallengeRefused(ValueError):
    """A challenge that reads correctly but carries an option value no live challenge carried
    (another game setting). The invited server refuses it with a note and keeps hearing from its
    sender: an honest friend with other settings is not snubbed or dismissed. ``umpire_only`` says
    every refused value is an umpire row inside its old range (CHALLENGE_UMPIRE_OLD_RANGE)."""

    def __init__(self, message, *, umpire_only=False):
        super().__init__(message)
        self.umpire_only = umpire_only


def challenge_options(rest):
    """The (value, option id) pairs of a class 1 challenge tail, or ValueError. Only the option
    pairs are kept; the address object and the trailing block are rebuilt as constants. A tail
    whose only fault is an unseen option value raises ChallengeRefused."""
    if len(rest) != CHALLENGE_REST:
        raise ValueError('challenge tail has an unknown size')
    count, = struct.unpack_from('<I', rest, CHALLENGE_ADDRESS)
    words = struct.unpack_from(f'<{2 * CHALLENGE_SLOTS}I', rest, CHALLENGE_ADDRESS + 4)
    pairs = [(words[2 * i], words[2 * i + 1]) for i in range(CHALLENGE_SLOTS)]
    if count > CHALLENGE_SLOTS or any(pair != (0, 0) for pair in pairs[count:]):
        raise ValueError('challenge option count is out of range')
    used = pairs[:count]
    ids = [option for _, option in used]
    if len(set(ids)) != len(ids) or set(ids) != CHALLENGE_OPTIONS:
        raise ValueError('challenge carries unknown, repeated or missing options')
    for value, option in used:
        if value > CHALLENGE_OPTION_MAX:
            raise ValueError(f'challenge option {option} value {value} is out of range')
    if rest[CHALLENGE_ADDRESS + 4 + CHALLENGE_SLOTS * 8 + 4] != 0x10:
        raise ValueError('challenge tail has an unknown block')
    unseen = [(option, value) for value, option in used if value not in CHALLENGE_OPTION_VALUES[option]]
    if unseen:
        umpire_only = all(option in CHALLENGE_OPTION_UNCONFIRMED and value in CHALLENGE_UMPIRE_OLD_RANGE
                          for option, value in unseen)
        raise ChallengeRefused('challenge option ' + ', '.join(
            f'{option} has the unseen value {value} ({CHALLENGE_OPTION_NAMES[option]}'
            + ('; this row is not confirmed yet, the live range may be wider' if option in CHALLENGE_OPTION_UNCONFIRMED
               else '') + ')'
            for option, value in unseen), umpire_only=umpire_only)
    return tuple(used)


def challenge_option_changes(rest):
    """The options of a rebuilt challenge tail that differ from the stock settings, as text for the
    log ("Guess Pitch (84) = 2"), or '' when all are stock."""
    try:
        options = challenge_options(rest)
    except ValueError:
        return ''
    return ', '.join(f'{CHALLENGE_OPTION_NAMES[option]} ({option}) = {value}' for value, option in options
                     if value != CHALLENGE_OPTION_STOCK[option])


def challenge_settings_text(payload):
    """The settings the local game put in its own challenge, as log text: the rows that differ from
    the stock settings with their numeric values ("Hot Zones (86) = 2"), 'stock', or why an invited
    server of this version would refuse or not read it. Lets a live run read the encoding of each row
    on the challenger's side too."""
    try:
        options = challenge_options(parse_challenge(payload)['rest'])
    except ChallengeRefused as error:
        return f'an invited server would refuse them ({error})'
    except ValueError as error:
        return f'unreadable ({error})'
    changes = ', '.join(f'{CHALLENGE_OPTION_NAMES[option]} ({option}) = {value}' for value, option in options
                        if value != CHALLENGE_OPTION_STOCK[option])
    return changes or 'stock'


CHALLENGE_INNINGS = 83


def challenge_innings(rest):
    """The Innings row (option 83, 1 to 9) of a class 1 challenge tail, or None when the tail does
    not pass challenge_options (unreadable, or carrying a value an invited server refuses).

    A DD friend match plays the innings its two players agreed on in the challenge, whatever either
    server's SHOW24_PVP_INNINGS says (lan05 finding: a final with other innings than the server
    setting was ignored by both servers). The challenger reads its own game's challenge; the invited
    server reads the challenge it validated and rebuilt for its game, so it expects the value its
    player was shown and accepted, never a number the peer sends beside it."""
    try:
        options = challenge_options(rest)
    except ValueError:
        return None
    return {option: value for value, option in options}[CHALLENGE_INNINGS]


def challenge_tail(options):
    words = [word for pair in options for word in pair]
    words += [0] * (2 * CHALLENGE_SLOTS - len(words))
    return (bytes(CHALLENGE_ADDRESS) + u32(len(options)) + struct.pack(f'<{2 * CHALLENGE_SLOTS}I', *words)
            + u32(0) + b'\x10' + bytes(16))


def deliver_challenge(payload, sender_name, sender_account, own_account_seen_by_sender, platform, *,
                      local_account=None, local_name=''):
    """Validate a peer's challenge and rebuild it for the invited game from the known class 1
    layout. Only the UUID, the challenger's flag, the order of the two ids and the option pairs
    come from the peer; every account, name and platform is one this server already knows, and the
    address object and trailing block are constants. In the result the sender's own id is the id
    this server shows for the sender and this player's id as the sender knew it is the local id."""
    c = parse_challenge(payload)
    if c['kind_class'] != CHALLENGE_CLASS or c['game_kind'] != FRIEND_GAME_KIND:
        raise ValueError('not a DD Friend challenge')
    if c['flag'] not in (0, 1) or c['uuid'] == bytes(16):
        raise ValueError('invalid challenge flag or UUID')
    try:
        options, refused = challenge_options(c['rest']), None
    except ChallengeRefused as error:
        options, refused = (), error        # raised once everything else has been checked
    # Shared-account mode swaps the two views. Distinct-account modes advertise their login IDs.
    local_account = LOCAL_ACCOUNT_ID if local_account is None else local_account
    swap = ({} if own_account_seen_by_sender == local_account else
            {local_account: sender_account, own_account_seen_by_sender: local_account})
    seen = {key: swap.get(c[key], c[key]) for key in ('sender', 'id_a', 'id_b', 'peer')}
    if (sender_account == local_account or seen['sender'] != sender_account or seen['peer'] != local_account
            or {seen['id_a'], seen['id_b']} != {sender_account, local_account}):
        raise ValueError('challenge accounts do not match the sender and this player')
    third = {string(''): '', string(str(own_account_seen_by_sender)): str(own_account_seen_by_sender)}
    if c['third'] not in third:
        raise ValueError('challenge carries an unknown account text')
    rebuilt = dict(name=string(sender_name), sender=sender_account, platform=string(platform),
                   kind_class=CHALLENGE_CLASS, id_a=seen['id_a'], word_a=bytes(4), id_b=seen['id_b'],
                   word_b=bytes(4), game_kind=FRIEND_GAME_KIND, flag=c['flag'], peer=local_account,
                   peer_name=string(local_name), peer_platform=string(platform),
                   third=string(third[c['third']]), uuid=c['uuid'], rest=challenge_tail(options))
    out = build_challenge(rebuilt)
    if len(out) > CHAT_LIMIT:
        raise ValueError('challenge exceeds the chat limit')
    if refused is not None:
        raise refused
    return out, rebuilt


# The u32 each reply case carries (dispatcher 0xa925b0): cases 1 to 8 carry their number, the
# second "unavailable" case (..dd) carries 8 too. The server sends these, never the peer's bytes.
REPLY_VALUES = {case: case for case in range(1, 9)} | {9: 8}


def reply_payload(case, payload):
    """The local payload for a peer's 4-byte reply, or None when it is not the expected value."""
    value = REPLY_VALUES.get(case)
    if value is None or payload != u32(value):
        return None
    return u32(value)


def challenge_settings(payload, friend_id):
    """Join settings that carry a challenge through the pairing API: zlib, base64, 128-character
    strings. None when it cannot fit the service's 1 KiB settings limit."""
    import zlib
    text = base64.b64encode(zlib.compress(bytes(payload), 9)).decode('ascii')
    settings = {'v': 1, 'mode': 'challenge', 'id': friend_id,
                'blob': [text[i:i + 128] for i in range(0, len(text), 128)]}
    return settings if len(json.dumps(settings, separators=(',', ':'))) <= 1000 else None


def challenge_from_settings(settings):
    """(friend id, challenge bytes) from a joiner's settings, or None."""
    import zlib
    if (not isinstance(settings, dict) or settings.get('v') != 1 or settings.get('mode') != 'challenge'
            or not isinstance(settings.get('id'), str) or not FRIEND_ID.fullmatch(settings['id'])):
        return None
    chunks = settings.get('blob')
    if (not isinstance(chunks, list) or not 1 <= len(chunks) <= 8
            or not all(isinstance(part, str) and len(part) <= 128 for part in chunks)):
        return None
    try:
        unpacker = zlib.decompressobj()
        payload = unpacker.decompress(base64.b64decode(''.join(chunks), validate=True), CHAT_LIMIT + 1)
    except (ValueError, zlib.error):
        return None
    if len(payload) > CHAT_LIMIT or unpacker.unconsumed_tail or not unpacker.eof:
        return None
    return settings['id'], payload


def name_key(name):
    return name.strip().casefold()


def friend_mark(row):
    """The digits shown after a name: the service's mark of the tag (an HMAC of its secret, which
    cannot be ground offline; v6 combined review N3), or the tag itself from a service without
    marks."""
    mark = row.get('mark')
    return (mark if isinstance(mark, str) and FRIEND_ID.fullmatch(mark) else row['friend_id'])[:FRIEND_NAME_TAG]


def distinct_friend_rows(candidates, own_id, base, known=None):
    """{account id: row}. Account ids have 31 bits, so two tags can share one. The player listed
    longest keeps the account (a newcomer cannot hide a listed player by grinding a colliding
    key); the newer tag stays off the list and its knocks are refused (its tag differs from the
    row's). Every row whose name another row also shows gets the first FRIEND_NAME_TAG digits of
    its tag ('#' cannot occur in a listed name): which row keeps the bare name does not depend on
    who has been listed longest (a presence pauses while its player searches or plays), and eight
    digits are not ground in passing (2026-12-06 v5 review #2). A name this player met under
    another tag (``known``: name key -> tag) is shown with its digits too, and the row is marked
    ``new_tag``: someone else may be using a known player's name (v6 combined review N2)."""
    known = known or {}
    rows = {}
    unavailable = {friend_account(own_id, base)}
    for row in sorted(candidates, key=lambda row: (-row.get('age', 0), row['friend_id'])):
        friend_id = row['friend_id']
        account = friend_account(friend_id, base)
        if friend_id == own_id or account in unavailable:
            continue
        existing = rows.get(account)
        if existing is None and len(rows) < FRIEND_LIST_LIMIT:
            rows[account] = {**row, 'account': account, 'listed_name': row['name']}
        elif existing is not None and existing['friend_id'] != friend_id:
            existing['contested'] = True
    shared = Counter(name_key(row['listed_name']) for row in rows.values())
    for row in rows.values():
        met = known.get(name_key(row['listed_name']))
        if met is not None and met != row['friend_id']:
            row['new_tag'] = True
        if shared[name_key(row['listed_name'])] > 1 or row.get('new_tag'):
            row['name'] = f'{row["listed_name"]}#{friend_mark(row)}'
    return rows


def listed_age(value):
    return value if type(value) is int and 0 <= value < 2 ** 31 else 0


def friend_rows(games, own_id, base=0):
    """Players waiting in the friend lobby, from a /v1/games answer: {account id: row}."""
    candidates = []
    for game in games if isinstance(games, list) else ():
        if not isinstance(game, dict):
            continue
        settings, name, game_id = game.get('settings'), game.get('name'), game.get('game_id')
        if (not isinstance(settings, dict) or settings.get('v') != 1 or settings.get('mode') != 'lobby'
                or not isinstance(settings.get('id'), str) or not FRIEND_ID.fullmatch(settings['id'])
                or not isinstance(name, str) or not PLAYER_NAME.fullmatch(name)
                or not isinstance(game_id, str) or not PAIRING_ID.fullmatch(game_id)):
            continue
        candidates.append(dict(name=name, friend_id=settings['id'], game_id=game_id, age=listed_age(game.get('age'))))
    return distinct_friend_rows(candidates, own_id, base)


def presence_rows(players, own_id, base=0, known=None):
    candidates = []
    for row in players if isinstance(players, list) else ():
        if not isinstance(row, dict):
            continue
        tag, name, presence_id = (row.get(key) for key in ('tag', 'name', 'presence_id'))
        if (isinstance(tag, str) and FRIEND_ID.fullmatch(tag)
                and isinstance(name, str) and PRESENCE_NAME.fullmatch(name) and name.strip()
                and isinstance(presence_id, str) and PAIRING_ID.fullmatch(presence_id)):
            mark = row.get('mark')
            candidates.append(dict(name=name, friend_id=tag, presence_id=presence_id, age=listed_age(row.get('age')),
                                   mark=mark if isinstance(mark, str) and FRIEND_ID.fullmatch(mark) else None,
                                   busy=row.get('status') == PRESENCE_IN_GAME))
    return distinct_friend_rows(candidates, own_id, base, known)


def friend_list_shown(rows):
    """What the game's list shows of ``rows``: who, under which name, available or in a game."""
    return {account: (row['name'], bool(row.get('busy'))) for account, row in rows.items()}


def load_friend_met(path, service_host):
    """{name key: tag} of the players met through ``service_host`` (tags are per service), from
    the met file; empty when there is none or it cannot be read."""
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(FRIEND_MET_MAX_BYTES + 1)
        if len(raw) > FRIEND_MET_MAX_BYTES:
            return {}
        players = json.loads(raw.decode('utf-8'))['services'][service_host]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):      # a corrupt file: nobody met
        return {}
    if not isinstance(players, dict):
        return {}
    return {name: tag for name, tag in list(players.items())[-FRIEND_MET_LIMIT:]
            if isinstance(name, str) and 0 < len(name) <= 24 and isinstance(tag, str) and FRIEND_ID.fullmatch(tag)}


def save_friend_met(path, service_host, met):
    """Write the players met through ``service_host`` into the met file, keeping other services'."""
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(FRIEND_MET_MAX_BYTES + 1)
        data = json.loads(raw.decode('utf-8')) if len(raw) <= FRIEND_MET_MAX_BYTES else {}
        services = data['services'] if isinstance(data, dict) and isinstance(data.get('services'), dict) else {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):      # a corrupt file is rewritten
        services = {}
    # Other services' rows are kept only as flat name -> tag pairs (nothing nested survives a rewrite).
    services = {host: {name: tag for name, tag in players.items()
                       if isinstance(name, str) and 0 < len(name) <= 24 and isinstance(tag, str)
                       and FRIEND_ID.fullmatch(tag)}
                for host, players in services.items() if isinstance(host, str) and isinstance(players, dict)}
    services[service_host] = dict(met)
    while len(services) > 16:
        services.pop(next(host for host in services if host != service_host))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, prefix=path.name, suffix='.tmp',
                                     delete=False) as handle:
        json.dump({'version': 1, 'services': services}, handle, sort_keys=True)
        temporary = handle.name
    os.replace(temporary, path)


class FriendDesk:
    """What one local server knows about friend play: its public id, the lobby game that lists its
    player, the players listed, and the one challenge in progress."""

    def __init__(self, platform, friend_id=None, *, account_mode='32', signal='notes', key=None, service_host='',
                 met_path=None):
        if friend_id is not None and not FRIEND_ID.fullmatch(friend_id):
            raise ValueError('SHOW24_PVP_FRIEND_ID must be 16 lower-case hex digits')
        if signal not in FRIEND_SIGNALS:
            raise ValueError('SHOW24_PVP_FRIEND_SIGNAL must be notes or legacy')
        if key is not None and (not isinstance(key, str) or not FRIEND_KEY.fullmatch(key)):
            raise ValueError('SHOW24_PVP_FRIEND_KEY must be 32 lower-case hex digits')
        if key is not None and friend_id is not None:
            raise ValueError('give a friend key or a friend id, not both')
        if key is None and friend_id is None:
            key = secrets.token_hex(16)
        self.platform = platform
        # The saved key stays in this process; a service gets presence_key(key, its host) and lists
        # presence_tag of that, so the friend id (and with it the account id) is per service.
        self.key = key              # None only for a fixed, unauthenticated legacy test id
        self.tag_key = presence_key(key, service_host) if key is not None else None
        self.friend_id = presence_tag(self.tag_key) if key is not None else friend_id
        self.account_mode = account_mode
        self.account_base = SHARED_ACCOUNT_ID & ~0xffffffff if account_mode == '1' else 0
        self.account = friend_account(self.friend_id, self.account_base)
        self.login_account = SHARED_ACCOUNT_ID if account_mode == '0' else self.account
        self.owner = None           # the Matcher of the main connection
        self.lobby = None           # (game id, token)
        self.presence = None        # (presence id, token)
        self.signal = signal
        self.use_notes = signal == 'notes'      # fixed by configuration, never by a probe
        self.unsupported = False    # the service answered 404 to the presence list
        self.statuses = False       # the service keeps presence statuses (its presence create says so)
        self.snubbed = {}           # sender tag or presence id: ignore its knocks until then
        self.strikes = {}           # 'block:<id>' (or a tag): times its knocks ended without a game
        self.dismiss = []           # game ids of knocks to decline in the next presence heartbeat
        self.retiring = {}          # terminal notes awaiting peer cleanup or expiry
        self.lock = asyncio.Lock()
        self.rows = {}
        self.listed_at = 0.0
        self.beat_at = 0.0          # when the last presence heartbeat went out (0: one is due)
        self.beat_status = None     # the status it carried (None: none, or no heartbeat yet)
        self.lobby_beat_at = 0.0    # when the legacy lobby game was last heartbeat or created
        self.engaged = None         # dict: role, game, peer, peer_name, uuid, accepted, until
        self.name_warned = False    # the game's own name differs from the pairing name (logged once)
        # Players met (a challenge with them accepted): name key -> tag, kept per service in the
        # met file, so a known name under a new tag is shown with its digits (v6 combined review N2).
        self.service_host = service_host
        self.met_path = met_path
        self.met = load_friend_met(met_path, service_host) if met_path is not None else {}
        self.met_warned = set()     # (name key, tag) of known names under a new tag, logged once
        # Names this run's list showed for exactly one tag: name key -> tag (memory only). A sender
        # knocking while unlisted (its presence pauses while its game searches) keeps its bare name
        # only under the tag the list or a past game vouched for.
        self.seen = {}

    def remember_met(self, name, tag):
        """A friend challenge with the player listed as ``name`` under ``tag`` was accepted."""
        if not isinstance(name, str) or not name.strip() or not isinstance(tag, str) or not FRIEND_ID.fullmatch(tag):
            return
        key = name_key(name)
        if self.met.get(key) == tag:
            return
        self.met.pop(key, None)
        self.met[key] = tag
        while len(self.met) > FRIEND_MET_LIMIT:
            self.met.pop(next(iter(self.met)))
        if self.met_path is not None:
            try:
                save_friend_met(self.met_path, self.service_host, self.met)
            except (OSError, ValueError, RecursionError):
                pass                # memory still has it for this run


# ---------------------------------------------------------------- pairing service client
# /v1/games lists up to 50 rows. A row has up to 1 KiB of settings at the service's
# default, which can expand to 3 KiB when the response escapes Unicode.
MAX_PAIRING_JSON = 192 * 1024
MAX_PAIRING_WIRE = MAX_PAIRING_JSON + 16 * 1024
_dns_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='pairing-dns')
_dns_slots = BoundedSemaphore(2)


class PairingResponseError(http.client.HTTPException):
    """The service returned a reply outside the client protocol limits."""


def _time_left(deadline, stage='request'):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f'pairing {stage} deadline exceeded')
    return remaining


def _pairing_addresses(host, port, deadline):
    """IPv4 addresses only. The relay is IPv4-only and a match checks the API peer's IPv4
    address (peer_ipv4), so a name with an AAAA record must never be reached over IPv6: that
    peer has no IPv4 address and every match would fail (2026-12-06 v5 review #1)."""
    try:
        return socket.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM,
                                  flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass
    # System DNS calls cannot be interrupted. Bound both the caller and the number
    # of lookups that can still be running after a caller has timed out.
    if not _dns_slots.acquire(timeout=_time_left(deadline, 'DNS')):
        raise TimeoutError('pairing DNS deadline exceeded')
    try:
        lookup = _dns_pool.submit(socket.getaddrinfo, host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except BaseException:
        _dns_slots.release()
        raise
    lookup.add_done_callback(lambda _: _dns_slots.release())
    return lookup.result(timeout=_time_left(deadline, 'DNS'))


class PairingAnswer(dict):
    """A pairing reply. ``peer`` is the address of the API socket it came from."""
    peer = None


def relay_resolver(port, deadline):
    """resolve(name) for relay_address: a literal stands for itself; names use bounded lookups."""
    def resolve(name):
        if ipv4_literal(name) is not None:
            return [name]
        try:
            return [item[4][0] for item in _pairing_addresses(name, port, deadline) if item[0] == socket.AF_INET]
        except OSError:
            return []
    return resolve


class _PairingSocket(io.RawIOBase):
    """Give HTTPResponse bounded reads even while it buffers a header or chunk."""
    def __init__(self, sock, deadline):
        super().__init__()
        self.sock, self.deadline = sock, deadline
        self.budget = MAX_PAIRING_WIRE

    def readable(self):
        return True

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readinto(self, buffer):
        if self.budget == 0:
            raise PairingResponseError('pairing response exceeds the wire byte budget')
        self.sock.settimeout(_time_left(self.deadline))
        count = self.sock.recv_into(memoryview(buffer)[:self.budget])
        self.budget -= count
        return count

    def sendall(self, data):
        self.sock.settimeout(_time_left(self.deadline))
        self.sock.sendall(data)

    def close(self):
        if not self.closed:
            self.sock.close()
        super().close()


# Pairing call budgets. Every call opens its own connection (DNS, TCP, TLS 1.3 and the pin check). On a
# phone hotspot about one call in three ran past the old 5 s all-in deadline, so a normal call now has
# PAIRING_CONNECT_TIMEOUT to connect and then PAIRING_READ_TIMEOUT for the request and the whole reply.
# Calls made once an orderly stop began (Matcher.call: Config.shutting_down or Config.stopping) have one
# all-in PAIRING_SHUTDOWN_TIMEOUT instead, so the stop still fits SETTLE_STOP_WAIT and the launcher's
# olserver.LAUNCHER_STOP_WAIT.
PAIRING_CONNECT_TIMEOUT = 10.0
PAIRING_READ_TIMEOUT = 5.0
PAIRING_SHUTDOWN_TIMEOUT = 4.0
PAIRING_COUNT_WINDOW = 60.0


class PairingLinks:
    """What the pairing connections of one PairingClient share (its shortened copies too; calls run
    in worker threads, so all of it is behind one lock).

    TLS session reuse: the session of the last answered call is offered by the next connection, which
    then skips the certificate exchange of a full handshake. Each session is offered once (taken out,
    then replaced by the session of the connection that offered it). The pin is checked on every
    connection, a resumed one included: a resumed session still presents the certificate it was made
    with, and one that does not ends the call and turns reuse off for this client.

    The connection count: TCP connections opened per PAIRING_COUNT_WINDOW (attempts, answered or
    not, since a carrier path limits the attempts), and how many of them resumed a TLS session."""

    def __init__(self):
        self.lock = Lock()
        self.context = self.session = None
        self.reuse = True
        self.start, self.opened, self.resumed, self.counted = None, 0, 0, []

    def take_session(self, context):
        with self.lock:
            session, self.session = self.session, None
            return session if self.reuse and self.context is context else None

    def keep_session(self, context, session):
        if session is None:
            return
        with self.lock:
            if self.reuse:
                self.context, self.session = context, session

    def stop_reuse(self):
        with self.lock:
            self.reuse, self.session = False, None

    def _roll(self, now):
        if self.start is not None and now - self.start >= PAIRING_COUNT_WINDOW:
            self.counted.append((self.opened, self.resumed))
            self.start, self.opened, self.resumed = None, 0, 0

    def count(self, *, resumed=False):
        """One connection attempt (``resumed``: one that resumed a TLS session, counted already)."""
        with self.lock:
            now = time.monotonic()
            self._roll(now)
            if resumed:
                self.resumed += 1
                return
            if self.start is None:
                self.start = now
            self.opened += 1

    def counts(self):
        """(opened, resumed) of every window that ended since the last call; never an empty window."""
        with self.lock:
            self._roll(time.monotonic())
            counted, self.counted = self.counted, []
            return counted


class PairingClient:
    """Blocking client for the pairing API (one request per connection, JSON in and out).

    A call has ``connect_timeout`` for DNS, TCP, TLS and the pin, then ``read_timeout`` for the request
    and its reply. ``timeout`` (None by default) replaces both with one all-in deadline per call."""

    def __init__(self, host, port, source=None, timeout=None, tls=None, *,
                 connect_timeout=PAIRING_CONNECT_TIMEOUT, read_timeout=PAIRING_READ_TIMEOUT):
        self.host, self.port, self.timeout = host, port, timeout
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout
        self.source = (source, 0) if source else None
        self.tls = tls                   # an ssl context from tls_context(), or None (loopback HTTP)
        self.links = PairingLinks()      # shared with shortened() copies

    @property
    def longest(self):
        """The longest one call can take."""
        return self.timeout if self.timeout is not None else self.connect_timeout + self.read_timeout

    def shortened(self, timeout):
        """This client with one all-in deadline of at most ``timeout`` seconds per call."""
        short = copy.copy(self)
        short.timeout = min(timeout, self.longest)
        return short

    def connect(self, deadline):
        last_error = OSError('no address for the pairing service')
        for family, kind, protocol, _, address in _pairing_addresses(self.host, self.port, deadline):
            sock = None
            try:
                sock = socket.socket(family, kind, protocol)
                sock.settimeout(_time_left(deadline, 'connect'))
                if self.source is not None:
                    sock.bind(self.source)
                self.links.count()
                sock.connect(address)
            except OSError as error:
                if sock is not None:
                    sock.close()
                last_error = error
                _time_left(deadline, 'connect')
                continue
            try:
                if self.tls is None:
                    connection = http.client.HTTPConnection(self.host, self.port)
                else:
                    sock.settimeout(_time_left(deadline, 'connect'))
                    sock = self.tls.wrap_socket(sock, server_hostname=self.host,
                                                session=self.links.take_session(self.tls))
                    if sock.session_reused:
                        self.links.count(resumed=True)
                    pin = getattr(self.tls, 'pvp_pin', None)
                    if pin:
                        # Every connection, a resumed one too: its session keeps the certificate it was made with.
                        certificate = sock.getpeercert(binary_form=True)
                        if not certificate and sock.session_reused:
                            self.links.stop_reuse()
                            raise ssl.SSLError('a resumed pairing TLS session shows no certificate to pin; '
                                               'session reuse is off for this service')
                        if hashlib.sha256(certificate or b'').hexdigest() != pin:
                            raise ssl.SSLError('the pairing service certificate does not match SHOW24_PVP_TLS_PIN')
                    connection = http.client.HTTPSConnection(self.host, self.port, context=self.tls)
                connection.sock = sock
                return connection
            except BaseException:
                sock.close()
                raise
        raise last_error

    def request(self, method, path, body=None, token=None):
        started = time.monotonic()
        deadline = started + (self.timeout if self.timeout is not None else self.connect_timeout)
        headers = {'Accept': 'application/json', 'Connection': 'close'}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if token is not None:
            headers['Authorization'] = f'Bearer {token}'
        connection = self.connect(deadline)
        tls_sock = connection.sock if self.tls is not None else None
        try:
            if self.timeout is None:
                deadline = time.monotonic() + self.read_timeout     # connected: the read budget starts
            try:
                peer = connection.sock.getpeername()[0]
            except (OSError, IndexError, TypeError, AttributeError):
                peer = None
            connection.sock = _PairingSocket(connection.sock, deadline)
            connection.request(method, path, body=payload, headers=headers)
            # Retain ownership of the socket for the one reply, including its body.
            with http.client.HTTPResponse(connection.sock, method=method) as response:
                response.begin()
                if tls_sock is not None:
                    # Taken once the reply began (the session then holds the ticket the service sent after
                    # the handshake) and before reading the body, which closes the socket.
                    self.links.keep_session(self.tls, tls_sock.session)
                limit = MAX_PAIRING_JSON
                if response.length is not None and response.length > limit:
                    raise PairingResponseError('pairing response exceeds the JSON byte budget')
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise PairingResponseError('pairing response exceeds the JSON byte budget')
                if response.length not in (None, 0):
                    raise PairingResponseError('pairing response ended before Content-Length')
                status = response.status
            _time_left(deadline)
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError) as error:
                raise PairingResponseError('pairing response is not valid JSON') from error
            if not isinstance(data, dict):
                raise PairingResponseError('pairing response must be a JSON object')
            _time_left(deadline)
            data = PairingAnswer(data)
            data.peer = peer
            return status, data
        finally:
            connection.close()

    def create(self, identity, settings, name):
        return self.request('POST', '/v1/games', {**identity, 'mode': 'open', 'settings': settings, 'name': name})

    def join_quick(self, identity, name, settings=None):
        body = {**identity, 'quick': True, 'name': name}
        if settings is not None:
            body['settings'] = settings
        return self.request('POST', '/v1/games/join', body)

    def join_game(self, identity, game_id, name, settings=None):
        body = {**identity, 'game_id': game_id, 'name': name}
        if settings is not None:
            body['settings'] = settings
        return self.request('POST', '/v1/games/join', body)

    def list_games(self, identity):
        from urllib.parse import urlencode
        return self.request('GET', '/v1/games?' + urlencode(identity))

    def list_presence(self, identity, statuses=False):
        """The listed players; ``statuses`` (a service that keeps presence statuses) lists busy
        players too, each row with its status."""
        from urllib.parse import urlencode
        return self.request('GET', '/v1/presence?' + urlencode({**identity, **({'statuses': '1'} if statuses else {})}))

    def create_presence(self, identity, name, key):
        return self.request('POST', '/v1/presence', {**identity, 'name': name, 'tag_key': key})

    def heartbeat_presence(self, presence_id, token, dismiss=(), status=None):
        """A presence heartbeat; ``dismiss`` lists the game ids of knocks this player declines
        (the service then refuses that source's knocks to this player for a while); ``status``
        (PRESENCE_AVAILABLE or PRESENCE_IN_GAME, only to a service that keeps statuses) says
        whether the player is free."""
        body = {**({'dismiss': list(dismiss)} if dismiss else {}), **({'status': status} if status else {})}
        return self.request('POST', f'/v1/presence/{presence_id}/heartbeat', body or None, token=token)

    def delete_presence(self, presence_id, token):
        return self.request('DELETE', f'/v1/presence/{presence_id}', token=token)

    def create_friend_game(self, identity, name):
        return self.request('POST', '/v1/games', {**identity, 'mode': 'friend', 'name': name})

    def join_friend_game(self, identity, code, name):
        return self.request('POST', '/v1/games/join', {**identity, 'code': code, 'name': name})

    def knock(self, target_id, presence, game, code):
        presence_id, token = presence
        game_id, host_token = game
        return self.request('POST', f'/v1/presence/{target_id}/knock',
                            {'from': presence_id, 'game_id': game_id, 'code': code, 'host_token': host_token}, token)

    def post_note(self, game_id, token, note):
        return self.request('POST', f'/v1/games/{game_id}/notes', {'note': note}, token)

    def get_notes(self, game_id, token, after):
        return self.request('GET', f'/v1/games/{game_id}/notes?after={after}', token=token)

    def heartbeat(self, game_id, token):
        return self.request('POST', f'/v1/games/{game_id}/heartbeat', token=token)

    def put_squad(self, game_id, token, snapshot):
        return self.request('POST', f'/v1/games/{game_id}/squad', snapshot, token=token)

    def peer_squad(self, game_id, token):
        return self.request('GET', f'/v1/games/{game_id}/squad', token=token)

    def ready_squad(self, game_id, token):
        return self.request('POST', f'/v1/games/{game_id}/squad/ready', token=token)

    def report_result(self, game_id, token, report):
        return self.request('POST', f'/v1/games/{game_id}/result', report, token=token)

    def settlement_status(self, game_id, token):
        return self.request('GET', f'/v1/games/{game_id}/result', token=token)

    def delete(self, game_id, token):
        return self.request('DELETE', f'/v1/games/{game_id}', token=token)

    def health(self):
        return self.request('GET', '/v1/health')


# ---------------------------------------------------------------- the fixture for the runtime
class FixtureBoard:
    """One role-scoped fixture on each server's loopback HTTP listener."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.current = None
        self.deadline = 0.0
        self.offered = self.acknowledged = False

    def publish(self, match_id, role, relay, lifetime=FIXTURE_LIFETIME):
        self.current = dict(match_id=match_id, role=role, control=CONTROL_STOCK, relay=dict(relay))
        self.deadline = self.clock() + lifetime
        self.offered = self.acknowledged = False

    def withdraw(self, match_id=None):
        if self.current and (match_id is None or self.current['match_id'] == match_id):
            self.current = None
            self.acknowledged = False

    def answer(self, have=''):
        if self.clock() >= self.deadline:
            self.withdraw()
        if self.current is None:
            return {'fixture': None}
        if self.offered and have == self.current['match_id']:
            self.acknowledged = True
        self.offered = True
        return {'fixture': {**self.current, 'relay': dict(self.current['relay']),
                            'expires_in': max(1, int(self.deadline - self.clock()))}}

    def taken(self, match_id):
        return bool(self.current and self.current['match_id'] == match_id and self.clock() < self.deadline
                    and self.acknowledged)

    async def wait_taken(self, match_id, stop, timeout):
        deadline = self.clock() + timeout
        while not stop.is_set() and self.clock() < deadline:
            if self.taken(match_id):
                return True
            await asyncio.sleep(0.03)
        return False


class GameControlSession:
    """One control stream and a result correlated with its match and club order."""

    def __init__(self, owner, game, own_team, peer_team, peer_name, *, dd=None, mode=None):
        self.owner, self.game = owner, game
        self.match_id, _, self.role = game
        self.sid = bytes.fromhex(self.match_id)
        names = (owner.name, peer_name)
        teams = (own_team, peer_team)
        if self.role == 'join':
            names, teams = names[::-1], teams[::-1]
        self.names = names
        self.dd = dd
        self.dd_postgame = dd is not None
        self.mode = mode or (DD_CASUAL if dd is not None else MODE)
        self.dd_teams = None
        self.dd_card_ids = ()
        self.season = None      # DD Ranked: the season the search was admitted in
        if dd is not None:
            teams = [dd.teams[side]['id'] for side in ('home', 'away')]
            self.dd_teams = {side: {**dd.teams[side], 'owner_name': name}
                             for side, name in zip(('home', 'away'), names)}
            self.dd_card_ids = dd.own_card_ids
        self.teams = dict(zip(('home', 'away'), teams))
        self.until = time.monotonic() + FIXTURE_LIFETIME
        self.opened = self.closed = False
        self.control_ended = False
        self.release_handle = None
        self.record = None
        self.player_ids = {role: player_word(self.match_id, role) for role in ('host', 'join')}
        # SHOW24_PVP_INNINGS for Online Rated, DD Casual and DD Ranked; an event or Battle Royale sets
        # its own innings and a friend match the innings of its accepted challenge (Matcher.found).
        self.innings = owner.cfg.innings
        self.event = self.event_run = None
        self.br = self.br_run = None
        self.last_progress = None   # time.monotonic() of the session's start, then of its last ScoreInfo
        self.abandoned = None       # time.time() when the match was abandoned (PVP_ABANDON_SECONDS)

    def enter(self):
        self.opened = True
        self.last_progress = time.monotonic()
        self.owner.cfg.abandoned = None     # a new match clears an earlier match's abandoned status
        yield 'olGameSession', game_session(endpoint(VIRTUAL_PEER, H2H_PORT))
        for role, slot, name in zip(('host', 'join'), (HOST_SLOT, JOIN_SLOT), self.names):
            yield 'olGameSessionPlayerAnnounce', player_announce(
                self.sid, slot, self.player_ids[role], ANNOUNCE_PLATFORM, '', name)

    def score(self, body, decode):
        if len(body) > 16 and body[:16] == self.sid:
            self.last_progress = time.monotonic()   # any ScoreInfo of this match, before any check
        if self.abandoned is not None:
            raise ValueError('the match was abandoned; its ScoreInfo is not recorded')
        record = decode_score_info(body, self.sid, decode, build=self.owner.cfg.build,
                                   include_stats=self.mode in STATS_MODES)
        expected_type = 'ARENA' if self.mode in DD_SUBMODES else 'EXHIBITION'
        if (record['game_type'] != expected_type or record['ids'] != self.teams
                or self.mode in DD_SUBMODES and record['sub_mode'] != DD_SUBMODES[self.mode]):
            raise ValueError('ScoreInfo game type or club order differs from the match')
        if record['outcome'] not in END_REASONS:
            return
        game_uuid = str(UUID(record['uuid']))
        if (self.record is not None and self.record['uuid'] != game_uuid
                or record['scheduled'] != self.innings
                or any(not 0 <= record['totals'][side]['runs'] <= 999 for side in self.teams)):
            raise ValueError('invalid ScoreInfo result fields')
        record['uuid'] = game_uuid
        self.record = record

    def stalled(self, now=None):
        """Whether this open match has had no ScoreInfo for PVP_ABANDON_SECONDS. A match with a final
        record has its result and never stalls (its game may wait on the postgame screen)."""
        if (not self.opened or self.closed or self.record is not None or self.abandoned is not None
                or self.last_progress is None):
            return False
        now = time.monotonic() if now is None else now
        return now - self.last_progress >= PVP_ABANDON_SECONDS

    def check_progress(self, now=None):
        """Abandon a stalled match (once); True when this call abandoned it."""
        if not self.stalled(now):
            return False
        self.abandoned = time.time()
        self.owner.control_abandoned(self)
        return True

    def finish(self):
        if not self.control_ended:
            self.control_ended = True
            self.owner.control_closed(self)


class GameControlBoard:
    def __init__(self, bind, port, build):
        self.address = (bind, port)
        self.build = build
        self.matches = {}

    def register(self, session):
        self.matches[session.sid] = session

    def remove(self, session):
        if self.matches.get(session.sid) is session:
            self.matches.pop(session.sid)

    def accept(self, body):
        try:
            request = parse_game_request(body, build=self.build)
        except ValueError:
            return None
        session = self.matches.get(request['session_id'])
        if (request['endpoint'] != self.address or session is None or session.opened
                or session.closed or time.monotonic() >= session.until):
            return None
        return session


def file_hash(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def runtime_data_parts(base, roster_dir, *, roster_hash=None):
    """(base executable sha256, effective roster file hashes) after checking the base executable.
    ``roster_hash(name)`` gives the hash of the file the game is served (a mod-pack overlay or
    stock); without it the stock files under ``roster_dir`` are hashed."""
    executable = Path(base) / 'eboot.bin'
    size, sha256 = BASE_EXECUTABLE
    if not executable.is_file() or executable.stat().st_size != size or file_hash(executable) != sha256:
        raise ValueError('PvP requires the verified CUSA43942 01.00 base executable')
    roster = Path(roster_dir)
    names = ('GAMEDATA.BIN', 'ROSTER.DAT', 'ROSTER_LIVE.DAT', 'PLAYERS.BIN', 'ROSTERS.BIN', 'STATS.BIN')
    if roster_hash is None:
        def roster_hash(name):
            return file_hash(roster / name)
    return sha256, [(name, roster_hash(name)) for name in names]


def runtime_data_hash(base, roster_dir, innings, *, parts=None, roster_hash=None):
    """The runtime data hash of the pairing identity. ``innings`` None gives the hash without the
    innings setting (DD friend queues: a friend match plays its challenge's innings)."""
    sha256, effective = parts if parts is not None else runtime_data_parts(base, roster_dir, roster_hash=roster_hash)
    return hashlib.sha256(json.dumps([sha256, innings, effective]).encode('ascii')).hexdigest()


class Config:
    def __init__(self, service, identity, name, bind, port, ticket, build, innings, tls, on_settled):
        self.service, self.identity, self.name = service, identity, name
        self.bind, self.port, self.ticket = bind, port, ticket
        self.build, self.innings, self.tls, self.on_settled = build, innings, tls, on_settled
        self.poll, self.list_every = SEARCH_HEARTBEAT, SEARCH_LIST
        self.fixture_wait = None     # None: the role-specific wait (FIXTURE_WAIT_JOIN / FIXTURE_WAIT_HOST)
        self.board = FixtureBoard()
        self.game_control = GameControlBoard(bind, port, build)
        self.search_owner = None
        self.settling = set()
        self.stopping = asyncio.Event()     # set by an orderly stop: settlements poll once more and end
        # Set as an orderly stop begins (olserver.stop_service, before the game connections close):
        # pairing calls from then on use the short PAIRING_SHUTDOWN_TIMEOUT.
        self.shutting_down = False
        self.dd_data_hash = None
        # The same data without SHOW24_PVP_INNINGS, for the DD friend queues (set by from_environment
        # and olserver.pvp_configuration; a configuration without it uses dd_data_hash).
        self.friend_data_hash = self.dd_friend_hash = None
        self.dd_freeze = self.dd_restore = self.dd_bind = None
        # DD Ranked Seasons (SHOW24_PVP_DD_RANKED): () -> (season id, frozen snapshot and squad);
        # raises ValueError with the text shown to the player when the squad cannot be used.
        self.ranked_prepare = None
        self.friend = None          # a FriendDesk when friend games are enabled
        self.friend_poll, self.friend_roster_poll = FRIEND_LOBBY_POLL, FRIEND_ROSTER_POLL
        self.friend_heartbeat = FRIEND_IDLE_HEARTBEAT
        self.relay_hosts = ()       # SHOW24_PVP_RELAY_HOSTS: relays allowed besides the service host
        # SHOW24_PVP_DD_EVENTS: an object with prepare() -> {'event': {...}, 'run': n, 'frozen': (snapshot,
        # squad)} and validate_peer(event_id, snapshot), both raising ValueError with a player message.
        self.events = None
        self.events_pending = set()  # (event id, run) of Events results still settling
        # SHOW24_PVP_DD_BR: an object with prepare() -> {'br': {...}, 'run': n, 'frozen': (snapshot, squad)}
        # and validate_peer(br match info, snapshot), both raising ValueError with a player message.
        self.br = None
        self.br_pending = set()      # (rules id, run) of Battle Royale results still settling
        # The last abandoned match ({"state": "abandoned", ...}) for GET /__pvp/match; None when there
        # is none. Set by Matcher.control_abandoned, cleared when the next match session opens.
        self.abandoned = None

    def fixture_wait_for(self, role):
        """How long ``role`` ('host' or 'join') waits for its engine to take the published fixture.
        Tests may set ``fixture_wait`` to one value for every role; the default is role-specific
        (a joiner waits for the host's next heartbeat plus relay setup, FIXTURE_WAIT_JOIN)."""
        if self.fixture_wait is not None:
            return self.fixture_wait
        return FIXTURE_WAIT_HOST if role == 'host' else FIXTURE_WAIT_JOIN

    def identity_for_mode(self, mode, key=None, *, innings=None):
        """The pairing identity of a queue. A friend match lives in a queue only the two
        servers that hold the challenge UUID (``key``) can name, keyed by the innings of that
        challenge (``innings``, 1 to 9): two servers that read other innings from it never pair.
        The friend queues leave SHOW24_PVP_INNINGS out (friends agree on innings in the challenge);
        every other queue keeps it. An Events queue is keyed by the event's rules hash (``key``):
        only copies with the same event definition meet."""
        identity = {**self.identity, 'title': f'{self.identity["title"]}.{mode}'}
        if mode == MODE:
            return identity
        if self.dd_data_hash is not None:
            if mode == DD_CASUAL:
                return {**identity, 'data_hash': self.dd_data_hash}
            if mode == DD_RANKED and self.ranked_prepare is not None:
                # One queue per season, as on Show 23: a search admitted in one season never
                # pairs with another season's.
                if type(key) is not int or not 2000 <= key <= 9999:
                    raise ValueError('DD Ranked search has no season')
                return {**identity, 'data_hash': self.dd_data_hash, 'build': f'{identity["build"]}.season{key}'}
            if mode == DD_EVENTS and self.events is not None and re.fullmatch('[a-f0-9]{64}', key or ''):
                keyed = hashlib.sha256(f'{self.dd_data_hash}:event:{key}'.encode('ascii')).hexdigest()
                return {**identity, 'data_hash': keyed}
            if mode == DD_BR and self.br is not None and re.fullmatch('[a-f0-9]{64}', key or ''):
                # One queue per Battle Royale rules hash: both copies draft and validate by the same rules.
                keyed = hashlib.sha256(f'{self.dd_data_hash}:br:{key}'.encode('ascii')).hexdigest()
                return {**identity, 'data_hash': keyed}
            if self.friend is not None:
                friend_hash = self.dd_friend_hash if self.dd_friend_hash is not None else self.dd_data_hash
                if self.friend.account_mode != '32':
                    scheme = f'{friend_hash}:friend-account:{self.friend.account_mode}'
                    friend_hash = hashlib.sha256(scheme.encode('ascii')).hexdigest()
                if mode == DD_FRIEND_LOBBY and key is None:
                    return {**identity, 'data_hash': friend_hash}
                if (mode == DD_FRIEND and re.fullmatch('[a-f0-9]{32}', key or '') and type(innings) is int
                        and innings in CHALLENGE_OPTION_VALUES[CHALLENGE_INNINGS]):
                    private = hashlib.sha256(f'{friend_hash}:{key}:innings{innings}:match'.encode('ascii')).hexdigest()
                    return {**identity, 'data_hash': private}
        raise ValueError('PvP mode is disabled')

    @classmethod
    def from_environment(cls, env, bind, ticket, user_name, code_files, *, base, roster_dir,
                         build, port=10000, on_settled=None, roster_hash=None):
        service = env.get('SHOW24_PVP_SERVICE', '').strip()
        if not service:
            return None
        if build != '0100':
            raise ValueError('Online Rated currently requires Show 24 01.00')
        service_host_setting(env)       # checks host:port
        host, _, port_text = service.rpartition(':')
        service_port = int(port_text)
        relay_hosts = relay_hosts_setting(env.get('SHOW24_PVP_RELAY_HOSTS'))
        tls = tls_context(env.get('SHOW24_PVP_TLS_CA') or None, env.get('SHOW24_PVP_TLS_PIN') or None)
        if tls is None and not loopback_host(host):
            raise ValueError('a pairing service off this PC requires TLS with a configured CA or pin')
        engine = env.get('SHOW24_PVP_ENGINE')
        if not engine or not Path(engine).is_file():
            raise ValueError('SHOW24_PVP_ENGINE must name the engine executable used by this instance')
        name = env.get('SHOW24_PVP_NAME', user_name)
        if not re.fullmatch(r'[A-Za-z0-9_-]{3,16}', name):
            raise ValueError('SHOW24_PVP_NAME must be 3–16 letters, digits, underscores or hyphens')
        innings_text = env.get('SHOW24_PVP_INNINGS', '9')
        if not re.fullmatch('[1-9]', innings_text):
            raise ValueError('SHOW24_PVP_INNINGS must be from 1 to 9')
        innings = int(innings_text)
        # One pass over the six files: roster_hash may read mod-pack overlays against a size budget.
        parts = runtime_data_parts(base, roster_dir, roster_hash=roster_hash)
        data_hash = runtime_data_hash(base, roster_dir, innings, parts=parts)
        server_hash = hashlib.sha256(''.join(file_hash(path) for path in code_files).encode('ascii')).hexdigest()
        identity = {'title': TITLE, 'version': VERSION, 'build': f'e{file_hash(engine)[:20]}+s{server_hash[:10]}',
                    'data_hash': data_hash}
        config = cls((host, service_port), identity, name, bind, port, ticket, build, innings, tls, on_settled)
        config.relay_hosts = relay_hosts
        config.friend_data_hash = runtime_data_hash(base, roster_dir, None, parts=parts)
        return config

    def web_reply(self, path):
        route, _, query = path.partition('?')
        if route == '/__pvp/status':
            return b'enabled\n'
        if route == '/__pvp/match':
            return dict(self.abandoned) if self.abandoned else {'state': 'none'}
        if route == '/__pvp/fixture':
            have = parse_qs(query, max_num_fields=4).get('have', [''])[0] if query.count('&') < 4 else ''
            return self.board.answer(have)
        return None


def squad_summary(squad):
    """Team name and first starter of a bound DD squad, for the log."""
    team = getattr(squad, 'team', None)
    name = team.get('name') if isinstance(team, dict) else None
    try:
        starter = squad.roster[3][0]['name']
    except (AttributeError, IndexError, KeyError, TypeError):
        starter = '?'
    return f'{(name or "Squad")!r} (first starter {starter!r})'


def retryable(status):
    """A pairing call worth asking again: unanswered (0: a timeout, a refused or dropped connection),
    rate limited (429) or a service error (5xx)."""
    return status in (0, 429) or status >= 500


def malformed(answer):
    """A reply Matcher.call mapped to status 0 because the service answered outside the protocol
    (PairingResponseError: not JSON, not an object, over the size limits). Not a network loss."""
    error = answer.get('error') if isinstance(answer, dict) else None
    return isinstance(error, dict) and error.get('code') == PairingResponseError.__name__


# Background polls (the search, the friend presence and lobby) back off while the pairing service does
# not answer: each round with no answer doubles the wait from POLL_BACKOFF up to the poll's cap, and any
# answer resets it. The search caps lower: a player who joined this copy's game waits in the squad
# exchange (DD_EXCHANGE_WAIT) until the host's heartbeat sees the match.
POLL_BACKOFF, POLL_BACKOFF_MAX, SEARCH_BACKOFF_MAX = 2.0, 15.0, 8.0
# The PollBackoff of the poll round the current task runs (set by Matcher.search and friend_presence in
# their own tasks); Matcher.call notes each status in it.
_POLL_ROUND = contextvars.ContextVar('pairing_poll_round', default=None)


class PollBackoff:
    """Spacing of one background poll while the pairing service does not answer. Matcher.call notes
    every status of the round; delay() ends the round. A round with an answer (any status but the
    retryable ones) resets the backoff; a round with only unanswered calls lengthens it. One log line
    when a streak starts, and one when a streak of two rounds or more ends."""

    def __init__(self, log, what, cap=POLL_BACKOFF_MAX):
        self.log, self.what, self.cap = log, what, cap
        self.streak, self.answered, self.missed = 0, False, None

    def note(self, status, answer=None):
        if retryable(status):
            if self.missed is None:
                error = answer.get('error') if isinstance(answer, dict) else None
                self.missed = (error.get('code') if isinstance(error, dict) else None) or status
        else:
            self.answered = True

    def delay(self, normal):
        """The wait before the next round (``normal`` while the service answers)."""
        answered, missed = self.answered, self.missed
        self.answered, self.missed = False, None
        if answered:
            if self.streak > 1:
                self.log(f'{self.what}: the pairing service answers again after {self.streak} unanswered rounds')
            self.streak = 0
        elif missed is not None:
            self.streak += 1
            if self.streak == 1:
                self.log(f'{self.what}: the pairing service did not answer ({missed}); polling less often '
                         f'until it does')
        if not self.streak:
            return normal
        return max(normal, min(self.cap, POLL_BACKOFF * 2 ** (self.streak - 1)))


class Matcher:
    """Pairing search owned by one main game connection."""

    def __init__(self, config, send, log):
        self.cfg, self.send, self.log = config, send, log
        self.name = config.name
        self.client = PairingClient(*config.service,
                                    source=config.bind if loopback_host(config.service[0]) else None,
                                    tls=config.tls)
        self.task = self.game = self.session = None
        self.stop_search = asyncio.Event()
        self.search_key = None          # the challenge of a DD Friend search; None for other searches
        self.delivered = False
        self.menu_seen = False
        self.arena_menu = ArenaMenuContext() if config.dd_data_hash is not None else None
        self.friend_task = None
        self.friend_stop = asyncio.Event()
        self.events_waiting = []        # players waiting in this copy's Events queue (the leaderboard)
        self.matching = False           # found() runs: the squad exchange, then the match's heartbeat

    async def events_waiting_refresh(self):
        """Read the players waiting in the active event's queue (its open games on the pairing
        service) for the Events leaderboard, which shows them as rows (owner decision 2026-12-06:
        server-only, read-only; the Play button's quick search still joins the oldest). Empty when
        Events are off, the service cannot be read or nobody waits."""
        if self.friend_busy():
            return                      # no list reads during a search or match; the last list stays
        self.events_waiting = []
        info = self.cfg.events.active() if self.cfg.events is not None and hasattr(self.cfg.events, 'active') else None
        if not info:
            return
        try:
            identity = self.cfg.identity_for_mode(DD_EVENTS, info['rules_hash'])
        except ValueError:
            return
        status, answer = await self.call('list_games', identity)
        if status != 200:
            self.log(f'DD Events: the waiting players could not be read ({status})')
            return
        self.events_waiting = events_waiting_rows(answer.get('games'), info['id'], (self.game or (None,))[0])

    def shutting_down(self):
        """An orderly stop began (olserver.stop_service): calls take the short all-in timeout."""
        stopping = getattr(self.cfg, 'stopping', None)
        return bool(getattr(self.cfg, 'shutting_down', False) or stopping is not None and stopping.is_set())

    async def call(self, what, *args):
        client = self.client
        if self.shutting_down():
            client = client.shortened(PAIRING_SHUTDOWN_TIMEOUT)
        try:
            status, answer = await asyncio.to_thread(getattr(client, what), *args)
        except (OSError, http.client.HTTPException) as error:
            status, answer = 0, {'error': {'code': type(error).__name__}}
        poll = _POLL_ROUND.get()
        if poll is not None:
            poll.note(status, answer)
        self.log_connections()
        return status, answer

    def log_connections(self):
        """One line per PAIRING_COUNT_WINDOW in which this copy opened pairing connections."""
        if not isinstance(self.client, PairingClient):
            return
        for opened, resumed in self.client.links.counts():
            self.log(f'pairing service: {opened} new connection{"s" if opened != 1 else ""} in the last minute'
                     + (f' ({resumed} resumed a TLS session)' if self.client.tls is not None else ''))

    @staticmethod
    def poll_delay(normal):
        """The wait before the next round of the current task's background poll."""
        poll = _POLL_ROUND.get()
        return normal if poll is None else poll.delay(normal)

    async def refuse(self, reason):
        empty = bytes(16)
        await self.send('olChallengeMatchResult',
                        match_result(False, 0, (0,) * 5, empty, (), self.descriptor(empty)), reason)

    async def on_request(self, body):
        if (self.cfg.search_owner not in (None, self)
                or self.session and self.session.opened and not self.session.closed):
            await self.refuse('Online Rated already has an active search or match')
            return
        await self.stop(replace=True)
        casual_menu = self.arena_menu is not None and self.arena_menu.take()
        ranked_menu = (self.arena_menu is not None and self.arena_menu.take_ranked()
                       and self.cfg.ranked_prepare is not None)
        event_menu = (self.arena_menu is not None and self.cfg.events is not None
                      and self.arena_menu.event_ready())
        br_menu = (self.arena_menu is not None and getattr(self.cfg, 'br', None) is not None
                   and self.arena_menu.br_ready())
        try:
            req = parse_h2h(body, casual_menu=casual_menu, ranked_menu=ranked_menu, event_menu=event_menu,
                            br_menu=br_menu)
        except ValueError:
            await self.refuse('could not read Online Rated search')
            return
        mode = req['mode']
        if mode == 'unknown' and self.arena_menu is not None:
            # An Arena search this server cannot place yet (Ranked without a fresh squad check,
            # Events without the Events screen, Battle Royale): log its selector so a run pins the bytes.
            self.log(f'Arena search not placed: fixed {req["fixed"].hex()}, tail {req["tail"][:1].hex()}, '
                     f'casual menu {casual_menu}, ranked check {ranked_menu}, events screen {event_menu}, '
                     f'battle royale screen {br_menu}')
        if mode == DD_EVENTS:
            try:
                prepared = self.cfg.events.prepare()
                req.update(event=prepared['event'], event_run=prepared['run'], frozen=prepared['frozen'],
                           event_record=prepared.get('record'))
                if (req['event']['id'], req['event_run']) in self.cfg.events_pending:
                    raise ValueError('Wait for the previous Event result before searching again.')
            except ValueError as error:
                self.log(f'DD Events search refused: {error}')
                await self.refuse(f'DD Events: {error}')
                return
            self.log(f'DD Events search: {req["event"]["id"]} entry {req["event_run"]}, '
                     f'fixed {req["fixed"].hex()}, tail {req["tail"][:1].hex()}, '
                     f'park {search_settings(req)["stadium_id"]}')
        if mode == DD_BR:
            try:
                prepared = self.cfg.br.prepare()
                req.update(br=prepared['br'], br_run=prepared['run'], frozen=prepared['frozen'])
                if (req['br']['id'], req['br_run']) in self.cfg.br_pending:
                    raise ValueError('Wait for the previous Battle Royale result before searching again.')
            except ValueError as error:
                self.log(f'DD Battle Royale search refused: {error}')
                await self.refuse(f'DD Battle Royale: {error}')
                return
            self.log(f'DD Battle Royale search: entry {req["br_run"]}, fixed {req["fixed"].hex()}, '
                     f'tail {req["tail"][:1].hex()}')
        playable = (mode == MODE and self.menu_seen
                    or mode == DD_CASUAL and req['team2'] in DD_STADIUM_IDS
                    or mode in (DD_RANKED, DD_EVENTS, DD_BR))
        if not playable:
            reason = ('DD Casual requires an unlocked stadium' if mode == DD_CASUAL else
                      'Online Rated menu and MLB club selection required')
            await self.refuse(reason)
            return
        if mode == DD_RANKED:
            try:
                req['season'], req['frozen'] = self.cfg.ranked_prepare()
            except ValueError as error:
                self.log(f'DD Ranked search refused: {error}')
                await self.refuse(f'DD Ranked: {error}')
                return
            self.log(f'DD Ranked search: season {req["season"]}, fixed {req["fixed"].hex()}, '
                     f'park lane {req["team2"]}')
        if self.cfg.search_owner not in (None, self):
            await self.refuse('Online Rated already has an active search')
            return
        self.cfg.search_owner, self.search_key = self, None
        self.stop_search.clear()
        await self.send('olChallengeMatchingStatus', bytes(12), f'{MODE_LABEL[mode]} searching')
        self.task = asyncio.create_task(self.search(req))

    async def on_cancel(self):
        if self.arena_menu is not None:
            self.arena_menu.cancel()
        # Stock sends cancel when it accepts Opponent Found. The control session now owns the match.
        if not self.delivered:
            desk = self.friend_desk()
            if desk is not None and desk.use_notes:
                async with desk.lock:
                    engaged = desk.engaged
                    if engaged is not None and engaged['role'] == 'challenger':
                        await self.friend_end_note(desk, engaged, CHAT_WITHDRAW, u32(CHAT_WITHDRAW))
            await self.stop()
            desk = self.friend_desk()
            if desk is not None and desk.engaged is not None and desk.engaged['role'] == 'challenger':
                await self.friend_release()     # a cancelled friend search withdraws the challenge

    async def stop(self, *, replace=False):
        session = self.session
        if session and session.opened and not session.closed:
            return  # The game-control stream now owns the heartbeat and settlement lifetime.
        self.stop_search.set()
        if self.task:
            # Let an in-flight POST finish so its resulting game can be withdrawn.
            await self.task
            self.task = None
        if session and (replace or not session.opened):
            self.cfg.game_control.remove(session)
            self.cfg.board.withdraw(session.match_id)
        self.session = None
        self.delivered = False
        if self.cfg.search_owner is self:
            self.cfg.search_owner = None

    async def pause(self, seconds):
        try:
            await asyncio.wait_for(self.stop_search.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def search(self, req):
        key = (req.get('season') if req['mode'] == DD_RANKED
               else req['event']['rules_hash'] if req['mode'] == DD_EVENTS
               else req['br']['rules_hash'] if req['mode'] == DD_BR else req.get('friend_key'))
        unreadable = req['mode'] == DD_FRIEND and req.get('friend_innings') is None
        identity = None if unreadable else self.cfg.identity_for_mode(req['mode'], key,
                                                                      innings=req.get('friend_innings'))
        label = MODE_LABEL[req['mode']]
        settings = search_settings(req)
        deadline = time.monotonic() + SEARCH_LIFETIME
        poll = _POLL_ROUND.set(PollBackoff(self.log, f'{label} search', SEARCH_BACKOFF_MAX))
        unanswered_join = False
        try:
            if unreadable:
                # This game's own challenge has settings this version cannot read, so it has no
                # innings to key a match queue with; the invited server refuses it with a note.
                # Wait for that answer (it stops this search) as a search would, then end.
                self.log(f'{label}: own challenge settings cannot be read; waiting for the answer')
                await self.pause(SEARCH_LIFETIME)
            while not self.stop_search.is_set() and time.monotonic() < deadline:
                status, answer = await self.call('join_quick', identity, self.name, settings)
                if status == 200:
                    await self.joined(req, answer)
                    return
                if status == 0 and not malformed(answer) and not unanswered_join:
                    # The join may have reached the service with its answer lost. The service names
                    # neither the game nor its token anywhere else, so that game cannot be found or
                    # released; its host waits for this copy until its own exchange or rendezvous
                    # times out. The search goes on (docs/pvp-24.md, "Unanswered joins").
                    unanswered_join = True
                    self.log(f'{label}: a quick join got no answer; it may have taken a game this copy '
                             'cannot see (logged once per search)')
                if status == 404 and not self.stop_search.is_set():
                    status, answer = await self.call('create', identity, settings, self.name)
                    if status == 201:
                        game_id = self.set_game(answer, 'host')
                        relay = relay_of(answer, game_id, 'host')
                        older = await self.wait_as_host(req, identity, relay, answer, deadline)
                        if older is None:
                            break
                        status, _ = await self.call('delete', game_id, self.game[1])
                        if status not in (200, 404):
                            break
                        self.game = None
                        if not self.stop_search.is_set():
                            status, answer = await self.join_older(identity, older, settings, label)
                            if status == 200:
                                await self.joined(req, answer)
                                return
                await self.pause(self.poll_delay(self.cfg.poll))
            if not self.delivered and not self.stop_search.is_set():
                await self.refuse(f'{label} search ended before a match was available')
        except (KeyError, ValueError, TypeError, OSError) as error:
            self.log(f'{label} search stopped ({error})')
            if not self.delivered and not self.stop_search.is_set():
                try:
                    await self.refuse(f'{label} pairing is unavailable')
                except OSError:
                    pass
        finally:
            if not self.delivered:
                if self.game:
                    self.cfg.board.withdraw(self.game[0])
                    await self.call('delete', self.game[0], self.game[1])
                if self.cfg.search_owner is self:
                    self.cfg.search_owner = None
            self.game = None
            desk = self.friend_desk()
            if (req['mode'] == DD_FRIEND and desk is not None and desk.engaged is not None
                    and desk.engaged['uuid'] == req['friend_key']):
                await self.friend_release()
            _POLL_ROUND.reset(poll)

    async def join_older(self, identity, older, settings, label):
        """Join the older waiting game ``older`` (wait_as_host found it). An unanswered join may still
        have reached the service, so before joining anything else this copy reads the open games:
        while ``older`` is still listed the join did not land and it is asked once more (a join that
        did land leaves the game matched and unlisted, so the second can never match a second game);
        a game no longer listed may be held by this copy without its token, and the search goes on."""
        status, answer = await self.call('join_game', identity, older, self.name, settings)
        if status != 0 or malformed(answer) or self.stop_search.is_set():
            return status, answer
        listed, games = await self.call('list_games', identity)
        open_ids = ({g.get('game_id') for g in games['games'] if isinstance(g, dict)}
                    if listed == 200 and isinstance(games.get('games'), list) else None)
        if open_ids is None:
            self.log(f'{label}: a join of {older[:8]} got no answer and the open games could not be read')
            return status, answer
        if older not in open_ids:
            self.log(f'{label}: a join of {older[:8]} got no answer and that game is no longer open; '
                     'it may be held by this copy')
            return status, answer
        if self.stop_search.is_set():
            return status, answer
        return await self.call('join_game', identity, older, self.name, settings)

    def set_game(self, answer, role):
        game_id, token = answer['game_id'], answer[f'{role}_token']
        if (not isinstance(game_id, str) or not re.fullmatch('[a-f0-9]{32}', game_id)
                or not isinstance(token, str) or not token or len(token) > 2048):
            raise ValueError('invalid pairing session')
        self.game = (game_id, token, role)
        return game_id

    async def wait_as_host(self, req, identity, relay, created, deadline):
        game_id, token, _ = self.game
        next_list = time.monotonic() + self.cfg.list_every
        while not self.stop_search.is_set() and time.monotonic() < deadline:
            await self.pause(self.poll_delay(self.cfg.poll))
            if self.stop_search.is_set():
                return
            status, answer = await self.call('heartbeat', game_id, token)
            if status in (401, 403, 404):
                return
            if answer.get('state') == 'matched':
                await self.found(req, answer.get('peer_name'), answer.get('peer_settings'), relay, created)
                return
            if time.monotonic() >= next_list:
                older = await self.older_game(game_id, identity)
                if older is not None:
                    return older
                next_list = time.monotonic() + self.cfg.list_every

    async def older_game(self, mine, identity):
        status, answer = await self.call('list_games', identity)
        if status != 200 or not isinstance(answer.get('games'), list):
            return None
        games = [(g['age'], g['game_id']) for g in answer['games'] if isinstance(g, dict)
                 and type(g.get('age')) is int and isinstance(g.get('game_id'), str)
                 and re.fullmatch('[a-f0-9]{32}', g['game_id'])]
        if len(games) < 2 or not any(game_id == mine for _, game_id in games):
            return None
        _, survivor = min(games, key=lambda item: (-item[0], item[1]))
        return survivor if survivor != mine else None

    async def joined(self, req, answer):
        game_id = self.set_game(answer, 'join')
        await self.found(req, answer.get('host_name'), answer.get('settings'),
                         relay_of(answer, game_id, 'join'), answer)

    def descriptor(self, sid):
        return descriptor(endpoint(self.cfg.bind, self.cfg.port), sid, self.cfg.ticket(self.name),
                          build=self.cfg.build)

    def participant_ids(self, mode):
        """{role: (row id, announced word)}. A friend match keeps the ids the two games already
        hold for each other from the challenge (the lobby shows the opponent by that id);
        every other match uses pseudonyms of the pairing game."""
        game_id, _, role = self.game
        ids = {r: (pseudonym(game_id, r), player_word(game_id, r)) for r in ('host', 'join')}
        desk = self.friend_desk()
        engaged = desk.engaged if desk is not None and mode == DD_FRIEND else None
        if engaged is not None:
            peer_role = 'join' if role == 'host' else 'host'
            ids = {role: (desk.account, desk.account & 0xffffffff),
                   peer_role: (engaged['peer'], engaged['peer'] & 0xffffffff)}
        return ids

    async def exchange_dd_squads(self, peer_role, stadium_id, ids, req=None):
        game_id, token, role = self.game
        peer_word, own_word = ids[peer_role][1], ids[role][1]
        if not peer_word or not own_word or peer_word == own_word:
            raise ValueError('DD participant keys are unusable')
        # Ranked freezes its squad when the search is admitted (Show 23) and Events freeze the registered
        # event squad at admission; the other DD modes freeze the active squad at pairing.
        event = req.get('event') if req is not None and req['mode'] == DD_EVENTS else None
        br = req.get('br') if req is not None and req['mode'] == DD_BR else None
        frozen = req.get('frozen') if req is not None and req['mode'] in (DD_RANKED, DD_EVENTS, DD_BR) else None
        snapshot, own = frozen if frozen is not None else self.cfg.dd_freeze()
        # Every call here may be asked again: the service keeps the first upload of a side and answers
        # an identical one "stored" again (a different one is refused 409), a ready mark is a set
        # member, and reading the peer's squad changes nothing. Only an unanswered call, a rate limit
        # or a service error is asked again (retryable); any other refusal, a reply outside the
        # protocol and a peer squad this copy refuses end the match as before.
        now = time.monotonic()
        deadline, beat = now + DD_EXCHANGE_WAIT, now + DD_EXCHANGE_HEARTBEAT
        stored, match, misses = False, None, 0

        async def ask(what, failure, valid):
            """One exchange call: its answer, None to ask again, or ValueError."""
            nonlocal misses
            status, answer = await self.call(what, game_id, token, *((snapshot,) if what == 'put_squad' else ()))
            if retryable(status) and not malformed(answer):
                misses += 1
                if misses == 1:
                    error = answer.get('error')
                    code = error.get('code') if isinstance(error, dict) else None
                    self.log(f'DD squad exchange: {what} got no usable answer ({code or status}); asking again')
                return None
            if status != 200 or not valid(answer):
                raise ValueError(f'{failure} ({status})')
            misses = 0
            return answer

        while not self.stop_search.is_set() and time.monotonic() < deadline:
            if time.monotonic() >= beat:
                # Keep the pairing game alive while the exchange runs long.
                status, _ = await self.call('heartbeat', game_id, token)
                if status in (401, 403, 404):
                    raise ValueError(f'DD peer left during the squad exchange ({status})')
                beat = time.monotonic() + DD_EXCHANGE_HEARTBEAT
            answer = True
            if not stored:
                answer = await ask('put_squad', 'DD squad upload failed', lambda a: a.get('stored') is True)
                stored = answer is not None
            if stored and match is None and answer is not None:
                answer = await ask('peer_squad', 'DD squad download failed', lambda a: 'peer_squad' in a)
                if answer is not None and answer['peer_squad'] is not None:
                    if event is not None:
                        # Both copies hold the same event rules (the queue is keyed by them): the peer's
                        # squad must satisfy them here too, or this copy refuses the match.
                        self.cfg.events.validate_peer(event['id'], answer['peer_squad'])
                    if br is not None:
                        # The same rules on both copies (the queue is keyed by them): the peer's drafted
                        # squad must be a valid draft of them, without captains or parallel levels.
                        self.cfg.br.validate_peer(br, answer['peer_squad'])
                    peer = self.cfg.dd_restore(answer['peer_squad'])
                    match = self.cfg.dd_bind(own, peer, role, peer_word, stadium_id)
                    self.log(f'DD squads bound: own {squad_summary(own)}, peer {squad_summary(peer)}')
                    if answer['peer_squad'].get('view_sha256') == snapshot.get('view_sha256'):
                        # Both copies started from one DD save (the lan01 kits did): each side still
                        # plays its own squad, they are just the same squad.
                        self.log('DD squads are identical on both sides: the two copies share one DD save')
            if match is not None and answer is not None and not self.stop_search.is_set():
                answer = await ask('ready_squad', 'DD squad readiness failed',
                                   lambda a: type(a.get('peer_ready')) is bool)
                if answer is not None and answer['peer_ready']:
                    return match
            if not stored:          # the upload got no usable answer: sent again with the backoff
                wait = min(DD_EXCHANGE_RETRY_MAX, DD_EXCHANGE_RETRY * 2 ** (misses - 1))
            else:                   # waiting on the peer's squad or ready mark
                wait = DD_EXCHANGE_POLL_MISSED if misses else DD_EXCHANGE_POLL
            await self.pause(wait)
        if not self.stop_search.is_set():
            raise ValueError('timed out waiting for both DD squads')

    async def found(self, req, peer_name, peer_settings, relay, answer):
        if self.stop_search.is_set():
            return
        self.matching = True
        try:
            await self.found_match(req, peer_name, peer_settings, relay, answer)
        finally:
            self.matching = False

    async def found_match(self, req, peer_name, peer_settings, relay, answer):
        game_id, token, role = self.game
        mode = req['mode']
        label = MODE_LABEL[mode]
        peer = peer_from_settings(peer_settings, mode)
        if peer is None or not isinstance(peer_name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{3,16}', peer_name):
            raise ValueError(f'pairing did not return usable {label} team or player information')
        if relay is None:
            raise ValueError('pairing did not return a relay')
        host = await asyncio.to_thread(relay_address, relay['host'], relay['service'], self.cfg.service[0],
                                       self.cfg.relay_hosts, relay_resolver(relay['port'], time.monotonic() + 3))
        if self.stop_search.is_set():
            return
        if host is None or loopback_host(peer_ipv4(relay['service'])) != loopback_host(host):
            raise ValueError('pairing did not return a usable IPv4 relay (the service host or SHOW24_PVP_RELAY_HOSTS)')
        peer_role = 'join' if role == 'host' else 'host'
        ids = self.participant_ids(mode)
        dd = None
        if mode in DD_SUBMODES:
            park = search_settings(req)['stadium_id'] if role == 'host' else peer_settings['stadium_id']
            if mode == DD_EVENTS:
                if peer_settings.get('event') != req['event']['id']:
                    raise ValueError('the DD Events peer plays another event')
                event_park = req['event'].get('stadium_id')
                if event_park is not None and peer_settings['stadium_id'] != event_park:
                    raise ValueError('the DD Events peer plays at another park')
            if mode == DD_BR and peer_settings.get('br') != req['br']['id']:
                raise ValueError('the DD Battle Royale peer plays other rules')
            dd = await self.exchange_dd_squads(peer_role, park, ids, req)
            if self.stop_search.is_set():
                return
        self.cfg.board.publish(game_id, role, {key: relay[key] for key in ('port', 'credential')} | {'host': host})
        self.log(f'{label} fixture {game_id[:8]} published as {role}')
        if not await self.cfg.board.wait_taken(game_id, self.stop_search, self.cfg.fixture_wait_for(role)):
            if not self.stop_search.is_set():
                raise ValueError(f'runtime did not acknowledge the {label} fixture')
            return
        if dd is not None:
            # Asked again for DD_CONFIRM_WAIT while it gets no usable answer (retryable).
            until, wait = time.monotonic() + DD_CONFIRM_WAIT, DD_EXCHANGE_RETRY
            while True:
                status, confirmed = await self.call('heartbeat', game_id, token)
                if (self.stop_search.is_set() or not retryable(status) or malformed(confirmed)
                        or time.monotonic() + wait >= until):
                    break
                await self.pause(wait)
                wait = min(DD_EXCHANGE_RETRY_MAX, wait * 2)
            if self.stop_search.is_set():
                return
            if status != 200 or confirmed.get('state') != 'matched':
                raise ValueError('DD peer left before the control session')
        team, pitcher, settings = peer
        session = GameControlSession(self, self.game, req['team'], team, peer_name, dd=dd, mode=mode)
        session.season = req.get('season')
        if mode == DD_EVENTS:
            session.event, session.event_run = req['event'], req['event_run']
            session.innings = req['event']['innings']
        if mode == DD_BR:
            session.br, session.br_run = req['br'], req['br_run']
            session.innings = req['br']['innings']
        if mode == DD_FRIEND:
            session.innings = req['friend_innings']     # the accepted challenge's, checked in on_invite
        session.player_ids = {r: word for r, (_, word) in ids.items()}
        row = opponent_row(ids[peer_role][0], team, pitcher, peer_name, settings)
        body = match_result(True, ids['host'][0], (0,) * 5, session.sid, (row,),
                            self.descriptor(session.sid))
        self.cfg.game_control.register(session)
        self.session = session
        self.delivered = True
        desk = self.friend_desk()
        engaged = desk.engaged if desk is not None and mode == DD_FRIEND else None
        if engaged is not None and desk.use_notes:
            desk.remember_met(engaged.get('listed_name'), engaged.get('friend_id'))
        if engaged is not None and engaged['role'] == 'challenger' and not engaged['accepted']:
            if desk.use_notes:
                async with desk.lock:
                    if desk.engaged is engaged:
                        await self.friend_read_notes(desk, engaged)
            if desk.engaged is engaged and not engaged['accepted']:
                engaged['accepted'] = True      # the invited game joined the private queue
                await self.friend_note(engaged, CHAT_ACCEPT, f'DD Friend: {engaged["peer_name"]} accepted')
        await self.send('olChallengeMatchResult', body, f'{label} opponent found')
        if engaged is not None and desk.engaged is engaged:
            if desk.use_notes and engaged['role'] == 'invitee':
                self.friend_retire(desk, engaged)  # leave the acceptance for the challenger to read
            else:
                await self.friend_release()
        interval = answer.get('heartbeat_interval')
        interval = min(20, interval) if type(interval) in (int, float) and 0 < interval else 20
        while not self.stop_search.is_set() and not session.closed:
            await self.pause(interval)
            if self.stop_search.is_set() or session.closed:
                break
            status, _ = await self.call('heartbeat', game_id, token)
            if not session.opened and (time.monotonic() >= session.until or status in (401, 403, 404)):
                self.cfg.game_control.remove(session)
                self.cfg.board.withdraw(game_id)
                self.session = None
                if self.cfg.search_owner is self:
                    self.cfg.search_owner = None
                if dd is not None and status == 200:
                    await self.call('delete', game_id, token)
                break
            if status in (401, 403, 404):
                break

    # ------------------------------------------------------------ friend games
    def friend_desk(self):
        desk = self.cfg.friend
        return desk if desk is not None and desk.owner is self else None

    def friend_seen(self):
        """The main connection is in Diamond Dynasty: list this player and watch for challenges."""
        desk = self.cfg.friend
        if desk is None or self.friend_task is not None or desk.owner is not None:
            return
        desk.owner = self
        self.friend_stop.clear()
        self.friend_task = asyncio.create_task(self.friend_presence(desk))

    def friend_busy(self):
        """A search, squad exchange or match runs on this copy: background polls quieten."""
        session = self.session
        return self.cfg.search_owner is not None or bool(session and not session.closed)

    def friend_signal_due(self, engaged):
        """Whether a step of the challenge's signalling game asks the service now: every round, but
        once this copy found its match (the squad exchange, then the match) only every
        FRIEND_BUSY_HEARTBEAT. The match's own calls then tell when the other copy leaves."""
        if not self.matching:
            return True
        now = time.monotonic()
        if now - engaged.get('quiet_at', -FRIEND_BUSY_HEARTBEAT) < FRIEND_BUSY_HEARTBEAT:
            return False
        engaged['quiet_at'] = now
        return True

    async def friend_wait(self, seconds):
        try:
            await asyncio.wait_for(self.friend_stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def friend_presence(self, desk):
        identity = self.cfg.identity_for_mode(DD_FRIEND_LOBBY)
        # This task's poll rounds (presence or lobby heartbeat, list, notes) back off while unanswered.
        poll = _POLL_ROUND.set(PollBackoff(self.log, 'DD Friend ' + ('presence' if desk.use_notes else 'lobby')))
        try:
            while not self.friend_stop.is_set():
                try:
                    async with desk.lock:
                        if desk.use_notes:
                            await self.friend_presence_step(desk, identity)
                        else:
                            await self.friend_step(desk, identity)
                except (KeyError, ValueError, TypeError) as error:
                    self.log(f'DD Friend presence step failed ({type(error).__name__}: {error})')
                except (OSError, AttributeError, RuntimeError):
                    break                       # the game connection is gone
                await self.friend_wait(self.poll_delay(min(1.0, self.cfg.friend_poll) if desk.engaged
                                                       else self.cfg.friend_poll))
        finally:
            await self.friend_release()
            if desk.lobby is not None:
                await self.call('delete', *desk.lobby)
            if desk.presence is not None:
                await self.call('delete_presence', *desk.presence)
            for game in tuple(desk.retiring):
                await self.call('delete', *game)
            desk.retiring.clear()
            desk.presence = None
            desk.listed_at = 0.0
            desk.lobby, desk.rows, desk.owner = None, {}, None
            _POLL_ROUND.reset(poll)

    @staticmethod
    def pairing_game(answer, role):
        game_id, token = answer.get('game_id'), answer.get(f'{role}_token')
        if (not isinstance(game_id, str) or not PAIRING_ID.fullmatch(game_id)
                or not isinstance(token, str) or not token or len(token) > 2048):
            raise ValueError('invalid pairing session')
        return game_id, token

    async def friend_step(self, desk, identity):
        engaged = desk.engaged
        if engaged is not None and self.friend_signal_due(engaged):
            await self.friend_engaged_step(desk, engaged)
        if self.friend_stop.is_set():
            return
        await self.friend_update_list(desk)
        waiting_for_answer = desk.engaged is not None and desk.engaged['role'] == 'invitee'
        if desk.lobby is None:
            if self.friend_busy() or waiting_for_answer:
                return
            status, answer = await self.call('create', identity, {'v': 1, 'mode': 'lobby', 'id': desk.friend_id},
                                             self.name)
            if status == 201:
                desk.lobby = self.pairing_game(answer, 'host')
                desk.lobby_beat_at = time.monotonic()
                self.log(f'DD Friend: listed as {self.name} ({desk.lobby[0][:8]})')
            return
        if self.friend_busy():
            await self.call('delete', *desk.lobby)
            desk.lobby = None
            return
        now = time.monotonic()
        if now - desk.lobby_beat_at < self.cfg.friend_heartbeat:
            return                      # in menus every FRIEND_IDLE_HEARTBEAT (FRIEND_LOBBY_POLL)
        desk.lobby_beat_at = now
        status, answer = await self.call('heartbeat', *desk.lobby)
        if retryable(status):
            desk.lobby_beat_at = 0.0    # unanswered: asked again next round, with the poll backoff
        if status in (401, 403, 404):
            desk.lobby = None
        elif status == 200 and answer.get('state') == 'matched':
            await self.friend_incoming(desk, answer)

    async def friend_incoming(self, desk, answer):
        """Another server joined this player's lobby game: its settings carry the challenge."""
        game, desk.lobby = desk.lobby, None
        parsed = challenge_from_settings(answer.get('peer_settings'))
        peer_name = answer.get('peer_name')
        out = None
        if (parsed is not None and isinstance(peer_name, str) and PLAYER_NAME.fullmatch(peer_name)
                and desk.engaged is None and parsed[0] != desk.friend_id):
            sender = friend_account(parsed[0], desk.account_base)
            listed = desk.rows.get(sender)
            if sender == desk.account or (listed is not None and listed['friend_id'] != parsed[0]):
                self.log(f'DD Friend: account id collision with {peer_name}')
            else:
                try:
                    out, challenge = deliver_challenge(parsed[1], peer_name, sender, desk.account, desk.platform,
                                                       local_account=desk.login_account, local_name=self.name)
                except ValueError as error:
                    self.log(f'DD Friend: unreadable challenge from {peer_name} ({error})')
        if out is None:
            await self.call('delete', *game)
            return
        desk.engaged = dict(role='invitee', game=game, peer=sender, peer_name=peer_name,
                            uuid=challenge['uuid'].hex(), accepted=False,
                            innings=challenge_innings(challenge['rest']),   # of the rebuilt, validated challenge
                            until=time.monotonic() + FRIEND_ENGAGED_LIFETIME)
        self.log(f'DD Friend: challenge {desk.engaged["uuid"][:8]} from {peer_name}, class '
                 f'{challenge["kind_class"]}, game kind {challenge["game_kind"]}, {len(out)} bytes')
        if changes := challenge_option_changes(challenge['rest']):
            self.log(f'DD Friend: challenge from {peer_name} with other settings: {changes}')
        await self.send('olChatMessage', chat_message(sender, LOCAL_ACCOUNT_ID, CHAT_CHALLENGE, out),
                        f'DD Friend challenge from {peer_name}')

    async def friend_note(self, engaged, case, what, payload=None):
        target = self.cfg.friend.login_account
        await self.send('olChatMessage', chat_message(engaged['peer'], target, case,
                                                     u32(case) if payload is None else payload), what)

    async def friend_engaged_step(self, desk, engaged):
        if time.monotonic() >= engaged['until']:
            await self.friend_release()
            return
        status, _ = await self.call('heartbeat', *engaged['game'])
        gone = status in (401, 403, 404)
        if desk.engaged is not engaged or engaged['accepted'] or not gone:
            return
        # The other server deleted the lobby game (or it lapsed): the challenge is over.
        desk.engaged = None
        if engaged['role'] == 'invitee':
            await self.friend_note(engaged, CHAT_WITHDRAW, 'DD Friend: challenge withdrawn')
        else:
            await self.friend_note(engaged, CHAT_REFUSE, f'DD Friend: {engaged["peer_name"]} declined')
            self.friend_stop_search(engaged)    # the challenger's game was already waiting for the match

    def friend_stop_search(self, engaged):
        """End the search of this challenge. The player may meanwhile search in another mode or play a
        match with the challenge still open; those go on."""
        if (self.cfg.search_owner is self and not self.delivered
                and self.search_key is not None and self.search_key == engaged['uuid']):
            self.stop_search.set()

    async def friend_release(self, *, snub=False):
        """End the challenge and release the pairing game carrying it. ``snub`` (a knock whose
        challenge window ran out, or whose challenge could not be read) also ignores the sender for
        a while and has the service decline its source. Nothing else snubs (2026-12-06 v5 review
        #5): not this player's own actions (challenging someone else, cancelling), not the sender's
        honest ones (withdrawing, or its signalling game ending), since a dismissal blocks a whole
        source address and an honest friend may share it."""
        desk = self.friend_desk()
        if desk is None or desk.engaged is None:
            return
        engaged, desk.engaged = desk.engaged, None
        if snub and engaged['role'] == 'invitee' and engaged.get('knock') and engaged['uuid'] is None:
            self.friend_snub(desk, engaged)
            self.friend_decline(desk, engaged['knock'])
        await self.call('delete', *engaged['game'])

    async def friend_refresh(self):
        """Refresh the list returned to the game at sign-in and on updates."""
        self.friend_seen()
        desk = self.friend_desk()
        if desk is None or self.friend_busy() and desk.listed_at:
            return                      # a search or match keeps the last list (friend_update_list too)
        async with desk.lock:
            await self.friend_list(desk)

    async def friend_update_list(self, desk):
        if not self.friend_busy() and time.monotonic() - desk.listed_at >= self.cfg.friend_roster_poll:
            before = friend_list_shown(desk.rows)
            if await self.friend_list(desk) and friend_list_shown(desk.rows) != before:
                # The game keeps the list it read at sign-in; this makes it ask again.
                await self.send('olPushNotificationMessage', push_notification(PUSH_FRIENDS_CHANGED),
                                f'DD Friend: {len(desk.rows)} listed, list changed')

    async def friend_list(self, desk):
        identity = self.cfg.identity_for_mode(DD_FRIEND_LOBBY)
        if desk.use_notes:
            status, answer = await self.call('list_presence', identity, *((True,) if desk.statuses else ()))
            if status != 200:
                if status == 404 and not desk.unsupported:
                    # Fail closed: an older service needs the explicit legacy setting.
                    desk.unsupported = True
                    self.log('DD Friend: the pairing service has no presence list; friend play stays off '
                             '(SHOW24_PVP_FRIEND_SIGNAL=legacy selects the older lobby games)')
                return False
            rows = presence_rows(answer.get('players'), desk.friend_id, desk.account_base, desk.met)
            names = Counter(name_key(row['listed_name']) for row in rows.values())
            for row in rows.values():
                key = name_key(row['listed_name'])
                if row.get('new_tag') and (key, row['friend_id']) not in desk.met_warned:
                    desk.met_warned.add((key, row['friend_id']))
                    self.log(f'DD Friend: {row["listed_name"]} is listed under another tag than the player of that '
                             f'name met before; shown as {row["name"]}')
                desk.seen.pop(key, None)
                if names[key] == 1 and not row.get('new_tag'):
                    desk.seen[key] = row['friend_id']
            while len(desk.seen) > FRIEND_MET_LIMIT:
                desk.seen.pop(next(iter(desk.seen)))
        else:
            status, answer = await self.call('list_games', identity)
            if status != 200:
                return False
            rows = friend_rows(answer.get('games'), desk.friend_id, desk.account_base)
        engaged = desk.engaged
        if engaged is not None and engaged['peer'] in desk.rows:
            rows.setdefault(engaged['peer'], desk.rows[engaged['peer']])   # a challenged player stays listed
        desk.rows, desk.listed_at = rows, time.monotonic()
        return True

    async def friend_register(self, desk, identity):
        if desk.presence is None and desk.tag_key is not None:
            status, answer = await self.call('create_presence', identity, self.name, desk.tag_key)
            if status == 201:
                presence = self.pairing_game({'game_id': answer.get('presence_id'),
                                              'host_token': answer.get('token')}, 'host')
                if answer.get('tag') != desk.friend_id:
                    # The service must list this player under the tag its key proves.
                    self.log('DD Friend: the pairing service did not confirm this player\'s tag')
                    await self.call('delete_presence', *presence)
                    return
                # A new presence is listed as available: its first heartbeat is due one interval later.
                desk.presence = presence
                desk.beat_at = time.monotonic()
                desk.beat_status = PRESENCE_AVAILABLE if answer.get('status') == PRESENCE_AVAILABLE else None
                statuses = answer.get('status') in (PRESENCE_AVAILABLE, PRESENCE_IN_GAME)
                if statuses != desk.statuses:
                    desk.statuses = statuses
                    if statuses:
                        self.log('DD Friend: the pairing service keeps presence statuses; this player stays '
                                 'listed as in a game while it searches or plays')
                self.log(f'DD Friend: present as {self.name} ({desk.presence[0][:8]})')

    async def friend_presence_step(self, desk, identity):
        now = time.monotonic()
        for game, until in list(desk.retiring.items()):
            if now >= until:
                del desk.retiring[game]
                await self.call('delete', *game)
        if desk.engaged is not None and self.friend_signal_due(desk.engaged):
            await self.friend_notes_step(desk, desk.engaged)
        if self.friend_stop.is_set():
            return
        busy = self.friend_busy()
        if busy and (desk.presence is None or not desk.statuses):
            # A service without statuses: the presence pauses while the player searches or plays.
            if desk.presence is not None:
                presence, desk.presence = desk.presence, None
                await self.call('delete_presence', *presence)
            return
        if not busy:
            await self.friend_update_list(desk)
            if desk.presence is None:
                await self.friend_register(desk, identity)
                return
        # With statuses the presence stays listed while busy ("In a game" on friends' lists); the
        # service then refuses knocks to it, and this server takes none (below). The heartbeat goes out
        # when the status changes or (in menus) knocks wait to be dismissed, and otherwise every
        # FRIEND_BUSY_HEARTBEAT while busy and every FRIEND_IDLE_HEARTBEAT in menus (cfg.friend_heartbeat).
        extra = ((PRESENCE_IN_GAME if busy else PRESENCE_AVAILABLE),) if desk.statuses else ()
        status_now = (extra or (None,))[0]
        interval = FRIEND_BUSY_HEARTBEAT if busy else self.cfg.friend_heartbeat
        news = desk.beat_status != status_now or (bool(desk.dismiss) and not busy)
        if not news and now - desk.beat_at < interval:
            return
        desk.beat_at, desk.beat_status = now, status_now
        dismiss, desk.dismiss = desk.dismiss[:FRIEND_DISMISS_LIMIT], desk.dismiss[FRIEND_DISMISS_LIMIT:]
        status, answer = await self.call('heartbeat_presence', *desk.presence, dismiss, *extra)
        if retryable(status) and not busy:
            desk.beat_at = 0.0          # unanswered in menus: asked again next round, with the poll backoff
        if status in (401, 403, 404):
            desk.presence = None
        elif status == 400 and extra:
            # A service that announced statuses but refuses them: back to pausing the presence.
            desk.statuses = False
            self.log('DD Friend: the pairing service refused a presence status; the presence pauses while busy')
        elif status not in (200, 400) and dismiss:
            desk.dismiss = (dismiss + desk.dismiss)[:FRIEND_SNUB_LIMIT]    # try again next time
        knocks = answer.get('knocks')
        if (status == 200 and desk.engaged is None and not self.friend_busy()
                and isinstance(knocks, list)):
            for knock in knocks[:5]:
                if await self.friend_take_knock(desk, identity, knock):
                    break

    async def friend_take_knock(self, desk, identity, knock):
        """Join the signalling game of a knock. The knock only holds this player's one invitation
        slot for FRIEND_FIRST_NOTE_WAIT seconds unless a valid challenge arrives; the game then
        shows it under the sender's authenticated tag and its player accepts or refuses it."""
        if not isinstance(knock, dict):
            return False
        tag, sender, code, game_id = (knock.get(key) for key in ('tag', 'from', 'code', 'game_id'))
        if not isinstance(game_id, str) or not PAIRING_ID.fullmatch(game_id):
            return False
        if (not isinstance(tag, str) or not FRIEND_ID.fullmatch(tag)
                or not isinstance(sender, str) or not PAIRING_ID.fullmatch(sender)
                or not isinstance(code, str) or not FRIEND_CODE.fullmatch(code)):
            return self.friend_decline(desk, game_id)
        block = knock.get('block')
        block = f'block:{block}' if isinstance(block, str) and FRIEND_ID.fullmatch(block) else None
        now = time.monotonic()
        desk.snubbed = {who: until for who, until in desk.snubbed.items() if until > now}
        # A snubbed network declines only the tags with game-less knocks of their own in the window
        # (v8 review N1): an honest neighbour behind the same CGNAT address or /48 keeps its knocks.
        if (tag in desk.snubbed or sender in desk.snubbed
                or (block in desk.snubbed and self.friend_own_strikes(desk, tag, now))):
            return self.friend_decline(desk, game_id)
        # The tag is the fingerprint of a key only its player holds (the service derives it), so it
        # names the sender. A sender this list shows keeps its listed name; one not listed right
        # now (its presence pauses while its own game searches) needs a valid name of its own.
        account = friend_account(tag, desk.account_base)
        row = desk.rows.get(account)
        if row is None:
            # Not listed now. Its name must not be one a listed player (another tag) shows.
            name = knock.get('name')
            if (account in (desk.account, desk.login_account) or not isinstance(name, str)
                    or not PRESENCE_NAME.fullmatch(name) or not name.strip()
                    or any(name_key(name) == name_key(listed.get('listed_name', listed['name'])) for listed in desk.rows.values()
                           if listed.get('friend_id') != tag)):
                return self.friend_decline(desk, game_id)
            # Not listed: shown with its digits (v6 combined review N2), so the name alone cannot pass
            # for a player who is offline or searching right now, unless this run's list showed the
            # name for this tag alone or a friend game was played with it under this tag.
            row = dict(listed_name=name, friend_id=tag, account=account, mark=knock.get('mark'))
            vouched = tag in (desk.met.get(name_key(name)), desk.seen.get(name_key(name)))
            row['name'] = name if vouched else f'{name}#{friend_mark(row)}'
            if desk.met.get(name_key(name)) not in (None, tag):
                self.log(f'DD Friend: a knock from {name} under another tag than the player of that name met '
                         f'before; shown as {row["name"]}')
        elif row['friend_id'] != tag:
            return self.friend_decline(desk, game_id)
        status, answer = await self.call('join_friend_game', identity, code, self.name)
        if status != 200:
            return False            # missed (the game went away): not declined
        game = self.pairing_game(answer, 'join')
        if answer.get('game_id') != game_id:
            await self.call('delete', *game)
            return self.friend_decline(desk, game_id)
        desk.engaged = dict(role='invitee', game=game, peer=row['account'], peer_name=row['name'],
                            listed_name=row.get('listed_name', row['name']),
                            friend_id=tag, presence_id=sender, block=block, knock=game_id, uuid=None, innings=None,
                            accepted=False, cursor=0, matched=False, until=now + FRIEND_JOIN_CONFIRM)
        return True

    @staticmethod
    def friend_decline(desk, game_id):
        """Refuse a knock: the next presence heartbeat dismisses it, so the service frees the slot
        and refuses its source's knocks to this player for a while (whatever key it uses)."""
        if game_id not in desk.dismiss:
            desk.dismiss = (desk.dismiss + [game_id])[-FRIEND_SNUB_LIMIT:]
        return False

    def friend_snub(self, desk, engaged, *, network=True):
        """Ignore further knocks from a sender whose knock brought no valid challenge: its tag and
        presence, and with ``network`` its network (which then declines only tags with strikes of
        their own, see friend_take_knock)."""
        until = time.monotonic() + FRIEND_SNUB
        for who in (engaged.get('friend_id'), engaged.get('presence_id'),
                    engaged.get('block') if network else None):
            if who:
                desk.snubbed[who] = until
        while len(desk.snubbed) > FRIEND_SNUB_LIMIT:
            desk.snubbed.pop(next(iter(desk.snubbed)))

    @staticmethod
    def friend_own_strikes(desk, tag, now):
        """Game-less knocks of this tag itself within FRIEND_STRIKE_WINDOW."""
        return sum(now - at < FRIEND_STRIKE_WINDOW for at in desk.strikes.get(tag, ()))

    def friend_strike(self, desk, engaged, why, *, network=True):
        """Count a knock that ended without a game: withdrawn, its signalling game ended, or refused
        (for its settings, or by this player). Every strike counts against the sender's tag; with
        ``network`` it also counts against the sender's network (the knock's ``block`` from the
        service, v7 review F1), so a new presence or key from the same network keeps that count.
        Refusals by this player and umpire values inside their old range count per tag only (v8
        review N1/N2): they say nothing about the network. The FRIEND_STRIKES-th strike of a tag
        within FRIEND_STRIKE_WINDOW seconds snubs that tag and presence; the FRIEND_STRIKES-th of a
        network snubs the network as well, which then declines only its tags that have strikes of
        their own (so each fresh key from it gets one knock, and an honest neighbour behind the same
        address or /48 is not snubbed by another sender's strikes). Either declines the knock at the
        service, which then refuses that source's knocks to this player for a while."""
        tag, knock = engaged.get('friend_id'), engaged.get('knock')
        if engaged.get('role') != 'invitee' or engaged.get('accepted') or not tag or not knock:
            return
        now = time.monotonic()

        def count(key):
            times = [at for at in desk.strikes.pop(key, ()) if now - at < FRIEND_STRIKE_WINDOW] + [now]
            desk.strikes[key] = times
            return len(times)
        own = count(tag)
        block = engaged.get('block') if network else None
        shared = count(block) if block else 0
        while len(desk.strikes) > FRIEND_SNUB_LIMIT:
            desk.strikes.pop(next(iter(desk.strikes)))
        if own < FRIEND_STRIKES and shared < FRIEND_STRIKES:
            return
        self.friend_snub(desk, engaged, network=shared >= FRIEND_STRIKES)
        self.friend_decline(desk, knock)
        if shared >= FRIEND_STRIKES:
            self.log(f'DD Friend: knocks from the network of {engaged.get("peer_name")} ended without a game '
                     f'{shared} times in {FRIEND_STRIKE_WINDOW // 60} minutes (last: {why}); its knocks, and '
                     'those of its other players with game-less knocks of their own, are declined for a while')
        else:
            self.log(f'DD Friend: knocks from {engaged.get("peer_name")} ended without a game {own} times in '
                     f'{FRIEND_STRIKE_WINDOW // 60} minutes (last: {why}); its knocks are declined for a while')

    async def friend_post_note(self, engaged, case, payload):
        note = encode_friend_note(case, payload)
        if note is None:
            return False
        status, _ = await self.call('post_note', *engaged['game'], note)
        return status == 200

    async def friend_end_note(self, desk, engaged, case, payload):
        # Keep a successfully posted terminal note readable until the recipient deletes the game.
        if await self.friend_post_note(engaged, case, payload):
            self.friend_retire(desk, engaged)
        elif desk.engaged is engaged:
            await self.friend_release()

    def friend_retire(self, desk, engaged):
        if desk.engaged is engaged:
            desk.engaged = None
        desk.retiring[engaged['game']] = time.monotonic() + FRIEND_REPLY_GRACE

    async def friend_notes_step(self, desk, engaged):
        status, answer = await self.call('heartbeat', *engaged['game'])
        if desk.engaged is not engaged:
            return
        gone = status in (401, 403, 404)
        if time.monotonic() >= engaged['until'] or gone:
            # A window that ran out snubs a sender whose knock brought no challenge; a signalling
            # game that ended (its sender withdrew or moved on) counts as a strike (N4).
            if gone:
                self.friend_strike(desk, engaged, 'its game ended')
            await self.friend_release(snub=not gone)
            if not engaged['accepted']:
                if engaged['role'] == 'challenger':
                    self.friend_stop_search(engaged)
                    # No answer from the other player (its knock was never taken, its server ended the
                    # signalling game, or the time ran out): "unavailable", never "rejected", which only
                    # the other player's own refusal sends (owner decision 2026-12-06; was case 3 once
                    # the knock had been taken).
                    await self.friend_note(engaged, CHAT_UNAVAILABLE, 'DD Friend: invitation expired or ended')
                elif engaged['uuid'] is not None:
                    await self.friend_note(engaged, CHAT_WITHDRAW, 'DD Friend: invitation expired or ended')
            return
        if status != 200 or answer.get('state') != 'matched':
            return
        if not engaged.get('matched', True):
            engaged['matched'] = True
            if engaged['role'] == 'invitee':
                if engaged['uuid'] is None:     # the challenge window starts now
                    engaged['until'] = time.monotonic() + FRIEND_FIRST_NOTE_WAIT
            else:                               # the knock was taken: the invited player decides
                engaged['until'] = time.monotonic() + FRIEND_KNOCK_LIFETIME
        note = engaged.get('outgoing')
        if note is not None:
            posted, _ = await self.call('post_note', *engaged['game'], note)
            if posted == 200:
                engaged['outgoing'] = None
        count = answer.get('peer_notes')
        if type(count) is not int or count <= engaged['cursor']:
            return
        await self.friend_read_notes(desk, engaged)

    async def friend_read_notes(self, desk, engaged):
        status, answer = await self.call('get_notes', *engaged['game'], engaged['cursor'])
        notes = answer.get('notes')
        if status != 200 or not isinstance(notes, list):
            return
        for row in notes[:32]:
            if desk.engaged is not engaged:
                return
            seq = row.get('seq') if isinstance(row, dict) else None
            if type(seq) is not int or not engaged['cursor'] < seq <= 32:
                continue
            engaged['cursor'] = seq
            note = decode_friend_note(row.get('note'))
            if note is not None:
                await self.friend_receive_note(desk, engaged, *note)

    async def friend_receive_note(self, desk, engaged, case, payload):
        if engaged['role'] == 'invitee':
            if case == CHAT_CHALLENGE and engaged['uuid'] is None:
                try:
                    out, challenge = deliver_challenge(payload, engaged['peer_name'], engaged['peer'],
                                                       desk.account, desk.platform, local_account=desk.login_account,
                                                       local_name=self.name)
                except ChallengeRefused as error:
                    # Readable, but another game setting: tell the challenger why, then refuse. An
                    # umpire value inside the old range counts against this tag only (v8 review N2);
                    # any other refused value is a strike against the sender's network as well.
                    umpire = error.umpire_only
                    self.log(f'DD Friend: challenge from {engaged["peer_name"]} refused ({error}); '
                             'the challenger is told why' + (', counted for this player only' if umpire
                                                            else ', counted as a knock without a game'))
                    self.friend_strike(desk, engaged, 'refused for its settings', network=not umpire)
                    await self.friend_post_note(engaged, CHAT_REFUSE, u32(CHAT_REFUSE) + bytes(
                        [REFUSE_REASON_UMPIRE if umpire else REFUSE_REASON_SETTINGS]))
                    # The refusal itself is "unavailable" (case 8), not "rejected" (case 3): this server
                    # refused, not its player (owner decision 2026-12-06). A v9 challenger forwards case 8
                    # as it is; the reason note above still names the setting in its log.
                    await self.friend_end_note(desk, engaged, CHAT_UNAVAILABLE, u32(CHAT_UNAVAILABLE))
                    return
                except ValueError as error:
                    self.log(f'DD Friend: unreadable challenge from {engaged["peer_name"]} ({error})')
                    await self.friend_release(snub=True)    # snubs and declines the sender
                    return
                engaged['uuid'] = challenge['uuid'].hex()
                engaged['innings'] = challenge_innings(challenge['rest'])     # of the rebuilt, validated challenge
                engaged['until'] = time.monotonic() + FRIEND_KNOCK_LIFETIME   # the player decides now
                if changes := challenge_option_changes(challenge['rest']):
                    self.log(f'DD Friend: challenge from {engaged["peer_name"]} with other settings: {changes}')
                await self.friend_note(engaged, case, 'DD Friend: challenge via note', out)
            elif case == CHAT_WITHDRAW and (reply := reply_payload(case, payload)) is not None:
                self.friend_strike(desk, engaged, 'withdrawn')
                if engaged['uuid'] is not None:
                    await self.friend_note(engaged, case, 'DD Friend: withdrawn via note', reply)
                self.friend_stop_search(engaged)
                await self.friend_release()
            return
        if (case == CHAT_REFUSE and len(payload) == 5 and payload[:4] == u32(CHAT_REFUSE)
                and not engaged['accepted']):
            # The refusal's reason note, posted just before the refusal (a server without it ignores
            # a payload that is not the 4-byte reply). Only a known reason byte is logged, as local text.
            if (reason := REFUSE_REASONS.get(payload[4])) is not None:
                self.log(f'DD Friend: the server of {engaged["peer_name"]} refused the challenge for {reason}')
                engaged['server_refused'] = True
            return
        reply = reply_payload(case, payload)
        if engaged['accepted'] or reply is None or case not in (CHAT_REVIEW, CHAT_ACCEPT, *CHAT_INVITEE_END):
            return
        if case == CHAT_REFUSE and engaged.get('server_refused'):
            # A refusal by the other server, not its player (owner decision 2026-12-06): the game shows
            # "unavailable" rather than "rejected your challenge". A v9 server sends its settings
            # refusal as case 3 after the reason note; a v10 server sends case 8 itself.
            case, reply = CHAT_UNAVAILABLE, u32(CHAT_UNAVAILABLE)
        if case == CHAT_ACCEPT:
            engaged['accepted'] = True
            desk.remember_met(engaged.get('listed_name'), engaged.get('friend_id'))
        elif case in CHAT_INVITEE_END:
            self.friend_stop_search(engaged)
        await self.friend_note(engaged, case, f'DD Friend: reply {case} via note', reply)
        if case in CHAT_INVITEE_END:
            await self.friend_release()

    async def on_chat(self, body):
        try:
            chat = parse_chat(body)
        except ValueError as error:
            self.log(f'olChatMessage could not be read ({error})')
            return
        self.log(f'olChatMessage tag {chat["tag"]:#x} to {chat["target"]}, {len(chat["payload"])} bytes: '
                 f'{chat["payload"][:384].hex()}')
        desk = self.friend_desk()
        if desk is None or chat['from_channel'] or chat['to_channel']:
            return
        async with desk.lock:
            await self.friend_chat(desk, chat)

    def friend_check_game_name(self, desk, payload):
        """The game writes its own player name into the challenge header. That is the runtime's
        user name (BB_USER_NAME), which the game's own lobby card shows; the other player sees the
        pairing name (SHOW24_PVP_NAME). Say once when they differ (lan01: "PLAYER")."""
        try:
            shown = _Reader(parse_challenge(payload)['name']).string()
        except ValueError:
            return
        if shown != self.name and not desk.name_warned:
            desk.name_warned = True
            self.log(f'DD Friend: this game calls its player {shown!r}, the other player sees {self.name!r}; '
                     f'start the runtime with BB_USER_NAME={self.name} (olserver.py friend-runtime-env)')

    async def friend_chat(self, desk, chat):
        case, engaged = chat['case'], desk.engaged
        if case == CHAT_CHALLENGE:
            self.friend_check_game_name(desk, chat['payload'])
            self.log(f'DD Friend: own challenge settings: {challenge_settings_text(chat["payload"])}')
            if desk.use_notes:
                await self.friend_challenge_notes(desk, chat)
            else:
                await self.friend_challenge(desk, chat)
        elif engaged is None or chat['target'] != engaged['peer'] or engaged['accepted']:
            return
        elif desk.use_notes:
            payload = chat['payload']
            if engaged['role'] == 'invitee' and engaged['uuid'] and len(payload) == 4:
                if case == CHAT_ACCEPT:
                    engaged['accepted'] = True
                    await self.friend_post_note(engaged, case, payload)
                elif case == CHAT_REVIEW:
                    await self.friend_post_note(engaged, case, payload)
                elif case in CHAT_INVITEE_END:
                    if case == CHAT_REFUSE:
                        self.friend_strike(desk, engaged, 'refused by this player', network=False)
                    await self.friend_end_note(desk, engaged, case, payload)
            elif engaged['role'] == 'challenger' and case == CHAT_WITHDRAW and len(payload) == 4:
                await self.friend_end_note(desk, engaged, case, payload)
        elif engaged['role'] == 'invitee' and case == CHAT_ACCEPT:
            # Nothing to announce: the challenger's game is already waiting in the private queue
            # (it searches right after it sends the challenge) and this game's search joins it.
            engaged['accepted'] = True
            self.log(f'DD Friend: accepted {engaged["uuid"][:8]}')
        elif engaged['role'] == 'invitee' and case in (CHAT_REFUSE, CHAT_OTHER, CHAT_FULL, CHAT_UNAVAILABLE):
            await self.friend_release()
        elif engaged['role'] == 'challenger' and case == CHAT_WITHDRAW:
            await self.friend_release()

    async def friend_challenge(self, desk, chat):
        """The game challenges a listed player: join that player's lobby game with the challenge."""
        target = chat['target']
        await self.friend_release()
        row, challenge, settings = desk.rows.get(target), None, None
        try:
            challenge = parse_challenge(chat['payload'])
            settings = challenge_settings(chat['payload'], desk.friend_id)
        except ValueError as error:
            self.log(f'DD Friend: challenge could not be read ({error})')
        status = 0
        if row is not None and challenge is not None and settings is not None:
            self.log(f'DD Friend: challenge {challenge["uuid"].hex()[:8]} to {row["name"]}, class '
                     f'{challenge["kind_class"]}, game kind {challenge["game_kind"]}, flag {challenge["flag"]}')
            status, answer = await self.call('join_game', self.cfg.identity_for_mode(DD_FRIEND_LOBBY),
                                             row['game_id'], self.name, settings)
        if status == 200:
            try:
                game = self.pairing_game(answer, 'join')
            except ValueError:
                status = 0
        if status != 200:
            self.log(f'DD Friend: the challenge could not be delivered ({status}'
                     f'{"" if row else ", player not listed"}{"" if settings or not challenge else ", too large"})')
            await self.send('olChatMessage', chat_message(target, LOCAL_ACCOUNT_ID, CHAT_UNAVAILABLE,
                                                          u32(CHAT_UNAVAILABLE)), 'DD Friend: player unavailable')
            return
        desk.engaged = dict(role='challenger', game=game, peer=row['account'], peer_name=row['name'],
                            uuid=challenge['uuid'].hex(), accepted=False,
                            innings=challenge_innings(challenge['rest']),   # this game's own settings
                            until=time.monotonic() + FRIEND_ENGAGED_LIFETIME)

    async def friend_challenge_notes(self, desk, chat):
        target = chat['target']
        await self.friend_release()
        row = desk.rows.get(target)
        if row is not None:
            try:
                challenge = parse_challenge(chat['payload'])
            except ValueError:
                challenge = None
            note = encode_friend_note(CHAT_CHALLENGE, chat['payload'])
            if row.get('busy'):
                # Listed as in a game: ask the service again (the list may be a few seconds old).
                await self.friend_list(desk)
                row = desk.rows.get(target)
                if row is not None and row.get('busy'):
                    self.log(f'DD Friend: {row["name"]} is in a game; the challenge is answered unavailable')
                    row = None
            if (row is not None and challenge is not None and challenge['game_kind'] == FRIEND_GAME_KIND
                    and note is not None):
                identity = self.cfg.identity_for_mode(DD_FRIEND_LOBBY)
                await self.friend_register(desk, identity)
                if desk.presence is not None:
                    status, answer = await self.call('create_friend_game', identity, self.name)
                    if status == 201:
                        game = self.pairing_game(answer, 'host')
                        code = answer.get('code')
                        if isinstance(code, str) and FRIEND_CODE.fullmatch(code):
                            status, answer = await self.call('knock', row['presence_id'], desk.presence, game, code)
                            if status == 200 and answer.get('delivered') is True:
                                desk.engaged = dict(role='challenger', game=game, peer=target, peer_name=row['name'],
                                                    listed_name=row.get('listed_name', row['name']),
                                                    friend_id=row['friend_id'],
                                                    uuid=challenge['uuid'].hex(), accepted=False, cursor=0,
                                                    outgoing=note, matched=False,
                                                    innings=challenge_innings(challenge['rest']),
                                                    until=time.monotonic() + FRIEND_KNOCK_ANSWER)
                                return
                            error = answer.get('error') if isinstance(answer, dict) else None
                            if status == 409 and isinstance(error, dict) and error.get('code') == 'presence_busy':
                                self.log(f'DD Friend: {row["name"]} is in a game; the challenge is answered '
                                         'unavailable')
                        await self.call('delete', *game)
        await self.friend_note({'peer': target}, CHAT_UNAVAILABLE, 'DD Friend: player unavailable')

    async def on_invite(self, body):
        """olChallengeRequestMatchInvite. The challenger's game sends it right after its challenge
        (live: 85 ms later) and waits; the invited game sends it when its player accepts, and
        sends nothing else (live, run3)."""
        if (self.cfg.search_owner not in (None, self)
                or self.session and self.session.opened and not self.session.closed):
            await self.refuse('a search or match is already active')
            # The game sent its challenge just before this search. Without the search nobody can play
            # it, so take the challenge back instead of leaving it open beside a later match.
            desk = self.friend_desk()
            if desk is not None:
                async with desk.lock:
                    engaged = desk.engaged
                    if engaged is not None and engaged['role'] == 'challenger' and not engaged['accepted']:
                        await self.friend_release()
            return
        await self.stop(replace=True)
        try:
            req = parse_h2h(body, invite=True)
        except ValueError as error:
            self.log(f'invite search could not be read ({error}): {body[:512].hex()}')
            await self.refuse('could not read the friend search')
            return
        self.log(f'invite search: ids {req["ids"][0]:#x} {req["ids"][1]:#x}, key {req["key"]}, fixed '
                 f'{req["fixed"].hex()}, tail {req["tail"][:1].hex()}, mode {req["mode"]}')
        desk = self.friend_desk()
        engaged = desk.engaged if desk is not None else None
        if (req['mode'] != DD_FRIEND or engaged is None or not engaged['uuid']
                or req['key'] not in (engaged['uuid'], UUID(bytes_le=bytes.fromhex(engaged['uuid'])).hex)):
            await self.refuse('no DD friend challenge for this search')
            return
        innings = engaged.get('innings')
        if engaged['role'] == 'invitee' and innings is None:
            # Never expected: an accepted challenge passed challenge_options when it was delivered.
            await self.refuse('the DD friend challenge has no innings this version can read')
            return
        req['friend_key'] = engaged['uuid']
        # The innings the match expects on both sides (search, found): the invited server's come from
        # the challenge it validated, the challenger's from its own game. None only for a challenger
        # whose own settings this version cannot read; the invited server refuses that challenge.
        req['friend_innings'] = innings
        if engaged['role'] == 'invitee' and not engaged['accepted']:
            engaged['accepted'] = True          # live: accepting is this search, with no chat message
            self.log(f'DD Friend: accepted {engaged["uuid"][:8]}')
            if desk.use_notes:
                desk.remember_met(engaged.get('listed_name'), engaged.get('friend_id'))
                await self.friend_post_note(engaged, CHAT_ACCEPT, u32(CHAT_ACCEPT))
        self.cfg.search_owner, self.search_key = self, req['friend_key']
        self.stop_search.clear()
        await self.send('olChallengeMatchingStatus', bytes(12), f'{MODE_LABEL[DD_FRIEND]} joining')
        self.task = asyncio.create_task(self.search(req))

    async def close(self):
        """The connection ended."""
        self.friend_stop.set()
        if self.friend_task is not None:
            await self.friend_task
            self.friend_task = None
        await self.stop()

    def control_closed(self, session):
        # Stock can keep its stream open through a long end-of-game presentation.
        # Start the grace when it closes, keeping the match and its heartbeat alive
        # while sending our result immediately.
        report = result_report(session.record, side_of(session.role))
        if report and report['reason'] == 'finished' and not self.shutting_down():
            session.release_handle = asyncio.get_running_loop().call_later(
                POSTGAME_LINGER, self.release_control, session)
        else:
            self.release_control(session)
        task = asyncio.create_task(self.settle(session))
        self.cfg.settling.add(task)
        task.add_done_callback(self.cfg.settling.discard)
        task.add_done_callback(lambda _task: self.release_control(session))
        event = getattr(session, 'event', None)
        if event is not None:
            entry = (event['id'], session.event_run)
            self.cfg.events_pending.add(entry)
            task.add_done_callback(lambda _task: self.cfg.events_pending.discard(entry))
        br = getattr(session, 'br', None)
        if br is not None:
            br_entry = (br['id'], session.br_run)
            self.cfg.br_pending.add(br_entry)
            task.add_done_callback(lambda _task: self.cfg.br_pending.discard(br_entry))

    def release_control(self, session):
        if session.closed:
            return
        session.closed = True
        if session.release_handle is not None:
            session.release_handle.cancel()
            session.release_handle = None
        self.cfg.game_control.remove(session)
        if session.dd is not None:
            self.cfg.board.withdraw(session.match_id)
            session.dd = None
        if self.cfg.search_owner is self and self.session is session:
            self.cfg.search_owner = None
        self.stop_search.set()

    def control_abandoned(self, session):
        """An open match had no ScoreInfo for PVP_ABANDON_SECONDS (GameControlSession.check_progress):
        log it and show it to the launcher. Its settlement records nothing (settle)."""
        label = MODE_LABEL[session.mode]
        self.cfg.abandoned = {'state': 'abandoned', 'mode': session.mode, 'label': label,
                              'match': session.match_id[:8], 'since': int(session.abandoned),
                              'message': PVP_ABANDONED_MESSAGE}
        self.log(f'{label} match {session.match_id[:8]} abandoned: no game result for '
                 f'{PVP_ABANDON_SECONDS / 60:g} min; nothing recorded')

    async def settle_pause(self, seconds):
        """Wait between settlement polls; True when an orderly stop began meanwhile."""
        stopping = getattr(self.cfg, 'stopping', None)
        if stopping is None:
            await asyncio.sleep(seconds)
            return False
        try:
            await asyncio.wait_for(stopping.wait(), timeout=seconds)
        except TimeoutError:
            return False
        return True

    async def settle(self, session):
        match_id, token, role = session.game
        side = side_of(role)
        record = session.record
        report = result_report(record, side)
        label = MODE_LABEL[session.mode]
        if getattr(session, 'abandoned', None) is not None:
            # Abandoned (no ScoreInfo for PVP_ABANDON_SECONDS): no report, settlement, pay or record.
            self.log(f'{label} result {match_id[:8]}: match abandoned, nothing recorded')
            return
        if report_winner(report) is None:
            # Only this server's own result can change its player's record or progression.
            self.log(f'{label} result {match_id[:8]}: no local final result, nothing recorded')
            return
        settlement = {}
        unreported = True       # no answer yet: the service may not know this result
        for attempt in range(3):
            status, answer = await self.call('report_result', match_id, token, report)
            unreported = retryable(status)
            if status == 200:
                settlement = clean_settlement(answer.get('settlement'))
                break
            if not unreported:
                break
            if attempt < 2:
                await asyncio.sleep(SETTLE_POLL)
        seen = None

        def ready(settlement):
            nonlocal seen
            state = (settlement.get('status'), settlement.get('final') is True, settlement.get('winner'))
            if state != seen:
                seen = state
                self.log(f'{label} result {match_id[:8]}: pairing settlement {state[0] or "unknown"}'
                         f'{" (final)" if state[1] else ""}{", winner " + state[2] if state[2] else ""}')
            return ((state[1] and state[0] in ('agreed', 'disputed'))
                    or (state[0] == 'single' and single_result_ready(settlement)))

        async def poll():
            nonlocal settlement, unreported
            if unreported:
                # Both copies wait for this report, so send it until the service answers. It keeps the
                # first one: 409 means that an earlier try arrived and only its answer was lost.
                code, answer = await self.call('report_result', match_id, token, report)
                unreported = retryable(code)
                if code in (200, 409):
                    self.log(f'{label} result {match_id[:8]}: reported after the connection came back')
            else:
                code, answer = await self.call('settlement_status', match_id, token)
            update = clean_settlement(answer.get('settlement'))
            if code == 200 and update:
                settlement = update
            return code

        deadline = time.monotonic() + SETTLE_WAIT
        delay = SETTLE_POLL
        stopped = getattr(self.cfg, 'stopping', None) is not None and self.cfg.stopping.is_set()
        while not ready(settlement):
            if stopped or time.monotonic() >= deadline:
                break
            stopped = await self.settle_pause(delay)
            delay = min(SETTLE_POLL_MAX, delay * SETTLE_BACKOFF)
            if stopped:
                break
            if await poll() in (401, 403, 404, 405):
                ready(settlement)
                break
        else:
            self.settled(session, report, settlement)
            return
        if stopped and not ready(settlement):
            # An orderly stop: a last short look, so an agreement that just arrived still counts.
            for attempt in range(SETTLE_STOP_POLLS):
                if await poll() in (401, 403, 404, 405):
                    break
                if ready(settlement):
                    self.settled(session, report, settlement)
                    return
                if attempt + 1 < SETTLE_STOP_POLLS:
                    await asyncio.sleep(SETTLE_POLL)
        if session.mode in PAID_MODES and record['outcome'] == 'FINISHED':
            # A friend or casual game this copy saw finish still pays like a game against the CPU when the
            # peer never confirms it; the match is recorded as unconfirmed.
            self.settled(session, report, settlement)
        else:
            self.log(f'{label} result {match_id[:8]}: no final settlement '
                     f'{"before the stop" if stopped else "in time"}, nothing recorded')

    def settled(self, session, report, settlement):
        match_id, _, role = session.game
        side = side_of(role)
        label = MODE_LABEL[session.mode]
        outcome, local = corroborate(settlement, session.record, side)
        if outcome in ('disputed', 'unconfirmed'):
            self.log(f'{label} result {match_id[:8]} {outcome} by the pairing service; this copy saw a {local}'
                     + (' and pays it from the local score' if session.mode in PAID_MODES
                        and session.record['outcome'] == 'FINISHED' else ''))
        if self.cfg.on_settled is None:
            return
        view = dict(match_id=match_id, side=side, role=role, mode=session.mode, report=report,
                    settlement=settlement, outcome=outcome, local_outcome=local, summary=session.record)
        if session.mode in STATS_MODES:
            # Settlement checks ownership, including each edition in the frozen BR draft.
            view.update(card_ids=session.dd_card_ids, teams=getattr(session, 'dd_teams', None))
        if session.mode == DD_RANKED:
            # The queued fixture owns the season even if settlement spans a rollover (Show 23).
            view['season'] = session.season
        event = getattr(session, 'event', None)
        if event is not None:
            view.update(event_id=event['id'], event_run=session.event_run, event_rules=event['rules_hash'])
        br = getattr(session, 'br', None)
        if br is not None:
            view.update(br_id=br['id'], br_run=session.br_run, br_rules=br['rules_hash'])
        try:
            self.cfg.on_settled(view)
        except Exception as error:
            self.log(f'{label} result {match_id[:8]} could not be saved ({type(error).__name__})')
