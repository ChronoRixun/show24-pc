/* A file of a save is written beside the old one and takes its place only when it is complete. A power cut, a crash or a
 * full drive in the middle leaves the old one as it was. Both kinds of file lie in the save's own folder:
 *   NAME.new            being written, or left over from an end in the middle. Never read; the next save throws it away.
 *   NAME.<mark>.ready   complete. Every new file gets this name first and then its place: drives without a journal (exFAT,
 *                       FAT32) take the old name away before they give it again, and a power cut there leaves this one. It
 *                       also waits here while another program does not let go of the old file. It is put in place when the
 *                       save is opened again. Until that works the game reads this one, and its next save replaces it. The mark
 *                       stands for the old file's size and time. If the old file is gone, this one is all there is.
 *   NAME.<mark>.unused  was .ready, but the old file has changed since: the player has put back a backup. Never touched.
 * BB_SAVE_REPLACE=0 empties the file and writes in place, as before; what is left over is still looked after. */
#ifndef BB_SAVE_REPLACE_H
#define BB_SAVE_REPLACE_H
#include "runtime.h"
#include "host_path.h"
#include <errno.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

/* tests/test_save_replace.c ends the process here, and waits for a shorter time. */
#ifndef SAVE_STEP
#define SAVE_STEP(step) ((void)0)
#endif
#ifndef SAVE_READY_MS
#define SAVE_READY_MS 7000
#endif

typedef struct { char target[1024], temp[1040]; } SaveReplace;

static inline int save_replace_on(void) {
    const char *setting = getenv("BB_SAVE_REPLACE");
    return !setting || setting[0] != '0';
}
static inline int save_ends(const char *name, const char *end) {
    const size_t n = strlen(name), m = strlen(end);
    return n > m && !strcmp(name + n - m, end);
}
static inline int save_left_over(const char *name) {
    return save_ends(name, ".new") || save_ends(name, ".ready") || save_ends(name, ".unused");
}

/* Size and time of a file in one number; one that is not there has a number, too. 0: nobody can tell. */
static inline uint32_t save_mark(const char *path) {
    uint64_t about[2] = {0, 0};
#ifdef _WIN32
    WIN32_FILE_ATTRIBUTE_DATA data;
    if (GetFileAttributesExA(path, GetFileExInfoStandard, &data)) {
        about[0] = (uint64_t)data.nFileSizeHigh << 32 | data.nFileSizeLow;
        about[1] = (uint64_t)data.ftLastWriteTime.dwHighDateTime << 32 | data.ftLastWriteTime.dwLowDateTime;
    } else if (host_presence(path)) return 0;
#else
    struct stat info;
    if (!stat(path, &info)) {
        about[0] = (uint64_t)info.st_size;
        about[1] = (uint64_t)info.st_mtim.tv_sec * 1000000000 + (uint64_t)info.st_mtim.tv_nsec;
    } else if (host_presence(path)) return 0;
#endif
    uint64_t key = UINT64_C(14695981039346656037);
    for (int i = 0; i < 16; ++i) key = (key ^ (about[i / 8] >> (i % 8 * 8) & 255)) * UINT64_C(1099511628211);
    return (uint32_t)(key >> 32) | 1;
}

/* 1: a newer content of this file waits beside it. */
static inline int save_waits(const char *path, char *ready, size_t size) {
    const uint32_t mark = save_mark(path);
    return mark && (size_t)snprintf(ready, size, "%s.%08x.ready", path, (unsigned)mark) < size && host_presence(ready) > 0;
}
enum { SAVE_WAITS = -1 }; /* no errno value */
/* Something that is left over in the folder of a save. A complete one is put in place. 0: nothing is in the way.
 * SAVE_WAITS: the old file still can't be replaced, save_waits() finds the new one. EACCES: it would not. */
static inline int save_ready_finish(const char *folder, const char *name) {
    const size_t n = strlen(name), tail = sizeof(".12345678.ready") - 1;
    if (n <= tail || !save_ends(name, ".ready") || name[n - tail] != '.') return 0;
    char ready[1400], target[1400];
    if ((size_t)snprintf(ready, sizeof(ready), "%s/%s", folder, name) >= sizeof(ready)) return 0;
    snprintf(target, sizeof(target), "%s/%.*s", folder, (int)(n - tail), name);
    const int there = host_presence(target);
    const uint32_t mark = there < 0 ? 0 : save_mark(target);
    if (!mark) return EACCES;
    const char *slash = strrchr(folder, '/'), *save = slash ? slash + 1 : folder;
    const int same = mark == (uint32_t)strtoul(name + n - tail + 1, NULL, 16);
    if (there && !same) {
        char unused[1410];
        snprintf(unused, sizeof(unused), "%.*s.unused", (int)(strlen(ready) - strlen(".ready")), ready);
        if (!host_rename(ready, unused, 1))
            printf("Runtime: %s/%s is left from an earlier save, but the save has changed since; it is kept as .unused\n", save, name);
        return 0;
    }
    /* Not there any more: put in place by another thread just now. */
    if (host_rename(ready, target, 1) && host_presence(ready)) return same ? SAVE_WAITS : EACCES;
    printf("Runtime: save data '%s': the content that was waiting is in place now (%.*s)\n", save, (int)(n - tail), name);
    return 0;
}
/* For dir_list(), when a save is opened for writing. */
static inline int save_new_remove(void *folder, const char *name, unsigned char type) {
    (void)type;
    char path[1400], target[1400];
    if (!save_ends(name, ".new") || (size_t)snprintf(path, sizeof(path), "%s/%s", (const char *)folder, name) >= sizeof(path)) return 0;
    snprintf(target, sizeof(target), "%.*s", (int)(strlen(path) - strlen(".new")), path);
    size_t n = strlen(target);
    if (n > 2 && target[n - 2] == '.' && target[n - 1] >= '1' && target[n - 1] <= '9') target[n - 2] = 0; /* NAME.1.new */
    if (host_presence(target) > 0) remove(path); /* without the file itself this may be all there is */
    return 0;
}

/* The game wants to empty this file: finds the name for the new one beside it. 0, or an errno value as open() would
 * give it for the file itself. flags are the game's. */
static inline int save_replace_begin(const char *path, int flags, SaveReplace **out) {
    struct stat info = {0};
    const int there = !stat(path, &info) ? 1 : host_presence(path);
    if (S_ISDIR(info.st_mode)) return EISDIR;
    if (there > 0 && access(path, 2)) return EACCES; /* write-protected: the game hears it now, as ever */
    if (there && (flags & 0x800)) return EEXIST;
    if (!there && !(flags & 0x200)) return ENOENT;
    SaveReplace *r = malloc(sizeof(*r));
    if (!r) return ENOMEM;
    snprintf(r->target, sizeof(r->target), "%s", path);
    for (int n = 0; n < 10; ++n) { /* what is left over can be held by another program, too */
        if (n) snprintf(r->temp, sizeof(r->temp), "%s.%d.new", path, n);
        else snprintf(r->temp, sizeof(r->temp), "%s.new", path);
        if (there > 0) remove(r->temp);
        if (!host_presence(r->temp)) break;
    }
    *out = r;
    return 0;
}
/* 0: on the drive, or the drive can't tell (some network and virtual ones don't know the request). -1: it failed.
 * Not by _commit(): that one does not pass on why. */
static inline int save_flush(int h) {
#ifdef _WIN32
    if (FlushFileBuffers((HANDLE)_get_osfhandle(h))) return 0;
    const int error = (int)GetLastError(), unknown = error == ERROR_INVALID_FUNCTION || error == ERROR_NOT_SUPPORTED;
#else
    if (!fsync(h)) return 0;
    const int error = errno, unknown = error == EINVAL || error == ENOTSUP;
#endif
    static atomic_int told;
    if (!unknown) printf("Runtime: a save could NOT be flushed to the drive (error %d)\n", error);
    else if (!atomic_exchange(&told, 1)) printf("Runtime: the drive with the saves can't be told to flush (error %d); saving goes on without\n", error);
    return unknown ? 0 : -1;
}
/* The new file is complete, but somebody holds it, most likely a virus scanner: this waits longer than for the old one,
 * 8 seconds with the last round. With the second before and the title after it that is less than the 12 seconds closing
 * waits, but not if writing had to be tried again for up to 10 seconds before: then the process can end first. The old
 * save stays, the new one is lost. */
static inline int save_keep(const char *temp, const char *ready) {
#ifdef _WIN32
    const long long began = host_clock_ms();
    while (host_rename(temp, ready, HOST_TRIES)) {
        const DWORD error = GetLastError();
        if (error != ERROR_ACCESS_DENIED && error != ERROR_SHARING_VIOLATION && error != ERROR_LOCK_VIOLATION) return -1;
        if (host_clock_ms() - began >= SAVE_READY_MS) return -1;
    }
    return 0;
#else
    return host_rename(temp, ready, 1);
#endif
}
/* Closes h and frees r. No lock may be held: this waits up to a second for the old file, and longer for the new one.
 * 0: the new file is in place. 1: it is complete and waits. -1: the old one stays, the new one is gone. */
static inline int save_replace_end(SaveReplace *r, int h, int failed) {
    if (!failed && save_flush(h)) failed = 1;
    if (close(h)) failed = 1;
    SAVE_STEP("flushed");
    const uint32_t mark = failed ? 0 : save_mark(r->target);
    char ready[1060];
    snprintf(ready, sizeof(ready), "%s.%08x.ready", r->target, (unsigned)mark);
    int result = -1;
    if (mark && !save_keep(r->temp, ready)) { /* an earlier one that waited for the same old file goes with that */
        SAVE_STEP("ready");
        result = host_rename(ready, r->target, HOST_TRIES) ? 1 : 0;
    } else if (!failed && !host_rename(r->temp, r->target, HOST_TRIES)) result = 0; /* the path is too long for that name */
    else remove(r->temp);
    if (!result) SAVE_STEP("renamed");
    free(r);
    return result;
}
#endif
