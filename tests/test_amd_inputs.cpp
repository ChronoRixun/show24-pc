// SPDX-License-Identifier: GPL-2.0-or-later
#include <array>
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <spirv/unified1/GLSL.std.450.h>
#include <spirv/unified1/spirv.hpp11>
#include "bbport_settings.h"
#include "shader_recompiler/backend/spirv/emit_spirv.h"
#include "shader_recompiler/recompiler.h"

using namespace Shader;

static Profile AmdProfile() {
    Profile p{};
    p.supported_spirv = 0x00010600;
    p.support_int64 = true;
    p.supports_amd_shader_explicit_vertex_parameter = true;
    return p;
}

struct Fragment {
    std::array<u32, 16> ud{};
    Info info{};
    RuntimeInfo runtime{};
    Pools pools;

    Fragment() {
        info.hw_stage = HwStage::Fragment;
        info.sw_stage = SwStage::Fragment;
        info.user_data = ud;
        runtime.Initialize(info.hw_stage, info.sw_stage);
        runtime.props.num_allocated_vgprs = 32;
        auto& fs = runtime.hw.fs;
        fs.addr_flags.persp_center_ena = 1;
        fs.en_flags = fs.addr_flags;
        fs.num_inputs = 2;
        fs.inputs[1].param_index = 1;
        fs.color_buffers[0].export_format = AmdGpu::ShaderExportFormat::ABGR_32;
        fs.color_buffers[0].num_format = AmdGpu::NumberFormat::Float;
    }
};

// Evaluate the actual expression reaching the export. A P0 read alone gives 2.
static float Evaluate(IR::Value v) {
    auto* inst = v.Inst();
    auto arg = [&](u32 n) { return Evaluate(inst->Arg(n)); };
    switch (inst->GetOpcode()) {
    case IR::Opcode::GetAttribute:
        if (inst->Arg(0).Attribute() == IR::Attribute::BaryCoordSmooth) {
            return inst->Arg(1).U32() == 0 ? 0.25f : 0.5f;
        }
        assert(inst->Arg(0).Attribute() == IR::Attribute::Param0);
        return std::array{2.f, 10.f, 22.f}.at(inst->Arg(2).U32());
    case IR::Opcode::FPSub32:
        return arg(0) - arg(1);
    case IR::Opcode::FPFma32:
        return arg(0) * arg(1) + arg(2);
    default:
        std::abort();
    }
}

static void Mixed(bool mov_first) {
    constexpr u32 mov = 0xc8020002u | (6u << 18); // attr0.x corner zero
    const std::array code{
        0xbeeb03ffu, 0u, mov_first ? mov : 0xbf800000u,
        0xc8000000u | (4u << 18), 0xc8010001u | (4u << 18),
        0xc8000400u | (5u << 18), 0xc8010401u | (5u << 18),
        mov_first ? 0xbf800000u : mov, 0xf8000807u, 0x00060504u, 0xbf810000u,
    };
    Fragment f;
    auto profile = AmdProfile();
    profile.manual_interpolation_for_mixed_inputs =
        BbSettings::ResolveAmdPaths(0x1002, "inputs-mixed", false).inputs_mixed;
    const auto program = TranslateProgram(code, f.pools, f.info, f.runtime, profile);
    assert(f.info.fs_interpolation[0].primary == Qualifier::PerVertex);
    assert(f.info.fs_interpolation[1].primary == Qualifier::Smooth);
    std::array<float, 3> values{};
    for (auto* block : program.blocks) {
        for (auto& inst : block->Instructions()) {
            if (inst.GetOpcode() == IR::Opcode::SetAttribute &&
                inst.Arg(0).Attribute() == IR::Attribute::RenderTarget0 && inst.Arg(2).U32() != 1) {
                values.at(inst.Arg(2).U32()) = Evaluate(inst.Arg(1));
            }
        }
    }
    assert(values[0] == 14.f && values[2] == 2.f);
    assert(f.info.used_mixed_inputs);
}

enum class Case { Ordinary, Centroid, NoColor, Escaped, RawCenter, RawDelta };

static std::vector<u32> Compile(Case kind, Profile startup) {
    Fragment f;
    auto& fs = f.runtime.hw.fs;
    fs.addr_flags.persp_centroid_ena = 1;
    fs.en_flags = fs.addr_flags;
    if (kind == Case::NoColor) {
        // The stadium shader also runs without any color exports. DCE removes both UVs.
        fs.color_buffers[0].export_format = AmdGpu::ShaderExportFormat::Zero;
    }
    // Center x, plus the two hand-interpolated UVs from test_pascal_interpolation.
    std::vector<u32> code{0xbeeb03ffu, 0u, 0xc8400000u, 0xc8410001u};
    if (kind == Case::Ordinary) {
        code.insert(code.end(), {0xf8000801u, 16u});
    } else {
        const u32 extra = kind == Case::Escaped ? 2 : kind == Case::RawCenter ? 0 :
                          kind == Case::RawDelta ? 11 : 16;
        code.insert(code.end(), {0xc8120202u, 0xc82e0200u, 0xc83e0302u, 0xc8320300u,
                                 0xd282000eu, 0x04121702u, 0xc82e0201u, 0xc8260301u,
                                 0x3e1e050cu, 0x3e1c070bu, 0x3e1e0709u,
                                 0xf8000807u, (extra << 16) | 0x0f0eu});
    }
    code.push_back(0xbf810000u);
    auto profile = startup;
    const auto program = TranslateProgram(code, f.pools, f.info, f.runtime, profile);
    const bool candidate = kind == Case::Centroid || kind == Case::NoColor;
    const bool selected = candidate && startup.simple_inputs_for_centroid;
    const bool unsupported = !candidate && kind != Case::Ordinary;
    assert(program.centroid_fallback == (unsupported && startup.simple_inputs_for_centroid));
    assert(profile.supports_amd_shader_explicit_vertex_parameter ==
           (startup.supports_amd_shader_explicit_vertex_parameter && !selected));
    assert(profile.supports_fragment_shader_barycentric ==
           (startup.supports_fragment_shader_barycentric && !selected));
    assert(profile.needs_manual_interpolation == (startup.needs_manual_interpolation && !selected));
    assert(profile.needs_integer_interpolation_fix ==
           (startup.needs_integer_interpolation_fix || (startup.needs_manual_interpolation && selected)));
    Backend::Bindings bindings{};
    auto spv = Backend::SPIRV::EmitSPIRV(profile, f.runtime, program, bindings);
    if (selected) {
        assert(!f.info.used_mixed_inputs);
        u32 calls = 0;
        for (size_t i = 5; i < spv.size(); i += spv[i] >> 16) {
            const auto op = spv::Op(spv[i] & 0xffff);
            if (op == spv::Op::OpExtension) {
                const std::string_view ext{reinterpret_cast<const char*>(&spv[i + 1])};
                assert(ext != "SPV_AMD_shader_explicit_vertex_parameter");
                assert(ext != "SPV_KHR_fragment_shader_barycentric");
            }
            if (op == spv::Op::OpDecorate) {
                const auto decoration = spv::Decoration(spv[i + 2]);
                assert(decoration != spv::Decoration::ExplicitInterpAMD);
                assert(decoration != spv::Decoration::BuiltIn ||
                       spv::BuiltIn(spv[i + 3]) != spv::BuiltIn::BaryCoordSmoothCentroidAMD);
            }
            if (op == spv::Op::OpExtInst && spv[i + 4] == GLSLstd450InterpolateAtCentroid) {
                ++calls;
            }
        }
        assert(calls == (kind == Case::NoColor ? 0u : 2u));
    }
    return spv;
}

static void Centroid() {
    std::array<Profile, 4> policies;
    for (unsigned i = 0; i < policies.size(); ++i) {
        auto& p = policies[i];
        p = AmdProfile();
        p.manual_interpolation_for_mixed_inputs = (i & 1) != 0;
        p.simple_inputs_for_centroid = (i & 2) != 0;
        Profile restored{};
        std::memcpy(&restored, &p, sizeof(p));
        for (unsigned j = 0; j <= i; ++j) assert((restored == policies[j]) == (i == j));
    }
    for (unsigned i : {0u, 1u}) {
        const auto& original = policies[i];
        const auto& enabled = policies[i + 2];
        assert(Compile(Case::Centroid, enabled) != Compile(Case::Centroid, original));
        assert(Compile(Case::Ordinary, enabled) == Compile(Case::Ordinary, original));
        for (Case kind : {Case::Escaped, Case::RawCenter, Case::RawDelta}) {
            assert(Compile(kind, enabled) == Compile(kind, original));
        }
    }
    // An RTX card works everything out by hand. The same switch lets us try the per-program choice there.
    auto rtx = AmdProfile();
    rtx.supports_amd_shader_explicit_vertex_parameter = false;
    rtx.supports_fragment_shader_barycentric = rtx.needs_manual_interpolation = true;
    auto rtx_centroid = rtx;
    rtx_centroid.simple_inputs_for_centroid = true;
    assert(Compile(Case::Centroid, rtx_centroid) != Compile(Case::Centroid, rtx));
    for (const auto& enabled : {policies[2], policies[3], rtx_centroid}) {
        auto simple = AmdProfile();
        simple.supports_amd_shader_explicit_vertex_parameter = false;
        simple.needs_integer_interpolation_fix = enabled.needs_manual_interpolation;
        for (Case kind : {Case::NoColor, Case::Centroid}) {
            assert(Compile(kind, enabled) == Compile(kind, simple));
        }
    }
    for (Case kind : {Case::Ordinary, Case::Escaped, Case::RawCenter, Case::RawDelta}) {
        assert(Compile(kind, rtx_centroid) == Compile(kind, rtx));
    }
}

int main() {
    Mixed(false);
    Mixed(true);
    Centroid();
    std::puts("AMD input tests passed");
}
