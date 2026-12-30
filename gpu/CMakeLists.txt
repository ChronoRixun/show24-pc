# bbport GPU library: shadPS4 video core + shader recompiler + Gnm/VideoOut
# drivers, adapted to the native_probe runtime through shims in shim/.
cmake_minimum_required(VERSION 3.24)
project(bbgpu LANGUAGES C CXX)
# Newer libc++ (clang 21+) no longer includes these transitively; the shadPS4, sirit and FFX
# sources rely on them (std::abort, _countof, swprintf_s, log2, placement new, ...).
if(WIN32)
    foreach(header cstdlib cstring cstdio cstdint cmath cwchar new limits utility algorithm)
        add_compile_options("$<$<COMPILE_LANGUAGE:CXX>:SHELL:-include ${header}>")
    endforeach()
endif()
set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
if (NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE RelWithDebInfo)
endif()
# Frame pointers keep the loader's thread dumps (watchdog, SIGUSR2 sampling) walkable.
add_compile_options(-fno-omit-frame-pointer)
# bbport: BB_PREFIX_MAP (default on, as release packages are built) records source paths relative to
# the repository (./gpu/..., ./src/...) instead of the build machine's folders, in __FILE__ (log and
# assert locations) and debug information. OFF keeps absolute paths for local debugging.
option(BB_PREFIX_MAP "Record source paths relative to the repository" ON)
if (BB_PREFIX_MAP)
    get_filename_component(BB_SOURCE_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/.." ABSOLUTE)
    add_compile_options("-ffile-prefix-map=${BB_SOURCE_ROOT}=.")
endif()

# bbport: link-time optimization (BB_LTO, default on) and profile-guided optimization
# (BB_PGO: off, generate = instrumented build writing into BB_PGO_DIR, use = build with that
# profile). Covers bbgpu and the static libraries linked into it. No -march: the same build
# runs on the Steam Deck.
option(BB_LTO "Link-time optimization of bbgpu" ON)
set(BB_PGO "off" CACHE STRING "Profile-guided optimization: off, generate, use")
set(BB_PGO_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../pgo" CACHE PATH "Profile directory")
if (BB_LTO)
    include(CheckIPOSupported)
    check_ipo_supported(RESULT bb_ipo_ok OUTPUT bb_ipo_error)
    if (bb_ipo_ok)
        set(CMAKE_INTERPROCEDURAL_OPTIMIZATION ON)
    else()
        message(WARNING "LTO unavailable: ${bb_ipo_error}")
    endif()
endif()
if (BB_PGO STREQUAL "generate")
    # Atomic counters: the GPU, recording, preparation and copy threads run the same code.
    add_compile_options(-fprofile-generate=${BB_PGO_DIR} -fprofile-update=atomic)
    add_link_options(-fprofile-generate=${BB_PGO_DIR})
    add_compile_definitions(BB_PGO_GENERATE)
elseif (BB_PGO STREQUAL "use")
    # Partial training keeps unprofiled code optimized normally; counters from concurrent
    # threads can be slightly inconsistent (correction). Functions changed since the profile
    # (or built differently for it, bbgpu_init) are compiled without it.
    add_compile_options(-fprofile-use=${BB_PGO_DIR} -fprofile-partial-training
                        -fprofile-correction -Wno-missing-profile -Wno-coverage-mismatch)
endif()

find_package(Vulkan REQUIRED)
find_package(fmt REQUIRED)
find_package(Boost REQUIRED)
# bbport (Windows): MSYS2 has no magic_enum/miniz packages; the submodules are used instead.
find_package(magic_enum QUIET)
if (NOT magic_enum_FOUND)
    add_library(magic_enum INTERFACE)
    add_library(magic_enum::magic_enum ALIAS magic_enum)
    target_include_directories(magic_enum INTERFACE third_party/magic_enum/include
                                                    third_party/magic_enum/include/magic_enum)
endif()
find_package(tsl-robin-map REQUIRED)
find_package(VulkanMemoryAllocator CONFIG QUIET)
if (NOT VulkanMemoryAllocator_FOUND)
    # MSYS2 ships the header (include/vma/vk_mem_alloc.h) without a CMake package.
    find_path(VMA_INCLUDE_DIR vk_mem_alloc.h PATH_SUFFIXES vma REQUIRED)
    add_library(VulkanMemoryAllocator INTERFACE)
    add_library(GPUOpen::VulkanMemoryAllocator ALIAS VulkanMemoryAllocator)
    target_include_directories(VulkanMemoryAllocator INTERFACE ${VMA_INCLUDE_DIR})
endif()
find_package(PkgConfig REQUIRED)
pkg_check_modules(XXHASH REQUIRED IMPORTED_TARGET libxxhash)
pkg_check_modules(SDL3 REQUIRED IMPORTED_TARGET sdl3)
if (NOT WIN32)
    pkg_check_modules(X11 REQUIRED IMPORTED_TARGET x11)
endif()
find_package(miniz QUIET)
if (NOT miniz_FOUND)
    set(BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
    set(BUILD_TESTS OFF CACHE BOOL "" FORCE)
    set(BUILD_FUZZERS OFF CACHE BOOL "" FORCE)
    set(BUILD_SHARED_LIBS OFF)
    set(CMAKE_POLICY_VERSION_MINIMUM 3.5)
    add_subdirectory(third_party/miniz EXCLUDE_FROM_ALL)
    unset(CMAKE_POLICY_VERSION_MINIMUM)
    add_library(miniz::miniz ALIAS miniz)
endif()
find_package(Zydis REQUIRED)
find_program(GLSLANG_COMPILER NAMES glslang glslangValidator REQUIRED)

set(SIRIT_USE_SYSTEM_SPIRV_HEADERS OFF CACHE BOOL "" FORCE)
add_subdirectory(third_party/sirit EXCLUDE_FROM_ALL)

# bbport: FSR 3.1 temporal upscaling / frame generation, native Vulkan (MIT, FireBurn/FSR-Vulkan).
set(FFX_VK_PORTABLE_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(FFX_VK_PORTABLE_BUILD_PROBE OFF CACHE BOOL "" FORCE)
add_subdirectory(third_party/fsr-vulkan EXCLUDE_FROM_ALL)

# Host shaders -> headers (same scheme as shadPS4's host_shaders/CMakeLists.txt).
set(SHADER_SRC ${CMAKE_CURRENT_SOURCE_DIR}/shadps4/video_core/host_shaders)
set(SHADER_INCLUDE ${CMAKE_CURRENT_BINARY_DIR}/include)
set(SHADER_DIR ${SHADER_INCLUDE}/video_core/host_shaders)
set(SHADER_HEADERS "")
function(add_host_shader FILENAME SHADER_NAME)
    set(OUT ${SHADER_DIR}/${SHADER_NAME}.h)
    string(TOUPPER ${SHADER_NAME} SYMBOL)
    set(DEFINES ${ARGN})
    list(TRANSFORM DEFINES PREPEND "-D")
    add_custom_command(OUTPUT ${OUT}
        COMMAND ${CMAKE_COMMAND} -E make_directory ${SHADER_DIR}
        COMMAND ${GLSLANG_COMPILER} --target-env vulkan1.3 -o ${OUT} --vn ${SYMBOL} ${DEFINES} ${SHADER_SRC}/${FILENAME}
        COMMAND ${CMAKE_COMMAND} "-DHEADER_FILE=${OUT}" -P ${SHADER_SRC}/AddShaderHeaderInclude.cmake
        DEPENDS ${SHADER_SRC}/${FILENAME} VERBATIM)
    set(SHADER_HEADERS ${SHADER_HEADERS} ${OUT} PARENT_SCOPE)
endfunction()
add_host_shader(color_to_ms_depth.frag color_to_ms_depth_frag)
add_host_shader(depth_plane_transfer.comp depth_plane_transfer_comp)
add_host_shader(ms_image_blit.frag ms_image_blit_frag)
add_host_shader(ms_image_blit.frag ms_image_blit_msaa_frag SRC_MSAA=1)
add_host_shader(fault_buffer_process.comp fault_buffer_process_comp)
add_host_shader(fs_tri.vert fs_tri_vert)
add_host_shader(fsr.comp fsr_easu_comp SAMPLE_EASU=1)
add_host_shader(fsr.comp fsr_rcas_comp SAMPLE_RCAS=1)
add_host_shader(post_process.frag post_process_frag)
add_host_shader(camera_motion.comp camera_motion_comp)
add_host_shader(upscale_merge.comp upscale_merge_comp)
add_host_shader(depth_resolve.comp depth_resolve_comp)
add_host_shader(depth_resolve.comp motion_resolve_comp MOTION=1)
add_host_shader(upscale_reactive.comp upscale_reactive_comp)
add_host_shader(taa.comp taa_comp)
add_host_shader(taa_sharpen.comp taa_sharpen_comp)
add_host_shader(taa_sharpen.comp taa_sharpen_ldr_comp LDR_OUTPUT=1)
add_host_shader(buffer_multi_copy.comp buffer_multi_copy_comp)
add_host_shader(depth_resample.frag depth_resample_frag)
add_host_shader(depth_resample.frag depth_stencil_resample_frag HAS_STENCIL=1)
add_host_shader(depth_resample.frag depth_stencil_bits_frag STENCIL_BITS=1)
add_host_shader(camera_motion.comp camera_motion_debug_comp DEBUG_OVERLAY=1)
add_host_shader(frame_gen_inputs.comp frame_gen_inputs_comp)
add_host_shader(frame_gen_ui.comp frame_gen_ui_comp)
foreach(BPP IN ITEMS 8 16 32 64 96 128)
    add_host_shader(tiling.comp tiling_micro_${BPP}_comp BITS_PER_PIXEL=${BPP} IS_MACRO_TILED=0)
    add_host_shader(tiling.comp tiling_macro_${BPP}_comp BITS_PER_PIXEL=${BPP} IS_MACRO_TILED=1)
endforeach()
add_custom_target(host_shaders DEPENDS ${SHADER_HEADERS})

file(GLOB_RECURSE VIDEO_CORE CONFIGURE_DEPENDS shadps4/video_core/*.cpp)
file(GLOB_RECURSE RECOMPILER CONFIGURE_DEPENDS shadps4/shader_recompiler/*.cpp)
list(FILTER VIDEO_CORE EXCLUDE REGEX "renderdoc\\.cpp$")
set(COMMON
    shadps4/common/decoder.cpp shadps4/common/error.cpp
    shadps4/common/io_file.cpp shadps4/common/native_clock.cpp shadps4/common/number_utils.cpp
    shadps4/common/path_util.cpp shadps4/common/rdtsc.cpp shadps4/common/spin_lock.cpp shadps4/common/recursive_lock.cpp
    shadps4/common/string_util.cpp shadps4/common/thread.cpp shadps4/common/signal_context.cpp
    shim/common/logging/log.cpp)
file(GLOB AVPLAYER CONFIGURE_DEPENDS shadps4/core/libraries/avplayer/*.cpp)
pkg_check_modules(FFMPEG REQUIRED IMPORTED_TARGET libavformat libavcodec libavutil libswscale libswresample)
file(GLOB SHIM_SOURCES CONFIGURE_DEPENDS shim/*.cpp shim/*/*.cpp)
# Windows: a DLL cannot leave the runtime_* symbols for bb-probe.exe to resolve, so the
# library is static there and linked into the executable.
if (WIN32)
    set(BBGPU_KIND STATIC)
else()
    set(BBGPU_KIND SHARED)
endif()
add_library(bbgpu ${BBGPU_KIND} ${VIDEO_CORE} ${RECOMPILER} ${COMMON} ${SHIM_SOURCES}
    shadps4/core/libraries/gnmdriver/gnmdriver.cpp
    shadps4/core/libraries/videoout/driver.cpp shadps4/core/libraries/videoout/video_out.cpp
    shadps4/core/libraries/kernel/equeue.cpp ${AVPLAYER}
    shadps4/core/libraries/videodec/video_utils.cpp
    shadps4/core/libraries/videodec/videodec2.cpp shadps4/core/libraries/videodec/videodec2_impl.cpp)
add_dependencies(bbgpu host_shaders)
# bbport co-op: PS4 network and PSN libraries with the shadNet client, from shadp2p
# (github.com/Wozzardman/shadp2p, GPL-2.0), for private Bloodborne co-op servers.
find_package(Protobuf CONFIG QUIET)
if (NOT Protobuf_FOUND)
    # distributions with protobuf 3.x (Debian) ship no CMake package.
    find_package(Protobuf REQUIRED)
endif()
set(SHADNET_PROTO_OUT "${CMAKE_CURRENT_BINARY_DIR}/shadnet_proto_gen")
file(MAKE_DIRECTORY "${SHADNET_PROTO_OUT}")
add_custom_command(
    OUTPUT "${SHADNET_PROTO_OUT}/shadnet.pb.cc" "${SHADNET_PROTO_OUT}/shadnet.pb.h"
    COMMAND protobuf::protoc "--proto_path=${CMAKE_CURRENT_SOURCE_DIR}/shadps4/shadnet"
            "--cpp_out=${SHADNET_PROTO_OUT}" "${CMAKE_CURRENT_SOURCE_DIR}/shadps4/shadnet/shadnet.proto"
    DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/shadps4/shadnet/shadnet.proto")
file(GLOB_RECURSE BBNET_SOURCES CONFIGURE_DEPENDS shadps4/core/libraries/network/*.cpp
    shadps4/core/libraries/np/*.cpp shadps4/shadnet/*.cpp)
# Trophies and the system dialogs stay in the C runtime; their shadPS4 versions need the
# emulator's UI layers.
list(FILTER BBNET_SOURCES EXCLUDE REGEX
    "np_trophy|trophy_ui|np_sns_facebook_dialog|np_profile_dialog/|np_commerce/")
find_package(nlohmann_json CONFIG REQUIRED)
# Local service for supported MLB The Show builds (inert without --local-service-ca).
add_library(bbnet STATIC ${BBNET_SOURCES} "${SHADNET_PROTO_OUT}/shadnet.pb.cc" bbnet/bbnet_glue.cpp
    bbnet/local_service.cpp bbnet/show24_pvp.cpp bbnet/show24_relay.cpp bbnet/show24_versus.cpp)
target_include_directories(bbnet PRIVATE bbnet shim shadps4 shadps4/shadnet "${SHADNET_PROTO_OUT}"
    third_party/imgui third_party/httplib)
target_link_libraries(bbnet PRIVATE nlohmann_json::nlohmann_json)
# HTTPS (the community game server only speaks TLS) and gzip replies in cpp-httplib.
find_package(OpenSSL REQUIRED)
find_package(ZLIB REQUIRED)
target_compile_definitions(bbnet PRIVATE CPPHTTPLIB_OPENSSL_SUPPORT CPPHTTPLIB_ZLIB_SUPPORT)
target_link_libraries(bbnet PRIVATE OpenSSL::SSL OpenSSL::Crypto ZLIB::ZLIB)
if (WIN32)
    target_sources(bbnet PRIVATE third_party/wepoll/wepoll.c)
    target_include_directories(bbnet PRIVATE third_party/wepoll)
endif()
    find_path(MINIUPNPC_INCLUDE miniupnpc.h PATH_SUFFIXES miniupnpc REQUIRED)
    find_library(MINIUPNPC_LIBRARY NAMES libminiupnpc.a miniupnpc REQUIRED)
    target_include_directories(bbnet PRIVATE "${MINIUPNPC_INCLUDE}")
if (WIN32)
    target_compile_definitions(bbnet PRIVATE MINIUPNP_STATICLIB)
endif()
    target_link_libraries(bbnet PRIVATE "${MINIUPNPC_LIBRARY}")
target_compile_definitions(bbnet PRIVATE BOOST_ASIO_STANDALONE NDEBUG)
target_compile_options(bbnet PRIVATE -Wno-deprecated-declarations -Wno-missing-field-initializers)
target_link_libraries(bbnet PUBLIC Vulkan::Headers fmt::fmt Boost::headers magic_enum::magic_enum
    protobuf::libprotobuf)
if (WIN32)
    target_compile_definitions(bbnet PUBLIC NOMINMAX WIN32_LEAN_AND_MEAN)
    target_compile_options(bbnet PRIVATE
        $<$<COMPILE_LANGUAGE:CXX>:-include ${CMAKE_CURRENT_SOURCE_DIR}/shim/bb_win_compat.h>)
    target_link_libraries(bbnet PUBLIC ws2_32 iphlpapi bcrypt crypt32)
endif()
target_link_libraries(bbgpu PUBLIC bbnet)
# In-game settings menu: Dear ImGui (third_party/imgui, MIT) with its Vulkan backend, and an
# embedded Cyrillic font (third_party/fonts).
target_sources(bbgpu PRIVATE third_party/imgui/imgui.cpp third_party/imgui/imgui_draw.cpp
    third_party/imgui/imgui_tables.cpp third_party/imgui/imgui_widgets.cpp
    third_party/imgui/backends/imgui_impl_vulkan.cpp)
target_include_directories(bbgpu PRIVATE third_party/imgui third_party/imgui/backends)
target_compile_definitions(bbgpu PRIVATE IMGUI_IMPL_VULKAN_NO_PROTOTYPES
    BB_FONT_PATH="${CMAKE_CURRENT_SOURCE_DIR}/third_party/fonts/DejaVuSans.ttf")
set_source_files_properties(shim/bbport_overlay.cpp PROPERTIES
    OBJECT_DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/third_party/fonts/DejaVuSans.ttf)
target_include_directories(bbgpu PRIVATE shim shadps4 ${SHADER_INCLUDE} third_party/gcn/include third_party/half/include)
target_compile_definitions(bbgpu PRIVATE BOOST_ASIO_STANDALONE NDEBUG)
target_compile_options(bbgpu PRIVATE -Wno-deprecated-declarations -Wno-missing-field-initializers)
# Runtime symbols (runtime_memory_*, runtime_process_*) resolve against bb-probe.
if (NOT WIN32)
    target_link_options(bbgpu PRIVATE -Wl,--allow-shlib-undefined)
endif()
target_link_libraries(bbgpu PRIVATE ffx-vulkan::portable ffx-vulkan::fsr4-v07-vulkan
    ffx-vulkan::fsr3-vk-framegeneration-3.1.6)
target_link_libraries(bbgpu PUBLIC Vulkan::Headers fmt::fmt Boost::headers magic_enum::magic_enum
    tsl::robin_map GPUOpen::VulkanMemoryAllocator PkgConfig::XXHASH PkgConfig::SDL3 PkgConfig::FFMPEG miniz::miniz Zydis::Zydis sirit)
if (WIN32)
    # Guest code is entered with the System V ABI; NOMINMAX/WIN32_LEAN_AND_MEAN keep
    # <windows.h> out of the way of std::min/max and the Vulkan/SDL headers.
    target_compile_definitions(bbgpu PUBLIC NOMINMAX WIN32_LEAN_AND_MEAN)
    target_compile_options(bbgpu PRIVATE -include ${CMAKE_CURRENT_SOURCE_DIR}/shim/bb_win_compat.h)
    target_include_directories(bbgpu PRIVATE third_party/xbyak)
    target_link_libraries(bbgpu PUBLIC Vulkan::Vulkan ws2_32 bcrypt ntdll synchronization winmm)
else()
    # the xbyak submodule, as on Windows (no system package needed).
    target_include_directories(bbgpu PRIVATE third_party/xbyak)
    target_link_libraries(bbgpu PUBLIC PkgConfig::X11)
endif()

# bbport (Windows): bbgpu is a static library there, so the loader and the HLE runtime are
# linked here, where CMake knows its dependencies (build.sh builds them with ninja).
if (WIN32)
    enable_language(RC)
    # The release version (VERSION at the root) in the executables' version resource.
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ../VERSION)
    file(STRINGS ../VERSION BB_VERSION LIMIT_COUNT 1)
    string(STRIP "${BB_VERSION}" BB_VERSION)  # a CRLF checkout leaves a \r
    if (NOT BB_VERSION MATCHES "^([0-9]+)\\.([0-9]+)\\.([0-9]+)$")
        message(FATAL_ERROR "VERSION must be MAJOR.MINOR.PATCH, not '${BB_VERSION}'")
    endif()
    set_property(SOURCE ../packaging/windows/bb-probe.rc ../packaging/windows/bb-gpu-capabilities.rc
        ../packaging/windows/play.rc APPEND PROPERTY COMPILE_DEFINITIONS
        BB_VERSION_MAJOR=${CMAKE_MATCH_1} BB_VERSION_MINOR=${CMAKE_MATCH_2} BB_VERSION_PATCH=${CMAKE_MATCH_3})
    file(GLOB BB_RUNTIME CONFIGURE_DEPENDS ../src/runtime*.c)
    file(GLOB BB_ATRAC9 CONFIGURE_DEPENDS ../third_party/LibAtrac9/C/src/*.c)
    add_library(atrac9 STATIC ${BB_ATRAC9})
    target_compile_options(atrac9 PRIVATE -w)
    set_target_properties(atrac9 PROPERTIES C_STANDARD 99 INTERPROCEDURAL_OPTIMIZATION OFF)
    add_executable(bb-probe ../src/probe.c ../src/red_zone.c ../src/cpu_patch.c ${BB_RUNTIME} ../src/compat_win.c ../src/vulkan_smoke.c
        ../packaging/windows/bb-probe.rc)
    set_target_properties(bb-probe PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    target_compile_options(bb-probe PRIVATE $<$<COMPILE_LANGUAGE:C>:-Wall -Wextra -Werror>)
    target_include_directories(bb-probe PRIVATE .. ../src)
    target_link_libraries(bb-probe PRIVATE bbgpu atrac9 Zydis::Zydis onecore bcrypt ws2_32 -pthread)
    # The PS4 range (64 GiB - 1 TiB) must stay free: no high-entropy ASLR for heaps and stacks.
    # The guest main thread runs on the process stack: 16 MiB, committed (no stack probes).
    target_link_options(bb-probe PRIVATE -Wl,--disable-high-entropy-va "SHELL:-Xlinker --stack -Xlinker 16777216,16777216")
    add_executable(ajm-test EXCLUDE_FROM_ALL ../tests/test_ajm.c ${BB_RUNTIME} ../src/compat_win.c)
    set_target_properties(ajm-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    target_compile_options(ajm-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
    target_include_directories(ajm-test PRIVATE .. ../src)
    target_link_libraries(ajm-test PRIVATE bbgpu atrac9 onecore bcrypt ws2_32 -pthread)
    add_executable(bb-gpu-capabilities ../tools/gpu_capabilities.c ../packaging/windows/bb-gpu-capabilities.rc)
    target_link_libraries(bb-gpu-capabilities PRIVATE Vulkan::Vulkan)
    # "Play Bloodborne.exe": the game with the launcher's saved settings, no launcher window.
    add_executable(bb-play WIN32 ../packaging/windows/play.c ../packaging/windows/play.rc)
    target_compile_options(bb-play PRIVATE -municode)
    target_link_options(bb-play PRIVATE -municode)
endif()

add_executable(fsr4-guard-test EXCLUDE_FROM_ALL ../tests/test_fsr4_guard.cpp
    shim/bbport_settings.cpp)
target_include_directories(fsr4-guard-test PRIVATE shim)
target_compile_options(fsr4-guard-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(save-choice-test EXCLUDE_FROM_ALL ../tests/test_save_choice.cpp)
target_include_directories(save-choice-test PRIVATE shim)
target_compile_options(save-choice-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(accumulate-settings-test EXCLUDE_FROM_ALL ../tests/test_accumulate_settings.cpp
    shim/bbport_settings.cpp)
target_include_directories(accumulate-settings-test PRIVATE shim)
target_compile_options(accumulate-settings-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(amd-simple-inputs-test EXCLUDE_FROM_ALL ../tests/test_amd_simple_inputs.cpp
    shim/bbport_settings.cpp)
target_include_directories(amd-simple-inputs-test PRIVATE shim)
target_compile_options(amd-simple-inputs-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(light-spread-settings-test EXCLUDE_FROM_ALL ../tests/test_light_spread_settings.cpp
    shim/bbport_settings.cpp)
target_include_directories(light-spread-settings-test PRIVATE shim)
target_compile_options(light-spread-settings-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(debug-views-test EXCLUDE_FROM_ALL ../tests/test_debug_views.cpp
    shim/bbport_settings.cpp)
target_include_directories(debug-views-test PRIVATE shim)
target_compile_options(debug-views-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(present-mode-test EXCLUDE_FROM_ALL ../tests/test_present_mode.cpp
    shim/bbport_settings.cpp)
target_include_directories(present-mode-test PRIVATE shim)
target_compile_options(present-mode-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(copy-bounds-test EXCLUDE_FROM_ALL ../tests/test_copy_bounds.cpp)
target_include_directories(copy-bounds-test PRIVATE shadps4 ../third_party/Vulkan-Headers/include)
target_compile_options(copy-bounds-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

# Explicit test targets; neither launches the game nor needs a Vulkan device.
add_executable(file-mods-test EXCLUDE_FROM_ALL ../tests/test_file_mods.c ../src/runtime_commentary.c)
set_target_properties(file-mods-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(file-mods-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_link_libraries(file-mods-test PRIVATE -pthread)
if (WIN32)
    target_sources(file-mods-test PRIVATE ../src/compat_win.c)
    target_link_libraries(file-mods-test PRIVATE bcrypt)
endif()

# The sinc decode fixture: 16 SCW1 records and their expected 48 kHz PCM (tests/data).
add_executable(commentary-sinc-test EXCLUDE_FROM_ALL ../tests/test_commentary_sinc.c ../src/runtime_commentary.c)
set_target_properties(commentary-sinc-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(commentary-sinc-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_link_libraries(commentary-sinc-test PRIVATE -pthread)
if (WIN32)
    target_sources(commentary-sinc-test PRIVATE ../src/compat_win.c)
    target_link_libraries(commentary-sinc-test PRIVATE bcrypt)
endif()

# Run with no arguments (synthetic images) or with the 1.00 and 1.21 eboot.bin paths (read only).
add_executable(rtts-guard-test EXCLUDE_FROM_ALL ../tests/test_rtts_guard.c ../src/runtime_rtts_guard.c)
set_target_properties(rtts-guard-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(rtts-guard-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(rtts-guard-test PRIVATE ../src)

# The merge of the stadium light's constants: the test compiles the engine's own functions.
set(BB_BUFFER_CACHE ${CMAKE_CURRENT_SOURCE_DIR}/shadps4/video_core/buffer_cache/buffer_cache.cpp)
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${BB_BUFFER_CACHE})
file(READ ${BB_BUFFER_CACHE} BB_LIGHT_CODE)
string(FIND "${BB_LIGHT_CODE}" "constexpr u64 ShadowBlockBytes" BB_LIGHT_BEGIN)
string(FIND "${BB_LIGHT_CODE}" "void BufferCache::ShadowGpuData" BB_LIGHT_END)
if (BB_LIGHT_BEGIN LESS 0 OR BB_LIGHT_END LESS BB_LIGHT_BEGIN)
    message(FATAL_ERROR "light-merge-test: its functions are no longer in buffer_cache.cpp")
endif()
math(EXPR BB_LIGHT_LENGTH "${BB_LIGHT_END} - ${BB_LIGHT_BEGIN}")
string(SUBSTRING "${BB_LIGHT_CODE}" ${BB_LIGHT_BEGIN} ${BB_LIGHT_LENGTH} BB_LIGHT_CODE)
file(WRITE ${CMAKE_CURRENT_BINARY_DIR}/light-merge/light_merge_code.h "namespace {\n${BB_LIGHT_CODE}")
add_executable(light-merge-test EXCLUDE_FROM_ALL ../tests/test_light_merge.cpp)
target_include_directories(light-merge-test PRIVATE shadps4 ${CMAKE_CURRENT_BINARY_DIR}/light-merge)
target_compile_options(light-merge-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

add_executable(show24-pvp-test EXCLUDE_FROM_ALL ../tests/test_show24_pvp.cpp)
target_compile_options(show24-pvp-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(show24-pvp-test PRIVATE bbnet)
target_link_libraries(show24-pvp-test PRIVATE OpenSSL::Crypto)
if (WIN32)
    add_executable(net-socket-test EXCLUDE_FROM_ALL ../tests/test_net_socket.cpp ../tests/test_gpu_runtime_stubs.cpp)
    target_include_directories(net-socket-test PRIVATE shim shadps4)
    target_link_libraries(net-socket-test PRIVATE bbgpu onecore)
endif()
# tests/fake: an assertion ends the test with a message instead of pulling in the engine's log.
add_executable(serdes-test EXCLUDE_FROM_ALL ../tests/test_serdes.cpp)
add_executable(cache-check-test EXCLUDE_FROM_ALL ../tests/test_cache_check.cpp)
target_link_libraries(cache-check-test PRIVATE PkgConfig::XXHASH)
enable_testing()
foreach(cache_test serdes-test cache-check-test)
    target_include_directories(${cache_test} BEFORE PRIVATE ../tests/fake shadps4)
    target_compile_options(${cache_test} PRIVATE -UNDEBUG -Wall -Wextra -Werror)
    add_test(NAME ${cache_test} COMMAND ${cache_test})
endforeach()
# By hand, with a real cache: see the source.
add_executable(cache-load-test EXCLUDE_FROM_ALL ../tests/test_cache_load.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_compile_options(cache-load-test PRIVATE -UNDEBUG) # the renderer's headers do not pass -Wextra
target_include_directories(cache-load-test PRIVATE shim shadps4)
target_link_libraries(cache-load-test PRIVATE bbgpu)
if (WIN32)
    target_link_libraries(cache-load-test PRIVATE onecore)
endif()
add_executable(motion-history-test EXCLUDE_FROM_ALL ../tests/test_motion_history.cpp)
target_compile_options(motion-history-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_compile_options(motion-history-test PRIVATE -iquote "${CMAKE_CURRENT_SOURCE_DIR}/..")
# Locks files in a folder of its own, a new one for every run.
add_executable(save-unreadable-test EXCLUDE_FROM_ALL ../tests/test_save_unreadable.c)
set_target_properties(save-unreadable-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(save-unreadable-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(save-unreadable-test PRIVATE ../src)
target_link_libraries(save-unreadable-test PRIVATE ZLIB::ZLIB -pthread)
if (WIN32)
    target_sources(save-unreadable-test PRIVATE ../src/compat_win.c)
    target_link_libraries(save-unreadable-test PRIVATE bcrypt)
endif()
enable_testing()
add_test(NAME save-unreadable-test-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/save-unreadable-test-data)
add_test(NAME save-unreadable-test COMMAND save-unreadable-test ${CMAKE_CURRENT_BINARY_DIR}/save-unreadable-test-data)
set_tests_properties(save-unreadable-test-folder PROPERTIES FIXTURES_SETUP save-unreadable-test-data)
set_tests_properties(save-unreadable-test PROPERTIES FIXTURES_REQUIRED save-unreadable-test-data)
add_executable(motion-shader-test EXCLUDE_FROM_ALL ../tests/test_motion_shaders.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(motion-shader-test PRIVATE shim shadps4 third_party/gcn/include)
target_link_libraries(motion-shader-test PRIVATE bbgpu)
# Both include the source under test, with a fault in the directory listing.
add_executable(save-listing-test EXCLUDE_FROM_ALL ../tests/test_save_listing.c)
add_executable(dir-listing-test EXCLUDE_FROM_ALL ../tests/test_dir_listing.c ../src/runtime_commentary.c)
target_link_libraries(save-listing-test PRIVATE ZLIB::ZLIB)
enable_testing()
foreach(listing_test save-listing-test dir-listing-test)
    set_target_properties(${listing_test} PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    target_compile_options(${listing_test} PRIVATE -UNDEBUG -Wall -Wextra -Werror)
    target_include_directories(${listing_test} PRIVATE ../src ../tests)
    target_link_libraries(${listing_test} PRIVATE -pthread)
    if (WIN32)
        target_sources(${listing_test} PRIVATE ../src/compat_win.c)
        target_link_libraries(${listing_test} PRIVATE bcrypt)
    endif()
    # A new folder for every run: the tests need an empty one.
    add_test(NAME ${listing_test}-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/${listing_test}-data)
    add_test(NAME ${listing_test} COMMAND ${listing_test} ${CMAKE_CURRENT_BINARY_DIR}/${listing_test}-data)
    set_tests_properties(${listing_test}-folder PROPERTIES FIXTURES_SETUP ${listing_test}-data)
    set_tests_properties(${listing_test} PROPERTIES FIXTURES_REQUIRED ${listing_test}-data)
endforeach()
add_executable(ui-composition-test EXCLUDE_FROM_ALL ../tests/test_ui_composition.cpp)
target_compile_options(ui-composition-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_compile_options(ui-composition-test PRIVATE -iquote "${CMAKE_CURRENT_SOURCE_DIR}/..")

add_executable(scene-resolution-test EXCLUDE_FROM_ALL ../tests/test_scene_resolution.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(scene-resolution-test PRIVATE shim shadps4 third_party/gcn/include)
# The test's Vulkan-Hpp inline methods have a different set of platform extensions
# from vk_platform.cpp. Keep them local and use an explicit dispatcher in the test.
target_compile_options(scene-resolution-test PRIVATE -UNDEBUG -fPIC)
set_source_files_properties(../tests/test_scene_resolution.cpp PROPERTIES
    COMPILE_OPTIONS "-fvisibility=hidden;-fvisibility-inlines-hidden")
target_link_libraries(scene-resolution-test PRIVATE bbgpu)
# Locks plain files of the game in a folder of its own.
add_executable(plain-files-test EXCLUDE_FROM_ALL ../tests/test_plain_files.c ../src/runtime_commentary.c)
set_target_properties(plain-files-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(plain-files-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(plain-files-test PRIVATE ../src)
target_link_libraries(plain-files-test PRIVATE -pthread)
if (WIN32)
    target_sources(plain-files-test PRIVATE ../src/compat_win.c)
    target_link_libraries(plain-files-test PRIVATE bcrypt)
endif()
enable_testing()
add_test(NAME plain-files-test-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/plain-files-test-data)
add_test(NAME plain-files-test COMMAND plain-files-test ${CMAKE_CURRENT_BINARY_DIR}/plain-files-test-data)
set_tests_properties(plain-files-test-folder PROPERTIES FIXTURES_SETUP plain-files-test-data)
set_tests_properties(plain-files-test PROPERTIES FIXTURES_REQUIRED plain-files-test-data)
# One player, two account numbers: one March to October record.
add_executable(account-files-test EXCLUDE_FROM_ALL ../tests/test_account_files.c ../src/runtime_commentary.c)
set_target_properties(account-files-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(account-files-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(account-files-test PRIVATE ../src)
target_link_libraries(account-files-test PRIVATE -pthread)
if (WIN32)
    target_sources(account-files-test PRIVATE ../src/compat_win.c)
    target_link_libraries(account-files-test PRIVATE bcrypt)
endif()
add_test(NAME account-files-test-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/account-files-test-data)
add_test(NAME account-files-test COMMAND account-files-test ${CMAKE_CURRENT_BINARY_DIR}/account-files-test-data)
set_tests_properties(account-files-test-folder PROPERTIES FIXTURES_SETUP account-files-test-data)
set_tests_properties(account-files-test PROPERTIES FIXTURES_REQUIRED account-files-test-data)
add_executable(taa-shader-test EXCLUDE_FROM_ALL ../tests/test_taa_shader.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(taa-shader-test PRIVATE shim shadps4 ${SHADER_INCLUDE} third_party/gcn/include)
target_compile_options(taa-shader-test PRIVATE -UNDEBUG -fPIC)
set_source_files_properties(../tests/test_taa_shader.cpp PROPERTIES
    COMPILE_OPTIONS "-fvisibility=hidden;-fvisibility-inlines-hidden")
target_link_libraries(taa-shader-test PRIVATE bbgpu)
add_dependencies(taa-shader-test host_shaders)

# Runs itself again as the game that is closed in the middle of a save.
add_executable(close-waits-test EXCLUDE_FROM_ALL ../tests/test_close_waits.c ../src/runtime_file.c ../src/runtime_commentary.c)
set_target_properties(close-waits-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(close-waits-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(close-waits-test PRIVATE ../src)
target_link_libraries(close-waits-test PRIVATE ZLIB::ZLIB -pthread)
if (WIN32)
    target_sources(close-waits-test PRIVATE ../src/compat_win.c)
    target_link_libraries(close-waits-test PRIVATE bcrypt)
endif()
enable_testing()
add_test(NAME close-waits-test-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/close-waits-test-data)
add_test(NAME close-waits-test COMMAND close-waits-test ${CMAKE_CURRENT_BINARY_DIR}/close-waits-test-data)
set_tests_properties(close-waits-test-folder PROPERTIES FIXTURES_SETUP close-waits-test-data)
set_tests_properties(close-waits-test PROPERTIES FIXTURES_REQUIRED close-waits-test-data)
# Saves are written beside the old one. Ends itself hard in the middle; the second run writes as before, and every test
# has to notice it.
add_executable(save-replace-test EXCLUDE_FROM_ALL ../tests/test_save_replace.c ../src/runtime_commentary.c)
set_target_properties(save-replace-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(save-replace-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
target_include_directories(save-replace-test PRIVATE ../src)
target_link_libraries(save-replace-test PRIVATE ZLIB::ZLIB -pthread)
if (WIN32)
    target_sources(save-replace-test PRIVATE ../src/compat_win.c)
    target_link_libraries(save-replace-test PRIVATE bcrypt)
endif()
add_executable(save-review-test EXCLUDE_FROM_ALL ../tests/test_review_safe_saving.c ../src/runtime_commentary.c)
set_target_properties(save-review-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_compile_options(save-review-test PRIVATE -UNDEBUG -Wall -Wextra -Werror -Wno-unused-function -Wno-unused-variable -Wno-unused-const-variable)
target_include_directories(save-review-test PRIVATE ../src ../tests)
target_link_libraries(save-review-test PRIVATE ZLIB::ZLIB -pthread)
if (WIN32)
    target_sources(save-review-test PRIVATE ../src/compat_win.c)
    target_link_libraries(save-review-test PRIVATE bcrypt)
endif()
enable_testing()
foreach(way new old)
    set(replace_test save-replace-test-${way})
    add_test(NAME ${replace_test}-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/${replace_test})
    if (way STREQUAL "new")
        add_test(NAME ${replace_test} COMMAND save-replace-test ${CMAKE_CURRENT_BINARY_DIR}/${replace_test})
    else()
        add_test(NAME ${replace_test} COMMAND save-replace-test ${CMAKE_CURRENT_BINARY_DIR}/${replace_test} old)
    endif()
    set_tests_properties(${replace_test}-folder PROPERTIES FIXTURES_SETUP ${replace_test}-data)
    set_tests_properties(${replace_test} PROPERTIES FIXTURES_REQUIRED ${replace_test}-data)
endforeach()
add_executable(camera-motion-test EXCLUDE_FROM_ALL ../tests/test_camera_motion.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(camera-motion-test PRIVATE shim shadps4 ${SHADER_INCLUDE} third_party/gcn/include)
target_compile_options(camera-motion-test PRIVATE -UNDEBUG -fPIC)
target_link_libraries(camera-motion-test PRIVATE bbgpu)
add_dependencies(camera-motion-test host_shaders)

add_executable(show23-skinning-test EXCLUDE_FROM_ALL ../tests/test_show23_skinning.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(show23-skinning-test PRIVATE shim shadps4 third_party/gcn/include)
target_link_libraries(show23-skinning-test PRIVATE bbgpu)

add_executable(image-limits-test EXCLUDE_FROM_ALL ../tests/test_image_limits.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(image-limits-test PRIVATE shim shadps4 third_party/gcn/include)
target_link_libraries(image-limits-test PRIVATE bbgpu)

add_executable(empty-bindings-test EXCLUDE_FROM_ALL ../tests/test_empty_bindings.cpp ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(empty-bindings-test PRIVATE shim shadps4 third_party/gcn/include)
target_link_libraries(empty-bindings-test PRIVATE bbgpu)

add_executable(pascal-interp-test EXCLUDE_FROM_ALL ../tests/test_pascal_interpolation.cpp
    ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(pascal-interp-test PRIVATE shim shadps4 third_party/gcn/include)
target_link_libraries(pascal-interp-test PRIVATE bbgpu)

add_executable(amd-inputs-test EXCLUDE_FROM_ALL ../tests/test_amd_inputs.cpp
    ../tests/test_gpu_runtime_stubs.cpp)
target_include_directories(amd-inputs-test PRIVATE shim shadps4 third_party/gcn/include)
target_compile_options(amd-inputs-test PRIVATE -UNDEBUG)
target_link_libraries(amd-inputs-test PRIVATE bbgpu)
add_test(NAME test_amd_inputs COMMAND amd-inputs-test)
add_test(NAME test_amd_simple_inputs COMMAND amd-simple-inputs-test
    "${CMAKE_CURRENT_BINARY_DIR}/amd-simple-inputs.ini")

if (WIN32)
    foreach(renderer_test motion-shader-test scene-resolution-test taa-shader-test camera-motion-test pascal-interp-test amd-inputs-test image-limits-test empty-bindings-test show23-skinning-test)
        target_link_libraries(${renderer_test} PRIVATE onecore)
    endforeach()
endif()

# bbport: FSR 4 benchmark outside the game (tools/fsr4_bench.cpp): ninja -C out/gpu fsr4-bench.
add_executable(upscaler-support-test EXCLUDE_FROM_ALL ../tests/test_upscaler_support.cpp
    shim/bbport_settings.cpp)
target_include_directories(upscaler-support-test PRIVATE shim)
target_compile_options(upscaler-support-test PRIVATE -UNDEBUG)

add_executable(fsr4-bench EXCLUDE_FROM_ALL tools/fsr4_bench.cpp
    shadps4/video_core/renderer_vulkan/fsr411/fsr411.cpp)
target_include_directories(fsr4-bench PRIVATE shadps4/video_core/renderer_vulkan/fsr411)
target_link_libraries(fsr4-bench PRIVATE ffx-vulkan::fsr4-v07-vulkan ffx-vulkan::fsr4-v07-assets Vulkan::Vulkan)

add_executable(surface-fixes-test EXCLUDE_FROM_ALL ../tests/test_surface_fixes.cpp)
target_include_directories(surface-fixes-test PRIVATE shim shadps4)
target_compile_options(surface-fixes-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)

# The save dialog's list: loading, and saving without a free slot. Uses real save folders, a new one for every run.
if (WIN32)
    add_executable(save-review-dialog-test EXCLUDE_FROM_ALL ../tests/test_review_save_dialog.c ../src/runtime_services.c ../src/runtime_savedata.c)
    set_target_properties(save-review-dialog-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    target_compile_options(save-review-dialog-test PRIVATE -UNDEBUG -Wall -Wextra -Werror -Wno-unused-function)
    target_include_directories(save-review-dialog-test PRIVATE .. ../src ../tests)
    target_link_libraries(save-review-dialog-test PRIVATE ws2_32 -pthread)
    add_executable(saved-load-test EXCLUDE_FROM_ALL ../tests/test_saved_load.c ../src/runtime_services.c ../src/runtime_savedata.c)
    set_target_properties(saved-load-test PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    target_compile_options(saved-load-test PRIVATE -UNDEBUG -Wall -Wextra -Werror)
    target_include_directories(saved-load-test PRIVATE .. ../src)
    target_link_libraries(saved-load-test PRIVATE ws2_32 -pthread)
    enable_testing()
    add_test(NAME saved-load-test-folder COMMAND ${CMAKE_COMMAND} -E rm -rf ${CMAKE_CURRENT_BINARY_DIR}/saved-load-test-data)
    add_test(NAME saved-load-test-parents COMMAND ${CMAKE_COMMAND} -E make_directory ${CMAKE_CURRENT_BINARY_DIR}/saved-load-test-data/savedata/1/CUSA35521)
    add_test(NAME saved-load-test COMMAND saved-load-test ${CMAKE_CURRENT_BINARY_DIR}/saved-load-test-data)
    set_tests_properties(saved-load-test-folder PROPERTIES FIXTURES_SETUP saved-load-test-folder)
    set_tests_properties(saved-load-test-parents PROPERTIES FIXTURES_REQUIRED saved-load-test-folder FIXTURES_SETUP saved-load-test-data)
    set_tests_properties(saved-load-test PROPERTIES FIXTURES_REQUIRED saved-load-test-data)
endif()
