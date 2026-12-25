// Sends the metadata and pipeline keys of a real shader cache through the engine's own reader. Changes nothing in it.
//     cache-load-test <cache folder>      (by hand: a cache holds parts of the game's shaders and is never in the repository)
// 1. Not one good file may count as damaged, or an update would cost players their cache.
// 2. The same files cut off, or with zeros to their end, from many places on: none may count as usable.
#undef NDEBUG
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <memory>
#include <optional>
#include "video_core/renderer_vulkan/vk_pipeline_serialization.h"

namespace {
Vulkan::MetaState Read(std::vector<u8> blob, const std::filesystem::path& path) {
    if (path.extension() == ".key") {
        return Vulkan::CheckPipelineKey(std::move(blob), path.stem().string());
    }
    const u64 name = std::stoull(path.stem().string(), nullptr, 16);
    auto program = std::make_unique<Vulkan::Program>();
    Shader::StageSpecialization spec;
    spec.info = &program->info;
    std::optional<Shader::Gcn::FetchShaderData> fetch;
    size_t index{};
    CacheCheck::Sum binary;
    return Vulkan::LoadShaderMeta(std::move(blob), name, program->info, fetch, spec, index, binary);
}
} // namespace

int main(int argc, char** argv) {
    if (argc != 2) {
        std::puts("usage: cache-load-test <cache folder>");
        return 2;
    }
    bool good = true;
    for (const char* extension : {".meta", ".key"}) {
        size_t files = 0, usable = 0, other = 0, damaged = 0, tried = 0, slipped = 0;
        for (const auto& entry : std::filesystem::directory_iterator{argv[1]}) {
            if (entry.path().extension() != extension) {
                continue;
            }
            std::ifstream file{entry.path(), std::ios::binary};
            const std::vector<u8> blob{std::istreambuf_iterator<char>{file}, {}};
            ++files;
            const auto state = Read(blob, entry.path());
            usable += state == Vulkan::MetaState::Usable;
            other += state == Vulkan::MetaState::Other;
            if (state == Vulkan::MetaState::Damaged) {
                ++damaged;
                std::printf("a good file counts as damaged: %s\n", entry.path().filename().string().c_str());
            }
            if (files % 12) {
                continue;
            }
            const size_t step = std::max<size_t>(1, blob.size() / 160);
            for (size_t at = 0; at < blob.size(); at += at + 400 > blob.size() ? 1 : step) {
                for (const bool zeros : {false, true}) {
                    std::vector<u8> bad{blob.begin(), blob.begin() + at};
                    if (zeros) {
                        bad.resize(blob.size());
                    }
                    // The last value is followed by four bytes of padding in files without native code.
                    if (bad == blob || (zeros && at + 4 >= blob.size() && blob.back() != 0xC3)) {
                        continue;
                    }
                    ++tried;
                    if (Read(bad, entry.path()) == Vulkan::MetaState::Usable) {
                        if (++slipped <= 10) {
                            std::printf("slipped through: %s, %s from byte %zu of %zu\n", entry.path().filename().string().c_str(),
                                        zeros ? "zeros" : "cut off", at, blob.size());
                        }
                    }
                }
            }
        }
        std::printf("%zu %s files: %zu usable, %zu of another version, %zu DAMAGED; %zu damaged copies tried, %zu SLIPPED THROUGH\n",
                    files, extension, usable, other, damaged, tried, slipped);
        good &= files && !damaged && !slipped;
    }
    return !good;
}
