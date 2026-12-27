// SPDX-License-Identifier: GPL-2.0-or-later
// The size of a texture description: the layout of real ones, and stale ones (more layers or bytes
// than can be real) that used to wrap at 32 bits.
#include <algorithm>
#include <cstdio>
#include <cstdlib>

#include "shader_recompiler/resource.h"
#include "video_core/amdgpu/resource.h"
#include "video_core/texture_cache/image_info.h"
#include "video_core/texture_cache/image_view.h"

using VideoCore::ImageInfo;

static unsigned checks, failed;
#define CHECK(...) do {                                                              \
    ++checks;                                                                        \
    if (!(__VA_ARGS__)) {                                                             \
        ++failed;                                                                    \
        std::printf("FAILED line %d: %s\n", __LINE__, #__VA_ARGS__);                 \
    }                                                                                \
} while (false)

static AmdGpu::Image Texture(u32 width, u32 height, u32 pitch, u32 mips, u32 depth, u32 last_array,
                             AmdGpu::ImageType type = AmdGpu::ImageType::Color2DArray,
                             AmdGpu::DataFormat format = AmdGpu::DataFormat::FormatBc1,
                             AmdGpu::TileMode tiling = AmdGpu::TileMode::Thin1DThin) {
    AmdGpu::Image image = AmdGpu::Image::Null(false);
    image.base_address = 0x809e231200ull >> 8;
    image.data_format = u64(format);
    image.num_format = u64(format == AmdGpu::DataFormat::FormatBc1   ? AmdGpu::NumberFormat::Srgb
                           : format == AmdGpu::DataFormat::FormatBc7 ? AmdGpu::NumberFormat::Unorm
                                                                     : AmdGpu::NumberFormat::Float);
    image.width = width - 1;
    image.height = height - 1;
    image.pitch = pitch - 1;
    image.last_level = mips - 1;
    image.depth = depth - 1;
    image.last_array = last_array;
    image.tiling_index = u64(tiling);
    image.type = u64(type);
    return image;
}

static ImageInfo Info(const AmdGpu::Image& image) {
    Shader::ImageResource desc{};
    desc.is_array = true;
    return ImageInfo{image, desc};
}

// Every mip lies inside the guest size, added up without wrapping.
static bool Consistent(const ImageInfo& info) {
    u64 total = 0;
    for (u32 mip = 0; mip < info.resources.levels; ++mip) {
        if (info.mips_layout[mip].offset != total) {
            return false;
        }
        const u64 rows = info.props.is_block ? info.mips_layout[mip].height / 4 : info.mips_layout[mip].height;
        const u64 row = info.props.is_block ? info.mips_layout[mip].pitch / 4 : info.mips_layout[mip].pitch;
        const u64 depth = std::max(info.size.depth >> mip, 1u);
        if (info.mips_layout[mip].size < row * rows * (info.num_bits / 8) * depth * info.resources.layers) {
            return false;
        }
        total += info.mips_layout[mip].size;
    }
    return total == info.guest_size;
}

// Whether the description was refused. The engine before this fix has no such mark, and the test
// has to compile there as well: it fails with it.
template <typename T>
static bool Refused(const T& info) {
    if constexpr (requires { info.Plausible(); }) {
        return info.oversized && !info.Plausible();
    }
    return false;
}

// Whether a binding of this texture is made.
template <typename T>
static bool Bound(const T& info) {
    if constexpr (requires { info.Plausible(); }) {
        return info.Plausible();
    }
    return true;
}

// What an upload of every layer reads, and the staging buffer it gets for it.
static void Show(const char* name, const ImageInfo& info) {
    const auto& mip = info.mips_layout[0];
    const u64 rows = info.props.is_block ? mip.height / 4 : mip.height;
    const u64 row = info.props.is_block ? mip.pitch / 4 : mip.pitch;
    const u64 needs = row * rows * (info.num_bits / 8) * info.resources.layers;
    std::printf("%s: %u layers, mip 0 needs %llu bytes, buffer for %u bytes: %s\n", name,
                info.resources.layers, static_cast<unsigned long long>(needs), info.guest_size,
                needs > info.guest_size ? "PAST THE END" : "fits");
}

int main() {
    AmdGpu::host_max_array_layers = 2048;
    AmdGpu::host_max_volume_depth = 16384;
    constexpr u64 MiB = 1 << 20;

    // The one of 2026-12-22: 1024x512 BC1, 10 mips, rows of 8,192, 4,686 layers reached.
    const auto stale = Info(Texture(1024, 512, 8192, 10, 8192, 4685));
    Show("8 GB card, 1024x512", stale);
    CHECK(stale.resources.layers <= 2048);
    CHECK(Consistent(stale));
    // The crowd table refuses these, and what is left takes little memory.
    CHECK(Refused(stale) && stale.guest_size <= 4 * MiB);
    // A second one, from another game: 4096x4096 BC7, rows of 7,872, 134 layers, 4.3 GB.
    const auto second = Info(Texture(4096, 4096, 7872, 1, 8192, 133, AmdGpu::ImageType::Color2DArray,
                                     AmdGpu::DataFormat::FormatBc7));
    Show("8 GB card, 4096x4096", second);
    CHECK(Refused(second) && second.guest_size <= 32 * MiB && Consistent(second));

    // Between 1 and 4 GiB nothing wrapped and the 256 MiB rule refused it. Cut down it must not pass.
    const auto between = Info(Texture(1024, 1024, 8192, 1, 8192, 511));
    CHECK(Refused(between) && between.guest_size <= 256 * MiB);
    CHECK(!Bound(stale) && !Bound(second) && !Bound(between));
    for (const u32 side : {9216u, 12288u, 16384u}) {    // one layer of 1.3 to 4 GiB
        CHECK(!Bound(Info(Texture(side, side, side, 1, 1, 0, AmdGpu::ImageType::Color2D,
                                  AmdGpu::DataFormat::Format32_32_32_32))));
    }
    CHECK(!Bound(Info(Texture(4096, 4096, 4096, 1, 256, 255))));    // 2 GiB of layers
    CHECK(!Bound(Info(Texture(4096, 4096, 4096, 1, 64, 63))));      // 512 MiB: real, but over the rule
    CHECK(Bound(Info(Texture(4096, 4096, 4096, 1, 16, 15))));       // 128 MiB

    // Every layer count a T# can ask for, at the row lengths seen.
    for (const u32 pitch : {256u, 1024u, 8192u, 16384u}) {
        for (u32 last = 0; last < 8192; last += 61) {
            const auto info = Info(Texture(1024, 512, pitch, 10, 8192, last));
            CHECK(info.resources.layers <= 2048 && info.guest_size <= 1024 * MiB && Consistent(info));
        }
    }
    // Volumes, cubes and single layers beyond anything real.
    using enum AmdGpu::ImageType;
    using AmdGpu::DataFormat;
    CHECK(Consistent(Info(Texture(8192, 8192, 8192, 1, 8192, 0, Color3D, DataFormat::Format32_32_32_32))));
    // One layer of 4 GiB, in every layout: its size alone used to wrap to 0.
    using AmdGpu::TileMode;
    for (const auto tiling : {TileMode::Thin1DThin, TileMode::Thin2DThin, TileMode::DisplayLinearAligned}) {
        for (const auto format : {DataFormat::Format32_32_32_32, DataFormat::Format32_32, DataFormat::Format32}) {
            for (const u32 side : {8192u, 9216u, 16384u}) {
                const auto info = Info(Texture(side, side, side, 1, 1, 0, Color2D, format, tiling));
                const u64 real = u64(side) * side * (info.num_bits / 8);
                CHECK(info.guest_size != 0 && Consistent(info));
                CHECK(real > 1024 * MiB ? Refused(info) && info.guest_size <= MiB
                                        : info.size.width == side && info.guest_size >= real);
            }
        }
    }
    // Real sizes stay exact in the other two layouts as well.
    const auto macro = Info(Texture(2048, 2048, 2048, 1, 1, 0, Color2D, DataFormat::Format32, TileMode::Thin2DThin));
    CHECK(!Refused(macro) && macro.guest_size == 16 * MiB);
    const auto linear = Info(Texture(2048, 1024, 2048, 1, 1, 0, Color2D, DataFormat::Format32, TileMode::DisplayLinearAligned));
    CHECK(!Refused(linear) && linear.guest_size == 8 * MiB);
    const auto cube = Info(Texture(1024, 1024, 1024, 5, 8192, 8191, Cube));
    CHECK(cube.resources.layers % 6 == 0 && cube.resources.layers <= 2048 && Consistent(cube));

    // Real textures keep every layer and mip, and their exact size.
    const auto crowd = Info(Texture(256, 128, 256, 4, 134, 133));
    CHECK(!Refused(crowd) && crowd.resources.layers == 134 && crowd.resources.levels == 4 && Consistent(crowd));
    const auto plain = Info(Texture(1024, 512, 1024, 1, 1, 0, Color2D));
    CHECK(Bound(plain) && Bound(crowd));
    CHECK(plain.guest_size == 1024 * 512 / 2 && plain.size.width == 1024 && plain.resources.layers == 1);
    const auto large = Info(Texture(4096, 4096, 4096, 1, 64, 63));
    CHECK(!Refused(large) && large.guest_size == 512 * MiB && large.resources.layers == 64);

    // 2026-12-27, a player's card with 8 GB: BC7 with the number format Uint (which it doesn't have)
    // in a macro tiled layout. The engine before this fix ends here with exit code 23.
    auto broken = Texture(1024, 1024, 1024, 1, 1, 0, Color2D, DataFormat::FormatBc7, TileMode::Thin2DThin);
    broken.num_format = u64(AmdGpu::NumberFormat::Uint);
    CHECK(broken.data_format == 41 && broken.num_format == 4);
    const auto refused = Info(broken);
    CHECK(Refused(refused) && !Bound(refused) && refused.guest_size != 0 && refused.guest_size <= MiB);
    CHECK(refused.guest_address == broken.Address() && Consistent(refused));
    // The same as an array the layer clamp looks at first.
    broken.type = u64(Color2DArray);
    broken.depth = 8191;
    broken.last_array = 133;
    CHECK(Refused(Info(broken)));
    // The same format in the layout games use stays a texture.
    broken.tiling_index = u64(TileMode::Thin1DThin);
    broken.depth = broken.last_array = 0;
    CHECK(Bound(Info(broken)));

    // No value of a T# stops the game: every tile mode with every format and number format, as a plain
    // texture, a volume and with 1 to 32,768 samples, read as colour and as depth.
    unsigned kept = 0, left_out = 0;
    for (u32 tiling = 0; tiling < 32; ++tiling) {
        for (u32 format = 0; format < 64; ++format) {
            for (u32 number = 0; number < 16; ++number) {
                for (const auto [type, last_level] : {std::pair{Color2D, 0u}, std::pair{Color3D, 3u}, std::pair{Color2DMsaa, 1u},
                                                      std::pair{Color2DMsaa, 3u}, std::pair{Color2DMsaa, 15u}}) {
                    auto any = Texture(256, 256, 256, 1, 8, 0, type);
                    any.data_format = format;
                    any.num_format = number;
                    any.tiling_index = tiling;
                    any.last_level = last_level;
                    for (const bool depth : {false, true}) {
                        Shader::ImageResource desc{};
                        desc.is_depth = depth;
                        const ImageInfo info{any, desc};
                        const VideoCore::ImageViewInfo view{any, desc};
                        (void)any.GetNumberConversion();
                        CHECK(info.guest_size != 0 && info.guest_address == any.Address());
                        CHECK(view.format != vk::Format::eUndefined);
                        ++(Bound(info) ? kept : left_out);
                    }
                }
            }
        }
    }
    std::printf("Every kind of T#: %u kept, %u left out, none stopped\n", kept, left_out);
    // What games use is never left out by this: each colour format in the three usual layouts.
    for (const auto tiling : {TileMode::Thin1DThin, TileMode::Thin2DThin, TileMode::DisplayLinearAligned}) {
        for (u32 format = 1; format <= 41; ++format) {
            if (format == 15 || (format >= 23 && format <= 31) || (format >= 35 && tiling == TileMode::Thin2DThin)) {
                continue;
            }
            CHECK(Bound(Info(Texture(256, 256, 256, 1, 1, 0, Color2D, DataFormat(format), tiling))));
        }
    }

    std::printf("Image limits: %u of %u checks passed\n", checks - failed, checks);
    return failed ? 1 : 0;
}
