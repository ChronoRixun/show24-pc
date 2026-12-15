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
        std::fprintf(stderr, "usage: present-mode-test <scratch ini path>\n");
        return 2;
    }
    using namespace BbSettings;
    const char* path = argv[1];
#ifdef _WIN32
    assert(_putenv_s("BB_CONFIG", path) == 0);
    assert(_putenv_s("BB_PRESENT_MODE", "Immediate") == 0);
#else
    assert(setenv("BB_CONFIG", path, 1) == 0);
    assert(setenv("BB_PRESENT_MODE", "Immediate", 1) == 0);
#endif
    int checks = 0;
#define CHECK(condition) do { assert(condition); ++checks; } while (false)
    auto& settings = Get();
    auto round_trip = [&](PresentMode value, const char* key) {
        const auto startup = settings.startup_present_mode;
        settings.present_mode = value;
        Save();
        CHECK(settings.startup_present_mode == startup);
        std::ifstream file{path};
        int keys = 0;
        for (std::string line; std::getline(file, line);) {
            if (line.starts_with("present_mode=")) {
                CHECK(line == std::string("present_mode=") + key);
                ++keys;
            }
        }
        CHECK(keys == 1);
        settings.present_mode = PresentImmediate;
        Load();
        CHECK(settings.present_mode == value);
        CHECK(settings.startup_present_mode == value);
        CHECK(settings.accumulate_runs == 1);
    };
    std::ofstream{path} << "accumulate_runs=1\n";
    Load();
    CHECK(settings.present_mode == PresentAuto);
    round_trip(PresentMailbox, "mailbox");
    round_trip(PresentAuto, "auto");
    round_trip(PresentFifo, "fifo");
    round_trip(PresentFifoRelaxed, "fifo_relaxed");
    for (const char* contents : {"", "present_mode=immediate", "present_mode=fifo_junk",
                                 "present_mode=FifoRelaxed"}) {
        std::ofstream{path} << contents << '\n';
        Load();
        CHECK(settings.present_mode == PresentAuto);
        CHECK(settings.startup_present_mode == PresentAuto);
    }

    constexpr unsigned amd = PresentFifo | PresentFifoRelaxed | PresentImmediate;
    constexpr unsigned nvidia = amd | PresentMailbox;
    auto decide = [&](const char* env, PresentMode ini, unsigned supported, PresentMode requested,
                      PresentMode selected, std::string_view source) {
        const auto result = ResolvePresentMode(env, ini, supported);
        CHECK(result.requested == requested);
        CHECK(result.selected == selected);
        CHECK(result.source == source);
    };
    decide("", PresentAuto, nvidia, PresentMailbox, PresentMailbox, "default");
    decide("", PresentAuto, amd, PresentMailbox, PresentFifoRelaxed, "default");
    decide("", PresentAuto, PresentFifo, PresentMailbox, PresentFifo, "default");
    decide("", PresentFifo, nvidia, PresentFifo, PresentFifo, "bbport.ini");
    decide("", PresentFifoRelaxed, nvidia, PresentFifoRelaxed, PresentFifoRelaxed, "bbport.ini");
    decide("", PresentMailbox, amd, PresentMailbox, PresentFifoRelaxed, "bbport.ini");
    decide("", PresentFifoRelaxed, PresentFifo | PresentMailbox, PresentFifoRelaxed,
           PresentMailbox, "bbport.ini");
    decide("Mailbox", PresentFifo, amd, PresentMailbox, PresentFifoRelaxed, "BB_PRESENT_MODE");
    decide("FifoRelaxed", PresentFifo, nvidia, PresentFifoRelaxed, PresentFifoRelaxed, "BB_PRESENT_MODE");
    decide("Fifo", PresentMailbox, nvidia, PresentFifo, PresentFifo, "BB_PRESENT_MODE");
    decide("Immediate", PresentFifo, nvidia, PresentImmediate, PresentImmediate, "BB_PRESENT_MODE");
    decide("Immediate", PresentFifo, PresentFifo, PresentImmediate, PresentFifo, "BB_PRESENT_MODE");
    decide("invalid", PresentFifo, nvidia, PresentFifo, PresentFifo, "bbport.ini");
    std::printf("Present mode: %d checks passed\n", checks);
}
