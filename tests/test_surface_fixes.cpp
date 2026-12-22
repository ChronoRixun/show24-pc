// SPDX-License-Identifier: GPL-2.0-or-later
// The two geometry fixes must reach every title, and must never be off without a line in the log.
#include <cstdio>
#include <set>
#include <string>

#include "core/surface_fixes.h"

static void Set(const char* name, const char* value) {
#ifdef _WIN32
    _putenv_s(name, value);
#else
    setenv(name, value, 1);
#endif
}

static unsigned checks, failed;
#define CHECK(...) do {                                                              \
    ++checks;                                                                        \
    if (!(__VA_ARGS__)) {                                                             \
        ++failed;                                                                    \
        std::printf("FAILED line %d: %s\n", __LINE__, #__VA_ARGS__);                 \
    }                                                                                \
} while (false)

int main() {
    using namespace SurfaceFixes;
    const auto has = [](const std::string& text, const char* part) { return text.find(part) != text.npos; };
    std::set<u32> numbers;
    for (const auto& title : Titles) {
        CHECK(title.surface[0] != 0 && title.skinning != 0);
        for (const u32 hash : {title.surface[0], title.surface[1], title.skinning}) {
            CHECK(hash == 0 || numbers.insert(hash).second); // no number twice
        }
        CHECK(ReservesSurfaceSlots(title.surface[0]) && !HasInPlaceSkinning(title.surface[0]));
        CHECK(HasInPlaceSkinning(title.skinning) && !ReservesSurfaceSlots(title.skinning));
        // Some titles put more into the upper half of the number.
        CHECK(ReservesSurfaceSlots(0x1208579400000000ull | title.surface[0]));
        const auto on = Status(title.serial, true, true);
        CHECK(has(on, title.name) && has(on, "on") && !has(on, "OFF") && !has(on, "no shader number"));
        CHECK(has(Status(title.serial, false, true), "Sweat surface fix: OFF"));
        CHECK(has(Status(title.serial, true, false), "skinning fix: OFF"));
    }
    CHECK(!ReservesSurfaceSlots(0) && !HasInPlaceSkinning(0));

    // A title nobody has added yet says so, with its serial.
    for (const char* serial : {"CUSA99999", "", static_cast<const char*>(nullptr)}) {
        const auto line = Status(serial, true, true);
        CHECK(has(line, "Sweat surface fix: no shader number for this title"));
        CHECK(has(line, serial && *serial ? serial : "unknown"));
    }
    // And its surface shader is found by structure alone, but nothing else is.
    CHECK(LooksLikeSurface(0x12345678, true, true, true));
    CHECK(!LooksLikeSurface(0x12345678, false, true, true));
    CHECK(!LooksLikeSurface(0x12345678, true, false, true));
    CHECK(!LooksLikeSurface(0x12345678, true, true, false));

    // The switches, for comparisons. Each one also shows in the line at the start.
    const auto& any = Titles[0];
    for (const char* name : {"BB_SURFACE_CAS", "BB_SHOW23_ATOMIC_CAS", "BB_SHOW23_GFX", "BB_SKIN_COHERENT"}) {
        const std::string which = name;
        Set(name, "0");
        CHECK(ReservesSurfaceSlots(any.surface[0]) == (which == "BB_SKIN_COHERENT"));
        CHECK(LooksLikeSurface(0x12345678, true, true, true) == (which == "BB_SKIN_COHERENT"));
        CHECK(HasInPlaceSkinning(any.skinning) == (which == "BB_SURFACE_CAS" || which == "BB_SHOW23_ATOMIC_CAS"));
        CHECK(has(Status(any.serial, SurfaceOn(), SkinningOn()), "OFF"));
        Set(name, "1");
    }
    CHECK(ReservesSurfaceSlots(any.surface[0]) && HasInPlaceSkinning(any.skinning));

    std::printf("Surface fixes: %u of %u checks passed\n", checks - failed, checks);
    return failed ? 1 : 0;
}
