// SPDX-License-Identifier: GPL-2.0-or-later
#include "bbport_settings.h"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <optional>
#include <string>
#include <string_view>

namespace BbSettings {

namespace {

constexpr unsigned Nvidia = 0x10de;
constexpr unsigned Amd = 0x1002;

constexpr struct {
    PresentMode mode;
    const char* key;
    const char* env;
} PresentModes[] = {
    {PresentMailbox, "mailbox", "Mailbox"},
    {PresentFifo, "fifo", "Fifo"},
    {PresentFifoRelaxed, "fifo_relaxed", "FifoRelaxed"},
    {PresentImmediate, nullptr, "Immediate"},
};

// 8 GB cards report a device-local heap slightly under 8 GiB, so the line sits at
// 7.5 GiB to catch only the 6 GB class.
constexpr std::uint64_t GuardMemoryBytes = 7680ULL << 20;
std::optional<int> saved_upscaler;
bool upscaler_override = false;
std::string amd_paths_line;
bool fsr4_guard_applied = false;
std::atomic<bool> fsr4_guard_warning{false};
std::atomic<bool> fsr4_guard_notice{false};

const char* Path() {
    const char* env = std::getenv("BB_CONFIG");
    return env && env[0] ? env : "bbport.ini";
}

bool WriteFsr4Guard() {
    // Update just these two keys together without serializing environment overrides
    // or removing settings and comments written by a newer launcher.
    const std::filesystem::path path = Path();
    std::ifstream input{path, std::ios::binary};
    if (!input) {
        return false;
    }
    std::string contents;
    std::string line;
    while (std::getline(input, line)) {
        const auto key = std::string_view{line}.substr(0, line.find('='));
        if (key != "upscaler" && key != "fsr4_guard_applied") {
            contents += line;
            contents += '\n';
        }
    }
    const bool read_ok = input.eof() && !input.bad();
    input.close();
    if (!read_ok) {
        return false;
    }
    contents += "upscaler=fsr3\nfsr4_guard_applied=1\n";
    auto temp = path;
    temp += ".fsr4-guard-" + std::to_string(
        std::chrono::steady_clock::now().time_since_epoch().count()) + ".tmp";
    std::ofstream output{temp, std::ios::binary};
    output << contents;
    output.close();
    std::error_code error;
    if (output) {
        std::filesystem::rename(temp, path, error);
        if (!error) {
            return true;
        }
    }
    std::filesystem::remove(temp, error);
    return false;
}

float Clamp(float v, float lo, float hi) {
    return std::clamp(v, lo, hi);
}

void Set(Values& v, const std::string& key, const std::string& value) {
    const float f = float(std::atof(value.c_str()));
    const int i = std::atoi(value.c_str());
    if (key == "upscaler") {
        for (int u = 0; u < UpscalerCount; ++u) {
            if (value == UpscalerName(u)) {
                v.upscaler = u;
                saved_upscaler = u;
            }
        }
    } else if (key == "frame_gen") {
        for (int g = 0; g < FrameGenCount; ++g) {
            if (value == FrameGenName(g)) {
                v.frame_gen = g;
            }
        }
    } else if (key == "frame_gen_multiplier") {
        v.frame_gen_multiplier = std::clamp(i, 2, 4);
    } else if (key == "preset") {
        v.preset = std::clamp(i, 0, PresetCount - 1);
    } else if (key == "sharpen") {
        v.sharpen = i != 0;
    } else if (key == "sharpness") {
        v.sharpness = Clamp(f, 0.0f, 2.0f);
    } else if (key == "jitter") {
        v.jitter = i != 0;
    } else if (key == "reactive") {
        v.reactive = i != 0;
    } else if (key == "object_motion") {
        v.object_motion = i != 0;
    } else if (key == "reactive_scale") {
        v.reactive_scale = Clamp(f, 0.0f, 16.0f);
    } else if (key == "reactive_threshold") {
        v.reactive_threshold = Clamp(f, 0.0f, 1.0f);
    } else if (key == "reactive_max") {
        v.reactive_max = Clamp(f, 0.0f, 1.0f);
    } else if (key == "debug_view") {
        // A value saved while the menu still offered it would leave no way to turn it off.
        v.debug_view = DebugViewsAllowed() ? std::clamp(i, 0, DebugViewCount - 1) : int(DebugNone);
    } else if (key == "show_fps") {
        v.show_fps = i != 0;
    } else if (key == "fsr4_guard_applied") {
        fsr4_guard_applied = i != 0;
    } else if (key == "fsr4_auto_exposure") {
        v.fsr4_auto_exposure = i != 0;
    } else if (key == "fsr4_invert_jitter") {
        v.fsr4_invert_jitter = i != 0;
    } else if (key == "model_lod") {
        v.model_lod = std::clamp(i, -2, 2);
    } else if (key == "live_resolution") {
        v.live_resolution = value == "auto" ? -1 : std::clamp(i, 0, 1);
    } else if (key == "present_mode") {
        v.present_mode = PresentAuto;
        for (const auto& mode : PresentModes) {
            if (mode.key && value == mode.key) {
                v.present_mode = mode.mode;
                break;
            }
        }
    } else if (key == "accumulate_runs") {
        v.accumulate_runs = value == "1" ? 1 : value == "0" ? 0 : -1;
    } else if (key == "amd_simple_inputs") {
        v.amd_simple_inputs = value == "1" ? 1 : value == "0" ? 0 : -1;
    } else if (key == "light_spread") {
        v.light_spread = value == "1";
    } else if (key == "output_res") {
        for (int r = 0; r < OutputCount; ++r) {
            if (value == std::to_string(OutputWidths[r]) + "x" + std::to_string(OutputHeights[r])) {
                v.output_res = r;
            }
        }
    } else {
        for (int e = 0; e < EffectCount; ++e) {
            if (key == Effects[e].key) {
                v.effects[e] = i != 0;
            }
        }
    }
}

} // namespace

Values& Get() {
    static Values values;
    return values;
}

void Load() {
    auto& v = Get();
    v.upscaler = UpscalerFsr3;
    v.present_mode = PresentAuto;
    v.accumulate_runs = -1;
    v.amd_simple_inputs = -1;
    v.light_spread = false;
    saved_upscaler.reset();
    upscaler_override = false;
    fsr4_guard_applied = false;
    fsr4_guard_warning = false;
    fsr4_guard_notice = false;
    for (int e = 0; e < EffectCount; ++e) {
        v.effects[e] = Effects[e].default_on;
    }
    amd_paths_line.clear();
    if (std::ifstream file{Path()}) {
        for (std::string text; std::getline(file, text);) {
            if (text.starts_with("amd_paths=")) {
                amd_paths_line = text;
                continue;
            }
            text.erase(text.find_last_not_of(" \t\r\n") + 1);
            const auto eq = text.find('=');
            if (text.empty() || text[0] == '#' || eq == std::string::npos) {
                continue;
            }
            Set(v, text.substr(0, eq), text.substr(eq + 1));
        }
        std::printf("Settings: %s\n", Path());
    }
    // Environment overrides (scripts, A/B tests).
    if (const char* env = std::getenv("BB_UPSCALER")) {
        upscaler_override = true;
        v.upscaler = UpscalerOff;
        for (int u = 0; u < UpscalerCount; ++u) {
            if (std::strcmp(env, UpscalerName(u)) == 0) v.upscaler = u;
        }
    }
    const std::pair<const char*, const char*> env_keys[] = {
        {"BB_FSR_SHARPNESS", "sharpness"},        {"BB_JITTER", "jitter"},
        {"BB_REACTIVE", "reactive"},              {"BB_REACTIVE_SCALE", "reactive_scale"},
        {"BB_REACTIVE_THRESHOLD", "reactive_threshold"}, {"BB_REACTIVE_MAX", "reactive_max"},
        {"BB_UPSCALE_PRESET", "preset"},            {"BB_OBJECT_MOTION", "object_motion"},
        {"BB_FRAME_GEN", "frame_gen"},              {"BB_FRAME_GEN_MULTIPLIER", "frame_gen_multiplier"},
    };
    for (const auto& [env, key] : env_keys) {
        if (const char* value = std::getenv(env)) {
            Set(v, key, value);
        }
    }
    v.startup_preset = v.preset;
    v.startup_upscaler = v.upscaler;
    v.startup_object_motion = v.object_motion;
    for (int e = 0; e < EffectCount; ++e) {
        v.startup_effects[e] = v.effects[e];
    }
    v.startup_model_lod = v.model_lod;
    v.startup_output_res = v.output_res;
    v.startup_present_mode = v.present_mode;
    v.startup_live_resolution = v.live_resolution;
    v.startup_accumulate_runs = v.accumulate_runs;
    v.startup_amd_simple_inputs = v.amd_simple_inputs;
    v.startup_light_spread = v.light_spread;
}

PresentDecision ResolvePresentMode(std::string_view env, PresentMode ini, unsigned supported) {
    PresentMode requested = ini == PresentAuto ? PresentMailbox : ini;
    const char* source = ini == PresentAuto ? "default" : "bbport.ini";
    for (const auto& mode : PresentModes) {
        if (env == mode.env) {
            requested = mode.mode;
            source = "BB_PRESENT_MODE";
            break;
        }
    }
    // An unavailable explicit request follows the automatic order. Vulkan guarantees FIFO.
    for (auto mode : {requested, PresentMailbox, PresentFifoRelaxed}) {
        if (supported & mode) {
            return {requested, mode, source};
        }
    }
    return {requested, PresentFifo, source};
}

AccumulateDecision ResolveAccumulateRuns(unsigned vendor, int ini, std::string_view env) {
    // Keep temporary environment overrides out of the file when the menu saves.
    if (env == "1" || env == "0") {
        return {env == "1", "BB_ACCUMULATE_RUNS"};
    }
    if (ini == 1 || ini == 0) {
        return {ini == 1, "bbport.ini"};
    }
    return {vendor == Nvidia, "default"};
}

SimpleInputsDecision ResolveSimpleInputs(unsigned vendor, int ini, std::string_view env) {
    // Tests can take this way on any card; the saved choice is for AMD cards only.
    if (env == "1") {
        return {true, "BB_FORCE_PASCAL_INTERP"};
    }
    if (vendor == Amd && (ini == 1 || ini == 0)) {
        return {ini == 1, "bbport.ini"};
    }
    return {false, "default"};
}

AmdPaths ResolveAmdPaths(unsigned vendor, std::string_view env, bool khr_available,
                         bool force_simple) {
    AmdPaths paths;
    std::string_view list = env;
    if (list.empty() && !amd_paths_line.empty()) {
        list = std::string_view{amd_paths_line}.substr(sizeof("amd_paths=") - 1);
        if (vendor != 0x1002 && list.find_first_not_of(" \t\r") != list.npos) {
            paths.log = "amd_paths ignored on non-AMD GPU";
            return paths;
        }
    }
    // Test build: without a line, AMD cards take the two repairs. The menu's box still means simple inputs for all.
    if (vendor == Amd && list.empty()) list = "inputs-mixed,inputs-centroid";
    while (!list.empty()) {
        const auto comma = list.find(',');
        auto word = list.substr(0, comma);
        list.remove_prefix(comma == list.npos ? list.size() : comma + 1);
        const auto first = word.find_first_not_of(" \t\r");
        if (first == word.npos) continue;
        word = word.substr(first, word.find_last_not_of(" \t\r") - first + 1);
        if (word == "inputs-simple") paths.inputs_simple = true;
        else if (word == "inputs-mixed") paths.inputs_mixed = true;
        else if (word == "inputs-centroid") paths.inputs_centroid = true;
        else if (word == "inputs-khr") paths.inputs_khr = true;
        else if (word == "inputs-rtx") paths.inputs_rtx = true;
        else if (word == "minmax") paths.minmax = true;
        else if (word == "cube") paths.cube = true;
        else if (word == "lod") paths.lod = true;
        else if (word == "mixed") paths.mixed = true;
        else if (word == "as-nvidia") paths.as_nvidia = true;
        else paths.log += " unknown: " + std::string{word};
    }
    if (paths.inputs_mixed) paths.log += " inputs-mixed";
    if (paths.inputs_centroid) paths.log += " inputs-centroid";
    if (paths.inputs_simple || force_simple) {
        paths.inputs_mixed = false;
        paths.inputs_centroid = false;
        paths.inputs_khr = paths.inputs_rtx = false;
    } else if (paths.inputs_khr || paths.inputs_rtx) {
        if (!khr_available) {
            paths.log += " KHR barycentrics unavailable, keeping default inputs";
        }
        paths.inputs_rtx &= khr_available;
        paths.inputs_khr = khr_available && !paths.inputs_rtx;
    }
    return paths;
}

bool NeedsFsr4Guard(unsigned vendor, std::string_view device_name, bool accelerated_int8,
                    std::uint64_t device_local_bytes) {
    if (device_local_bytes && device_local_bytes < GuardMemoryBytes) {
        return true;
    }
    if (vendor == Nvidia) {
        // GeForce GTX (including Pascal and GTX Turing) may report accelerated DP4A,
        // but lack the RTX matrix hardware. RTX names identify that hardware even
        // when the Vulkan driver doesn't advertise the packed-dot acceleration bit.
        if (device_name.find("GTX") != device_name.npos ||
            device_name.find("GeForce GT ") != device_name.npos) {
            return true;
        }
        if (device_name.find("RTX") != device_name.npos) {
            return false;
        }
    }
    return !accelerated_int8;
}

void ConfigureFsr4Guard(unsigned vendor, std::string_view device_name, bool accelerated_int8,
                        std::uint64_t device_local_bytes, bool fsr4_supported,
                        bool fsr411_supported) {
    Get().nvidia_gpu = vendor == Nvidia;
    Get().amd_gpu = vendor == Amd;
    const bool slow = NeedsFsr4Guard(vendor, device_name, accelerated_int8, device_local_bytes);
    std::printf("GPU memory: %llu MiB device-local (FSR 4 guard: %s)\n",
                static_cast<unsigned long long>(device_local_bytes >> 20), slow ? "on" : "off");
    fsr4_guard_warning = slow && (fsr4_supported || fsr411_supported);
    const bool supported_choice = (saved_upscaler == UpscalerFsr4 && fsr4_supported) ||
                                  (saved_upscaler == UpscalerFsr411 && fsr411_supported);
    if (!slow || !supported_choice || fsr4_guard_applied) {
        return;
    }
    if (!upscaler_override) {
        Get().upscaler = UpscalerFsr3;
    }
    fsr4_guard_applied = true;
    fsr4_guard_notice = true;
    if (WriteFsr4Guard()) {
        std::printf("Upscaler: %s\n", Fsr4GuardNotice());
    } else {
        std::printf("Upscaler: %s (could not save the change to %s)\n",
                    Fsr4GuardNotice(), Path());
    }
}

const char* Fsr4GuardWarning() {
    return fsr4_guard_warning.load(std::memory_order_relaxed)
               ? "FSR 4 is very heavy on this graphics card; FSR 3.1 or Off is recommended"
               : nullptr;
}

const char* Fsr4GuardNotice() {
    return fsr4_guard_notice.load(std::memory_order_relaxed)
               ? "The saved FSR 4 preference changed to FSR 3.1. You can select FSR 4 again."
               : nullptr;
}

void ConfigureUpscalerSupport(bool fsr4, bool fsr411) {
    auto& v = Get();
    v.fsr4_supported = fsr4;
    v.fsr411_supported = fsr4 && fsr411;
    const int requested = v.upscaler;
    if ((requested == UpscalerFsr4 && !v.fsr4_supported) ||
        (requested == UpscalerFsr411 && !v.fsr411_supported)) {
        v.fsr4_problem = "GPU does not support the selected FSR 4 shaders; using FSR 3.1";
        std::printf("Upscaler: %s unsupported on this GPU; falling back to FSR 3.1 before the first frame\n",
                    UpscalerName(requested));
        v.upscaler = UpscalerFsr3;
    }
}

void ConfigureDlssSupport(bool available, const char* problem) {
    auto& v = Get();
    v.dlss_supported = available;
    static std::string kept;
    kept = problem ? problem : "";
    v.dlss_problem = available || kept.empty() ? nullptr : kept.c_str();
    if (v.upscaler == UpscalerDlss && !available) {
        std::printf("Upscaler: DLSS unavailable (%s); falling back to FSR 3.1\n",
                    kept.empty() ? "bbport_dlss.dll or nvngx_dlss.dll missing" : kept.c_str());
        v.upscaler = UpscalerFsr3;
    }
}

void ConfigureXessSupport(bool available, const char* problem) {
    auto& v = Get();
    v.xess_supported = available;
    static std::string kept;
    kept = problem ? problem : "";
    v.xess_problem = available || kept.empty() ? nullptr : kept.c_str();
    if (v.upscaler == UpscalerXess && !available) {
        std::printf("Upscaler: XeSS unavailable (%s); falling back to FSR 3.1\n",
                    kept.empty() ? "libxess.dll missing" : kept.c_str());
        v.upscaler = UpscalerFsr3;
    }
}

bool FixedRenderSession() {
    const char* size = std::getenv("BB_RENDER_RES");
    return size && size[0];
}

int RenderPreset() {
    const auto& v = Get();
    return FixedRenderSession() ? v.startup_preset :
        v.upscaler == UpscalerTaa ? NativeAA : v.preset.load();
}

bool ResolutionNeedsRestart() {
    const auto& v = Get();
    // TAA needs the live path (native guest targets): run.sh selects it on restart.
    return FixedRenderSession() &&
        (v.preset != v.startup_preset || v.output_res != v.startup_output_res ||
         (v.upscaler == UpscalerOff) != (v.startup_upscaler == UpscalerOff) ||
         (v.upscaler == UpscalerTaa) != (v.startup_upscaler == UpscalerTaa));
}

bool DebugViewsAllowed() {
    static const bool allowed = [] {
        const char* env = std::getenv("BB_DEBUG_VIEWS");
        return env && env[0] == '1' && !env[1];
    }();
    return allowed;
}

void Save() {
    const auto& v = Get();
    FILE* file = std::fopen(Path(), "w");
    if (!file) {
        std::printf("Settings: cannot write %s\n", Path());
        return;
    }
    std::fprintf(file,
                 "# bbport settings (in-game menu: Insert / L3+R3)\n"
                 "upscaler=%s\npreset=%d\nsharpen=%d\nsharpness=%.2f\njitter=%d\n"
                 "reactive=%d\nobject_motion=%d\nreactive_scale=%.2f\nreactive_threshold=%.2f\nreactive_max=%.2f\n"
                 "debug_view=%d\nshow_fps=%d\nfsr4_auto_exposure=%d\nfsr4_invert_jitter=%d\n",
                 UpscalerName(v.upscaler), v.preset.load(), int(v.sharpen.load()),
                 v.sharpness.load(), int(v.jitter.load()), int(v.reactive.load()),
                 int(v.object_motion.load()),
                 v.reactive_scale.load(), v.reactive_threshold.load(), v.reactive_max.load(),
                 v.debug_view.load(), int(v.show_fps.load()),
                 int(v.fsr4_auto_exposure.load()), int(v.fsr4_invert_jitter.load()));
    // Read by patches.py at start.
    for (int e = 0; e < EffectCount; ++e) {
        std::fprintf(file, "%s=%d\n", Effects[e].key, int(v.effects[e].load()));
    }
    std::fprintf(file, "model_lod=%d\noutput_res=%dx%d\n", v.model_lod.load(),
                 OutputWidths[v.output_res], OutputHeights[v.output_res]);
    std::fprintf(file, "frame_gen=%s\nframe_gen_multiplier=%d\n", FrameGenName(v.frame_gen),
                 v.frame_gen_multiplier.load());
    if (fsr4_guard_applied) {
        std::fputs("fsr4_guard_applied=1\n", file);
    }
    // Read by run.sh at start.
    if (!amd_paths_line.empty()) {
        std::fprintf(file, "%s\n", amd_paths_line.c_str());
    }
    std::fprintf(file, "live_resolution=%s\n", v.live_resolution < 0 ? "auto"
                                                  : v.live_resolution ? "1" : "0");
    const auto present = v.present_mode.load();
    const char* present_key = "auto";
    for (const auto& mode : PresentModes) {
        if (mode.key && mode.mode == present) {
            present_key = mode.key;
            break;
        }
    }
    std::fprintf(file, "present_mode=%s\n", present_key);
    const int runs = v.accumulate_runs;
    std::fprintf(file, "accumulate_runs=%s\n", runs == 1 ? "1" : runs == 0 ? "0" : "auto");
    const int inputs = v.amd_simple_inputs;
    std::fprintf(file, "amd_simple_inputs=%s\n", inputs == 1 ? "1" : inputs == 0 ? "0" : "auto");
    std::fprintf(file, "light_spread=%d\n", int(v.light_spread.load()));
    std::fclose(file);
}

float PresetScale(int preset) {
    static constexpr float scales[PresetCount] = {1.0f, 1.5f, 1.7f, 2.0f, 3.0f};
    return scales[std::clamp(preset, 0, PresetCount - 1)];
}

const char* PresetName(int preset) {
    static constexpr const char* names[PresetCount] = {"Native AA", "Quality", "Balanced",
                                                       "Performance", "Ultra Performance"};
    return names[std::clamp(preset, 0, PresetCount - 1)];
}

const char* UpscalerName(int upscaler) {
    static constexpr const char* names[UpscalerCount] = {"off", "fsr3", "fsr4", "fsr411", "taa", "dlss", "xess"};
    return names[std::clamp(upscaler, 0, UpscalerCount - 1)];
}

const char* FrameGenName(int frame_gen) {
    static constexpr const char* names[FrameGenCount] = {"off", "fsr3", "dlss"};
    return names[std::clamp(frame_gen, 0, FrameGenCount - 1)];
}

bool FsrDriverValidated(unsigned driver_id) {
    static constexpr unsigned validated[] = {0}; // VkDriverId values; 0 is no driver
    for (const unsigned id : validated) {
        if (id != 0 && id == driver_id) return true;
    }
    return false;
}

} // namespace BbSettings
