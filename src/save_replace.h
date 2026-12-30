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
#include <fcntl.h>
#include <pthread.h>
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
#define SAVE_READY_MS 4000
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

/* Time (in 100 ns) and size of a file as they stand in a name; zeros for one that is not there. 0: nobody can tell. */
enum { SAVE_MARK = 26 };
static inline int save_mark(const char *path, char mark[SAVE_MARK + 1]) {
    uint64_t size = 0, time = 0;
    mark[0] = 0;
#ifdef _WIN32
    WIN32_FILE_ATTRIBUTE_DATA data;
    if (GetFileAttributesExA(path, GetFileExInfoStandard, &data)) {
        size = (uint64_t)data.nFileSizeHigh << 32 | data.nFileSizeLow;
        time = (uint64_t)data.ftLastWriteTime.dwHighDateTime << 32 | data.ftLastWriteTime.dwLowDateTime;
    } else if (host_presence(path)) return 0;
#else
    struct stat info;
    if (!stat(path, &info)) {
        size = (uint64_t)info.st_size;
        time = (uint64_t)info.st_mtim.tv_sec * 10000000 + (uint64_t)info.st_mtim.tv_nsec / 100;
    } else if (host_presence(path)) return 0;
#endif
    snprintf(mark, SAVE_MARK + 1, "%016llx%010llx", (unsigned long long)time, (unsigned long long)(size & UINT64_C(0xffffffffff)));
    return 1;
}
/* The same file, by its marks: a ZIP file, a USB stick or a sync service keeps its time only to a second or two. Such a time
 * shows it, it ends on whole hundredths; a file that was really written anew does not. */
static inline int save_same(const char *a, const char *b) {
    if (strncmp(a + 16, b + 16, SAVE_MARK - 16)) return 0;
    char first[17], second[17];
    snprintf(first, sizeof(first), "%.16s", a); snprintf(second, sizeof(second), "%.16s", b);
    const uint64_t x = strtoull(first, NULL, 16), y = strtoull(second, NULL, 16);
    return x == y || ((x > y ? x - y : y - x) <= 20000000 && (!(x % 100000) || !(y % 100000)));
}

/* 1: a newer content of this file waits beside it. */
static inline int save_waits(const char *path, char *ready, size_t size) {
    char mark[SAVE_MARK + 1];
    return save_mark(path, mark) && (size_t)snprintf(ready, size, "%s.%s.ready", path, mark) < size && host_presence(ready) > 0;
}
enum { SAVE_WAITS = -1 }; /* no errno value */
/* The first versions wrote eight digits instead, made from the same size and time: a save of theirs may still be waiting. */
static inline uint32_t save_mark_short(const char *mark) {
    char time[17];
    snprintf(time, sizeof(time), "%.16s", mark);
    const uint64_t about[2] = {strtoull(mark + 16, NULL, 16), strtoull(time, NULL, 16)};
    uint64_t key = UINT64_C(14695981039346656037);
    for (int i = 0; i < 16; ++i) key = (key ^ (about[i / 8] >> (i % 8 * 8) & 255)) * UINT64_C(1099511628211);
    return (uint32_t)(key >> 32) | 1;
}
/* Something that is left over in the folder of a save. A complete one is put in place. 0: nothing is in the way.
 * SAVE_WAITS: the old file still can't be replaced, save_waits() finds the new one. EACCES: it would not. */
static inline int save_ready_finish(const char *folder, const char *name) {
    const size_t n = strlen(name), full = 1 + SAVE_MARK + sizeof(".ready") - 1, eight = sizeof(".12345678.ready") - 1;
    const int is_full = n > full && name[n - full] == '.';
    const size_t tail = is_full ? full : eight;
    if (n <= tail || !save_ends(name, ".ready") || name[n - tail] != '.') return 0;
    char ready[1400], target[1400];
    if ((size_t)snprintf(ready, sizeof(ready), "%s/%s", folder, name) >= sizeof(ready)) return 0;
    snprintf(target, sizeof(target), "%s/%.*s", folder, (int)(n - tail), name);
    const int there = host_presence(target);
    char mark[SAVE_MARK + 1];
    if (there < 0 || !save_mark(target, mark)) return EACCES;
    const char *slash = strrchr(folder, '/'), *save = slash ? slash + 1 : folder;
    const char *was = name + n - tail + 1;
    const int same = is_full ? save_same(was, mark) : (uint32_t)strtoul(was, NULL, 16) == save_mark_short(mark);
    if (there && !same) {
        char unused[1410];
        snprintf(unused, sizeof(unused), "%.*s.unused", (int)(strlen(ready) - strlen(".ready")), ready);
        if (!host_rename(ready, unused, 1))
            printf("Runtime: %s/%s is left from an earlier save, but the save has changed since; it is kept as .unused\n", save, name);
        return 0;
    }
    /* Not there any more: put in place by another thread just now. */
    if (host_rename(ready, target, 1) && host_presence(ready)) {
        if (!same) return EACCES;
        if (is_full && !strncmp(was, mark, SAVE_MARK)) return SAVE_WAITS;
        /* Still waiting, and the old file's time has been rounded or the name is a short one: save_waits() looks for the time it has now. */
        char now[1400];
        snprintf(now, sizeof(now), "%s.%s.ready", target, mark);
        return host_rename(ready, now, 1) ? EACCES : SAVE_WAITS;
    }
    printf("Runtime: save data '%s': the content that was waiting is in place now (%.*s)\n", save, (int)(n - tail), name);
    return 0;
}
/* The saves that wait in this session, at most one for each file: always its newest. ready: the name it waits under. from:
 * it could not even get that one, because the new file is held, too, and lies there under its first name. Only this session
 * knows that such a .new is complete: one from an earlier session may be half and is never used. It gets its .ready name when
 * it is let go, by the mark the old file has THEN: until then an older one that waited may have taken that place, or writing
 * over it broke off. Only runtime_file.c fills this list and asks it. */
static struct {
    struct { char target[1024], ready[1080], from[1040], mark[SAVE_MARK + 1]; } save[16]; /* mark: only for the log */
    atomic_int count;
    pthread_mutex_t lock;
} save_waiting = {.lock = PTHREAD_MUTEX_INITIALIZER};
static inline void save_waiting_drop(int i) { /* under the lock */
    const int last = atomic_load(&save_waiting.count) - 1;
    if (i != last) save_waiting.save[i] = save_waiting.save[last];
    atomic_store(&save_waiting.count, last);
}
static inline void save_waiting_note(const char *target, const char *ready, const char *from) {
    pthread_mutex_lock(&save_waiting.lock);
    const int n = atomic_load(&save_waiting.count);
    if (n < 16) { /* more than that are put in place when they are opened, as ever */
        snprintf(save_waiting.save[n].target, sizeof(save_waiting.save[n].target), "%s", target);
        snprintf(save_waiting.save[n].ready, sizeof(save_waiting.save[n].ready), "%s", ready);
        snprintf(save_waiting.save[n].from, sizeof(save_waiting.save[n].from), "%s", from);
        (void)save_mark(target, save_waiting.save[n].mark);
        atomic_store(&save_waiting.count, n + 1);
    }
    pthread_mutex_unlock(&save_waiting.lock);
}
/* Is this .new a complete one that waits? Then nobody may clear it away or write into it. */
static inline int save_waiting_new(const char *path) {
    int found = 0;
    pthread_mutex_lock(&save_waiting.lock);
    for (int i = atomic_load(&save_waiting.count); i-- > 0;) {
        if (strcmp(save_waiting.save[i].from, path)) continue;
        if (host_presence(path)) found = 1;
        else save_waiting_drop(i); /* somebody took it away: the next file of this name is not complete */
    }
    pthread_mutex_unlock(&save_waiting.lock);
    return found;
}
/* A newer one of this file is complete: from now on nothing older may come after it. A .ready one stays for a crash in the
 * next moment; the newer one gets the same name, or takes its place later. */
static inline void save_waiting_older(const char *target) {
    pthread_mutex_lock(&save_waiting.lock);
    for (int i = atomic_load(&save_waiting.count); i-- > 0;) {
        if (strcmp(save_waiting.save[i].target, target)) continue;
        if (save_waiting.save[i].from[0]) remove(save_waiting.save[i].from);
        save_waiting_drop(i);
    }
    pthread_mutex_unlock(&save_waiting.lock);
}
/* wait_ms: at the end of the process this is the last chance, so it waits for another thread that is just at it; not for
 * long, because closing must not get stuck on a drive that does not answer. */
static inline void save_waiting_finish(int wait_ms) {
    if (!atomic_load(&save_waiting.count)) return;
    while (pthread_mutex_trylock(&save_waiting.lock)) {
        if (wait_ms <= 0) return;
        usleep(10000);
        wait_ms -= 10;
    }
    for (int i = atomic_load(&save_waiting.count); i-- > 0;) {
        char *target = save_waiting.save[i].target, *ready = save_waiting.save[i].ready, *from = save_waiting.save[i].from;
        char mark[SAVE_MARK + 1], *slash;
        int waits = 0;
        if (from[0] && !host_presence(from)) ready[0] = 0;
        else if (from[0]) {
            waits = !save_mark(target, mark);
            SAVE_STEP("marked");
            if (!waits) {
                snprintf(ready, sizeof(save_waiting.save[i].ready), "%s.%s.ready", target, mark);
                waits = host_rename(from, ready, 1) != 0;
            }
            if (!waits) {
                from[0] = 0;
                if (strcmp(mark, save_waiting.save[i].mark)) printf("Runtime: %s has changed while a newer save was waiting for it; the newer one takes its place\n", target);
                /* Straight on: this is the newest, whatever another thread has put there since the mark was taken. */
                if (!host_rename(ready, target, 1)) {
                    printf("Runtime: %s: the content that was waiting is in place now\n", target);
                    ready[0] = 0;
                } else { /* held, perhaps by that thread, which reads it: this one waits under the mark the old file has now */
                    char now[SAVE_MARK + 1], again[sizeof(save_waiting.save[i].ready)];
                    if (save_mark(target, now) && strcmp(now, mark)) {
                        snprintf(again, sizeof(again), "%s.%s.ready", target, now);
                        if (!host_rename(ready, again, 1)) strcpy(ready, again);
                    }
                    waits = 1;
                }
            }
        }
        if (!waits && (slash = strrchr(ready, '/')) && host_presence(ready) > 0) {
            *slash = 0;
            waits = save_ready_finish(ready, slash + 1);
            *slash = '/';
        }
        if (!waits) save_waiting_drop(i);
    }
    pthread_mutex_unlock(&save_waiting.lock);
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
    int n = 0;
    for (; n < 10; ++n) { /* what is left over can be held by another program, too */
        if (n) snprintf(r->temp, sizeof(r->temp), "%s.%d.new", path, n);
        else snprintf(r->temp, sizeof(r->temp), "%s.new", path);
        if (there > 0 && !save_waiting_new(r->temp)) remove(r->temp);
        if (!host_presence(r->temp)) break;
    }
    if (n == 10) { /* one of them may be the only copy of a finished save: none is emptied */
        printf("Runtime: %s can't be saved, ten new ones beside it are all in use\n", path);
        free(r);
        return EACCES;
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
 * 5 seconds with the last round; after that a copy takes its way. With up to 4 seconds for that and the title after it this
 * is less than the 12 seconds closing waits, but not if writing had to be tried again for up to 10 seconds before: then the
 * process can end first. The old save stays, the new one is lost. */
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
#ifndef O_BINARY
#define O_BINARY 0
#endif
/* The new file can't be given another name at all, because somebody holds it: a second one with the same content, which
 * nobody holds, takes its way. The old one is never written into: if that broke off, neither would be whole. 0: copy is
 * complete and on the drive. -1: there is none. */
static inline int save_copy(const char *temp, const char *target, char *copy, size_t size) {
    const int from = open(temp, O_RDONLY | O_BINARY);
    int to = -1, n, failed = 1;
    for (int i = 1; from >= 0 && to < 0 && i < 10; ++i) {
        if ((size_t)snprintf(copy, size, "%s.%d.new", target, i) >= size) break;
        to = open(copy, O_WRONLY | O_CREAT | O_EXCL | O_BINARY, 0666); /* never one that is there */
    }
    if (to >= 0) {
        static _Thread_local char part[65536];
        while ((n = (int)read(from, part, sizeof(part))) > 0 && write(to, part, (unsigned)n) == n) {}
        failed = n != 0 || save_flush(to);
        if (close(to)) failed = 1;
        if (failed) remove(copy);
    }
    if (from >= 0) close(from);
    return failed ? -1 : 0;
}
/* A complete new file gets its place, by way of its .ready name if it can have one. 0: in place. 1: it waits. -1: it can't
 * be given another name. patient: a second for that, or as long as closing can wait. */
static inline int save_place(const char *temp, const char *target, const char *ready, int patient) {
    if (*ready && !(patient ? save_keep(temp, ready) : host_rename(temp, ready, HOST_TRIES))) { /* an earlier one that waited for the same old file goes with that */
        SAVE_STEP("ready");
        if (!host_rename(ready, target, HOST_TRIES)) return 0;
        save_waiting_note(target, ready, "");
        return 1;
    }
    return host_rename(temp, target, HOST_TRIES) ? -1 : 0; /* the path is too long for that name */
}
/* Closes h and frees r. No lock may be held: this waits up to a second for the old file, and longer for the new one.
 * 0: the new file is in place. 1: it is complete and waits. -1: the old one stays, the new one is gone. */
static inline int save_replace_end(SaveReplace *r, int h, int failed) {
    if (!failed && save_flush(h)) failed = 1;
    if (close(h)) failed = 1;
    SAVE_STEP("flushed");
    char ready[1080] = "", copy[1100], mark[SAVE_MARK + 1];
    if (!failed) save_waiting_older(r->target); /* before the old file is looked at, and before anything waits */
    if (!failed && save_mark(r->target, mark)) snprintf(ready, sizeof(ready), "%s.%s.ready", r->target, mark);
    int result = failed ? -1 : save_place(r->temp, r->target, ready, 1);
    if (failed) remove(r->temp);
    else if (result < 0 && !save_copy(r->temp, r->target, copy, sizeof(copy))) {
        SAVE_STEP("copied");
        /* That took seconds: what the old file is now may have got its place in the meantime. */
        *ready = 0;
        if (save_mark(r->target, mark)) snprintf(ready, sizeof(ready), "%s.%s.ready", r->target, mark);
        result = save_place(copy, r->target, ready, 0);
        if (result < 0) remove(copy);
        else {
            remove(r->temp); /* if it can't be: it goes with a later save */
            printf("Runtime: another program holds the new file; a copy of it is used\n");
        }
    }
    if (!failed && result < 0) {
        if (host_presence(r->temp)) {
            printf("Runtime: a finished save could not be put in place; it stays beside the old one (%s)\n", r->temp);
            save_waiting_note(r->target, "", r->temp); /* tried again when a save is opened or left, and at the end */
        } else printf("Runtime: another program has taken a finished save away (%s)\n", r->temp);
    }
    if (!result) SAVE_STEP("renamed");
    free(r);
    return result;
}
#endif
