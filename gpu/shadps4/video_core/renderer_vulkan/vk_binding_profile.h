// SPDX-FileCopyrightText: Copyright 2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#pragma once

#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <cstdlib>
#include <cstring>
#include <span>
#include <vector>

#include <fmt/format.h>

#include "bbport_toggles.h"
#include "shader_recompiler/resource.h"
#include "video_core/renderer_vulkan/vk_common.h"

namespace Vulkan {

// History belongs to the scheduler's recording producer. Window counters are read by VideoOut.
class GuestBindingProfile {
public:
    struct DispatchRange {
        vk::Buffer buffer;
        u64 offset;
        u32 size;
        bool written;
    };

    static bool Enabled() {
        static const bool enabled = [] {
            const char* value = std::getenv("BB_BINDING_PROFILE");
            return value && std::strcmp(value, "1") == 0;
        }();
        return enabled;
    }

    /// Toggle 1 << 62 records every push constant block and descriptor write again.
    static bool ReuseEnabled() {
        return !BbToggle::Disabled(BbToggle::PushBindingReuse);
    }

    struct ResourceUpdates {
        u64 unchanged_writes{};
        bool skip_constants{};
    };

    /// Toggle 1 << 63 binds the pipeline for every draw and dispatch again.
    static bool PipelineReuseEnabled() {
        return !BbToggle::Disabled(BbToggle::PipelineBindReuse);
    }

    void Invalidate() noexcept {
        for (auto& state : bind_points) {
            state.pipeline = nullptr;
            state.layout = nullptr;
        }
        push_layout = nullptr;
        BreakDispatchChain();
    }

    void BreakDispatchChain() noexcept {
        run_length = 0;
    }

    bool NotePipeline(vk::PipelineBindPoint point, vk::Pipeline pipeline) noexcept {
        // The history is kept while the reuse is switched off, so switching it on in a running
        // game starts from what the command buffer really has bound.
        const bool count = Enabled();
        const bool reuse = PipelineReuseEnabled();
        auto& state = bind_points[Index(point)];
        const bool repeated = state.pipeline == pipeline;
        const bool emit = !repeated || !reuse;
        if (count) {
            if (point == vk::PipelineBindPoint::eGraphics) {
                BreakDispatchChain();
            }
            auto& stats = binding_stats[Index(point)];
            ++stats.pipeline_binds;
            stats.pipeline_repeats += repeated;
            stats.pipeline_emitted += emit;
        }
        state.pipeline = pipeline;
        return emit;
    }

    ResourceUpdates NoteResources(vk::PipelineBindPoint point, vk::PipelineLayout layout,
                                  std::span<const vk::WriteDescriptorSet> writes,
                                  const Shader::PushData& push, bool push_descriptors) {
        const bool count = Enabled();
        const bool reuse = ReuseEnabled();
        auto& state = bind_points[Index(point)];
        if (!count && !reuse) {
            // Nothing is compared: forget, so a later switch-on starts from full updates.
            state.layout = nullptr;
            state.single_writes = false;
            push_layout = nullptr;
            return {};
        }
        const bool same_layout = state.layout == layout;
        // Push constants are command buffer state shared by both bind points: a block pushed
        // for a dispatch replaces the bytes a later draw reads. Only the last block pushed,
        // through this very layout, counts as still there.
        state.same_push = push_layout == layout &&
                          std::memcmp(&last_push, &push, sizeof(push)) == 0;
        ResourceUpdates updates{.skip_constants = reuse && state.same_push};

        // Single-element writes have one identity per write in the exact same order. Arrays
        // keep the normal update path, including writes that span consecutive bindings.
        const bool single_writes = push_descriptors && writes.size() <= sizeof(u64) * 8 &&
                                   std::ranges::all_of(writes, [](const auto& write) {
                                       return write.descriptorCount == 1;
                                   });
        incoming.clear();
        const bool complete = (count || single_writes) && DescribeWrites(writes, incoming);
        const bool comparable = same_layout && complete && !incoming.empty() &&
                                incoming.size() == state.descriptors.size();
        const bool filter = reuse && single_writes && state.single_writes;
        u32 unchanged_elements = 0;
        u32 unchanged_writes = 0;
        if (comparable && (count || filter)) {
            for (size_t i = 0; i < incoming.size(); ++i) {
                const bool unchanged = incoming[i] == state.descriptors[i];
                unchanged_elements += unchanged;
                if (filter && unchanged) {
                    updates.unchanged_writes |= u64{1} << i;
                    ++unchanged_writes;
                }
            }
        }
        state.same_set = comparable && unchanged_elements == incoming.size();
        if (count) {
            auto& stats = binding_stats[Index(point)];
            ++stats.resource_calls;
            stats.push_repeats += state.same_push;
            stats.constants_emitted += !updates.skip_constants;
            if (!writes.empty()) {
                ++stats.descriptor_sets;
                stats.descriptor_repeats += state.same_set;
                stats.push_descriptor_repeats += state.same_set && push_descriptors;
                stats.full_repeats += state.same_set && state.same_push;
                stats.descriptor_elements += complete ? static_cast<u32>(incoming.size()) : 0;
                stats.same_elements += unchanged_elements;
                stats.writes += static_cast<u32>(writes.size());
                stats.writes_emitted += static_cast<u32>(writes.size()) - unchanged_writes;
                stats.sets_emitted += writes.size() > unchanged_writes;
            }
        }
        if (!complete) {
            incoming.clear();
        }
        state.descriptors.swap(incoming);
        state.layout = layout;
        state.single_writes = single_writes;
        push_layout = layout;
        std::memcpy(&last_push, &push, sizeof(push));
        return updates;
    }

    void NoteTargetDispatch(std::span<const DispatchRange> ranges, std::array<u32, 3> groups,
                            bool barrier, bool readback, bool untracked_access) {
        auto& stats = dispatch_stats;
        ++stats.dispatches;
        if (run_length++) {
            ++stats.adjacent;
            bool raw = false;
            bool war = false;
            bool waw = false;
            for (const auto& old : last_ranges) {
                for (const auto& next : ranges) {
                    if (old.buffer == next.buffer && old.offset < next.offset + next.size &&
                        next.offset < old.offset + old.size) {
                        raw |= old.written && !next.written;
                        war |= !old.written && next.written;
                        waw |= old.written && next.written;
                    }
                }
            }
            stats.raw += raw;
            stats.war += war;
            stats.waw += waw;
            stats.barrier += barrier;
            stats.readback += readback || last_readback;
            stats.untracked += untracked_access || last_untracked;
            const auto& state = bind_points[Index(vk::PipelineBindPoint::eCompute)];
            stats.same_set += state.same_set;
            stats.same_push += state.same_push;
            stats.same_groups += last_groups == groups;
            stats.no_observed_hazard += !raw && !war && !waw && !barrier &&
                                        !readback && !last_readback &&
                                        !untracked_access && !last_untracked;
        } else {
            ++stats.runs;
        }
        auto top = stats.longest.load(std::memory_order_relaxed);
        while (top < run_length && !stats.longest.compare_exchange_weak(
                                       top, run_length, std::memory_order_relaxed)) {
        }
        last_ranges.assign(ranges.begin(), ranges.end());
        last_groups = groups;
        last_readback = readback;
        last_untracked = untracked_access;
    }

    static void Report() {
        const auto take = [](auto& value) { return value.exchange(0, std::memory_order_relaxed); };
        for (size_t i = 0; i < binding_stats.size(); ++i) {
            auto& s = binding_stats[i];
            fmt::print("Binding profile {}: pipeline={}, repeated={}, resources={}, "
                       "sets={}, same_sets={}, same_push_sets={}, same_constants={}, "
                       "same_set_and_constants={}, elements={}, same_elements={}, writes={}, "
                       "writes_emitted={}, sets_emitted={}, constants_emitted={}, pipeline_emitted={}\n",
                       i == 0 ? "graphics" : "compute", take(s.pipeline_binds),
                       take(s.pipeline_repeats), take(s.resource_calls), take(s.descriptor_sets),
                       take(s.descriptor_repeats), take(s.push_descriptor_repeats),
                       take(s.push_repeats), take(s.full_repeats), take(s.descriptor_elements),
                       take(s.same_elements), take(s.writes), take(s.writes_emitted),
                       take(s.sets_emitted), take(s.constants_emitted), take(s.pipeline_emitted));
        }
        auto& s = dispatch_stats;
        fmt::print("Binding profile 46487ff8: dispatches={}, runs={}, adjacent={}, longest={}, "
                   "RAW={}, WAR={}, WAW={}, barrier={}, readback={}, unknown={}, same_set={}, "
                   "same_constants={}, same_groups={}, no_observed_hazard={}\n",
                   take(s.dispatches), take(s.runs), take(s.adjacent), take(s.longest),
                   take(s.raw), take(s.war), take(s.waw), take(s.barrier), take(s.readback),
                   take(s.untracked), take(s.same_set), take(s.same_push), take(s.same_groups),
                   take(s.no_observed_hazard));
    }

private:
    struct Descriptor {
        u32 binding;
        u32 element;
        vk::DescriptorType type;
        std::array<u64, 3> value;
        bool operator==(const Descriptor&) const = default;
    };
    struct BindPointState {
        vk::Pipeline pipeline;
        vk::PipelineLayout layout;
        std::vector<Descriptor> descriptors;
        bool same_set{};
        bool same_push{};
        bool single_writes{};
    };
    struct BindingStats {
        std::atomic<u32> pipeline_binds, pipeline_repeats, pipeline_emitted, resource_calls,
            descriptor_sets,
            descriptor_repeats, push_descriptor_repeats, push_repeats, full_repeats,
            descriptor_elements, same_elements, writes, writes_emitted, sets_emitted,
            constants_emitted;
    };
    struct DispatchStats {
        std::atomic<u32> dispatches, runs, adjacent, longest, raw, war, waw, barrier, readback,
            untracked, same_set, same_push, same_groups, no_observed_hazard;
    };

    static size_t Index(vk::PipelineBindPoint point) noexcept {
        return point == vk::PipelineBindPoint::eCompute ? 1 : 0;
    }

    static bool DescribeWrites(std::span<const vk::WriteDescriptorSet> writes,
                               std::vector<Descriptor>& dest) {
        for (const auto& write : writes) {
            if (write.pNext) {
                return false;
            }
            for (u32 i = 0; i < write.descriptorCount; ++i) {
                std::array<u64, 3> identity;
                if (write.pBufferInfo) {
                    const auto& info = write.pBufferInfo[i];
                    identity = {std::bit_cast<u64>(VkBuffer(info.buffer)), info.offset, info.range};
                } else if (write.pImageInfo) {
                    const auto& info = write.pImageInfo[i];
                    identity = {std::bit_cast<u64>(VkSampler(info.sampler)),
                                std::bit_cast<u64>(VkImageView(info.imageView)),
                                u64(info.imageLayout)};
                } else if (write.pTexelBufferView) {
                    identity = {std::bit_cast<u64>(VkBufferView(write.pTexelBufferView[i])), 0, 0};
                } else {
                    return false;
                }
                dest.emplace_back(write.dstBinding, write.dstArrayElement + i,
                                  write.descriptorType, identity);
            }
        }
        return true;
    }

    static inline std::array<BindingStats, 2> binding_stats{};
    static inline DispatchStats dispatch_stats{};
    std::array<BindPointState, 2> bind_points{};
    vk::PipelineLayout push_layout; ///< the layout of the last push constant block
    Shader::PushData last_push{};
    std::vector<Descriptor> incoming;
    std::vector<DispatchRange> last_ranges;
    std::array<u32, 3> last_groups{};
    u32 run_length{};
    bool last_readback{};
    bool last_untracked{};
};

} // namespace Vulkan
