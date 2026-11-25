// SPDX-License-Identifier: GPL-2.0-or-later
// show23-gfx: graphics fixes for MLB The Show 23 (CUSA35521), ported from the show23-pc emulator
// fork (commits 0bded361, e6129e40, e0ba17a9). Everything here is off unless the title id given
// to bbgpu_init is CUSA35521, so Show 24 and other titles keep their behaviour. Configure runs
// once, before the Vulkan device exists and before any shader is compiled.
//
// Per-fix switches (environment, default on for Show 23):
//   BB_SHOW23_GFX=0          all of them off
//   BB_SHOW23_DEEP_ARRAYS=0  arrays with more layers than the device allows stay arrays (0bded361)
//   BB_SHOW23_TABLE1088=0    texture tables keep 1024 entries (e6129e40)
//   BB_SHOW23_XFB=0          no position output declaration on vertex shaders (e0ba17a9)
#pragma once

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "common/types.h"

namespace Show23Gfx {

inline bool g_title{};          // the title is CUSA35521 and BB_SHOW23_GFX is not 0
inline bool g_deep_arrays{};    // 0bded361
inline bool g_large_tables{};   // e6129e40 (1088-entry tables bounded by the table's V#)
inline bool g_xfb_requested{};  // e0ba17a9, before the device was asked
inline bool g_xfb_position{};   // e0ba17a9, the device enabled VK_EXT_transform_feedback
// show23 distortion fix (2026-11-23): the "wedges from players' heads" in close-ups. Compute
// shader cd1d7dec builds a triangle surface from a density grid (marching cubes) into a vertex
// stream and counts the vertices in the indirect draw's argument block (draws 3b80bb2f and
// c1a69860). Before/after copies of the stream showed that 3 to 6% of the counted triangles are
// never written by the job; the draw then shows whatever the memory held (older data of other
// kinds: positions tens of thousands of units away). Why those cells do not write is not known
// (not the wave operations, not barriers, not uploads, not the tables, not the grid). With this
// on (BB_SHOW23_SURFACE_ZERO=0 turns it off) the head of the stream is filled with zeros before
// each such dispatch, so a triangle the job leaves alone has three equal vertices and draws
// nothing. Measured with a fixed 4 MiB fill: 0 of 2,679 captures of the draw with far-thrown
// vertices in 4 lineup intros, against about a third of them without. A 256 KiB fill was too
// small (one intro reached 33,222 vertices = 399 KiB), so the size follows the job's own counts
// (Rasterizer::DispatchRecord).
inline bool g_surface_zero{};
// show23 (2026-11-24): the cause behind the unwritten slots: the surface job's atomic add is
// emitted as a compare-exchange loop (emit_spirv_atomic.cpp, EmitBufferAtomicIAdd32).
// BB_SHOW23_ATOMIC_CAS=0 turns it off. The zeroing above stays as a second line of defence.
inline bool g_atomic_cas{};

inline bool EnvOff(const char* name) {
    const char* value = std::getenv(name);
    return value && value[0] == '0';
}

inline void Configure(const char* serial) {
    g_title = serial && std::strcmp(serial, "CUSA35521") == 0 && !EnvOff("BB_SHOW23_GFX");
    g_deep_arrays = g_title && !EnvOff("BB_SHOW23_DEEP_ARRAYS");
    g_large_tables = g_title && !EnvOff("BB_SHOW23_TABLE1088");
    g_xfb_requested = g_title && !EnvOff("BB_SHOW23_XFB");
    g_surface_zero = g_title && !EnvOff("BB_SHOW23_SURFACE_ZERO");
    g_atomic_cas = g_title && !EnvOff("BB_SHOW23_ATOMIC_CAS");
    if (g_title) {
        std::printf("Show 23 graphics: deep arrays %s, texture tables %s, position declaration %s, "
                    "surface stream zeroing %s\n",
                    g_deep_arrays ? "as volumes" : "off", g_large_tables ? "1088 entries" : "off",
                    g_xfb_requested ? "requested" : "off", g_surface_zero ? "on" : "off");
    }
}

/// The marching-cubes compute shader whose vertex stream is zeroed (see g_surface_zero).
inline constexpr u32 SurfaceShader = 0xcd1d7dec;
inline bool SurfaceZero() {
    return g_surface_zero;
}
inline bool AtomicCas() {
    return g_atomic_cas;
}
inline bool Active() {
    return g_title;
}
inline bool DeepArrays() {
    return g_deep_arrays;
}
inline bool LargeTables() {
    return g_large_tables;
}
inline bool XfbRequested() {
    return g_xfb_requested;
}
inline bool XfbPosition() {
    return g_xfb_position;
}

/// Entries bound for a texture table (Show 24: 1024). Show 23 keeps one scene-wide table of
/// up to 1,042 textures (983 to 1,042 seen, by match-up); the player and crowd shaders index it.
inline u16 TableEntries(u16 default_entries) {
    return g_large_tables ? u16(1088) : default_entries;
}

/// Flags folded into a cached shader's binary version, so that shaders compiled before a fix
/// that changes their SPIR-V are compiled again (and only those; Show 24 gets 0).
inline constexpr u32 CacheTableFlag = 0x20000000u;
inline constexpr u32 CacheXfbFlag = 0x10000000u;
inline constexpr u32 CacheAtomicCasFlag = 0x08000000u;
inline constexpr u32 CacheFlagMask = 0xff000000u;

} // namespace Show23Gfx
