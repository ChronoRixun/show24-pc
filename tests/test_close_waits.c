/* Closing the window in the middle of a save must let the save finish, and must never take for ever.
 *     close-waits-test <empty folder>          runs itself again as the game that is being closed */
#define _GNU_SOURCE
#include "../src/runtime_savedata.c"
#include <stdatomic.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Closing regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

int32_t *runtime_errno(void) { static int32_t error; return &error; }
int32_t runtime_guest_errno(int error) { return error; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

enum { PARTS = 10, PART = 1000 };
typedef ABI int64_t (*Open)(const char *, int, int);
typedef ABI int64_t (*Write)(int, const void *, uint64_t);
typedef ABI int64_t (*Close)(int);
static const char *kind;
static atomic_int writing;
/* The game's own thread: a file in ten parts, a tenth of a second apart. */
static void *game(void *unused) {
    (void)unused;
    Open open_file = (Open)runtime_file_resolve("sceKernelOpen");
    Write write_file = (Write)runtime_file_resolve("sceKernelWrite");
    Close close_file = (Close)runtime_file_resolve("sceKernelClose");
    const int plain = strcmp(kind, "save") && strcmp(kind, "stuck");
    MountResult mounted;
    if (!plain) {
        DirName dir = {"MTO01"};
        Mount2 request = {.user = 1, .dir = &dir, .mode = MODE_CREATE2};
        CHECK(!save_mount2(&request, &mounted));
    }
    char part[PART];
    memset(part, 'x', sizeof(part));
    if (!strcmp(kind, "pair")) { /* a copy, a pause as between two saves, then the other */
        for (int copy = 0; copy < 2; ++copy) {
            int64_t one = open_file(copy ? "/download0/UP_1" : "/download0/UP_0", 1 | 0x200 | 0x400, 0644);
            CHECK(one >= 0 && write_file((int)one, part, PART) == PART);
            close_file((int)one);
            atomic_store(&writing, 3);
            usleep(200000);
        }
        return NULL;
    }
    int64_t fd = open_file(plain ? "/download0/CBP13_0.DAT" : "/savedata0/SAVE_000.dat", 1 | 0x200 | 0x400, 0644);
    CHECK(fd >= 0);
    for (int i = 0; i < PARTS; ++i) {
        CHECK(write_file((int)fd, part, PART) == PART);
        atomic_store(&writing, i + 1);
        if (strcmp(kind, "kept")) usleep(100000);
    }
    if (!strcmp(kind, "stuck") || !strcmp(kind, "kept")) for (;;) usleep(100000);
    close_file((int)fd);
    if (!plain) save_umount(&mounted.point);
    return NULL;
}
static int pumped;
static void meanwhile(void) { ++pumped; }
/* What closing the window does; "hard" is how it was before. */
static int closed(const char *folder, const char *what, int hard) {
    char app0[900], user[900];
    snprintf(app0, sizeof(app0), "%s/app0", folder); snprintf(user, sizeof(user), "%s/user", folder);
    kind = what;
    runtime_file_configure(app0, user);
    runtime_savedata_configure("CUSA35521");
    CHECK(!save_initialize(NULL));
    if (!strcmp(what, "idle")) { CHECK(!runtime_finish_writing(5000, meanwhile) && !pumped); _Exit(0); }
    pthread_t thread;
    CHECK(!pthread_create(&thread, NULL, game, NULL));
    for (int i = 0; atomic_load(&writing) < 3; ++i) { CHECK(i < 10000); usleep(1000); }
    const long long began = host_clock_ms();
    const int waited = hard ? 0 : runtime_finish_writing(2500, meanwhile);
    const long long took = host_clock_ms() - began;
    if (hard) _Exit(0);
    if (!strcmp(what, "stuck")) CHECK(waited == -1 && took >= 2400 && took < 4000 && pumped);
    else if (!strcmp(what, "kept")) CHECK(waited == 1 && took >= 400 && took < 2000); /* kept open, but nothing is written */
    else CHECK(waited == 1 && took < 2400 && pumped);
    /* From here to the end of the process no change begins any more: a file is not even emptied. */
    if (!strcmp(what, "plain")) {
        pthread_t late;
        CHECK(!pthread_create(&late, NULL, game, NULL));
        usleep(300000);
    }
    _Exit(0);
}
static long long size_of(const char *folder, const char *name) {
    char path[1000];
    snprintf(path, sizeof(path), "%s/user/%s", folder, name);
    FILE *f = fopen(path, "rb");
    if (!f) return -1;
    fseek(f, 0, SEEK_END);
    long long size = ftell(f);
    fclose(f);
    return size;
}
int main(int argc, char **argv) {
    if (argc == 4) return closed(argv[1], argv[2], *argv[3] == 'h');
    CHECK(argc == 2);
    char path[1000], command[2400];
    CHECK(!mkdir(argv[1], 0755) || errno == EEXIST);
    snprintf(path, sizeof(path), "%s/app0", argv[1]);
    CHECK(!mkdir(path, 0755));
    const char *kinds[] = {"save", "plain", "pair", "kept", "stuck", "idle"};
    const char *names[] = {"savedata/1/CUSA35521/MTO01/SAVE_000.dat", "download0/CBP13_0.DAT", "download0/UP_1", "download0/CBP13_0.DAT", NULL, NULL};
    /* The test itself is only worth something if a hard end really cuts the file off. */
    for (int hard = 1; hard >= 0; --hard)
        for (int i = 0; i < 6; ++i) {
            if (hard && i > 1) continue;
            const long long whole = i == 2 ? PART : PARTS * PART;
#ifdef _WIN32
            snprintf(command, sizeof(command), "\"\"%s\" \"%s\" %s %s\"", argv[0], argv[1], kinds[i], hard ? "hard" : "wait");
#else
            snprintf(command, sizeof(command), "\"%s\" \"%s\" %s %s", argv[0], argv[1], kinds[i], hard ? "hard" : "wait");
#endif
            CHECK(!system(command));
            /* A save is written beside the old one, so the half one is there. */
            const char *name = hard && !i ? "savedata/1/CUSA35521/MTO01/SAVE_000.dat.new" : names[i];
            if (hard && !i) CHECK(size_of(argv[1], names[i]) == -1);
            const long long size = name ? size_of(argv[1], name) : 0;
            fprintf(stderr, "%s, %s: %lld bytes\n", kinds[i], hard ? "ended hard" : "closed", size);
            if (names[i]) CHECK(hard ? size >= 0 && size < whole : size == whole);
        }
    fprintf(stderr, "closing: all checks passed\n");
    return 0;
}
