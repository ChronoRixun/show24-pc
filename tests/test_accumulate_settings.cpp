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
        std::fprintf(stderr, "usage: accumulate-settings-test <scratch ini path>\n");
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
        CHECK(settings.accumulate_runs == expected);
        CHECK(settings.startup_accumulate_runs == expected);
    };
    load("accumulate_runs=1\n", 1);
    load("show_fps=1\n", -1);
    load("accumulate_runs=0\n", 0);
    load("accumulate_runs=auto\n", -1);
    load("accumulate_runs=1junk\n", -1);
    load("accumulate_runs=garbage\n", -1);

    auto round_trip = [&](int value, const char* text) {
        const int startup = settings.startup_accumulate_runs;
        settings.accumulate_runs = value;
        Save();
        CHECK(settings.startup_accumulate_runs == startup);
        std::ifstream file{path};
        int keys = 0;
        for (std::string line; std::getline(file, line);) {
            if (line.starts_with("accumulate_runs=")) {
                CHECK(line == std::string("accumulate_runs=") + text);
                ++keys;
            }
        }
        CHECK(keys == 1);
        settings.accumulate_runs = 99;
        Load();
        CHECK(settings.accumulate_runs == value);
        CHECK(settings.startup_accumulate_runs == value);
    };
    round_trip(1, "1");
    round_trip(-1, "auto");
    round_trip(0, "0");

    auto decide = [&](unsigned vendor, int ini, const char* env, bool on, std::string_view source) {
        const auto result = ResolveAccumulateRuns(vendor, ini, env);
        CHECK(result.enabled == on);
        CHECK(result.source == source);
    };
    constexpr unsigned Nvidia = 0x10de, Amd = 0x1002, Intel = 0x8086;
    decide(Nvidia, -1, "", true, "default");
    decide(Amd, -1, "", false, "default");
    decide(Intel, -1, "", false, "default");
    decide(Amd, 1, "", true, "bbport.ini");
    decide(Intel, 1, "", true, "bbport.ini");
    decide(Nvidia, 0, "", false, "bbport.ini");
    decide(Nvidia, 1, "0", false, "BB_ACCUMULATE_RUNS");
    decide(Amd, 0, "1", true, "BB_ACCUMULATE_RUNS");
    decide(Amd, 1, "0junk", true, "bbport.ini");
    decide(Amd, -1, "1junk", false, "default");
    std::printf("Accumulate settings: %d checks passed\n", checks);
}
