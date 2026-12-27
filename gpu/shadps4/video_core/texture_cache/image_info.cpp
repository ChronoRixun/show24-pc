// SPDX-FileCopyrightText: Copyright 2024-2026 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include "common/assert.h"
#include "core/libraries/kernel/process.h"
#include "core/libraries/videoout/buffer.h"
#include "shader_recompiler/resource.h"
#include "video_core/renderer_vulkan/liverpool_to_vk.h"
#include "video_core/texture_cache/host_compatibility.h"
#include "video_core/texture_cache/image_info.h"
#include "video_core/texture_cache/tile.h"

namespace VideoCore {

using namespace Vulkan;
using Libraries::VideoOut::TilingMode;
using VideoOutFormat = Libraries::VideoOut::PixelFormat;

static vk::Format ConvertPixelFormat(const VideoOutFormat format) {
    switch (format) {
    case VideoOutFormat::A8B8G8R8Srgb:
    // Remaining formats are mapped to RGBA for internal consistency and changed to BGRA in the
    // frame image view.
    case VideoOutFormat::A8R8G8B8Srgb:
        return vk::Format::eR8G8B8A8Srgb;
    case VideoOutFormat::A2R10G10B10:
    case VideoOutFormat::A2R10G10B10Srgb:
    case VideoOutFormat::A2R10G10B10Bt2020Pq:
        return vk::Format::eA2B10G10R10UnormPack32;
    default:
        break;
    }
    UNREACHABLE_MSG("Unknown format={}", static_cast<u32>(format));
    return {};
}

ImageInfo::ImageInfo(const Libraries::VideoOut::BufferAttributeGroup& group,
                     VAddr cpu_address) noexcept {
    const auto& attrib = group.attrib;
    props.is_tiled = attrib.tiling_mode == TilingMode::Tile;
    tile_mode =
        props.is_tiled ? AmdGpu::TileMode::Display2DThin : AmdGpu::TileMode::DisplayLinearAligned;
    array_mode = AmdGpu::GetArrayMode(tile_mode);
    pixel_format = ConvertPixelFormat(attrib.pixel_format);
    type = AmdGpu::ImageType::Color2D;
    size.width = attrib.width;
    size.height = attrib.height;
    pitch = attrib.tiling_mode == TilingMode::Linear ? size.width : (size.width + 127) & (~127);
    num_bits = attrib.pixel_format != VideoOutFormat::A16R16G16B16Float ? 32 : 64;
    ASSERT(num_bits == 32);

    guest_address = cpu_address;
    UpdateSize();
}

ImageInfo::ImageInfo(const AmdGpu::ColorBuffer& buffer, AmdGpu::CbDbExtent hint) noexcept {
    props.is_tiled = buffer.IsTiled();
    tile_mode = buffer.GetTileMode();
    array_mode = AmdGpu::GetArrayMode(tile_mode);
    pixel_format = LiverpoolToVK::SurfaceFormat(buffer.GetDataFmt(), buffer.GetNumberFmt());
    num_samples = buffer.NumSamples();
    num_bits = NumBitsPerBlock(buffer.GetDataFmt());
    type = AmdGpu::ImageType::Color2D;
    size.width = hint.Valid() ? hint.width : buffer.Pitch();
    size.height = hint.Valid() ? hint.height : buffer.Height();
    size.depth = 1;
    pitch = buffer.Pitch();
    resources.layers = buffer.NumSlices();
    meta_info.cmask_addr = buffer.info.fast_clear ? buffer.CmaskAddress() : 0;
    meta_info.fmask_addr = buffer.info.compression ? buffer.FmaskAddress() : 0;

    guest_address = buffer.Address();
    if (props.is_tiled) {
        guest_size = buffer.GetColorSliceSize() * resources.layers;
        mips_layout[0] = MipInfo(guest_size, pitch, buffer.Height(), 0);
    } else {
        std::tie(std::ignore, std::ignore, guest_size) =
            ImageSizeLinearAligned(pitch, size.height, num_bits, num_samples);
        guest_size *= resources.layers;
        mips_layout[0] = MipInfo(guest_size, pitch, size.height, 0);
    }
    alt_tile = Libraries::Kernel::sceKernelIsNeoMode() && buffer.info.alt_tile_mode;
}

ImageInfo::ImageInfo(const AmdGpu::DepthBuffer& buffer, u32 num_slices, VAddr htile_address,
                     AmdGpu::CbDbExtent hint, bool write_buffer) noexcept {
    tile_mode = buffer.GetTileMode();
    array_mode = AmdGpu::GetArrayMode(tile_mode);
    pixel_format = LiverpoolToVK::DepthFormat(buffer.z_info.format, buffer.stencil_info.format);
    type = AmdGpu::ImageType::Color2D;
    props.is_tiled = buffer.IsTiled();
    props.is_depth = true;
    props.has_stencil = buffer.stencil_info.format != AmdGpu::DepthBuffer::StencilFormat::Invalid;
    num_samples = buffer.NumSamples();
    num_bits = buffer.NumBits();
    size.width = hint.Valid() ? hint.width : buffer.Pitch();
    size.height = hint.Valid() ? hint.height : buffer.Height();
    size.depth = 1;
    pitch = buffer.Pitch();
    resources.layers = num_slices;
    meta_info.htile_addr = buffer.z_info.tile_surface_enable ? htile_address : 0;

    stencil_addr = write_buffer ? buffer.StencilWriteAddress() : buffer.StencilAddress();
    stencil_size = pitch * size.height * sizeof(u8);

    guest_address = write_buffer ? buffer.DepthWriteAddress() : buffer.DepthAddress();
    if (props.is_tiled) {
        guest_size = buffer.GetDepthSliceSize() * resources.layers;
        mips_layout[0] = MipInfo(guest_size, pitch, buffer.Height(), 0);
    } else {
        std::tie(std::ignore, std::ignore, guest_size) =
            ImageSizeLinearAligned(pitch, size.height, num_bits, num_samples);
        guest_size *= resources.layers;
        mips_layout[0] = MipInfo(guest_size, pitch, size.height, 0);
    }
}

/// Why the size and layout of a T# cannot be worked out, or null. Everything after this counts on
/// these values and used to stop the game with an ASSERT when a stale T# broke one of them.
static const char* WhyImpossible(const AmdGpu::Image& image, bool is_depth) {
    using enum AmdGpu::TileMode;
    const auto tiling = image.GetTileMode();
    if (tiling > Thick3DXThick && tiling != DisplayLinearGeneral) {
        return "unknown tile mode";
    }
    if (tiling == DisplayLinearGeneral) {
        return "general linear layout, not supported";
    }
    const u32 format = static_cast<u32>(image.GetDataFmt());
    if (format == 0 || format == 15 || (format >= 23 && format <= 31) ||
        format > static_cast<u32>(AmdGpu::DataFormat::FormatBc7)) {
        return "not a texture format";
    }
    const u32 samples = image.NumSamples();
    if (samples > 8) {
        return "too many samples";
    }
    if (AmdGpu::IsMacroTiled(AmdGpu::GetArrayMode(tiling))) {
        // A player's Show 24 stopped here (2026-12-27): BC7 with the number format Uint.
        if (AmdGpu::IsBlockCoded(image.GetDataFmt())) {
            return "BC format in a macro tiled layout, not supported";
        }
        const bool alt = Libraries::Kernel::sceKernelIsNeoMode() && image.alt_tile_mode;
        const auto [width, height] =
            GetMacroTileExtents(tiling, NumBitsPerBlock(image.GetDataFmt()), samples, alt);
        if (width == 0 || height == 0) {
            return "no macro tile of this kind";
        }
    }
    if (is_depth) {
        const auto host = LiverpoolToVK::SurfaceFormat(image.GetDataFmt(), image.GetNumberFmt());
        if (host != vk::Format::eR32Sfloat && host != vk::Format::eR32Uint &&
            host != vk::Format::eR16Unorm) {
            return "not a depth format";
        }
    }
    return nullptr;
}

AmdGpu::Image PossibleTexture(const AmdGpu::Image& image, bool is_depth, const char** reason) {
    const char* const why = WhyImpossible(image, is_depth);
    if (reason) {
        *reason = why;
    }
    if (!why) {
        return image;
    }
    auto stand_in = AmdGpu::Image::Null(is_depth);
    stand_in.base_address = image.base_address;
    return stand_in;
}

ImageInfo::ImageInfo(const AmdGpu::Image& declared_image,
                     const Shader::ImageResource& desc) noexcept {
    const char* impossible = nullptr;
    const AmdGpu::Image image = PossibleTexture(declared_image, desc.is_depth, &impossible);
    tile_mode = image.GetTileMode();
    array_mode = AmdGpu::GetArrayMode(tile_mode);
    pixel_format = LiverpoolToVK::SurfaceFormat(image.GetDataFmt(), image.GetNumberFmt());
    if (desc.is_depth) {
        pixel_format = LiverpoolToVK::PromoteFormatToDepth(pixel_format);
        props.is_depth = true;
    }
    type = image.GetBaseType();
    props.is_tiled = image.IsTiled();
    props.is_volume = type == AmdGpu::ImageType::Color3D;
    props.is_pow2 = image.pow2pad;
    props.is_block = AmdGpu::IsBlockCoded(image.GetDataFmt());
    size.width = image.width + 1;
    size.height = image.height + 1;
    size.depth = props.is_volume ? image.depth + 1 : 1;
    pitch = image.Pitch();
    resources.levels = image.NumLevels();
    resources.layers = image.NumLayers();
    if (image.LayersAsDepth(desc.is_array)) {
        // show23-gfx (0bded361): more layers than a host image can have, one depth slice of a
        // 3D image per layer. The guest layout is unchanged (thin tile modes store slices one
        // after another). Being a volume, the image also skips the array clamp below.
        type = AmdGpu::ImageType::Color3D;
        props.is_volume = true;
        size.depth = resources.layers;
        resources.layers = 1;
        static std::atomic<int> logged{0};
        if (logged.fetch_add(1, std::memory_order_relaxed) < 8) {
            std::printf("Show 23 graphics: %ux%u array at 0x%llx with %u layers is kept as a 3D "
                        "image\n",
                        size.width, size.height, static_cast<unsigned long long>(image.Address()),
                        size.depth);
        }
    }
    num_samples = image.NumSamples();
    num_bits = NumBitsPerBlock(image.GetDataFmt());
    bank_swizzle = image.GetBankSwizzle();

    guest_address = image.Address();

    alt_tile = Libraries::Kernel::sceKernelIsNeoMode() && image.alt_tile_mode;
    // bbport: array T#s with an absurd layer count. MLB binds (in some match presentations) a
    // 1024x512 BC1 array whose depth field says 8192 layers: 2.7 GiB on the host, more than a
    // 4 GB card holds (ErrorOutOfDeviceMemory, the game stops), and its 32-bit guest size wraps.
    // The image keeps the slices its view reaches (last_array) when that is far fewer, and beyond
    // those at most 512 MiB of layers; a later T# that reaches further gets a larger image.
    // BB_ARRAY_CLAMP=0: off.
    static const bool clamp_arrays = [] {
        const char* env = std::getenv("BB_ARRAY_CLAMP");
        return !(env && env[0] == '0');
    }();
    if (clamp_arrays && !props.is_volume && !image.IsCube() && resources.layers > 64) {
        const u32 declared = resources.layers;
        resources.layers = 1;
        UpdateSize();
        const u64 layer_bytes = std::max<u64>(guest_size, 1);
        u32 layers = static_cast<u32>(std::min<u64>(declared, std::max<u64>(1, (512ull << 20) / layer_bytes)));
        const u32 reached = std::max<u32>(image.last_array + 1, 1);
        if (reached * 4 < declared) {
            layers = std::min(layers, reached);
        }
        // Never fewer than the view reaches.
        layers = std::max(layers, std::min(reached, declared));
        resources.layers = layers;
        if (layers != declared) {
            static std::atomic<int> logged{0};
            if (logged.fetch_add(1, std::memory_order_relaxed) < 8) {
                std::printf("Texture cache: %ux%u array at 0x%llx declares %u layers (view up to %u, "
                            "%llu KiB each): sized for %u\n",
                            size.width, size.height, static_cast<unsigned long long>(image.Address()),
                            declared, reached, static_cast<unsigned long long>(layer_bytes >> 10), layers);
            }
        }
    }
    UpdateSizeWithinLimits(image.IsCube());
    if (impossible) {
        oversized = true; // the binding stays empty
        static std::atomic<int> logged{0};
        if (logged.fetch_add(1, std::memory_order_relaxed) < 32) {
            std::printf("Texture cache: texture at 0x%llx can't be real (%s): data format %u, number "
                        "format %u, tile mode %u, type %u, %ux%u, last level %u\n",
                        static_cast<unsigned long long>(guest_address), impossible,
                        u32(declared_image.data_format), u32(declared_image.num_format),
                        u32(declared_image.tiling_index), u32(declared_image.type),
                        u32(declared_image.width + 1), u32(declared_image.height + 1),
                        u32(declared_image.last_level));
        }
    }
}

bool ImageInfo::IsCompatible(const ImageInfo& info) const {
    return (IsVulkanFormatCompatible(pixel_format, info.pixel_format) ||
            IsVulkanFormatCompatible(info.pixel_format, pixel_format)) &&
           num_samples == info.num_samples && num_bits == info.num_bits;
}

void ImageInfo::UpdateSizeWithinLimits(bool is_cube) {
    // A stale T# (unused entries of MLB The Show 24's crowd texture table) can describe terabytes.
    // Its size wrapped at 32 bits, so 9 GiB of layers passed for 232 MiB, the image had more layers
    // than any card allows, and the upload read far past its staging buffer (device lost).
    const u32 declared = resources.layers;
    u64 bytes = UpdateSize();
    if (bytes != 0 && bytes <= MaxBytes && declared <= AmdGpu::host_max_array_layers) {
        return;
    }
    // Too many bytes: nothing of it can be trusted, one layer stays. Only too many layers (small
    // ones): as many as the card takes.
    oversized = bytes == 0 || bytes > MaxBytes;
    u32 layers = oversized ? 1u : std::min(declared, AmdGpu::host_max_array_layers);
    if (is_cube) {
        layers = std::max(layers / 6 * 6, 6u);
    }
    resources.layers = layers;
    const u64 limited = UpdateSize();
    if (limited == 0 || limited > MaxBytes) {
        // One layer alone is absurd: a small stand-in, there is nothing real to show.
        size = {8, 8, 1};
        pitch = 8;
        resources.levels = 1;
        UpdateSize();
    }
    static std::atomic<int> logged{0};
    if (logged.fetch_add(1, std::memory_order_relaxed) < 32) {
        std::printf("Texture cache: texture at 0x%llx declares %llu MiB in %u layers, more than can "
                    "be real: kept %ux%u with %u layers, %u MiB\n",
                    static_cast<unsigned long long>(guest_address),
                    static_cast<unsigned long long>(bytes >> 20), declared, size.width, size.height,
                    resources.layers, guest_size >> 20);
    }
}

u64 ImageInfo::UpdateSize() {
    u64 total = 0;
    for (s32 mip = 0; mip < resources.levels; ++mip) {
        u32 mip_w = pitch >> mip;
        u32 mip_h = size.height >> mip;
        if (props.is_block) {
            mip_w = (mip_w + 3) / 4;
            mip_h = (mip_h + 3) / 4;
        }
        mip_w = std::max(mip_w, 1u);
        mip_h = std::max(mip_h, 1u);
        u32 mip_d = std::max(size.depth >> mip, 1u);

        if (props.is_pow2) {
            mip_w = std::bit_ceil(mip_w);
            mip_h = std::bit_ceil(mip_h);
            mip_d = std::bit_ceil(mip_d);
        }

        auto& mip_info = mips_layout[mip];
        size_t slice_bytes = 0;
        if (array_mode == AmdGpu::ArrayMode::ArrayLinearAligned) {
            std::tie(mip_info.pitch, mip_info.height, slice_bytes) =
                ImageSizeLinearAligned(mip_w, mip_h, num_bits, num_samples);
        } else if (array_mode == AmdGpu::ArrayMode::ArrayLinearGeneral) {
            UNREACHABLE_MSG("Unhandled array mode: ArrayLinearGeneral");
        } else {
            // Every tiled array mode (1D/2D/3D, thin/thick/xthick, PRT or not) groups
            // GetMicroTileThickness() consecutive depth slices per tile; round mip_d up
            // to a full group so it's counted correctly in mip_info.size below.
            const u32 thickness = AmdGpu::GetMicroTileThickness(array_mode);
            mip_d += (-mip_d) & (thickness - 1);
            if (AmdGpu::IsMacroTiled(array_mode)) {
                ASSERT(!props.is_block);
                std::tie(mip_info.pitch, mip_info.height, slice_bytes) = ImageSizeMacroTiled(
                    mip_w, mip_h, thickness, num_bits, num_samples, tile_mode, mip, alt_tile);
            } else {
                std::tie(mip_info.pitch, mip_info.height, slice_bytes) =
                    ImageSizeMicroTiled(mip_w, mip_h, thickness, num_bits, num_samples);
            }
        }
        if (props.is_block) {
            mip_info.pitch = std::max(mip_info.pitch * 4, 32u);
            mip_info.height = std::max(mip_info.height * 4, 32u);
        }
        const u64 mip_bytes = u64(slice_bytes) * mip_d * resources.layers;
        mip_info.size = static_cast<u32>(mip_bytes);
        mip_info.offset = static_cast<u32>(total);
        total += mip_bytes;
    }
    guest_size = static_cast<u32>(total);
    return total;
}

s32 ImageInfo::MipOf(const ImageInfo& info) const {
    if (!IsCompatible(info)) {
        return -1;
    }

    if (info.array_mode != array_mode) {
        return -1;
    }

    // Currently we expect only one level to be copied.
    if (resources.levels != 1) {
        return -1;
    }

    const auto info_dim = info.props.is_block ? 2 : 0;
    const auto this_dim = props.is_block ? 2 : 0;

    // Find mip
    auto mip = -1;
    for (auto m = 0; m < info.resources.levels; ++m) {
        const auto& [mip_size, mip_pitch, mip_height, mip_ofs] = info.mips_layout[m];
        const VAddr mip_base = info.guest_address + mip_ofs;
        const VAddr mip_end = mip_base + mip_size;
        const u32 slice_size = mip_size / info.resources.layers;
        if (guest_address >= mip_base && guest_address < mip_end &&
            (guest_address - mip_base) % slice_size == 0 &&
            (pitch >> this_dim) == (mip_pitch >> info_dim)) {
            mip = m;
            break;
        }
    }

    if (mip < 0) {
        return -1;
    }

    // 2D block dimensions of both images should be the same.
    const auto mip_w = std::max(info.size.width >> (mip + info_dim), 1u);
    const auto mip_h = std::max(info.size.height >> (mip + info_dim), 1u);
    const auto this_w = std::max(size.width >> this_dim, 1u);
    const auto this_h = std::max(size.height >> this_dim, 1u);
    if ((this_w != mip_w) || (this_h != mip_h)) {
        return -1;
    }

    const auto mip_d = std::max(info.size.depth >> mip, 1u);
    if (info.type == AmdGpu::ImageType::Color3D && type == AmdGpu::ImageType::Color2D) {
        // In case of 2D array to 3D copy, make sure we have proper number of layers.
        if (resources.layers != mip_d) {
            return -1;
        }
    } else {
        if (type != info.type) {
            return -1;
        }
    }

    return mip;
}

s32 ImageInfo::SliceOf(const ImageInfo& info, s32 mip) const {
    if (!IsCompatible(info)) {
        return -1;
    }

    // Array slices should be of the same type.
    if (type != info.type) {
        return -1;
    }

    // 2D block dimensions of both images should be the same.
    const auto info_dim = info.props.is_block ? 2 : 0;
    const auto mip_w = std::max(info.size.width >> (mip + info_dim), 1u);
    const auto mip_h = std::max(info.size.height >> (mip + info_dim), 1u);
    const auto mip_p = std::max(info.mips_layout[mip].pitch >> info_dim, 1u);

    const auto this_dim = props.is_block ? 2 : 0;
    const auto this_w = std::max(size.width >> this_dim, 1u);
    const auto this_h = std::max(size.height >> this_dim, 1u);
    const auto this_p = std::max(pitch >> this_dim, 1u);
    if ((this_w != mip_w) || (this_h != mip_h) || (this_p != mip_p)) {
        return -1;
    }

    // Check for size alignment.
    const u32 slice_size = info.mips_layout[mip].size / info.resources.layers;
    if (guest_size % slice_size != 0) {
        return -1;
    }

    // Ensure that address is aligned too.
    const auto addr_diff = guest_address - (info.guest_address + info.mips_layout[mip].offset);
    if ((addr_diff % guest_size) != 0) {
        return -1;
    }

    return addr_diff / guest_size;
}

} // namespace VideoCore
