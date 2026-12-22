// SPDX-License-Identifier: GPL-2.0-or-later
// Verify the storage-buffer qualifiers emitted for the in-place skinning dispatch of Shows 21 to 24.
// Run with the argument "off" and BB_SKIN_COHERENT=0: no binding may be Coherent then.
#include <array>
#include <cstdio>
#include <map>

#include <spirv/unified1/spirv.hpp11>
#include "core/show23_gfx.h"
#include "shader_recompiler/backend/spirv/emit_spirv.h"
#include "shader_recompiler/ir/ir_emitter.h"

namespace {
struct Decorations {
    unsigned binding = ~0u;
    bool coherent{};
    bool non_writable{};
};

bool Check(const char* serial, u64 shader_hash, bool expect_coherent_morph) {
    using namespace Shader;
    Show23Gfx::Configure(serial);
    Info info{};
    info.hw_stage = HwStage::Compute;
    info.sw_stage = SwStage::Compute;
    info.pgm_hash = shader_hash;
    for (unsigned i = 0; i < 3; ++i) {
        BufferResource buffer{};
        buffer.used_types = IR::Type::F32;
        info.buffers.push_back(buffer);
    }
    RuntimeInfo runtime{};
    runtime.Initialize(info.hw_stage, info.sw_stage);
    runtime.hw.cs.workgroup_size = {64, 1, 1};
    Common::ObjectPool<IR::Inst> pool;
    IR::Block block(pool);
    IR::IREmitter ir(block);
    ir.Epilogue();
    IR::Program program(info);
    program.blocks.push_back(&block);
    program.syntax_list.push_back({.data = {.block = &block}, .type = IR::AbstractSyntaxNode::Type::Block});
    program.syntax_list.push_back({.type = IR::AbstractSyntaxNode::Type::Return});
    Profile profile{};
    profile.supported_spirv = 0x00010600;
    Backend::Bindings bindings{};
    const auto code = Backend::SPIRV::EmitSPIRV(profile, runtime, program, bindings);

    std::map<u32, Decorations> decorations;
    for (size_t i = 5; i < code.size(); i += code[i] >> 16) {
        const u32 words = code[i] >> 16;
        if (!words || words > code.size() - i) return false;
        if (spv::Op(code[i] & 0xffff) != spv::Op::OpDecorate) continue;
        auto& d = decorations[code[i + 1]];
        switch (spv::Decoration(code[i + 2])) {
        case spv::Decoration::Binding: d.binding = code[i + 3]; break;
        case spv::Decoration::Coherent: d.coherent = true; break;
        case spv::Decoration::NonWritable: d.non_writable = true; break;
        default: break;
        }
    }
    std::array<bool, 3> seen{};
    for (const auto& [id, d] : decorations) {
        if (d.binding >= seen.size()) continue;
        seen[d.binding] = true;
        if (!d.non_writable || d.coherent != (expect_coherent_morph && d.binding == 1)) {
            std::printf("%s shader %08x binding %u: NonWritable=%d Coherent=%d\n",
                        serial, u32(shader_hash), d.binding, d.non_writable, d.coherent);
            return false;
        }
    }
    return seen == std::array{true, true, true};
}
} // namespace

int main(int argc, char**) {
    const bool on = argc < 2;
    const bool ok = Check("CUSA35521", 0x4f602830, on) && // Show 23
                    Check("CUSA43942", 0x06398801, on) && // Show 24
                    Check("CUSA00000", 0x32230e29, on) && // Show 21, whatever the title
                    Check("CUSA00000", 0x51ca47e1, on) && // Show 22
                    Check("CUSA43942", 0x12345678, false) && Check("CUSA43942", 0xa0eec41b, false);
    std::puts(ok ? "Skinning buffer qualifiers passed" : "Skinning buffer qualifiers FAILED");
    return ok ? 0 : 1;
}
