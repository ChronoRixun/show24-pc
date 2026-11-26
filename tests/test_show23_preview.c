#include "runtime.h"
#include "show23_preview.h"

#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define FRONTEND "PS4/UI/FRONTEND/FRONTEND.PS4"
#define QUERY_OFFSET 0x360a25

static const char original_query[] =
    "[ONLINE.DATA_P.rewards.reward[ONLINE.IDXStash.VALUE].item.item_exclusives]";
static const char patched_query[sizeof(original_query)] =
    "[ONLINE.DATA_P_CURRENT_REWARD.item_exclusives]";

int32_t *runtime_errno(void) {
    static int32_t error;
    return &error;
}

int32_t runtime_guest_errno(int error) { return error; }

uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

static uint32_t le32(const unsigned char *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static uint64_t le64(const unsigned char *p) {
    return le32(p) | (uint64_t)le32(p + 4) << 32;
}

/* Follow both StashSubStash calls and their subsequent StashCards calls in
 * the Program payload via the IFF0 directory and the relative argument pointers. */
static void reparse(const unsigned char *asset, size_t size, const char *query) {
    assert(!memcmp(asset, "IFF0ASSH", 8) && le32(asset + 12) == size);
    const unsigned char *directory = asset + le64(asset + 0x18);
    assert(directory == asset + 0x20 && le32(asset + 0x10) == 3);
    uint64_t count = le32(directory);
    uint64_t table = le64(directory + 8);
    assert(table < size && count <= (size - table) / 16);

    uint64_t chunk = 0;
    for (uint64_t i = 0; i < count; ++i) {
        const unsigned char *entry = asset + table + i * 16;
        if (le32(entry) == 0xb332156f) chunk = le64(entry + 8);
    }
    assert(chunk == 0x34dee0 && !memcmp(asset + chunk, "VOIDASS0", 8));
    assert(le32(asset + chunk + 8) == 0xb332156f);
    const unsigned char *payload = asset + chunk + 16;
    uint32_t payload_size = le32(asset + chunk + 12);
    assert(payload_size == 0x14460);

    const size_t call_offsets[] = {0x99d0, 0x9ae8};
    for (size_t i = 0; i < sizeof(call_offsets) / sizeof(call_offsets[0]); ++i) {
        const unsigned char *call = payload + call_offsets[i];
        assert(le32(call) == 0x33 && le32(call + 4) == 0xf3756200);
        assert(le64(call + 16) == 2);
        uint64_t vector = le64(call + 8);
        assert(vector <= payload_size - 16);
        uint64_t destination = le64(payload + vector);
        uint64_t source = le64(payload + vector + 8);
        assert(destination == 0x12b28 && source == 0x12b35);
        assert(!strcmp((const char *)payload + destination, "PACK_REWARDS"));
        assert(!memcmp(payload + source, query, sizeof(original_query)));

        const unsigned char *cards = call + 24;
        assert(le32(cards) == 0x33 && le32(cards + 4) == 0x80017f64 && le64(cards + 16) == 3);
        vector = le64(cards + 8);
        assert(vector <= payload_size - 24);
        assert(le64(payload + vector) == 0x12b80);
        assert(le64(payload + vector + 8) == 0x12b96);
        assert(le64(payload + vector + 16) == 0x12ba5);
        assert(!strcmp((const char *)payload + 0x12b80, "[ONLINE.PACK_REWARDS]"));
        assert(!strcmp((const char *)payload + 0x12b96, "item_exclusive"));
        assert(!strcmp((const char *)payload + 0x12ba5, "CARD_0_"));
    }
}

static void read_query(const char *path, const char *expected) {
    char query[sizeof(original_query)];
    int64_t fd = runtime_file_open(path, 0, 0);
    assert(fd >= 3);
    assert(runtime_file_pread((int)fd, query, sizeof(query), QUERY_OFFSET) == sizeof(query));
    assert(!memcmp(query, expected, sizeof(query)));
    assert(!runtime_file_close((int)fd));
}

int main(int argc, char **argv) {
    if (argc != 2) {
        fprintf(stderr, "Usage: %s <CUSA35521 01.00 app0 directory>\n", argv[0]);
        return 2;
    }
    assert(!runtime_file_mount("/app0", argv[1]));
    assert(!runtime_file_mount("/hostapp", argv[1]));
    unsigned char *base = malloc(SHOW23_FRONTEND_SIZE);
    unsigned char *patched = malloc(SHOW23_FRONTEND_SIZE);
    assert(base && patched);
    int fd = (int)runtime_file_open(FRONTEND, 0, 0);
    assert(fd >= 3);
    assert(runtime_file_read(fd, base, SHOW23_FRONTEND_SIZE) == SHOW23_FRONTEND_SIZE);
    assert(runtime_file_read(fd, patched, 1) == 0);
    assert(!runtime_file_close(fd));

    reparse(base, SHOW23_FRONTEND_SIZE, original_query);
    memcpy(patched, base, SHOW23_FRONTEND_SIZE);
    assert(!show23_preview_patch(patched, SHOW23_FRONTEND_SIZE - 1));
    assert(!memcmp(base, patched, SHOW23_FRONTEND_SIZE));
    patched[0] ^= 1;
    assert(!show23_preview_patch(patched, SHOW23_FRONTEND_SIZE));
    assert(!memcmp(base + 1, patched + 1, SHOW23_FRONTEND_SIZE - 1));
    patched[0] ^= 1;
    assert(show23_preview_patch(patched, SHOW23_FRONTEND_SIZE));
    assert(!show23_preview_patch(patched, SHOW23_FRONTEND_SIZE));
    assert(!memcmp(base, patched, QUERY_OFFSET));
    const size_t query_end = QUERY_OFFSET + sizeof(patched_query);
    assert(!memcmp(base + query_end, patched + query_end, SHOW23_FRONTEND_SIZE - query_end));
    reparse(patched, SHOW23_FRONTEND_SIZE, patched_query);

    runtime_file_set_show23_preview("CUSA00000", "01.00");
    read_query("/app0/" FRONTEND, original_query);
    runtime_file_set_show23_preview("CUSA35521", "01.21");
    read_query("/app0/" FRONTEND, original_query);
    runtime_file_set_show23_preview("CUSA35521", "01.00");
    read_query("/hostapp/" FRONTEND, patched_query);
    read_query("/app0/ps4/ui/frontend/frontend.ps4", patched_query);

    fd = (int)runtime_file_open(FRONTEND, 0, 0);
    assert(fd >= 3);
    char query[sizeof(original_query)];
    assert(runtime_file_lseek(fd, QUERY_OFFSET, SEEK_SET) == QUERY_OFFSET);
    assert(runtime_file_read(fd, query, 15) == 15);
    assert(runtime_file_pread(fd, query + 15, sizeof(query) - 15, QUERY_OFFSET + 15) ==
           sizeof(query) - 15);
    assert(!memcmp(query, patched_query, sizeof(query)));
    assert(runtime_file_lseek(fd, 0, SEEK_CUR) == QUERY_OFFSET + 15);
    assert(runtime_file_lseek(fd, -1, SEEK_END) == SHOW23_FRONTEND_SIZE - 1);
    assert(runtime_file_read(fd, query, sizeof(query)) == 1);
    assert((unsigned char)query[0] == base[SHOW23_FRONTEND_SIZE - 1]);
    assert(runtime_file_read(fd, query, sizeof(query)) == 0);
    assert(!runtime_file_close(fd));

    free(base);
    free(patched);
    puts("Show 23 preview test: asset guards, replacement bytes, both calls and guest I/O passed");
    return 0;
}
