// SPDX-License-Identifier: GPL-2.0-or-later
// light_spread in bbport.ini: off unless the file says 1, and kept when the menu saves.
#include "bbport_settings.h"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <string>

int main(int argc, char** argv) {
    if (argc != 2) {
        std::fprintf(stderr, "usage: light-spread-settings-test <scratch ini path>\n");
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
    auto load = [&](const char* contents, bool expected) {
        std::ofstream{path} << contents;
        Load();
        CHECK(settings.light_spread == expected);
        CHECK(settings.startup_light_spread == expected);
    };
    load("light_spread=1\n", true);
    load("show_fps=1\n", false); // a file from before this setting
    load("light_spread=1\n", true);
    load("light_spread=0\n", false);
    load("light_spread=yes\n", false);
    load("light_spread=10\n", false);
    load("accumulate_runs=1\nlight_spread=1\n", true);
    CHECK(settings.accumulate_runs == 1);

    for (const bool value : {false, true}) {
        const bool startup = settings.startup_light_spread;
        settings.light_spread = value;
        Save();
        CHECK(settings.startup_light_spread == startup); // the running game does not change
        int keys = 0;
        std::ifstream file{path};
        for (std::string line; std::getline(file, line);) {
            if (line.starts_with("light_spread=")) {
                CHECK(line == (value ? "light_spread=1" : "light_spread=0"));
                ++keys;
            }
        }
        CHECK(keys == 1);
        file.close();
        Load();
        CHECK(settings.light_spread == value && settings.startup_light_spread == value);
        CHECK(settings.accumulate_runs == 1);
    }
    std::printf("Light spread setting: %d checks passed\n", checks);
}
