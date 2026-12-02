// SPDX-FileCopyrightText: Copyright 2025 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#pragma once

#include "common/types.h"
#include "core/libraries/network/net.h"

#include <deque>
#include <memory>
#include <mutex>
#include <vector>

#ifdef _WIN32
#include <wepoll.h>
#endif

#if defined(__linux__) || defined(__APPLE__) || defined(__FreeBSD__)
// ADD libepoll-shim if using freebsd!
#include <sys/epoll.h>
#include <unistd.h>
#endif

namespace Libraries::Net {

#ifdef _WIN32
using epoll_handle = HANDLE;
#else
using epoll_handle = int;
#endif

struct Epoll {
    struct Registration {
        u32 id;
        OrbisNetEpollEvent event;
        u64 token;
    };
    std::shared_ptr<std::mutex> lock = std::make_shared<std::mutex>();
    std::vector<Registration> events{};
    u64 next_token = 1;
    std::string name;
    epoll_handle epoll_fd;
    std::deque<u32> async_resolutions{};

    explicit Epoll(const char* name_) : name(name_), epoll_fd(epoll_create1(0)) {
#ifdef _WIN32
        ASSERT(epoll_fd != nullptr);
#else
        ASSERT(epoll_fd != -1);
#endif
        if (name_ == nullptr) {
            name = "anon";
        }
    }

    bool Destroyed() const noexcept {
        std::scoped_lock guard{*lock};
        return destroyed;
    }

    void Destroy() noexcept {
        std::scoped_lock guard{*lock};
        if (destroyed) {
            return;
        }
        events.clear();
        async_resolutions.clear();
#ifdef _WIN32
        epoll_close(epoll_fd);
        epoll_fd = nullptr;
#else
        close(epoll_fd);
        epoll_fd = -1;
#endif
        destroyed = true;
    }

private:
    bool destroyed{};
};

u32 ConvertEpollEventsIn(u32 orbis_events);
u32 ConvertEpollEventsOut(u32 epoll_events);

class EpollTable {
public:
    EpollTable() = default;
    virtual ~EpollTable() = default;

    int CreateHandle(const char* name);
    void DeleteHandle(int d);
    Epoll* GetEpoll(int d);

private:
    std::vector<Epoll> epolls;
    std::mutex m_mutex;
};

} // namespace Libraries::Net
