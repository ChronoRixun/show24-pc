/* A save that is there but can't be read must never be taken for a new one, and its title must survive.
 *     save-unreadable-test <empty folder>
 * Uses the system's own locks (icacls, a junction): Windows' stat() says "not found" for them. */
#define _GNU_SOURCE
#include "../src/runtime_savedata.c"

static int bad;
#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Unreadable save regression, line %d: %s\n", __LINE__, #condition); ++bad; \
} } while (0)

static const char *user_dir;
const char *runtime_file_user_dir(void) { return user_dir; }
int runtime_file_mount(const char *guest, const char *host) { (void)guest; (void)host; return 0; }
void runtime_file_watch_saves(RuntimeSaveWatch watch) { (void)watch; }
static int changes;
void runtime_change_begin(void) { ++changes; }
void runtime_change_end(void) { --changes; }
void runtime_file_saves_finish(void) {}
int runtime_file_save_waits(const char *path) { (void)path; return 0; }
int runtime_file_unmount(const char *guest) { (void)guest; return 0; }
static int file_gap;
int runtime_file_gap(const char *guest) { (void)guest; return file_gap; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

static char saves[600];
static void at(char *out, size_t size, const char *name) { snprintf(out, size, "%s/%s", saves, name); }
static int run(const char *format, const char *a, const char *b) {
    char command[2400], x[900], y[900];
    snprintf(x, sizeof(x), "%s", a); snprintf(y, sizeof(y), "%s", b);
#ifdef _WIN32
    for (char *p = x; *p; ++p) if (*p == '/') *p = '\\';
    for (char *p = y; *p; ++p) if (*p == '/') *p = '\\';
#endif
    snprintf(command, sizeof(command), format, x, y);
    return system(command);
}
/* The folder can't be listed and the save can't be looked at; its files can still be written. */
static void lock_save(const char *name, int on) {
    char path[900]; at(path, sizeof(path), name);
#ifdef _WIN32
    if (on) CHECK(!run("icacls \"%s\" /deny *S-1-1-0:(RD) >nul & icacls \"%s\" /deny *S-1-1-0:(RA) >nul", saves, path));
    else CHECK(!run("icacls \"%s\" /remove:d *S-1-1-0 >nul & icacls \"%s\" /remove:d *S-1-1-0 >nul", saves, path));
#else
    (void)path; CHECK(!chmod(saves, on ? 0 : 0755));
#endif
}
static int title_is(const char *name, const char *title) {
    char meta[940]; at(meta, sizeof(meta), name); strcat(meta, ".sce_sys");
    Param p; return !read_param(meta, &p) && !strcmp(p.title, title);
}
static int32_t mount_save(const char *name, uint32_t mode, MountResult *result) {
    DirName dir = {{0}}; snprintf(dir.data, sizeof(dir.data), "%s", name);
    Mount2 request = {.user = 1, .dir = &dir, .mode = mode};
    return save_mount2(&request, result);
}

#ifdef _WIN32
/* The game is started again: closed saves are open, and it has not seen any. */
static void restart(void) { known_count = 0; search_failed = 0; }
/* What the file layer asks or reports for a file in the open save. */
static int told(const MountResult *mounted, int what) {
    char guest[64];
    snprintf(guest, sizeof(guest), "%.16s/SAVE_000.dat", mounted->point.data);
    return save_file_told(guest, what);
}
/* Opened for reading, and closed again. */
static int game_reads(const char *name) {
    MountResult mounted;
    return !mount_save(name, MODE_RDONLY, &mounted) && !told(&mounted, SAVE_FILE_ASK) && !save_umount(&mounted.point);
}
static void *release_soon(void *held) { Sleep(300); CloseHandle(held); return NULL; }
#endif
int main(int argc, char **argv) {
    if (argc != 2) return 2;
    user_dir = argv[1];
    snprintf(saves, sizeof(saves), "%s/savedata/1/CUSA35521", user_dir);
    CHECK(!make_dirs(user_dir));
    runtime_savedata_configure("CUSA35521");
    CHECK(!save_initialize(NULL));
    MountResult mounted;
    char path[940];

    /* A new save: created, named, closed. */
    CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == 0 && mounted.status == 1);
    CHECK(save_set_param(&mounted.point, 1, "Good", 5) == 0 && save_set_param(&mounted.point, 2, "Sub", 4) == 0);
    CHECK(!save_umount(&mounted.point) && title_is("SETT01", "Good"));
    CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == 0 && mounted.status == 0 && !save_umount(&mounted.point));
    CHECK(mount_save("MISSING", MODE_RDONLY, &mounted) == ERR_NOT_FOUND);

    /* Locked: an error for every way to open it. It was "created" before, with an empty title over the good one. */
    lock_save("SETT01", 1);
    at(path, sizeof(path), "SETT01");
    struct stat st;
    CHECK(stat(path, &st)); /* else the lock did not work and the rest proves nothing */
    const uint32_t modes[] = {MODE_CREATE2, MODE_CREATE, MODE_RDONLY, 2};
    for (size_t i = 0; i < sizeof(modes) / sizeof(*modes); ++i) {
        int32_t error = mount_save("SETT01", modes[i], &mounted);
        CHECK(error == ERR_INTERNAL);
        if (!error) save_umount(&mounted.point);
    }
    const char names[][32] = {"SETT01", "MISSING"};
    uint32_t found = 0;
    free(runtime_savedata_list(1, "CUSA35521", names, 2, &found));
    CHECK(found == 1); /* it stays in the dialog's list */
    lock_save("SETT01", 0);
    CHECK(title_is("SETT01", "Good"));
    CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == ERR_INTERNAL && !game_reads("SETT01")); /* closed until the next start */
    restart();
    CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == 0 && mounted.status == 0);

#ifdef _WIN32
    /* Another program holds the title file: nothing is written over what can't be read. */
    at(path, sizeof(path), "SETT01.sce_sys/param.bin");
    HANDLE held = CreateFileA(path, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE);
    save_set_param(&mounted.point, 2, "New", 4);
    CloseHandle(held);
    CHECK(title_is("SETT01", "Good"));
    /* The new title can't be put in place: the old one stays, and nothing is left beside it. */
    held = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE);
    save_set_param(&mounted.point, 1, "Other", 6);
    CloseHandle(held);
    CHECK(title_is("SETT01", "Good"));
    at(path, sizeof(path), "SETT01.sce_sys/param.bin.tmp");
    CHECK(GetFileAttributesA(path) == INVALID_FILE_ATTRIBUTES);
#endif
#ifdef _WIN32
    /* A virus scanner or a cloud folder holds the title for a moment only: it is written all the same. */
    at(path, sizeof(path), "SETT01.sce_sys/param.bin");
    CHECK(save_set_param(&mounted.point, 1, "Good", 5) == 0 && title_is("SETT01", "Good"));
    const DWORD shares[] = {FILE_SHARE_READ | FILE_SHARE_WRITE, 0};
    for (int i = 0; i < 2; ++i) {
        pthread_t releaser = 0;
        held = CreateFileA(path, GENERIC_READ, shares[i], NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE && !pthread_create(&releaser, NULL, release_soon, held));
        save_set_param(&mounted.point, 1, i ? "Second" : "First", 7);
        CHECK(!pthread_join(releaser, NULL) && title_is("SETT01", i ? "Second" : "First"));
    }
    CHECK(host_presence("C:/what?/name") == 0);
#endif
    CHECK(save_set_param(&mounted.point, 1, "Other", 6) == 0 && title_is("SETT01", "Other"));
    CHECK(!save_umount(&mounted.point));

#ifdef _WIN32
    /* The save is there, but another program holds its content: for a moment only, or for longer. */
    CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point));
    at(path, sizeof(path), "SETT01/sub");
    CHECK(!mkdir(path, 0755));
    const char *contents[] = {"SETT01/SAVE_000.dat", "SETT01/sub/more.dat", "SETT01/empty.dat"};
    for (int i = 0; i < 3; ++i) {
        at(path, sizeof(path), contents[i]);
        FILE *f = fopen(path, "wb");
        CHECK(f && (i == 2 || fputs("good content", f) >= 0) && !fclose(f));
    }
    CHECK(game_reads("SETT01"));
    for (int i = 0; i < 2; ++i) {
        at(path, sizeof(path), contents[i]);
        restart();
        held = CreateFileA(path, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE);
        CHECK(mount_save("SETT01", MODE_RDONLY, &mounted) == ERR_INTERNAL);
        /* It was no use to wait: the game isn't held up again. */
        const ULONGLONG began = GetTickCount64();
        for (int j = 0; j < 3; ++j) CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == ERR_INTERNAL);
        CHECK(GetTickCount64() - began < 700);
        CloseHandle(held);
        CHECK(!game_reads("SETT01"));
        restart();
        CHECK(game_reads("SETT01"));
        /* Held for a moment only: nobody notices. */
        held = CreateFileA(path, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE);
        pthread_t releaser = 0;
        CHECK(!pthread_create(&releaser, NULL, release_soon, held));
        CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == 0 && mounted.status == 0 && !save_umount(&mounted.point));
        CHECK(!pthread_join(releaser, NULL));
        /* The file opens, but its bytes are locked. The game only wanted to write what it has read before: still open. */
        OVERLAPPED all = {0};
        held = CreateFileA(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE && LockFileEx(held, LOCKFILE_EXCLUSIVE_LOCK, 0, 100, 0, &all));
        CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point)); /* it is written beside the old one */
        CHECK(!_putenv("BB_SAVE_REPLACE=0") && mount_save("SETT01", MODE_CREATE2, &mounted) == ERR_INTERNAL);
        CHECK(!_putenv("BB_SAVE_REPLACE=") && mount_save("SETT01", MODE_CREATE2, &mounted) == ERR_INTERNAL); /* refused once: not surely good any more */
        CloseHandle(held);
        CHECK(game_reads("SETT01"));
    }
#endif

#ifdef _WIN32
    /* The usual case: held while the game starts, free again when the game writes its default values. */
    at(path, sizeof(path), "SETT01/SAVE_000.dat");
    for (int round = 0; round < 2; ++round) {
        restart();
        if (!round) {
            held = CreateFileA(path, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
            CHECK(held != INVALID_HANDLE_VALUE && mount_save("SETT01", MODE_RDONLY, &mounted) == ERR_INTERNAL);
            CloseHandle(held);
        } else search_failed = 1; /* the whole folder could not be listed */
        CHECK(mount_save("SETT01", MODE_CREATE2, &mounted) == ERR_INTERNAL && mount_save("SETT01", 2, &mounted) == ERR_INTERNAL);
        CHECK(!game_reads("SETT01")); /* for reading, too */
        char fresh[16];
        snprintf(fresh, sizeof(fresh), "FRESH%d", round); /* new names are not affected */
        CHECK(mount_save(fresh, MODE_CREATE2, &mounted) == 0 && mounted.status == 1 && !save_umount(&mounted.point));
        CHECK(mount_save(fresh, 2, &mounted) == 0 && !save_umount(&mounted.point));
    }
    restart();
    CHECK(game_reads("SETT01") && mount_save("SETT01", 2, &mounted) == 0 && !save_umount(&mounted.point));

    /* The lock starts between our look and the game's own read. */
    restart();
    CHECK(mount_save("SETT01", 2, &mounted) == 0 && told(&mounted, SAVE_FILE_ASK) == 0);
    CHECK(told(&mounted, SAVE_FILE_NOT_READ) == 0 && told(&mounted, SAVE_FILE_ASK) == 1);
    CHECK(!save_umount(&mounted.point) && !game_reads("SETT01") && save_file_told("/savedata9/SAVE_000.dat", SAVE_FILE_ASK) == 0);
    /* The game leaves a save with a file still open and something of it missing: that is a miss, too. */
    restart();
    CHECK(mount_save("CARR31", MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point));
    restart();
    CHECK(mount_save("CARR31", MODE_RDONLY, &mounted) == 0);
    file_gap = 1;
    CHECK(!save_umount(&mounted.point) && !game_reads("CARR31"));
    file_gap = 0;
    CHECK(!game_reads("CARR31"));
    restart();
    CHECK(game_reads("CARR31") && mount_save("CARR31", MODE_RDONLY, &mounted) == 0);
    file_gap = 1;
    CHECK(!save_umount(&mounted.point));
    file_gap = 0;
    CHECK(!game_reads("CARR31")); /* no kind of save stays open in this game */
    restart();

    /* Closed, and the game wants to delete it as damaged: it stays. After the next start it can be deleted. */
    restart();
    CHECK(mount_save("DOOMED1", MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point));
    restart();
    DirName doomed = {"DOOMED1"};
    Delete damaged = {0};
    damaged.user = 1; damaged.dir = &doomed;
    at(path, sizeof(path), "DOOMED1");
    lock_save("DOOMED1", 1);
    CHECK(!game_reads("DOOMED1"));
    lock_save("DOOMED1", 0);
    save_delete(&damaged);
    CHECK(!access(path, 0));
    restart();
    CHECK(!save_delete(&damaged) && access(path, 0));
    /* The same for a career that was fine before: it is not deleted either. */
    CHECK(mount_save("CARRDOOM", MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point) && game_reads("CARRDOOM"));
    snprintf(doomed.data, sizeof(doomed.data), "CARRDOOM");
    at(path, sizeof(path), "CARRDOOM");
    lock_save("CARRDOOM", 1);
    CHECK(!game_reads("CARRDOOM"));
    lock_save("CARRDOOM", 0);
    CHECK(!save_delete(&damaged) && !access(path, 0) && !game_reads("CARRDOOM"));
    CHECK(mount_save("CARRDOOM", 2, &mounted) == ERR_INTERNAL);
    CHECK(!save_delete(&damaged) && !access(path, 0));
    restart();
    CHECK(!save_delete(&damaged) && access(path, 0));

    /* The picture of a save can't be written: the game would leave the save open after an error and could not save to it
     * again until the next start. And a save without its second folder, copied by hand, gets one. */
    restart();
    char picture[940];
    Icon icon = {0};
    icon.buffer = "picture"; icon.data_size = 7;
    at(picture, sizeof(picture), "SETT01.sce_sys/icon0.png");
    CHECK(mount_save("SETT01", 2, &mounted) == 0 && !save_icon(&mounted.point, &icon));
#ifdef _WIN32
    HANDLE viewer = CreateFileA(picture, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(viewer != INVALID_HANDLE_VALUE && !save_icon(&mounted.point, &icon));
    CloseHandle(viewer);
#endif
    CHECK(!save_umount(&mounted.point) && save_icon(&mounted.point, &icon) == ERR_NOT_MOUNTED);
    char second[940], aside[940];
    at(second, sizeof(second), "SETT01.sce_sys"); at(aside, sizeof(aside), "aside");
    CHECK(!rename(second, aside) && mount_save("SETT01", MODE_RDONLY, &mounted) == 0 && !save_umount(&mounted.point) && access(second, 0));
    CHECK(mount_save("SETT01", 2, &mounted) == 0 && !save_icon(&mounted.point, &icon) && !access(picture, 0) && !save_umount(&mounted.point));
    CHECK(!remove(picture) && !rmdir(second) && !rename(aside, second));

    /* Fine at first, not read later: a loaded career stays open, settings and ballplayers close. */
    const struct { const char *name; int open; } later[] = {{"CARR01", 0}, {"FRAN01", 0}, {"MTO01", 0}, {"PLYF01", 0}, {"SETT02", 0}, {"CBP01", 0}, {"AUDIO01", 0},
                                                              {"CTEAM01", 0}, {"MYCARR1", 0}};
    for (size_t i = 0; i < sizeof(later) / sizeof(*later); ++i) {
        char inside[64], other[940];
        CHECK(mount_save(later[i].name, MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point));
        snprintf(inside, sizeof(inside), "%s/SAVE_000.dat", later[i].name);
        at(other, sizeof(other), inside);
        FILE *f = fopen(other, "wb");
        CHECK(f && fputs("good content", f) >= 0 && !fclose(f));
        for (int how = 0; how < 3; ++how) {
            restart();
            CHECK(game_reads(later[i].name));
            if (how < 2) {
                held = CreateFileA(other, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
                CHECK(held != INVALID_HANDLE_VALUE && mount_save(later[i].name, how ? 2 : MODE_RDONLY, &mounted) == (how ? 0 : ERR_INTERNAL));
                if (how) CHECK(!save_umount(&mounted.point));
                CloseHandle(held);
            } else {
                CHECK(mount_save(later[i].name, 2, &mounted) == 0 && !told(&mounted, SAVE_FILE_NOT_READ) && !save_umount(&mounted.point));
            }
            /* how 1: the game only wanted to write what it knows; that closes nothing. */
            CHECK(game_reads(later[i].name) == (later[i].open || how == 1));
        }
    }

    /* Two saves with similar names don't close each other, and the player can delete a closed one and use its name. */
    restart();
    char other[940];
    CHECK(mount_save("SETT012", MODE_CREATE2, &mounted) == 0 && !save_umount(&mounted.point));
    at(other, sizeof(other), "SETT012/SAVE_000.dat");
    FILE *more = fopen(other, "wb");
    CHECK(more && fputs("another save", more) >= 0 && !fclose(more));
    restart();
    held = CreateFileA(other, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE && mount_save("SETT012", MODE_RDONLY, &mounted) == ERR_INTERNAL);
    CloseHandle(held);
    CHECK(mount_save("SETT012", 2, &mounted) == ERR_INTERNAL && game_reads("SETT01"));
    DirName closed = {"SETT012"};
    CHECK(save_delete(&(Delete){.user = 1, .title = &(TitleId){.data = "CUSA35521", .pad = {0}}, .dir = &closed}) == 0);
    CHECK(mount_save("SETT012", 2, &mounted) == ERR_INTERNAL && !access(other, 0)); /* closed, so it was not deleted */
    restart();
    CHECK(save_delete(&(Delete){.user = 1, .title = &(TitleId){.data = "CUSA35521", .pad = {0}}, .dir = &closed}) == 0);
    CHECK(mount_save("SETT012", MODE_CREATE2, &mounted) == 0 && mounted.status == 1 && !save_umount(&mounted.point));
    CHECK(mount_save("SETT012", 2, &mounted) == 0 && !save_umount(&mounted.point));
#endif

    /* Save memory that can't be opened keeps its content. */
    CHECK(!memory_setup(1, 4096, NULL) && !memory_set(1, "abcd", 4, 0));
#ifdef _WIN32
    held = CreateFileA(memory_path, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE);
    CHECK(memory_setup(1, 4096, NULL) == ERR_INTERNAL);
    CloseHandle(held);
    char content[4] = {0};
    CHECK(!memory_setup(1, 4096, NULL) && !memory_get(1, content, 4, 0) && !memcmp(content, "abcd", 4));

    /* The player moved the saves behind a junction, and what it points to is gone. */
    char elsewhere[900], link[900];
    snprintf(elsewhere, sizeof(elsewhere), "%s/elsewhere", user_dir);
    snprintf(link, sizeof(link), "%s/linked", user_dir);
    CHECK(!mkdir(elsewhere, 0755) && !run("mklink /J \"%s\" \"%s\" >nul", link, elsewhere));
    snprintf(path, sizeof(path), "%s/CUSA35521/SETT01", link);
    CHECK(host_presence(link) == 1 && host_presence(path) == 0);
    CHECK(RemoveDirectoryA(elsewhere));
    CHECK(host_presence(link) == -1 && host_presence(path) == -1);
    CHECK(host_presence("Q:/no such drive/folder") == (GetFileAttributesA("Q:/") == INVALID_FILE_ATTRIBUTES ? -1 : 0));
#endif
    snprintf(path, sizeof(path), "%s/really/not/there", user_dir);
    CHECK(host_presence(path) == 0 && host_presence(user_dir) == 1);
    /* Slow tries end the waiting by time, not by number. */
    CHECK(host_give_up(host_clock_ms() - 1100, 1, HOST_TRIES) == 1);
    CHECK(host_give_up(host_clock_ms(), 1, HOST_TRIES) == 0 && host_give_up(host_clock_ms(), HOST_TRIES, HOST_TRIES) == 1);
    /* Every change that began has ended, apart from the saves that are still open for writing. */
    int open_saves = 0;
    for (int i = 0; i < SLOTS; ++i) open_saves += slots[i].used && slots[i].writable;
    CHECK(changes == open_saves);
    /* The game shuts its save library down with a save still open: that must not hold up closing for ever. */
    CHECK(!save_initialize(NULL) && !mount_save("LEFTOPEN", MODE_CREATE2, &mounted) && changes == open_saves + 1);
    CHECK(!save_terminate() && changes == 0);
    fprintf(stderr, bad ? "%d checks failed\n" : "unreadable saves: all checks passed\n", bad);
    return bad != 0;
}
