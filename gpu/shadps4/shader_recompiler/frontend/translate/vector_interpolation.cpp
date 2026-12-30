// SPDX-FileCopyrightText: Copyright 2024 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#include <cstdio>
#include "shader_recompiler/frontend/translate/translate.h"
#include "shader_recompiler/ir/passes/ir_passes.h"
#include "shader_recompiler/profile.h"

namespace Shader::Gcn {

using Interpolation = Info::Interpolation;

static Interpolation GetInterpolation(IR::Attribute attribute) {
    switch (attribute) {
    case IR::Attribute::BaryCoordNoPersp:
        return {Qualifier::NoPerspective, Qualifier::None};
    case IR::Attribute::BaryCoordNoPerspCentroid:
        return {Qualifier::NoPerspective, Qualifier::Centroid};
    case IR::Attribute::BaryCoordNoPerspSample:
        return {Qualifier::NoPerspective, Qualifier::Sample};
    case IR::Attribute::BaryCoordSmooth:
        return {Qualifier::Smooth, Qualifier::None};
    case IR::Attribute::BaryCoordSmoothCentroid:
        return {Qualifier::Smooth, Qualifier::Centroid};
    case IR::Attribute::BaryCoordSmoothSample:
        return {Qualifier::Smooth, Qualifier::Sample};
    case IR::Attribute::BaryCoordPullModel:
        return {Qualifier::Smooth, Qualifier::None};
    default:
        UNREACHABLE_MSG("Unhandled barycentric attribute {}", NameOf(attribute));
    }
}

static constexpr std::array DefaultValTable = {
    std::array{0.0f, 0.0f, 0.0f, 0.0f},
    std::array{0.0f, 0.0f, 0.0f, 1.0f},
    std::array{1.0f, 1.0f, 1.0f, 0.0f},
    std::array{1.0f, 1.0f, 1.0f, 1.0f},
};

void Translator::EmitVectorInterpolation(const GcnInst& inst) {
    switch (inst.opcode) {
        // VINTRP
    case Opcode::V_INTERP_P1_F32:
        return V_INTERP_P1_F32(inst);
    case Opcode::V_INTERP_P2_F32:
        return V_INTERP_P2_F32(inst);
    case Opcode::V_INTERP_MOV_F32:
        return V_INTERP_MOV_F32(inst);
    default:
        LogMissingOpcode(inst);
    }
}

// VINTRP

static bool UseManualInterpolation(const Profile& profile, const Interpolation& input) {
    return profile.needs_manual_interpolation ||
           (profile.manual_interpolation_for_mixed_inputs && input.primary == Qualifier::PerVertex);
}

void Translator::V_INTERP_P1_F32(const GcnInst& inst) {
    const u32 attr_index = inst.control.vintrp.attr;
    if (!UseManualInterpolation(profile, info.fs_interpolation[attr_index])) {
        return;
    }
    const auto& attr = runtime_info.hw.fs.inputs[attr_index];
    if (attr.IsDefault()) {
        return;
    }
    // VDST = P10 * VSRC + P0
    const IR::Attribute attrib = IR::Attribute::Param0 + attr_index;
    const IR::F32 p0 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 0);
    const IR::F32 p1 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 1);
    const IR::F32 i = GetSrc<IR::F32>(inst.src[0]);
    const IR::F32 result = ir.FPFma(ir.FPSub(p1, p0), i, p0);
    SetDst(inst.dst[0], result);
}

void Translator::V_INTERP_P2_F32(const GcnInst& inst) {
    const u32 attr_index = inst.control.vintrp.attr;
    const IR::Attribute attrib = IR::Attribute::Param0 + attr_index;
    const auto& attr = runtime_info.hw.fs.inputs[attr_index];
    auto& interp = info.fs_interpolation[attr_index];
    if (attr.IsDefault()) {
        SetDst(inst.dst[0],
               ir.Imm32(DefaultValTable[attr.default_value][inst.control.vintrp.chan]));
        return;
    }
    ASSERT(!attr.is_flat);
    if (!UseManualInterpolation(profile, interp)) {
        interp = GetInterpolation(vgpr_to_interp[inst.src[0].code]);
        SetDst(inst.dst[0], ir.GetAttribute(attrib, inst.control.vintrp.chan));
        return;
    }
    // VDST = P20 * VSRC + VDST
    info.used_mixed_inputs |= profile.manual_interpolation_for_mixed_inputs;
    const IR::F32 p0 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 0);
    const IR::F32 p2 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 2);
    const IR::F32 j = GetSrc<IR::F32>(inst.src[0]);
    const IR::F32 result = ir.FPFma(ir.FPSub(p2, p0), j, GetSrc<IR::F32>(inst.dst[0]));
    interp.primary = Qualifier::PerVertex;
    SetDst(inst.dst[0], result);
}

void Translator::V_INTERP_MOV_F32(const GcnInst& inst) {
    const u32 attr_index = inst.control.vintrp.attr;
    const IR::Attribute attrib = IR::Attribute::Param0 + attr_index;
    const auto& attr = runtime_info.hw.fs.inputs[attr_index];
    auto& interp = info.fs_interpolation[attr_index];
    const u32 src_select = inst.src[0].code;
    ASSERT_MSG(src_select < 3, "Invalid V_INTERP_MOV_F32 selector {}", src_select);
    if (!attr.is_flat && !profile.supports_amd_shader_explicit_vertex_parameter &&
        !profile.supports_fragment_shader_barycentric) {
        // Preserve the vertex expression until SSA exposes its users. The lowering below
        // recognizes manual centroid interpolation; arbitrary vertex reads remain unsupported.
        const auto vertex = [&](u32 index) {
            return ir.GetAttribute(attrib, inst.control.vintrp.chan,
                                   IR::AttributeIndexDeferredVertex + index);
        };
        IR::F32 result = vertex((src_select + 1) % 3);
        if (src_select != 2) {
            result = ir.FPSub(result, vertex(0));
        } else {
            // Preserve the legacy P0 qualifier ordering if this is not a matched expression.
            interp.primary = Qualifier::Flat;
        }
        SetDst(inst.dst[0], result);
        return;
    }
    ASSERT(attr.is_flat || src_select == 2 ||
           profile.supports_amd_shader_explicit_vertex_parameter ||
           profile.supports_fragment_shader_barycentric);
    if (profile.supports_amd_shader_explicit_vertex_parameter ||
        profile.supports_fragment_shader_barycentric) {
        // VSRC 0=P10, 1=P20, 2=P0
        interp.primary = Qualifier::PerVertex;
        IR::F32 result = ir.GetAttribute(attrib, inst.control.vintrp.chan, (src_select + 1) % 3);
        if (src_select != 2 && !attr.IsPassthrough()) {
            const IR::F32 p0 = ir.GetAttribute(attrib, inst.control.vintrp.chan, 0);
            result = ir.FPSub(result, p0);
        }
        SetDst(inst.dst[0], result);
    } else {
        interp.primary = Qualifier::Flat;
        SetDst(inst.dst[0], ir.GetAttribute(attrib, inst.control.vintrp.chan));
    }
}

} // namespace Shader::Gcn

namespace Shader::Optimization {
namespace {
IR::Inst* Instruction(IR::Value value, IR::Opcode opcode) {
    auto* inst = value.TryInst();
    return inst && inst->GetOpcode() == opcode ? inst : nullptr;
}

bool MultiplyAdd(IR::Inst* inst, IR::Value& a, IR::Value& b, IR::Value& c) {
    if (!inst) {
        return false;
    }
    if (inst->GetOpcode() == IR::Opcode::FPFma32) {
        a = inst->Arg(0); b = inst->Arg(1); c = inst->Arg(2);
        return true;
    }
    if (inst->GetOpcode() == IR::Opcode::FPAdd32) {
        for (u32 i = 0; i < 2; ++i) {
            if (auto* mul = Instruction(inst->Arg(i), IR::Opcode::FPMul32)) {
                a = mul->Arg(0); b = mul->Arg(1); c = inst->Arg(1 - i);
                return true;
            }
        }
    }
    return false;
}

IR::Inst* Vertex(IR::Value value, u32 index) {
    auto* inst = Instruction(value, IR::Opcode::GetAttribute);
    return inst && IR::IsParam(inst->Arg(0).Attribute()) &&
                   inst->Arg(2).U32() == IR::AttributeIndexDeferredVertex + index
               ? inst : nullptr;
}

bool SameComponent(IR::Inst* a, IR::Inst* b) {
    return a && b && a->Arg(0) == b->Arg(0) && a->Arg(1) == b->Arg(1);
}

bool CentroidTerm(IR::Value a, IR::Value b, IR::Inst* p0, u32 vertex) {
    // (Pn - P0) * centroid.{i,j}; multiplication may commute.
    for (u32 i = 0; i < 2; ++i) {
        auto* delta = Instruction(i ? b : a, IR::Opcode::FPSub32);
        auto* bary = Instruction(i ? a : b, IR::Opcode::GetAttribute);
        if (delta && bary &&
            bary->Arg(0).Attribute() == IR::Attribute::BaryCoordSmoothCentroid &&
            bary->Arg(1).U32() == vertex - 1 &&
            SameComponent(Vertex(delta->Arg(0), vertex), p0) &&
            SameComponent(Vertex(delta->Arg(1), 0), p0)) {
            return true;
        }
    }
    return false;
}

IR::Inst* ManualCentroid(IR::Inst& inst) {
    IR::Value a, b, partial, i, j, base;
    if (!MultiplyAdd(&inst, a, b, partial) ||
        !MultiplyAdd(partial.TryInst(), i, j, base)) {
        return nullptr;
    }
    auto* p0 = Vertex(base, 0);
    if (p0 && ((CentroidTerm(a, b, p0, 2) && CentroidTerm(i, j, p0, 1)) ||
               (CentroidTerm(a, b, p0, 1) && CentroidTerm(i, j, p0, 2)))) {
        return p0;
    }
    return nullptr;
}
} // namespace

bool LowerManualInterpolation(IR::Program& program, const RuntimeInfo& runtime_info,
                              bool try_centroid) {
    std::array<bool, IR::NumParams> lowered{};
    u32 count = 0;
    for (auto* block : program.blocks) {
        for (auto& inst : block->Instructions()) {
            auto* p0 = ManualCentroid(inst);
            if (!p0) {
                continue;
            }
            const auto attr = p0->Arg(0).Attribute();
            const auto param = u32(attr) - u32(IR::Attribute::Param0);
            auto& interpolation = program.info.fs_interpolation[param];
            // Other components may use center interpolation of this same smooth varying.
            if (!runtime_info.hw.fs.addr_flags.persp_centroid_ena ||
                runtime_info.hw.fs.inputs[param].IsDefault() ||
                (interpolation.primary != Qualifier::None &&
                 interpolation.primary != Qualifier::Flat &&
                 interpolation.primary != Qualifier::Smooth)) {
                continue;
            }
            interpolation.primary = Qualifier::Smooth;
            IR::IREmitter ir{*block, IR::Block::InstructionList::s_iterator_to(inst)};
            inst.ReplaceUsesWith(ir.GetAttribute(attr, p0->Arg(1).U32(),
                                                IR::AttributeIndexCentroid));
            lowered[param] = true;
            ++count;
        }
    }
    if (count) {
        DeadCodeEliminationPass(program);
    }
    if (count && !try_centroid) {
        std::printf("Shader: Pascal centroid interpolation, %u components in %016llx\n", count,
                    static_cast<unsigned long long>(program.info.pgm_hash));
    }
    // Do not silently flatten unrelated per-vertex operations. Retain the old standalone-P0
    // fallback, and reject any raw delta or mixed flat/centroid use left after the rewrite.
    for (auto* block : program.blocks) {
        for (auto& inst : block->Instructions()) {
            if (inst.GetOpcode() != IR::Opcode::GetAttribute) {
                continue;
            }
            const auto attr = inst.Arg(0).Attribute();
            if (try_centroid && (IR::IsBarycentricCoord(attr) ||
                                 attr == IR::Attribute::BaryCoordPullModel)) {
                return false;
            }
            ASSERT_MSG(attr != IR::Attribute::BaryCoordSmoothCentroid,
                       "Unsupported raw centroid barycentrics in shader {:#x}", program.info.pgm_hash);
            if (!IR::IsParam(attr) || inst.Arg(2).U32() < IR::AttributeIndexDeferredVertex) {
                continue;
            }
            const auto param = u32(attr) - u32(IR::Attribute::Param0);
            const bool standalone_p0 = inst.Arg(2).U32() == IR::AttributeIndexDeferredVertex &&
                                       !lowered[param];
            if (try_centroid && !standalone_p0) {
                return false;
            }
            ASSERT_MSG(standalone_p0,
                       "Unsupported raw vertex interpolation in shader {:#x}", program.info.pgm_hash);
            inst.SetArg(2, IR::Value{0u});
        }
    }
    // A depth-only permutation can lose every centroid expression to DCE. With
    // no escaping weights or corners it is just as safe as a successful rewrite.
    return true;
}
} // namespace Shader::Optimization
