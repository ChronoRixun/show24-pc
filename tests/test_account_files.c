/* One player, two account numbers (online play on or off): one March to October record.
 *     account-files-test <empty folder> */
#define _GNU_SOURCE
#include "../src/runtime_file.c"

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Account file regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

int32_t *runtime_errno(void) { static int32_t error; return &error; }
int32_t runtime_guest_errno(int error) { return error; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

#define SHARED "123456789ABCDEF"
#define OWN "12345678"
static char root[800], user[900], app0[900];
static int round_number;

static void host(char *out, size_t size, const char *name) { snprintf(out, size, "%s/download0/%s", user, name); }
/* A file as the game left it, so many minutes ago (less than 0: the clock was wrong). */
static void put(const char *name, const char *text, int minutes) {
    char path[1100], bytes[5128] = {0};
    CHECK(strlen(text) <= sizeof(bytes));
    memcpy(bytes, text, strlen(text));
    host(path, sizeof(path), name);
    FILE *f = fopen(path, "wb");
    CHECK(f && fwrite(bytes, 1, sizeof(bytes), f) == sizeof(bytes) && !fclose(f));
    struct timespec when[2];
    clock_gettime(CLOCK_REALTIME, &when[0]);
    when[0].tv_sec -= minutes * 60;
#ifdef _WIN32
    const uint64_t units = (uint64_t)when[0].tv_sec * 10000000 + (uint64_t)when[0].tv_nsec / 100 + UINT64_C(116444736000000000);
    const FILETIME date = {(DWORD)units, (DWORD)(units >> 32)};
    HANDLE file = CreateFileA(path, FILE_WRITE_ATTRIBUTES, 0, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(file != INVALID_HANDLE_VALUE && SetFileTime(file, NULL, NULL, &date) && CloseHandle(file));
#else
    when[1] = when[0];
    CHECK(!utimensat(AT_FDCWD, path, when, 0));
#endif
}
static int is_there(const char *name) {
    char path[1100];
    host(path, sizeof(path), name);
    return host_presence(path) == 1;
}
/* Does the game, signed in with this number, read exactly this record? NULL: none. */
static int game_reads(const char *number, int i, const char *text) {
    char guest[128], bytes[6000] = {0};
    snprintf(guest, sizeof(guest), "/download0/10_%s_%d", number, i);
    const int64_t fd = do_open(guest, 0, 0);
    if (fd < 0) return !text && fd == -ENOENT;
    const int64_t n = do_read((int)fd, bytes, sizeof(bytes) - 1);
    runtime_file_close((int)fd);
    return text && n == 5128 && !strcmp(bytes, text);
}
static void game_writes(const char *number, int i, const char *text) {
    char guest[128], bytes[5128] = {0};
    snprintf(guest, sizeof(guest), "/download0/10_%s_%d", number, i);
    snprintf(bytes, sizeof(bytes), "%s", text);
    const int64_t fd = do_open(guest, 1 | 0x200 | 0x400, 0644);
    CHECK(fd >= 0 && do_write((int)fd, bytes, sizeof(bytes)) == (int64_t)sizeof(bytes));
    runtime_file_close((int)fd);
}
static int count_entry(void *context, const char *name, unsigned char type) {
    (void)type;
    *(int *)context += name[0] != '.';
    return 0;
}
static int aside(void) { /* how many files were put aside */
    char path[1100];
    int count = 0;
    snprintf(path, sizeof(path), "%s/account-files-before", user);
    const int error = dir_list(path, count_entry, &count);
    CHECK(!error || error == ENOENT);
    return count;
}
static void new_folder(void) {
    char path[1100];
    snprintf(user, sizeof(user), "%s/user%d", root, ++round_number);
    CHECK(!mkdir(user, 0755));
    snprintf(path, sizeof(path), "%s/download0", user);
    CHECK(!mkdir(path, 0755));
}
/* The game starts, signed in with this number (NULL: online play is off). */
static void start(const char *decimal) {
#ifdef _WIN32
    char setting[64];
    snprintf(setting, sizeof(setting), "BB_LOCAL_ACCOUNT_ID=%s", decimal ? decimal : "");
    CHECK(!_putenv(setting));
#else
    if (decimal) CHECK(!setenv("BB_LOCAL_ACCOUNT_ID", decimal, 1));
    else unsetenv("BB_LOCAL_ACCOUNT_ID");
#endif
    atomic_store(&plain_files, NULL); atomic_store(&plain_closed, 0);
    mount_count = 0;
    runtime_file_configure(app0, user);
}
#define ONLINE "305419896" /* 0x12345678 */
#define ENTRY(guid, key) "{\"gate\":0,\"red_flag_count\":0,\"red_flag_key\":" key ",\"guid\":\"" guid "\",\"timestamp\":\"1798201178\"}"
#define RECORD(entries) "........{\"teams\":[{\"team\":-1}],\"save_data\":[" entries "]}"

int main(int argc, char **argv) {
    CHECK(argc == 2);
    snprintf(root, sizeof(root), "%s", argv[1]);
    mkdir(root, 0755);
    snprintf(app0, sizeof(app0), "%s/app0", root);
    CHECK(!mkdir(app0, 0755));

    /* Only a version without online play so far, then online play on, then off or without a network again. */
    new_folder();
    put("10_" SHARED "_0", RECORD(ENTRY("a", "1")), 20);
    put("10_" SHARED "_1", RECORD(ENTRY("a", "0")), 21);
    start(ONLINE);
    CHECK(game_reads(OWN, 0, RECORD(ENTRY("a", "1"))) && game_reads(OWN, 1, RECORD(ENTRY("a", "0"))));
    game_writes(OWN, 1, RECORD(ENTRY("a", "2")));
    CHECK(!is_there("10_" OWN "_1"));
    start(NULL);
    CHECK(game_reads(SHARED, 1, RECORD(ENTRY("a", "2"))) && game_reads(OWN, 1, NULL) && !aside());

    /* Begun in an earlier version with online play: moved once, both files, with their dates. */
    new_folder();
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 5);
    put("10_" OWN "_1", RECORD(ENTRY("b", "5")), 4);
    start(ONLINE);
    CHECK(game_reads(OWN, 0, RECORD(ENTRY("b", "4"))) && game_reads(OWN, 1, RECORD(ENTRY("b", "5"))));
    CHECK(is_there("10_" SHARED "_0") && is_there("10_" SHARED "_1") && !is_there("10_" OWN "_0") && !is_there("10_" OWN "_1"));
    char one[1100], two[1100];
    HostStat older, newer;
    host(one, sizeof(one), "10_" SHARED "_0"); host(two, sizeof(two), "10_" SHARED "_1");
    CHECK(!host_stat(one, &older) && !host_stat(two, &newer) && newer.st_mtime - older.st_mtime >= 59 && newer.st_mtime - older.st_mtime <= 61 && time(NULL) - newer.st_mtime > 200);

    /* The same, but the first start is without online play, or the version has none (a Stable). */
    new_folder();
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 5);
    put("10_" OWN "_1", RECORD(ENTRY("b", "5")), 4);
    put("10_0_0", RECORD(ENTRY("n", "1")), 3); /* nobody's: signed out */
    start(NULL);
    CHECK(game_reads(SHARED, 0, RECORD(ENTRY("b", "4"))) && game_reads(SHARED, 1, RECORD(ENTRY("b", "5"))) && !is_there("10_" OWN "_0") && !is_there("10_" OWN "_1"));
    CHECK(is_there("10_0_0"));
    start(ONLINE);
    CHECK(game_reads(OWN, 1, RECORD(ENTRY("b", "5"))));
    /* Each number has a campaign the other one does not know, or there are two personal numbers: nothing is touched. */
    for (int two = 0; two < 2; ++two) {
        new_folder();
        put(two ? "10_ABC123_1" : "10_" SHARED "_0", RECORD(ENTRY("a", "1")), 20);
        put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 10);
        start(NULL);
        CHECK(is_there("10_" OWN "_0") && is_there(two ? "10_ABC123_1" : "10_" SHARED "_0") && game_reads(SHARED, 0, two ? NULL : RECORD(ENTRY("a", "1"))) && !aside());
    }

    /* The same campaign under both numbers: the newer record counts, the other one is put aside, and that is that. */
    for (int own_newer = 0; own_newer < 2; ++own_newer) {
        new_folder();
        put("10_" SHARED "_0", RECORD(ENTRY("a", "1")), own_newer ? 50 : 3);
        put("10_" SHARED "_1", RECORD(ENTRY("a", "0")), 60);
        put("10_" OWN "_0", RECORD(ENTRY("a", "7")), 40);
        put("10_" OWN "_1", RECORD(ENTRY("a", "8")), own_newer ? -600 : 30); /* 10 hours ahead */
        start(ONLINE);
        CHECK(game_reads(OWN, own_newer, own_newer ? RECORD(ENTRY("a", "8")) : RECORD(ENTRY("a", "1"))));
        CHECK(!is_there("10_" OWN "_0") && !is_there("10_" OWN "_1") && aside() == 2);
        game_writes(OWN, 0, RECORD(ENTRY("a", "9")));
        start(ONLINE); /* the date ahead of the clock brings nothing back */
        CHECK(game_reads(OWN, 0, RECORD(ENTRY("a", "9"))) && aside() == 2);
    }

    /* A move that was broken off after one file: the next start ends it. */
    for (int newest_moved = 0; newest_moved < 2; ++newest_moved) {
        new_folder();
        put("10_" SHARED "_1", RECORD(ENTRY("a", "5")), newest_moved ? 5 : 8);
        put("10_" OWN "_0", RECORD(ENTRY("a", "6")), newest_moved ? 8 : 5);
        start(ONLINE);
        CHECK(!is_there("10_" OWN "_0") && game_reads(OWN, newest_moved, newest_moved ? RECORD(ENTRY("a", "5")) : RECORD(ENTRY("a", "6"))) && game_reads(OWN, !newest_moved, NULL) && aside() == 1);
    }

    /* A valid campaign under each number, whichever is newer: nothing is touched, each number uses its own. */
    for (int own_newer = 0; own_newer < 2; ++own_newer) {
        new_folder();
        put("10_" SHARED "_0", RECORD(ENTRY("a", "1")), 20);
        put("10_" OWN "_0", RECORD(ENTRY("b", "4")), own_newer ? 10 : 30);
        start(ONLINE);
        CHECK(game_reads(OWN, 0, RECORD(ENTRY("b", "4"))) && game_reads(SHARED, 0, RECORD(ENTRY("a", "1"))) && !aside());
    }
    /* But a newer record that knows them all counts. */
    new_folder();
    put("10_" SHARED "_0", RECORD(ENTRY("a", "3") "," ENTRY("b", "5")), 20);
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 30);
    start(ONLINE);
    CHECK(game_reads(OWN, 0, RECORD(ENTRY("a", "3") "," ENTRY("b", "5"))) && !is_there("10_" OWN "_0"));

    /* A record without any campaign holds nothing up. */
    new_folder();
    put("10_" SHARED "_0", RECORD(ENTRY("a", "3")), 20);
    put("10_" OWN "_0", RECORD(""), 30);
    start(ONLINE);
    CHECK(game_reads(OWN, 0, RECORD(ENTRY("a", "3"))) && !is_there("10_" OWN "_0"));

    /* Damaged, cut off or not understood: untouched. */
    static const char *const bad[] = {"", "........{\"teams\":[],\"save_data\":[{\"guid\":", "........{\"teams\":[]}", "........{\"teams\":[],\"save_data\":[{\"id\":\"a\"}]}"};
    for (int i = 0; i < 7; ++i) {
        new_folder();
        put("10_" SHARED "_0", i < 3 ? RECORD(ENTRY("a", "1")) : bad[i - 3], 20);
        put("10_" OWN "_0", i < 3 ? bad[i] : RECORD(ENTRY("a", "1")), 10);
        start(ONLINE);
        CHECK(is_there("10_" OWN "_0") && is_there("10_" SHARED "_0") && !aside() && game_reads(OWN, 0, i < 3 ? bad[i] : RECORD(ENTRY("a", "1"))));
    }
#ifdef _WIN32
    /* Another program holds one of the files for longer than the engine waits: the personal number keeps its newest
     * file, the record that counts, and what is written meanwhile counts at the next start. */
    for (int older_held = 0; older_held < 2; ++older_held) for (int stable = 0; stable < 2; ++stable) {
        new_folder();
        if (stable) put("10_" SHARED "_0", RECORD(ENTRY("b", "2")), 40);
        put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 10);
        put("10_" OWN "_1", RECORD(ENTRY("b", "3")), 20);
        host(one, sizeof(one), older_held ? "10_" OWN "_1" : "10_" OWN "_0");
        HANDLE held = CreateFileA(one, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE);
        start(ONLINE);
        CHECK(is_there("10_" OWN "_0") && game_reads(OWN, 0, RECORD(ENTRY("b", "4"))));
        CloseHandle(held);
        game_writes(OWN, 1, RECORD(ENTRY("b", "5")));
        start(ONLINE); /* free at the next start */
        CHECK(game_reads(OWN, 1, RECORD(ENTRY("b", "5"))) && !is_there("10_" OWN "_0") && !is_there("10_" OWN "_1"));
        host(one, sizeof(one), "10_" SHARED "_1"); /* and held again after that */
        held = CreateFileA(one, GENERIC_READ, 0, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE);
        start(ONLINE);
        CloseHandle(held);
        CHECK(game_reads(OWN, 1, RECORD(ENTRY("b", "5"))));
    }
    /* Not moved because the newest file was held, then a new campaign without online play: the older state of the first
     * one must not have got into the record that counts. */
    new_folder();
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 10);
    put("10_" OWN "_1", RECORD(ENTRY("b", "3")), 20);
    host(one, sizeof(one), "10_" OWN "_0");
    HANDLE reader = CreateFileA(one, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(reader != INVALID_HANDLE_VALUE);
    start(ONLINE);
    CHECK(is_there("10_" OWN "_0") && is_there("10_" OWN "_1") && !is_there("10_" SHARED "_0") && !is_there("10_" SHARED "_1"));
    start(NULL);
    CloseHandle(reader);
    CHECK(game_reads(SHARED, 0, NULL) && game_reads(SHARED, 1, NULL));
    game_writes(SHARED, 0, RECORD(ENTRY("c", "1")));
    start(ONLINE);
    CHECK(game_reads(OWN, 0, RECORD(ENTRY("b", "4"))) && game_reads(SHARED, 0, RECORD(ENTRY("c", "1"))));

    /* Held at the online start, free at the next one, which is without online play: moved then. */
    new_folder();
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 10);
    host(one, sizeof(one), "10_" OWN "_0");
    reader = CreateFileA(one, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(reader != INVALID_HANDLE_VALUE);
    start(ONLINE);
    CloseHandle(reader);
    CHECK(is_there("10_" OWN "_0"));
    start(NULL);
    CHECK(game_reads(SHARED, 0, RECORD(ENTRY("b", "4"))) && !is_there("10_" OWN "_0"));

    /* Once moved, a held file at a later start brings nothing outdated back. */
    new_folder();
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 10);
    start(ONLINE);
    game_writes(OWN, 0, RECORD(ENTRY("b", "5")));
    host(one, sizeof(one), "10_" SHARED "_0");
    HANDLE held = CreateFileA(one, GENERIC_READ, 0, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE);
    start(ONLINE);
    CloseHandle(held);
    CHECK(game_reads(OWN, 0, RECORD(ENTRY("b", "5"))));
#endif

    /* The other files with the number, other people's numbers and values the engine does not use: as before. */
    new_folder();
    put("4_" OWN "_0", "modes", 1);
    put("10_" OWN "9_0", RECORD(ENTRY("x", "1")), 1);
    start(ONLINE);
    CHECK(is_there("4_" OWN "_0") && !is_there("4_" SHARED "_0") && game_reads(OWN "9", 0, RECORD(ENTRY("x", "1"))) && game_reads(OWN, 0, NULL));
    put("10_" OWN "_0", RECORD(ENTRY("b", "4")), 1);
    static const char *const unused[] = {"81985529216486895", "no number", "-5", " 305419896", "305419896x", "0", "9223372036854775808"};
    for (size_t i = 0; i < sizeof(unused) / sizeof(*unused); ++i) {
        start(unused[i]);
        CHECK(is_there("10_" OWN "_0") && game_reads(SHARED, 0, NULL));
    }
    start("81985527212168824"); /* 0x0123456712345678: the engine takes a number as it is, so this is somebody else */
    CHECK(is_there("10_" OWN "_0") && game_reads(OWN, 0, RECORD(ENTRY("b", "4"))) && game_reads("123456712345678", 0, NULL));
    start(ONLINE);
    CHECK(!is_there("10_" OWN "_0") && game_reads(OWN, 0, RECORD(ENTRY("b", "4"))));
    fprintf(stderr, "account files: all checks passed\n");
    return 0;
}
