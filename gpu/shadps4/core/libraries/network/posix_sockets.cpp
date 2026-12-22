// SPDX-FileCopyrightText: Copyright 2024-2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include <algorithm>
#include <vector>
#include <common/assert.h>
#include "common/error.h"
#include "core/libraries/kernel/file_system.h"
#include "core/libraries/kernel/kernel.h"
#include "net.h"
#ifndef _WIN32
#include <sys/stat.h>
#endif
#include "core/local_service.h"
#include "net_error.h"
#include "sockets.h"
#ifdef _WIN32
#include "core/show24_pvp.h"
#include "show24_versus_rule.h"
#endif

namespace Libraries::Net {

#ifdef _WIN32
#define ERROR_CASE(errname)                                                                        \
    case (WSA##errname):                                                                           \
        *Libraries::Kernel::__Error() = ORBIS_NET_##errname;                                       \
        return -1;
#else
#define ERROR_CASE(errname)                                                                        \
    case (errname):                                                                                \
        *Libraries::Kernel::__Error() = ORBIS_NET_##errname;                                       \
        return -1;
#endif

static int ConvertReturnErrorCode(int retval) {
    if (retval < 0) {
#ifdef _WIN32
        switch (WSAGetLastError()) {
#else
        switch (errno) {
#endif
#ifndef _WIN32 // These errorcodes don't exist in WinSock
            ERROR_CASE(EPERM)
            ERROR_CASE(ENOENT)
            // ERROR_CASE(ESRCH)
            // ERROR_CASE(EIO)
            // ERROR_CASE(ENXIO)
            // ERROR_CASE(E2BIG)
            // ERROR_CASE(ENOEXEC)
            // ERROR_CASE(EDEADLK)
            ERROR_CASE(ENOMEM)
            // ERROR_CASE(ECHILD)
            // ERROR_CASE(EBUSY)
            ERROR_CASE(EEXIST)
            // ERROR_CASE(EXDEV)
            ERROR_CASE(ENODEV)
            // ERROR_CASE(ENOTDIR)
            // ERROR_CASE(EISDIR)
            ERROR_CASE(ENFILE)
            // ERROR_CASE(ENOTTY)
            // ERROR_CASE(ETXTBSY)
            // ERROR_CASE(EFBIG)
            ERROR_CASE(ENOSPC)
            // ERROR_CASE(ESPIPE)
            // ERROR_CASE(EROFS)
            // ERROR_CASE(EMLINK)
            ERROR_CASE(EPIPE)
            // ERROR_CASE(EDOM)
            // ERROR_CASE(ERANGE)
            // ERROR_CASE(ENOLCK)
            // ERROR_CASE(ENOSYS)
            // ERROR_CASE(EIDRM)
            // ERROR_CASE(EOVERFLOW)
            // ERROR_CASE(EILSEQ)
            // ERROR_CASE(ENOTSUP)
            ERROR_CASE(ECANCELED)
            // ERROR_CASE(EBADMSG)
            ERROR_CASE(ENODATA)
            // ERROR_CASE(ENOSR)
            // ERROR_CASE(ENOSTR)
            // ERROR_CASE(ETIME)
#endif
            ERROR_CASE(EINTR)
            ERROR_CASE(EBADF)
            ERROR_CASE(EACCES)
            ERROR_CASE(EFAULT)
            ERROR_CASE(EINVAL)
            ERROR_CASE(EMFILE)
            ERROR_CASE(EWOULDBLOCK)
            ERROR_CASE(EINPROGRESS)
            ERROR_CASE(EALREADY)
            ERROR_CASE(ENOTSOCK)
            ERROR_CASE(EDESTADDRREQ)
            ERROR_CASE(EMSGSIZE)
            ERROR_CASE(EPROTOTYPE)
            ERROR_CASE(ENOPROTOOPT)
            ERROR_CASE(EPROTONOSUPPORT)
#if defined(__APPLE__) || defined(_WIN32)
            ERROR_CASE(EOPNOTSUPP)
#endif
            ERROR_CASE(EAFNOSUPPORT)
            ERROR_CASE(EADDRINUSE)
            ERROR_CASE(EADDRNOTAVAIL)
            ERROR_CASE(ENETDOWN)
            ERROR_CASE(ENETUNREACH)
            ERROR_CASE(ENETRESET)
            ERROR_CASE(ECONNABORTED)
            ERROR_CASE(ECONNRESET)
            ERROR_CASE(ENOBUFS)
            ERROR_CASE(EISCONN)
            ERROR_CASE(ENOTCONN)
            ERROR_CASE(ETIMEDOUT)
            ERROR_CASE(ECONNREFUSED)
            ERROR_CASE(ELOOP)
            ERROR_CASE(ENAMETOOLONG)
            ERROR_CASE(EHOSTUNREACH)
            ERROR_CASE(ENOTEMPTY)
        }
        *Libraries::Kernel::__Error() = ORBIS_NET_EINTERNAL;
        return -1;
    }
    // if it is 0 or positive return it as it is
    return retval;
}

static int ConvertLevels(int level) {
    switch (level) {
    case ORBIS_NET_SOL_SOCKET:
        return SOL_SOCKET;
    case ORBIS_NET_IPPROTO_IP:
        return IPPROTO_IP;
    case ORBIS_NET_IPPROTO_TCP:
        return IPPROTO_TCP;
    case ORBIS_NET_IPPROTO_IPV6:
        return IPPROTO_IPV6;
    }
    return -1;
}

static void convertOrbisNetSockaddrToPosix(const OrbisNetSockaddr* src, sockaddr* dst) {
    if (src == nullptr || dst == nullptr)
        return;
    memset(dst, 0, sizeof(sockaddr));
    const OrbisNetSockaddrIn* src_in = (const OrbisNetSockaddrIn*)src;
    sockaddr_in* dst_in = (sockaddr_in*)dst;
    dst_in->sin_family = src_in->sin_family;
    dst_in->sin_port = src_in->sin_port;
    memcpy(&dst_in->sin_addr, &src_in->sin_addr, 4);
}

static void convertPosixSockaddrToOrbis(sockaddr* src, OrbisNetSockaddr* dst) {
    if (src == nullptr || dst == nullptr)
        return;
    memset(dst, 0, sizeof(OrbisNetSockaddr));
    OrbisNetSockaddrIn* dst_in = (OrbisNetSockaddrIn*)dst;
    sockaddr_in* src_in = (sockaddr_in*)src;
    dst_in->sin_family = static_cast<unsigned char>(src_in->sin_family);
    dst_in->sin_port = src_in->sin_port;
    memcpy(&dst_in->sin_addr, &src_in->sin_addr, 4);
}

// in the local service every socket stays on IPv4 loopback
// (ported from the emulator fork's host_net.cpp, commits 523d2739 and 9c46fff3).
static bool LocalLoopback(const sockaddr* addr) {
    return addr != nullptr && addr->sa_family == AF_INET &&
           (ntohl(reinterpret_cast<const sockaddr_in*>(addr)->sin_addr.s_addr) >> 24) == 127;
}

static bool LocalLoopbackPeer(net_socket s) {
    sockaddr_storage peer{};
    socklen_t len = sizeof(peer);
    return getpeername(s, reinterpret_cast<sockaddr*>(&peer), &len) == 0 &&
           LocalLoopback(reinterpret_cast<const sockaddr*>(&peer));
}

static int LocalUnreachable() {
    *Libraries::Kernel::__Error() = ORBIS_NET_ENETUNREACH;
    return -1;
}

// Winsock can bind an unconnected datagram socket to the wildcard address implicitly.
static bool LocalServiceDatagramEndpoint(net_socket s) {
    int type{};
    socklen_t opt_len = sizeof(type);
    if (getsockopt(s, SOL_SOCKET, SO_TYPE, reinterpret_cast<char*>(&type), &opt_len) != 0) {
        return false;
    }
    if (type != SOCK_DGRAM) {
        return true;
    }
    sockaddr_in endpoint{};
    socklen_t len = sizeof(endpoint);
    const auto* raw = reinterpret_cast<const sockaddr*>(&endpoint);
    if (getsockname(s, reinterpret_cast<sockaddr*>(&endpoint), &len) == 0 && endpoint.sin_port) {
        return LocalLoopback(raw);
    }
    endpoint = {};
    endpoint.sin_family = AF_INET;
    endpoint.sin_addr.s_addr = LocalService::LocalBindAddress();
    if (::bind(s, raw, sizeof(endpoint)) == 0) {
        return true;
    }
    len = sizeof(endpoint);
    return getsockname(s, reinterpret_cast<sockaddr*>(&endpoint), &len) == 0 &&
           LocalLoopback(raw);
}

bool PosixSocket::IsValid() const {
#ifdef _WIN32
    return sock != INVALID_SOCKET;
#else
    return sock != -1;
#endif
}

int PosixSocket::Close() {
    std::scoped_lock lock{m_mutex};
#ifdef _WIN32
    auto out = closesocket(sock);
    if (out == 0) {
        if (const auto generation = versus_generation.load(); generation) {
            Show24::VersusMarkClosed(generation);
        }
    }
#else
    auto out = ::close(sock);
#endif
    return ConvertReturnErrorCode(out);
}

int PosixSocket::Bind(const OrbisNetSockaddr* addr, u32 addrlen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr2;
    convertOrbisNetSockaddrToPosix(addr, &addr2);
#ifdef _WIN32
    auto* in = reinterpret_cast<sockaddr_in*>(&addr2);
    if (socket_type == SOCK_DGRAM && addr2.sa_family == AF_INET &&
        ntohs(in->sin_port) == Show24Versus::GamePort) {
        const auto route = Show24::VersusBindRoute();
        if (route.generation != 0) {
            if (!Show24Versus::CanBind(ntohl(in->sin_addr.s_addr), ntohl(route.address_nbo))) {
                return LocalUnreachable();
            }
            const int off = 0, on = 1;
            if (setsockopt(sock, SOL_SOCKET, SO_REUSEADDR,
                           reinterpret_cast<const char*>(&off), sizeof(off)) != 0 ||
                setsockopt(sock, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
                           reinterpret_cast<const char*>(&on), sizeof(on)) != 0) {
                return ConvertReturnErrorCode(-1);
            }
            in->sin_addr.s_addr = route.address_nbo;
            if (::bind(sock, &addr2, sizeof(sockaddr_in)) != 0) {
                return ConvertReturnErrorCode(-1);
            }
            // The native UDP connection filters foreign sources before any RDP listener can
            // see them. The guest still sends to and receives from its virtual peer.
            versus_generation.store(route.generation);
            in->sin_port = route.port_nbo;
            BOOL report_reset = FALSE;
            DWORD returned = 0;
            WSAIoctl(sock, _WSAIOW(IOC_VENDOR, 12), &report_reset, sizeof(report_reset),
                     nullptr, 0, &returned, nullptr, nullptr);
            const int result = ::connect(sock, &addr2, sizeof(sockaddr_in));
            if (result == 0) {
                Show24::VersusMarkBound(route.generation);
                std::printf("Show 24 PvP: bound gameplay UDP %s:%u to its tunnel on port %u\n",
                            LocalService::LocalAddress(), Show24Versus::GamePort,
                            ntohs(route.port_nbo));
            }
            return ConvertReturnErrorCode(result);
        }
    }
#endif
    if (LocalService::LocalRequested() && !LocalLoopback(&addr2)) {
        auto* in = reinterpret_cast<sockaddr_in*>(&addr2);
        if (addr2.sa_family != AF_INET || in->sin_addr.s_addr != htonl(INADDR_ANY)) {
            return LocalUnreachable();
        }
        in->sin_addr.s_addr = LocalService::LocalBindAddress();
    }
    return ConvertReturnErrorCode(::bind(sock, &addr2, sizeof(sockaddr_in)));
}

int PosixSocket::Listen(int backlog) {
    std::scoped_lock lock{m_mutex};
    if (LocalService::LocalRequested()) {
        sockaddr_storage bound{};
        socklen_t len = sizeof(bound);
        if (getsockname(sock, reinterpret_cast<sockaddr*>(&bound), &len) != 0 ||
            !LocalLoopback(reinterpret_cast<const sockaddr*>(&bound))) {
            return LocalUnreachable();
        }
    }
    return ConvertReturnErrorCode(::listen(sock, backlog));
}

static int convertOrbisFlagsToPosix(int sock_type, int sce_flags) {
    int posix_flags = 0;

    if (sce_flags & ORBIS_NET_MSG_PEEK)
        posix_flags |= MSG_PEEK;
#ifndef _WIN32
    if (sce_flags & ORBIS_NET_MSG_DONTWAIT)
        posix_flags |= MSG_DONTWAIT;
#endif
    // MSG_WAITALL is only valid for stream sockets
    if ((sce_flags & ORBIS_NET_MSG_WAITALL) &&
        ((sock_type == ORBIS_NET_SOCK_STREAM) || (sock_type == ORBIS_NET_SOCK_STREAM_P2P)))
        posix_flags |= MSG_WAITALL;

    return posix_flags;
}

// On Windows, MSG_DONTWAIT is not handled natively by recv/send.
// This function uses select() with zero timeout to simulate non-blocking behavior.
static int socket_is_ready(net_socket sock, bool is_read = true) {
    fd_set fds{};
    FD_ZERO(&fds);
    FD_SET(sock, &fds);
    timeval timeout{0, 0};
#ifdef _WIN32
    const int nfds = 0;
#else
    const int nfds = sock + 1;
#endif
    int res = select(nfds, is_read ? &fds : nullptr, is_read ? nullptr : &fds, nullptr, &timeout);
    if (res == 0) {
        *Libraries::Kernel::__Error() = ORBIS_NET_EWOULDBLOCK;
        return -1;
    } else if (res < 0) {
        return ConvertReturnErrorCode(res);
    }
    return res;
}

#ifdef _WIN32
static bool VersusRouteLive(u64 generation) {
    const auto route = Show24::VersusGetRoute();
    return route.bound && route.generation == generation;
}

static sockaddr VersusGuestPeer() {
    sockaddr peer{};
    auto* in = reinterpret_cast<sockaddr_in*>(&peer);
    in->sin_family = AF_INET;
    in->sin_addr.s_addr = htonl(Show24Versus::GamePeer.addr);
    in->sin_port = htons(Show24Versus::GamePeer.port);
    return peer;
}

static bool VersusGuestDestination(const sockaddr& dest) {
    const auto* in = reinterpret_cast<const sockaddr_in*>(&dest);
    return dest.sa_family == AF_INET &&
           Show24Versus::Endpoint{ntohl(in->sin_addr.s_addr), ntohs(in->sin_port)} ==
               Show24Versus::GamePeer;
}

static bool DatagramBuffers(const OrbisNetMsghdr* msg, std::vector<WSABUF>& buffers, bool sending) {
    constexpr int MaxIov = 1024;
    constexpr ULONG MaxDatagram = 65535;
    if (!msg || msg->msg_iovlen < 0 || msg->msg_iovlen > MaxIov ||
        (msg->msg_iovlen && !msg->msg_iov)) {
        *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
        return false;
    }
    ULONG total = 0;
    for (int i = 0; i < msg->msg_iovlen; ++i) {
        const auto& part = msg->msg_iov[i];
        if (sending && part.iov_len > MaxDatagram - total) {
            *Libraries::Kernel::__Error() = ORBIS_NET_EMSGSIZE;
            return false;
        }
        const auto length = static_cast<ULONG>(std::min<u64>(part.iov_len, MaxDatagram - total));
        total += length;
        buffers.push_back({length, static_cast<char*>(part.iov_base)});
    }
    if (buffers.empty()) {
        buffers.push_back({});
    }
    return true;
}
#endif

int PosixSocket::SendMessage(const OrbisNetMsghdr* msg, int flags) {
    std::scoped_lock lock{m_mutex};
    sockaddr to{};
    const bool named = msg != nullptr && msg->msg_name != nullptr;
    if (named) {
        if (msg->msg_namelen < sizeof(OrbisNetSockaddrIn)) {
            *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
            return -1;
        }
        convertOrbisNetSockaddrToPosix(static_cast<const OrbisNetSockaddr*>(msg->msg_name), &to);
    }
    if (LocalService::LocalRequested()) {
        if (!(named ? LocalLoopback(&to) : LocalLoopbackPeer(sock)) ||
            !LocalServiceDatagramEndpoint(sock)) {
            return LocalUnreachable();
        }
    }

#ifdef _WIN32
    if (socket_type == SOCK_DGRAM) {
        const auto generation = versus_generation.load();
        if (generation && (!VersusRouteLive(generation) ||
                           !(named ? VersusGuestDestination(to) : versus_guest_connected))) {
            return LocalUnreachable();
        }
        std::vector<WSABUF> buffers;
        if (!DatagramBuffers(msg, buffers, true)) {
            return -1;
        }
        if ((flags & ORBIS_NET_MSG_DONTWAIT) && socket_is_ready(sock, false) <= 0) {
            return -1;
        }
        DWORD sent = 0;
        const auto count = static_cast<DWORD>(buffers.size());
        const int result = named && generation == 0 ?
            WSASendTo(sock, buffers.data(), count, &sent, 0, &to, sizeof(sockaddr_in), nullptr,
                      nullptr) :
            WSASend(sock, buffers.data(), count, &sent, 0, nullptr, nullptr);
        return ConvertReturnErrorCode(result == 0 ? static_cast<int>(sent) : result);
    }
    int totalSent = 0;
    bool waitAll = (flags & ORBIS_NET_MSG_WAITALL) != 0;
    bool dontWait = (flags & ORBIS_NET_MSG_DONTWAIT) != 0;

    // stream socket with multiple buffers
    bool use_wsamsg =
        (socket_type == ORBIS_NET_SOCK_STREAM || socket_type == ORBIS_NET_SOCK_STREAM_P2P) &&
        msg->msg_iovlen > 1;

    for (int i = 0; i < msg->msg_iovlen; ++i) {
        char* buf = (char*)msg->msg_iov[i].iov_base;
        size_t remaining = msg->msg_iov[i].iov_len;

        while (remaining > 0) {
            if (dontWait) {
                int ready = socket_is_ready(sock, false);
                if (ready <= 0)
                    return ready;
            }

            int sent = 0;
            if (use_wsamsg) {
                // only call WSASendMsg if we have multiple buffers
                LPFN_WSASENDMSG wsasendmsg = nullptr;
                GUID guid = WSAID_WSASENDMSG;
                DWORD bytes = 0;
                if (WSAIoctl(sock, SIO_GET_EXTENSION_FUNCTION_POINTER, &guid, sizeof(guid),
                             &wsasendmsg, sizeof(wsasendmsg), &bytes, nullptr, nullptr) != 0) {
                    // fallback to send()
                    sent = ::send(sock, buf, remaining, 0);
                    if (sent == SOCKET_ERROR)
                        return ConvertReturnErrorCode(sent);
                } else {
                    DWORD bytesSent = 0;
                    int res = wsasendmsg(
                        sock, reinterpret_cast<LPWSAMSG>(const_cast<OrbisNetMsghdr*>(msg)), 0,
                        &bytesSent, nullptr, nullptr);
                    if (res == SOCKET_ERROR)
                        return ConvertReturnErrorCode(res);
                    sent = bytesSent;
                }
            } else {
                sent = ::send(sock, buf, remaining, 0);
                if (sent == SOCKET_ERROR)
                    return ConvertReturnErrorCode(sent);
            }

            totalSent += sent;
            remaining -= sent;
            buf += sent;

            if (!waitAll)
                break;
        }
    }

    return totalSent;

#else
    int native_flags = convertOrbisFlagsToPosix(socket_type, flags);
    int res = sendmsg(sock, reinterpret_cast<const msghdr*>(msg), native_flags);
    return ConvertReturnErrorCode(res);
#endif
}

int PosixSocket::SendPacket(const void* msg, u32 len, int flags, const OrbisNetSockaddr* to,
                            u32 tolen) {
    std::scoped_lock lock{m_mutex};
    int res = 0;
#ifdef _WIN32
    if (flags & ORBIS_NET_MSG_DONTWAIT) {
        res = socket_is_ready(sock, false);
        if (res <= 0)
            return res;
    }
#endif
    const auto posix_flags = convertOrbisFlagsToPosix(socket_type, flags);
#ifdef _WIN32
    if (const auto generation = versus_generation.load(); generation != 0) {
        sockaddr dest{};
        if (to && tolen >= sizeof(OrbisNetSockaddrIn)) {
            convertOrbisNetSockaddrToPosix(to, &dest);
        }
        if (!VersusRouteLive(generation) ||
            !(to ? VersusGuestDestination(dest) : versus_guest_connected)) {
            return LocalUnreachable();
        }
        return ConvertReturnErrorCode(::send(sock, static_cast<const char*>(msg), len, posix_flags));
    }
#endif
    if (LocalService::LocalRequested()) {
        sockaddr dest{};
        convertOrbisNetSockaddrToPosix(to, &dest);
        if (!(to != nullptr ? LocalLoopback(&dest) : LocalLoopbackPeer(sock)) ||
            !LocalServiceDatagramEndpoint(sock)) {
            return LocalUnreachable();
        }
    }
    if (to == nullptr) {
        res = send(sock, (const char*)msg, len, posix_flags);
    } else {
        sockaddr addr{};
        convertOrbisNetSockaddrToPosix(to, &addr);
        res = sendto(sock, (const char*)msg, len, posix_flags, &addr, tolen);
    }
    return ConvertReturnErrorCode(res);
}

int PosixSocket::ReceiveMessage(OrbisNetMsghdr* msg, int flags) {
    std::scoped_lock lock{receive_mutex};

#ifdef _WIN32
    if (socket_type == SOCK_DGRAM) {
        if (LocalService::LocalRequested() && !LocalServiceDatagramEndpoint(sock)) {
            return LocalUnreachable();
        }
        const auto generation = versus_generation.load();
        if (generation && !VersusRouteLive(generation)) {
            return LocalUnreachable();
        }
        std::vector<WSABUF> buffers;
        if (!DatagramBuffers(msg, buffers, false)) {
            return -1;
        }
        if ((flags & ORBIS_NET_MSG_DONTWAIT) && socket_is_ready(sock) <= 0) {
            return -1;
        }
        DWORD received = 0;
        DWORD native_flags = convertOrbisFlagsToPosix(socket_type, flags);
        sockaddr from{};
        int from_len = sizeof(from);
        const int result = generation ?
            WSARecv(sock, buffers.data(), static_cast<DWORD>(buffers.size()),
                    &received, &native_flags, nullptr, nullptr) :
            WSARecvFrom(sock, buffers.data(), static_cast<DWORD>(buffers.size()),
                        &received, &native_flags, &from, &from_len, nullptr, nullptr);
        const bool truncated = result != 0 && WSAGetLastError() == WSAEMSGSIZE;
        if (result != 0 && !truncated) {
            return ConvertReturnErrorCode(result);
        }
        if (truncated) {
            received = 0;
            for (const auto& part : buffers) {
                received += part.len;
            }
        }
        if (generation) {
            if (!VersusRouteLive(generation)) {
                return LocalUnreachable();
            }
            from = VersusGuestPeer();
        }
        if (msg->msg_name && msg->msg_namelen >= sizeof(OrbisNetSockaddrIn)) {
            convertPosixSockaddrToOrbis(&from, static_cast<OrbisNetSockaddr*>(msg->msg_name));
            msg->msg_namelen = sizeof(OrbisNetSockaddrIn);
        }
        constexpr int OrbisMsgTrunc = 0x10;
        msg->msg_flags = truncated ? OrbisMsgTrunc : 0;
        return static_cast<int>(received);
    }
    int totalReceived = 0;
    bool waitAll = (flags & ORBIS_NET_MSG_WAITALL) != 0;
    bool dontWait = (flags & ORBIS_NET_MSG_DONTWAIT) != 0;

    // stream socket with multiple buffers
    bool use_wsarecvmsg =
        (socket_type == ORBIS_NET_SOCK_STREAM || socket_type == ORBIS_NET_SOCK_STREAM_P2P) &&
        msg->msg_iovlen > 1;

    for (int i = 0; i < msg->msg_iovlen; ++i) {
        char* buf = (char*)msg->msg_iov[i].iov_base;
        size_t remaining = msg->msg_iov[i].iov_len;

        while (remaining > 0) {
            // emulate DONTWAIT
            if (dontWait) {
                int ready = socket_is_ready(sock, true);
                if (ready <= 0)
                    return ready; // returns ORBIS_NET_ERROR_EWOULDBLOCK or error
            }

            int received = 0;
            if (use_wsarecvmsg) {
                // only call WSARecvMsg if multiple buffers + stream
                LPFN_WSARECVMSG wsarecvmsg = nullptr;
                GUID guid = WSAID_WSARECVMSG;
                DWORD bytes = 0;
                if (WSAIoctl(sock, SIO_GET_EXTENSION_FUNCTION_POINTER, &guid, sizeof(guid),
                             &wsarecvmsg, sizeof(wsarecvmsg), &bytes, nullptr, nullptr) != 0) {
                    // fallback to recv()
                    received = ::recv(sock, buf, remaining, 0);
                    if (received == SOCKET_ERROR)
                        return ConvertReturnErrorCode(received);
                } else {
                    DWORD bytesReceived = 0;
                    int res = wsarecvmsg(sock, reinterpret_cast<LPWSAMSG>(msg), &bytesReceived,
                                         nullptr, nullptr);
                    if (res == SOCKET_ERROR)
                        return ConvertReturnErrorCode(res);
                    received = bytesReceived;
                }
            } else {
                // fallback to recv() for UDP or single-buffer
                received = ::recv(sock, buf, remaining, 0);
                if (received == SOCKET_ERROR)
                    return ConvertReturnErrorCode(received);
            }

            totalReceived += received;
            remaining -= received;
            buf += received;

            // stop after first receive if WAITALL is not set
            if (!waitAll)
                break;
        }
    }

    return totalReceived;

#else
    int native_flags = convertOrbisFlagsToPosix(socket_type, flags);
    int res = recvmsg(sock, reinterpret_cast<msghdr*>(msg), native_flags);
    return ConvertReturnErrorCode(res);
#endif
}

int PosixSocket::ReceivePacket(void* buf, u32 len, int flags, OrbisNetSockaddr* from,
                               u32* fromlen) {
    std::scoped_lock lock{receive_mutex};
    int res = 0;
#ifdef _WIN32
    if (flags & ORBIS_NET_MSG_DONTWAIT) {
        res = socket_is_ready(sock);
        if (res <= 0)
            return res;
    }
#endif
    const auto posix_flags = convertOrbisFlagsToPosix(socket_type, flags);
    if (LocalService::LocalRequested() && !LocalServiceDatagramEndpoint(sock)) {
        return LocalUnreachable();
    }
#ifdef _WIN32
    if (const auto generation = versus_generation.load(); generation != 0) {
        if (!VersusRouteLive(generation)) {
            return LocalUnreachable();
        }
        res = ::recv(sock, static_cast<char*>(buf), len, posix_flags);
        if (res >= 0) {
            if (!VersusRouteLive(generation)) {
                return LocalUnreachable();
            }
            if (from && fromlen && *fromlen >= sizeof(OrbisNetSockaddrIn)) {
                auto peer = VersusGuestPeer();
                convertPosixSockaddrToOrbis(&peer, from);
                *fromlen = sizeof(OrbisNetSockaddrIn);
            }
        }
        return ConvertReturnErrorCode(res);
    }
#endif
    if (from == nullptr) {
        res = recv(sock, (char*)buf, len, posix_flags);
    } else {
        sockaddr addr{};
        socklen_t addrlen = sizeof(addr);
        res = recvfrom(sock, (char*)buf, len, posix_flags, &addr, &addrlen);
        if (res >= 0 && (!fromlen || *fromlen >= sizeof(OrbisNetSockaddrIn))) {
            convertPosixSockaddrToOrbis(&addr, from);
        }
        if (res >= 0 && fromlen) {
            *fromlen = sizeof(OrbisNetSockaddrIn);
        }
    }

    return ConvertReturnErrorCode(res);
}

SocketPtr PosixSocket::Accept(OrbisNetSockaddr* addr, u32* addrlen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr2;
    socklen_t len = sizeof(addr2);
    net_socket new_socket = ::accept(sock, &addr2, &len);
#ifdef _WIN32
    if (new_socket != INVALID_SOCKET) {
#else
    if (new_socket >= 0) {
#endif
        if (LocalService::LocalRequested() && !LocalLoopbackPeer(new_socket)) {
#ifdef _WIN32
            closesocket(new_socket);
#else
            ::close(new_socket);
#endif
            LocalUnreachable();
            return nullptr;
        }
        if (addr && addrlen) {
            convertPosixSockaddrToOrbis(&addr2, addr);
            *addrlen = sizeof(OrbisNetSockaddrIn);
        }
        return std::make_shared<PosixSocket>(new_socket);
    }
    ConvertReturnErrorCode(new_socket);
    return nullptr;
}

int PosixSocket::Connect(const OrbisNetSockaddr* addr, u32 namelen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr2;
    convertOrbisNetSockaddrToPosix(addr, &addr2);
#ifdef _WIN32
    if (const auto generation = versus_generation.load(); generation != 0) {
        if (!addr || namelen < sizeof(OrbisNetSockaddrIn) || !VersusRouteLive(generation) ||
            !VersusGuestDestination(addr2)) {
            return LocalUnreachable();
        }
        versus_guest_connected = true;
        return 0;
    }
#endif
    if (LocalService::LocalRequested() && !LocalLoopback(&addr2)) {
        LOG_INFO(Lib_Net, "Local service: connect outside loopback refused");
        return LocalUnreachable();
    }
    int result = ::connect(sock, &addr2, sizeof(sockaddr_in));
#ifdef _WIN32
    // Winsock returns EWOULDBLOCK where real hardware returns EINPROGRESS
    // Step in here on errors to address this.
    if (result == -1) {
        if (WSAGetLastError() == WSAEWOULDBLOCK) {
            WSASetLastError(WSAEINPROGRESS);
        }
    }
#endif
    LOG_DEBUG(Lib_Net, "raw connect result = {}, errno = {}", result,
              result == -1 ? Common::GetLastErrorMsg() : "none");
    return ConvertReturnErrorCode(result);
}

int PosixSocket::GetSocketAddress(OrbisNetSockaddr* name, u32* namelen) {
    std::scoped_lock lock{m_mutex};
    sockaddr addr;
    convertOrbisNetSockaddrToPosix(name, &addr);
    if (name != nullptr) {
        *namelen = sizeof(sockaddr_in);
    }
    int res = getsockname(sock, &addr, (socklen_t*)namelen);
    if (res >= 0) {
        convertPosixSockaddrToOrbis(&addr, name);
        *namelen = sizeof(OrbisNetSockaddrIn);
    }
    return ConvertReturnErrorCode(res);
}

#define CASE_SETSOCKOPT(opt)                                                                       \
    case ORBIS_NET_##opt:                                                                          \
        return ConvertReturnErrorCode(                                                             \
            setsockopt(sock, native_level, opt, (const char*)optval, optlen))

#define CASE_SETSOCKOPT_VALUE(opt, value)                                                          \
    case opt:                                                                                      \
        if (optlen != sizeof(*value)) {                                                            \
            *Libraries::Kernel::__Error() = ORBIS_NET_EFAULT;                                      \
            return -1;                                                                             \
        }                                                                                          \
        memcpy(value, optval, optlen);                                                             \
        return 0

int PosixSocket::SetSocketOptions(int level, int optname, const void* optval, u32 optlen) {
    std::scoped_lock lock{m_mutex};
    s32 native_level = ConvertLevels(level);
    ::linger native_linger;
    if (native_level == SOL_SOCKET) {
        switch (optname) {
            CASE_SETSOCKOPT(SO_REUSEADDR);
            CASE_SETSOCKOPT(SO_KEEPALIVE);
            CASE_SETSOCKOPT(SO_BROADCAST);
            CASE_SETSOCKOPT(SO_SNDBUF);
            CASE_SETSOCKOPT(SO_RCVBUF);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_CONNECTTIMEO, &sockopt_so_connecttimeo);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_REUSEPORT, &sockopt_so_reuseport);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_USECRYPTO, &sockopt_so_usecrypto);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_SO_USESIGNATURE, &sockopt_so_usesignature);
        case ORBIS_NET_SO_SNDTIMEO:
        case ORBIS_NET_SO_RCVTIMEO: {
            if (optlen != sizeof(int)) {
                *Libraries::Kernel::__Error() = ORBIS_NET_ERROR_EFAULT;
                return -1;
            }
            std::vector<char> val;
            const auto optname_nat = (optname == ORBIS_NET_SO_SNDTIMEO) ? SO_SNDTIMEO : SO_RCVTIMEO;
            int timeout_us = *(const int*)optval;
#ifdef _WIN32
            DWORD timeout = timeout_us / 1000;
#else
            timeval timeout{.tv_sec = timeout_us / 1000000, .tv_usec = timeout_us % 1000000};
#endif
            val.insert(val.end(), (char*)&timeout, (char*)&timeout + sizeof(timeout));
            optlen = sizeof(timeout);
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, optname_nat, val.data(), optlen));
        }
        case ORBIS_NET_SO_ONESBCAST: {

            if (optlen != sizeof(sockopt_so_onesbcast)) {
                *Libraries::Kernel::__Error() = ORBIS_NET_ERROR_EFAULT;
                return -1;
            }
            memcpy(&sockopt_so_onesbcast, optval, optlen);
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, SO_BROADCAST, (const char*)optval, optlen));
        }
        case ORBIS_NET_SO_TYPE:
        case ORBIS_NET_SO_ERROR: {
            *Libraries::Kernel::__Error() = ORBIS_NET_ENOPROTOOPT;
            return -1;
        }
        case ORBIS_NET_SO_LINGER: {
            if (socket_type != ORBIS_NET_SOCK_STREAM) {
                *Libraries::Kernel::__Error() = ORBIS_NET_EPROCUNAVAIL;
                return -1;
            }
            if (optlen < sizeof(OrbisNetLinger)) {
                LOG_ERROR(Lib_Net, "size missmatched! optlen = {} OrbisNetLinger={}", optlen,
                          sizeof(OrbisNetLinger));
                *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
                return -1;
            }

            const void* native_val = &native_linger;
            u32 native_len = sizeof(native_linger);
            native_linger.l_onoff = reinterpret_cast<const OrbisNetLinger*>(optval)->l_onoff;
            native_linger.l_linger = reinterpret_cast<const OrbisNetLinger*>(optval)->l_linger;
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, SO_LINGER, (const char*)native_val, native_len));
        }

        case ORBIS_NET_SO_NAME:
            *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
            return -1; // don't support set for name
        case ORBIS_NET_SO_NBIO: {
            if (optlen < sizeof(sockopt_so_nbio)) {
                *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
                return -1;
            } else {
                memcpy(&sockopt_so_nbio, optval, sizeof(sockopt_so_nbio));
            }
#ifdef _WIN32
            static_assert(sizeof(u_long) == sizeof(sockopt_so_nbio),
                          "type used for ioctlsocket value does not have the expected size");
            return ConvertReturnErrorCode(ioctlsocket(sock, FIONBIO, (u_long*)&sockopt_so_nbio));
#else
            return ConvertReturnErrorCode(ioctl(sock, FIONBIO, &sockopt_so_nbio));
#endif
        }
        case ORBIS_NET_SO_ACCEPTTIMEO:
            LOG_ERROR(Lib_Net, "Unhandled option ORBIS_NET_SO_ACCEPTTIMEO");
            return ORBIS_OK;
        }
    } else if (native_level == IPPROTO_IP) {
        switch (optname) {
            // CASE_SETSOCKOPT(IP_HDRINCL);
            CASE_SETSOCKOPT(IP_TOS);
            CASE_SETSOCKOPT(IP_TTL);
            CASE_SETSOCKOPT(IP_MULTICAST_IF);
            CASE_SETSOCKOPT(IP_MULTICAST_TTL);
            CASE_SETSOCKOPT(IP_MULTICAST_LOOP);
            CASE_SETSOCKOPT(IP_ADD_MEMBERSHIP);
            CASE_SETSOCKOPT(IP_DROP_MEMBERSHIP);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_IP_TTLCHK, &sockopt_ip_ttlchk);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_IP_MAXTTL, &sockopt_ip_maxttl);
        case ORBIS_NET_IP_HDRINCL: {
            if (socket_type != ORBIS_NET_SOCK_RAW) {
                *Libraries::Kernel::__Error() = ORBIS_NET_EPROCUNAVAIL;
                return -1;
            }
            return ConvertReturnErrorCode(
                setsockopt(sock, native_level, optname, (const char*)optval, optlen));
        }
        }
    } else if (native_level == IPPROTO_TCP) {
        switch (optname) {
            CASE_SETSOCKOPT(TCP_NODELAY);
            CASE_SETSOCKOPT(TCP_MAXSEG);
            CASE_SETSOCKOPT_VALUE(ORBIS_NET_TCP_MSS_TO_ADVERTISE, &sockopt_tcp_mss_to_advertise);
        }
    }

    UNREACHABLE_MSG("Unknown level ={} optname ={}", level, optname);
    return 0;
}

#define CASE_GETSOCKOPT(opt)                                                                       \
    case ORBIS_NET_##opt: {                                                                        \
        socklen_t optlen_temp = *optlen;                                                           \
        auto retval = ConvertReturnErrorCode(                                                      \
            getsockopt(sock, native_level, opt, (char*)optval, &optlen_temp));                     \
        *optlen = optlen_temp;                                                                     \
        return retval;                                                                             \
    }
#define CASE_GETSOCKOPT_VALUE(opt, value)                                                          \
    case opt:                                                                                      \
        if (*optlen < sizeof(value)) {                                                             \
            *optlen = sizeof(value);                                                               \
            *Libraries::Kernel::__Error() = ORBIS_NET_EFAULT;                                      \
            return -1;                                                                             \
        }                                                                                          \
        *optlen = sizeof(value);                                                                   \
        *(decltype(value)*)optval = value;                                                         \
        return 0;

int PosixSocket::GetSocketOptions(int level, int optname, void* optval, u32* optlen) {
    std::scoped_lock lock{m_mutex};
    s32 native_level = ConvertLevels(level);
    if (native_level == SOL_SOCKET) {
        switch (optname) {
            CASE_GETSOCKOPT(SO_REUSEADDR);
            CASE_GETSOCKOPT(SO_KEEPALIVE);
            CASE_GETSOCKOPT(SO_BROADCAST);
            CASE_GETSOCKOPT(SO_LINGER);
            CASE_GETSOCKOPT(SO_SNDBUF);
            CASE_GETSOCKOPT(SO_RCVBUF);
            CASE_GETSOCKOPT(SO_SNDTIMEO);
            CASE_GETSOCKOPT(SO_RCVTIMEO);
            CASE_GETSOCKOPT(SO_ERROR);
            CASE_GETSOCKOPT(SO_TYPE);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_NBIO, sockopt_so_nbio);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_CONNECTTIMEO, sockopt_so_connecttimeo);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_REUSEPORT, sockopt_so_reuseport);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_ONESBCAST, sockopt_so_onesbcast);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_USECRYPTO, sockopt_so_usecrypto);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_USESIGNATURE, sockopt_so_usesignature);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_SO_NAME,
                                  (char)0); // writes an empty string to the output buffer
        case ORBIS_NET_SO_ERROR_EX: {
            socklen_t optlen_temp = *optlen;
            auto retval = ConvertReturnErrorCode(
                getsockopt(sock, level, SO_ERROR, (char*)optval, &optlen_temp));
            *optlen = optlen_temp;
            if (retval < 0) {
                s32 r = *Libraries::Kernel::__Error();
                *Libraries::Kernel::__Error() = 0;
                return r;
            }
            return retval;
        }
        }
    } else if (native_level == IPPROTO_IP) {
        switch (optname) {
            CASE_GETSOCKOPT(IP_HDRINCL);
            CASE_GETSOCKOPT(IP_TOS);
            CASE_GETSOCKOPT(IP_TTL);
            CASE_GETSOCKOPT(IP_MULTICAST_IF);
            CASE_GETSOCKOPT(IP_MULTICAST_TTL);
            CASE_GETSOCKOPT(IP_MULTICAST_LOOP);
            CASE_GETSOCKOPT(IP_ADD_MEMBERSHIP);
            CASE_GETSOCKOPT(IP_DROP_MEMBERSHIP);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_IP_TTLCHK, sockopt_ip_ttlchk);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_IP_MAXTTL, sockopt_ip_maxttl);
        }
    } else if (native_level == IPPROTO_TCP) {
        switch (optname) {
            CASE_GETSOCKOPT(TCP_NODELAY);
            CASE_GETSOCKOPT(TCP_MAXSEG);
            CASE_GETSOCKOPT_VALUE(ORBIS_NET_TCP_MSS_TO_ADVERTISE, sockopt_tcp_mss_to_advertise);
        }
    }
    UNREACHABLE_MSG("Unknown level ={} optname ={}", level, optname);
    return 0;
}

int PosixSocket::GetPeerName(OrbisNetSockaddr* name, u32* namelen) {
    std::scoped_lock lock{m_mutex};

#ifdef _WIN32
    if (const auto generation = versus_generation.load(); generation != 0) {
        if (!VersusRouteLive(generation) || !versus_guest_connected) {
            *Libraries::Kernel::__Error() = ORBIS_NET_ENOTCONN;
            return -1;
        }
        if (!name || !namelen || *namelen < sizeof(OrbisNetSockaddrIn)) {
            *Libraries::Kernel::__Error() = ORBIS_NET_EINVAL;
            return -1;
        }
        auto peer = VersusGuestPeer();
        convertPosixSockaddrToOrbis(&peer, name);
        *namelen = sizeof(OrbisNetSockaddrIn);
        return 0;
    }
#endif
    sockaddr addr;
    convertOrbisNetSockaddrToPosix(name, &addr);
    if (name != nullptr) {
        *namelen = sizeof(sockaddr_in);
    }
    int res = ::getpeername(sock, &addr, (socklen_t*)namelen);
    if (res >= 0) {
        convertPosixSockaddrToOrbis(&addr, name);
        *namelen = sizeof(OrbisNetSockaddrIn);
    }
    return ConvertReturnErrorCode(res);
}

int PosixSocket::fstat(Libraries::Kernel::OrbisKernelStat* sb) {
#ifdef _WIN32
    LOG_ERROR(Lib_Net, "(STUBBED) called");
    sb->st_mode = 0000777u | 0140000u;
    return 0;
#else
    struct stat st{};
    int result = ::fstat(sock, &st);
    sb->st_mode = 0000777u | 0140000u;
    sb->st_size = st.st_size;
    sb->st_blocks = st.st_blocks;
    sb->st_blksize = st.st_blksize;
    // sb->st_flags = st.st_flags;
    return ConvertReturnErrorCode(result);
#endif
}

} // namespace Libraries::Net