// SPDX-License-Identifier: GPL-2.0-or-later
// Copies between images and buffers are measured exactly: one byte too many is caught, and a copy
// that fills its buffer to the last byte is let through.
#include <cstdio>
#include <cstdlib>

#include "video_core/renderer_vulkan/vk_copy_bounds.h"

using namespace Vulkan;

static unsigned checks;
#define CHECK(...) do {                                                            \
    if (!(__VA_ARGS__)) {                                                           \
        std::fprintf(stderr, "Copy bounds failed at line %d\n", __LINE__);           \
        std::exit(1);                                                               \
    }                                                                              \
    ++checks;                                                                      \
} while (false)

static vk::BufferImageCopy Copy(uint32_t width, uint32_t height, uint32_t row = 0, uint32_t rows = 0,
                                uint32_t depth = 1, uint32_t layers = 1, uint64_t offset = 0,
                                vk::ImageAspectFlags aspect = vk::ImageAspectFlagBits::eColor) {
    vk::BufferImageCopy copy;
    copy.bufferOffset = offset;
    copy.bufferRowLength = row;
    copy.bufferImageHeight = rows;
    copy.imageSubresource.aspectMask = aspect;
    copy.imageSubresource.layerCount = layers;
    copy.imageExtent = vk::Extent3D{width, height, depth};
    return copy;
}

// `size` is exactly what the copy needs.
static void Exact(const vk::BufferImageCopy& copy, vk::Format format, uint64_t size) {
    CHECK(CopyBounds::ImageCopySize(copy, format) == size);
    CHECK(CopyBounds::Inside(copy, format, copy.bufferOffset + size));
    CHECK(!CopyBounds::Inside(copy, format, copy.bufferOffset + size - 1));
}

int main() {
    using F = vk::Format;
    constexpr uint64_t MiB = 1 << 20;
    // Plain pictures, and rows padded in the buffer (the last row isn't padded).
    Exact(Copy(1920, 1080), F::eR8G8B8A8Unorm, 1920ull * 1080 * 4);
    Exact(Copy(1920, 1080, 2048, 1088), F::eR16G16B16A16Sfloat, (1079ull * 2048 + 1920) * 8);
    // Compressed pictures count in blocks, also when the size isn't a multiple of four.
    Exact(Copy(4096, 4096), F::eBc7SrgbBlock, 16 * MiB);
    Exact(Copy(4096, 4096), F::eBc1RgbaUnormBlock, 8 * MiB);
    Exact(Copy(1, 1, 32, 32), F::eBc3UnormBlock, 16);
    Exact(Copy(6, 6, 32, 32), F::eBc7UnormBlock, 8 * 16 + 2 * 16);
    // Layers and volumes; every slice but the last has its full padded height.
    Exact(Copy(256, 256, 256, 256, 1, 6), F::eR8G8B8A8Unorm, 6ull * 256 * 256 * 4);
    Exact(Copy(100, 50, 128, 64, 3, 1), F::eR8Unorm, 2ull * 128 * 64 + 49 * 128 + 100);
    // One plane of a depth picture: 16-bit depth takes 2 bytes, 32-bit depth 4, stencil 1.
    const auto depth = vk::ImageAspectFlagBits::eDepth, stencil = vk::ImageAspectFlagBits::eStencil;
    Exact(Copy(2048, 2048, 0, 0, 1, 1, 0, depth), F::eD16UnormS8Uint, 8 * MiB);
    Exact(Copy(2048, 2048, 0, 0, 1, 1, 0, depth), F::eD32SfloatS8Uint, 16 * MiB);
    Exact(Copy(2048, 2048, 0, 0, 1, 1, 0, stencil), F::eD32SfloatS8Uint, 4 * MiB);
    // A 48 MiB buffer, as in the crash of 2026-12-22: a mip behind its end is caught, wherever it starts.
    Exact(Copy(4096, 2048, 0, 0, 1, 1, 16 * MiB), F::eR8G8B8A8Unorm, 32 * MiB);
    CHECK(CopyBounds::Inside(Copy(4096, 2048, 0, 0, 1, 1, 16 * MiB), F::eR8G8B8A8Unorm, 48 * MiB));
    CHECK(!CopyBounds::Inside(Copy(4096, 2048, 0, 0, 1, 1, 16 * MiB + 4), F::eR8G8B8A8Unorm, 48 * MiB));
    CHECK(!CopyBounds::Inside(Copy(4, 4, 0, 0, 1, 1, 48 * MiB), F::eBc7SrgbBlock, 48 * MiB));
    CHECK(!CopyBounds::Inside(Copy(4, 4, 0, 0, 1, 1, 64 * MiB), F::eBc7SrgbBlock, 48 * MiB));
    // Nothing to copy, and sizes that don't fit in 32 bits.
    CHECK(CopyBounds::ImageCopySize(Copy(0, 4), F::eR8Unorm) == 0);
    Exact(Copy(16384, 16384, 0, 0, 1, 4), F::eR32G32B32A32Sfloat, 16ull * 1024 * MiB);
    CHECK(!CopyBounds::Inside(~0ull - 3, 8, 16) && !CopyBounds::Inside(8, ~0ull, 16));
    // Buffer to buffer: both sides count.
    CHECK(CopyBounds::Inside(vk::BufferCopy{16, 0, 48}, 64, 48));
    CHECK(!CopyBounds::Inside(vk::BufferCopy{17, 0, 48}, 64, 48));
    CHECK(!CopyBounds::Inside(vk::BufferCopy{16, 1, 48}, 64, 48));
    std::printf("Copy bounds: %u checks passed\n", checks);
    return 0;
}
