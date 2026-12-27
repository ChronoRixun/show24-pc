// SPDX-License-Identifier: GPL-2.0-or-later
// Bindings that have to stay empty: entries of a texture table over memory that isn't mapped, and the
// kind of an empty binding.
#include <cstdio>

#include "shader_recompiler/resource.h"
#include "video_core/renderer_vulkan/bb_mapped_window.h"
#include "video_core/renderer_vulkan/vk_scheduler.h"
#include "video_core/texture_cache/texture_cache.h"

using Vulkan::MappedWindow;
using Desc = VideoCore::TextureCache::ImageDesc;
using Type = VideoCore::TextureCache::BindingType;

static unsigned checks, failed;
#define CHECK(...) do {                                                              \
    ++checks;                                                                        \
    if (!(__VA_ARGS__)) {                                                             \
        ++failed;                                                                    \
        std::printf("FAILED line %d: %s\n", __LINE__, #__VA_ARGS__);                 \
    }                                                                                \
} while (false)

int main() {
    // The game's two large ranges, put together from pieces like the engine gets them.
    boost::icl::interval_set<VAddr> ranges;
    using Range = decltype(ranges)::interval_type;
    for (VAddr at = 0x8000000000; at < 0x8100000000; at += 0x10000000) {
        ranges += Range::right_open(at, at + 0x10000000);
    }
    ranges += Range::right_open(0x1000000000, 0x1040000000);
    CHECK(Vulkan::RangeAround(ranges, 0x8000000000) == std::pair<VAddr, VAddr>(0x8000000000, 0x8100000000));
    CHECK(Vulkan::RangeAround(ranges, 0x80ffffffff).second == 0x8100000000);
    CHECK(Vulkan::RangeAround(ranges, 0x8100000000) == std::pair<VAddr, VAddr>());

    unsigned lookups = 0;
    const auto around = [&](VAddr address) { ++lookups; return Vulkan::RangeAround(ranges, address); };
    MappedWindow window;
    // The stale entries in the log of a player whose card was lost (2026-12-27), and one from the next
    // run. All are below 2^40, the only thing that was looked at before.
    for (const auto& [address, size] : {std::pair<VAddr, u64>{0x3f80000000, 188809216}, {0x3f80000000, 5602816},
                                        {0x100, 188809216}, {0xe00, 5603328}, {0x68001200, 10 << 20},
                                        {0x4000000000, 65536}}) {
        CHECK(address + size < 0x100'0000'0000ull);
        CHECK(!window.Holds(address, size, around));
    }
    // Real ones: anywhere in the range, up to its last byte.
    CHECK(window.Holds(0x809e70cc00, 5603328, around));
    CHECK(window.Holds(0x8000000000, 0x100000000, around));
    CHECK(window.Holds(0x1000640000, 65536, around) && window.Holds(0x8003c60000, 65536, around));
    // Half outside, nothing at all, and a size that wraps.
    CHECK(!window.Holds(0x80fffff000, 0x1001, around) && window.Holds(0x80fffff000, 0x1000, around));
    CHECK(!window.Holds(0x1000640000, 0, around) && !window.Holds(0x8003c60000, ~0ull, around));
    // A whole table in one range is one look-up; a stale entry in between costs two.
    window = {};
    lookups = 0;
    for (u32 entry = 0; entry < 1024; ++entry) {
        CHECK(window.Holds(0x8003c60000 + entry * 0x20000ull, 0x20000, around));
    }
    CHECK(lookups == 1);
    CHECK(!window.Holds(0x3f80000000, 65536, around) && window.Holds(0x8003c60000, 65536, around) && lookups == 3);
    // Memory taken away is seen by the next table.
    ranges -= Range::right_open(0x8010000000, 0x8020000000);
    CHECK(!MappedWindow{}.Holds(0x8010000000, 65536, around) && !MappedWindow{}.Holds(0x800ffff000, 0x2000, around));
    CHECK(MappedWindow{}.Holds(0x8020000000, 65536, around));

    // An empty binding has the kind the shader's layout has.
    Shader::ImageResource read{}, written{};
    written.is_written = true;
    CHECK(Desc{}.type == Type::Texture);
    CHECK(Desc::Empty(read).type == Type::Texture && Desc::Empty(written).type == Type::Storage);

    std::printf("Empty bindings: %u of %u checks passed\n", checks - failed, checks);
    return failed ? 1 : 0;
}
