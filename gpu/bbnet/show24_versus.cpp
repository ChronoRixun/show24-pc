// SPDX-License-Identifier: GPL-2.0-or-later
#include "core/show24_pvp.h"

#include <mutex>
#ifdef _WIN32
#include <winsock2.h>
#else
#include <arpa/inet.h>
#endif

#include "core/local_service.h"

namespace Show24 {
namespace {
std::mutex mutex;
VersusRoute route;
u64 generation{};
} // namespace

bool VersusArm(u16 tunnel_port) {
    u32 address{};
    if (!tunnel_port || !LocalService::LocalActive() ||
        !LocalService::ResolveLoopback(LocalService::LocalAddress(), address)) {
        return false;
    }
    std::scoped_lock guard{mutex};
    if (route.generation != 0) {
        return false;
    }
    route = {++generation, address, htons(tunnel_port)};
    return true;
}

void VersusDisarm() {
    std::scoped_lock guard{mutex};
    route = {};
}

VersusRoute VersusGetRoute() {
    std::scoped_lock guard{mutex};
    return route;
}
void VersusMarkBound(u64 bound_generation) {
    std::scoped_lock guard{mutex};
    if (route.generation == bound_generation) {
        route.bound = true;
    }
}
} // namespace Show24
