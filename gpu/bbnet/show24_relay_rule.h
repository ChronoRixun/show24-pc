// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 24 head-to-head through the pairing service's relay (relay protocol 3, see
// tools/pvp-service/pvp_service/protocol.py and relay_client.py in the notes repository): the wire
// format and the per-session state as pure functions (no sockets, no clock, no randomness of its
// own), so that a self-test can check them (tests/test_show24_pvp.cpp). show24_relay.cpp runs
// the tunnel with them.
//
// Handshake (big-endian integers; one type byte first):
//   client -> relay  0x00 HELLO      version | game_id(16) | role(1) | attempt(8) | tag(16)
//   relay -> client  0x14 CHALLENGE  version | cookie(24) | tag(16)
//   client -> relay  0x04 PROVE      version | game_id(16) | role(1) | cookie(24) | nonce(8) | proof(16)
//   relay -> client  0x13 REJECTED   version
// Session (keys per direction derived from the relay key, the cookie and the nonce):
//   0x01 DATA seq(4) | payload | tag(8); 0x02 KEEPALIVE, 0x03 BYE (client); 0x10 WAITING,
//   0x11 READY, 0x12 CLOSED (relay): seq(4) | tag(8)
// The relay credential the pairing service hands out is 64 base64url characters: version(1) |
// role(1) | game_id(16) | relay key(30). The relay key never leaves this process.
#pragma once

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <initializer_list>
#include <optional>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace Show24Relay {

using Bytes = std::vector<uint8_t>;

inline constexpr uint8_t ProtocolVersion = 3;
inline constexpr uint8_t MsgHello = 0x00, MsgData = 0x01, MsgKeepalive = 0x02, MsgBye = 0x03,
                         MsgProve = 0x04;
inline constexpr uint8_t StatusWaiting = 0x10, StatusReady = 0x11, StatusClosed = 0x12,
                         StatusRejected = 0x13, MsgChallenge = 0x14;
inline constexpr size_t MaxPayload = 1400;
inline constexpr size_t GameIdBytes = 16, CookieBytes = 24, HandshakeTagBytes = 16,
                        NonceBytes = 8, ProofBytes = 16, SeqBytes = 4, TagBytes = 8;
inline constexpr size_t KeyBytes = 30;
inline constexpr size_t ClaimBytes = 1 + GameIdBytes + 1;
inline constexpr size_t HelloSize = 1 + ClaimBytes + NonceBytes + HandshakeTagBytes;      // 43
inline constexpr size_t ChallengeSize = 2 + CookieBytes + HandshakeTagBytes;              // 42
inline constexpr size_t ProveSize = 1 + ClaimBytes + CookieBytes + NonceBytes + ProofBytes; // 67
inline constexpr size_t SessionOverhead = 1 + SeqBytes + TagBytes;                         // 13
inline constexpr uint32_t MaxSeq = 0xffffffffu;
inline constexpr uint32_t ReplayWindow = 64;

// ------------------------------------------------------------------ SHA-256 and HMAC (FIPS 180-4)
struct Sha256 {
    uint32_t h[8] = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                     0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
    uint8_t block[64]{};
    size_t used = 0;
    uint64_t total = 0;

    static uint32_t Rot(uint32_t x, int n) {
        return (x >> n) | (x << (32 - n));
    }
    void Compress() {
        static constexpr uint32_t K[64] = {
            0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
            0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
            0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
            0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
            0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
            0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
            0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
            0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
            0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
            0xc67178f2};
        uint32_t w[64];
        for (int i = 0; i < 16; ++i) {
            w[i] = uint32_t(block[i * 4]) << 24 | uint32_t(block[i * 4 + 1]) << 16 |
                   uint32_t(block[i * 4 + 2]) << 8 | uint32_t(block[i * 4 + 3]);
        }
        for (int i = 16; i < 64; ++i) {
            const uint32_t s0 = Rot(w[i - 15], 7) ^ Rot(w[i - 15], 18) ^ (w[i - 15] >> 3);
            const uint32_t s1 = Rot(w[i - 2], 17) ^ Rot(w[i - 2], 19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16] + s0 + w[i - 7] + s1;
        }
        uint32_t a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
        for (int i = 0; i < 64; ++i) {
            const uint32_t t1 = k + (Rot(e, 6) ^ Rot(e, 11) ^ Rot(e, 25)) + ((e & f) ^ (~e & g)) +
                                K[i] + w[i];
            const uint32_t t2 = (Rot(a, 2) ^ Rot(a, 13) ^ Rot(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));
            k = g;
            g = f;
            f = e;
            e = d + t1;
            d = c;
            c = b;
            b = a;
            a = t1 + t2;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d;
        h[4] += e; h[5] += f; h[6] += g; h[7] += k;
    }
    void Update(const uint8_t* data, size_t size) {
        total += size;
        while (size > 0) {
            const size_t take = std::min(size, 64 - used);
            std::memcpy(block + used, data, take);
            used += take;
            data += take;
            size -= take;
            if (used == 64) {
                Compress();
                used = 0;
            }
        }
    }
    std::array<uint8_t, 32> Final() {
        const uint64_t bits = total * 8;
        const uint8_t one = 0x80;
        Update(&one, 1);
        const uint8_t zero = 0;
        while (used != 56) {
            Update(&zero, 1);
        }
        uint8_t length[8];
        for (int i = 0; i < 8; ++i) {
            length[i] = uint8_t(bits >> (56 - 8 * i));
        }
        Update(length, 8);
        std::array<uint8_t, 32> out{};
        for (int i = 0; i < 8; ++i) {
            out[i * 4] = uint8_t(h[i] >> 24);
            out[i * 4 + 1] = uint8_t(h[i] >> 16);
            out[i * 4 + 2] = uint8_t(h[i] >> 8);
            out[i * 4 + 3] = uint8_t(h[i]);
        }
        return out;
    }
};

// HMAC-SHA256 of the concatenation of `parts`.
inline std::array<uint8_t, 32> Hmac(const uint8_t* key, size_t key_size,
                                    std::initializer_list<std::pair<const uint8_t*, size_t>> parts) {
    uint8_t k[64]{};
    if (key_size > 64) {
        Sha256 s;
        s.Update(key, key_size);
        const auto d = s.Final();
        std::memcpy(k, d.data(), d.size());
    } else {
        std::memcpy(k, key, key_size);
    }
    uint8_t ipad[64], opad[64];
    for (int i = 0; i < 64; ++i) {
        ipad[i] = k[i] ^ 0x36;
        opad[i] = k[i] ^ 0x5c;
    }
    Sha256 inner;
    inner.Update(ipad, 64);
    for (const auto& [data, size] : parts) {
        inner.Update(data, size);
    }
    const auto inner_digest = inner.Final();
    Sha256 outer;
    outer.Update(opad, 64);
    outer.Update(inner_digest.data(), inner_digest.size());
    return outer.Final();
}

inline const uint8_t* Label(std::string_view text) {
    return reinterpret_cast<const uint8_t*>(text.data());
}
// The labels include their terminating NUL, as in protocol.py.
inline constexpr std::string_view HelloLabel{"pvp-relay/v3/hello\0", 19};
inline constexpr std::string_view ChallengeLabel{"pvp-relay/v3/challenge\0", 23};
inline constexpr std::string_view ProveLabel{"pvp-relay/v3/prove\0", 19};
inline constexpr std::string_view C2RLabel{"pvp-relay/v3/client-to-relay\0", 29};
inline constexpr std::string_view R2CLabel{"pvp-relay/v3/relay-to-client\0", 29};

// Constant-time comparison of two tags.
inline bool SameTag(const uint8_t* a, const uint8_t* b, size_t size) {
    uint8_t diff = 0;
    for (size_t i = 0; i < size; ++i) {
        diff |= a[i] ^ b[i];
    }
    return diff == 0;
}

// ------------------------------------------------------------------ the credential
struct Credential {
    uint8_t role = 0; // 1 host, 2 join
    std::array<uint8_t, GameIdBytes> game{};
    std::array<uint8_t, KeyBytes> key{};
    // version | game | role: the claim every handshake datagram carries
    std::array<uint8_t, ClaimBytes> Claim() const {
        std::array<uint8_t, ClaimBytes> c{};
        c[0] = ProtocolVersion;
        std::memcpy(c.data() + 1, game.data(), game.size());
        c[1 + GameIdBytes] = role;
        return c;
    }
};

// 64 base64url characters (no padding) -> 48 bytes; protocol 3; role 1 or 2.
inline bool ParseCredential(std::string_view text, Credential& out, std::string& why) {
    if (text.size() != 64) {
        why = "a relay credential is 64 characters";
        return false;
    }
    uint8_t raw[48]{};
    uint32_t acc = 0;
    int bits = 0;
    size_t n = 0;
    for (const char c : text) {
        int v;
        if (c >= 'A' && c <= 'Z') {
            v = c - 'A';
        } else if (c >= 'a' && c <= 'z') {
            v = c - 'a' + 26;
        } else if (c >= '0' && c <= '9') {
            v = c - '0' + 52;
        } else if (c == '-') {
            v = 62;
        } else if (c == '_') {
            v = 63;
        } else {
            why = "a relay credential is base64url";
            return false;
        }
        acc = (acc << 6) | uint32_t(v);
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            raw[n++] = uint8_t(acc >> bits);
        }
    }
    if (n != 48) {
        why = "a relay credential decodes to 48 bytes";
        return false;
    }
    if (raw[0] != ProtocolVersion) {
        why = "the relay credential is not for protocol 3";
        return false;
    }
    if (raw[1] != 1 && raw[1] != 2) {
        why = "the relay credential names no role";
        return false;
    }
    out.role = raw[1];
    std::memcpy(out.game.data(), raw + 2, GameIdBytes);
    std::memcpy(out.key.data(), raw + 2 + GameIdBytes, KeyBytes);
    return true;
}

// ------------------------------------------------------------------ handshake datagrams
// HELLO for one attempt; `offer` (claim | attempt) is kept by the caller to check the CHALLENGE.
inline Bytes Hello(const Credential& c, const std::array<uint8_t, NonceBytes>& attempt,
                   Bytes& offer) {
    const auto claim = c.Claim();
    offer.assign(claim.begin(), claim.end());
    offer.insert(offer.end(), attempt.begin(), attempt.end());
    const auto tag = Hmac(c.key.data(), c.key.size(),
                          {{Label(HelloLabel), HelloLabel.size()}, {offer.data(), offer.size()}});
    Bytes out{MsgHello};
    out.insert(out.end(), offer.begin(), offer.end());
    out.insert(out.end(), tag.begin(), tag.begin() + HandshakeTagBytes);
    return out;
}

// The cookie of a genuine CHALLENGE for `offer`, or nothing.
inline std::optional<std::array<uint8_t, CookieBytes>> Challenge(const Credential& c,
                                                                  const Bytes& offer,
                                                                  const uint8_t* data, size_t size) {
    if (size != ChallengeSize || data[0] != MsgChallenge || data[1] != ProtocolVersion) {
        return std::nullopt;
    }
    std::array<uint8_t, CookieBytes> cookie{};
    std::memcpy(cookie.data(), data + 2, CookieBytes);
    const auto tag = Hmac(c.key.data(), c.key.size(),
                          {{Label(ChallengeLabel), ChallengeLabel.size()},
                           {offer.data(), offer.size()},
                           {cookie.data(), cookie.size()}});
    if (!SameTag(tag.data(), data + 2 + CookieBytes, HandshakeTagBytes)) {
        return std::nullopt;
    }
    return cookie;
}

// ------------------------------------------------------------------ a session
struct Session {
    std::array<uint8_t, 32> send_key{}; // client to relay
    std::array<uint8_t, 32> recv_key{}; // relay to client
    uint32_t send_seq = 0;
    uint32_t highest = 0; // newest sequence number received
    uint64_t mask = 0;    // bit n: highest - n received
    uint32_t status_seq = 0;

    // Check the tag and the sequence number of a received session datagram; record it.
    bool Accept(const uint8_t* data, size_t size) {
        if (size < SessionOverhead) {
            return false;
        }
        const uint32_t seq = uint32_t(data[1]) << 24 | uint32_t(data[2]) << 16 |
                             uint32_t(data[3]) << 8 | uint32_t(data[4]);
        if (seq == 0) {
            return false;
        }
        if (seq <= highest) {
            const uint32_t offset = highest - seq;
            if (offset >= ReplayWindow || ((mask >> offset) & 1)) {
                return false;
            }
        }
        const auto tag = Hmac(recv_key.data(), recv_key.size(), {{data, size - TagBytes}});
        if (!SameTag(tag.data(), data + size - TagBytes, TagBytes)) {
            return false;
        }
        if (seq > highest) {
            const uint32_t shift = seq - highest;
            mask = shift < ReplayWindow ? ((mask << shift) | 1) : 1;
            highest = seq;
        } else {
            mask |= uint64_t(1) << (highest - seq);
        }
        return true;
    }

    // An authenticated datagram, or empty when the sequence numbers are used up.
    Bytes Seal(uint8_t kind, const uint8_t* payload = nullptr, size_t size = 0) {
        if (send_seq >= MaxSeq) {
            return {};
        }
        ++send_seq;
        Bytes out{kind, uint8_t(send_seq >> 24), uint8_t(send_seq >> 16), uint8_t(send_seq >> 8),
                  uint8_t(send_seq)};
        if (size != 0) {
            out.insert(out.end(), payload, payload + size);
        }
        const auto tag = Hmac(send_key.data(), send_key.size(), {{out.data(), out.size()}});
        out.insert(out.end(), tag.begin(), tag.begin() + TagBytes);
        return out;
    }
};

// PROVE for `cookie` with `nonce`; `pending` gets the session it opens.
inline Bytes Prove(const Credential& c, const std::array<uint8_t, CookieBytes>& cookie,
                   const std::array<uint8_t, NonceBytes>& nonce, Session& pending) {
    const auto claim = c.Claim();
    const auto proof = Hmac(c.key.data(), c.key.size(),
                            {{Label(ProveLabel), ProveLabel.size()},
                             {claim.data() + 1, ClaimBytes - 1},
                             {cookie.data(), cookie.size()},
                             {nonce.data(), nonce.size()}});
    pending = Session{};
    pending.send_key = Hmac(c.key.data(), c.key.size(),
                            {{Label(C2RLabel), C2RLabel.size()},
                             {cookie.data(), cookie.size()},
                             {nonce.data(), nonce.size()}});
    pending.recv_key = Hmac(c.key.data(), c.key.size(),
                            {{Label(R2CLabel), R2CLabel.size()},
                             {cookie.data(), cookie.size()},
                             {nonce.data(), nonce.size()}});
    Bytes out{MsgProve};
    out.insert(out.end(), claim.begin(), claim.end());
    out.insert(out.end(), cookie.begin(), cookie.end());
    out.insert(out.end(), nonce.begin(), nonce.end());
    out.insert(out.end(), proof.begin(), proof.begin() + ProofBytes);
    return out;
}

// What a received session datagram is, after its checks (`DATA` hands out its payload span).
enum class Received { Ignored, Data, Waiting, Ready, Closed };

inline Received Kind(uint8_t type) {
    switch (type) {
    case MsgData: return Received::Data;
    case StatusWaiting: return Received::Waiting;
    case StatusReady: return Received::Ready;
    case StatusClosed: return Received::Closed;
    default: return Received::Ignored;
    }
}

// The full client-side state of one tunnel, without I/O: what to do with a datagram from the
// relay. `pending` becomes the session on its first genuine datagram (the PROVE was accepted).
struct Client {
    Credential credential;
    Bytes offer;
    std::optional<std::array<uint8_t, CookieBytes>> cookie;
    std::optional<Session> pending;
    std::optional<Session> session;
    bool registered = false;
    bool peer_present = false;
    bool closed = false;
    bool rejected_hint = false;
    bool handshaking = false; // a HELLO is out and its CHALLENGE may come
    uint64_t genuine = 0;     // session datagrams from the relay that passed their checks

    // Handles one datagram from the relay. For DATA, `payload_at`/`payload_size` point into it.
    Received Handle(const uint8_t* data, size_t size, size_t& payload_at, size_t& payload_size) {
        if (size == 0) {
            return Received::Ignored;
        }
        const uint8_t type = data[0];
        if (type == MsgChallenge) {
            if (handshaking && !cookie.has_value() && !pending.has_value()) {
                cookie = Challenge(credential, offer, data, size);
            }
            return Received::Ignored;
        }
        if (type == StatusRejected) {
            rejected_hint = size == 2 && data[1] == ProtocolVersion;
            return Received::Ignored;
        }
        const Received kind = Kind(type);
        if (kind == Received::Ignored || size < SessionOverhead ||
            (kind != Received::Data && size != SessionOverhead) ||
            (kind == Received::Data && size > SessionOverhead + MaxPayload)) {
            return Received::Ignored;
        }
        if (pending.has_value() && pending->Accept(data, size)) {
            session = pending;
            pending.reset();
            cookie.reset();
            handshaking = false;
            registered = true;
            closed = false;
            peer_present = kind == Received::Data;
        } else if (!session.has_value() || !session->Accept(data, size)) {
            return Received::Ignored;
        }
        ++genuine;
        if (kind == Received::Data) {
            payload_at = 1 + SeqBytes;
            payload_size = size - SessionOverhead;
            return kind;
        }
        const uint32_t seq = uint32_t(data[1]) << 24 | uint32_t(data[2]) << 16 |
                             uint32_t(data[3]) << 8 | uint32_t(data[4]);
        if (seq <= session->status_seq) {
            return Received::Ignored;
        }
        session->status_seq = seq;
        if (kind == Received::Waiting) {
            registered = true;
            peer_present = false;
        } else if (kind == Received::Ready) {
            registered = true;
            peer_present = true;
        } else {
            registered = false;
            peer_present = false;
            closed = true;
            session.reset();
        }
        return kind;
    }
};

inline bool ReadyToForward(const Client& client) {
    return client.session.has_value() && client.registered && client.peer_present && !client.closed;
}

// What the tunnel sends to the relay besides the game's datagrams, and when: HELLO and PROVE until
// it is registered, then keepalives, and a new registration when the relay stops answering (the
// router gave this player another address, or the connection was away for longer than the relay
// waits). Times are milliseconds of one steady clock.
struct Registration {
    // An answer can take a second on a slow connection, so one HELLO stays good for several tries.
    static constexpr int64_t FirstRetry = 250, MaxRetry = 1000, MaxRetryLost = 2000;
    static constexpr int64_t OfferLife = 5000;
    // The relay's cookies hold for at least five seconds.
    static constexpr int64_t ProofLife = 3500;
    static constexpr int64_t WaitingEvery = 500; // the relay announces the peer only once
    static constexpr int64_t QuietEvery = 5000;  // the relay forgets a side after 60 quiet seconds
    static constexpr int64_t ProbeAfter = 2000, ProbeEvery = 1000, LostAfter = 8000;

    Client client;
    bool lost = false; // registered before, and the relay stopped answering
    uint64_t hellos = 0, proves = 0, keepalives = 0;

    // The next datagram to send now, or nothing. `random` returns NonceBytes random bytes.
    template <typename Random>
    Bytes Next(int64_t now, Random&& random) {
        if (client.closed) {
            return {};
        }
        if (client.session.has_value() && !lost) {
            if (now - heard < LostAfter) {
                return Keepalive(now);
            }
            lost = true;
            Restart(now);
        }
        if (client.cookie.has_value() && !client.pending.has_value()) {
            Session opened;
            prove = Prove(client.credential, *client.cookie, random(), opened);
            client.pending = opened;
            prove_until = now + ProofLife;
            next = now;
            wait = FirstRetry;
        }
        if (client.pending.has_value()) {
            if (now < prove_until) {
                return Retry(now, prove, proves);
            }
            Restart(now);
            if (lost && now - heard < LostAfter) {
                lost = false; // the earlier registration works again
                return {};
            }
        }
        if (hello.empty() || now >= hello_until) {
            hello = Hello(client.credential, random(), client.offer);
            hello_until = now + OfferLife;
            client.handshaking = true;
        }
        return Retry(now, hello, hellos);
    }

    // Handles one datagram from the relay (Client::Handle).
    Received Receive(const uint8_t* data, size_t size, size_t& payload_at, size_t& payload_size,
                     int64_t now) {
        const uint64_t before = client.genuine;
        const Received received = client.Handle(data, size, payload_at, payload_size);
        if (client.genuine != before) {
            heard = now;
            if (!client.pending.has_value()) {
                lost = false;
                Restart(now);
            }
        }
        return received;
    }

    void Sent(int64_t now) { // a game datagram went to the relay
        last_sent = now;
    }

private:
    int64_t next = 0, wait = FirstRetry, hello_until = 0, prove_until = 0;
    int64_t heard = 0, last_sent = 0, last_probe = 0;
    Bytes hello, prove;

    void Restart(int64_t now) {
        client.cookie.reset();
        client.pending.reset();
        client.handshaking = false;
        hello.clear();
        next = now;
        wait = FirstRetry;
    }

    Bytes Retry(int64_t now, const Bytes& datagram, uint64_t& count) {
        if (now < next) {
            return {};
        }
        next = now + wait;
        wait = std::min(wait * 2, lost ? MaxRetryLost : MaxRetry);
        ++count;
        return datagram;
    }

    Bytes Keepalive(int64_t now) {
        const bool due = now - last_sent >= (client.peer_present ? QuietEvery : WaitingEvery);
        const bool probe = now - heard >= ProbeAfter && now - last_probe >= ProbeEvery;
        if (!due && !probe) {
            return {};
        }
        last_sent = last_probe = now;
        Bytes keepalive = client.session->Seal(MsgKeepalive);
        keepalives += keepalive.empty() ? 0 : 1;
        return keepalive;
    }
};

} // namespace Show24Relay
