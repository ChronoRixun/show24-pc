// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 24 head-to-head through the pairing service's relay (--show24-pvp with a relay
// fixture): the runtime's tunnel, relay protocol 3 (show24_relay_rule.h has the wire format).
//
// The game's head-to-head socket (UDP 3450 on the copy's own loopback address) never talks to
// the other copy. show24_versus.cpp locks it to this tunnel: every datagram the game sends goes to
// the tunnel's own UDP socket on the same address, and whatever the tunnel hands it appears to
// come from the made-up peer address the game was given (VirtualPeer). The tunnel:
//   - registers with the relay with the relay credential from the fixture (HELLO, CHALLENGE,
//     PROVE; repeated until an authenticated answer comes, as any datagram may be lost);
//   - wraps each datagram from the game into an authenticated DATA datagram to the relay, and
//     unwraps the relay's DATA datagrams into plain datagrams to the game;
//   - sends KEEPALIVE while there is nothing else to send, BYE when the match is over.
// Datagrams from anything but the relay and the game's socket are dropped. The relay key never
// leaves this process and is never logged.
//
// A relay on this PC (127.x.y.z) is reached from the same loopback socket the game talks to.
// A relay elsewhere needs a second socket: the game's side stays
// on the copy's own loopback address (the game's socket rule is unchanged), and the relay leg is
// a UDP socket bound to the local address that routes to the relay (found with a connected probe
// socket) and connected to the relay, so it only ever receives the relay's datagrams.

#include "core/local_service.h"
#include "core/show24_pvp.h"

#include <atomic>
#include <chrono>
#include <cstdio>
#include <mutex>
#include <random>
#include <string>
#include <thread>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#endif

#include "show24_relay_rule.h"
#include "show24_versus_rule.h"

namespace {
using namespace Show24Relay;
using Clock = std::chrono::steady_clock;

struct Counts {
    u64 game_in = 0, data_out = 0, data_in = 0, game_out = 0, dropped_unregistered = 0,
        dropped_foreign = 0, keepalives = 0, hellos = 0, proves = 0;
};

#ifdef _WIN32
std::mutex mutex; // guards `running` and `thread`
std::thread thread;
std::atomic<bool> stop_flag{};
std::atomic<bool> relay_ready{};
bool running = false;
std::array<u8, GameIdBytes> active_match{};
bool active_host{};
u16 active_port{};

void Say(const std::string& text) {
    std::printf("Show 24 relay: %s\n", text.c_str());
    std::fflush(stdout);
}

template <size_t N>
std::array<uint8_t, N> RandomBytes() {
    static std::random_device device;
    std::array<uint8_t, N> out{};
    for (auto& b : out) {
        b = static_cast<uint8_t>(device());
    }
    return out;
}

std::string CountsText(const Counts& c) {
    return "game->relay " + std::to_string(c.data_out) + " of " + std::to_string(c.game_in) +
           ", relay->game " + std::to_string(c.game_out) + " of " + std::to_string(c.data_in) +
           ", dropped before registration " + std::to_string(c.dropped_unregistered) +
           ", from elsewhere " + std::to_string(c.dropped_foreign) + ", keepalives " +
           std::to_string(c.keepalives);
}

void NoConnReset(SOCKET s) {
    BOOL report = FALSE;
    DWORD returned = 0;
    WSAIoctl(s, _WSAIOW(IOC_VENDOR, 12) /* SIO_UDP_CONNRESET */, &report, sizeof(report), nullptr,
             0, &returned, nullptr, nullptr);
}

// `s`: the game's side (and, for a loopback relay, the relay's too); `leg`: the relay leg for a
// relay elsewhere, or INVALID_SOCKET.
void Run(SOCKET s, SOCKET leg, Client client, sockaddr_in relay, sockaddr_in game,
         std::string match) {
    Counts counts;
    const SOCKET to_relay = leg != INVALID_SOCKET ? leg : s;
    const auto send_to = [&](const sockaddr_in& to, const uint8_t* data, size_t size) {
        const SOCKET via = (&to == &relay) ? to_relay : s;
        ::sendto(via, reinterpret_cast<const char*>(data), static_cast<int>(size), 0,
                 reinterpret_cast<const sockaddr*>(&to), sizeof(to));
    };
    auto next_hello = Clock::now();
    auto last_session_send = Clock::now();
    auto next_report = Clock::now() + std::chrono::seconds(30);
    Clock::time_point prove_at{};
    int prove_tries = 0;
    Bytes prove;
    bool said_registered = false, said_peer = false, said_closed = false;
    std::string said_counts;
    uint8_t buffer[2048];
    while (!stop_flag.load()) {
        const auto now = Clock::now();
        // Registration: HELLO until a CHALLENGE, then PROVE (three times per cookie) until the
        // first genuine session datagram.
        if (!client.session.has_value() && !client.closed) {
            if (client.cookie.has_value() && !client.pending.has_value()) {
                const auto nonce = RandomBytes<NonceBytes>();
                Session pending;
                prove = Prove(client.credential, *client.cookie, nonce, pending);
                client.pending = pending;
                prove_tries = 0;
                prove_at = now;
            }
            if (client.pending.has_value()) {
                if (now >= prove_at) {
                    if (prove_tries >= 3) {
                        client.pending.reset();
                        client.cookie.reset();
                        client.handshaking = false;
                        next_hello = now;
                    } else {
                        send_to(relay, prove.data(), prove.size());
                        ++counts.proves;
                        ++prove_tries;
                        prove_at = now + std::chrono::milliseconds(250);
                    }
                }
            } else if (now >= next_hello) {
                const auto attempt = RandomBytes<NonceBytes>();
                const Bytes hello = Hello(client.credential, attempt, client.offer);
                client.cookie.reset();
                client.handshaking = true;
                send_to(relay, hello.data(), hello.size());
                ++counts.hellos;
                next_hello = now + std::chrono::milliseconds(250);
            }
        } else if (client.session.has_value()) {
            // The relay announces the peer once; until it has, probe every half second, later
            // keep the registration alive every five seconds of silence.
            const auto every = client.peer_present ? std::chrono::milliseconds(5000)
                                                   : std::chrono::milliseconds(500);
            if (now - last_session_send >= every) {
                const Bytes keepalive = client.session->Seal(MsgKeepalive);
                if (!keepalive.empty()) {
                    send_to(relay, keepalive.data(), keepalive.size());
                    ++counts.keepalives;
                }
                last_session_send = now;
            }
        }
        if (!client.closed &&
            (client.registered != said_registered || client.peer_present != said_peer)) {
            said_registered = client.registered;
            said_peer = client.peer_present;
            Say("match " + match + ": " +
                (client.registered ? std::string{"registered with the relay"}
                                   : std::string{"not registered"}) +
                (client.peer_present ? ", the peer is there" : ", waiting for the peer") + " (" +
                std::to_string(counts.hellos) + " HELLO, " + std::to_string(counts.proves) +
                " PROVE)");
        }
        if (client.closed && !said_closed) {
            said_closed = true;
            Say("match " + match + ": the relay closed the game");
        }
        if (now >= next_report) {
            next_report = now + std::chrono::seconds(30);
            const std::string text = CountsText(counts);
            if (text != said_counts) {
                said_counts = text;
                Say("match " + match + ": " + text);
            }
        }

        // Wait up to 50 ms for either socket, then read one datagram from a ready one.
        fd_set ready;
        FD_ZERO(&ready);
        FD_SET(s, &ready);
        if (leg != INVALID_SOCKET) {
            FD_SET(leg, &ready);
        }
        timeval wait{0, 50000};
        if (::select(0, &ready, nullptr, nullptr, &wait) <= 0) {
            continue; // timeout or a transient error
        }
        const bool on_leg = leg != INVALID_SOCKET && FD_ISSET(leg, &ready);
        sockaddr_in from{};
        int from_len = sizeof(from);
        const int got = ::recvfrom(on_leg ? leg : s, reinterpret_cast<char*>(buffer),
                                   sizeof(buffer), 0, reinterpret_cast<sockaddr*>(&from),
                                   &from_len);
        if (got < 0) {
            continue; // a transient error
        }
        const size_t size = static_cast<size_t>(got);
        // With a relay leg, the relay is heard only on the leg and the game only on `s`.
        const bool from_relay = (leg == INVALID_SOCKET || on_leg) &&
                                from.sin_addr.s_addr == relay.sin_addr.s_addr &&
                                from.sin_port == relay.sin_port;
        const bool from_game = !on_leg && from.sin_addr.s_addr == game.sin_addr.s_addr &&
                               from.sin_port == game.sin_port;
        if (from_relay) {
            size_t at = 0, length = 0;
            const auto received = client.Handle(buffer, size, at, length);
            relay_ready = ReadyToForward(client);
            if (received == Received::Data && relay_ready) {
                ++counts.data_in;
                if (length != 0) {
                    send_to(game, buffer + at, length);
                    ++counts.game_out;
                }
            }
        } else if (from_game) {
            ++counts.game_in;
            if (!ReadyToForward(client) || size > MaxPayload) {
                ++counts.dropped_unregistered;
                continue;
            }
            const Bytes data = client.session->Seal(MsgData, buffer, size);
            if (!data.empty()) {
                send_to(relay, data.data(), data.size());
                ++counts.data_out;
                last_session_send = Clock::now();
            }
        } else {
            ++counts.dropped_foreign;
        }
    }
    if (client.session.has_value() && !client.closed) {
        const Bytes bye = client.session->Seal(MsgBye);
        if (!bye.empty()) {
            send_to(relay, bye.data(), bye.size());
        }
    }
    closesocket(s);
    if (leg != INVALID_SOCKET) {
        closesocket(leg);
    }
    Say("match " + match + ": tunnel closed (" + CountsText(counts) + ")");
}
#endif
} // namespace

namespace Show24 {

// Starts the tunnel for one match. `credential`: the relay credential (64 characters);
// `relay_addr`/`relay_port`: the relay (host byte order); `game_port`: the game's head-to-head
// port on this copy's own address. On success `tunnel_port` is the tunnel's UDP port on the
// copy's own address (host byte order), which the head-to-head socket is then locked to.
bool RelayTunnelStart(const std::string& match, const std::string& credential, u32 relay_addr,
                      u16 relay_port, bool host, u16 game_port, u16& tunnel_port,
                      std::string& why) {
#ifdef _WIN32
    Client client;
    if (!ParseCredential(credential, client.credential, why)) {
        return false;
    }
    if ((client.credential.role == 1) != host) {
        why = "the relay credential is for the other role";
        return false;
    }
    std::scoped_lock guard{mutex};
    if (running) {
        stop_flag = true;
        if (thread.joinable()) {
            thread.join();
        }
        running = false;
    }
    relay_ready = false;
    const SOCKET s = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (s == INVALID_SOCKET) {
        why = "no socket";
        return false;
    }
    sockaddr_in local{};
    local.sin_family = AF_INET;
    u32 instance{};
    if (!LocalService::LocalActive() ||
        !LocalService::ResolveLoopback(LocalService::LocalAddress(), instance)) {
        closesocket(s);
        why = "the local service address is unavailable";
        return false;
    }
    local.sin_addr.s_addr = instance;
    local.sin_port = 0;
    const int exclusive = 1;
    if (setsockopt(s, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
                   reinterpret_cast<const char*>(&exclusive), sizeof(exclusive)) != 0 ||
        ::bind(s, reinterpret_cast<const sockaddr*>(&local), sizeof(local)) != 0) {
        closesocket(s);
        why = "the tunnel socket could not be bound";
        return false;
    }
    int length = sizeof(local);
    if (::getsockname(s, reinterpret_cast<sockaddr*>(&local), &length) != 0) {
        closesocket(s);
        why = "the tunnel port could not be read";
        return false;
    }
    NoConnReset(s);
    sockaddr_in relay{};
    relay.sin_family = AF_INET;
    relay.sin_addr.s_addr = htonl(relay_addr);
    relay.sin_port = htons(relay_port);
    // A relay elsewhere: the leg, bound to the address that routes to it, connected to it.
    SOCKET leg = INVALID_SOCKET;
    std::string leg_text;
    if (!Show24Versus::IsLoopback(relay_addr)) {
        sockaddr_in route{};
        const SOCKET probe = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        int route_len = sizeof(route);
        const bool routed =
            probe != INVALID_SOCKET &&
            ::connect(probe, reinterpret_cast<const sockaddr*>(&relay), sizeof(relay)) == 0 &&
            ::getsockname(probe, reinterpret_cast<sockaddr*>(&route), &route_len) == 0 &&
            route.sin_addr.s_addr != htonl(INADDR_ANY);
        if (probe != INVALID_SOCKET) {
            closesocket(probe);
        }
        if (!routed) {
            closesocket(s);
            why = "no local address routes to the relay";
            return false;
        }
        route.sin_port = 0;
        leg = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (leg == INVALID_SOCKET ||
            ::bind(leg, reinterpret_cast<const sockaddr*>(&route), sizeof(route)) != 0 ||
            ::connect(leg, reinterpret_cast<const sockaddr*>(&relay), sizeof(relay)) != 0) {
            if (leg != INVALID_SOCKET) {
                closesocket(leg);
            }
            closesocket(s);
            why = "the relay leg could not be bound to " +
                  Show24Versus::AddressText(ntohl(route.sin_addr.s_addr));
            return false;
        }
        route_len = sizeof(route);
        ::getsockname(leg, reinterpret_cast<sockaddr*>(&route), &route_len);
        NoConnReset(leg);
        leg_text = "; relay leg from " + Show24Versus::AddressText(ntohl(route.sin_addr.s_addr)) +
                   ":" + std::to_string(ntohs(route.sin_port));
    }
    sockaddr_in game{};
    game.sin_family = AF_INET;
    game.sin_addr.s_addr = local.sin_addr.s_addr;
    game.sin_port = htons(game_port);
    tunnel_port = ntohs(local.sin_port);
    stop_flag = false;
    try {
        thread = std::thread(Run, s, leg, client, relay, game, match);
    } catch (const std::system_error&) {
        closesocket(s);
        if (leg != INVALID_SOCKET) {
            closesocket(leg);
        }
        why = "the tunnel thread could not be started";
        return false;
    }
    running = true;
    active_match = client.credential.game;
    active_host = host;
    active_port = tunnel_port;
    Say("match " + match + ": tunnel on " + LocalService::LocalAddress() + ":" +
        std::to_string(tunnel_port) + " to the relay at " + Show24Versus::AddressText(relay_addr) +
        ":" + std::to_string(relay_port) + " as " + (host ? "host" : "joiner") +
        leg_text + "; the game's peer is " + Show24Versus::AddressText(Show24Versus::VirtualPeer));
    return true;
#else
    (void)match, (void)credential, (void)relay_addr, (void)relay_port, (void)host, (void)game_port,
        (void)tunnel_port;
    why = "the relay tunnel is Windows only";
    return false;
#endif
}

// The match is over: BYE to the relay, socket closed.
void RelayTunnelStop() {
#ifdef _WIN32
    std::scoped_lock guard{mutex};
    if (!running) {
        return;
    }
    stop_flag = true;
    if (thread.joinable()) {
        thread.join();
    }
    running = false;
    relay_ready = false;
#endif
}

bool RelayTunnelReady() {
#ifdef _WIN32
    return relay_ready.load();
#else
    return false;
#endif
}

bool RelayTunnelReadyFor(const std::array<u8, 16>& match, bool host, u16 tunnel_port) {
#ifdef _WIN32
    std::scoped_lock guard{mutex};
    return running && relay_ready && active_match == match && active_host == host &&
           active_port == tunnel_port;
#else
    (void)match;
    (void)host;
    (void)tunnel_port;
    return false;
#endif
}

} // namespace Show24
