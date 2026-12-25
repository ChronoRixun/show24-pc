// Which shader cache files count as whole (video_core/cache_check.h).
#undef NDEBUG
#include <cassert>
#include <concepts>
#include <cstdio>
#include <cstring>
#include <vector>
#include "common/serdes.h"
#include "video_core/cache_check.h"

using namespace CacheCheck;

int main() {
    std::vector<u8> content(300);
    for (size_t i = 0; i < content.size(); ++i) {
        content[i] = u8(i * 7 + 1);
    }
    const Sum binary = SumOf("shader", 6);
    auto sealed = content;
    AddSeal(sealed, binary);
    assert(sealed.size() == content.size() + sizeof(Seal));
    // An engine without the check reads the front and never sees the seal.
    assert(!std::memcmp(sealed.data(), content.data(), content.size()));

    Seal seal;
    auto blob = sealed;
    assert(TakeSeal(blob, seal) == Found::Sealed && blob == content && seal.binary == binary);

    // Files from engines without a seal stay valid and unchanged.
    blob = content;
    assert(TakeSeal(blob, seal) == Found::Unsealed && blob == content && seal.binary.bytes == 0);
    blob.clear();
    assert(TakeSeal(blob, seal) == Found::Unsealed);

    // One wrong byte: never "sealed". In the seal's own magic it looks unsealed; then the bytes left behind the last
    // value (a key) or the mark at the front (metadata) give it away.
    for (size_t i = 0; i < sealed.size(); ++i) {
        blob = sealed;
        blob[i] ^= 0x10;
        const auto found = TakeSeal(blob, seal);
        assert(found != Found::Sealed && (found != Found::Newer || i / sizeof(u32) == (sealed.size() - 44) / sizeof(u32)));
        if (found == Found::Unsealed) {
            assert(blob.size() > content.size());
        }
    }
    // Cut off, or zeros instead of the rest.
    for (size_t length = 0; length < sealed.size(); ++length) {
        blob.assign(sealed.begin(), sealed.begin() + length);
        assert(TakeSeal(blob, seal) != Found::Sealed);
        blob = sealed;
        std::memset(blob.data() + length, 0, blob.size() - length);
        const bool changed = blob != sealed;
        assert(TakeSeal(blob, seal) != Found::Sealed || !changed);
    }

    // A later engine's seal: neither used nor removed.
    blob = sealed;
    blob[blob.size() - sizeof(Seal) + offsetof(Seal, version)] = 2;
    assert(TakeSeal(blob, seal) == Found::Newer && blob.size() == sealed.size());

    // SPIR-V: header, then instructions of 2, 4 and 5 words, and the end of the function.
    const std::vector<u32> spirv{0x07230203, 0x10600, 0, 9, 0, (2u << 16) | 17, 1, (4u << 16) | 71, 3, 4, 5,
                                 (5u << 16) | 54, 6, 7, 0, 8, (1u << 16) | 56};
    assert(SpirvComplete(spirv));
    for (size_t length = 0; length < spirv.size(); ++length) {
        assert(!SpirvComplete({spirv.data(), length})); // also between two instructions
        auto zeroed = spirv;
        std::fill(zeroed.begin() + length, zeroed.end(), 0);
        assert(!SpirvComplete(zeroed));
    }

    // The driver's cache: at every point of a save the pair on the drive matches.
    const Sum before = SumOf("old", 3), after = SumOf("newer", 5);
    const DriverSums sums{.current = after, .previous = before};
    assert(sums.Known() && sums.Matches(before) && sums.Matches(after) && !sums.Matches(SumOf("broken", 6)));
    const DriverSums first{.current = after, .previous = {}};
    assert(first.Matches(after) && !first.Matches(Sum{}));
    std::puts("cache check: all checks passed");
    return 0;
}
