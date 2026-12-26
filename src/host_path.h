/* Is a host file or folder really missing, or can it only not be seen?
 * The C library does not tell: Windows' stat() calls a folder without access "no such file" (tried 2026-12-25),
 * and so does everything behind a link whose drive is gone. A save taken for missing is created again, over the
 * good one: its files can still be writable. */
#ifndef BB_HOST_PATH_H
#define BB_HOST_PATH_H
#include <errno.h>
#include <stdio.h>
#include <string.h>
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#endif

/* A virus scanner, a backup or a cloud folder holds a file for a moment, most likely right after it was written.
 * That passes: up to HOST_TRIES times with a pause, and never longer than a second of real time. On a failing drive or
 * in a cloud folder without a connection a single try can take seconds; the game waits meanwhile. */
#define HOST_TRIES 21
static inline void host_pause(void) {
#ifdef _WIN32
    Sleep(50);
#else
    usleep(50000);
#endif
}
static inline long long host_clock_ms(void) {
#ifdef _WIN32
    return (long long)GetTickCount64();
#else
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000LL + now.tv_nsec / 1000000;
#endif
}
/* After a failed try: 1 to give up, 0 to try again, the pause is over. */
static inline int host_give_up(long long began, int tries, int most) {
    if (tries >= most || host_clock_ms() - began >= 1000) return 1;
    host_pause();
    return 0;
}
/* Renames a file over another one, or a folder to a free name. 0, or -1 with everything left as it was. Callers ask
 * GetLastError() why: nothing that could change it may come between the failed MoveFileExA() and the return. */
static inline int host_rename(const char *from, const char *to, int most) {
#ifdef _WIN32
    DWORD attributes = GetFileAttributesA(from), flags = MOVEFILE_WRITE_THROUGH;
    if (attributes == INVALID_FILE_ATTRIBUTES || !(attributes & FILE_ATTRIBUTE_DIRECTORY)) flags |= MOVEFILE_REPLACE_EXISTING;
    const long long began = host_clock_ms();
    for (int tries = 1; !MoveFileExA(from, to, flags); ++tries) {
        DWORD error = GetLastError();
        if (error != ERROR_ACCESS_DENIED && error != ERROR_SHARING_VIOLATION && error != ERROR_LOCK_VIOLATION) return -1;
        if (host_give_up(began, tries, most)) return -1;
    }
    return 0;
#else
    (void)most;
    return rename(from, to);
#endif
}

/* 1: there. 0: certainly not there. -1: nobody can tell. */
static inline int host_look(const char *path, int *link) {
    *link = 0;
#ifdef _WIN32
    DWORD attributes = GetFileAttributesA(path);
    if (attributes == INVALID_FILE_ATTRIBUTES) {
        DWORD error = GetLastError();
        return error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND || error == ERROR_INVALID_NAME ? 0 : -1;
    }
    if (!(attributes & FILE_ATTRIBUTE_REPARSE_POINT)) return 1;
    /* The link itself answered. Does what it points to? */
    *link = 1;
    HANDLE target = CreateFileA(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING,
                                FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (target == INVALID_HANDLE_VALUE) return -1;
    CloseHandle(target);
    return 1;
#else
    struct stat info;
    if (!stat(path, &info)) return 1;
    int error = errno;
    if (!lstat(path, &info)) { *link = 1; return -1; }
    return error == ENOENT || error == ENOTDIR ? 0 : -1;
#endif
}
static inline int host_presence(const char *path) {
    int link, look = host_look(path, &link);
    if (look) return look;
    /* Missing is only certain if the nearest folder above it can be reached. */
    char parent[1400];
    if ((size_t)snprintf(parent, sizeof(parent), "%s", path) >= sizeof(parent)) return -1;
    for (;;) {
        char *slash = strrchr(parent, '/'), *back = strrchr(parent, '\\');
        if (back && (!slash || back > slash)) slash = back;
        if (!slash) {
#ifdef _WIN32
            if (parent[0] && parent[1] == ':') return -1; /* not even the drive answered */
#endif
            return 0; /* relative to the current folder */
        }
        *slash = 0;
        if (!*parent) return 0;
#ifdef _WIN32
        if (parent[1] == ':' && !parent[2]) return GetFileAttributesA(strcat(parent, "/")) == INVALID_FILE_ATTRIBUTES ? -1 : 0;
#endif
        look = host_look(parent, &link);
        if (look) return look > 0 ? 0 : -1;
    }
}
#endif
