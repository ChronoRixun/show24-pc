// SPDX-License-Identifier: GPL-2.0-or-later
// bbport: tells a whole shader cache file from a damaged one. A power cut or a frozen PC can leave a file of the right
// name with zeros or half of its content. The metadata holds native code that is run as it is, and the SPIR-V goes to
// the graphics driver, so neither may be used unchecked.
//
// New files end with a seal. Engines without this check read past it, and files without a seal (from those engines)
// stay valid: they are only checked for their structure.
#pragma once

#include <cstddef>
#include <cstring>
#include <span>
#include <vector>
#include <xxhash.h>
#include "common/types.h"

namespace CacheCheck {

struct Sum {
    u64 bytes{};
    u64 hash{};
    bool operator==(const Sum&) const = default;
};

inline Sum SumOf(const void* data, size_t bytes) {
    return {bytes, bytes ? XXH3_64bits(data, bytes) : 0};
}

struct Seal {
    static constexpr u32 Magic = 0x4C534242; // "BBSL"
    static constexpr u32 Version = 1;
    u32 magic{Magic};
    u32 version{Version};
    Sum content; ///< the file without its seal
    Sum binary;  ///< metadata only: the SPIR-V file that belongs to it; bytes 0 = not known
    u64 self{};  ///< of the values above

    [[nodiscard]] u64 SelfHash() const {
        return XXH3_64bits(this, offsetof(Seal, self));
    }
};
static_assert(sizeof(Seal) == 48);

/// Metadata names its permutation at the front. Sealed metadata carries it with this mark, so a file whose end was lost
/// is not taken for an old one. Engines without the check read the field and do not use it.
constexpr u64 SealedMark = 0x5EA1ED0FCAC4E001ull;

inline void AddSeal(std::vector<u8>& blob, const Sum& binary = {}) {
    Seal seal{.content = SumOf(blob.data(), blob.size()), .binary = binary};
    seal.self = seal.SelfHash();
    const auto* bytes = reinterpret_cast<const u8*>(&seal);
    blob.insert(blob.end(), bytes, bytes + sizeof(seal));
}

/// Newer: sealed by a later engine in a way this one does not know. Not used, and not removed.
enum class Found { Sealed, Unsealed, Damaged, Newer };

/// Checks the seal and takes it off. Unsealed leaves the blob as it is.
inline Found TakeSeal(std::vector<u8>& blob, Seal& seal) {
    if (blob.size() < sizeof(Seal)) {
        return Found::Unsealed;
    }
    const size_t content = blob.size() - sizeof(Seal);
    std::memcpy(&seal, blob.data() + content, sizeof(seal));
    if (seal.magic != Seal::Magic) {
        seal = {};
        return Found::Unsealed;
    }
    if (seal.version > Seal::Version && seal.version < 1000) {
        seal = {};
        return Found::Newer;
    }
    if (seal.version != Seal::Version || seal.self != seal.SelfHash() ||
        seal.content != SumOf(blob.data(), content)) {
        seal = {};
        return Found::Damaged;
    }
    blob.resize(content);
    return Found::Sealed;
}

/// The header and a chain of instructions that ends exactly at the end, with the end of a function: cut off or partly
/// zeroed SPIR-V fails. The chain alone let 22 % of random cuts of real files through, with its last link none of
/// 43,620. It does not find a wrong value inside an instruction; the sum does.
inline bool SpirvComplete(std::span<const u32> words) {
    constexpr size_t Header = 5;
    constexpr u32 FunctionEnd = (1u << 16) | 56;
    if (words.size() <= Header || words[0] != 0x07230203u) {
        return false;
    }
    size_t at = Header, last = Header;
    while (at < words.size()) {
        const size_t length = words[at] >> 16;
        if (length == 0 || length > words.size() - at) {
            return false;
        }
        last = at;
        at += length;
    }
    return words[last] == FunctionEnd;
}

/// The graphics driver's own cache is handed over as it was stored, so its sum lies in a small file beside it. That file
/// names the stored content and the one before it: it is renamed into place first, and a power cut between the two
/// renames leaves a pair that still matches. Nothing is known without that file, or if the cache is the newer of the two:
/// an engine without the check wrote it since (the player went back a version and forward again).
struct DriverSums {
    static constexpr u32 Magic = 0x44534242; // "BBSD"
    u32 magic{Magic};
    u32 version{1};
    Sum current;
    Sum previous;

    [[nodiscard]] bool Known() const {
        return magic == Magic && version == 1;
    }
    [[nodiscard]] bool Matches(const Sum& sum) const {
        return sum == current || (previous.bytes && sum == previous);
    }
};
static_assert(sizeof(DriverSums) == 40);

} // namespace CacheCheck
