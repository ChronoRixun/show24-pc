// SPDX-License-Identifier: GPL-2.0-or-later
// A socket call on one guest thread while another thread closes the same id. A test socket in the
// real handle table closes itself from inside the call; the socket must stay alive until the call
// returns, and a late close must not remove a new socket that reused the id. A close also ends a
// waiting receive on a real UDP socket, and the ended receive must not go on to read from a new
// socket that reused the id. One case per process
// (build.sh --test runs all):
//   ninja -C out/gpu net-socket-test && out/gpu/net-socket-test.exe recv
#include "common/singleton.h"
#include "core/file_sys/fs.h"
#include "core/libraries/kernel/kernel.h"
#include "core/libraries/network/net.h"
#include "core/libraries/network/net_error.h"
#include "core/libraries/network/sockets.h"

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <future>
#include <memory>
#include <string_view>
#include <thread>

using namespace Libraries::Net;
using FDTable = Common::Singleton<Core::FileSys::HandleTable>;

#define CHECK(x)                                                                                   \
    do {                                                                                           \
        if (!(x)) {                                                                                \
            std::fprintf(stderr, "CHECK FAILED line %d: %s\n", __LINE__, #x);                      \
            std::fflush(stderr);                                                                   \
            std::_Exit(1);                                                                         \
        }                                                                                          \
    } while (0)

static int in_call = 0;              // a socket method is running
static int destroyed_in_call = 0;    // its socket was destroyed before it returned
static int destroyed = 0;

static OrbisNetId Register(std::shared_ptr<Socket> socket);

struct TestSocket : Socket {
    OrbisNetId id = -1;
    bool reuse_on_close = false;
    bool close_again = false;
    int closes = 0;
    TestSocket() : Socket(0, 0, 0) {}
    ~TestSocket() override {
        ++destroyed;
        destroyed_in_call += in_call;
        if (in_call) {
            std::fprintf(stderr, "FAIL: socket destroyed while its call was still running\n");
            std::fflush(stderr);
        }
    }
    // Another thread closes this id while the call runs.
    int CloseFromElsewhere() {
        ++in_call;
        CHECK(sceNetSocketClose(id) == 0);
        const int still_alive = destroyed_in_call == 0;
        --in_call;
        return still_alive ? 1 : -1;
    }
    bool IsValid() const override { return true; }
    int Close() override {
        if (++closes == 1 && reuse_on_close) {
            // The handle goes away and its id is handed out again before this close removes it.
            FDTable::Instance()->DeleteHandle(id);
            CHECK(Register(std::make_shared<TestSocket>()) == id);
        }
        if (closes == 1 && close_again) {
            // Another thread closes the same id. The OS may already have given the old handle to
            // another socket, so the second close must not reach it.
            CHECK(sceNetSocketClose(id) < 0);
            CHECK(*sceNetErrnoLoc() == ORBIS_NET_EBADF);
        }
        return 0;
    }
    int SetSocketOptions(int, int, const void*, u32) override { return CloseFromElsewhere(); }
    int GetSocketOptions(int, int, void*, u32*) override { return CloseFromElsewhere(); }
    int Bind(const OrbisNetSockaddr*, u32) override { return CloseFromElsewhere(); }
    int Listen(int) override { return CloseFromElsewhere(); }
    int SendMessage(const OrbisNetMsghdr*, int) override { return CloseFromElsewhere(); }
    int SendPacket(const void*, u32, int, const OrbisNetSockaddr*, u32) override {
        return CloseFromElsewhere();
    }
    SocketPtr Accept(OrbisNetSockaddr*, u32*) override { return nullptr; }
    int ReceiveMessage(OrbisNetMsghdr*, int) override { return CloseFromElsewhere(); }
    int ReceivePacket(void*, u32, int, OrbisNetSockaddr*, u32*) override {
        return CloseFromElsewhere();
    }
    int Connect(const OrbisNetSockaddr*, u32) override { return CloseFromElsewhere(); }
    int GetSocketAddress(OrbisNetSockaddr*, u32*) override { return CloseFromElsewhere(); }
    int GetPeerName(OrbisNetSockaddr*, u32*) override { return CloseFromElsewhere(); }
    int fstat(Libraries::Kernel::OrbisKernelStat*) override { return 0; }
    std::optional<net_socket> Native() override { return std::nullopt; }
};

static OrbisNetId Register(std::shared_ptr<Socket> socket) {
    const int id = FDTable::Instance()->CreateHandle();
    auto* file = FDTable::Instance()->GetFile(id);
    file->is_opened = true;
    file->socket = socket;
    file->m_guest_name = "net-socket-test";
    file->type = Core::FileSys::FileType::Socket;
    if (auto test = std::dynamic_pointer_cast<TestSocket>(socket)) {
        test->id = id;
    }
    return id;
}

template <class Call>
static void ClosedDuringCall(Call call) {
    const auto id = Register(std::make_shared<TestSocket>());
    CHECK(call(id) == 1);          // the socket was alive for the whole call
    CHECK(destroyed_in_call == 0);
    CHECK(destroyed == 1);         // and released once the call returned
    CHECK(!FDTable::Instance()->GetFile(id));
}

static void ReusedBeforeClose() {
    auto first = std::make_shared<TestSocket>();
    first->reuse_on_close = true;
    const auto id = Register(first);
    first.reset();
    CHECK(sceNetSocketClose(id) == 0);
    auto* file = FDTable::Instance()->GetFile(id);
    CHECK(file && file->type == Core::FileSys::FileType::Socket); // the new socket keeps its id
    CHECK(destroyed == 1);
}

// A real UDP socket. Its interrupted receive returns only after the test let it, so the test can
// hand the id to a new socket first.
struct HeldSocket : PosixSocket {
    std::promise<void> interrupted, let_return;
    HeldSocket() : PosixSocket(AF_INET, SOCK_DGRAM, 0) {}
    int Hold(int result) {
        const int error = *Libraries::Kernel::__Error();
        CHECK(result < 0);
        interrupted.set_value();
        let_return.get_future().wait();
        *Libraries::Kernel::__Error() = error;
        return result;
    }
    int ReceivePacket(void* buf, u32 len, int flags, OrbisNetSockaddr* from,
                      u32* fromlen) override {
        return Hold(PosixSocket::ReceivePacket(buf, len, flags, from, fromlen));
    }
    int ReceiveMessage(OrbisNetMsghdr* msg, int flags) override {
        return Hold(PosixSocket::ReceiveMessage(msg, flags));
    }
};

// The new owner of a reused id: any receive on it is one meant for the closed socket.
struct NewSocket : TestSocket {
    int receives = 0;
    int ReceivePacket(void*, u32, int, OrbisNetSockaddr*, u32*) override { return ++receives; }
    int ReceiveMessage(OrbisNetMsghdr*, int) override { return ++receives; }
};

static void BindLoopback(OrbisNetId s) {
    OrbisNetSockaddrIn address{};
    address.sin_len = sizeof(address);
    address.sin_family = ORBIS_NET_AF_INET;
    address.sin_addr = htonl(INADDR_LOOPBACK);
    CHECK(sceNetBind(s, reinterpret_cast<OrbisNetSockaddr*>(&address), sizeof(address)) == 0);
}

template <class Receive>
static void ReusedDuringReceive(Receive receive) {
    using namespace std::chrono_literals;
    auto held = std::make_shared<HeldSocket>();
    const auto id = Register(held);
    BindLoopback(id);
    std::promise<std::pair<int, int>> result;
    auto received = result.get_future();
    auto interrupted = held->interrupted.get_future();
    std::thread receiver([&] {
        const int value = receive(id);
        result.set_value({value, *sceNetErrnoLoc()});
    });
    CHECK(interrupted.wait_for(300ms) == std::future_status::timeout); // waiting for data
    CHECK(sceNetSocketClose(id) == 0);
    CHECK(interrupted.wait_for(2s) == std::future_status::ready);
    auto next = std::make_shared<NewSocket>();
    CHECK(Register(next) == id);
    held->let_return.set_value();
    CHECK(received.wait_for(2s) == std::future_status::ready);
    const auto [value, error] = received.get();
    receiver.join();
    CHECK(next->receives == 0); // the new socket was left alone
    CHECK(value < 0);
    CHECK(error == ORBIS_NET_EBADF);
}

static void CloseEndsReceive() {
    using namespace std::chrono_literals;
    const auto id = sceNetSocket("net-socket-test", ORBIS_NET_AF_INET, ORBIS_NET_SOCK_DGRAM, 0);
    CHECK(id >= 0);
    BindLoopback(id);
    std::weak_ptr<Socket> socket = FDTable::Instance()->GetFile(id)->socket;
    std::promise<int> result;
    auto received = result.get_future();
    std::thread receiver([&] {
        char buf[4];
        result.set_value(int(sceNetRecvfrom(id, buf, sizeof(buf), 0, nullptr, nullptr)));
    });
    CHECK(received.wait_for(300ms) == std::future_status::timeout);
    CHECK(sceNetSocketClose(id) == 0);
    CHECK(received.wait_for(2s) == std::future_status::ready);
    CHECK(received.get() < 0);
    receiver.join();
    CHECK(socket.expired());
    CHECK(!FDTable::Instance()->GetFile(id));
}

static void ClosedTwice() {
    auto socket = std::make_shared<TestSocket>();
    socket->close_again = true;
    const auto id = Register(socket);
    CHECK(sceNetSocketClose(id) == 0);
    CHECK(socket->closes == 1);
    CHECK(!FDTable::Instance()->GetFile(id));
}

// A TCP message call that fails must report the error, not hand the error number back as a size.
template <class Call>
static void TcpMessageError(Call call) {
    const auto id = sceNetSocket("net-socket-test", ORBIS_NET_AF_INET, ORBIS_NET_SOCK_STREAM, 0);
    CHECK(id >= 0);
    char data[2][4]{};
    OrbisNetIovec parts[2]{{data[0], sizeof(data[0])}, {data[1], sizeof(data[1])}};
    OrbisNetMsghdr message{};
    message.msg_iov = parts;
    message.msg_iovlen = 1;
    CHECK(call(id, &message) < 0); // not connected
    CHECK(*sceNetErrnoLoc() == ORBIS_NET_ENOTCONN);
    message.msg_iovlen = 2;
    CHECK(call(id, &message) < 0);
    CHECK(sceNetSocketClose(id) == 0);
}

int main(int argc, char** argv) {
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    const std::string_view name = argc == 2 ? argv[1] : "";
    CHECK(sceNetInit() == 0);
    char buf[4]{};
    u32 size = sizeof(buf);
    OrbisNetSockaddr address{};
    if (name == "recv") ClosedDuringCall([&](int s) { return sceNetRecvfrom(s, buf, 4, 0, nullptr, nullptr); });
    else if (name == "send") ClosedDuringCall([&](int s) { return sceNetSendto(s, buf, 4, 0, nullptr, 0); });
    else if (name == "connect") ClosedDuringCall([&](int s) { return sceNetConnect(s, &address, sizeof(address)); });
    else if (name == "getsockopt") ClosedDuringCall([&](int s) { return sceNetGetsockopt(s, 1, 1, buf, &size); });
    else if (name == "reused_before_close") ReusedBeforeClose();
    else if (name == "closed_twice") ClosedTwice();
    else if (name == "close_ends_receive") CloseEndsReceive();
    else if (name == "reused_during_recv") ReusedDuringReceive([](int s) {
        char data[4];
        return int(sceNetRecvfrom(s, data, sizeof(data), 0, nullptr, nullptr));
    });
    else if (name == "reused_during_recvmsg") ReusedDuringReceive([](int s) {
        char data[4];
        OrbisNetIovec part{data, sizeof(data)};
        OrbisNetMsghdr message{};
        message.msg_iov = &part;
        message.msg_iovlen = 1;
        return int(sceNetRecvmsg(s, &message, 0));
    });
    else if (name == "tcp_recvmsg_error") TcpMessageError([](int s, auto* m) { return int(sceNetRecvmsg(s, m, 0)); });
    else if (name == "tcp_sendmsg_error") TcpMessageError([](int s, auto* m) { return sceNetSendmsg(s, m, 0); });
    else CHECK(!"unknown case");
    std::printf("net socket %s passed\n", argv[1]);
    std::fflush(stdout);
    std::_Exit(0);
}
