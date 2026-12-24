// SPDX-License-Identifier: GPL-2.0-or-later
#include "core/show24_pvp.h"

#include <atomic>

// Read by the game thread (show24_match_running).
static std::atomic<bool> match_running{false};

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <thread>

#include <nlohmann/json.hpp>

#include "core/local_service.h"
#include "show24_profile.h"
#include "show24_pvp_rule.h"

namespace {
namespace Base = Show24Base;
using namespace Show24Pvp;
using Clock = std::chrono::steady_clock;
using Json = nlohmann::json;

uintptr_t image_base{};
using Vcall = u64 PS4_SYSV_ABI (*)(void*, void*, void*, void*, void*, void*);
using SessionFn = void PS4_SYSV_ABI (*)(void*, const void*);
using TeardownFn = void PS4_SYSV_ABI (*)(void*);
SessionFn original_session{};
TeardownFn original_teardown{};

struct Listener {
    const uintptr_t* vtable{};
    void* owner{};
    u64 generation{};
    MatchId match{};
    void* admitted_connection{};
    bool enabled{};
    bool connected{};
    bool logged_rejection{};
    bool logged_connection_rejection{};
};
static_assert(offsetof(Listener, owner) == 8);
// The two words before the six virtual functions are the native vtable header.
std::array<uintptr_t, 8> listener_vtable{};
// Both the RDP manager and its connections borrow this pointer. Keep deleted listeners
// inert and at a stable address for the process lifetime until every native borrower can
// be accounted for. A rematch always gets a fresh object.
std::array<Listener, 4096> listeners{};
size_t listeners_used{};

std::recursive_mutex mutex;
State state;
void* owner{};
Listener* listener{};
u16 tunnel_port{};
u32 end_reason{};
thread_local unsigned in_join_match{};
std::thread poller;
std::atomic<bool> stop{};

double Now() {
    return std::chrono::duration<double>(Clock::now().time_since_epoch()).count();
}

template <typename T>
T GuestFunction(uint64_t rva) {
    return reinterpret_cast<T>(image_base + rva);
}

bool Read(uintptr_t where, void* data, size_t size) {
    SIZE_T bytes{};
    return where >= 0x10000 &&
           ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<const void*>(where), data,
                             size, &bytes) && bytes == size;
}

template <typename T>
bool ReadField(const void* object, size_t offset, T& value) {
    return object && Read(reinterpret_cast<uintptr_t>(object) + offset, &value, sizeof(T));
}

template <typename T>
void SetField(void* object, size_t offset, const T& value) {
    std::memcpy(static_cast<u8*>(object) + offset, &value, sizeof(value));
}

bool EndpointIs(const void* object, u32 address_nbo, u16 port_nbo) {
    const std::array<u32, 4> ipv4{address_nbo, 0xffff, 0, 0};
    std::array<u32, 4> ip{};
    u16 port{};
    return ReadField(object, Base::EndpointIp, ip) && ip == ipv4 &&
           ReadField(object, Base::EndpointPort, port) && port == port_nbo;
}

bool PrimaryIs(const void* netmgr) {
    void* root{};
    void* primary{};
    return Read(image_base + Base::OnlineRoot, &root, sizeof(root)) &&
           ReadField(root, Base::PrimaryNetmgr, primary) && netmgr == primary;
}

bool SameDescriptor(const void* netmgr) {
    MatchId id;
    return ReadField(netmgr, Base::NetmgrSessionId, id) && id == state.fixture.id;
}

void PS4_SYSV_ABI ListenerDelete(Listener* self) {
    std::scoped_lock guard{mutex};
    self->enabled = false;
    self->owner = nullptr;
}

bool ListenerLive(const Listener* self) {
    const auto route = Show24::VersusGetRoute();
    return self->enabled && listener == self && self->owner && owner == self->owner &&
           route.bound && route.generation == self->generation;
}

bool ListenerPeerMatches(const Listener* self, const void* endpoint) {
    const auto route = Show24::VersusGetRoute();
    MatchId stream_match{};
    return PrimaryIs(self->owner) &&
           ReadField(self->owner, Base::NetmgrSessionId, stream_match) &&
           CanAdmitPairedPeer(state, self->match, stream_match, self->generation,
                              route.bound ? route.generation : 0,
                              route.port_nbo == htons(tunnel_port) &&
                                  Show24::RelayTunnelReadyFor(self->match, true, tunnel_port),
                              EndpointIs(endpoint, htonl(Show24Versus::GamePeer.addr),
                                         htons(Show24Versus::GamePeer.port)));
}

bool PS4_SYSV_ABI ListenerAccept(Listener* self, const void* endpoint) {
    std::scoped_lock guard{mutex};
    if (!ListenerLive(self) || self->connected) {
        return false;
    }
    const bool allowed = ListenerPeerMatches(self, endpoint);
    if (!allowed && !self->logged_rejection) {
        self->logged_rejection = true;
        std::printf("Show 24 PvP: %.8s paired address admission refused\n",
                    state.fixture.match_id.c_str());
    }
    return allowed;
}

bool PS4_SYSV_ABI ListenerAcceptConnection(Listener* self, void* connection, u32) {
    std::scoped_lock guard{mutex};
    if (!ListenerLive(self) || self->connected || !connection) {
        return false;
    }
    Listener* attached{};
    const bool allowed = (!self->admitted_connection || self->admitted_connection == connection) &&
                         ReadField(connection, Base::ConnectionListener, attached) &&
                         attached == self &&
                         ListenerPeerMatches(self, static_cast<const u8*>(connection) +
                                                       Base::ConnectionEndpoint);
    if (allowed) {
        if (!self->admitted_connection) {
            self->admitted_connection = connection;
            std::printf("Show 24 PvP: %.8s paired connection admitted at second gate\n",
                        state.fixture.match_id.c_str());
        }
    } else if (!self->logged_connection_rejection) {
        self->logged_connection_rejection = true;
        std::printf("Show 24 PvP: %.8s paired connection refused at second gate\n",
                    state.fixture.match_id.c_str());
    }
    return allowed;
}

void PS4_SYSV_ABI ListenerConnected(Listener* self, void* connection) {
    std::scoped_lock guard{mutex};
    if (ListenerLive(self) && !self->connected && self->admitted_connection == connection) {
        self->connected = true;
        std::printf("Show 24 PvP: %.8s host accepted paired RDP connection\n",
                    state.fixture.match_id.c_str());
        using Fn = void PS4_SYSV_ABI (*)(Listener*, void*);
        // The native callback attaches the sink and takes the two references its callers expect.
        GuestFunction<Fn>(Base::ListenerConnected)(self, connection);
    }
}

void PS4_SYSV_ABI ListenerDisconnected(Listener* self, void* connection) {
    std::scoped_lock guard{mutex};
    if (ListenerLive(self) && self->connected) {
        using Fn = void PS4_SYSV_ABI (*)(Listener*, void*);
        GuestFunction<Fn>(Base::ListenerDisconnected)(self, connection);
    }
}

u64 PS4_SYSV_ABI JoinMatch(void* a, void* b, void* c, void* d, void* e, void* f) {
    ++in_join_match;
    const auto result = GuestFunction<Vcall>(Base::JoinMatchBegin)(a, b, c, d, e, f);
    --in_join_match;
    return result;
}

u64 PS4_SYSV_ABI Open(void* netmgr, void* desc, void* c, void* d, void* e, void* f) {
    if (in_join_match && PrimaryIs(netmgr)) {
        MatchId id;
        u32 address{};
        if (ReadField(desc, Base::DescriptorSessionId, id) &&
            LocalService::ResolveLoopback(LocalService::LocalAddress(), address)) {
            std::scoped_lock guard{mutex};
            const bool own_endpoint = EndpointIs(static_cast<const u8*>(desc) + Base::Endpoint,
                                                 address, htons(LocalService::GamePort()));
            const bool ready = tunnel_port && Show24::RelayTunnelReady();
            if (OnOpen(state, true, id, own_endpoint, ready, Now())) {
                owner = netmgr;
                match_running = true;
                std::printf("Show 24 PvP: %.8s native game-control open\n",
                            state.fixture.match_id.c_str());
            } else if (state.phase == Phase::Armed) {
                std::printf("Show 24 PvP: %.8s game-control open stayed native (session id=%d, local endpoint=%d, relay ready=%d)\n",
                            state.fixture.match_id.c_str(), id == state.fixture.id,
                            own_endpoint, ready);
            }
        }
    }
    return GuestFunction<Vcall>(Base::PrimaryNetmgrOpen)(netmgr, desc, c, d, e, f);
}

u64 PS4_SYSV_ABI Ballgame(void* a, void* b, void* c, void* d, void* e, void* f) {
    {
        std::scoped_lock guard{mutex};
        void* stream{};
        if (owner && ReadField(owner, Base::Stream, stream) && stream && PrimaryIs(owner) &&
            SameDescriptor(owner) && Show24::VersusGetRoute().bound && OnBallgame(state, true)) {
            std::printf("Show 24 PvP: %.8s native ballgame setup\n", state.fixture.match_id.c_str());
        }
    }
    return GuestFunction<Vcall>(Base::Ballgame)(a, b, c, d, e, f);
}

void SessionFailed(void* netmgr, const char* reason) {
    if (listener) {
        listener->enabled = false;
    }
    // The native GameSessionDenied path sets these same three flags and lets the match
    // modules unwind the stream. In particular we leave native teardown to the guest.
    SetField(netmgr, 0x1c, u8{1});
    SetField(netmgr, 0x1e, u8{1});
    SetField(netmgr, 0x20, u8{1});
    std::printf("Show 24 PvP: %.8s session refused (%s)\n", state.fixture.match_id.c_str(), reason);
}

void PS4_SYSV_ABI GameSession(void* netmgr, const void* message) {
    std::unique_lock guard{mutex};
    void* stream{};
    const bool owned = owner == netmgr && owner && PrimaryIs(netmgr) && SameDescriptor(netmgr) &&
                       ReadField(netmgr, Base::Stream, stream) && stream;
    const auto* endpoint = static_cast<const u8*>(message) + Base::Endpoint;
    const auto action = OnSession(state, owned,
                                  owned && EndpointIs(endpoint, htonl(Show24Versus::GamePeer.addr),
                                                        htons(Show24Versus::GamePeer.port)),
                                  Show24::RelayTunnelReady(), Now());
    if (action == SessionAction::Stock) {
        if (state.Pending() && PrimaryIs(netmgr)) {
            std::printf("Show 24 PvP: %.8s GameSession stayed native (Open owned=%d, session id=%d)\n",
                        state.fixture.match_id.c_str(), owner == netmgr, SameDescriptor(netmgr));
        }
        guard.unlock();
        original_session(netmgr, message);
        return;
    }
    if (action == SessionAction::Duplicate) {
        return;
    }
    if (action == SessionAction::Refuse) {
        SessionFailed(netmgr, "relay, endpoint or fixture no longer valid");
        return;
    }
    const bool host = state.fixture.role == Role::Host;
    void* old_listener{};
    void* old_rdp{};
    void* old_connection{};
    if (!ReadField(netmgr, Base::Listener, old_listener) || old_listener ||
        !ReadField(netmgr, Base::Rdp, old_rdp) || old_rdp ||
        !ReadField(netmgr, Base::Connection, old_connection) || old_connection ||
        (host && listeners_used == listeners.size()) || !Show24::VersusArm(tunnel_port)) {
        SessionFailed(netmgr, "native UDP leg is unavailable");
        return;
    }
    if (host) {
        listener = &listeners[listeners_used++];
        *listener = {.vtable = listener_vtable.data() + 2,
                     .owner = netmgr,
                     .generation = Show24::VersusGetRoute().generation,
                     .match = state.fixture.id,
                     .enabled = true};
        SetField(netmgr, Base::Listener, listener);
    }
    alignas(8) std::array<u8, 16> address{};
    using AddressCtor = void PS4_SYSV_ABI (*)(void*, u16);
    using MakeRdp = void PS4_SYSV_ABI (*)(void*, void*, int, int);
    GuestFunction<AddressCtor>(Base::LocalAddressCtor)(address.data(), Show24Versus::GamePort);
    GuestFunction<MakeRdp>(Base::MakeRdp)(netmgr, address.data(), 2, 0);
    Show24::VersusFinishBind();

    void* rdp{};
    u8 flags{};
    if (!ReadField(netmgr, Base::Rdp, rdp) || !rdp || !Show24::VersusGetRoute().bound ||
        !ReadField(rdp, Base::RdpFlags, flags)) {
        SessionFailed(netmgr, "native UDP bind failed");
        return;
    }
    SetField(rdp, Base::RdpFlags, static_cast<u8>(flags & ~3u));
    if (!host) {
        u32 value{};
        using Connect = void* PS4_SYSV_ABI (*)(void*, const void*, u32);
        using SetSink = void PS4_SYSV_ABI (*)(void*, void*);
        using AddRef = void PS4_SYSV_ABI (*)(void*);
        ReadField(message, Base::SessionConnectValue, value);
        void* connection = GuestFunction<Connect>(Base::ConnectRdp)(rdp, endpoint, value);
        SetField(netmgr, Base::Connection, connection);
        if (!connection) {
            SessionFailed(netmgr, "native RDP connect failed");
            return;
        }
        void* sink{};
        ReadField(netmgr, Base::Sink, sink);
        GuestFunction<SetSink>(Base::SetSink)(connection, sink);
        GuestFunction<AddRef>(Base::AddRef)(connection);
    }
    std::printf("Show 24 PvP: %.8s %s UDP leg on %u\n", state.fixture.match_id.c_str(),
                host ? "host" : "join", Show24Versus::GamePort);
}

void PS4_SYSV_ABI Teardown(void* netmgr) {
    {
        std::scoped_lock guard{mutex};
        if (listener && listener->owner == netmgr) {
            listener->enabled = false;
        }
    }
    original_teardown(netmgr);
}

// Only the loopback instance can answer. Bound the complete transaction, including a
// server that sends a partial response, and accept only a bounded JSON body on HTTP 200.
struct WebSocket {
    SOCKET value = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    ~WebSocket() {
        if (value != INVALID_SOCKET) {
            closesocket(value);
        }
    }
};

bool Ready(SOCKET socket, bool read, Clock::time_point deadline) {
    const auto left = std::chrono::duration_cast<std::chrono::microseconds>(
        deadline - Clock::now()).count();
    if (left <= 0) {
        return false;
    }
    timeval wait{static_cast<long>(left / 1000000), static_cast<long>(left % 1000000)};
    fd_set fds;
    FD_ZERO(&fds);
    FD_SET(socket, &fds);
    return ::select(0, read ? &fds : nullptr, read ? nullptr : &fds, nullptr, &wait) > 0;
}

std::string FetchFixture(const std::string& have) {
    WebSocket socket;
    if (socket.value == INVALID_SOCKET) {
        return {};
    }
    sockaddr_in peer{};
    peer.sin_family = AF_INET;
    peer.sin_port = htons(LocalService::WebPort());
    u_long nonblocking = 1;
    u32 address{};
    if (!LocalService::ResolveLoopback(LocalService::LocalAddress(), address) ||
        ioctlsocket(socket.value, FIONBIO, &nonblocking) != 0) {
        return {};
    }
    peer.sin_addr.s_addr = address;
    const auto deadline = Clock::now() + std::chrono::seconds(1);
    const int result = ::connect(socket.value, reinterpret_cast<sockaddr*>(&peer), sizeof(peer));
    if (result != 0 && (WSAGetLastError() != WSAEWOULDBLOCK ||
                        !Ready(socket.value, false, deadline))) {
        return {};
    }
    const std::string request = "GET /__pvp/fixture?have=" + have + " HTTP/1.1\r\nHost: " +
                                LocalService::LocalAddress() + ":" +
                                std::to_string(LocalService::WebPort()) +
                                "\r\nConnection: close\r\n\r\n";
    size_t sent = 0;
    while (sent < request.size() && Ready(socket.value, false, deadline)) {
        const int n = ::send(socket.value, request.data() + sent, request.size() - sent, 0);
        if (n <= 0) {
            return {};
        }
        sent += n;
    }
    if (sent != request.size()) {
        return {};
    }
    std::string response;
    constexpr size_t MaxHeader = 4096, MaxBody = 2048;
    char chunk[1024];
    while (Ready(socket.value, true, deadline)) {
        const int n = ::recv(socket.value, chunk, sizeof(chunk), 0);
        if (n < 0 || response.size() + static_cast<size_t>(n) > MaxHeader + MaxBody) {
            return {};
        }
        if (n == 0) {
            const auto split = response.find("\r\n\r\n");
            if (split == response.npos || split + 4 > MaxHeader ||
                response.size() - split - 4 > MaxBody ||
                !(response.starts_with("HTTP/1.0 200 ") || response.starts_with("HTTP/1.1 200 "))) {
                return {};
            }
            return response.substr(split + 4);
        }
        response.append(chunk, static_cast<size_t>(n));
    }
    return {};
}

enum class Offer { Error, Empty, Present };

Offer ParseOffer(const std::string& body, Fixture& fixture) {
    const auto response = Json::parse(body, nullptr, false);
    if (!response.is_object() || !response.contains("fixture")) {
        return Offer::Error;
    }
    const auto& f = response["fixture"];
    if (f.is_null()) {
        return Offer::Empty;
    }
    if (!f.is_object() || !f.contains("relay")) {
        return Offer::Error;
    }
    const auto& r = f["relay"];
    if (!r.is_object() || !f.value("match_id", Json{}).is_string() ||
        !f.value("role", Json{}).is_string() || !f.value("expires_in", Json{}).is_number() ||
        !r.value("host", Json{}).is_string() || !r.value("port", Json{}).is_number_integer() ||
        !r.value("credential", Json{}).is_string() ||
        (f.contains("control") && !f["control"].is_string())) {
        return Offer::Error;
    }
    std::string why;
    return CheckFixture(f["match_id"].get_ref<const std::string&>(),
                        f["role"].get_ref<const std::string&>(),
                        r["host"].get_ref<const std::string&>(), r["port"].get<int64_t>(),
                        r["credential"].get_ref<const std::string&>(), f["expires_in"].get<double>(),
                        f.value("control", std::string{"stock"}), fixture, why)
               ? Offer::Present : Offer::Error;
}

bool LegUp() {
    void* primary_root{};
    void* primary{};
    if (!Read(image_base + Base::OnlineRoot, &primary_root, sizeof(primary_root)) ||
        (primary_root && !ReadField(primary_root, Base::PrimaryNetmgr, primary))) {
        return true;
    }
    if (primary != owner) {
        return false;
    }
    void* stream{};
    void* connection{};
    return !ReadField(owner, Base::Stream, stream) ||
           !ReadField(owner, Base::Connection, connection) || stream || connection;
}

void RetireMatch() {
    if (listener) {
        listener->enabled = false;
    }
    Show24::VersusDisarm();
    std::printf("Show 24 PvP: %.8s retired (end reason %u)\n",
                state.fixture.match_id.c_str(), end_reason);
    match_running = false;
    Retire(state);
    owner = nullptr;
    listener = nullptr;
    tunnel_port = 0;
    end_reason = 0;
}

void Poll() {
    while (!stop.load()) {
        std::this_thread::sleep_for(std::chrono::milliseconds(250));
        std::string have;
        bool retired = false;
        {
            std::scoped_lock guard{mutex};
            if (state.HasLeg()) {
                void* manager{};
                u32 reason{};
                if (Read(image_base + Base::GameManager, &manager, sizeof(manager)) &&
                    ReadField(manager, Base::EndReason, reason) && reason) {
                    end_reason = reason;
                }
                if (!OnLegCheck(state, LegUp(), Now())) {
                    continue;
                }
                RetireMatch();
                retired = true;
            } else if (state.Pending() && Now() >= state.deadline) {
                RetireMatch();
                retired = true;
            } else if (CanAcknowledge(state, tunnel_port && Show24::RelayTunnelReady(), Now())) {
                have = state.fixture.match_id;
            }
        }
        if (retired) {
            Show24::RelayTunnelStop();
            continue;
        }
        Fixture fixture;
        const auto offer = ParseOffer(FetchFixture(have), fixture);
        bool start_tunnel = false;
        {
            std::scoped_lock guard{mutex};
            if (state.HasLeg()) {
                continue;
            }
            if (state.Pending() && (offer == Offer::Empty ||
                                    (offer == Offer::Present && fixture.id != state.fixture.id))) {
                RetireMatch();
                retired = true;
            } else if (offer == Offer::Present) {
                start_tunnel = OnOffer(state, fixture, Now());
            }
        }
        if (retired) {
            Show24::RelayTunnelStop();
        }
        if (start_tunnel) {
            u16 port{};
            std::string why;
            const bool started = Show24::RelayTunnelStart(
                fixture.match_id.substr(0, 8), fixture.credential, fixture.relay_addr,
                fixture.relay_port, fixture.role == Role::Host, Show24Versus::GamePort, port, why);
            std::scoped_lock guard{mutex};
            if (!started) {
                std::printf("Show 24 PvP: %.8s relay unavailable (%s)\n", fixture.match_id.c_str(),
                            why.c_str());
                RetireMatch();
            } else {
                tunnel_port = port;
            }
        }
    }
}

void Stop() {
    stop = true;
    if (poller.joinable()) {
        poller.join();
    }
    Show24::VersusDisarm();
    Show24::RelayTunnelStop();
    WSACleanup();
}

constexpr size_t JumpSize = 14;

void WriteJump(u8* to, uintptr_t target) {
    constexpr u8 jump[] = {0xff, 0x25, 0, 0, 0, 0};
    std::memcpy(to, jump, sizeof(jump));
    std::memcpy(to + sizeof(jump), &target, sizeof(target));
}

void WriteTeardownTrampoline(u8* to, const u8* prologue) {
    // The one displaced rel32 call targets NetmgrClose. Call it without clobbering registers,
    // then jump back just past that original instruction.
    constexpr size_t CallAt = 9;
    constexpr u8 call[] = {0xff, 0x15, 2, 0, 0, 0, 0xeb, 8};
    const uintptr_t close = image_base + Base::NetmgrClose;
    std::memcpy(to, prologue, CallAt);
    std::memcpy(to + CallAt, call, sizeof(call));
    std::memcpy(to + CallAt + sizeof(call), &close, sizeof(close));
    WriteJump(to + CallAt + sizeof(call) + sizeof(close),
              image_base + Base::NetmgrTeardown + Base::TeardownPrologueSize);
}

} // namespace
#endif

extern "C" int show24_match_running(void) {
    return match_running.load(std::memory_order_relaxed);
}

extern "C" int show24_pvp_install(unsigned char* image, uint64_t size) {
#ifdef _WIN32
    if (!LocalService::LocalActive() || size < Base::GameManager + sizeof(uintptr_t)) {
        return -1;
    }
    image_base = reinterpret_cast<uintptr_t>(image);
    // Hold the same prologue bytes that pass verification until the trampolines are written.
    std::array<u8, Base::GameSessionPrologueSize> session_prologue{};
    std::array<u8, Base::TeardownPrologueSize> teardown_prologue{};
    const auto mismatch = Base::Verify(image_base, [&](u64 rva, void* bytes, size_t n) {
        if (rva > size || n > size - rva || !Read(image_base + rva, bytes, n)) {
            return false;
        }
        if (rva == Base::GameSession && n == session_prologue.size()) {
            std::memcpy(session_prologue.data(), bytes, n);
        } else if (rva == Base::NetmgrTeardown && n == teardown_prologue.size()) {
            std::memcpy(teardown_prologue.data(), bytes, n);
        }
        return true;
    });
    if (mismatch) {
        std::fprintf(stderr, "Show 24 PvP: 01.00 hook mismatch at +0x%llx\n",
                     static_cast<unsigned long long>(mismatch));
        return -1;
    }
    constexpr size_t TeardownOffset = 32;
    constexpr size_t TrampolineSize = 96;
    auto* trampoline = static_cast<u8*>(
        VirtualAlloc(nullptr, TrampolineSize, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE));
    if (!trampoline) {
        return -1;
    }
    std::memcpy(trampoline, session_prologue.data(), Base::GameSessionPrologueSize);
    WriteJump(trampoline + Base::GameSessionPrologueSize,
              image_base + Base::GameSession + Base::GameSessionPrologueSize);
    WriteTeardownTrampoline(trampoline + TeardownOffset, teardown_prologue.data());
    DWORD old{};
    WSADATA wsa{};
    if (!VirtualProtect(trampoline, TrampolineSize, PAGE_EXECUTE_READ, &old) ||
        WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        VirtualFree(trampoline, 0, MEM_RELEASE);
        return -1;
    }
    FlushInstructionCache(GetCurrentProcess(), trampoline, TrampolineSize);
    try {
        poller = std::thread(Poll);
    } catch (const std::system_error&) {
        WSACleanup();
        VirtualFree(trampoline, 0, MEM_RELEASE);
        return -1;
    }
    if (std::atexit(Stop) != 0) {
        Stop();
        VirtualFree(trampoline, 0, MEM_RELEASE);
        return -1;
    }

    original_session = reinterpret_cast<SessionFn>(trampoline);
    original_teardown = reinterpret_cast<TeardownFn>(trampoline + TeardownOffset);
    std::memcpy(listener_vtable.data(), image + Base::ListenerVtable - 16, sizeof(listener_vtable));
    listener_vtable[3] = reinterpret_cast<uintptr_t>(&ListenerDelete);
    listener_vtable[4] = reinterpret_cast<uintptr_t>(&ListenerAccept);
    listener_vtable[5] = reinterpret_cast<uintptr_t>(&ListenerAcceptConnection);
    listener_vtable[6] = reinterpret_cast<uintptr_t>(&ListenerConnected);
    listener_vtable[7] = reinterpret_cast<uintptr_t>(&ListenerDisconnected);
    SetField(image, Base::JoinMatchBeginSlot, reinterpret_cast<uintptr_t>(&JoinMatch));
    SetField(image, Base::PrimaryNetmgrOpenSlot, reinterpret_cast<uintptr_t>(&Open));
    for (const auto slot : Base::BallgameSlots) {
        SetField(image, slot, reinterpret_cast<uintptr_t>(&Ballgame));
    }
    WriteJump(image + Base::GameSession, reinterpret_cast<uintptr_t>(&GameSession));
    static_assert(Base::GameSessionPrologueSize == JumpSize + 1 &&
                  Base::TeardownPrologueSize == JumpSize);
    image[Base::GameSession + JumpSize] = 0x90;
    WriteJump(image + Base::NetmgrTeardown, reinterpret_cast<uintptr_t>(&Teardown));
    FlushInstructionCache(GetCurrentProcess(), image + Base::GameSession,
                          Base::GameSessionPrologueSize);
    FlushInstructionCache(GetCurrentProcess(), image + Base::NetmgrTeardown,
                          Base::TeardownPrologueSize);
    std::printf("Show 24 PvP: 01.00 stock hooks installed on %s:%u\n",
                LocalService::LocalAddress(), LocalService::WebPort());
    return 0;
#else
    (void)image;
    (void)size;
    return -1;
#endif
}
