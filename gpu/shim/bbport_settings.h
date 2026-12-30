// SPDX-License-Identifier: GPL-2.0-or-later
// bbport: user settings changed at run time from the in-game menu (bbport_overlay.h) and kept
// in bbport.ini (BB_CONFIG overrides the path). Environment variables override the file at
// start. Readers load the atomics every frame; writers are the menu and Load().

#pragma once

#include <atomic>
#include <cstdint>
#include <string>
#include <string_view>

namespace BbSettings {

enum Upscaler : int { UpscalerOff = 0, UpscalerFsr3 = 1, UpscalerFsr4 = 2, UpscalerFsr411 = 3,
                      UpscalerTaa = 4, UpscalerDlss = 5, UpscalerXess = 6, UpscalerCount };
/// FSR 4 v07 or FSR 4.1.1: the same inputs, settings and placement in the frame.
inline bool IsFsr4(int upscaler) {
    return upscaler == UpscalerFsr4 || upscaler == UpscalerFsr411;
}
enum Preset : int { NativeAA = 0, Quality, Balanced, Performance, UltraPerformance, PresetCount };
/// Frame generation (vk_frame_generation.h): frames generated between two of the game's.
enum FrameGen : int { FrameGenOff = 0, FrameGenFsr3 = 1, FrameGenDlss = 2, FrameGenCount };
enum DebugView : int { DebugNone = 0, DebugReactive = 1, DebugMotion = 2, DebugViewCount };

/// Concrete modes double as bits in the surface's supported set. Immediate is env-only.
enum PresentMode : unsigned {
    PresentAuto = 0, PresentMailbox = 1, PresentFifo = 2, PresentFifoRelaxed = 4, PresentImmediate = 8
};
struct PresentDecision {
    PresentMode requested;
    PresentMode selected;
    const char* source;
};
PresentDecision ResolvePresentMode(std::string_view env, PresentMode ini, unsigned supported);

/// Game effects switched by the community patches at start (patches.py EFFECTS): ini key,
/// menu label, default (the game's own behaviour).
struct Effect {
    const char* key;
    const char* label;
    bool default_on;
};
inline constexpr Effect Effects[] = {
    {"effect_chromatic_aberration", "Chromatic aberration", true},
    {"effect_dof", "Depth of field (DoF)", true},
    {"effect_motion_blur", "Motion blur", true},
    {"effect_ssao", "Ambient occlusion (SSAO)", true},
    {"effect_game_aa", "Game's own anti-aliasing", true},
    {"effect_dynamic_shadows", "Dynamic light shadows", true},
    {"effect_ssr", "SSR reflections (not in the original)", false},
    {"skip_intro", "Skip intro videos", false},
    {"debug_camera", "Free camera (Cross + L3)", false},
    {"debug_menu", "Debug menu (needs font files)", false},
    {"cheat_no_death", "Cheat: no death (never below 1 HP)", false},
    {"cheat_stealth", "Cheat: enemies don't see you", false},
    {"cheat_silent", "Cheat: enemies don't hear you", false},
    {"cheat_rally_no_decay", "Cheat: Rally doesn't decay", false},
    {"cheat_enemy_control", "Cheat: control an enemy (R3 / L3)", false},
    {"tweak_no_rally", "No Rally (HP regain)", false},
    {"tweak_camera_distance", "Camera further away", false},
    {"tweak_no_camera_rotation", "No camera auto-rotation", false},
    {"tweak_easy_run", "Run with less stick tilt", false},
    {"tweak_ragdoll", "Dark Souls-style ragdolls", false},
};
inline constexpr int EffectCount = int(sizeof(Effects) / sizeof(Effects[0]));
/// Live output resolutions: the upscaler's output and the UI host targets.
inline constexpr int OutputWidths[] = {1280, 1920, 2560, 3840};
inline constexpr int OutputHeights[] = {720, 1080, 1440, 2160};
inline constexpr int OutputCount = 4;
inline constexpr int OutputDefault = 1; ///< 1920x1080, the game's own size

struct Values {
    std::atomic<int> upscaler{UpscalerFsr3};
    std::atomic<int> preset{NativeAA};
    std::atomic<bool> sharpen{true};
    std::atomic<float> sharpness{0.3f};
    std::atomic<bool> jitter{true};
    std::atomic<bool> reactive{false};
    std::atomic<bool> object_motion{true};
    std::atomic<float> reactive_scale{1.0f};
    std::atomic<float> reactive_threshold{0.2f};
    std::atomic<float> reactive_max{0.9f};
    std::atomic<int> debug_view{DebugNone};
    std::atomic<bool> show_fps{false};
    // FSR 4 checks (menu): the provider's auto exposure, the jitter sign it is given.
    std::atomic<bool> fsr4_auto_exposure{true};
    std::atomic<bool> fsr4_invert_jitter{false};
    std::atomic<int> active_render_width{1920}, active_render_height{1080};
    /// Applied at start (patches.py); the menu shows when a restart is needed.
    std::atomic<bool> effects[EffectCount]{};
    std::atomic<int> model_lod{0}; ///< -2 highest .. 2 lowest, 0 the game's
    std::atomic<int> output_res{OutputDefault}; ///< index into OutputWidths
    std::atomic<PresentMode> present_mode{PresentAuto};
    std::atomic<unsigned> supported_present_modes{0};
    /// Live resolution and preset changes (run.sh): 0 off by default (startup patch, fastest
    /// on the Steam Deck and older GPUs), -1 auto (strong discrete GPUs), 1 on. On restart.
    std::atomic<int> live_resolution{0};
    /// Skip barriers between accumulating dispatches: -1 auto, 1 on, 0 off (ini only).
    std::atomic<int> accumulate_runs{-1};
    std::atomic<bool> nvidia_gpu{false};
    std::atomic<bool> amd_gpu{false};
    /// AMD: let the card interpolate pixel inputs itself (the GTX 10 way) instead of reading
    /// each vertex: -1 auto (off), 1 on, 0 off. No effect on other cards. On restart.
    std::atomic<int> amd_simple_inputs{-1};
    /// Show 24: prepare the stadium light step by step (src/runtime_light_spread.c). On restart.
    std::atomic<bool> light_spread{false};
    /// Set by the renderer. Whether this game and start give the upscaler and frame generation what they need,
    /// and whether the last frame really went through the upscaler: the settings alone say neither.
    std::atomic<bool> upscaler_usable{false}, upscaler_running{false}, frame_gen_usable{false};
    /// Why FSR 4 cannot run (assets, device features), or null. Set by the renderer.
    std::atomic<const char*> fsr4_problem{nullptr};
    std::atomic<bool> fsr4_supported{false}, fsr411_supported{false};
    /// DLSS (bbport_dlss.dll, NVIDIA RTX) is ready, or why not (null before the device exists).
    std::atomic<bool> dlss_supported{false};
    std::atomic<const char*> dlss_problem{nullptr};
    /// Intel XeSS (libxess.dll) is ready, or why not (null before the device exists).
    std::atomic<bool> xess_supported{false};
    std::atomic<const char*> xess_problem{nullptr};
    /// Frame generation: provider and output frames per game frame (2 = one generated frame,
    /// up to 4 with DLSS on RTX 50). dlssg_max_multiplier: 1 without DLSS Frame Generation.
    std::atomic<int> frame_gen{FrameGenOff};
    std::atomic<int> frame_gen_multiplier{2};
    std::atomic<int> dlssg_max_multiplier{1};
    std::atomic<const char*> frame_gen_problem{nullptr};

    /// Startup settings for the explicit BB_RENDER_RES compatibility patch only.
    int startup_preset = NativeAA;
    int startup_upscaler = UpscalerFsr3;
    bool startup_object_motion = true;
    bool startup_effects[EffectCount]{};
    int startup_model_lod = 0;
    int startup_output_res = OutputDefault;
    PresentMode startup_present_mode = PresentAuto;
    int startup_live_resolution = 0;
    int startup_accumulate_runs = -1;
    int startup_amd_simple_inputs = -1;
    bool startup_light_spread = false;
};

Values& Get();

/// Reads the file, then the environment overrides. Called once at start.
void Load();
struct AccumulateDecision {
    bool enabled;
    const char* source;
};
AccumulateDecision ResolveAccumulateRuns(unsigned vendor, int ini, std::string_view env);
struct SimpleInputsDecision {
    bool enabled;
    const char* source;
};
/// Leave out both per-vertex fragment input extensions? The environment counts on every card.
SimpleInputsDecision ResolveSimpleInputs(unsigned vendor, int ini, std::string_view env);
struct AmdPaths {
    bool inputs_khr{};
    bool inputs_rtx{};
    bool inputs_simple{};
    bool inputs_mixed{};
    bool inputs_centroid{};
    bool minmax{};
    bool cube{};
    bool lod{};
    bool mixed{};
    bool as_nvidia{};
    std::string log;
};
/// Startup diagnostics. An empty environment value uses the saved line.
AmdPaths ResolveAmdPaths(unsigned vendor, std::string_view env, bool khr_available,
                         bool force_simple = false);
bool NeedsFsr4Guard(unsigned vendor, std::string_view device_name, bool accelerated_int8,
                    std::uint64_t device_local_bytes);
void ConfigureFsr4Guard(unsigned vendor, std::string_view device_name, bool accelerated_int8,
                        std::uint64_t device_local_bytes, bool fsr4_supported,
                        bool fsr411_supported);
const char* Fsr4GuardWarning();
const char* Fsr4GuardNotice();
/// Checks the loaded choice before the first frame; unsupported FSR 4 uses FSR 3.1.
void ConfigureUpscalerSupport(bool fsr4, bool fsr411);
/// After device creation: DLSS availability; a DLSS setting falls back to FSR 3.1 without it.
void ConfigureDlssSupport(bool available, const char* problem);
/// Same for Intel XeSS (libxess.dll).
void ConfigureXessSupport(bool available, const char* problem);
/// Startup-patched scene dimensions cannot change until run.sh prepares a new image.
bool FixedRenderSession();
/// The two debug pictures (reactive mask, motion vectors): only with BB_DEBUG_VIEWS=1.
bool DebugViewsAllowed();
int RenderPreset();
bool ResolutionNeedsRestart();
/// Writes the file (menu changes).
void Save();

/// Render resolution divisor of a preset (1.0 native, 1.5 quality, ...).
float PresetScale(int preset);
const char* PresetName(int preset);
const char* UpscalerName(int upscaler);
const char* FrameGenName(int frame_gen);

/// Whether FSR 3.1 has been seen rendering correctly on this driver (a VkDriverId value).
/// Nothing is on the list yet, so every driver gets the warning: on RADV PHOENIX (Mesa
/// 26.2.0-devel, Legion Go, 2026-10-18) FSR 3.1 turned gameplay into noise with nothing in
/// the log. Add a driver here once a play test on it has been looked at.
bool FsrDriverValidated(unsigned driver_id);

} // namespace BbSettings
