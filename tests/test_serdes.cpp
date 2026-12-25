// A damaged shader cache file must be reported to its reader. It used to end the game, at every start.
// Uses only what the engine had before, so the same test shows the old behaviour (exit code 23).
#undef NDEBUG
#include <cassert>
#include <concepts>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>
#include "common/serdes.h"

namespace {
struct Values {
    u32 number{};
    std::string bits;
    std::vector<u64> list;
    u32 last{};
};

std::vector<u8> Written() {
    Serialization::Archive ar;
    Serialization::Writer out{ar};
    out.Write(u32{7});
    out.Write(std::string{"0101"});
    out.Write(std::vector<u64>{1, 2, 3});
    out.Write(u32{9});
    return ar.TakeOff();
}

bool IsWhole(std::vector<u8> blob, Values& in) {
    Serialization::Archive ar{std::move(blob)};
    Serialization::Reader reader{ar};
    reader.Read(in.number);
    reader.Read(in.bits);
    reader.Read(in.list);
    reader.Read(in.last);
#ifdef BB_OLD_SERDES
    return true; // it had no way to say no
#else
    return !ar.Failed() && ar.IsEoS();
#endif
}
} // namespace

int main() {
    const auto good = Written();
    Values values;
    assert(IsWhole(good, values));
    assert(values.number == 7 && values.bits == "0101" && values.list.size() == 3 && values.last == 9);

    // Cut off anywhere.
    for (size_t length = 0; length < good.size(); ++length) {
        Values cut;
        assert(!IsWhole({good.begin(), good.begin() + length}, cut));
    }
    // Length fields with nonsense: no huge allocation, no exception, no endless loop.
    for (const size_t at : {size_t{4}, size_t{4 + 8 + 4}}) {
        for (const u64 length : {u64{1} << 20, u64{1} << 31, u64{1} << 40, ~u64{0}}) {
            auto bad = good;
            std::memcpy(bad.data() + at, &length, sizeof(length));
            Values wrong;
            assert(!IsWhole(bad, wrong));
        }
    }
    std::puts("serdes: all checks passed");
    return 0;
}
