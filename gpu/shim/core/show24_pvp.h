// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <array>
#include <string>
#include "common/types.h"

namespace Show24 {

// A route exists only while handling a matched GameSession and its teardown. Socket
// objects retain the generation so an old socket cannot fall back to unfiltered I/O.
struct VersusRoute {
    u64 generation{};
    u32 address_nbo{};
    u16 port_nbo{};
    bool bound{};
};

bool VersusArm(u16 tunnel_port);
// The verified RDP constructor binds synchronously on the session-dispatch thread.
VersusRoute VersusBindRoute();
void VersusFinishBind();
void VersusDisarm();
VersusRoute VersusGetRoute();
void VersusMarkBound(u64 generation);
void VersusMarkClosed(u64 generation);

bool RelayTunnelStart(const std::string& match_prefix, const std::string& credential,
                      u32 relay_addr, u16 relay_port, bool host, u16 game_port,
                      u16& tunnel_port, std::string& why);
void RelayTunnelStop();
bool RelayTunnelReady();
bool RelayTunnelReadyFor(const std::array<u8, 16>& match, bool host, u16 tunnel_port);

} // namespace Show24
