/* Makes a directory listing fail where a healthy drive does not: include before the source under test. */
#ifndef BB_DIR_LIST_FAULT_H
#define BB_DIR_LIST_FAULT_H
/* 0: no fault. 1: the folder can't be opened (Windows: access denied). 2 and more: breaks off after that many entries, less one. */
static int fault_after;
static int fault_seen;
#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
static HANDLE fault_first(const WCHAR *pattern, WIN32_FIND_DATAW *entry) {
    fault_seen = 1;
    if (fault_after == 1) { SetLastError(ERROR_ACCESS_DENIED); return INVALID_HANDLE_VALUE; }
    return FindFirstFileW(pattern, entry);
}
static BOOL fault_next(HANDLE find, WIN32_FIND_DATAW *entry) {
    if (fault_after > 1 && ++fault_seen >= fault_after) { SetLastError(ERROR_CRC); return FALSE; }
    return FindNextFileW(find, entry);
}
#define DIR_LIST_FIRST(pattern, entry) fault_first(pattern, entry)
#define DIR_LIST_NEXT(find, entry) fault_next(find, entry)
#else
#include <dirent.h>
#include <errno.h>
static struct dirent *fault_next(DIR *directory) {
    if (fault_after == 1 || (fault_after > 1 && ++fault_seen >= fault_after)) { fault_seen = 0; errno = EIO; return NULL; }
    return readdir(directory);
}
#define DIR_LIST_NEXT(directory) fault_next(directory)
#endif
#endif
