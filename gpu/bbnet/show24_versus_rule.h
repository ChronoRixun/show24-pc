// SPDX-License-Identifier: GPL-2.0-or-later
// The guest's gameplay endpoint and the fixed tunnel route, in host byte order.
#pragma once

#include <cstdint>
#include <string>
#include <string_view>

namespace Show24Versus {

inline constexpr uint16_t GamePort = 3450;
inline constexpr uint32_t VirtualPeer = 0x7f4d4d4d; // 127.77.77.77

enum class Role : uint8_t { Host, Join };

struct Endpoint {
    uint32_t addr{};
    uint16_t port{};
    bool operator==(const Endpoint&) const = default;
};

inline constexpr Endpoint GamePeer{VirtualPeer, GamePort};

inline bool IsLoopback(uint32_t addr) {
    return (addr >> 24) == 127;
}

// A single unicast IPv4 host: not 0/8, not multicast (224/4), not reserved (240/4, including
// the limited broadcast address).
inline bool IsUnicast(uint32_t addr) {
    const uint32_t top = addr >> 24;
    return top != 0 && top < 224;
}

// Strict dotted quad, four decimal parts 0..255 without signs, spaces or leading zeros.
inline bool ParseAddress(std::string_view text, uint32_t& out) {
    uint32_t value = 0;
    int parts = 0;
    size_t at = 0;
    while (parts < 4) {
        size_t end = at;
        while (end < text.size() && text[end] >= '0' && text[end] <= '9') {
            ++end;
        }
        const size_t digits = end - at;
        if (digits == 0 || digits > 3 || (digits > 1 && text[at] == '0')) {
            return false;
        }
        uint32_t part = 0;
        for (size_t i = at; i < end; ++i) {
            part = part * 10 + static_cast<uint32_t>(text[i] - '0');
        }
        if (part > 255) {
            return false;
        }
        value = (value << 8) | part;
        ++parts;
        if (parts < 4) {
            if (end >= text.size() || text[end] != '.') {
                return false;
            }
            at = end + 1;
        } else if (end != text.size()) {
            return false;
        }
    }
    out = value;
    return true;
}


inline bool CanBind(uint32_t requested, uint32_t instance) {
    return requested == 0 || requested == instance || requested == 0x7f000001;
}

inline std::string AddressText(uint32_t addr) {
    return std::to_string(addr >> 24) + "." + std::to_string((addr >> 16) & 0xff) + "." +
           std::to_string((addr >> 8) & 0xff) + "." + std::to_string(addr & 0xff);
}

} // namespace Show24Versus
