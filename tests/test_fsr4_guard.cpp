// SPDX-License-Identifier: GPL-2.0-or-later
#include "bbport_settings.h"

#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iterator>
#include <string>
#include <string_view>

namespace {

int checks = 0;

#define CHECK(condition) do { assert(condition); ++checks; } while (false)

void SetEnv(const char* name, const char* value) {
#ifdef _WIN32
    CHECK(_putenv_s(name, value ? value : "") == 0);
#else
    CHECK((value ? setenv(name, value, 1) : unsetenv(name)) == 0);
#endif
}

} // namespace

int main(int argc, char** argv) {
    if (argc != 2) {
        std::fprintf(stderr, "usage: fsr4-guard-test <scratch ini path>\n");
        return 2;
    }
    using namespace BbSettings;
    constexpr unsigned Nvidia = 0x10de;
    constexpr unsigned Amd = 0x1002;
    constexpr std::uint64_t GiB = 1ULL << 30;
    constexpr std::uint64_t MiB = 1ULL << 20;
    CHECK(NeedsFsr4Guard(Nvidia, "NVIDIA GeForce GTX 1660 Ti", true, 6 * GiB));
    CHECK(NeedsFsr4Guard(Nvidia, "NVIDIA GeForce GTX 1080 Ti", true, 11 * GiB));
    CHECK(NeedsFsr4Guard(Amd, "AMD Radeon", false, 16 * GiB));
    CHECK(NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 2060", true, 6 * GiB));
    CHECK(!NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 2070", true, 8 * GiB));
    CHECK(!NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 4070", false, 12 * GiB));
    CHECK(!NeedsFsr4Guard(Amd, "AMD Radeon", true, 8 * GiB));
    // 8 GB cards report a heap slightly under 8 GiB; only the 6 GB class is guarded.
    CHECK(!NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5060 Ti", true, 8151 * MiB));
    CHECK(!NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5060 Ti", true, 8188 * MiB));
    CHECK(!NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5060 Ti", true, 7680 * MiB));
    CHECK(NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5060 Ti", true, 6144 * MiB));
    CHECK(NeedsFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5050", true, 7679 * MiB));

    const char* path = argv[1];
    SetEnv("BB_CONFIG", path);
    SetEnv("BB_UPSCALER", nullptr);
    auto& settings = Get();
    for (const auto* provider : {"fsr4", "fsr411"}) {
        std::ofstream{path} << "# Existing comment\nupscaler=" << provider
                            << "\nfuture_setting=7\nshow_fps=1";
        Load();
        ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce GTX 1660 Ti", true, 6 * GiB, true, true);
        CHECK(settings.upscaler == UpscalerFsr3);
        CHECK(settings.show_fps);
        CHECK(std::string_view{Fsr4GuardWarning()} ==
               "FSR 4 is very heavy on this graphics card; FSR 3.1 or Off is recommended");
        CHECK(Fsr4GuardNotice());
        std::ifstream file{path};
        const std::string migrated{std::istreambuf_iterator<char>{file}, {}};
        CHECK(migrated.find("fsr4_guard_applied=1\n") != std::string::npos);
        CHECK(migrated.find("upscaler=fsr3\n") != std::string::npos);
        CHECK(migrated.find("# Existing comment") != std::string::npos);
        CHECK(migrated.find("future_setting=7") != std::string::npos);
        file.close();
        Load();
        CHECK(settings.upscaler == UpscalerFsr3);
        const int selected = std::string_view{provider} == "fsr4" ? UpscalerFsr4 : UpscalerFsr411;
        settings.upscaler = selected;
        Save();
        Load();
        ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce GTX 1660 Ti", true, 6 * GiB, true, true);
        CHECK(settings.upscaler == selected);
        CHECK(Fsr4GuardWarning());
        CHECK(!Fsr4GuardNotice());
    }

    std::ofstream{path} << "upscaler=fsr4\n";
    Load();
    ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce RTX 2070", true, 8 * GiB, true, true);
    CHECK(settings.upscaler == UpscalerFsr4);
    CHECK(!Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());

    std::ofstream{path} << "upscaler=fsr4\n";
    Load();
    ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce RTX 5060 Ti", true, 8151 * MiB, true, true);
    CHECK(settings.upscaler == UpscalerFsr4);
    CHECK(!Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());

    std::ofstream{path} << "upscaler=off\n";
    Load();
    ConfigureFsr4Guard(Amd, "AMD Radeon", false, 8 * GiB, true, true);
    CHECK(settings.upscaler == UpscalerOff);
    CHECK(Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());

    std::ofstream{path} << "show_fps=1\n";
    Load();
    ConfigureFsr4Guard(Amd, "AMD Radeon", false, 8 * GiB, true, true);
    CHECK(settings.upscaler == UpscalerFsr3);
    CHECK(!Fsr4GuardNotice());

    std::ofstream{path} << "upscaler=fsr4\n";
    SetEnv("BB_UPSCALER", "off");
    Load();
    ConfigureFsr4Guard(Amd, "AMD Radeon", false, 8 * GiB, true, true);
    CHECK(settings.upscaler == UpscalerOff);
    CHECK(Fsr4GuardNotice());
    SetEnv("BB_UPSCALER", nullptr);
    Load();
    CHECK(settings.upscaler == UpscalerFsr3);

    std::ofstream{path} << "upscaler=fsr411\n";
    Load();
    ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce GTX 1660 Ti", true, 6 * GiB, true, false);
    CHECK(settings.upscaler == UpscalerFsr411);
    CHECK(Fsr4GuardWarning()); // FSR 4 remains available on this card.
    CHECK(!Fsr4GuardNotice()); // The saved 4.1.1 mode cannot use the performance migration.
    ConfigureUpscalerSupport(true, false);
    CHECK(settings.upscaler == UpscalerFsr3);
    CHECK(!settings.fsr411_supported);
    Load();
    CHECK(settings.upscaler == UpscalerFsr411);
    ConfigureFsr4Guard(Nvidia, "NVIDIA GeForce GTX 1660 Ti", true, 6 * GiB, false, false);
    CHECK(!Fsr4GuardWarning());
    CHECK(!Fsr4GuardNotice());

    CHECK(std::remove(path) == 0);
    std::printf("FSR 4 guard: %d checks passed\n", checks);
}
