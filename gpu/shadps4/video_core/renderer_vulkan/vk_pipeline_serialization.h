// SPDX-FileCopyrightText: Copyright 2025 shadPS4 Emulator Project
// SPDX-License-Identifier: GPL-2.0-or-later

#pragma once

#include "shader_recompiler/frontend/fetch_shader.h"
#include "video_core/cache_check.h"
#include "video_core/renderer_vulkan/vk_pipeline_cache.h"
#include "video_core/renderer_vulkan/vk_shader_util.h"

namespace Vulkan {

void RegisterPipelineData(const ComputePipelineKey& key,
                          ComputePipeline::SerializationSupport& sdata);
void RegisterPipelineData(const GraphicsPipelineKey& key, u64 hash,
                          GraphicsPipeline::SerializationSupport& sdata);
void RegisterShaderMeta(const Shader::Info& info,
                        const std::optional<Shader::Gcn::FetchShaderData>& fetch_shader_data,
                        const Shader::StageSpecialization& spec, size_t perm_hash, size_t perm_idx);
void RegisterShaderBinary(std::vector<u32>&& spv, u64 pgm_hash, size_t perm_idx);

/// bbport: usable, of another cache version (left alone, as ever), or damaged (to be removed).
enum class MetaState { Usable, Other, Damaged };
/// Reads stored metadata of the permutation its file is named after. Registers its native code, but only checked code.
MetaState LoadShaderMeta(std::vector<u8>&& blob, u64 perm_hash, Shader::Info& info,
                         std::optional<Shader::Gcn::FetchShaderData>& fetch_shader_data,
                         Shader::StageSpecialization& spec, size_t& perm_idx, CacheCheck::Sum& binary);
/// The same for a stored pipeline key; name is its file's, without the extension.
MetaState CheckPipelineKey(std::vector<u8> data, const std::string& name);

} // namespace Vulkan
