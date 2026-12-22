// SPDX-License-Identifier: GPL-2.0-or-later
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <optional>
#include <utility>
#include <vector>

#include "show24_profile.h"
#include "show24_pvp_rule.h"

static unsigned checks;
#define CHECK(...) do {                                                            \
    if (!(__VA_ARGS__)) {                                                           \
        std::fprintf(stderr, "Show 24 rule failed at line %d\n", __LINE__);          \
        std::exit(1);                                                               \
    }                                                                              \
    ++checks;                                                                      \
} while (false)

static Show24Relay::Bytes Hex(const char* text) {
    Show24Relay::Bytes out;
    for (size_t i = 0; text[i] && text[i + 1]; i += 2) {
        const auto nib = [](char c) { return c <= '9' ? c - '0' : c - 'a' + 10; };
        out.push_back(static_cast<uint8_t>(nib(text[i]) << 4 | nib(text[i + 1])));
    }
    return out;
}

// A relay on a virtual clock (milliseconds): it checks what the tunnel sends and answers after `delay`.
struct SlowRelay {
    Show24Relay::Registration tunnel;
    int64_t now = 0, delay = 0;
    bool silent = false; // the connection is away, or the relay no longer knows this address
    int challenges = 0, sessions = 0, answered = 0;
    uint8_t nonce = 0;
    std::optional<Show24Relay::Session> session; // the relay's end: keys the other way round
    Show24Relay::Bytes proven;
    std::vector<std::pair<int64_t, Show24Relay::Bytes>> on_the_way;

    SlowRelay(int64_t delay_ms) : delay(delay_ms) {
        std::string why;
        CHECK(Show24Relay::ParseCredential(
            "AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB",
            tunnel.client.credential, why));
    }

    void Answer(const Show24Relay::Bytes& data) {
        using namespace Show24Relay;
        const Credential& c = tunnel.client.credential;
        Bytes out;
        if (data[0] == MsgHello) {
            CHECK(data.size() == HelloSize);
            ++challenges;
            std::array<uint8_t, CookieBytes> cookie{};
            cookie[0] = static_cast<uint8_t>(challenges);
            const Bytes offer(data.begin() + 1, data.end() - HandshakeTagBytes);
            const auto tag = Hmac(c.key.data(), c.key.size(),
                                  {{Label(ChallengeLabel), ChallengeLabel.size()},
                                   {offer.data(), offer.size()}, {cookie.data(), cookie.size()}});
            out = {MsgChallenge, ProtocolVersion};
            out.insert(out.end(), cookie.begin(), cookie.end());
            out.insert(out.end(), tag.begin(), tag.begin() + HandshakeTagBytes);
        } else if (data[0] == MsgProve) {
            CHECK(data.size() == ProveSize);
            if (data != proven) {
                std::array<uint8_t, CookieBytes> cookie{};
                std::array<uint8_t, NonceBytes> n{};
                std::copy_n(data.begin() + 1 + ClaimBytes, CookieBytes, cookie.begin());
                std::copy_n(data.begin() + 1 + ClaimBytes + CookieBytes, NonceBytes, n.begin());
                Session client_end;
                CHECK(Prove(c, cookie, n, client_end) == data);
                session = Session{};
                session->send_key = client_end.recv_key;
                session->recv_key = client_end.send_key;
                proven = data;
                ++sessions;
            }
            out = session->Seal(StatusReady);
        } else if (session.has_value() && session->Accept(data.data(), data.size())) {
            ++answered;
            out = session->Seal(StatusReady);
        }
        if (!out.empty()) {
            on_the_way.emplace_back(now + delay, out);
        }
    }

    void Run(int64_t milliseconds) {
        const auto random = [&] {
            std::array<uint8_t, Show24Relay::NonceBytes> out{};
            out[0] = ++nonce;
            return out;
        };
        for (const int64_t end = now + milliseconds; now < end; now += 10) {
            const auto sent = tunnel.Next(now, random);
            if (!sent.empty() && !silent) {
                Answer(sent);
            }
            for (size_t i = 0; i < on_the_way.size();) {
                if (on_the_way[i].first > now) {
                    ++i;
                    continue;
                }
                const auto data = on_the_way[i].second;
                on_the_way.erase(on_the_way.begin() + static_cast<std::ptrdiff_t>(i));
                size_t at = 0, size = 0;
                if (!silent) {
                    tunnel.Receive(data.data(), data.size(), at, size, now);
                }
            }
        }
    }

    bool Ready() const {
        return Show24Relay::ReadyToForward(tunnel.client) && !tunnel.lost;
    }
};

static void RelayRegistration() {
    // However slow the relay's answers are (two of them are needed), the tunnel registers.
    for (const int64_t delay : {0, 20, 200, 260, 350, 600, 1000, 2000}) {
        SlowRelay relay(delay);
        relay.Run(2 * delay + 600);
        CHECK(relay.Ready());
        CHECK(relay.sessions == 1);
        CHECK(relay.tunnel.hellos <= 5 && relay.tunnel.proves <= 5);
        relay.Run(60000); // stays registered, with a keepalive now and then
        CHECK(relay.Ready());
        CHECK(relay.sessions == 1);
        CHECK(relay.tunnel.keepalives >= 11 && relay.tunnel.keepalives <= 60);
    }
    // No answer at all: a few tries a second at most, for as long as it takes.
    SlowRelay away(20);
    away.silent = true;
    away.Run(60000);
    CHECK(!away.Ready());
    CHECK(away.tunnel.hellos >= 50 && away.tunnel.hellos <= 70);
    away.silent = false;
    away.Run(1500);
    CHECK(away.Ready());
    // The relay stops answering a registered tunnel: not ready any more, then registered again.
    SlowRelay moved(50);
    moved.Run(1000);
    CHECK(moved.Ready());
    moved.silent = true;
    moved.Run(7000);
    CHECK(moved.Ready()); // a short pause changes nothing
    moved.Run(4000);
    CHECK(!moved.Ready());
    const auto tries = moved.tunnel.hellos;
    moved.Run(30000);
    CHECK(moved.tunnel.hellos - tries <= 16);
    moved.session.reset(); // the relay forgot this side
    moved.silent = false;
    moved.Run(3000);
    CHECK(moved.Ready());
    CHECK(moved.sessions == 2);
    // A closed match is over: nothing more is sent.
    const auto closed = moved.session->Seal(Show24Relay::StatusClosed);
    size_t at = 0, size = 0;
    moved.tunnel.Receive(closed.data(), closed.size(), at, size, moved.now);
    const auto before = moved.challenges + moved.answered;
    moved.Run(60000);
    CHECK(!moved.Ready() && moved.challenges + moved.answered == before);
}

static void RelayWire() {
    using namespace Show24Relay;
    // RFC 4231 test case 2
    const std::string jefe = "Jefe", what = "what do ya want for nothing?";
    const auto mac = Hmac(reinterpret_cast<const uint8_t*>(jefe.data()), jefe.size(),
                          {{reinterpret_cast<const uint8_t*>(what.data()), what.size()}});
    CHECK(Bytes(mac.begin(), mac.end()) ==
          Hex("5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"));
    // credential: version 3, role 2 (join), game 00..0f, key 100..129
    Credential c;
    std::string why;
    CHECK(ParseCredential("AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB", c, why));
    CHECK(c.role == 2 && c.game[15] == 15 && c.key[0] == 100 && c.key[29] == 129);
    CHECK(!ParseCredential("AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4C", c, why));
    CHECK(!ParseCredential("AwIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1+f4CB", c, why));
    Credential v2;
    CHECK(!ParseCredential("AgIAAQIDBAUGBwgJCgsMDQ4PZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB", v2, why));
    // HELLO for attempt c8..cf
    std::array<uint8_t, NonceBytes> attempt{};
    for (size_t i = 0; i < attempt.size(); ++i) attempt[i] = static_cast<uint8_t>(200 + i);
    Client client;
    client.credential = c;
    const Bytes hello = Hello(c, attempt, client.offer);
    CHECK(hello == Hex("0003000102030405060708090a0b0c0d0e0f02c8c9cacbcccdcecf7cf589d213fa4646dcf196b5e318f916"));
    CHECK(hello.size() == HelloSize);
    // the relay's CHALLENGE (cookie 32..49 hex): only while handshaking, only with the right tag
    Bytes challenge = Hex("140332333435363738393a3b3c3d3e3f404142434445464748494e052e0ea46d1eecb1e35833b41a717e");
    size_t at = 0, size = 0;
    CHECK(client.Handle(challenge.data(), challenge.size(), at, size) == Received::Ignored);
    CHECK(!client.cookie.has_value()); // not handshaking yet
    client.handshaking = true;
    Bytes forged = challenge;
    forged.back() ^= 1;
    client.Handle(forged.data(), forged.size(), at, size);
    CHECK(!client.cookie.has_value());
    client.Handle(challenge.data(), challenge.size(), at, size);
    CHECK(client.cookie.has_value() && (*client.cookie)[0] == 0x32);
    // PROVE with nonce 50..57 hex, and the session keys it opens
    std::array<uint8_t, NonceBytes> nonce{};
    for (size_t i = 0; i < nonce.size(); ++i) nonce[i] = static_cast<uint8_t>(80 + i);
    Session pending;
    const Bytes prove = Prove(c, *client.cookie, nonce, pending);
    CHECK(prove == Hex("0403000102030405060708090a0b0c0d0e0f0232333435363738393a3b3c3d3e3f404142434445464748495051525354555657cd3d8bc737db73d5edc88a0f89cd2f8d"));
    CHECK(prove.size() == ProveSize);
    client.pending = pending;
    CHECK(!ReadyToForward(client));
    // the relay's first session datagram (READY, seq 1) confirms the PROVE
    const Bytes ready = Hex("11000000015373320c834f6bac");
    CHECK(client.Handle(ready.data(), ready.size(), at, size) == Received::Ready);
    CHECK(client.session.has_value() && !client.pending.has_value() && client.registered &&
          client.peer_present && !client.handshaking);
    CHECK(ReadyToForward(client));
    CHECK(client.Handle(ready.data(), ready.size(), at, size) == Received::Ignored); // replay
    // DATA out, seq 1
    const std::string game = "hello game";
    const Bytes out = client.session->Seal(MsgData, reinterpret_cast<const uint8_t*>(game.data()),
                                           game.size());
    CHECK(out == Hex("010000000168656c6c6f2067616d65b70414c5e92a76b1"));
    // DATA in, seq 2: the payload is handed out; a changed byte or a replay is not
    Bytes in = Hex("010000000266726f6d2070656572c86ab0f4c5b53959");
    Bytes bad = in;
    bad[6] ^= 1;
    CHECK(client.Handle(bad.data(), bad.size(), at, size) == Received::Ignored);
    CHECK(client.Handle(in.data(), in.size(), at, size) == Received::Data);
    CHECK(std::string(reinterpret_cast<const char*>(in.data() + at), size) == "from peer");
    CHECK(client.Handle(in.data(), in.size(), at, size) == Received::Ignored);
    // a CHALLENGE now changes nothing
    client.Handle(challenge.data(), challenge.size(), at, size);
    CHECK(!client.cookie.has_value());
    // the session's replay window keeps 64 behind the newest
    Session w;
    w.recv_key = client.session->recv_key;
    CHECK(w.Accept(in.data(), in.size()) && !w.Accept(in.data(), in.size()));
    Session relay;
    relay.send_key = client.session->recv_key;
    relay.send_seq = 2;
    const auto waiting = relay.Seal(StatusWaiting);
    CHECK(client.Handle(waiting.data(), waiting.size(), at, size) == Received::Waiting);
    CHECK(client.registered && !ReadyToForward(client)); // only one side registered
    const auto paired = relay.Seal(StatusReady);
    CHECK(client.Handle(paired.data(), paired.size(), at, size) == Received::Ready);
    CHECK(ReadyToForward(client));
    const auto closed = relay.Seal(StatusClosed);
    CHECK(client.Handle(closed.data(), closed.size(), at, size) == Received::Closed);
    CHECK(!ReadyToForward(client));
}

static Show24Pvp::Fixture FixtureFor(std::string_view role = "join") {
    using namespace Show24Pvp;
    // The Show 23 protocol test vector decodes to match 00..0f, role 2.
    constexpr std::string_view id{"000102030405060708090a0b0c0d0e0f"};
    const auto fixture_credential = std::string(role == "host" ? "AwEA" : "AwIA") +
                                    "AQIDBAUGBwgJCgsMDQ4P" +
                                    "ZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1-f4CB";
    Fixture fixture;
    std::string why;
    CHECK(CheckFixture(id, role, "127.0.0.1", 34500, fixture_credential, 300, "stock", fixture,
                       why));
    CHECK(fixture.role == (role == "host" ? Role::Host : Role::Join));
    CHECK(fixture.relay_addr == 0x7f000001);
    CHECK(fixture.relay_port == 34500 && fixture.expires_in == 300);
    return fixture;
}

static void FixturesAndEndpoints() {
    using namespace Show24Pvp;
    using namespace Show24Versus;
    const auto valid = FixtureFor();
    CHECK(FixtureFor("host").id == valid.id);
    Fixture out;
    std::string why;
    const auto accepted = [&](std::string_view id, std::string_view role, std::string_view host,
                              int64_t port, double expiry, std::string_view control) {
        return CheckFixture(id, role, host, port, valid.credential, expiry, control, out, why);
    };
    CHECK(!accepted(valid.match_id, "host", "127.0.0.1", 34500, 300, "stock"));
    CHECK(!accepted("ff0102030405060708090a0b0c0d0e0f", "join", "127.0.0.1", 34500, 300,
                    "stock"));
    CHECK(!accepted("abc", "join", "127.0.0.1", 34500, 300, "stock"));
    CHECK(!accepted(valid.match_id, "join", "127.0.0.1", 34500, 300, "bypass"));
    for (const auto* addr : {"0.0.0.0", "224.0.0.1", "255.255.255.255", "127.77.77.77",
                             "localhost", "127.1", "127.00.0.1", "127.0.0.1 "}) {
        CHECK(!accepted(valid.match_id, "join", addr, 34500, 300, "stock"));
    }
    for (const auto port : {0, -1, 65536}) {
        CHECK(!accepted(valid.match_id, "join", "127.0.0.1", port, 300, "stock"));
    }
    for (const auto expiry : {0., -1., 901., std::numeric_limits<double>::quiet_NaN()}) {
        CHECK(!accepted(valid.match_id, "join", "127.0.0.1", 34500, expiry, "stock"));
    }
    CHECK(accepted(valid.match_id, "join", "192.0.2.1", 34500, 300, "stock"));
    uint32_t a{}, b{};
    CHECK(ParseAddress("127.0.0.24", a) && ParseAddress("127.0.0.124", b));
    CHECK(IsLoopback(a) && IsLoopback(b) && a != b);
    CHECK(CanBind(0, b) && CanBind(b, b) && CanBind(0x7f000001, b));
    CHECK(!CanBind(a, b) && !CanBind(0xc0000201, b));
    CHECK(GamePeer == (Endpoint{0x7f4d4d4d, 3450}));
    CHECK(GamePeer != (Endpoint{0x7f4d4d4d, 3451}) && GamePeer != (Endpoint{b, 3450}));
}

static void StockLifecycle() {
    using namespace Show24Pvp;
    const auto f = FixtureFor();
    State s;
    CHECK(OnSession(s, false, false, false, 0) == SessionAction::Stock);
    CHECK(!OnBallgame(s, false));
    CHECK(OnOffer(s, f, 10));
    CHECK(!CanAcknowledge(s, false, 10));
    CHECK(CanAcknowledge(s, true, 11));
    CHECK(!OnBallgame(s, true)); // attract/demo cannot use an armed fixture
    CHECK(!OnOpen(s, false, f.id, true, true, 11)); // unrelated stream
    CHECK(!OnOpen(s, true, MatchId{}, true, true, 11));
    CHECK(!OnOpen(s, true, f.id, false, true, 11));
    CHECK(!OnOpen(s, true, f.id, true, false, 11));
    CHECK(OnOpen(s, true, f.id, true, true, 12));
    CHECK(s.phase == Phase::Stock);
    CHECK(OnSession(s, false, true, true, 13) == SessionAction::Stock);
    CHECK(OnSession(s, true, true, true, 13) == SessionAction::Start);
    CHECK(OnSession(s, true, true, true, 14) == SessionAction::Duplicate);
    CHECK(!OnBallgame(s, false));
    CHECK(OnBallgame(s, true) && s.phase == Phase::Playing);
    CHECK(!OnLegCheck(s, true, 500)); // expiry and end reason never stop an active leg
    CHECK(!OnLegCheck(s, false, 501) && s.phase == Phase::Teardown);
    CHECK(!OnLegCheck(s, true, 505) && s.phase == Phase::Playing);
    CHECK(!OnLegCheck(s, false, 506));
    CHECK(!OnLegCheck(s, false, 515.9));
    CHECK(OnLegCheck(s, false, 516));
    Retire(s);
    CHECK(!OnOffer(s, f, 517));
    CHECK(OnSession(s, false, false, false, 517) == SessionAction::Stock);
    CHECK(!OnBallgame(s, false)); // Exhibition after a match

    auto second = f;
    second.id.front() ^= 1;
    CHECK(OnOffer(s, second, 520));
    CHECK(OnOpen(s, true, second.id, true, true, 521));
    CHECK(OnSession(s, true, true, true, 522) == SessionAction::Start);
    CHECK(!OnLegCheck(s, false, 523)); // quit during lineup, before ballgame
    CHECK(OnLegCheck(s, false, 533));
    Retire(s);
    CHECK(!OnOffer(s, f, 534) && !OnOffer(s, second, 534));

    auto withdrawn = f;
    withdrawn.id.front() ^= 2;
    CHECK(OnOffer(s, withdrawn, 535));
    Retire(s);
    CHECK(!OnOffer(s, withdrawn, 536));
    auto expiring = f;
    expiring.id.front() ^= 3;
    expiring.expires_in = 2;
    CHECK(OnOffer(s, expiring, 537));
    CHECK(!CanAcknowledge(s, true, 539));
    CHECK(!OnOpen(s, true, expiring.id, true, true, 539));
    CHECK(OnOpen(s, true, expiring.id, true, true, 538));
    CHECK(OnSession(s, true, true, true, 539) == SessionAction::Refuse);
    CHECK(OnSession(s, true, true, true, 540) == SessionAction::Duplicate);
}

static void VerifiedProfile() {
    using namespace Show24Base;
    constexpr uintptr_t base = 0x12340000;
    constexpr ByteCheck examples[]{
        {1, 3, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"},
        {2, 4, "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"},
    };
    uint64_t wrong_rva{};
    uint64_t unreadable_rva{};
    const auto read = [&](uint64_t rva, void* bytes, size_t size) {
        if (rva == unreadable_rva) {
            return false;
        }
        for (const auto& check : Vtables) {
            if (check.slot == rva && size == 8) {
                const uint64_t relocated = base + check.routine + (rva == wrong_rva);
                std::memcpy(bytes, &relocated, size);
                return true;
            }
        }
        const std::string_view source = rva == 1 ? "abc" : rva == 2 ? "test" : "";
        if (source.empty() || size != source.size()) {
            return false;
        }
        std::memcpy(bytes, source.data(), size);
        if (rva == wrong_rva) {
            static_cast<char*>(bytes)[0] ^= 1;
        }
        return true;
    };
    CHECK(Verify(base, read, examples) == 0);
    wrong_rva = JoinMatchBeginSlot;
    unreadable_rva = 1;
    CHECK(Verify(base, read, examples) == JoinMatchBeginSlot);
    wrong_rva = 0;
    CHECK(Verify(base, read, examples) == 1);
    unreadable_rva = 0;
    for (const auto& example : examples) {
        wrong_rva = example.rva;
        CHECK(Verify(base, read, examples) == example.rva);
    }
    wrong_rva = 0;
    ByteCheck wrong_length = examples[0];
    ++wrong_length.length;
    CHECK(Verify(base, read, std::span(&wrong_length, 1)) == wrong_length.rva);
    CHECK(DescriptorWireSessionId == 18 && DescriptorWireSecondId == 59);
    CHECK(DescriptorWireSecondId - 46 == 13 && DescriptorSecondId == 0x80);
    CHECK(DescriptorSessionId == 0x48 && NetmgrSessionId == 0xa8);
    CHECK(ScoreInfoWireRecord == 16 && ScoreRecordVersion == 11);
}

static void PairedAdmission() {
    using namespace Show24Pvp;
    State s;
    const auto host = FixtureFor("host");
    auto foreign = host.id;
    foreign.front() ^= 1;
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
    CHECK(OnOffer(s, host, 0));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
    CHECK(OnOpen(s, true, host.id, true, true, 1));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
    CHECK(OnSession(s, true, true, true, 2) == SessionAction::Start);
    CHECK(CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
    CHECK(!CanAdmitPairedPeer(s, foreign, host.id, 7, 7, true, true));
    CHECK(!CanAdmitPairedPeer(s, host.id, foreign, 7, 7, true, true));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 8, true, true));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 0, 0, true, true));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, false, true));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, false));
    s.fixture.role = Role::Join;
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
    s.fixture.role = Role::Host;
    CHECK(OnBallgame(s, true));
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
    Retire(s);
    CHECK(!CanAdmitPairedPeer(s, host.id, host.id, 7, 7, true, true));
}

int main() {
    RelayWire();
    RelayRegistration();
    FixturesAndEndpoints();
    StockLifecycle();
    VerifiedProfile();
    PairedAdmission();
    std::printf("Show 24 PvP rules: %u checks passed\n", checks);
}
