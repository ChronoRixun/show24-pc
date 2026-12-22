// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

// Two geometry faults on NVIDIA cards that every PS4 The Show can have. This file is the same in
// all engines (Shows 20 to 24). Each game has the same two compute shaders under its own numbers;
// a number names exact code, so nothing else is hit.
//
// 1. The surface on heads and necks in close-ups (marching cubes, 4x4x4). Every lane reserves
//    vertex slots with an atomic add of its own count, a loop counter. NVIDIA adds as if all lanes
//    of a subgroup had the same count: reservations overlap, some slots are never written, and the
//    draw shows old memory as long thin spikes. A compare-exchange loop gives every lane its own
//    range and the same sum. BB_SURFACE_CAS=0 (or BB_SHOW23_ATOMIC_CAS=0) turns it off.
// 2. Skinning in place. Binding 1 reads the morph Z dword that the same invocation overwrites with
//    packed UVs through another binding. NVIDIA 610.88 (RTX 50) used the UVs as a position: whole
//    jerseys blown up. Coherent on that read cures it. BB_SKIN_COHERENT=0 turns it off.
//
// The surface shader is also recognised by its structure, so a title without a number is fixed
// when the shader is translated, and says so. Shaders cached before need the number.

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

#include "common/types.h"

namespace SurfaceFixes {

struct Title {
    const char* serial;
    const char* name;
    u32 surface[2]; // 0: none
    u32 skinning;
};

inline constexpr Title Titles[] = {
    {"CUSA17357", "Show 20", {0x3d898518, 0xe9933429}, 0xc0971c81},
    {"CUSA25016", "Show 21", {0x005abde3, 0}, 0x32230e29},
    {"CUSA29733", "Show 22", {0x3972e483, 0}, 0x51ca47e1},
    {"CUSA35521", "Show 23", {0xcd1d7dec, 0}, 0x4f602830},
    {"CUSA43942", "Show 24", {0xc0154687, 0}, 0x06398801},
};

inline bool SwitchedOff(const char* name) {
    const char* value = std::getenv(name);
    return value && value[0] == '0';
}
/// BB_SHOW23_GFX=0 turns off all graphics fixes, these two included.
inline bool SurfaceOn() {
    return !SwitchedOff("BB_SURFACE_CAS") && !SwitchedOff("BB_SHOW23_ATOMIC_CAS") &&
           !SwitchedOff("BB_SHOW23_GFX");
}
inline bool SkinningOn() {
    return !SwitchedOff("BB_SKIN_COHERENT") && !SwitchedOff("BB_SHOW23_GFX");
}

/// Known by its number. Used for the cache too, where only the number is known.
inline bool ReservesSurfaceSlots(u64 shader_hash) {
    for (const auto& title : Titles) {
        for (const u32 hash : title.surface) {
            if (hash != 0 && hash == u32(shader_hash)) {
                return SurfaceOn();
            }
        }
    }
    return false;
}
inline bool HasInPlaceSkinning(u64 shader_hash) {
    for (const auto& title : Titles) {
        if (title.skinning == u32(shader_hash)) {
            return SkinningOn();
        }
    }
    return false;
}

/// Known by its structure: a 4x4x4 compute shader that uses the result of an atomic add whose
/// amount comes out of a loop. The shader caches of Shows 20 to 24 hold no other one.
inline bool LooksLikeSurface(u64 shader_hash, bool compute_4x4x4, bool result_used,
                             bool amount_from_loop) {
    if (!compute_4x4x4 || !result_used || !amount_from_loop || !SurfaceOn()) {
        return false;
    }
    std::printf("Sweat surface fix: shader 0x%08x has the same structure but no number in "
                "surface_fixes.h; fixed now, please add it\n",
                u32(shader_hash));
    return true;
}

/// The line for the log at every start. Never empty: the fixes must not be off in silence.
inline std::string Status(const char* serial, bool surface_on, bool skinning_on) {
    const char* id = serial && *serial ? serial : "unknown";
    for (const auto& title : Titles) {
        if (std::strcmp(id, title.serial) == 0) {
            return std::string("Sweat surface fix: ") + (surface_on ? "on" : "OFF") +
                   ", skinning fix: " + (skinning_on ? "on" : "OFF") + " (" + title.name + ")";
        }
    }
    return std::string("Sweat surface fix: no shader number for this title (") + id +
           "), skinning fix: no shader number either";
}
inline void Report(const char* serial) {
    std::printf("%s\n", Status(serial, SurfaceOn(), SkinningOn()).c_str());
}

} // namespace SurfaceFixes
