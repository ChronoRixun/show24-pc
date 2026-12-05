// SPDX-License-Identifier: GPL-2.0-or-later
// bbport: small read-only guest buffers (constants) copied by the GPU command thread (stage A of
// the draw pipeline, vk_draw_pipe.h) into this ring, so the draw recording thread only binds
// them. Positions are monotonic byte counts; a region is reused once the submission that
// recorded its last draw has completed on the GPU. Stage B stamps each packet it records with
// the submission tick (Stamp), stage A retires stamps whose tick the GPU has passed.

#pragma once

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdlib>

#include "common/assert.h"
#include "common/types.h"
#include "video_core/buffer_cache/buffer.h"
#include "video_core/renderer_vulkan/vk_scheduler.h"

namespace Vulkan {

class ConstantRing {
public:
    /// MLB The Show's batting view copies about 45 MiB of constants a frame, and about three
    /// frames are in flight before a region retires: 32 MiB served a fifth of that, the rest
    /// fell back to the draw recording thread's stream copies.
    static constexpr u64 DefaultCapacity = 96ull << 20;
    /// BB_CONSTANT_RING_MB=N: N MiB instead (64 to 1024), for scenes that copy more. The Show
    /// 23's widest stadium views bind about 150 MiB a frame before the copy reuse.
    static u64 ConfiguredCapacity() {
        const char* env = std::getenv("BB_CONSTANT_RING_MB");
        const u64 mib = env ? std::strtoull(env, nullptr, 10) : 0;
        return mib ? std::clamp<u64>(mib, 64, 1024) << 20 : DefaultCapacity;
    }
    /// Toggle 1 << 58 (RingMemo) off: the ring behaves as the 32 MiB one without a reuse guard.
    static constexpr u64 LegacyWindow = 32ull << 20;
    /// A copy may be bound again by a later packet (Rasterizer::CollectRingBindings) while it
    /// lies at most ReuseSpan behind the write position. Bytes are handed out again only once
    /// the GPU is done with everything up to ReuseGuard past them, which covers that packet:
    /// its own allocations end less than ReuseGuard - ReuseSpan after the write position it
    /// started at (five graphics stages of 40 buffers at the stream threshold: 3.2 MiB).
    static constexpr u64 ReuseGuard = 8ull << 20;
    static constexpr u64 ReuseSpan = 2ull << 20;

    ConstantRing(const Instance& instance, Scheduler& scheduler_)
        : scheduler{scheduler_},
          capacity{ConfiguredCapacity()},
          buffer{instance, 0, capacity, VideoCore::MemoryType::Stream, "bbport constant ring"} {
        ASSERT(!buffer.mapped_data.empty());
    }

    [[nodiscard]] vk::Buffer Handle() const noexcept {
        return buffer.Handle();
    }

    /// Stage A: `size` bytes at `alignment`; returns the ring offset, or nullopt when the ring is
    /// still in use by the GPU (the caller leaves the binding to stage B).
    std::optional<u64> Allocate(u64 size, u64 alignment) {
        u64 at = (position + alignment - 1) & ~(alignment - 1);
        if (at % capacity + size > capacity) {
            at += capacity - at % capacity; // wrap to the ring start
        }
        const bool legacy = BbToggle::Disabled(BbToggle::RingMemo);
        const u64 window = legacy ? LegacyWindow : capacity;
        const auto in_use = [&] {
            const u64 end = at + size + (legacy ? 0 : ReuseGuard);
            return end > window && end - window > retired;
        };
        if (in_use()) {
            Retire();
            if (in_use()) {
                return std::nullopt;
            }
        }
        position = at + size;
        return at % capacity;
    }

    [[nodiscard]] u8* Data(u64 offset) noexcept {
        return buffer.mapped_data.data() + offset;
    }

    /// Stage A, after writing: makes the bytes visible to the GPU.
    void Flush(u64 offset, u64 size) {
        buffer.Flush(offset, size);
    }

    /// Stage A: the position the next packet's allocations end at.
    [[nodiscard]] u64 Position() const noexcept {
        return position;
    }

    /// Stage B, after recording a packet whose allocations end at `end`. Stamps of one
    /// submission tick are merged: only the last end per tick is published.
    void Stamp(u64 end) {
        const u64 tick = scheduler.CurrentTick();
        // Also when nothing was allocated since: a full ring allocates nothing, and without
        // this the last stamp of a submission waited for an allocation that could not come.
        // Packets that only bind earlier copies again stay covered by the reuse guard.
        if (tick != pending_tick && pending_end != last_published) {
            Publish(pending_end, pending_tick);
        }
        if (end == pending_end) {
            return;
        }
        pending_end = end;
        pending_tick = tick;
    }

private:
    void Publish(u64 end, u64 tick) {
        const u64 at = stamps_head.load(std::memory_order_relaxed);
        if (at - stamps_tail.load(std::memory_order_acquire) >= stamps.size()) {
            return; // full: this region retires with a later stamp
        }
        stamps[at % stamps.size()] = {end, tick};
        stamps_head.store(at + 1, std::memory_order_release);
        last_published = end;
    }

    void Retire() {
        auto* semaphore = scheduler.GetWorkSemaphore();
        semaphore->Refresh();
        u64 at = stamps_tail.load(std::memory_order_relaxed);
        const u64 head = stamps_head.load(std::memory_order_acquire);
        while (at < head && semaphore->IsFree(stamps[at % stamps.size()].tick)) {
            retired = stamps[at % stamps.size()].end;
            ++at;
        }
        stamps_tail.store(at, std::memory_order_release);
    }

    struct StampEntry {
        u64 end;
        u64 tick;
    };
    Scheduler& scheduler;
    const u64 capacity;
    VideoCore::Buffer buffer;
    u64 position = 0;     ///< stage A
    u64 retired = 0;      ///< stage A: the GPU is done with everything before this
    u64 pending_end = 0, pending_tick = 0, last_published = 0; ///< stage B
    std::array<StampEntry, 1024> stamps{};
    alignas(64) std::atomic<u64> stamps_head{0}; ///< stage B writes
    alignas(64) std::atomic<u64> stamps_tail{0}; ///< stage A reads
};

} // namespace Vulkan
