// SPDX-License-Identifier: GPL-2.0-or-later
// Local service: a supported game's online services point at a server on this machine.
// The Show 23 part was ported from the show23-pc emulator fork (commits bf0a73ef, 523d2739,
// 6df702d5, 59ec9c34, 9c46fff3); the title table below adds MLB The Show 24.
//
// Off unless the loader is given --local-service-ca <ca.pem> (or --show23-local-ca, which also
// requires Show 23). Then the title metadata, the main executable (size and SHA-256) and the
// preparation record of the boot image must match a build in the table, or the boot stops. The
// game's own trust record is replaced in memory with the local public CA, the build's service
// names resolve to its loopback address, sockets are confined to loopback, and the NP layer
// reports a fixed local account. Nothing is written to disk.
//
// Each title has its own loopback address, so one machine can run a server per title on the
// game's own ports (the games read port 10000 from FRONTEND/SERVERS.XML).

#include "core/local_service.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <span>
#include <string>
#include <utility>
#include <vector>

#ifdef _WIN32
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#else
#include <arpa/inet.h>
#endif

#include <nlohmann/json.hpp>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/x509v3.h>

#include "core/emulator_settings.h"
#include "core/libraries/np/np_manager.h"
#include "core/libraries/system/userservice.h"

namespace {
// An instruction in the main image that faults on a known unresolved script operand (a read
// through a near-null pointer); the guard yields zero in the named register and continues.
struct GuardSite {
    u64 offset;
    u8 modrm; // 8b /r: 0x07 eax <- [rdi], 0x09 ecx <- [rcx], 0x1f ebx <- [rdi]
};

// A fix to one instruction of the verified main image, applied only in local mode. The original
// bytes are checked first; a mismatch stops the boot.
struct CodePatch {
    u64 offset;
    std::string_view original;
    std::string_view replacement; // same length
    const char* reason;
};

struct Build {
    const char* title;
    const char* version;
    const char* label;
    u64 main_size;
    const char* main_sha256; // hex
    // The game's embedded trust record (a PEM block of CA certificates) at this main-image
    // offset; the main eboot sits at image offset 0 in a linked boot image (link_modules.py).
    u64 trust_record;
    std::array<const char*, 2> hosts; // auth host, session host (FRONTEND/SERVERS.XML)
    const char* address;              // this title's loopback address
    u16 game_port;
    u16 web_port;
    std::span<const GuardSite> guards;
    std::span<const CodePatch> patches;
};

constexpr GuardSite Show23Guards[] = {{0xa3d1fb, 0x07}, {0xa3d219, 0x09}, {0xa3d23b, 0x1f}};

using namespace std::string_view_literals;
// Show 24 01.00: the roster cache constructor (0x939f..0x93a05e) leaves its pending online-record
// count at +0xb90 unset, and the Play vs CPU team view waits while it is nonzero (0x93a8f0), so a
// stale value ends in "Challenge Failed" after 31 s. The final 8-byte zero store at +0xb88 becomes a
// 16-byte store of xmm0, which the constructor zeroed just before (vxorps at 0x93a02b), covering
// +0xb88..+0xb97. 01.21 tests its deferred-work queue there instead and needs nothing.
constexpr CodePatch Show24v100Patches[] = {
    {0x93a049, "\x48\xc7\x83\x88\x0b\x00\x00\x00\x00\x00\x00"sv,
     "\xc5\xf8\x11\x83\x88\x0b\x00\x00\x0f\x1f\x00"sv,
     "roster cache: clear the pending online-record count"},
};

constexpr Build Builds[] = {
    {"CUSA35521", "01.00", "MLB The Show 23", 38785273,
     "78858c91ee74e69056c8000cb54d3451b2d738b9b9d3d89c006b704be3ec3aa1", 0x1f38703,
     {"production.mlb.mlbtheshow.net", "production.mlb23.mlbtheshow.net"}, "127.0.0.1", 10000,
     10080, Show23Guards, {}},
    {"CUSA43942", "01.00", "MLB The Show 24", 45843193,
     "7f3bc0f8368e86a6bc2625639df60119f7e5442bd3859630693a362f3ea067d4", 0x20fa6d5,
     {"production.mlb.mlbtheshow.net", "production.mlb24.mlbtheshow.net"}, "127.0.0.24", 10000,
     10080, {}, Show24v100Patches},
    {"CUSA43942", "01.21", "MLB The Show 24", 46209529,
     "c5a832f65a4c4a2bc227a619538b00d7fd75ec13271e7b79b3e7274fb24f1000", 0x2139b75,
     {"production.mlb.mlbtheshow.net", "production.mlb24.mlbtheshow.net"}, "127.0.0.24", 10000,
     10080, {}, {}},
};

constexpr std::string_view Marker = "-----BEGIN CERTIFICATE-----";

std::filesystem::path local_ca;
const char* required_title{}; // --show23-local-ca: CUSA35521 only
std::array<char, INET_ADDRSTRLEN> instance_address{};
u32 instance_address_nbo{};
std::atomic<bool> requested{};
std::atomic<const Build*> selected{};
std::atomic<uintptr_t> local_main{};

[[noreturn]] void Refuse(const char* reason) {
    const Build* build = selected.load();
    const char* label = build ? build->label : "Local service";
    std::fprintf(stderr, "%s: %s\n", label, reason);
    std::printf("%s: %s\n", label, reason);
    std::fflush(stderr);
    std::fflush(stdout);
    std::quick_exit(EXIT_FAILURE);
}

bool HashFile(const std::filesystem::path& path, u64 expected_size, std::string& hex) {
    std::ifstream file(path, std::ios::binary);
    if (!file) {
        return false;
    }
    std::error_code ec;
    if (std::filesystem::file_size(path, ec) != expected_size || ec) {
        return false;
    }
    std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> ctx{EVP_MD_CTX_new(), &EVP_MD_CTX_free};
    if (!ctx || EVP_DigestInit_ex(ctx.get(), EVP_sha256(), nullptr) != 1) {
        return false;
    }
    std::vector<char> block(1 << 20);
    u64 total = 0;
    while (file) {
        file.read(block.data(), block.size());
        const auto got = file.gcount();
        if (got > 0) {
            total += static_cast<u64>(got);
            if (EVP_DigestUpdate(ctx.get(), block.data(), static_cast<size_t>(got)) != 1) {
                return false;
            }
        }
    }
    std::array<u8, 32> digest{};
    unsigned length = 0;
    if (total != expected_size || EVP_DigestFinal_ex(ctx.get(), digest.data(), &length) != 1 ||
        length != digest.size()) {
        return false;
    }
    constexpr char digits[] = "0123456789abcdef";
    hex.clear();
    for (const u8 byte : digest) {
        hex += digits[byte >> 4];
        hex += digits[byte & 15];
    }
    return true;
}

#ifdef _WIN32
// The guard checks the faulting offset in the main image and the exact instruction bytes,
// yields zero and continues (as in the emulator fork).
LONG WINAPI ScriptOperandGuard(EXCEPTION_POINTERS* info) {
    const auto* record = info->ExceptionRecord;
    const uintptr_t base = local_main.load();
    const Build* build = selected.load();
    if (!base || !build || record->ExceptionCode != EXCEPTION_ACCESS_VIOLATION ||
        !info->ContextRecord || record->NumberParameters < 2 ||
        record->ExceptionInformation[0] != 0 || record->ExceptionInformation[1] >= 0x100000) {
        return EXCEPTION_CONTINUE_SEARCH;
    }
    auto& ctx = *info->ContextRecord;
    const u64 offset = ctx.Rip - base;
    u8 operand = 0;
    for (const auto& site : build->guards) {
        if (site.offset == offset) {
            operand = site.modrm;
        }
    }
    u8 instruction[2]{};
    SIZE_T got{};
    if (!operand ||
        !ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<void*>(ctx.Rip), instruction,
                           sizeof(instruction), &got) ||
        got != sizeof(instruction) || instruction[0] != 0x8b || instruction[1] != operand) {
        return EXCEPTION_CONTINUE_SEARCH;
    }
    if (operand == 0x07) {
        ctx.Rax = 0;
    } else if (operand == 0x09) {
        ctx.Rcx = 0;
    } else {
        ctx.Rbx = 0;
    }
    ctx.Rip += sizeof(instruction);
    static std::atomic<unsigned> reported{};
    if (reported.fetch_add(1) < 8) {
        std::printf("Local service: script operand guard at +0x%llx\n",
                    static_cast<unsigned long long>(offset));
    }
    return EXCEPTION_CONTINUE_EXECUTION;
}
#endif
} // namespace

namespace LocalService {
bool LocalRequested() {
    return requested.load();
}
bool LocalActive() {
    return local_main.load() != 0;
}
const char* LocalAddress() {
    const Build* build = selected.load();
    if (build && instance_address[0]) {
        return instance_address.data();
    }
    return build ? build->address : "127.0.0.1";
}
const char* LocalhostAddress() {
    return selected.load() && instance_address[0] ? instance_address.data() : "127.0.0.1";
}
u32 LocalBindAddress() {
    return selected.load() && instance_address[0] ? instance_address_nbo : htonl(INADDR_LOOPBACK);
}
u64 AccountId() {
    static const u64 id = []() -> u64 {
        const char* text = std::getenv("BB_LOCAL_ACCOUNT_ID");
        if (text && *text) {
            char* end = nullptr;
            const unsigned long long value = std::strtoull(text, &end, 10);
            if (end && !*end && value >= 1 && value <= 0x7fffffffffffffffULL) {
                return static_cast<u64>(value);
            }
            std::fprintf(stderr, "BB_LOCAL_ACCOUNT_ID ignored: use a positive decimal number below 2^63\n");
        }
        return LocalAccountId;
    }();
    return id;
}

u16 GamePort() {
    const Build* build = selected.load();
    return build ? build->game_port : 10000;
}
u16 WebPort() {
    const Build* build = selected.load();
    return build ? build->web_port : 10080;
}

bool ResolveLoopback(std::string_view host, u32& address) {
    if (host.ends_with('.')) {
        host.remove_suffix(1);
    }
    if (host.empty() || host.find('\0') != std::string_view::npos) {
        return false;
    }
    std::string name{host};
    std::ranges::transform(name, name.begin(), [](char c) {
        return c >= 'A' && c <= 'Z' ? static_cast<char>(c + ('a' - 'A')) : c;
    });
    const Build* build = selected.load();
    if (name == "localhost") {
        address = LocalBindAddress();
        return true;
    }
    if (build && (name == build->hosts[0] || name == build->hosts[1])) {
        in_addr ip{};
        if (inet_pton(AF_INET, LocalAddress(), &ip) != 1) {
            return false;
        }
        address = ip.s_addr;
        return true;
    }
    in_addr ip{};
    if (inet_pton(AF_INET, name.c_str(), &ip) == 1 && (ntohl(ip.s_addr) >> 24) == 127) {
        address = ip.s_addr;
        return true;
    }
    return false;
}
} // namespace LocalService

extern "C" int local_service_set_address(const char* address) {
    in_addr ip{};
    if (instance_address[0] || !address || inet_pton(AF_INET, address, &ip) != 1 ||
        (ntohl(ip.s_addr) >> 24) != 127 ||
        !inet_ntop(AF_INET, &ip, instance_address.data(), instance_address.size())) {
        return -1;
    }
    instance_address_nbo = ip.s_addr;
    return 0;
}

// title: nullptr for any build in the table, or the one title a legacy option requires.
extern "C" int local_service_request(const char* ca_path, const char* title) {
    std::error_code ec;
    if (!ca_path || !*ca_path || !std::filesystem::is_regular_file(ca_path, ec)) {
        return -1;
    }
    local_ca = std::filesystem::absolute(ca_path, ec);
    if (ec) {
        return -1;
    }
    required_title = title;
    requested = true;
    // No shadNet account session in local mode: no outside server is contacted.
    EmulatorSettings.SetShadNetSessionDisabled(true);
    return 0;
}

namespace Libraries::Np::NpManager {
void LocalServiceLoginSeen();
}
// runtime_services.c user_event returned the LOGIN event to the game.
extern "C" void local_service_login_seen(void) {
    Libraries::Np::NpManager::LocalServiceLoginSeen();
}

extern "C" int local_service_requested(void) {
    return requested.load() ? 1 : 0;
}

// The verified build's trust record offset in the main image (0 before verification).
extern "C" uint64_t local_service_trust_record(void) {
    const Build* build = selected.load();
    return build ? build->trust_record : 0;
}

// Before any library or image is loaded: title metadata, the main executable and the boot
// image's preparation record (written by scripts/prepare.py next to the boot file).
extern "C" void local_service_verify(const char* app0, const char* boot_file, const char* serial,
                                     const char* app_ver) {
    if (!requested) {
        return;
    }
    if (!app0 || !boot_file || !serial || !app_ver) {
        Refuse("local mode needs --app0 with a supported game");
    }
    const Build* build = nullptr;
    for (const auto& candidate : Builds) {
        if (std::strcmp(serial, candidate.title) == 0 &&
            std::strcmp(app_ver, candidate.version) == 0 &&
            (!required_title || std::strcmp(serial, required_title) == 0)) {
            build = &candidate;
        }
    }
    if (!build) {
        std::fprintf(stderr, "Local service: %s %s is not a supported build\n", serial, app_ver);
        Refuse(required_title ? "local mode needs --app0 with CUSA35521 version 01.00"
                              : "this title or version has no local service");
    }
    const std::filesystem::path game{app0};
    std::string digest;
    if (!HashFile(game / "eboot.bin", build->main_size, digest) || digest != build->main_sha256) {
        Refuse("unsupported main executable for this version");
    }
    const auto analysis_path = std::filesystem::path{boot_file}.parent_path() / "analysis.json";
    std::ifstream analysis_file(analysis_path);
    if (!analysis_file) {
        Refuse("the boot image has no analysis.json from prepare.py beside it");
    }
    const auto analysis = nlohmann::json::parse(analysis_file, nullptr, false);
    if (analysis.is_discarded() || !analysis.is_object() ||
        analysis.value("source_sha256", std::string{}) != build->main_sha256 ||
        analysis.value("source_bytes", u64{0}) != build->main_size) {
        Refuse("the boot image was not prepared from this eboot.bin");
    }
    selected = build;
    std::printf("Local service: %s %s executable verified (size and SHA-256)\n", build->title,
                build->version);
}

// After the image is read and relocated, before its pages are protected. bytes_from_record is
// what the segment holding the record maps from the record onward (0 when none does).
extern "C" void local_service_install_trust(unsigned char* image, uint64_t bytes_from_record) {
    if (!requested) {
        return;
    }
#ifdef _WIN32
    constexpr size_t max_record = 64 * 1024;
    const Build* build = selected.load();
    if (!build || !image || !bytes_from_record) {
        Refuse("no verified local trust record is available");
    }
    std::ifstream input(local_ca, std::ios::binary | std::ios::ate);
    const std::streamoff length = input ? static_cast<std::streamoff>(input.tellg()) : -1;
    if (length <= 0 || length >= static_cast<std::streamoff>(max_record)) {
        Refuse("missing or invalid local CA file");
    }
    std::string ca(static_cast<size_t>(length), '\0');
    input.seekg(0);
    if (!input.read(ca.data(), length)) {
        Refuse("could not read the local CA");
    }
    std::unique_ptr<BIO, decltype(&BIO_free)> bio{
        BIO_new_mem_buf(ca.data(), static_cast<int>(ca.size())), &BIO_free};
    std::unique_ptr<X509, decltype(&X509_free)> cert{
        bio ? PEM_read_bio_X509(bio.get(), nullptr, nullptr, nullptr) : nullptr, &X509_free};
    if (!ca.starts_with(Marker) || !cert || X509_check_ca(cert.get()) <= 0) {
        Refuse("local trust file must contain a public CA certificate");
    }
    char trailing{};
    while (BIO_read(bio.get(), &trailing, 1) > 0) {
        if (!std::isspace(static_cast<unsigned char>(trailing))) {
            Refuse("unexpected data after the public CA");
        }
    }
    auto* target = image + build->trust_record;
    const size_t limit = static_cast<size_t>(std::min<u64>(bytes_from_record, max_record));
    std::string original;
    while (original.size() < limit) {
        char block[128];
        SIZE_T got{};
        const size_t count = std::min(sizeof(block), limit - original.size());
        if (!ReadProcessMemory(GetCurrentProcess(), target + original.size(), block, count, &got) ||
            got != count) {
            Refuse("verified trust record cannot be read");
        }
        const auto end = std::find(block, block + count, '\0');
        original.append(block, end);
        if (end != block + count) {
            break;
        }
    }
    if (original.size() == limit || !original.starts_with(Marker) || ca.size() > original.size()) {
        Refuse("public CA does not fit the expected trust record");
    }
    ca.resize(original.size() + 1, '\0');
    SIZE_T written{};
    if (!WriteProcessMemory(GetCurrentProcess(), target, ca.data(), ca.size(), &written) ||
        written != ca.size()) {
        Refuse("could not install the local CA into the verified main image");
    }
    for (const auto& patch : build->patches) {
        if (patch.original.size() != patch.replacement.size() ||
            std::memcmp(image + patch.offset, patch.original.data(), patch.original.size()) != 0) {
            Refuse("an instruction to fix does not match this build");
        }
        if (!WriteProcessMemory(GetCurrentProcess(), image + patch.offset, patch.replacement.data(),
                                patch.replacement.size(), &written) ||
            written != patch.replacement.size()) {
            Refuse("could not apply a fix to the verified main image");
        }
        std::printf("Local service: fix at +0x%llx: %s\n",
                    static_cast<unsigned long long>(patch.offset), patch.reason);
    }
    local_main = reinterpret_cast<uintptr_t>(image);
    if (!build->guards.empty()) {
        AddVectoredExceptionHandler(1, ScriptOperandGuard);
    }
    // The loader's code patches (red zone, CPU features) run before this; if one moved a
    // guarded instruction into a thunk, the guard cannot recognise it there.
    for (const auto& site : build->guards) {
        if (image[site.offset] != 0x8b || image[site.offset + 1] != site.modrm) {
            std::printf("Local service: warning: guarded instruction at +0x%llx was rewritten by "
                        "a loader patch; the script operand guard will not see it\n",
                        static_cast<unsigned long long>(site.offset));
        }
    }
    // The runtime's user service never raises a login event. np_manager tells every state
    // callback, whenever it is registered, that the local user is signed in (run 2: a single
    // event queued here was consumed before the game registered its callback).
    std::printf("Local service: local CA installed in the main image (record %zu bytes); "
                "service hosts resolve to %s:%u/%u\n",
                original.size(), LocalService::LocalAddress(), build->game_port, build->web_port);
    std::fflush(stdout);
#else
    (void)image;
    (void)bytes_from_record;
    Refuse("local mode requires Windows");
#endif
}
