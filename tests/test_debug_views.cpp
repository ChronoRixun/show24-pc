// SPDX-License-Identifier: GPL-2.0-or-later
// A debug picture saved in bbport.ini only comes back with BB_DEBUG_VIEWS=1.
#include "bbport_settings.h"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>

int main(int argc, char** argv) {
    if (argc != 3 || (std::strcmp(argv[2], "on") && std::strcmp(argv[2], "off"))) {
        std::fprintf(stderr, "usage: debug-views-test <scratch ini path> <on|off>\n");
        return 2;
    }
    using namespace BbSettings;
    const char* path = argv[1];
    const bool on = !std::strcmp(argv[2], "on");
#ifdef _WIN32
    assert(_putenv_s("BB_CONFIG", path) == 0);
    assert(_putenv_s("BB_DEBUG_VIEWS", on ? "1" : "") == 0);
#else
    assert(setenv("BB_CONFIG", path, 1) == 0);
    assert(setenv("BB_DEBUG_VIEWS", on ? "1" : "", 1) == 0);
#endif
    assert(DebugViewsAllowed() == on);
    auto& settings = Get();
    for (const int saved : {int(DebugReactive), int(DebugMotion)}) {
        std::ofstream{path} << "debug_view=" << saved << "\nshow_fps=1\n";
        Load();
        assert(settings.debug_view == (on ? saved : int(DebugNone)));
        assert(settings.show_fps);
        Save();
        bool found = false;
        std::ifstream file{path};
        for (std::string line; std::getline(file, line);) {
            found |= line == "debug_view=" + std::to_string(on ? saved : int(DebugNone));
        }
        assert(found);
    }
    std::remove(path);
    std::printf("debug-views-test: PASS (%s)\n", argv[2]);
}
