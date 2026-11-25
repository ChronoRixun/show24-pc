// SPDX-License-Identifier: GPL-2.0-or-later
// MLB The Show 23 (CUSA35521, version 01.00) local service. Everything here is inert unless
// the loader was started with --show23-local-ca and the title and main executable verified;
// other titles (Show 24 included) keep their behaviour.
#pragma once

#include <string_view>
#include "common/types.h"

namespace Show23 {
inline constexpr const char* LocalOnlineId = "ScoutLocal";
inline constexpr u64 LocalAccountId = 0x0123456789abcdefULL;
inline constexpr const char* LocalAuthCode = "ScoutLocalAuthCode0001";
inline constexpr s32 LocalIssuerId = 256;
inline constexpr u16 LocalGamePort = 10000;
inline constexpr u16 LocalWebPort = 10080;

// --show23-local-ca was given (set before any library registers).
bool LocalRequested();
// The title and executable passed verification and the local CA is installed in the image.
bool LocalActive();
// Loopback names for the game's service hosts; false for anything else.
bool ResolveLoopback(std::string_view host, u32& address_nbo);
} // namespace Show23
