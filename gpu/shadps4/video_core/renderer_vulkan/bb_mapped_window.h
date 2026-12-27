// SPDX-FileCopyrightText: Copyright 2026 ChronoRixun
// SPDX-License-Identifier: GPL-2.0-or-later

#pragma once

#include <tuple>
#include <utility>

#include <boost/icl/interval_set.hpp>

#include "common/types.h"

namespace Vulkan {

/// The mapped range [low, high) that holds the address, {0, 0} if none does.
inline std::pair<VAddr, VAddr> RangeAround(const boost::icl::interval_set<VAddr>& ranges,
                                           VAddr address) {
    const auto range = ranges.find(address);
    if (range == ranges.end()) {
        return {};
    }
    return {boost::icl::first(*range), boost::icl::last(*range) + 1};
}

/// Whether textures lie in mapped guest memory, for many of them in a row (the 1,024 entries of MLB
/// The Show 24's crowd table, each time it is bound). Most lie in the same mapped range, so that range
/// is remembered and looked up again only when a texture is outside it. Keep it for one table only:
/// memory can be unmapped later.
class MappedWindow {
public:
    /// around(address) returns the mapped range [low, high) that holds the address, or {0, 0}.
    template <typename Around>
    bool Holds(VAddr address, u64 size, Around&& around) {
        if (size == 0 || address + size < address) {
            return false;
        }
        if (address < low || address + size > high) {
            std::tie(low, high) = std::pair<VAddr, VAddr>(around(address));
        }
        return address >= low && address + size <= high;
    }

private:
    VAddr low{};
    VAddr high{};
};

} // namespace Vulkan
