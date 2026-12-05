// SPDX-License-Identifier: GPL-2.0-or-later
// Buffer transfers of a guest D16 depth plane whose host image was promoted to D24S8 or D32S8
// (devices without D16_UNORM_S8_UINT attachments). The host copy writes and reads four bytes
// per depth texel; a compute pass converts between that and the guest's two bytes.

#include <algorithm>
#include <atomic>
#include <cstdio>

#include "common/alignment.h"
#include "video_core/host_shaders/depth_plane_transfer_comp.h"
#include "video_core/renderer_vulkan/vk_instance.h"
#include "video_core/renderer_vulkan/vk_runtime.h"
#include "video_core/renderer_vulkan/vk_scheduler.h"
#include "video_core/renderer_vulkan/vk_shader_util.h"

namespace Vulkan {
namespace {
struct DepthRegion {
    u32 width, rows, pitch, first, upload, float_depth;
};
} // namespace

bool Runtime::PromotedGuestDepth(const VideoCore::Image& image) const {
    if (image.info.num_bits != 16 ||
        image.info.pixel_format != vk::Format::eD16UnormS8Uint ||
        !image.backing) {
        return false;
    }
    const auto format = image.backing->image.image_ci.format;
    return format == vk::Format::eD24UnormS8Uint || format == vk::Format::eD32SfloatS8Uint;
}

bool Runtime::CanCopyGuestDepth(const VideoCore::Image& image) const {
    if (!PromotedGuestDepth(image) ||
        image.backing->image.image_ci.samples == vk::SampleCountFlagBits::e1) {
        return true;
    }
    // A buffer/image transfer cannot address samples in a multisampled attachment.
    static std::atomic<u32> reports{};
    if (reports.fetch_add(1, std::memory_order_relaxed) < 4) {
        std::printf("Depth transfer: multisample guest plane unavailable at %#llx (%ux%u)\n",
                    static_cast<unsigned long long>(image.info.guest_address),
                    image.info.size.width, image.info.size.height);
    }
    return false;
}

void Runtime::PrepareDepthTransferPipeline() {
    if (depth_transfer_pipeline) {
        return;
    }
    const auto device = instance.GetDevice();
    const std::array bindings{
        vk::DescriptorSetLayoutBinding{0, vk::DescriptorType::eStorageBuffer, 1, vk::ShaderStageFlagBits::eCompute},
        vk::DescriptorSetLayoutBinding{1, vk::DescriptorType::eStorageBuffer, 1, vk::ShaderStageFlagBits::eCompute},
    };
    depth_transfer_set = Check(device.createDescriptorSetLayoutUnique({
        .flags = vk::DescriptorSetLayoutCreateFlagBits::ePushDescriptorKHR,
        .bindingCount = u32(bindings.size()), .pBindings = bindings.data(),
    }));
    const vk::PushConstantRange push{vk::ShaderStageFlagBits::eCompute, 0, sizeof(DepthRegion)};
    depth_transfer_layout = Check(device.createPipelineLayoutUnique({
        .setLayoutCount = 1, .pSetLayouts = &*depth_transfer_set,
        .pushConstantRangeCount = 1, .pPushConstantRanges = &push,
    }));
    const auto module = CompileSPV(DEPTH_PLANE_TRANSFER_COMP, device);
    depth_transfer_pipeline = Check(device.createComputePipelineUnique({}, vk::ComputePipelineCreateInfo{
        .stage = {.stage = vk::ShaderStageFlagBits::eCompute, .module = module, .pName = "main"},
        .layout = *depth_transfer_layout,
    }));
    device.destroyShaderModule(module);
}

bool Runtime::TransferPromotedDepth(VideoCore::Image& image, const VideoCore::Buffer& guest,
                                    const vk::BufferImageCopy& copy, bool upload) {
    const auto& extent = copy.imageExtent;
    const u32 pitch = copy.bufferRowLength ? copy.bufferRowLength : extent.width;
    const u32 height = copy.bufferImageHeight ? copy.bufferImageHeight : extent.height;
    const u64 slices = u64(extent.depth) * copy.imageSubresource.layerCount;
    if (!extent.width || !extent.height || !slices || extent.width > pitch || extent.height > height ||
        (copy.bufferOffset & 1) || copy.bufferOffset > guest.SizeBytes() ||
        copy.imageSubresource.aspectMask != vk::ImageAspectFlagBits::eDepth) {
        return false;
    }
    // Validate the entire guest footprint, including layer/row padding, before recording any work.
    if (copy.imageSubresource.mipLevel >= image.info.resources.levels) {
        return false;
    }
    const u64 remaining = (guest.SizeBytes() - copy.bufferOffset) / 2;
    const u64 mip_bytes = image.info.mips_layout[copy.imageSubresource.mipLevel].size;
    const u64 available = std::min(remaining, mip_bytes / 2);
    const u64 slice_pitch = u64(pitch) * height;
    const u64 last_slice = u64(extent.height - 1) * pitch + extent.width;
    if (available < last_slice || slices - 1 > (available - last_slice) / slice_pitch) {
        static std::atomic<u32> rejected{};
        if (rejected.fetch_add(1, std::memory_order_relaxed) < 8) {
            std::printf("Depth transfer: rejected %s guest buffer range at %#llx, mip %u\n",
                        upload ? "upload" : "download",
                        static_cast<unsigned long long>(image.info.guest_address), copy.imageSubresource.mipLevel);
        }
        return false;
    }

    const auto host_format = image.backing->image.image_ci.format;
    const bool floating = host_format == vk::Format::eD32SfloatS8Uint;
    if (GtxDepthDiagnosticsEnabled()) {
        static std::atomic<unsigned> reported{};
        if (reported.fetch_add(1, std::memory_order_relaxed) < 8) {
            std::printf("GTX test: promoted D16 depth %s via %s %ux%u\n",
                        upload ? "upload" : "readback", vk::to_string(host_format).c_str(),
                        extent.width, extent.height);
            std::fflush(stdout);
        }
        scheduler.NoteDiagnosticPass(upload ? "promoted depth upload" : "promoted depth readback");
    }
    PrepareDepthTransferPipeline();
    const auto align = std::max<vk::DeviceSize>(4, instance.StorageMinAlignment());
    // Bound both storage descriptors even for large images. Most surfaces fit in one strip.
    const u32 max_rows = std::max<u64>(1, (4u << 20) / std::max(u64(pitch) * 2, u64(extent.width) * 4));
    const auto layout = upload ? vk::ImageLayout::eTransferDstOptimal : vk::ImageLayout::eTransferSrcOptimal;
    const auto scratch = staging_pool.Request(u64(extent.width) * std::min(extent.height, max_rows) * 4,
                                               VideoCore::MemoryType::DeviceLocal, align);
    Transit(&image, layout, vk::PipelineStageFlagBits2::eCopy,
            upload ? vk::AccessFlagBits2::eTransferWrite : vk::AccessFlagBits2::eTransferRead);
    for (u32 layer = 0; layer < copy.imageSubresource.layerCount; ++layer) {
        for (u32 z = 0; z < extent.depth; ++z) {
            const u64 slice = u64(layer) * extent.depth + z;
            for (u32 row = 0; row < extent.height;) {
                const u32 rows = std::min(max_rows, extent.height - row);
                const u64 offset = copy.bufferOffset + (slice * slice_pitch + u64(row) * pitch) * 2;
                const u64 aligned = Common::AlignDown(offset, align);
                const u64 packed_bytes = (u64(rows - 1) * pitch + extent.width) * 2;
                const u64 wide_bytes = u64(rows) * extent.width * 4;
                const DepthRegion region{extent.width, rows, pitch, u32((offset - aligned) / 2),
                                         u32(upload), u32(floating)};
                const vk::DescriptorBufferInfo packed{guest.Handle(), aligned, offset - aligned + packed_bytes};
                const vk::DescriptorBufferInfo wide{scratch.buffer->Handle(), scratch.offset, wide_bytes};
                auto transfer = copy;
                transfer.bufferOffset = scratch.offset;
                transfer.bufferRowLength = transfer.bufferImageHeight = 0;
                transfer.imageSubresource.baseArrayLayer += layer;
                transfer.imageSubresource.layerCount = 1;
                transfer.imageOffset.y += row;
                transfer.imageOffset.z += z;
                transfer.imageExtent = vk::Extent3D{extent.width, rows, 1};

                // Orders incoming guest writes, the image transition and any previous use of this strip.
                FlushBarriers();
                scheduler.InvalidateGuestBindings();
                const auto convert = [pipe = *depth_transfer_pipeline, pl = *depth_transfer_layout,
                                      packed, wide, region](vk::CommandBuffer cb) {
                    const std::array writes{
                        vk::WriteDescriptorSet{.dstBinding = 0, .descriptorCount = 1,
                            .descriptorType = vk::DescriptorType::eStorageBuffer, .pBufferInfo = &packed},
                        vk::WriteDescriptorSet{.dstBinding = 1, .descriptorCount = 1,
                            .descriptorType = vk::DescriptorType::eStorageBuffer, .pBufferInfo = &wide},
                    };
                    cb.bindPipeline(vk::PipelineBindPoint::eCompute, pipe);
                    cb.pushDescriptorSetKHR(vk::PipelineBindPoint::eCompute, pl, 0, writes);
                    cb.pushConstants(pl, vk::ShaderStageFlagBits::eCompute, 0, sizeof(region), &region);
                    cb.dispatch((region.width + 7) / 8, (region.rows + 7) / 8, 1);
                };
                if (upload) {
                    scheduler.Record(convert);
                    AccessBuffer(&guest, offset, packed_bytes, vk::PipelineStageFlagBits2::eComputeShader,
                                 vk::AccessFlagBits2::eShaderRead);
                    AccessBuffer(scratch.buffer, scratch.offset, wide_bytes, vk::PipelineStageFlagBits2::eComputeShader,
                                 vk::AccessFlagBits2::eShaderWrite);
                    FlushBarriers();
                    scheduler.Record([handle = image.GetImage(), wide, transfer](vk::CommandBuffer cb) {
                        cb.copyBufferToImage(wide.buffer, handle, vk::ImageLayout::eTransferDstOptimal, transfer);
                    });
                    AccessBuffer(scratch.buffer, scratch.offset, wide_bytes, vk::PipelineStageFlagBits2::eCopy,
                                 vk::AccessFlagBits2::eTransferRead);
                } else {
                    scheduler.Record([handle = image.GetImage(), wide, transfer](vk::CommandBuffer cb) {
                        cb.copyImageToBuffer(handle, vk::ImageLayout::eTransferSrcOptimal, wide.buffer, transfer);
                    });
                    AccessBuffer(scratch.buffer, scratch.offset, wide_bytes, vk::PipelineStageFlagBits2::eCopy,
                                 vk::AccessFlagBits2::eTransferWrite);
                    FlushBarriers();
                    scheduler.Record(convert);
                    AccessBuffer(scratch.buffer, scratch.offset, wide_bytes, vk::PipelineStageFlagBits2::eComputeShader,
                                 vk::AccessFlagBits2::eShaderRead);
                    AccessBuffer(&guest, offset, packed_bytes, vk::PipelineStageFlagBits2::eComputeShader,
                                 vk::AccessFlagBits2::eShaderWrite);
                }
                row += rows;
            }
        }
    }
    if (!upload && !guest.mapped_data.empty()) {
        scheduler.Record([](vk::CommandBuffer cb) {
            const vk::MemoryBarrier2 host{
                .srcStageMask = vk::PipelineStageFlagBits2::eComputeShader,
                .srcAccessMask = vk::AccessFlagBits2::eShaderWrite,
                .dstStageMask = vk::PipelineStageFlagBits2::eHost,
                .dstAccessMask = vk::AccessFlagBits2::eHostRead,
            };
            cb.pipelineBarrier2(vk::DependencyInfo{.memoryBarrierCount = 1, .pMemoryBarriers = &host});
        });
    }
    return true;
}

// Equal-width guest color/depth aliases also need conversion if only one host format was widened.
void Runtime::CopyPromotedDepthOverlap(VideoCore::Image& src, VideoCore::Image& dst) {
    const u32 levels = std::min(src.info.resources.levels, dst.info.resources.levels);
    for (u32 mip = 0; mip < levels; ++mip) {
        const u32 w = std::max(1u, std::min(src.info.size.width, dst.info.size.width) >> mip);
        const u32 h = std::max(1u, std::min(src.info.size.height, dst.info.size.height) >> mip);
        const auto slices = [mip](const VideoCore::Image& image) {
            return image.info.props.is_volume ? std::max(1u, image.info.size.depth >> mip)
                                              : u32(image.info.resources.layers);
        };
        const u32 count = std::min(slices(src), slices(dst));
        const auto packed = staging_pool.Request(u64(w) * h * 2, VideoCore::MemoryType::DeviceLocal,
                                                 std::max<vk::DeviceSize>(4, instance.StorageMinAlignment()));
        for (u32 slice = 0; slice < count; ++slice) {
            const auto region = [&](const VideoCore::Image& image) -> vk::BufferImageCopy {
                return {
                    .bufferOffset = packed.offset,
                    .imageSubresource{
                        .aspectMask = image.aspect_mask & ~vk::ImageAspectFlagBits::eStencil,
                        .mipLevel = mip,
                        .baseArrayLayer = image.info.props.is_volume ? 0u : slice,
                        .layerCount = 1,
                    },
                    .imageOffset = {0, 0, image.info.props.is_volume ? s32(slice) : 0},
                    .imageExtent = {w, h, 1},
                };
            };
            const auto from = region(src);
            const auto to = region(dst);
            if (!DownloadImage(&src, packed.buffer, std::span{&from, 1}) ||
                !UploadImage(&dst, packed.buffer, std::span{&to, 1})) {
                dst.flags |= VideoCore::ImageFlagBits::CpuDirty;
                return;
            }
        }
    }
    dst.flags |= src.flags & VideoCore::ImageFlagBits::GpuModified;
}

} // namespace Vulkan
