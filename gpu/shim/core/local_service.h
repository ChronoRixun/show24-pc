// SPDX-License-Identifier: GPL-2.0-or-later
// Local service: points a supported game's online services at a server on this machine.
// Everything here is inert unless the loader was started with --local-service-ca (or the older
// --show23-local-ca) and the title and main executable matched a known build
// (gpu/bbnet/local_service.cpp). Other titles and builds keep their behaviour.
#pragma once

#include <string_view>
#include "common/types.h"

namespace LocalService {
inline constexpr const char* LocalOnlineId = "ScoutLocal";
inline constexpr u64 LocalAccountId = 0x0123456789abcdefULL;
inline constexpr const char* LocalAuthCode = "ScoutLocalAuthCode0001";
inline constexpr s32 LocalIssuerId = 256;

// A CA was given on the command line (set before any library registers).
bool LocalRequested();
// The title and executable passed verification and the local CA is installed in the image.
bool LocalActive();
// The game's service names and loopback literals resolve to loopback (the title's own loopback
// address for its service names, network byte order); false for anything else.
bool ResolveLoopback(std::string_view host, u32& address_nbo);
// The verified instance's service address, or the title's default address.
const char* LocalAddress();
// Localhost and wildcard binds use the explicit instance, or 127.0.0.1 by default.
const char* LocalhostAddress();
u32 LocalBindAddress(); // network byte order
// The account id the console libraries report for the local player: BB_LOCAL_ACCOUNT_ID
// (decimal, 1 .. 2^31-1) when set, else LocalAccountId. Two players who meet in a head-to-head
// lobby need different ids; the local server signs the game in under the same number.
u64 AccountId();
u16 GamePort();
u16 WebPort();
} // namespace LocalService
