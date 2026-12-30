// SPDX-FileCopyrightText: Copyright 2025-2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include "shader_recompiler/ir/passes/ir_passes.h"
#include <algorithm>
#include <bit>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <filesystem>
#include <shared_mutex>
#include <thread>
#include <mutex>
#include <unordered_map>
#include <unordered_set>
#include <vector>
#include "bbport_threads.h"
#include "common/hash.h"
#include "common/serdes.h"
#include "common/thread.h"
#include "core/emulator_settings.h"
#include "core/show23_gfx.h"
#include "core/surface_fixes.h"
#include "shader_recompiler/frontend/fetch_shader.h"
#include "shader_recompiler/info.h"
#include "shader_recompiler/backend/spirv/emit_spirv.h"
#include "video_core/cache_check.h"
#include "video_core/cache_storage.h"
#include "video_core/renderer_vulkan/vk_instance.h"
#include "video_core/renderer_vulkan/vk_pipeline_cache.h"
#include "video_core/renderer_vulkan/vk_pipeline_serialization.h"
#include "video_core/renderer_vulkan/vk_shader_util.h"
#include "bbport_focus_fix.h"

namespace Serialization {
/* You should increment versions below once corresponding serialization scheme is changed. */
// 10: motion shader address stand-ins; 11: split EXEC scopes; 12: WorkgroupSplit;
// 13: table images; 14: same-offset SRT reads share a slot; 15–16: alpha to mask;
// 17: AMD input policy and per-program centroid lowering.
static constexpr u32 ShaderBinaryVersion = 17u;
static constexpr u32 ShaderMetaVersion = 8u; // bbport: InfoPersistent::cs_split_eligible
static constexpr u32 PipelineKeyVersion = 6u; // bbport: Info layout (cs_split_eligible)
static constexpr u32 BinaryVersionFor(u64 hash) {
    return hash == Shader::CubeProbeReductionHash ? (ShaderBinaryVersion | 0x80000000u)
                                                  : ShaderBinaryVersion;
}
/// The geometry fixes in core/surface_fixes.h, for every title. Same values as before in Show 23.
static constexpr u32 SurfaceCasFlag = 0x08000000u;
static constexpr u32 SkinningCoherentFlag = 0x04000000u;
/// show23-gfx: Show 23 shaders whose SPIR-V a graphics fix changes carry a flag in their binary
/// version, so the ones cached before the fix (or with it switched off since) are compiled again
/// and every other cached shader is still used. Other titles only get the geometry flags.
static u32 Show23GfxFlags(const Shader::Info& info) {
    u32 flags = 0;
    if (SurfaceFixes::ReservesSurfaceSlots(info.pgm_hash)) {
        flags |= SurfaceCasFlag;
    }
    if (SurfaceFixes::HasInPlaceSkinning(info.pgm_hash)) {
        flags |= SkinningCoherentFlag;
    }
    if (!Show23Gfx::Active()) {
        return flags;
    }
    if (Show23Gfx::LargeTables() &&
        std::ranges::any_of(info.images, [](const auto& image) { return image.is_table; })) {
        flags |= Show23Gfx::CacheTableFlag; // e6129e40: 1088-entry tables
    }
    if (Show23Gfx::XfbPosition() && info.sw_stage == Shader::SwStage::Vertex &&
        info.hw_stage == Shader::HwStage::Vertex) {
        flags |= Show23Gfx::CacheXfbFlag; // e0ba17a9: position output declaration
    }
    return flags;
}
static u32 BinaryVersionFor(const Shader::Info& info) {
    return BinaryVersionFor(info.pgm_hash) | Show23GfxFlags(info);
}
/// bbport (BilalReloaded): the cache name of a shader's SPIR-V. Shaders that gained multi-wave
/// LDS barriers get a new name, so their binaries cached before the fix are not found and only
/// those shaders recompile.
static std::string ShaderBinaryName(u64 pgm_hash, size_t perm_idx) {
    if (SurfaceFixes::HasInPlaceSkinning(pgm_hash)) {
        // Metadata and SPIR-V are separate cache writes. Keep the old binary usable on rollback.
        return fmt::format("{:#018x}_{}_coherent_morph", pgm_hash, perm_idx);
    }
    return fmt::format("{:#018x}_{}{}", pgm_hash, perm_idx,
                       Shader::Optimization::MultiwaveLdsBarriers(pgm_hash) ? "_lds4" : "");
}
} // namespace Serialization

namespace Vulkan {

namespace {
/// The sums of the SPIR-V written in this session, for the metadata that is written after it.
std::mutex binary_sums_mutex;
std::unordered_map<std::string, CacheCheck::Sum> binary_sums;

std::vector<u8> Sealed(Serialization::Archive& ar, const CacheCheck::Sum& binary = {}) {
    std::vector<u8> blob = ar.TakeOff();
    CacheCheck::AddSeal(blob, binary);
    return blob;
}
} // namespace

void RegisterPipelineData(const ComputePipelineKey& key,
                          ComputePipeline::SerializationSupport& sdata) {
    if (!Storage::DataBase::Instance().IsOpened()) {
        return;
    }

    Serialization::Archive ar{};
    Serialization::Writer pldata{ar};

    pldata.Write(Serialization::PipelineKeyVersion);
    pldata.Write(u32{1}); // compute

    key.Serialize(ar);
    sdata.Serialize(ar);

    Storage::DataBase::Instance().Save(Storage::BlobType::PipelineKey,
                                       fmt::format("c_{:#018x}", key.value), Sealed(ar));
}

void RegisterPipelineData(const GraphicsPipelineKey& key, u64 hash,
                          GraphicsPipeline::SerializationSupport& sdata) {
    if (!Storage::DataBase::Instance().IsOpened()) {
        return;
    }

    Serialization::Archive ar{};
    Serialization::Writer pldata{ar};

    pldata.Write(Serialization::PipelineKeyVersion);
    pldata.Write(u32{0}); // graphics

    key.Serialize(ar);
    sdata.Serialize(ar);

    Storage::DataBase::Instance().Save(Storage::BlobType::PipelineKey,
                                       fmt::format("g_{:#018x}", hash), Sealed(ar));
}

void RegisterShaderMeta(const Shader::Info& info,
                        const std::optional<Shader::Gcn::FetchShaderData>& fetch_shader_data,
                        const Shader::StageSpecialization& spec, size_t perm_hash,
                        size_t perm_idx) {
    if (!Storage::DataBase::Instance().IsOpened()) {
        return;
    }

    Serialization::Archive ar;
    Serialization::Writer meta{ar};

    meta.Write(Serialization::ShaderMetaVersion);
    // The folded probe also gains a storage descriptor. Reject its old metadata and
    // binary together, leaving all other warmed pipelines usable.
    meta.Write(Serialization::BinaryVersionFor(info));

    meta.Write(u64(perm_hash) ^ CacheCheck::SealedMark);
    meta.Write(perm_idx);

    spec.Serialize(ar);
    info.Serialize(ar);

    CacheCheck::Sum binary{};
    {
        std::scoped_lock lock{binary_sums_mutex};
        const auto it = binary_sums.find(Serialization::ShaderBinaryName(info.pgm_hash, perm_idx));
        if (it != binary_sums.end()) {
            binary = it->second;
        }
    }
    Storage::DataBase::Instance().Save(Storage::BlobType::ShaderMeta,
                                       fmt::format("{:#018x}", perm_hash), Sealed(ar, binary));
}

void RegisterShaderBinary(std::vector<u32>&& spv, u64 pgm_hash, size_t perm_idx) {
    if (!Storage::DataBase::Instance().IsOpened()) {
        return;
    }

    auto name = Serialization::ShaderBinaryName(pgm_hash, perm_idx);
    {
        std::scoped_lock lock{binary_sums_mutex};
        binary_sums[name] = CacheCheck::SumOf(spv.data(), spv.size() * sizeof(u32));
    }
    Storage::DataBase::Instance().Save(Storage::BlobType::ShaderBinary, name, std::move(spv));
}

MetaState LoadShaderMeta(std::vector<u8>&& blob, u64 perm_hash, Shader::Info& info,
                         std::optional<Shader::Gcn::FetchShaderData>& fetch_shader_data,
                         Shader::StageSpecialization& spec, size_t& perm_idx, CacheCheck::Sum& binary) {
    // The seal comes first: the metadata holds native code, which reading it already registers.
    CacheCheck::Seal seal{};
    const auto found = CacheCheck::TakeSeal(blob, seal);
    if (found == CacheCheck::Found::Damaged) {
        return MetaState::Damaged;
    }
    if (found == CacheCheck::Found::Newer) {
        return MetaState::Other;
    }
    binary = seal.binary;
    const size_t stored_size = blob.size();
    Serialization::Archive ar{std::move(blob)};
    Serialization::Reader meta{ar};

    u32 meta_version{};
    meta.Read(meta_version);
    if (meta_version != Serialization::ShaderMetaVersion) {
        // All zero is what a power cut leaves; no version was ever 0.
        return meta_version == 0 ? MetaState::Damaged : MetaState::Other;
    }

    u32 binary_version{};
    meta.Read(binary_version);
    // The high bits are flags (the folded probe, show23-gfx); the shader decides them below.
    if ((binary_version & ~Show23Gfx::CacheFlagMask) != Serialization::ShaderBinaryVersion) {
        return MetaState::Other;
    }

    u64 perm_hash_ar{};
    meta.Read(perm_hash_ar);
    meta.Read(perm_idx);
    const u64 expected =
        found == CacheCheck::Found::Sealed ? perm_hash ^ CacheCheck::SealedMark : perm_hash;
    constexpr size_t MaxPermutations = 65536;
    if (perm_hash_ar != expected || perm_idx >= MaxPermutations) {
        return MetaState::Damaged;
    }

    if (!spec.Deserialize(ar) || !info.Deserialize(ar) || !ar.RestIsZero() ||
        HashCombine(info.pgm_hash, u64(perm_idx)) != perm_hash) {
        return MetaState::Damaged;
    }
    if (found == CacheCheck::Found::Unsealed) {
        // A file of the right size with zeros at its end is what a power cut leaves. Counts read as 0 then, and the
        // rest looks like padding; written again, such values give a shorter file.
        Serialization::Archive again;
        Serialization::Writer front{again};
        front.Write(meta_version);
        front.Write(binary_version);
        front.Write(perm_hash_ar);
        front.Write(perm_idx);
        spec.Serialize(again);
        info.Serialize(again);
        if (again.SizeBytes() != stored_size) {
            return MetaState::Damaged;
        }
    }
    // RefreshFlatBuf makes the buffer this large and copies up to 16 user data registers into it, unchecked.
    const size_t flat_size = info.srt_info.flattened_bufsize_dw;
    if (flat_size < 16 || flat_size > 65536 || info.flattened_ud_buf.size() > flat_size) {
        return MetaState::Damaged;
    }
    if (binary_version != Serialization::BinaryVersionFor(info)) {
        return MetaState::Other;
    }

    fetch_shader_data = spec.fetch_shader_data;
    return MetaState::Usable;
}

void ComputePipelineKey::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer key{ar};
    key.Write(value);
}

bool ComputePipelineKey::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader key{ar};
    key.Read(value);
    return !ar.Failed();
}

void ComputePipeline::SerializationSupport::Serialize(Serialization::Archive& ar) const {
    // Nothing here yet
    return;
}

bool ComputePipeline::SerializationSupport::Deserialize(Serialization::Archive& ar) {
    // Nothing here yet
    return true;
}

void GraphicsPipelineKey::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer key{ar};

    key.Write(this, sizeof(*this));
}

bool GraphicsPipelineKey::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader key{ar};

    key.Read(this, sizeof(*this));
    return !ar.Failed();
}

void GraphicsPipeline::SerializationSupport::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer sdata{ar};

    sdata.Write(&vertex_attributes, sizeof(vertex_attributes));
    sdata.Write(&vertex_bindings, sizeof(vertex_bindings));
    sdata.Write(&divisors, sizeof(divisors));
    sdata.Write(multisampling);
    sdata.Write(tcs);
    sdata.Write(tes);
}

bool GraphicsPipeline::SerializationSupport::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader sdata{ar};

    sdata.Read(&vertex_attributes, sizeof(vertex_attributes));
    sdata.Read(&vertex_bindings, sizeof(vertex_bindings));
    sdata.Read(&divisors, sizeof(divisors));
    sdata.Read(multisampling);
    sdata.Read(tcs);
    sdata.Read(tes);
    if (ar.Failed()) {
        return false;
    }
    // The name of the file covers the key only. This is what every whole file has here: the lists fit, the fixed
    // settings are there and point nowhere, the shaders are complete.
    const auto samples = static_cast<u32>(multisampling.rasterizationSamples);
    return vertex_attributes.size() <= vertex_attributes.capacity() &&
           vertex_bindings.size() <= vertex_bindings.capacity() && divisors.size() <= divisors.capacity() &&
           multisampling.sType == vk::StructureType::ePipelineMultisampleStateCreateInfo && !multisampling.pNext &&
           !multisampling.pSampleMask && std::has_single_bit(samples) && samples <= 64 &&
           (tcs.empty() || CacheCheck::SpirvComplete(tcs)) && (tes.empty() || CacheCheck::SpirvComplete(tes));
}

namespace {

/// Runs fn(i) for i in [0, count) on up to `threads` threads (the caller is one of them).
template <typename Fn>
void ParallelFor(size_t count, u32 threads, Fn&& fn) {
    if (count == 0) {
        return;
    }
    threads = static_cast<u32>(std::max<size_t>(1, std::min<size_t>(threads, count)));
    std::atomic<size_t> next{0};
    const auto run = [&] {
        for (size_t i = next.fetch_add(1); i < count; i = next.fetch_add(1)) {
            fn(i);
        }
    };
    std::vector<std::thread> pool;
    for (u32 t = 1; t < threads; ++t) {
        pool.emplace_back([&] {
            BbThreads::MakeBelowNormal();
            run();
        });
    }
    run();
    for (auto& thread : pool) {
        thread.join();
    }
}

/// One stored shader permutation, read from the cache.
struct LoadedStage {
    std::unique_ptr<Program> program; ///< holds the stored Info until it is inserted
    Shader::StageSpecialization spec;
    size_t perm_idx{};
    vk::ShaderModule module{};
    bool parsed = false; ///< metadata read: its permutation slot is known
    bool damaged = false; ///< a file of it was left out: the pipelines that use it are stored again
    // Filled by the serial insertion:
    Program* owner{};
    std::optional<Shader::Gcn::FetchShaderData> fetch_shader{};
    bool ready = false; ///< owner and module are usable
};

/// One stored pipeline key.
struct StoredPipeline {
    bool parsed = false;
    bool compute = false;
    GraphicsPipelineKey gkey{};
    GraphicsPipeline::SerializationSupport gsdata{};
    ComputePipelineKey ckey{};
    ComputePipeline::SerializationSupport csdata{};
    std::unique_ptr<GraphicsPipeline> gpipeline;
    std::unique_ptr<ComputePipeline> cpipeline;
};

/// One stored pipeline key. version stays 0 for a file of a newer engine.
MetaState ReadKey(std::vector<u8> data, const std::string& name, StoredPipeline& entry, u32& version) {
    CacheCheck::Seal seal{};
    const auto found = CacheCheck::TakeSeal(data, seal);
    if (found == CacheCheck::Found::Damaged) {
        return MetaState::Damaged;
    }
    if (found == CacheCheck::Found::Newer) {
        return MetaState::Other;
    }
    Serialization::Archive ar{std::move(data)};
    Serialization::Reader pldata{ar};
    pldata.Read(version);
    if (version != Serialization::PipelineKeyVersion) {
        // Zeros from the start are no version at all.
        return version ? MetaState::Other : MetaState::Damaged;
    }
    u32 is_compute{};
    pldata.Read(is_compute);
    entry.compute = is_compute != 0;
    const bool whole = entry.compute ? entry.ckey.Deserialize(ar) && entry.csdata.Deserialize(ar)
                                     : entry.gkey.Deserialize(ar) && entry.gsdata.Deserialize(ar);
    // A key ends exactly with its last value; bytes behind it are a seal that was lost. Its file is named after it.
    const auto expected_name = entry.compute
                                   ? fmt::format("c_{:#018x}", entry.ckey.value)
                                   : fmt::format("g_{:#018x}", std::hash<GraphicsPipelineKey>{}(entry.gkey));
    return whole && is_compute <= 1 && ar.IsEoS() && name == expected_name ? MetaState::Usable : MetaState::Damaged;
}
} // namespace

MetaState CheckPipelineKey(std::vector<u8> data, const std::string& name) {
    StoredPipeline entry;
    u32 version{};
    return ReadKey(std::move(data), name, entry, version);
}

void PipelineCache::StartWarmUp() {
    if (!EmulatorSettings.IsPipelineCacheEnabled()) {
        return;
    }
    // BB_WARM_MODE=0: no preload (the pipelines compile as the game needs them).
    if (const char* mode = std::getenv("BB_WARM_MODE"); mode && mode[0] == '0') {
        Storage::DataBase::Instance().FinishPreload();
        warm_done.store(true, std::memory_order_release);
        return;
    }
    Storage::DataBase::Instance().Open();
    warm_done.store(false, std::memory_order_release);
    warm_thread = std::thread([this] { WarmUpThread(); });
}

void PipelineCache::WaitWarm() {
    warm_done.wait(false, std::memory_order_acquire);
}

void PipelineCache::WarmUpThread() {
    Common::SetCurrentThreadName("bb:PipelineWarm");
    BbThreads::MakeBelowNormal();
    auto& db = Storage::DataBase::Instance();
    const auto t0 = std::chrono::steady_clock::now();
    const auto elapsed_ms = [&] {
        return std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0)
            .count();
    };

    // Check if cache is compatible: the shader profile (what the translator was told about the
    // GPU) and the GPU it was written by must both be the current ones.
    std::vector<u8> profile_data{};
    db.Load(Storage::BlobType::ShaderProfile, "profile", profile_data);
    std::vector<u8> device_data{};
    db.Load(Storage::BlobType::ShaderProfile, "device", device_data);
    const auto& device_tag = db.DeviceTag();
    const auto write_profile = [&] {
        profile_data.resize(sizeof(profile));
        std::memcpy(profile_data.data(), &profile, sizeof(profile));
        db.Save(Storage::BlobType::ShaderProfile, "profile", std::move(profile_data));
        db.Save(Storage::BlobType::ShaderProfile, "device",
                std::vector<u8>(device_tag.begin(), device_tag.end()));
    };
    bool compatible = true;
    if ((profile_data.empty() && db.CannotRead(Storage::BlobType::ShaderProfile, "profile")) ||
        (device_data.empty() && db.CannotRead(Storage::BlobType::ShaderProfile, "device"))) {
        // Another program holds the file: that says nothing about the cache. It used to be emptied here.
        std::printf("Pipeline cache: it cannot be read right now and is left alone; shaders are compiled as the game "
                    "needs them\n");
        db.FinishPreload();
        compatible = false;
    } else if (profile_data.empty()) {
        // Nobody knows which card or build made what lies here without a profile. A new folder is empty anyway.
        db.Clear();
        db.FinishPreload();
        write_profile();
        compatible = false;
    } else {
        if (profile_data.size() != sizeof(Shader::Profile)) {
            LOG_WARNING(Render, "Pipeline cache profile has unexpected size ({} != {})",
                        profile_data.size(), sizeof(Shader::Profile));
        }
        Shader::Profile cached_profile{};
        if (profile_data.size() == sizeof(Shader::Profile)) {
            std::memcpy(&cached_profile, profile_data.data(), sizeof(cached_profile));
        }
        // bbport: a cache folder also names its GPU; blobs another GPU wrote can pass the
        // profile comparison and then crash the driver's compiler (Intel igc64 on NVIDIA's).
        const bool same_device = device_data.size() == device_tag.size() &&
                                 std::equal(device_data.begin(), device_data.end(),
                                            device_tag.begin());
        if (profile_data.size() != sizeof(Shader::Profile) || cached_profile != profile ||
            !same_device) {
            // bbport: upstream closed the cache for the session here, so it was never rewritten
            // and every later session compiled every shader again (stutters on each new area).
            // Start a fresh cache for this build and GPU instead.
            const auto inputs = [](const Shader::Profile& p) {
                std::string name = p.supports_amd_shader_explicit_vertex_parameter ? "AMD" :
                                   p.supports_fragment_shader_barycentric ? "KHR" : "inputs-simple";
                if (p.needs_manual_interpolation) name += "+manual";
                if (p.manual_interpolation_for_mixed_inputs) name += "+inputs-mixed";
                if (p.simple_inputs_for_centroid) {
                    name += fmt::format("+inputs-centroid(v{})", p.input_policy_version);
                }
                return name;
            };
            const auto old = profile_data.size() == sizeof(Shader::Profile)
                                 ? inputs(cached_profile) : std::string{"unknown"};
            std::printf("Shader cache: rebuilding after %s change, inputs %s -> %s\n",
                        same_device ? "profile" : "device", old.c_str(), inputs(profile).c_str());
            db.Clear();
            db.FinishPreload();
            write_profile();
            compatible = false;
        }
    }
    if (!compatible) {
        warm_done.store(true, std::memory_order_release);
        warm_done.notify_all();
        return;
    }

    u32 threads = std::clamp<u32>(BbThreads::Available() > 2 ? BbThreads::Available() - 2 : 1, 1, 16);
    if (const char* env = std::getenv("BB_WARM_THREADS")) { // 1 = the old serial load, for timing
        threads = std::clamp<u32>(static_cast<u32>(std::atoi(env)), 1, 64);
    }
    if (EmulatorSettings.IsPipelineCacheArchived()) {
        threads = 1; // the zip reader is not thread-safe
    }
    const auto device = instance.GetDevice();

    // bbport: files a power cut or a frozen PC damaged are left out and removed; the game compiles
    // what they held when it needs it. They used to end the game, at every start.
    std::mutex damaged_mutex;
    std::vector<std::string> damaged_files;
    u32 not_removed = 0;
    const auto drop = [&](Storage::BlobType type, const std::string& name, const char* extension) {
        const bool removed = db.Remove(type, name);
        std::scoped_lock lock{damaged_mutex};
        not_removed += !removed;
        damaged_files.push_back(name + extension);
    };

    // 1. The stored pipeline keys.
    const auto names = db.ListBlobNames(Storage::BlobType::PipelineKey);
    std::vector<StoredPipeline> stored(names.size());
    ParallelFor(stored.size(), threads, [&](size_t i) {
        std::vector<u8> data;
        db.Load(Storage::BlobType::PipelineKey, names[i], data);
        if (data.empty()) {
            return;
        }
        u32 version{};
        const auto state = ReadKey(std::move(data), names[i], stored[i], version);
        if (state == MetaState::Damaged) {
            drop(Storage::BlobType::PipelineKey, names[i], ".key");
        } else if (state == MetaState::Other && version && version != Serialization::PipelineKeyVersion) {
            // A key of an older cache layout can never load again: drop it.
            std::error_code ec;
            std::filesystem::remove(db.Directory() / (names[i] + ".key"), ec);
        }
        stored[i].parsed = state == MetaState::Usable;
    });
    const double t_keys = elapsed_ms();

    // 2. The shader permutations those keys name, loaded once each.
    std::vector<u64> stage_hashes;
    for (const auto& entry : stored) {
        if (!entry.parsed) {
            continue;
        }
        if (entry.compute) {
            stage_hashes.push_back(entry.ckey.value);
        } else {
            for (const auto hash : entry.gkey.stage_hashes) {
                if (hash) {
                    stage_hashes.push_back(hash);
                }
            }
        }
    }
    std::ranges::sort(stage_hashes);
    stage_hashes.erase(std::unique(stage_hashes.begin(), stage_hashes.end()), stage_hashes.end());
    std::vector<LoadedStage> stages(stage_hashes.size());
    ParallelFor(stages.size(), threads, [&](size_t i) {
        auto& stage = stages[i];
        std::vector<u8> meta_blob;
        const auto meta_name = fmt::format("{:#018x}", stage_hashes[i]);
        db.Load(Storage::BlobType::ShaderMeta, meta_name, meta_blob);
        if (meta_blob.empty()) {
            return;
        }
        CacheCheck::Sum binary{};
        stage.program = std::make_unique<Program>();
        stage.spec.info = &stage.program->info;
        std::optional<Shader::Gcn::FetchShaderData> unused;
        const auto state = LoadShaderMeta(std::move(meta_blob), stage_hashes[i], stage.program->info,
                                          unused, stage.spec, stage.perm_idx, binary);
        if (state == MetaState::Damaged) {
            stage.program.reset();
            stage.damaged = true;
            drop(Storage::BlobType::ShaderMeta, meta_name, ".meta");
            return;
        }
        if (state == MetaState::Other ||
            Shader::Backend::SPIRV::IsForcedShader(stage.program->info.pgm_hash) ||
            BbFocusFix::FocusCentreShader(stage.program->info.pgm_hash)) {
            stage.program.reset();
            return;
        }
        stage.parsed = true;
        // Motion shaders need the session's buffer addresses: without them the slot is only
        // reserved, so a later permutation cannot take its index.
        const auto& info = stage.program->info;
        if (info.hw_stage == Shader::HwStage::Vertex &&
            stage.spec.runtime_info.hw.vs.motion_vectors &&
            Shader::MotionVectors::positions_address == 0) {
            return;
        }
        std::vector<u32> spv{};
        const auto spv_name = Serialization::ShaderBinaryName(info.pgm_hash, stage.perm_idx);
        db.Load(Storage::BlobType::ShaderBinary, spv_name, spv);
        if (spv.empty()) {
            return;
        }
        const bool whole = binary.bytes
                               ? CacheCheck::SumOf(spv.data(), spv.size() * sizeof(u32)) == binary
                               : CacheCheck::SpirvComplete(spv);
        if (!whole) {
            stage.damaged = true; // its slot stays reserved for this session
            drop(Storage::BlobType::ShaderBinary, spv_name, ".spv");
            db.Remove(Storage::BlobType::ShaderMeta, meta_name);
            return;
        }
        stage.module = CompileSPV(spv, device);
    });
    if (!damaged_files.empty()) {
        // A key of a shader that was left out would wait for it at every start: the game stores a new one.
        std::unordered_set<u64> gone;
        for (size_t i = 0; i < stages.size(); ++i) {
            if (stages[i].damaged) {
                gone.insert(stage_hashes[i]);
            }
        }
        for (size_t i = 0; i < stored.size(); ++i) {
            const auto& entry = stored[i];
            if (entry.parsed && (entry.compute ? gone.contains(entry.ckey.value)
                                               : std::ranges::any_of(entry.gkey.stage_hashes, [&](u64 hash) {
                                                     return hash && gone.contains(hash);
                                                 }))) {
                db.Remove(Storage::BlobType::PipelineKey, names[i]);
            }
        }
        std::printf("Pipeline cache: %zu damaged files left out (%s%s), %u could not be removed: they are built "
                    "again when the game needs them\n",
                    damaged_files.size(), damaged_files.front().c_str(), damaged_files.size() > 1 ? ", ..." : "",
                    not_removed);
    }
    const double t_shaders = elapsed_ms();
    // Everything is read: an archived cache turns writable now (the game saves what it compiles).
    db.FinishPreload();

    // 3. Into the program cache, in order. A permutation lives at its original index.
    std::unordered_map<u64, LoadedStage*> by_hash;
    std::vector<Program*> owners;
    for (size_t i = 0; i < stages.size(); ++i) {
        auto& stage = stages[i];
        if (!stage.parsed) {
            continue;
        }
        by_hash.emplace(stage_hashes[i], &stage);
        const u64 pgm_hash = stage.program->info.pgm_hash;
        const auto [it_pgm, new_program] = program_cache.try_emplace(pgm_hash);
        if (new_program) {
            it_pgm.value() = std::move(stage.program);
            owners.push_back(it_pgm.value().get());
        }
        Program* program = it_pgm.value().get();
        stage.owner = program;
        stage.spec.info = &program->info;
        stage.fetch_shader = stage.spec.fetch_shader_data;
        program->modules.resize(std::max(program->modules.size(), stage.perm_idx + 1));
        if (!stage.module) {
            continue; // slot reserved
        }
        if (!new_program) {
            const auto found =
                std::ranges::find(program->modules, stage.spec, &Program::Module::spec);
            if (found != program->modules.end() && found->module) {
                // The same permutation under another index: a store holding more than one
                // cache generation. Leave this pipeline to compile at runtime.
                device.destroyShaderModule(stage.module);
                stage.module = vk::ShaderModule{};
                LOG_WARNING(Render_Vulkan,
                            "Cached permutation {} of {:x} conflicts with index {}, skipping "
                            "preload",
                            stage.perm_idx, pgm_hash,
                            std::distance(program->modules.begin(), found));
                continue;
            }
        }
        program->modules[stage.perm_idx] = {stage.module, stage.spec};
        stage.ready = true;
    }
    const double t_programs = elapsed_ms();

    // 4. The programs are final: selection may start. (A permutation the game needs that is
    // not stored is appended behind the stored ones, as the reserved slots promise.)
    std::array<Shader::RuntimeInfo, MaxShaderStages> no_runtime_infos{};
    ParallelFor(owners.size(), threads, [&](size_t i) {
        owners[i]->info_template = std::make_unique<Shader::Info>(owners[i]->info);
    });
    warm_done.store(true, std::memory_order_release);
    warm_done.notify_all();
    const double t_ready = elapsed_ms();

    // 5. The pipelines themselves, on all threads, while the game already runs: each goes into
    // the map as it is done, unless the game built the same one first. They are built from
    // the programs' template Infos (the game refreshes the programs' own per draw) and then
    // pointed at the programs' Infos.
    std::atomic<u32> num_pipelines{0};
    ParallelFor(stored.size(), threads, [&](size_t i) {
        auto& entry = stored[i];
        if (!entry.parsed) {
            return;
        }
        if (entry.compute) {
            const auto it = by_hash.find(entry.ckey.value);
            if (it == by_hash.end() || !it->second->ready) {
                return;
            }
            {
                std::shared_lock lock{pipelines_mutex};
                if (compute_pipelines.contains(entry.ckey)) {
                    return;
                }
            }
            auto pipeline = std::make_unique<ComputePipeline>(
                instance, scheduler, desc_heap, profile, *pipeline_cache, entry.ckey,
                *it->second->owner->info_template, it->second->module, entry.csdata, true);
            pipeline->RebindStage(&it->second->owner->info);
            std::unique_lock lock{pipelines_mutex};
            num_pipelines += compute_pipelines.try_emplace(entry.ckey, std::move(pipeline)).second;
            return;
        }
        std::array<const Shader::Info*, MaxShaderStages> infos{};
        std::array<const Shader::Info*, MaxShaderStages> program_infos{};
        std::array<vk::ShaderModule, MaxShaderStages> modules{};
        std::optional<Shader::Gcn::FetchShaderData> fetch_shader;
        for (u32 stage = 0; stage < MaxShaderStages; ++stage) {
            const auto hash = entry.gkey.stage_hashes[stage];
            if (!hash) {
                continue;
            }
            const auto it = by_hash.find(hash);
            if (it == by_hash.end() || !it->second->ready) {
                return;
            }
            infos[stage] = it->second->owner->info_template.get();
            program_infos[stage] = &it->second->owner->info;
            modules[stage] = it->second->module;
            if (it->second->fetch_shader) {
                fetch_shader = it->second->fetch_shader;
            }
        }
        // The game may need (and build) the same pipeline meanwhile: build it only once.
        const u64 claim_id = std::hash<GraphicsPipelineKey>{}(entry.gkey) ^ PipelineClaimTag;
        AcquireClaim(claim_id);
        {
            std::shared_lock lock{pipelines_mutex};
            if (graphics_pipelines.contains(entry.gkey)) {
                ReleaseClaim(claim_id);
                return;
            }
        }
        auto pipeline = std::make_unique<GraphicsPipeline>(
            instance, scheduler, desc_heap, profile, entry.gkey, *pipeline_cache, infos,
            no_runtime_infos, fetch_shader, modules, entry.gsdata, true);
        pipeline->RebindStages(program_infos);
        {
            std::unique_lock lock{pipelines_mutex};
            num_pipelines +=
                graphics_pipelines.try_emplace(entry.gkey, std::move(pipeline)).second;
        }
        ReleaseClaim(claim_id);
    });
    const u32 num_total_pipelines = static_cast<u32>(stored.size());
    LOG_INFO(Render, "Preloaded {} pipelines", num_pipelines.load());
    if (num_total_pipelines > num_pipelines.load()) {
        LOG_WARNING(Render, "{} stale pipelines were found. Consider re-generating the cache",
                    num_total_pipelines - num_pipelines.load());
    }
    std::printf("Pipeline cache: preloaded %u of %u pipelines (%u shaders, %u threads) in %.0f ms "
                "(keys %.0f, shaders %.0f, programs %.0f, pipelines %.0f); the game could select from %.0f ms\n",
                num_pipelines.load(), num_total_pipelines, u32(stages.size()), threads, elapsed_ms(),
                t_keys, t_shaders - t_keys, t_programs - t_shaders, elapsed_ms() - t_programs,
                t_ready);
    // The driver's cache gets the entries this preload had to compile.
    if (driver_cache_loaded_size != DriverCacheSize()) {
        driver_cache_dirty.fetch_add(1);
    }
}

void PipelineCache::Sync() {
    Storage::DataBase::Instance().Close();
}
} // namespace Vulkan

namespace Shader {

void Info::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer info{ar};

    info.Write(this, sizeof(InfoPersistent));
    info.Write(flattened_ud_buf);
    srt_info.Serialize(ar);
}

bool Info::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader info{ar};

    info.Read(this, sizeof(Shader::InfoPersistent));
    info.Read(flattened_ud_buf);

    return srt_info.Deserialize(ar);
}

void Gcn::FetchShaderData::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer fetch{ar};
    ar.Grow(6 + attributes.size() * sizeof(VertexAttribute));

    fetch.Write(size);
    fetch.Write(vertex_offset_sgpr);
    fetch.Write(instance_offset_sgpr);
    fetch.Write(attributes);
}

bool Gcn::FetchShaderData::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader fetch{ar};

    fetch.Read(size);
    fetch.Read(vertex_offset_sgpr);
    fetch.Read(instance_offset_sgpr);
    fetch.Read(attributes);

    return !ar.Failed();
}

void PersistentSrtInfo::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer srt{ar};

    srt.Write(this, sizeof(*this));
    if (walker_func_size) {
        srt.Write(reinterpret_cast<void*>(walker_func), walker_func_size);
    }
}

bool PersistentSrtInfo::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader srt{ar};

    srt.Read(this, sizeof(*this));

    if (ar.Failed() || walker_func_size > ar.Left()) {
        walker_func = nullptr;
        walker_func_size = 0;
        ar.Fail();
        return false;
    }
    if (walker_func_size && ar.CurrPtr()[walker_func_size - 1] != 0xC3) {
        // GenerateSrtProgram ends every function with a return. Half a function would be run as it is.
        walker_func = nullptr;
        walker_func_size = 0;
        ar.Fail();
        return false;
    }
    walker_func = nullptr; // the stored value is an address of the session that wrote the file
    if (walker_func_size) {
        walker_func = RegisterWalkerCode(ar.CurrPtr(), walker_func_size);
        ar.Advance(walker_func_size);
    }

    return true;
}

void StageSpecialization::Serialize(Serialization::Archive& ar) const {
    Serialization::Writer spec{ar};

    spec.Write(start);
    spec.Write(runtime_info);

    spec.Write(bitset.to_string());

    if (fetch_shader_data) {
        spec.Write(sizeof(*fetch_shader_data));
        fetch_shader_data->Serialize(ar);
    } else {
        spec.Write(size_t{0});
    }

    spec.Write(vs_attribs);
    spec.Write(buffers);
    spec.Write(images);
    spec.Write(fmasks);
    spec.Write(samplers);
}

bool StageSpecialization::Deserialize(Serialization::Archive& ar) {
    Serialization::Reader spec{ar};

    spec.Read(start);
    spec.Read(runtime_info);

    std::string bits{};
    spec.Read(bits);
    if (bits.find_first_not_of("01") != std::string::npos) { // the constructor throws on anything else
        ar.Fail();
        return false;
    }
    bitset = std::bitset<MaxStageResources>(bits);

    u64 fetch_data_size{};
    spec.Read(fetch_data_size);

    if (fetch_data_size) {
        Gcn::FetchShaderData fetch_data;
        fetch_data.Deserialize(ar);
        fetch_shader_data = fetch_data;
    }

    spec.Read(vs_attribs);
    spec.Read(buffers);
    spec.Read(images);
    spec.Read(fmasks);
    spec.Read(samplers);

    return !ar.Failed();
}

} // namespace Shader
