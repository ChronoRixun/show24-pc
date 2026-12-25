/* Lists a host directory and says whether the listing reached its end.
 * readdir() reports an end and a failure the same way unless errno is watched, and MinGW's opendir()
 * calls a folder without access "not found". A caller that must not take an unreadable folder for an
 * empty one (the player's saves) needs the difference. */
#ifndef BB_DIR_LIST_H
#define BB_DIR_LIST_H
#include <errno.h>
#include <stdio.h>
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
int compat_errno_from_win32(unsigned long error);
/* Replaced by tests/test_save_listing.c: a listing that breaks off cannot be made on a healthy drive. */
#ifndef DIR_LIST_FIRST
#define DIR_LIST_FIRST(pattern, entry) FindFirstFileW(pattern, entry)
#define DIR_LIST_NEXT(find, entry) FindNextFileW(find, entry)
#endif
#else
#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#ifndef DIR_LIST_NEXT
#define DIR_LIST_NEXT(directory) readdir(directory)
#endif
#endif

/* type as in a FreeBSD dirent: 4 directory, 8 file, 10 link, 0 unknown (always 0 on Windows).
 * A result other than 0 ends the listing and is returned: an errno value. */
typedef int (*DirListEntry)(void *context, const char *name, unsigned char type);

/* 0: every entry was seen, "." and ".." included. ENOENT: there is no such folder. Anything else: the
 * folder is there but could not be read, or not to its end. */
static inline int dir_list(const char *path, DirListEntry entry, void *context) {
#ifdef _WIN32
    /* The wide functions: the others end the listing with an error at a name that needs more than 259 bytes in
     * UTF-8, 87 Korean or Japanese characters. One such name must not hide everything else. */
    char pattern[1400];
    int length = snprintf(pattern, sizeof(pattern), "%s/*", path);
    if (length < 0 || (size_t)length >= sizeof(pattern)) return ENAMETOOLONG;
    WCHAR wide[1400];
    if (!MultiByteToWideChar(CP_UTF8, 0, pattern, -1, wide, 1400)) return EIO;
    WIN32_FIND_DATAW found;
    HANDLE find = DIR_LIST_FIRST(wide, &found);
    if (find == INVALID_HANDLE_VALUE) {
        DWORD error = GetLastError();
        if (error == ERROR_FILE_NOT_FOUND || error == ERROR_PATH_NOT_FOUND) return ENOENT;
        /* A network drive that is gone is not an empty folder. */
        int code = compat_errno_from_win32(error);
        return code && code != ENOENT ? code : EIO;
    }
    int result = 0;
    do {
        char name[MAX_PATH * 3 + 1];
        if (!WideCharToMultiByte(CP_UTF8, 0, found.cFileName, -1, name, sizeof(name), NULL, NULL)) { result = EIO; break; }
        result = entry(context, name, 0);
    } while (!result && DIR_LIST_NEXT(find, &found));
    if (!result) { /* DIR_LIST_NEXT said no */
        DWORD error = GetLastError();
        if (error != ERROR_NO_MORE_FILES) {
            result = compat_errno_from_win32(error);
            if (!result || result == ENOENT) result = EIO;
        }
    }
    FindClose(find);
    return result;
#else
    DIR *directory = opendir(path);
    if (!directory) return errno ? errno : EIO;
    int result = 0;
    for (;;) {
        errno = 0;
        struct dirent *found = DIR_LIST_NEXT(directory);
        if (!found) { result = errno; if (result == ENOENT) result = EIO; break; }
        unsigned char type = found->d_type;
        if (type == DT_LNK || type == DT_UNKNOWN) {
            struct stat info;
            if (!fstatat(dirfd(directory), found->d_name, &info, 0))
                type = S_ISDIR(info.st_mode) ? DT_DIR : S_ISREG(info.st_mode) ? DT_REG : type;
        }
        type = type == DT_DIR ? 4 : type == DT_REG ? 8 : type == DT_LNK ? 10 : 0;
        if ((result = entry(context, found->d_name, type))) break;
    }
    closedir(directory);
    return result;
#endif
}
#endif
