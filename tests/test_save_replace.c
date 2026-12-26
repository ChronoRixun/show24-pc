/* A save that is being written must never destroy the old one: not by an end in the middle, by a write that fails, by a
 * full drive, or by another program that holds the file.
 *     save-replace-test <new folder>         every check has to pass
 *     save-replace-test <new folder> old     writes in place, as before (BB_SAVE_REPLACE=0): every test has to FAIL
 * The second way shows that the tests can see the fault. Runs itself again as the game that ends in the middle. */
#define _GNU_SOURCE
#include "../src/runtime.h"
#include "../src/dir_list.h"
#include "../src/host_path.h"
#include "../src/runtime_commentary.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#ifndef _WIN32
#include <sys/wait.h>
#endif

/* What the drive does with the engine's next writes: the first ones pass, then so many fail. A short one takes half. */
static struct { int error, half; atomic_int pass, fail, seen; } fault;
static void set_fault(int error, int half, int pass, int fail) {
    fault.error = error; fault.half = half;
    atomic_store(&fault.pass, pass); atomic_store(&fault.fail, fail); atomic_store(&fault.seen, 0);
}
static ssize_t faulty_write(int h, const void *buffer, size_t size) {
    if (atomic_load(&fault.fail)) {
        if (atomic_load(&fault.pass)) atomic_fetch_sub(&fault.pass, 1);
        else {
            atomic_fetch_sub(&fault.fail, 1);
            atomic_fetch_add(&fault.seen, 1);
            if (!fault.half) { errno = fault.error; return -1; }
            size /= 2;
        }
    }
#ifdef _WIN32
    return _write(h, buffer, (unsigned)size);
#else
    return write(h, buffer, size);
#endif
}
/* Ends the process hard at the chosen step, like a crash. */
static const char *end_at = "";
static void reached(const char *step) {
    if (strcmp(step, end_at)) return;
#ifdef _WIN32
    TerminateProcess(GetCurrentProcess(), 9);
    for (;;) Sleep(1);
#else
    _exit(9);
#endif
}
static int write_ms = 300; /* the test does not wait as long as a game */
#define SAVE_WRITE_MS write_ms
#define SAVE_STEP(step) reached(step)
#define write faulty_write
#include "../src/runtime_file.c"
#undef write
#define lock save_lock
#define exports save_exports
#include "../src/runtime_savedata.c"
#undef lock
#undef exports

int32_t *runtime_errno(void) { static int32_t error; return &error; }
int32_t runtime_guest_errno(int error) { return error; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

static int bad, old_way;
#define CHECK(condition) do { if (!(condition)) { ++bad; \
    if (!old_way) fprintf(stderr, "Save replacement regression, line %d: %s\n", __LINE__, #condition); \
} } while (0)
/* Without this the test itself is worth nothing. */
#define NEED(condition) do { if (!(condition)) { \
    fprintf(stderr, "Save replacement test can't run, line %d: %s\n", __LINE__, #condition); exit(2); \
} } while (0)

enum { PART = 1000, PARTS = 4 };
static const char *const FIRST_FILE = "SAVE_000.dat";
static const char *program, *folder;

/* Past the engine: what is really on the drive. */
static void at(char *out, size_t size, const char *save, const char *rest) {
    snprintf(out, size, "%s/savedata/1/CUSA35521/%s%s", runtime_file_user_dir(), save, rest);
}
static void at_file(char *out, size_t size, const char *save, const char *file) {
    char rest[64];
    snprintf(rest, sizeof(rest), "/%s", file);
    at(out, size, save, rest);
}
/* The whole file, and nothing but this letter. */
static int holds(const char *save, const char *file, char letter) {
    char path[1000], bytes[PART * PARTS + 1];
    at_file(path, sizeof(path), save, file);
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    const size_t n = fread(bytes, 1, sizeof(bytes), f);
    fclose(f);
    if (n != PART * PARTS) return 0;
    for (size_t i = 0; i < n; ++i) if (bytes[i] != letter) return 0;
    return 1;
}
static int title_is(const char *save, const char *title) {
    char meta[1000];
    at(meta, sizeof(meta), save, ".sce_sys");
    Param p;
    return !read_param(meta, &p) && !strcmp(p.title, title);
}
static int picture_is(const char *save, const char *text) {
    char path[1000], bytes[64] = {0};
    at(path, sizeof(path), save, ".sce_sys/icon0.png");
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    const size_t n = fread(bytes, 1, sizeof(bytes) - 1, f);
    fclose(f);
    return n == strlen(text) && !strcmp(bytes, text);
}
static int is(const char *save, char letter, const char *title) {
    return holds(save, FIRST_FILE, letter) && title_is(save, title) && picture_is(save, title);
}
typedef struct { const char *end; int count; } Left;
static int left_entry(void *context, const char *name, unsigned char type) {
    (void)type;
    Left *l = context;
    l->count += save_ends(name, l->end);
    return 0;
}
static int left(const char *save, const char *end) {
    char path[1000];
    at(path, sizeof(path), save, "");
    Left l = {end, 0};
    NEED(!dir_list(path, left_entry, &l));
    return l.count;
}

/* The game as its save code was read: open, write in parts, close; title, picture and unmount follow in any case, and
 * nobody looks at the result of close. */
static int32_t mount_save(const char *save, uint32_t mode, MountResult *mounted) {
    DirName dir = {{0}};
    snprintf(dir.data, sizeof(dir.data), "%s", save);
    Mount2 request = {.user = 1, .dir = &dir, .mode = mode};
    return save_mount2(&request, mounted);
}
static int64_t game_opens(const MountResult *mounted, const char *file) {
    char guest[64];
    snprintf(guest, sizeof(guest), "%.16s/%s", mounted->point.data, file);
    const int64_t fd = runtime_file_open(guest, 0x601, 0777);
    if (fd >= 0) { do_fcntl((int)fd, 4, 4); reached("opened"); }
    return fd;
}
static int64_t game_writes(int64_t fd, char letter, int parts) {
    char part[PART];
    memset(part, letter, sizeof(part));
    for (int i = 0; i < parts; ++i) {
        const int64_t n = runtime_file_write((int)fd, part, PART);
        if (n != PART) return n ? n : -1;
        if (i == 1) reached("half");
    }
    return 0;
}
static void game_ends(const MountResult *mounted, const char *title) {
    Icon icon = {0};
    icon.buffer = title; icon.data_size = strlen(title);
    CHECK(!save_set_param(&mounted->point, 1, title, strlen(title) + 1));
    CHECK(!save_icon(&mounted->point, &icon));
    CHECK(!save_umount(&mounted->point));
}
/* 0 if the game was told that everything went well. */
static int64_t game_saves(const char *save, char letter, const char *title) {
    MountResult mounted;
    const int32_t error = mount_save(save, MODE_CREATE2, &mounted);
    if (error) return error;
    const int64_t fd = game_opens(&mounted, FIRST_FILE), result = fd < 0 ? fd : game_writes(fd, letter, PARTS);
    if (fd >= 0) runtime_file_close((int)fd);
    game_ends(&mounted, title);
    return result;
}
static int opens_for_reading(const char *save) {
    MountResult mounted;
    return !mount_save(save, MODE_RDONLY, &mounted) && !save_umount(&mounted.point);
}
/* The game is started again: the save library has not seen any save yet. */
static void restart(void) { known_count = 0; search_failed = 0; memset(given_up, 0, sizeof(given_up)); }
static void write_in_place(int on) {
#ifdef _WIN32
    NEED(!_putenv(on ? "BB_SAVE_REPLACE=0" : "BB_SAVE_REPLACE="));
#else
    NEED(!(on ? setenv("BB_SAVE_REPLACE", "0", 1) : unsetenv("BB_SAVE_REPLACE")));
#endif
}
/* This program again, as the game that ends in the middle. */
static int child(const char *what, const char *step, const char *save) {
    char command[3000];
    fflush(NULL);
#ifdef _WIN32
    snprintf(command, sizeof(command), "\"\"%s\" \"%s\" %s %s %s\"", program, folder, what, step, save);
    return system(command);
#else
    snprintf(command, sizeof(command), "\"%s\" \"%s\" %s %s %s", program, folder, what, step, save);
    const int status = system(command);
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
#endif
}
#ifdef _WIN32
static const char *const NEW_FILE = "SAVE_000.dat.new";
/* The save library gives the game an error instead of an older save. */
static int refused(const char *save, uint32_t mode) {
    MountResult mounted;
    const int32_t error = mount_save(save, mode, &mounted);
    if (!error) save_umount(&mounted.point);
    return error == ERR_INTERNAL;
}
/* Another program: with FILE_SHARE_READ the file can be read, but not be written or replaced. */
static HANDLE hold(const char *save, const char *file, DWORD share) {
    char path[1000];
    at_file(path, sizeof(path), save, file);
    return CreateFileA(path, GENERIC_READ, share, NULL, OPEN_EXISTING, 0, NULL);
}
static void let_go(HANDLE held) { if (held != INVALID_HANDLE_VALUE) CloseHandle(held); }
static atomic_int released;
static void *release_soon(void *held) { Sleep(500); atomic_store(&released, 1); CloseHandle(held); return NULL; }
static void deny_new_files(const char *save, int on) {
    char path[1000], command[1200];
    at(path, sizeof(path), save, "");
    for (char *p = path; *p; ++p) if (*p == '/') *p = 92; /* a backslash */
    snprintf(command, sizeof(command), "icacls \"%s\" %s >nul", path, on ? "/deny *S-1-1-0:(WD)" : "/remove:d *S-1-1-0");
    NEED(!system(command));
}
#endif

/* Nothing goes wrong: the old save is whole until the new one is complete, and nothing is left beside it. */
static void untouched_until_complete(void) {
    CHECK(!game_saves("SETT01", 'a', "first") && is("SETT01", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("SETT01", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(fd >= 0 && is("SETT01", 'a', "first"));
    CHECK(!game_writes(fd, 'b', PARTS - 1) && is("SETT01", 'a', "first"));
    CHECK(!game_writes(fd, 'b', 1));
    CHECK(!runtime_file_close((int)fd) && holds("SETT01", FIRST_FILE, 'b'));
    game_ends(&mounted, "second");
    CHECK(is("SETT01", 'b', "second") && !left("SETT01", ".new") && !left("SETT01", ".ready"));
}
/* The first or a later write fails, the drive is full, a write takes only a part: content, title and picture stay. */
static void failed_writes(void) {
    const struct { int error, half, pass, fail; } faults[] = {
        {EACCES, 0, 0, 1000000}, {EACCES, 0, 1, 1000000}, {ENOSPC, 0, 0, 1000000}, {ENOSPC, 0, 2, 1000000}, {0, 1, 1, 1}};
    for (size_t i = 0; i < sizeof(faults) / sizeof(*faults); ++i) {
        char save[16];
        snprintf(save, sizeof(save), "MTO0%d", (int)i);
        NEED(!game_saves(save, 'a', "first"));
        set_fault(faults[i].error, faults[i].half, faults[i].pass, faults[i].fail);
        const int64_t told = game_saves(save, 'b', "second");
        set_fault(0, 0, 0, 0);
        CHECK(faults[i].half ? told == PART / 2 : told == -ENOSPC); /* as before: only "disk full" ends the game's loop */
        CHECK(is(save, 'a', "first") && !left(save, ".new") && !left(save, ".ready"));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third"));
        /* It fails for a moment only: nobody notices. */
        set_fault(EACCES, 0, 1, 2);
        CHECK(!game_saves(save, 'd', "fourth") && is(save, 'd', "fourth") && atomic_load(&fault.seen) == 2);
        set_fault(0, 0, 0, 0);
    }
}
/* The process ends hard after the opening, in the middle, after the flush and after the renaming. */
static void hard_ends(void) {
    const char *const steps[] = {"opened", "half", "flushed", "renamed"};
    for (int i = 0; i < 4; ++i) {
        char save[16];
        snprintf(save, sizeof(save), "CARR0%d", i);
        NEED(!game_saves(save, 'a', "first"));
        CHECK(child("save", steps[i], save) == 9);
        restart();
        CHECK(holds(save, FIRST_FILE, i == 3 ? 'b' : 'a') && title_is(save, "first"));
        CHECK(left(save, ".new") == (i < 3) && opens_for_reading(save));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third") && !left(save, ".new"));
    }
}
/* The game closes the save without closing the file, after a failed write and without one. */
static void left_open(void) {
    for (int failing = 0; failing < 2; ++failing) {
        const char *save = failing ? "PLYF02" : "PLYF01";
        NEED(!game_saves(save, 'a', "first"));
        MountResult mounted;
        NEED(!mount_save(save, 2, &mounted));
        const int64_t fd = game_opens(&mounted, FIRST_FILE);
        if (failing) set_fault(EACCES, 0, 1, 1000000);
        CHECK(game_writes(fd, 'b', 2) == (failing ? -ENOSPC : 0));
        set_fault(0, 0, 0, 0);
        if (failing) game_ends(&mounted, "second");
        else CHECK(!save_umount(&mounted.point));
        CHECK(is(save, 'a', "first") && !left(save, ".new"));
        CHECK(runtime_file_lseek((int)fd, 0, 0) == -EBADF && runtime_file_write((int)fd, "x", 1) == -EBADF);
        CHECK(!runtime_file_close((int)fd));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third"));
    }
}
/* Two files in one save, and the second one fails: each file is whole, the save keeps its title. */
static void two_files(void) {
    for (int round = 0; round < 2; ++round) {
        MountResult mounted;
        NEED(!mount_save("FRAN01", MODE_CREATE2, &mounted));
        int64_t fd = game_opens(&mounted, FIRST_FILE);
        CHECK(!game_writes(fd, round ? 'b' : 'a', PARTS) && !runtime_file_close((int)fd));
        fd = game_opens(&mounted, "SAVE_001.dat");
        if (round) set_fault(ENOSPC, 0, 1, 1000000);
        CHECK(game_writes(fd, round ? 'b' : 'a', PARTS) == (round ? -ENOSPC : 0) && !runtime_file_close((int)fd));
        set_fault(0, 0, 0, 0);
        game_ends(&mounted, round ? "second" : "first");
    }
    CHECK(is("FRAN01", 'b', "first") && holds("FRAN01", "SAVE_001.dat", 'a') && !left("FRAN01", ".new"));
}
/* A save that never was complete: no half file. It has no old title, so it gets the new one, as before. */
static void new_save_fails(void) {
    set_fault(ENOSPC, 0, 1, 1000000);
    CHECK(game_saves("ROST01", 'a', "first") == -ENOSPC);
    set_fault(0, 0, 0, 0);
    char path[1000];
    at_file(path, sizeof(path), "ROST01", FIRST_FILE);
    CHECK(!host_presence(path) && !left("ROST01", ".new") && title_is("ROST01", "first"));
    CHECK(!game_saves("ROST01", 'b', "second") && is("ROST01", 'b', "second"));
}
/* The window is closed while a write is tried again: not finished in time, given up in time. And one that waits for
 * another program is put in place when the game is closed. */
static void closing(void) {
    const char *const ways[] = {"tooslow", "givenup",
#ifdef _WIN32
        "waiting",
#endif
    };
    for (size_t i = 0; i < sizeof(ways) / sizeof(*ways); ++i) {
        char save[16];
        snprintf(save, sizeof(save), "SLID0%d", (int)i);
        NEED(!game_saves(save, 'a', "first"));
        CHECK(child("close", ways[i], save) == 3);
        restart();
        if (i < 2) CHECK(is(save, 'a', "first"));
        else CHECK(is(save, 'b', "second") && !left(save, ".ready"));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third") && !left(save, ".new"));
    }
}
/* The switch: the file is emptied at once, as before. */
static void switched_off(void) {
    NEED(!game_saves("CTEAM01", 'a', "first"));
    write_in_place(1);
    MountResult mounted;
    NEED(!mount_save("CTEAM01", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(fd >= 0 && !holds("CTEAM01", FIRST_FILE, 'a') && !left("CTEAM01", ".new"));
    CHECK(!game_writes(fd, 'b', PARTS) && !runtime_file_close((int)fd));
    game_ends(&mounted, "second");
    write_in_place(0);
    CHECK(is("CTEAM01", 'b', "second"));
}
#ifdef _WIN32
/* Another program holds the old file for half a second: the game writes at once, and closing waits. */
static void held_shortly(void) {
    NEED(!game_saves("AUDIO01", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("AUDIO01", 2, &mounted));
    HANDLE held = hold("AUDIO01", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    pthread_t releaser;
    atomic_store(&released, 0);
    NEED(!pthread_create(&releaser, NULL, release_soon, held));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(fd >= 0 && !atomic_load(&released));
    CHECK(!game_writes(fd, 'b', PARTS) && !runtime_file_close((int)fd) && atomic_load(&released));
    NEED(!pthread_join(releaser, NULL));
    game_ends(&mounted, "second");
    CHECK(is("AUDIO01", 'b', "second") && !left("AUDIO01", ".new") && !left("AUDIO01", ".ready"));
}
/* Held for longer: the new one waits, and the game never gets to see the older one. Free again after a new start, or in
 * the same session. */
static void held_long(void) {
    for (int same_session = 0; same_session < 2; ++same_session) {
        const char *save = same_session ? "CARR11" : "CARR10";
        NEED(!game_saves(save, 'a', "first"));
        HANDLE held = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(held != INVALID_HANDLE_VALUE);
        CHECK(!game_saves(save, 'b', "second") && holds(save, FIRST_FILE, 'a') && left(save, ".ready") == 1 && !left(save, ".new"));
        CHECK(refused(save, 2) && (same_session || refused(save, MODE_RDONLY)));
        CHECK(holds(save, FIRST_FILE, 'a') && left(save, ".ready") == 1);
        let_go(held);
        if (!same_session) restart();
        MountResult mounted;
        NEED(!mount_save(save, same_session ? 2 : MODE_RDONLY, &mounted));
        CHECK(is(save, 'b', "second") && !left(save, ".ready"));
        CHECK(!save_umount(&mounted.point));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third"));
    }
}
/* The new file itself is held: it can get neither name, so the save has failed. */
static void new_one_held(void) {
    NEED(!game_saves("CPLY01", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("CPLY01", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS));
    HANDLE held = hold("CPLY01", NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    CHECK(held != INVALID_HANDLE_VALUE && !runtime_file_close((int)fd));
    let_go(held);
    game_ends(&mounted, "second");
    CHECK(is("CPLY01", 'a', "first") && !left("CPLY01", ".ready"));
    CHECK(!game_saves("CPLY01", 'c', "third") && is("CPLY01", 'c', "third") && !left("CPLY01", ".new"));
}
/* The player has put back a backup before the next start: it stays, even one of the same size. */
static void backup_restored(void) {
    NEED(!game_saves("CARR20", 'a', "first"));
    HANDLE held = hold("CARR20", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    CHECK(!game_saves("CARR20", 'b', "second") && left("CARR20", ".ready") == 1);
    let_go(held);
    char path[1000], bytes[PART * PARTS];
    memset(bytes, 'c', sizeof(bytes));
    at_file(path, sizeof(path), "CARR20", FIRST_FILE);
    FILE *f = fopen(path, "wb");
    NEED(f && fwrite(bytes, 1, sizeof(bytes), f) == sizeof(bytes) && !fclose(f));
    restart();
    MountResult mounted;
    NEED(!mount_save("CARR20", MODE_RDONLY, &mounted));
    CHECK(holds("CARR20", FIRST_FILE, 'c') && left("CARR20", ".ready") == 1);
    /* What is left over is not in the game's own list of the folder. */
    const int64_t fd = runtime_file_open(mounted.point.data, 0x20000, 0);
    char entries[4096];
    const int64_t size = runtime_file_getdents((int)fd, entries, sizeof(entries), NULL);
    NEED(fd >= 0 && size > 0);
    int there = 0, beside = 0;
    for (int64_t i = 0; i < size;) {
        uint16_t length;
        memcpy(&length, entries + i + 4, 2);
        NEED(length);
        there += !strcmp(entries + i + 8, FIRST_FILE);
        beside += save_left_over(entries + i + 8);
        i += length;
    }
    CHECK(there == 1 && !beside);
    CHECK(!runtime_file_close((int)fd) && !save_umount(&mounted.point));
    CHECK(!game_saves("CARR20", 'd', "fourth") && is("CARR20", 'd', "fourth"));
}
/* Settings, then a career, while the settings still wait for another program. */
static atomic_int all_written, first_closed;
static int64_t first_result;
static void *first_save(void *unused) {
    (void)unused;
    MountResult mounted;
    first_result = mount_save("SETT30", 2, &mounted);
    if (first_result) return NULL;
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    first_result = game_writes(fd, 'b', PARTS);
    if (!first_result) atomic_store(&all_written, 1);
    runtime_file_close((int)fd);
    atomic_store(&first_closed, 1);
    game_ends(&mounted, "second");
    return NULL;
}
static void two_kinds(void) {
    NEED(!game_saves("SETT30", 'a', "first") && !game_saves("CARR30", 'a', "first"));
    HANDLE held = hold("SETT30", FIRST_FILE, FILE_SHARE_READ);
    pthread_t thread;
    NEED(held != INVALID_HANDLE_VALUE && !pthread_create(&thread, NULL, first_save, NULL));
    for (int i = 0; i < 50 && !atomic_load(&all_written); ++i) Sleep(10);
    CHECK(atomic_load(&all_written));
    Sleep(100);
    CHECK(!game_saves("CARR30", 'b', "second") && !atomic_load(&first_closed)); /* it did not wait for the first one */
    let_go(held);
    NEED(!pthread_join(thread, NULL));
    CHECK(!first_result && is("SETT30", 'b', "second") && is("CARR30", 'b', "second") && !left("SETT30", ".ready"));
}
/* A left-over that another program holds closes no good save, and the next save finds another name. */
static void left_over_locked(void) {
    NEED(!game_saves("CARR40", 'a', "first"));
    CHECK(child("save", "half", "CARR40") == 9 && holds("CARR40", FIRST_FILE, 'a'));
    HANDLE held = hold("CARR40", NEW_FILE, 0);
    CHECK(held != INVALID_HANDLE_VALUE);
    restart();
    CHECK(opens_for_reading("CARR40") && !game_saves("CARR40", 'b', "second") && is("CARR40", 'b', "second"));
    let_go(held);
    CHECK(!game_saves("CARR40", 'c', "third") && is("CARR40", 'c', "third") && !left("CARR40", ".new"));
}
/* A write-protected file is refused at once, as before; a folder that takes no new files is an error, too. */
static void write_protected(void) {
    char path[1000];
    NEED(!game_saves("SETT50", 'a', "first") && !game_saves("SETT51", 'a', "first"));
    at_file(path, sizeof(path), "SETT50", FIRST_FILE);
    NEED(SetFileAttributesA(path, FILE_ATTRIBUTE_READONLY));
    CHECK(game_saves("SETT50", 'b', "second") == -EACCES && is("SETT50", 'a', "first") && !left("SETT50", ".new"));
    NEED(SetFileAttributesA(path, FILE_ATTRIBUTE_NORMAL));
    CHECK(!game_saves("SETT50", 'c', "third") && is("SETT50", 'c', "third"));
    deny_new_files("SETT51", 1);
    const int64_t told = game_saves("SETT51", 'b', "second");
    deny_new_files("SETT51", 0);
    CHECK(told == -EACCES && is("SETT51", 'a', "first"));
    CHECK(!game_saves("SETT51", 'c', "third") && is("SETT51", 'c', "third"));
}
/* The save's path is so long that ".new" just fits and ".ready" does not (259 characters without long paths). */
static void long_path(void) {
    char app0[900], user[900], longer[900];
    const char *tail = "/savedata/1/CUSA35521/LONG01";
    snprintf(app0, sizeof(app0), "%s/app0", folder);
    snprintf(user, sizeof(user), "%s", runtime_file_user_dir());
    const int pad = 235 - (int)strlen(folder) - 1 - (int)strlen(tail);
    NEED(pad > 0 && pad < 200); /* else choose a shorter folder */
    char name[200];
    memset(name, 'u', (size_t)pad); name[pad] = 0;
    snprintf(longer, sizeof(longer), "%s/%s", folder, name);
    runtime_file_configure(app0, longer);
    NEED(!game_saves("LONG01", 'a', "first") && is("LONG01", 'a', "first"));
    HANDLE held = hold("LONG01", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    CHECK(!game_saves("LONG01", 'b', "second") && holds("LONG01", FIRST_FILE, 'a') && !left("LONG01", ".new"));
    CHECK(title_is("LONG01", left("LONG01", ".ready") ? "second" : "first"));
    let_go(held);
    restart();
    CHECK(!game_saves("LONG01", 'c', "third") && is("LONG01", 'c', "third"));
    runtime_file_configure(app0, user);
}
#endif

/* The game in a process of its own. */
static void *child_saves(void *save) { game_saves(save, 'b', "second"); return NULL; }
static int run_child(const char *what, const char *how, char *save) {
    if (!strcmp(what, "save")) { end_at = how; return game_saves(save, 'b', "second") ? 5 : 0; }
#ifdef _WIN32
    if (!strcmp(how, "waiting")) {
        HANDLE held = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(held != INVALID_HANDLE_VALUE);
        if (game_saves(save, 'b', "second") || left(save, ".ready") != 1) return 5;
        let_go(held);
        if (runtime_finish_writing(4000, NULL) < 0) return 6;
        _Exit(3);
    }
#endif
    const int slow = !strcmp(how, "tooslow");
    write_ms = slow ? 5000 : 300;
    set_fault(EACCES, 0, 1, 1000000);
    pthread_t thread;
    NEED(!pthread_create(&thread, NULL, child_saves, save));
    for (int i = 0; !atomic_load(&fault.seen); ++i) { NEED(i < 5000); usleep(1000); }
    if (runtime_finish_writing(slow ? 300 : 4000, NULL) != (slow ? -1 : 1)) return 6;
    _Exit(3);
}
static const struct { const char *name; void (*run)(void); int new_way_only; } tests[] = {
    {"untouched until complete", untouched_until_complete, 0}, {"failed writes", failed_writes, 0}, {"hard ends", hard_ends, 0},
    {"left open", left_open, 0}, {"two files", two_files, 0}, {"new save fails", new_save_fails, 0}, {"closing", closing, 0},
    {"switched off", switched_off, 1},
#ifdef _WIN32
    {"held shortly", held_shortly, 0}, {"held long", held_long, 0}, {"new one held", new_one_held, 0},
    {"backup restored", backup_restored, 0}, {"two kinds", two_kinds, 0}, {"left-over locked", left_over_locked, 0},
    {"write-protected", write_protected, 0}, {"long path", long_path, 0},
#endif
};
int main(int argc, char **argv) {
    NEED(argc == 2 || argc == 5 || (argc == 3 && !strcmp(argv[2], "old")));
    program = argv[0]; folder = argv[1];
    char app0[900], user[900];
    snprintf(app0, sizeof(app0), "%s/app0", folder);
    snprintf(user, sizeof(user), "%s/user", folder);
    if (argc != 5) NEED(!mkdir(folder, 0755) && !mkdir(app0, 0755)); /* never in a folder that was there before */
    runtime_file_configure(app0, user);
    runtime_savedata_configure("CUSA35521");
    NEED(!save_initialize(NULL));
    if (argc == 5) return run_child(argv[2], argv[3], argv[4]);
    old_way = argc == 3;
    write_in_place(old_way);
    int wrong = 0, count = 0;
    for (size_t i = 0; i < sizeof(tests) / sizeof(*tests); ++i) {
        if (old_way && tests[i].new_way_only) continue;
        bad = 0;
        restart();
        tests[i].run();
        const int right = old_way ? bad > 0 : !bad;
        fprintf(stderr, "%s: %s, %d checks failed%s\n", right ? "right" : "WRONG", tests[i].name, bad, old_way ? " (they have to)" : "");
        wrong += !right; ++count;
    }
    if (!old_way && atomic_load(&changes_running)) { fprintf(stderr, "WRONG: a change is still counted, closing would wait for it\n"); ++wrong; }
    fprintf(stderr, "save replacement: %d of %d tests as expected\n", count - wrong, count);
    return wrong != 0;
}
