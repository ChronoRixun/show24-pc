// SPDX-License-Identifier: GPL-2.0-or-later
// bbport: whether a copy between a buffer and an image, or between two buffers, stays inside the
// buffer. The driver doesn't check it: a copy that ends past its buffer writes over whatever lies
// behind it, or the graphics device is lost. No device is needed (tests/test_copy_bounds.cpp).
#pragma once

#include <algorithm>
#include <cstdint>
#include <span>
#include <vulkan/vulkan.hpp>
#include <vulkan/vulkan_format_traits.hpp>

namespace Vulkan::CopyBounds {

/// Bytes from bufferOffset to the last byte of the copy (Vulkan's buffer addressing for image copies).
inline uint64_t ImageCopySize(const vk::BufferImageCopy& copy, const vk::Format pixel_format) {
    const uint32_t row_length = copy.bufferRowLength ? copy.bufferRowLength : copy.imageExtent.width;
    const uint32_t height = copy.bufferImageHeight ? copy.bufferImageHeight : copy.imageExtent.height;

    const auto block = vk::blockExtent(pixel_format);
    // Buffer transfers of a combined depth/stencil format select a single plane.
    uint32_t block_size = vk::blockSize(pixel_format);
    if (copy.imageSubresource.aspectMask == vk::ImageAspectFlagBits::eStencil) {
        block_size = 1;
    } else if (copy.imageSubresource.aspectMask == vk::ImageAspectFlagBits::eDepth) {
        block_size = pixel_format == vk::Format::eD16Unorm ||
                     pixel_format == vk::Format::eD16UnormS8Uint ? 2u : 4u;
    }
    const uint64_t row_pitch = ((uint64_t(row_length) + block[0] - 1) / block[0]) * block_size;
    const uint64_t slice_pitch = ((uint64_t(height) + block[1] - 1) / block[1]) * row_pitch;

    const uint64_t width_in_blocks = (uint64_t(copy.imageExtent.width) + block[0] - 1) / block[0];
    const uint64_t height_in_blocks = (uint64_t(copy.imageExtent.height) + block[1] - 1) / block[1];
    const uint64_t num_slices = uint64_t(copy.imageExtent.depth) * copy.imageSubresource.layerCount;
    if (!width_in_blocks || !height_in_blocks || !num_slices) {
        return 0;
    }
    return (num_slices - 1) * slice_pitch + (height_in_blocks - 1) * row_pitch +
           width_in_blocks * block_size;
}

inline bool Inside(uint64_t offset, uint64_t size, uint64_t buffer_size) {
    return offset <= buffer_size && size <= buffer_size - offset;
}

inline bool Inside(const vk::BufferImageCopy& copy, vk::Format format, uint64_t buffer_size) {
    return Inside(copy.bufferOffset, ImageCopySize(copy, format), buffer_size);
}

inline bool Inside(const vk::BufferCopy& copy, uint64_t src_size, uint64_t dst_size) {
    return Inside(copy.srcOffset, copy.size, src_size) && Inside(copy.dstOffset, copy.size, dst_size);
}

} // namespace Vulkan::CopyBounds
