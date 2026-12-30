// SPDX-License-Identifier: GPL-2.0-or-later
#include "bbport_settings.h"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>
#include <string_view>

int main(int argc, char** argv) {
    if (argc != 2) {
        std::fprintf(stderr, "usage: amd-simple-inputs-test <scratch ini path>\n");
        return 2;
    }
    using namespace BbSettings;
    const char* path = argv[1];
#ifdef _WIN32
    assert(_putenv_s("BB_CONFIG", path) == 0);
#else
    assert(setenv("BB_CONFIG", path, 1) == 0);
#endif
    int checks = 0;
#define CHECK(condition) do { assert(condition); ++checks; } while (false)
    auto& settings = Get();
    auto load = [&](const char* contents, int expected) {
        std::ofstream{path} << contents;
        Load();
        CHECK(settings.amd_simple_inputs == expected);
        CHECK(settings.startup_amd_simple_inputs == expected);
    };
    load("amd_simple_inputs=1\n", 1);
    load("show_fps=1\n", -1);
    load("amd_simple_inputs=0\n", 0);
    load("amd_simple_inputs=auto\n", -1);
    load("amd_simple_inputs=1junk\n", -1);
    load("amd_simple_inputs=garbage\n", -1);

    auto round_trip = [&](int value, const char* text) {
        const int startup = settings.startup_amd_simple_inputs;
        settings.amd_simple_inputs = value;
        Save();
        CHECK(settings.startup_amd_simple_inputs == startup);
        std::ifstream file{path};
        int keys = 0;
        for (std::string line; std::getline(file, line);) {
            if (line.starts_with("amd_simple_inputs=")) {
                CHECK(line == std::string("amd_simple_inputs=") + text);
                ++keys;
            }
        }
        CHECK(keys == 1);
        settings.amd_simple_inputs = 99;
        Load();
        CHECK(settings.amd_simple_inputs == value);
        CHECK(settings.startup_amd_simple_inputs == value);
    };
    round_trip(1, "1");
    round_trip(-1, "auto");
    round_trip(0, "0");

    auto decide = [&](unsigned vendor, int ini, const char* env, bool on, std::string_view source) {
        const auto result = ResolveSimpleInputs(vendor, ini, env);
        CHECK(result.enabled == on);
        CHECK(result.source == source);
    };
    constexpr unsigned Nvidia = 0x10de, Amd = 0x1002, Intel = 0x8086;
    // Nothing chosen: every card keeps the way it takes today.
    for (const unsigned vendor : {Nvidia, Amd, Intel}) {
        decide(vendor, -1, "", false, "default");
    }
    decide(Amd, 1, "", true, "bbport.ini");
    decide(Amd, 0, "", false, "bbport.ini");
    // A file taken along to another card changes nothing there.
    decide(Nvidia, 1, "", false, "default");
    decide(Intel, 1, "", false, "default");
    // The test switch counts on every card, and only with exactly "1", as before.
    decide(Nvidia, -1, "1", true, "BB_FORCE_PASCAL_INTERP");
    decide(Amd, 0, "1", true, "BB_FORCE_PASCAL_INTERP");
    decide(Nvidia, -1, "1junk", false, "default");
    decide(Amd, 1, "0", true, "bbport.ini");

    load("amd_paths= inputs-mixed , mixed\n", -1);
    Save();
    Load();
    const auto paths = ResolveAmdPaths(Amd, "", false);
    CHECK(paths.inputs_mixed && paths.mixed && paths.log.contains("inputs-mixed"));
    CHECK(!ResolveAmdPaths(Nvidia, "", true).inputs_mixed);
    CHECK(!ResolveAmdPaths(Amd, "mixed", true).inputs_mixed);
    CHECK(!ResolveAmdPaths(Amd, "inputs-mixed,inputs-simple", true).inputs_mixed);
    CHECK(!ResolveAmdPaths(Amd, "", true, ResolveSimpleInputs(Amd, 1, "").enabled).inputs_mixed);
    load("show_fps=1\n", -1);
    CHECK(ResolveAmdPaths(Amd, "", true).inputs_mixed); // on by default in this test build
    CHECK(!ResolveAmdPaths(Nvidia, "", true).inputs_mixed && !ResolveAmdPaths(Intel, "", true).inputs_mixed);
    CHECK(!ResolveAmdPaths(Amd, "", true, true).inputs_mixed); // the box wins

    load("amd_paths= inputs-centroid, inputs-mixed\namd_simple_inputs=1\n", 1);
    const auto both = ResolveAmdPaths(Amd, "", false);
    CHECK(both.inputs_centroid && both.inputs_mixed && both.log.contains("inputs-centroid"));
    CHECK(!ResolveAmdPaths(Nvidia, "", true).inputs_centroid);
    const auto menu = ResolveSimpleInputs(Amd, settings.startup_amd_simple_inputs, "");
    const auto forced = ResolveAmdPaths(Amd, "", true, menu.enabled);
    CHECK(!forced.inputs_centroid && !forced.inputs_mixed);
    const auto simple = ResolveAmdPaths(Amd, "inputs-centroid,inputs-simple,inputs-mixed", false);
    CHECK(simple.inputs_simple && !simple.inputs_centroid && !simple.inputs_mixed);
    load("show_fps=1\n", -1);
    CHECK(ResolveAmdPaths(Amd, "", true).inputs_centroid);
    CHECK(!ResolveAmdPaths(Nvidia, "", true).inputs_centroid && !ResolveAmdPaths(Amd, "", true, true).inputs_centroid);

    // What the menu asks: the box is there on AMD only.
    ConfigureFsr4Guard(Amd, "AMD Radeon RX 9060 XT", true, 8144ull << 20, false, false);
    CHECK(settings.amd_gpu && !settings.nvidia_gpu);
    ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5070", true, 12227ull << 20, false, false);
    CHECK(!settings.amd_gpu && settings.nvidia_gpu);
    ConfigureFsr4Guard(Intel, "Intel(R) Arc(TM) B580 Graphics", true, 12216ull << 20, false, false);
    CHECK(!settings.amd_gpu && !settings.nvidia_gpu);
    std::printf("AMD simple inputs: %d checks passed\n", checks);
}
