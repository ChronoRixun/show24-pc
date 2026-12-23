// SPDX-License-Identifier: GPL-2.0-or-later
// The stadium light's constants in MLB The Show 24: 14 slots of 16 bytes, two copies 0xf0 bytes
// apart, at any multiple of 16. While a game loads, the GPU has written slots 4, 5, 7, 9 and 10
// and the game changes slot 5 before the GPU's data is back in its memory. Then every slot except
// 5 must keep the GPU's value, wherever the copies lie.
//   light-merge-test       the slot merge, as in the engine
//   light-merge-test off   BB_LIGHT_MERGE=0: loses what the engine lost before the fix
// The functions under test are taken from buffer_cache.cpp when CMake runs (light_merge_code.h).
#include <algorithm>
#include <array>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <set>
#include <string>
#include <vector>
#include "common/alignment.h"
#include "common/types.h"

namespace VideoCore {
class BufferCache {
public:
    static void NoteLightConstants(u64 shader_hash, VAddr address, u64 size);
};
#include "light_merge_code.h"
} // namespace VideoCore

using namespace VideoCore;

namespace {
int checks = 0, failed = 0;
void Check(bool ok, const std::string& what) {
    ++checks;
    if (!ok) {
        ++failed;
        std::printf("FAILED: %s\n", what.c_str());
    }
}

constexpr size_t Slot = 16, Size = 224, Apart = 0xf0;
constexpr std::array<int, 5> GpuSlots{4, 5, 7, 9, 10};
using Values = std::array<float, 4>;
Values GpuValue(int slot) {
    switch (slot) {
    case 4:
        return {0.9449f, 0.01887f, 0.002572f, 0.f};
    case 5:
        return {1.f, 1.f, 7.692e-05f, 1.f};
    case 7:
        return {0.1786f, 0.4073f, 1.f, 1.f};
    case 9:
        return {1.f, 1.f, 1.f, 1.f};
    default:
        return {0.293f, 0.1627f, 0.1152f, 1.f};
    }
}

struct Range {
    VAddr start;
    std::vector<u8> bytes;
};

alignas(4096) std::array<u8, 4096> guest;
std::array<u8, 4096> gpu;

// One loading: returns the GPU slots of each copy that ended up without the GPU's value.
// `around`: the GPU also wrote what lies around the copies, and the game changed all of that.
std::array<std::set<int>, 2> Load(size_t at, bool around, const std::set<int>& game_slots) {
    guest.fill(0);
    const std::array<size_t, 2> copies{at, at + Apart};
    gpu = guest;
    for (const size_t copy : copies) {
        for (const int slot : GpuSlots) {
            const Values value = GpuValue(slot);
            std::memcpy(gpu.data() + copy + slot * Slot, value.data(), Slot);
        }
        VideoCore::BufferCache::NoteLightConstants(0xd1bf18f5, VAddr(guest.data() + copy), Size);
    }
    std::vector<Range> shadows;
    const auto shadow = [&](size_t begin, size_t end) {
        shadows.push_back({VAddr(guest.data() + begin),
                           std::vector<u8>(guest.begin() + begin, guest.begin() + end)});
    };
    if (around) {
        shadow(at - 128, at + Apart + Size + 128);
    } else {
        shadow(copies[0], copies[0] + Size);
        shadow(copies[1], copies[1] + Size);
    }
    // The game: some slots of the first copy, with only some of a slot's bytes really changing.
    for (const int slot : game_slots) {
        const float one = 1.f;
        std::memcpy(guest.data() + at + slot * Slot, &one, sizeof one);
    }
    if (around) {
        std::memset(guest.data() + at - 128, 0x5a, 128);
        std::memset(guest.data() + at + Size, 0x5a, Apart - Size);
        std::memset(guest.data() + at + Apart + Size, 0x5a, 128);
    }
    // As InvalidateMemory does it: the GPU's bytes go where the guest doesn't own the run.
    const std::array<u8, 4096> game = guest;
    for (const Range& range : shadows) {
        const size_t base = range.start - VAddr(guest.data());
        size_t next = 0;
        std::vector<std::array<size_t, 2>> gpu_runs;
        ForEachShadowRun(range, [&](size_t begin, size_t end, bool guest_owned) {
            Check(begin == next && end > begin, "the runs follow each other without a gap");
            next = end;
            if (!guest_owned) {
                gpu_runs.push_back({begin, end});
            }
        });
        Check(next == range.bytes.size(), "the runs cover the whole range");
        for (const auto& [begin, end] : gpu_runs) {
            std::memcpy(guest.data() + base + begin, gpu.data() + base + begin, end - begin);
        }
    }
    // Whatever the game changed must stay the game's, in every case.
    for (const int slot : game_slots) {
        Check(std::memcmp(guest.data() + at + slot * Slot, game.data() + at + slot * Slot, Slot) ==
                  0,
              "the game keeps slot " + std::to_string(slot));
    }
    if (around) {
        for (size_t i = at - 128; i < at + Apart + Size + 128; ++i) {
            const bool light = (i >= at && i < at + Size) || (i >= at + Apart && i < at + Apart + Size);
            if (!light && guest[i] != 0x5a) {
                Check(false, "the game keeps what lies around the light, byte " + std::to_string(i));
                break;
            }
        }
    }
    std::array<std::set<int>, 2> lost;
    for (int copy = 0; copy < 2; ++copy) {
        for (const int slot : GpuSlots) {
            if (copy == 0 && game_slots.contains(slot)) {
                continue;
            }
            const Values value = GpuValue(slot);
            if (std::memcmp(guest.data() + copies[copy] + slot * Slot, value.data(), Slot) != 0) {
                lost[copy].insert(slot);
            }
        }
    }
    return lost;
}

std::string Text(const std::set<int>& slots) {
    std::string text;
    for (const int slot : slots) {
        text += (text.empty() ? "" : ", ") + std::to_string(slot);
    }
    return text.empty() ? "nothing" : text;
}
} // namespace

int main(int argc, char** argv) {
    const bool off = argc > 1 && std::string(argv[1]) == "off";
#ifdef _WIN32
    _putenv_s("BB_LIGHT_MERGE", off ? "0" : "");
#else
    off ? setenv("BB_LIGHT_MERGE", "0", 1) : unsetenv("BB_LIGHT_MERGE");
#endif
    // Without the fix: what 64-byte blocks take from the first copy, by its place in the block.
    const std::array<std::set<int>, 4> before{{{4, 7}, {4}, {4}, {7}}};
    for (size_t place = 0; place < 4; ++place) {
        const size_t at = 1024 + place * Slot;
        for (const bool around : {false, true}) {
            const auto lost = Load(at, around, {5});
            const std::string where = "place +0x" + std::string(place ? std::to_string(place) : "") +
                                      "0" + (around ? ", with neighbours" : "");
            std::printf("%s: lost %s\n", where.c_str(), Text(lost[0]).c_str());
            Check(lost[0] == (off ? before[place] : std::set<int>{}), where + ", first copy");
            if (!off) {
                Check(lost[1].empty(), where + ", second copy");
                // Any other slot the game could write takes nothing but itself.
                for (int slot = 0; slot < 14; ++slot) {
                    Check(Load(at, around, {slot})[0].empty(), where + ", game writes slot " +
                                                                   std::to_string(slot));
                }
                Check(Load(at, around, {3, 5, 6, 8})[0].empty(), where + ", game writes four slots");
            }
        }
    }
    // Everything else keeps the 64-byte rule: another shader or another size notes nothing.
    std::array<u8, 256> other_storage{};
    const VAddr other = Common::AlignUp(VAddr(other_storage.data()), u64(64));
    VideoCore::BufferCache::NoteLightConstants(0x12345678, other, Size);
    VideoCore::BufferCache::NoteLightConstants(0xd1bf18f5, other, Size + Slot);
    Check(ShadowBlockAt(other) == 64 && ShadowBlockAt(other + 100) == 64, "other buffers: 64 bytes");
    std::printf("Light merge%s: %d of %d checks passed\n", off ? " (off)" : "", checks - failed,
                checks);
    return failed != 0;
}
