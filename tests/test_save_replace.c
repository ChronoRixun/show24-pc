/* A save that is being written must never destroy the old one: not by an end in the middle, by a write that fails, by a
 * full drive, or by another program that holds the file.
 *     save-replace-test <new folder>         every check has to pass
 *     save-replace-test <new folder> old     writes in place, as before (BB_SAVE_REPLACE=0): the tests have to FAIL
 * In the second way a DAMAGE test has to see real damage: content lost, half or mixed, or a title that isn't its own. A
 * SWITCH test only shows that it notices the switch. Runs itself again as the game that ends in the middle. */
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
/* While a new file is held: its copy can't be written, or only half of it. */
enum { NO_COPY = 1, HALF_A_COPY };
static void copy_fails(int how) { set_fault(how == HALF_A_COPY ? EIO : ENOSPC, how == HALF_A_COPY, 0, how == HALF_A_COPY ? 1 : how ? 1000000 : 0); }
/* Ends the process hard at the chosen step, like a crash. */
static const char *end_at = "";
static const char *meet_at = ""; /* or something else happens there, once */
static void (*meet)(void);
static void reached(const char *step) {
    if (!strcmp(step, meet_at)) { meet_at = ""; meet(); }
    if (strcmp(step, end_at)) return;
#ifdef _WIN32
    TerminateProcess(GetCurrentProcess(), 9);
    for (;;) Sleep(1);
#else
    _exit(9);
#endif
}
/* What the drive answers to a flush, how often it was asked, and how often while the old file was still in place. */
static int flush_error;
static atomic_int flushes, flushes_in_time;
static void note_flush(void);
#ifdef _WIN32
static BOOL faulty_flush(HANDLE h) {
    note_flush();
    if (flush_error) { SetLastError((DWORD)flush_error); return FALSE; }
    return FlushFileBuffers(h);
}
#define FlushFileBuffers faulty_flush
enum { FLUSH_BROKEN = ERROR_IO_DEVICE, FLUSH_UNKNOWN = ERROR_INVALID_FUNCTION, FLUSH_UNKNOWN_TOO = ERROR_NOT_SUPPORTED };
#else
static int faulty_flush(int h) {
    note_flush();
    if (flush_error) { errno = flush_error; return -1; }
    return fsync(h);
}
#define fsync faulty_flush
enum { FLUSH_BROKEN = EIO, FLUSH_UNKNOWN = EINVAL, FLUSH_UNKNOWN_TOO = ENOTSUP };
#endif
static int write_ms = 300, ready_ms = 4000; /* the test does not wait as long as a game */
#define SAVE_READY_MS ready_ms
#define SAVE_WRITE_MS write_ms
#define SAVE_STEP(step) reached(step)
#define write faulty_write
#include "../src/runtime_file.c"
#undef write
#ifndef _WIN32
#undef fsync
#endif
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

static int bad, damage, old_way;
#define CHECK(condition) do { if (!(condition)) { ++bad; \
    if (!old_way) fprintf(stderr, "Save replacement regression, line %d: %s\n", __LINE__, #condition); \
} } while (0)
/* If this fails, the player has lost something. */
#define WHOLE(condition) do { const int before = bad; CHECK(condition); damage += bad > before; } while (0)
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
typedef struct { const char *end; int count; char name[64]; } Left;
static int left_entry(void *context, const char *name, unsigned char type) {
    (void)type;
    Left *l = context;
    if (!save_ends(name, l->end)) return 0;
    ++l->count;
    snprintf(l->name, sizeof(l->name), "%s", name);
    return 0;
}
static Left left_overs(const char *save, const char *end) {
    char path[1000];
    at(path, sizeof(path), save, "");
    Left l = {.end = end};
    NEED(!dir_list(path, left_entry, &l));
    return l;
}
static int left(const char *save, const char *end) { return left_overs(save, end).count; }
static const char *flush_save;
static void note_flush(void) {
    atomic_fetch_add(&flushes, 1);
    if (flush_save && holds(flush_save, FIRST_FILE, 'a') && left(flush_save, ".new") == 1) atomic_fetch_add(&flushes_in_time, 1);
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
static int64_t game_opens_to_read(const MountResult *mounted) {
    char guest[64];
    snprintf(guest, sizeof(guest), "%.16s/%s", mounted->point.data, FIRST_FILE);
    return runtime_file_open(guest, 0, 0);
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
static int save_told; /* what the game heard at the end of its last save: 0 or an error */
static int fails_at_end; /* every write goes well, but the file can't be finished or put in place: the end has to say so */
static void game_ends(const MountResult *mounted, const char *title) {
    Icon icon = {0};
    icon.buffer = title; icon.data_size = strlen(title);
    CHECK(!save_set_param(&mounted->point, 1, title, strlen(title) + 1));
    CHECK(!save_icon(&mounted->point, &icon));
    save_told = save_umount(&mounted->point);
}
/* 0 if the game was told that everything went well. */
static int64_t game_saves(const char *save, char letter, const char *title) {
    MountResult mounted;
    const int32_t error = mount_save(save, MODE_CREATE2, &mounted);
    if (error) return error;
    const int64_t fd = game_opens(&mounted, FIRST_FILE), result = fd < 0 ? fd : game_writes(fd, letter, PARTS);
    if (fd >= 0) runtime_file_close((int)fd);
    game_ends(&mounted, title);
    CHECK((save_told != 0) == (result != 0 || fails_at_end)); /* what the unmount answers, never more and never less */
    return result;
}
static int opens_for_reading(const char *save) {
    MountResult mounted;
    return !mount_save(save, MODE_RDONLY, &mounted) && !save_umount(&mounted.point);
}
/* The game is started again: the save library has not seen any save yet. */
static void restart(void) { atomic_store(&save_waiting.count, 0); known_count = 0; search_failed = 0; memset(given_up, 0, sizeof(given_up)); }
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
/* What the game gets to see: the letter, if it is the whole file. */
static char game_reads(const char *save) {
    MountResult mounted;
    if (mount_save(save, MODE_RDONLY, &mounted)) return 0;
    char bytes[PART * PARTS + 1] = {0};
    const int64_t fd = game_opens_to_read(&mounted), n = runtime_file_read((int)fd, bytes, sizeof(bytes));
    runtime_file_close((int)fd);
    save_umount(&mounted.point);
    for (int64_t i = 0; i < n; ++i) if (bytes[i] != bytes[0]) return 0;
    return n == PART * PARTS ? bytes[0] : 0;
}
/* One complete save waits, with nothing but this letter. */
static int waits(const char *save, char letter) {
    const Left ready = left_overs(save, ".ready");
    return ready.count == 1 && holds(save, ready.name, letter);
}
/* Another program: with FILE_SHARE_READ the file can be read, but not be written or replaced. */
static HANDLE hold(const char *save, const char *file, DWORD share) {
    char path[1000];
    at_file(path, sizeof(path), save, file);
    return CreateFileA(path, GENERIC_READ, share, NULL, OPEN_EXISTING, 0, NULL);
}
static void let_go(HANDLE held) { if (held != INVALID_HANDLE_VALUE) CloseHandle(held); }
static atomic_int released;
static DWORD release_ms = 500;
static void *release_soon(void *held) { Sleep(release_ms); atomic_store(&released, 1); let_go(held); return NULL; }
/* Takes rights away from the folder of a save, or a file in it ("/NAME"). NULL gives them back. */
static void deny(const char *save, const char *rest, const char *rights) {
    char path[1000], command[1200];
    at(path, sizeof(path), save, rest);
    for (char *p = path; *p; ++p) if (*p == '/') *p = 92; /* a backslash */
    if (rights) snprintf(command, sizeof(command), "icacls \"%s\" /deny *S-1-1-0:(%s) >nul", path, rights);
    else snprintf(command, sizeof(command), "icacls \"%s\" /remove:d *S-1-1-0 >nul", path);
    NEED(!system(command));
}
#endif

/* Nothing goes wrong: the old save is whole until the new one is complete, and nothing is left beside it. */
static void untouched_until_complete(void) {
    CHECK(!game_saves("SETT01", 'a', "first") && is("SETT01", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("SETT01", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(fd >= 0);
    WHOLE(is("SETT01", 'a', "first"));
    CHECK(!game_writes(fd, 'b', PARTS - 1));
    WHOLE(is("SETT01", 'a', "first"));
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
        WHOLE(is(save, 'a', "first"));
        CHECK(!left(save, ".new") && !left(save, ".ready"));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third"));
        /* It fails for a moment only: nobody notices. */
        set_fault(EACCES, 0, 1, 2);
        CHECK(!game_saves(save, 'd', "fourth") && is(save, 'd', "fourth") && atomic_load(&fault.seen) == 2);
        set_fault(0, 0, 0, 0);
    }
}
/* The process ends hard after the opening, in the middle, after the flush and after the renaming. */
static void hard_ends(void) {
    const char *const steps[] = {"opened", "half", "flushed", "ready", "renamed"};
    for (int i = 0; i < 5; ++i) {
        char save[16];
        snprintf(save, sizeof(save), "CARR0%d", i);
        NEED(!game_saves(save, 'a', "first"));
        CHECK(child("save", steps[i], save) == 9);
        restart();
        WHOLE(holds(save, FIRST_FILE, i == 4 ? 'b' : 'a') && title_is(save, "first"));
        CHECK(left(save, ".new") == (i < 3) && left(save, ".ready") == (i == 3) && opens_for_reading(save));
        CHECK(holds(save, FIRST_FILE, i < 3 ? 'a' : 'b') && !left(save, ".ready")); /* complete and named: it is the save now */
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
        else save_told = save_umount(&mounted.point);
        CHECK(save_told == ERR_INTERNAL); /* what is still open is not whole: the old one stays */
        WHOLE(is(save, 'a', "first"));
        CHECK(!left(save, ".new"));
        CHECK(runtime_file_lseek((int)fd, 0, 0) == -EBADF && runtime_file_write((int)fd, "x", 1) == -EBADF);
        CHECK(!runtime_file_close((int)fd));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third"));
    }
}
/* Two files in one save. One fails, the other one goes well after it: that one is no comfort, the save keeps its title. */
static void two_files(void) {
    for (int round = 0; round < 2; ++round) {
        MountResult mounted;
        NEED(!mount_save("FRAN01", MODE_CREATE2, &mounted));
        int64_t fd = game_opens(&mounted, "SAVE_001.dat");
        if (round) set_fault(ENOSPC, 0, 1, 1000000);
        CHECK(game_writes(fd, round ? 'b' : 'a', PARTS) == (round ? -ENOSPC : 0) && !runtime_file_close((int)fd));
        set_fault(0, 0, 0, 0);
        fd = game_opens(&mounted, FIRST_FILE);
        CHECK(!game_writes(fd, round ? 'b' : 'a', PARTS) && !runtime_file_close((int)fd));
        game_ends(&mounted, round ? "second" : "first");
    }
    WHOLE(holds("FRAN01", "SAVE_001.dat", 'a') && title_is("FRAN01", "first"));
    CHECK(holds("FRAN01", FIRST_FILE, 'b') && picture_is("FRAN01", "first") && !left("FRAN01", ".new"));
}
/* A save that never was complete: no half file. It has no old title, so it gets the new one, as before. */
static void new_save_fails(void) {
    set_fault(ENOSPC, 0, 1, 1000000);
    CHECK(game_saves("ROST01", 'a', "first") == -ENOSPC);
    set_fault(0, 0, 0, 0);
    char path[1000];
    at_file(path, sizeof(path), "ROST01", FIRST_FILE);
    WHOLE(!host_presence(path));
    CHECK(!left("ROST01", ".new") && title_is("ROST01", "first"));
    CHECK(!game_saves("ROST01", 'b', "second") && is("ROST01", 'b', "second"));
}
/* The window is closed while a write is tried again: not finished in time, given up in time. */
static void closing(void) {
    const char *const ways[] = {"tooslow", "givenup"};
    for (int i = 0; i < 2; ++i) {
        char save[16];
        snprintf(save, sizeof(save), "SLID0%d", i);
        NEED(!game_saves(save, 'a', "first"));
        CHECK(child("close", ways[i], save) == 3);
        restart();
        WHOLE(is(save, 'a', "first"));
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
/* The first try fails, the game opens the file again in the same mount, and that goes well: the title is the new one. */
static void failed_then_good(void) {
    NEED(!game_saves("SETT02", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("SETT02", 2, &mounted));
    int64_t fd = game_opens(&mounted, FIRST_FILE);
    set_fault(ENOSPC, 0, 1, 1000000);
    CHECK(game_writes(fd, 'b', PARTS) == -ENOSPC && !runtime_file_close((int)fd));
    set_fault(0, 0, 0, 0);
    WHOLE(is("SETT02", 'a', "first"));
    fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS) && !runtime_file_close((int)fd));
    game_ends(&mounted, "second");
    CHECK(is("SETT02", 'b', "second"));
}
/* The new file is flushed once, before it takes the old one's place. A flush that fails is a failed save; a drive that
 * does not know the request is not. */
static void flushing(void) {
    NEED(!game_saves("SETT03", 'a', "first"));
    atomic_store(&flushes, 0); atomic_store(&flushes_in_time, 0);
    flush_save = "SETT03";
    CHECK(!game_saves("SETT03", 'b', "second") && is("SETT03", 'b', "second"));
    flush_save = NULL;
    CHECK(atomic_load(&flushes) == 1 && atomic_load(&flushes_in_time) == 1);
    flush_error = FLUSH_BROKEN;
    fails_at_end = 1;
    CHECK(!game_saves("SETT03", 'c', "third") && is("SETT03", 'b', "second") && !left("SETT03", ".new") && !left("SETT03", ".ready"));
    fails_at_end = 0;
    flush_error = FLUSH_UNKNOWN;
    CHECK(!game_saves("SETT03", 'd', "fourth") && is("SETT03", 'd', "fourth"));
    flush_error = FLUSH_UNKNOWN_TOO;
    CHECK(!game_saves("SETT03", 'e', "fifth") && is("SETT03", 'e', "fifth"));
    flush_error = 0;
}
/* The game forgets a file it was reading: it must not stand in the way of the next save. */
static void read_left_open(void) {
    NEED(!game_saves("SETT04", 'a', "first"));
    MountResult mounted;
    char byte;
    NEED(!mount_save("SETT04", MODE_RDONLY, &mounted));
    const int64_t fd = game_opens_to_read(&mounted);
    NEED(fd >= 0);
    CHECK(runtime_file_read((int)fd, &byte, 1) == 1 && !save_umount(&mounted.point));
    CHECK(runtime_file_read((int)fd, &byte, 1) == -EBADF && runtime_file_lseek((int)fd, 0, 0) == -EBADF);
    CHECK(!game_saves("SETT04", 'b', "second") && is("SETT04", 'b', "second") && !left("SETT04", ".ready"));
    CHECK(files[fd].used && !runtime_file_close((int)fd));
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
/* Held for longer: the new one waits. The game reads that one, never the older one, and can save again; the save is not
 * closed. Free again after a new start, or in the same session. */
static void held_long(void) {
    for (int same_session = 0; same_session < 2; ++same_session) {
        const char *save = same_session ? "CARR11" : "CARR10";
        NEED(!game_saves(save, 'a', "first"));
        HANDLE held = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(held != INVALID_HANDLE_VALUE);
        CHECK(!game_saves(save, 'b', "second") && holds(save, FIRST_FILE, 'a') && waits(save, 'b') && !left(save, ".new"));
        CHECK(game_reads(save) == 'b');
        CHECK(!game_saves(save, 'c', "third") && holds(save, FIRST_FILE, 'a') && waits(save, 'c') && !left(save, ".new"));
        let_go(held);
        held = hold(save, FIRST_FILE, 0); /* not even to be read: that one is not needed */
        NEED(held != INVALID_HANDLE_VALUE);
        CHECK(game_reads(save) == 'c');
        let_go(held);
        if (!same_session) restart();
        CHECK(game_reads(save) == 'c' && is(save, 'c', "third") && !left(save, ".ready"));
        CHECK(!game_saves(save, 'd', "fourth") && is(save, 'd', "fourth"));
    }
}
/* Held so that nobody can even read it, or only its content locked: a save the game knows from this session is saved all
 * the same, again and again. One it does not know, or could not read, is not touched. */
static void held_completely(void) {
    for (int way = 0; way < 4; ++way) { /* 1 and 3: only the content; 2 and 3: known from reading, not from saving */
        char save[16], path[1000];
        snprintf(save, sizeof(save), "CARR6%d", way);
        NEED(!game_saves(save, 'a', "first"));
        if (way > 1) { restart(); NEED(game_reads(save) == 'a'); }
        at_file(path, sizeof(path), save, FIRST_FILE);
        OVERLAPPED all = {0};
        HANDLE held = way % 2 ? CreateFileA(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL) : hold(save, FIRST_FILE, 0);
        NEED(held != INVALID_HANDLE_VALUE && (!(way % 2) || LockFileEx(held, LOCKFILE_EXCLUSIVE_LOCK, 0, 100000, 0, &all)));
        CHECK(!game_saves(save, 'b', "second") && waits(save, 'b') && !left(save, ".new") && game_reads(save) == 'b');
        CHECK(!game_saves(save, 'c', "third") && waits(save, 'c') && !left(save, ".new") && game_reads(save) == 'c');
        let_go(held);
        WHOLE(holds(save, FIRST_FILE, 'a') || holds(save, FIRST_FILE, 'c'));
        if (way > 1) restart();
        CHECK(game_reads(save) == 'c' && is(save, 'c', "third") && !left(save, ".ready"));
    }
    for (int read_first = 0; read_first < 3; ++read_first) { /* 2: loaded fine before, and then a later load fails */
        char save[16];
        snprintf(save, sizeof(save), "CARR7%d", read_first);
        NEED(!game_saves(save, 'a', "first"));
        restart();
        if (read_first == 2) NEED(game_reads(save) == 'a');
        HANDLE held = hold(save, FIRST_FILE, 0);
        NEED(held != INVALID_HANDLE_VALUE);
        if (read_first) CHECK(!game_reads(save));
        CHECK(game_saves(save, 'd', "default") == ERR_INTERNAL && !left(save, ".new") && !left(save, ".ready"));
        let_go(held);
        if (read_first) CHECK(game_saves(save, 'd', "default") == ERR_INTERNAL);
        CHECK(is(save, 'a', "first"));
    }
}
/* Refused once in this session, so it is not surely the player's any more. Read to its end since, or saved whole: it is
 * again, and is saved although it is held. Only looked into: not. */
static void good_again(void) {
    for (int way = -1; way < 5; ++way) { /* 4: only its last byte is read; -1: only asked for its size, at its end; 0: only a byte is read; 1: read whole; 2: saved whole; 3: read whole with a place given */
        char save[16];
        snprintf(save, sizeof(save), "CARR8%d", way + 1);
        NEED(!game_saves(save, 'a', "first"));
        HANDLE held = hold(save, FIRST_FILE, 0);
        NEED(held != INVALID_HANDLE_VALUE);
        write_in_place(1); /* the way to be refused once */
        CHECK(game_saves(save, 'x', "refused") == ERR_INTERNAL);
        write_in_place(old_way);
        CHECK(game_saves(save, 'x', "refused") == ERR_INTERNAL);
        let_go(held);
        if (way < 1 || way > 2) {
            MountResult mounted;
            char all[PART * PARTS];
            NEED(!mount_save(save, MODE_RDONLY, &mounted));
            const int64_t fd = game_opens_to_read(&mounted);
            if (way < 0) CHECK(runtime_file_lseek((int)fd, 0, 2) == PART * PARTS);
            else if (way == 4) CHECK(do_pread((int)fd, all, sizeof(all), PART * PARTS - 1) == 1);
            else CHECK(way ? do_pread((int)fd, all, sizeof(all), 0) == PART * PARTS : runtime_file_read((int)fd, all, 1) == 1);
            CHECK(!runtime_file_close((int)fd) && !save_umount(&mounted.point));
        } else if (way == 1) CHECK(game_reads(save) == 'a');
        else CHECK(!game_saves(save, 'a', "first"));
        held = hold(save, FIRST_FILE, 0);
        NEED(held != INVALID_HANDLE_VALUE);
        const int good = way > 0 && way < 4;
        if (good) CHECK(!game_saves(save, 'b', "second") && waits(save, 'b'));
        else CHECK(game_saves(save, 'b', "second") == ERR_INTERNAL && !left(save, ".ready"));
        let_go(held);
        CHECK(game_reads(save) == (good ? 'b' : 'a') && is(save, good ? 'b' : 'a', good ? "second" : "first") && !left(save, ".ready"));
    }
}
/* Deleted by the player while a new content waits: that one goes as well, or the save would be back after the next start. */
static void deleted_while_one_waits(void) {
    NEED(!game_saves("CARR90", 'a', "first"));
    HANDLE held = hold("CARR90", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    CHECK(!game_saves("CARR90", 'b', "second") && waits("CARR90", 'b'));
    DirName dir = {"CARR90"};
    const Delete order = {.user = 1, .title = &(TitleId){.data = "CUSA35521", .pad = {0}}, .dir = &dir};
    save_delete(&order);
    CHECK(waits("CARR90", 'b')); /* held: all of it stays */
    let_go(held);
    char path[1000], meta[1000];
    at(path, sizeof(path), "CARR90", "");
    at(meta, sizeof(meta), "CARR90", ".sce_sys");
    CHECK(!save_delete(&order) && !host_presence(path) && !host_presence(meta));
    restart();
    CHECK(!game_reads("CARR90"));
}
/* The new one that waits is longer than the old file: asked by name, the game hears about the new one. The old one is
 * write-protected meanwhile, so that the answers to access differ, too. */
static void other_size_waits(void) {
    NEED(!game_saves("CARR13", 'a', "first"));
    HANDLE held = hold("CARR13", FIRST_FILE, FILE_SHARE_READ);
    MountResult mounted;
    NEED(held != INVALID_HANDLE_VALUE && !mount_save("CARR13", 2, &mounted));
    int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS + 2) && !runtime_file_close((int)fd));
    game_ends(&mounted, "second");
    char guest[64], old[1000];
    GuestStat by_name = {0}, by_number = {0};
    at_file(old, sizeof(old), "CARR13", FIRST_FILE);
    NEED(!mount_save("CARR13", MODE_RDONLY, &mounted));
    snprintf(guest, sizeof(guest), "%.16s/%s", mounted.point.data, FIRST_FILE);
    NEED(SetFileAttributesA(old, FILE_ATTRIBUTE_READONLY));
    CHECK(holds("CARR13", FIRST_FILE, 'a') && left("CARR13", ".ready") == 1);
    CHECK(!runtime_file_stat(guest, &by_name) && by_name.size == PART * (PARTS + 2));
    CHECK(!do_access(guest, 0) && !do_access(guest, 2));
    fd = game_opens_to_read(&mounted);
    CHECK(fd >= 0 && !runtime_file_fstat((int)fd, &by_number) && by_number.size == PART * (PARTS + 2));
    runtime_file_close((int)fd);
    NEED(SetFileAttributesA(old, FILE_ATTRIBUTE_NORMAL));
    CHECK(!save_umount(&mounted.point));
    let_go(held);
    CHECK(!game_saves("CARR13", 'c', "third") && is("CARR13", 'c', "third") && !left("CARR13", ".ready"));
}
/* One save waits, and the process ends hard while the next one is being written: the one that waits is still the newest. */
static void hard_end_while_one_waits(void) {
    const char *const steps[] = {"opened", "half", "flushed"};
    for (int i = 0; i < 3; ++i) {
        char save[16];
        snprintf(save, sizeof(save), "CARR5%d", i);
        NEED(!game_saves(save, 'a', "first"));
        HANDLE held = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(held != INVALID_HANDLE_VALUE);
        CHECK(!game_saves(save, 'c', "second") && waits(save, 'c'));
        CHECK(child("save", steps[i], save) == 9); /* it writes 'b' */
        restart();
        CHECK(left(save, ".new") == 1 && waits(save, 'c') && title_is(save, "second") && game_reads(save) == 'c');
        let_go(held);
        CHECK(game_reads(save) == 'c' && is(save, 'c', "second") && !left(save, ".ready"));
        CHECK(!game_saves(save, 'd', "third") && is(save, 'd', "third") && !left(save, ".new"));
    }
}
/* One save waits, and the next one fails: the one that waits stays, with its title. */
static void next_one_fails(void) {
    NEED(!game_saves("CARR14", 'a', "first"));
    HANDLE held = hold("CARR14", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    CHECK(!game_saves("CARR14", 'b', "second") && waits("CARR14", 'b'));
    set_fault(ENOSPC, 0, 1, 1000000);
    CHECK(game_saves("CARR14", 'c', "third") == -ENOSPC);
    set_fault(0, 0, 0, 0);
    CHECK(waits("CARR14", 'b') && !left("CARR14", ".new") && title_is("CARR14", "second") && picture_is("CARR14", "second"));
    CHECK(game_reads("CARR14") == 'b');
    let_go(held);
    CHECK(game_reads("CARR14") == 'b' && is("CARR14", 'b', "second") && !left("CARR14", ".ready"));
}
/* The window is closed while the new file is held and closing it waits: let go in time, and not in time. */
static void closing_while_new_one_held(void) {
    NEED(!game_saves("SLID10", 'a', "first") && !game_saves("SLID11", 'a', "first"));
    CHECK(child("hold", "intime", "SLID10") == 3);
    CHECK(child("hold", "toolate", "SLID11") == 3);
    restart();
    CHECK(opens_for_reading("SLID10") && is("SLID10", 'b', "second") && !left("SLID10", ".ready"));
    CHECK(is("SLID11", 'a', "first") && left("SLID11", ".new") == 1 && !left("SLID11", ".ready"));
    CHECK(opens_for_reading("SLID11") && !game_saves("SLID11", 'c', "third") && is("SLID11", 'c', "third") && !left("SLID11", ".new"));
}
/* The holder lets others write into the file, but not replace it. */
static void holder_shares_writing(void) {
    NEED(!game_saves("CARR12", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("CARR12", 2, &mounted));
    HANDLE held = hold("CARR12", FIRST_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    NEED(held != INVALID_HANDLE_VALUE);
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS - 1));
    WHOLE(is("CARR12", 'a', "first"));
    CHECK(!game_writes(fd, 'b', 1) && !runtime_file_close((int)fd) && waits("CARR12", 'b'));
    game_ends(&mounted, "second");
    let_go(held);
    CHECK(opens_for_reading("CARR12") && is("CARR12", 'b', "second") && !left("CARR12", ".ready"));
}
/* A virus scanner opens the new file as soon as it is there and keeps it for two and a half seconds. */
static void new_one_held_shortly(void) {
    NEED(!game_saves("CPLY02", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("CPLY02", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS));
    HANDLE held = hold("CPLY02", NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    CHECK(held != INVALID_HANDLE_VALUE);
    pthread_t releaser;
    atomic_store(&released, 0);
    release_ms = 2500;
    NEED(!pthread_create(&releaser, NULL, release_soon, held));
    /* As soon as it is let go it gets its two names, one after the other: in place at once, nothing waits. */
    CHECK(!runtime_file_close((int)fd) && atomic_load(&released) && holds("CPLY02", FIRST_FILE, 'b') && !left("CPLY02", ".ready") && !left("CPLY02", ".new"));
    NEED(!pthread_join(releaser, NULL));
    release_ms = 500;
    game_ends(&mounted, "second");
    CHECK(opens_for_reading("CPLY02") && is("CPLY02", 'b', "second") && !left("CPLY02", ".ready"));
}
/* The old file is gone before the waiting one is put in place: that one is all there is. While nobody can tell whether
 * the old one is there, nothing is done. */
static void old_one_gone(void) {
    char save_folder[1000], old[1000];
    at(save_folder, sizeof(save_folder), "CARR21", "");
    at_file(old, sizeof(old), "CARR21", FIRST_FILE);
    NEED(!game_saves("CARR21", 'a', "first"));
    HANDLE held = hold("CARR21", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    CHECK(!game_saves("CARR21", 'b', "second") && waits("CARR21", 'b'));
    let_go(held);
    const Left ready = left_overs("CARR21", ".ready");
    if (!ready.count) return;
    deny("CARR21", "", "RD"); deny("CARR21", "/SAVE_000.dat", "RA");
    const int seen = host_presence(old), result = save_ready_finish(save_folder, ready.name);
    deny("CARR21", "", NULL); deny("CARR21", "/SAVE_000.dat", NULL); /* the folder first: icacls has to find the file */
    NEED(seen == -1);
    CHECK(result == EACCES && holds("CARR21", FIRST_FILE, 'a') && waits("CARR21", 'b'));
    NEED(!remove(old));
    restart();
    CHECK(opens_for_reading("CARR21") && is("CARR21", 'b', "second") && !left("CARR21", ".ready"));
}
/* The new file itself is held for too long: it can get neither name, so the save has failed. */
static void put_file(const char *path, char letter, long size) {
    FILE *f = fopen(path, "wb");
    NEED(f);
    for (long i = 0; i < size; ++i) fputc(letter + (char)(i % 7), f);
    NEED(!fclose(f));
}
static int same_file(const char *path, char letter, long size) {
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    long n = 0;
    int c, right = 1;
    while ((c = fgetc(f)) != EOF) { right &= c == letter + (char)(n % 7); ++n; }
    fclose(f);
    return right && n == size;
}
/* A save of the first versions waits, with eight digits in its name: free again, still held, and overtaken by a backup. */
static void short_name_waits(void) {
    for (int way = 0; way < 3; ++way) {
        char save[16], from[1000], to[1000], file[64], old[1000], mark[SAVE_MARK + 1];
        snprintf(save, sizeof(save), "SHRT0%d", way);
        NEED(!game_saves(save, 'a', "first"));
        HANDLE held = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(held != INVALID_HANDLE_VALUE);
        CHECK(!game_saves(save, 'b', "second"));
        const Left ready = left_overs(save, ".ready");
        NEED(ready.count == 1);
        at_file(old, sizeof(old), save, FIRST_FILE);
        NEED(save_mark(old, mark));
        snprintf(file, sizeof(file), "%s.%08x.ready", FIRST_FILE, (unsigned)save_mark_short(mark));
        at_file(from, sizeof(from), save, ready.name);
        at_file(to, sizeof(to), save, file);
        NEED(!rename(from, to));
        if (way != 1) let_go(held);
        if (way == 2) {
            char bytes[PART * PARTS];
            memset(bytes, 'c', sizeof(bytes));
            FILE *f = fopen(old, "wb");
            NEED(f && fwrite(bytes, 1, sizeof(bytes), f) == sizeof(bytes) && !fclose(f));
        }
        restart();
        CHECK(game_reads(save) == (way == 2 ? 'c' : 'b'));
        if (way == 1) {
            CHECK(left(save, ".ready") == 1 && holds(save, FIRST_FILE, 'a'));
            let_go(held);
            restart();
            CHECK(game_reads(save) == 'b');
        }
        CHECK(!left(save, ".ready") && left(save, ".unused") == (way == 2) && holds(save, FIRST_FILE, way == 2 ? 'c' : 'b'));
    }
}
/* The copy of a new file that is held: other sizes, a full drive, and names that are taken. */
static void other_sizes(void) {
    static const long sizes[] = {0, 5, 40, 65535, 65536, 65537, 200000};
    char from[1000], to[1000], copy[1100], first[1100];
    NEED(!game_saves("CPLY03", 'a', "first"));
    at_file(from, sizeof(from), "CPLY03", "over.new");
    at_file(to, sizeof(to), "CPLY03", "over");
    put_file(to, 'A', 77);
    for (size_t i = 0; i < sizeof(sizes) / sizeof(*sizes); ++i) {
        put_file(from, 'a', sizes[i]);
        CHECK(!save_copy(from, to, copy, sizeof(copy)) && same_file(copy, 'a', sizes[i]) && same_file(from, 'a', sizes[i]));
        WHOLE(same_file(to, 'A', 77));
        remove(copy);
        for (int how = NO_COPY; sizes[i] && how <= HALF_A_COPY; ++how) {
            copy_fails(how);
            CHECK(save_copy(from, to, copy, sizeof(copy)) && host_presence(copy) == 0);
            copy_fails(0);
            WHOLE(same_file(to, 'A', 77));
        }
    }
    /* One that is already there is never used for it. All nine taken: no copy. */
    snprintf(first, sizeof(first), "%s.1.new", to);
    put_file(first, 'x', 9);
    CHECK(!save_copy(from, to, copy, sizeof(copy)) && strcmp(copy, first) && same_file(first, 'x', 9));
    for (int n = 2; n < 10; ++n) { snprintf(copy, sizeof(copy), "%s.%d.new", to, n); put_file(copy, 'x', n); }
    CHECK(save_copy(from, to, copy, sizeof(copy)) && same_file(first, 'x', 9) && same_file(copy, 'x', 9));
    for (int n = 1; n < 10; ++n) { snprintf(copy, sizeof(copy), "%s.%d.new", to, n); CHECK(n == 1 || same_file(copy, 'x', n)); remove(copy); }
    remove(from);
    remove(to);
}
static void new_one_held(void) {
    NEED(!game_saves("CPLY01", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("CPLY01", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS));
    HANDLE held = hold("CPLY01", NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    ready_ms = 500;
    CHECK(held != INVALID_HANDLE_VALUE && !runtime_file_close((int)fd));
    ready_ms = 4000;
    let_go(held);
    game_ends(&mounted, "second");
    CHECK(is("CPLY01", 'b', "second") && !left("CPLY01", ".ready")); /* no name to be had: a copy of it is used */
    CHECK(!game_saves("CPLY01", 'c', "third") && is("CPLY01", 'c', "third") && !left("CPLY01", ".new"));
    /* Both held and no room for a copy: nothing can be done, the old one stays whole. The new one is held for the whole time, the old one is free. */
    for (int old_free = 0; old_free < 2; ++old_free) {
        NEED(!mount_save("CPLY01", 2, &mounted));
        const int64_t again = game_opens(&mounted, FIRST_FILE);
        CHECK(!game_writes(again, 'd', PARTS));
        held = hold("CPLY01", NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
        HANDLE both = old_free ? INVALID_HANDLE_VALUE : hold("CPLY01", FIRST_FILE, FILE_SHARE_READ);
        ready_ms = 500;
        if (!old_free) copy_fails(NO_COPY);
        CHECK(held != INVALID_HANDLE_VALUE && !runtime_file_close((int)again));
        copy_fails(0);
        ready_ms = 4000;
        let_go(both);
        CHECK(holds("CPLY01", FIRST_FILE, old_free ? 'd' : 'c'));
        let_go(held);
        CHECK(old_free || holds("CPLY01", NEW_FILE, 'd')); /* a finished save is never thrown away */
        game_ends(&mounted, old_free ? "fourth" : "lost");
        CHECK(save_told == (old_free ? 0 : ERR_INTERNAL));
        /* Both let go before the save is left: the new content comes in then, under the old title. With the old one free its
         * content is in there already, and the held one could not be cleared away: it waits for nothing and goes next time. */
        CHECK(is("CPLY01", 'd', old_free ? "fourth" : "third") && !left("CPLY01", ".ready") && left("CPLY01", ".new") == old_free);
    }
    CHECK(!game_saves("CPLY01", 'e', "fifth") && is("CPLY01", 'e', "fifth") && !left("CPLY01", ".new"));
}
/* Old and new file held while the game saves and leaves the save. Let go after that: 0 the same session opens it, 1 the
 * engine ends, 2 a new session: a .new may be half there and is not used, 3 the game saves once more while both are held. */
static void both_held(void) {
    for (int way = 0; way < 4; ++way) {
        char save[16];
        snprintf(save, sizeof(save), "BOTH0%d", way);
        NEED(!game_saves(save, 'a', "first"));
        MountResult mounted;
        NEED(!mount_save(save, 2, &mounted));
        const int64_t fd = game_opens(&mounted, FIRST_FILE);
        CHECK(!game_writes(fd, 'b', PARTS));
        HANDLE held = hold(save, NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE), old = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(held != INVALID_HANDLE_VALUE && old != INVALID_HANDLE_VALUE);
        ready_ms = 500;
        copy_fails(NO_COPY);
        CHECK(!runtime_file_close((int)fd));
        copy_fails(0);
        game_ends(&mounted, "second");
        CHECK(save_told == ERR_INTERNAL && holds(save, FIRST_FILE, 'a') && holds(save, NEW_FILE, 'b'));
        /* That one gets a name of its own beside it, and it is the newer one: the first must never come after it. */
        if (way == 3) CHECK(!game_saves(save, 'c', "third") && holds(save, NEW_FILE, 'b') && left(save, ".ready") == 1);
        ready_ms = 4000;
        let_go(held);
        let_go(old);
        if (way == 1) CHECK(runtime_finish_writing(2000, NULL) >= 0 && holds(save, FIRST_FILE, 'b'));
        atomic_store(&changes_held, 0); /* after that no save begins any more, and the process ends; this one goes on */
        if (way == 2) restart();
        CHECK(game_reads(save) == (way == 2 ? 'a' : way == 3 ? 'c' : 'b'));
        CHECK(!left(save, ".ready") && left(save, ".new") == (way >= 2) && !left(save, ".unused")); /* what is out of date goes with the next save */
        CHECK(!game_saves(save, 'd', "fourth") && is(save, 'd', "fourth") && !left(save, ".new") && !left(save, ".ready"));
    }
}
/* Writes and closes a file while its new one is held; the old one too, if held_old says so. Gives back who holds the new one. */
static HANDLE saves_while_new_one_held(const char *save, char letter, const char *title, const char *new_file, int breaks_off) {
    MountResult mounted;
    NEED(!mount_save(save, 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, letter, PARTS));
    HANDLE held = hold(save, new_file, FILE_SHARE_READ | FILE_SHARE_WRITE);
    NEED(held != INVALID_HANDLE_VALUE);
    ready_ms = 500;
    copy_fails(breaks_off ? HALF_A_COPY : NO_COPY);
    CHECK(!runtime_file_close((int)fd));
    copy_fails(0);
    ready_ms = 4000;
    game_ends(&mounted, title);
    CHECK(save_told == ERR_INTERNAL && holds(save, new_file, letter));
    return held;
}
/* Old and new one held, but there is room for a copy: that one waits under its .ready name, and the next session finds it,
 * whatever happened to this one. 0 the same session, 1 a new one, 2 the process ends hard before the copy has its name,
 * 3 just after that. */
static void copy_waits(void) {
    for (int way = 0; way < 4; ++way) {
        char save[16];
        snprintf(save, sizeof(save), "COPY0%d", way);
        NEED(!game_saves(save, 'a', "first"));
        HANDLE old = hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(old != INVALID_HANDLE_VALUE);
        if (way >= 2) CHECK(child("copy", way == 2 ? "copied" : "ready", save) == 9);
        else {
            MountResult mounted;
            NEED(!mount_save(save, 2, &mounted));
            const int64_t fd = game_opens(&mounted, FIRST_FILE);
            CHECK(!game_writes(fd, 'b', PARTS));
            HANDLE held = hold(save, NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
            NEED(held != INVALID_HANDLE_VALUE);
            ready_ms = 500;
            CHECK(!runtime_file_close((int)fd));
            ready_ms = 4000;
            game_ends(&mounted, "second");
            CHECK(!save_told && waits(save, 'b') && title_is(save, "second"));
            let_go(held);
        }
        WHOLE(holds(save, FIRST_FILE, 'a'));
        if (way) restart();
        let_go(old);
        CHECK(game_reads(save) == (way == 2 ? 'a' : 'b') && !left(save, ".ready") && !left(save, ".unused"));
        CHECK(!game_saves(save, 'c', "third") && is(save, 'c', "third") && !left(save, ".new") && !left(save, ".ready"));
    }
}
/* All ten names for a new file are there and held: the game hears that it can't be written, and none of them is emptied. */
static void ten_names_taken(void) {
    NEED(!game_saves("NAME01", 'a', "first"));
    char path[1000], other[1100];
    HANDLE held[10];
    at_file(path, sizeof(path), "NAME01", FIRST_FILE);
    for (int n = 0; n < 10; ++n) {
        if (n) snprintf(other, sizeof(other), "%s.%d.new", path, n);
        else snprintf(other, sizeof(other), "%s.new", path);
        put_file(other, 'x', 50 + n);
        held[n] = CreateFileA(other, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
        NEED(held[n] != INVALID_HANDLE_VALUE);
    }
    MountResult mounted;
    NEED(!mount_save("NAME01", 2, &mounted));
    CHECK(game_opens(&mounted, FIRST_FILE) == -EACCES);
    save_umount(&mounted.point);
    WHOLE(holds("NAME01", FIRST_FILE, 'a'));
    for (int n = 0; n < 10; ++n) {
        if (n) snprintf(other, sizeof(other), "%s.%d.new", path, n);
        else snprintf(other, sizeof(other), "%s.new", path);
        CHECK(same_file(other, 'x', 50 + n));
        let_go(held[n]);
    }
    CHECK(!game_saves("NAME01", 'b', "second") && is("NAME01", 'b', "second") && !left("NAME01", ".new"));
}
static HANDLE met;
static void lets_go_and_another_save_is_opened(void) { let_go(met); runtime_file_saves_finish(); }
static const char *met_save;
static HANDLE met_reader;
static void an_older_one_gets_its_place_and_is_read(void) { /* another content under the old name, with another mark, and somebody holds it */
    char path[1000];
    let_go(met);
    at_file(path, sizeof(path), met_save, FIRST_FILE);
    put_file(path, 'q', 33);
    met_reader = hold(met_save, FIRST_FILE, FILE_SHARE_READ);
}
/* While the copy is made, the old file becomes another one and is held: the copy waits by the mark the file has THEN. */
static void old_one_changes_meanwhile(void) {
    met_save = "COPY08";
    NEED(!game_saves(met_save, 'a', "first"));
    met = INVALID_HANDLE_VALUE;
    meet_at = "copied"; meet = an_older_one_gets_its_place_and_is_read;
    MountResult mounted;
    NEED(!mount_save(met_save, 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    CHECK(!game_writes(fd, 'b', PARTS));
    HANDLE held = hold(met_save, NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    NEED(held != INVALID_HANDLE_VALUE);
    ready_ms = 500;
    CHECK(!runtime_file_close((int)fd) && !meet_at[0]);
    ready_ms = 4000;
    game_ends(&mounted, "second");
    CHECK(waits(met_save, 'b'));
    let_go(held); let_go(met_reader);
    restart();
    CHECK(game_reads(met_save) == 'b' && !left(met_save, ".unused") && !left(met_save, ".ready"));
}
static void this_save_is_opened(void) { CHECK(game_reads(met_save) == 'b'); } /* the older one gets its place */
static MountResult met_mounted;
static int64_t met_fd;
static void this_save_is_being_read(void) { NEED(!mount_save(met_save, MODE_RDONLY, &met_mounted)); met_fd = game_opens_to_read(&met_mounted); CHECK(met_fd >= 0); }
static atomic_int busy_now;
static void *another_thread_is_at_it(void *unused) {
    pthread_mutex_lock(&save_waiting.lock); atomic_store(&busy_now, 1);
    Sleep(900); /* closing waits for half a second without a change first */
    pthread_mutex_unlock(&save_waiting.lock);
    return unused;
}
/* An older save must never come after a newer one, and the newest must get its place. 0: the older one is let go while the newer
 * one waits for the old file, and just then another save is opened. 1: the older one has its .ready name and gets its place
 * first. 2: the copy broke off in the middle. 3: somebody takes the new file away. 4: as 1, but the game ends
 * hard: the older one is all the next session may use. 5: as 1, both let go at once, and while the newest is being put in place
 * another thread opens this save. 6: the game is closed while another thread is just at the list: the last chance.
 * 7: as 5, but the other thread is still reading: the newest waits, by the mark the file has now. */
static void newest_wins(void) {
    for (int way = 0; way < 8; ++way) {
        char save[16];
        snprintf(save, sizeof(save), "NEWS0%d", way);
        NEED(!game_saves(save, 'a', "first"));
        HANDLE old = way == 2 ? INVALID_HANDLE_VALUE : hold(save, FIRST_FILE, FILE_SHARE_READ);
        NEED(way == 2 || old != INVALID_HANDLE_VALUE);
        if (way == 0) {
            met = saves_while_new_one_held(save, 'b', "second", NEW_FILE, 0);
            meet_at = "ready"; meet = lets_go_and_another_save_is_opened;
            CHECK(!game_saves(save, 'c', "third") && !meet_at[0] && waits(save, 'c'));
            let_go(old);
        } else if (way == 1 || way == 4 || way == 5 || way == 7) {
            CHECK(!game_saves(save, 'b', "second") && waits(save, 'b'));
            HANDLE held = saves_while_new_one_held(save, 'c', "third", NEW_FILE, 0);
            CHECK(waits(save, 'b'));
            if (way == 4) restart();
            let_go(old);
            if (way == 5) {
                let_go(held);
                met_save = save; meet_at = "marked"; meet = this_save_is_opened;
                runtime_file_saves_finish();
                CHECK(!meet_at[0] && holds(save, FIRST_FILE, 'c'));
            } else if (way == 7) {
                char path[1000], ready[1100];
                at_file(path, sizeof(path), save, FIRST_FILE);
                let_go(held);
                met_save = save; meet_at = "marked"; meet = this_save_is_being_read;
                runtime_file_saves_finish();
                CHECK(!meet_at[0] && holds(save, FIRST_FILE, 'b') && waits(save, 'c') && save_waits(path, ready, sizeof(ready)) && !left(save, ".unused"));
                runtime_file_close((int)met_fd);
                CHECK(!save_umount(&met_mounted.point) && holds(save, FIRST_FILE, 'c'));
            } else CHECK(game_reads(save) == 'b' && holds(save, FIRST_FILE, 'b')); /* the newest that can be had */
            if (way != 5 && way != 7) let_go(held);
        } else if (way == 6) {
            let_go(saves_while_new_one_held(save, 'c', "second", NEW_FILE, 0)); let_go(old);
            pthread_t other;
            atomic_store(&busy_now, 0);
            NEED(!pthread_create(&other, NULL, another_thread_is_at_it, NULL));
            while (!atomic_load(&busy_now)) usleep(1000);
            CHECK(runtime_finish_writing(2000, NULL) >= 0 && holds(save, FIRST_FILE, 'c'));
            atomic_store(&changes_held, 0);
            NEED(!pthread_join(other, NULL));
        } else if (way == 2) {
            HANDLE held = saves_while_new_one_held(save, 'c', "second", NEW_FILE, 1);
            WHOLE(holds(save, FIRST_FILE, 'a')); /* nobody writes into the old one */
            let_go(held);
        } else {
            char path[1000];
            HANDLE held = saves_while_new_one_held(save, 'b', "second", NEW_FILE, 0);
            let_go(held); let_go(old);
            at_file(path, sizeof(path), save, NEW_FILE);
            NEED(!remove(path));
            MountResult mounted;
            NEED(!mount_save(save, 2, &mounted));
            const int64_t fd = game_opens(&mounted, FIRST_FILE);
            CHECK(left(save, ".new") == 1 && !runtime_file_save_waits(path)); /* a new one is being written under this name */
            CHECK(!game_writes(fd, 'c', PARTS) && !runtime_file_close((int)fd));
            game_ends(&mounted, "third");
        }
        CHECK(game_reads(save) == (way == 4 ? 'b' : 'c') && holds(save, FIRST_FILE, way == 4 ? 'b' : 'c'));
        CHECK(!left(save, ".ready") && !left(save, ".unused"));
        CHECK(!game_saves(save, 'd', "fourth") && is(save, 'd', "fourth") && !left(save, ".new") && !left(save, ".ready"));
    }
}
/* The player has put back a backup before the next start: it stays, even one of the same size. What waited gets a name
 * that nobody looks at any more, and does not close the save if it is held. */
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
    const Left unused = left_overs("CARR20", ".unused");
    CHECK(holds("CARR20", FIRST_FILE, 'c') && !left("CARR20", ".ready") && unused.count == 1 && holds("CARR20", unused.name, 'b'));
    CHECK(!save_umount(&mounted.point));
    held = hold("CARR20", unused.name, 0);
    CHECK(held != INVALID_HANDLE_VALUE && game_reads("CARR20") == 'c');
    let_go(held);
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
    CHECK(child("save", "half", "CARR40") == 9);
    WHOLE(holds("CARR40", FIRST_FILE, 'a'));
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
    CHECK(game_saves("SETT50", 'b', "second") == -EACCES && !left("SETT50", ".new"));
    WHOLE(is("SETT50", 'a', "first")); /* the old way gave the old content the new title */
    NEED(SetFileAttributesA(path, FILE_ATTRIBUTE_NORMAL));
    CHECK(!game_saves("SETT50", 'c', "third") && is("SETT50", 'c', "third"));
    deny("SETT51", "", "WD");
    const int64_t told = game_saves("SETT51", 'b', "second");
    deny("SETT51", "", NULL);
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
    fails_at_end = 1;
    CHECK(!game_saves("LONG01", 'b', "second") && holds("LONG01", FIRST_FILE, 'a'));
    fails_at_end = 0;
    /* The path is too long for a waiting one: the finished one stays under its first name. It is never thrown away. */
    CHECK(left("LONG01", ".ready") + left("LONG01", ".new") == 1 && (left("LONG01", ".ready") || holds("LONG01", NEW_FILE, 'b')));
    CHECK(title_is("LONG01", left("LONG01", ".ready") ? "second" : "first"));
    let_go(held);
    restart();
    CHECK(!game_saves("LONG01", 'c', "third") && is("LONG01", 'c', "third") && !left("LONG01", ".new"));
    runtime_file_configure(app0, user);
}
#endif

/* The game in a process of its own. */
static void *child_saves(void *save) { game_saves(save, 'b', "second"); return NULL; }
#ifdef _WIN32
static HANDLE new_file;
static atomic_int new_file_held;
static void *child_waits(void *save) {
    MountResult mounted;
    NEED(!mount_save(save, 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    NEED(!game_writes(fd, 'b', PARTS));
    new_file = hold(save, NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    atomic_store(&new_file_held, 1);
    runtime_file_close((int)fd);
    game_ends(&mounted, "second");
    return NULL;
}
#endif
static int run_child(const char *what, const char *how, char *save) {
    if (!strcmp(what, "save")) { end_at = how; return game_saves(save, 'b', "second") ? 5 : 0; }
#ifdef _WIN32
    if (!strcmp(what, "copy")) { end_at = how; ready_ms = 500; child_waits(save); return 5; }
    if (!strcmp(what, "hold")) {
        const int late = !strcmp(how, "toolate");
        pthread_t game, releaser;
        NEED(!pthread_create(&game, NULL, child_waits, save));
        for (int i = 0; !atomic_load(&new_file_held); ++i) { NEED(i < 5000); usleep(1000); }
        if (new_file == INVALID_HANDLE_VALUE) return 5;
        release_ms = 2500;
        if (!late) NEED(!pthread_create(&releaser, NULL, release_soon, new_file));
        if (runtime_finish_writing(late ? 2000 : 12000, NULL) != (late ? -1 : 1)) return 6;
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
/* What the old way of writing shows in a test; NEITHER: the switch makes no difference there, or is the test itself. */
enum { DAMAGE, SWITCH, NEITHER };
static const struct { const char *name; void (*run)(void); int shows; } tests[] = {
    {"untouched until complete", untouched_until_complete, DAMAGE}, {"failed writes", failed_writes, DAMAGE},
    {"hard ends", hard_ends, DAMAGE}, {"left open", left_open, DAMAGE}, {"two files", two_files, DAMAGE},
    {"new save fails", new_save_fails, DAMAGE}, {"closing", closing, DAMAGE}, {"failed, then good", failed_then_good, DAMAGE},
    {"flushing", flushing, SWITCH}, {"read left open", read_left_open, NEITHER}, {"switched off", switched_off, NEITHER},
#ifdef _WIN32
    {"other size waits", other_size_waits, SWITCH}, {"hard end while one waits", hard_end_while_one_waits, SWITCH},
    {"next one fails", next_one_fails, SWITCH}, {"closing, new one held", closing_while_new_one_held, SWITCH},
    {"held shortly", held_shortly, SWITCH}, {"held long", held_long, SWITCH}, {"held completely", held_completely, SWITCH}, {"good again", good_again, SWITCH}, {"deleted while one waits", deleted_while_one_waits, SWITCH}, {"holder shares writing", holder_shares_writing, DAMAGE},
    {"new one held shortly", new_one_held_shortly, SWITCH}, {"new one held", new_one_held, SWITCH}, {"both held", both_held, NEITHER}, {"copy waits", copy_waits, NEITHER}, {"ten names taken", ten_names_taken, NEITHER}, {"old one changes", old_one_changes_meanwhile, NEITHER}, {"newest wins", newest_wins, NEITHER}, {"other sizes", other_sizes, NEITHER}, {"short name waits", short_name_waits, NEITHER},
    {"old one gone", old_one_gone, SWITCH}, {"backup restored", backup_restored, SWITCH}, {"two kinds", two_kinds, SWITCH},
    {"left-over locked", left_over_locked, DAMAGE}, {"write-protected", write_protected, DAMAGE}, {"long path", long_path, SWITCH},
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
        if (old_way && tests[i].shows == NEITHER) continue;
        bad = damage = 0;
        restart();
        tests[i].run();
        const int right = !old_way ? !bad : tests[i].shows == DAMAGE ? damage > 0 : bad > 0;
        fprintf(stderr, "%s: %s, %d checks failed%s\n", right ? "right" : "WRONG", tests[i].name, bad,
                !old_way ? "" : tests[i].shows == DAMAGE ? ", with real damage" : ", it only notices the switch");
        wrong += !right; ++count;
    }
    if (!old_way && atomic_load(&changes_running)) { fprintf(stderr, "WRONG: a change is still counted, closing would wait for it\n"); ++wrong; }
    fprintf(stderr, "save replacement: %d of %d tests as expected\n", count - wrong, count);
    return wrong != 0;
}
