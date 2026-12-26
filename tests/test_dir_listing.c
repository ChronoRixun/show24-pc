/* The game's own folder listings (getdents) must not end early without an error.
 *     dir-listing-test <empty folder> */
#define _GNU_SOURCE
#include "dir_list_fault.h"
#define SAVE_WRITE_MS 1500 /* the test does not wait as long as a game */
#include "../src/runtime_file.c"

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Folder listing regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

int32_t *runtime_errno(void) { static int32_t error; return &error; }
int32_t runtime_guest_errno(int error) { return error; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

#ifdef _WIN32
static void *release_soon(void *held) { Sleep(300); CloseHandle(held); return NULL; }
#endif
static int heard[4], refuse;
static int watch(const char *guest, int what) {
    CHECK(!strncmp(guest, "/savedata0/", 11));
    ++heard[what];
    return what == SAVE_FILE_ASK && refuse;
}
static int64_t open_folder(const char *guest) { return do_open(guest, 0x20000, 0); }
/* Entries of a folder, without "." and ".."; folders and files counted apart. */
static int count(const char *guest, int *folders) {
    char buffer[4096];
    int files_found = 0;
    *folders = 0;
    int64_t fd = open_folder(guest), n;
    CHECK(fd >= 0);
    while ((n = do_getdents((int)fd, buffer, sizeof(buffer), NULL)) > 0)
        for (int64_t at = 0; at < n;) {
            uint16_t length;
            memcpy(&length, buffer + at + 4, 2);
            CHECK(length);
            const char *name = buffer + at + 8;
            if (strcmp(name, ".") && strcmp(name, "..")) {
                if (buffer[at + 6] == 4) ++*folders;
                else { CHECK(buffer[at + 6] == 8); ++files_found; }
            }
            at += length;
        }
    CHECK(!n);
    runtime_file_close((int)fd);
    return files_found;
}

#ifdef _WIN32
/* Windows itself refuses to list the folder; its files can still be opened by name. */
static int deny(const char *root, const char *folder, int on) {
    char name[1000], command[1200];
    snprintf(name, sizeof(name), "%s/app0/%s", root, folder);
    for (char *p = name; *p; ++p) if (*p == '/') *p = 92; /* a backslash */
    snprintf(command, sizeof(command), "icacls \"%s\" %s >nul", name, on ? "/deny *S-1-1-0:(RD)" : "/remove:d *S-1-1-0");
    return system(command);
}
#endif
int main(int argc, char **argv) {
    CHECK(argc == 2);
    char app0[900], user[900], path[1000];
    snprintf(app0, sizeof(app0), "%s/app0", argv[1]);
    snprintf(user, sizeof(user), "%s/user", argv[1]);
    CHECK(!mkdir(argv[1], 0755) || errno == EEXIST);
    CHECK(!mkdir(app0, 0755));
    runtime_file_configure(app0, user);
    snprintf(path, sizeof(path), "%s/data/list", user);
    CHECK(!mkdir(path, 0755));
    int folders;
    CHECK(count("/data/list", &folders) == 0 && folders == 0);
    for (int i = 0; i < 40; ++i) {
        snprintf(path, sizeof(path), "%s/data/list/%s%02d", user, i < 3 ? "folder" : "file", i);
        if (i < 3) CHECK(!mkdir(path, 0755));
        else { FILE *f = fopen(path, "wb"); CHECK(f && !fclose(f)); }
    }
    CHECK(count("/data/list", &folders) == 37 && folders == 3);
    CHECK(open_folder("/data/missing") == -ENOENT);
#ifdef _WIN32
    for (fault_after = 1; fault_after < 42; ++fault_after) CHECK(open_folder("/data/list") == -EACCES);
#else
    /* The folder itself opens on these systems; it must not be handed out as a listing. */
    for (fault_after = 1; fault_after < 42; ++fault_after) {
        char buffer[512];
        int64_t fd = open_folder("/data/list");
        CHECK(fd < 0 || do_getdents((int)fd, buffer, sizeof(buffer), NULL) < 0);
        if (fd >= 0) runtime_file_close((int)fd);
    }
#endif
    fault_after = 0;
    CHECK(count("/data/list", &folders) == 37 && folders == 3);
    /* What the save library hears of the files in an open save, and what it may refuse. */
    char save_folder[1000], bytes[8];
    snprintf(save_folder, sizeof(save_folder), "%s/save", argv[1]);
    CHECK(!mkdir(save_folder, 0755) && !runtime_file_mount("/savedata0", save_folder));
    snprintf(path, sizeof(path), "%s/SAVE_000.dat", save_folder);
    FILE *content = fopen(path, "wb");
    CHECK(content && fputs("good", content) >= 0 && !fclose(content));
    runtime_file_watch_saves(watch);
    int64_t file = do_open("/savedata0/SAVE_000.dat", 0, 0);
    CHECK(file >= 0 && do_read((int)file, bytes, 1) == 1 && do_pread((int)file, bytes, 2, 1) == 2 && do_read((int)file, bytes, 8) == 3);
    CHECK(do_read((int)file, bytes, 8) == 0); /* a part, up to the end and at the end: nothing failed */
    runtime_file_close((int)file);
    snprintf(path, sizeof(path), "%s/EMPTY", save_folder);
    CHECK((content = fopen(path, "wb")) && !fclose(content) && (file = do_open("/savedata0/EMPTY", 0, 0)) >= 0);
    CHECK(do_read((int)file, bytes, 8) == 0 && do_pread((int)file, bytes, 8, 0) == 0); /* empty on purpose */
    runtime_file_close((int)file);
    snprintf(path, sizeof(path), "%s/SAVE_000.dat", save_folder);
    CHECK(do_open("/savedata0/MISSING", 0, 0) == -ENOENT && !heard[SAVE_FILE_NOT_READ]);
    const int asked = heard[SAVE_FILE_ASK];
    CHECK((file = do_open("/data/list/file05", 1, 0)) >= 0 && !files[file].in_save && heard[SAVE_FILE_ASK] == asked); /* not in a save */
    runtime_file_close((int)file);
    refuse = 1;
    CHECK(do_open("/savedata0/SAVE_000.dat", 1 | 0x400, 0) == -EACCES && do_open("/savedata0/NEW", 1 | 0x200, 0644) == -EACCES);
    CHECK(path_op("/savedata0/SAVE_000.dat", 2, 0) == -EACCES && do_truncate("/savedata0/SAVE_000.dat", 0) == -EACCES);
    CHECK(do_rename("/savedata0/SAVE_000.dat", "/savedata0/B") == -EACCES && do_rename("/data/list/file05", "/savedata0/SAVE_000.dat") == -EACCES);
    CHECK(heard[SAVE_FILE_ASK] == asked + 6 && do_open("/savedata0/SAVE_000.dat", 0, 0) == -EACCES && (content = fopen(path, "rb")) && fread(bytes, 1, 8, content) == 4 && !fclose(content));
    refuse = 0;
    /* Open for writing already when a read of its save fails: nothing more is written. */
    CHECK((file = do_open("/savedata0/SAVE_000.dat", 1, 0)) >= 0);
    refuse = 1;
    CHECK(do_write((int)file, "bad", 3) == -ENOSPC && do_pwrite((int)file, "bad", 3, 0) == -ENOSPC && do_ftruncate((int)file, 0) == -EACCES);
    refuse = 0;
    CHECK(do_write((int)file, "good", 4) == 4);
    runtime_file_close((int)file);
    /* But one the game has emptied to write it anew is finished: half a save would help nobody. */
    CHECK((file = do_open("/savedata0/SAVE_000.dat", 1 | 0x200 | 0x400, 0644)) >= 0 && do_write((int)file, "go", 2) == 2);
    refuse = 1;
    CHECK(do_write((int)file, "od", 2) == 2 && do_open("/savedata0/SAVE_000.dat", 1 | 0x200 | 0x400, 0644) == -EACCES);
    refuse = 0;
    runtime_file_close((int)file);
    CHECK((content = fopen(path, "rb")) && fread(bytes, 1, 8, content) == 4 && !memcmp(bytes, "good", 4) && !fclose(content));
#ifdef _WIN32
    HANDLE held = CreateFileA(path, GENERIC_READ, FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE && do_open("/savedata0/SAVE_000.dat", 0, 0) < 0 && heard[SAVE_FILE_NOT_READ] == 1);
    /* For reading and writing in one: it can't be read either, so that counts, too. */
    CHECK(do_open("/savedata0/SAVE_000.dat", 2, 0) < 0 && heard[SAVE_FILE_NOT_READ] == 2);
    /* Only for writing: that says nothing about reading. */
    CHECK((file = do_open("/savedata0/SAVE_000.dat", 1, 0)) >= 0 && heard[SAVE_FILE_NOT_READ] == 2);
    runtime_file_close((int)file);
    /* Held for a moment only: the game does not notice. */
    pthread_t releaser = 0;
    CHECK(!pthread_create(&releaser, NULL, release_soon, held) && (file = do_open("/savedata0/SAVE_000.dat", 0, 0)) >= 0);
    CHECK(!pthread_join(releaser, NULL) && heard[SAVE_FILE_NOT_READ] == 2);
    runtime_file_close((int)file);
    /* It can be read, only not written: no miss. */
    held = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE && do_open("/savedata0/SAVE_000.dat", 2, 0) < 0 && heard[SAVE_FILE_NOT_READ] == 2);
    CloseHandle(held);
    /* The same for a moment only, and the game saves: it opens the file for writing and empties it. Nothing gets lost. */
    const int ways[] = {1 | 0x200 | 0x400, 2};
    for (int i = 0; i < 2; ++i) {
        held = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE && !pthread_create(&releaser, NULL, release_soon, held));
        file = do_open("/savedata0/SAVE_000.dat", ways[i], 0644);
        CHECK(!pthread_join(releaser, NULL) && file >= 0 && do_write((int)file, "good", 4) == 4 && heard[SAVE_FILE_NOT_READ] == 2);
        runtime_file_close((int)file);
    }
    /* Open already, and another program holds the content for a moment: the new save arrives all the same. */
    char beside[1010];
    snprintf(beside, sizeof(beside), "%s.new", path);
    for (int i = 0; i < 2; ++i) {
        OVERLAPPED start = {0};
        CHECK((file = do_open("/savedata0/SAVE_000.dat", ways[0], 0644)) >= 0);
        held = CreateFileA(beside, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
        CHECK(held != INVALID_HANDLE_VALUE && LockFileEx(held, LOCKFILE_EXCLUSIVE_LOCK, 0, 100, 0, &start));
        CHECK(!pthread_create(&releaser, NULL, release_soon, held));
        CHECK((i ? do_pwrite((int)file, "good", 4, 0) : do_write((int)file, "good", 4)) == 4 && !pthread_join(releaser, NULL));
        runtime_file_close((int)file);
        CHECK((content = fopen(path, "rb")) && fread(bytes, 1, 8, content) == 4 && !memcmp(bytes, "good", 4) && !fclose(content));
    }
    /* A write that fails: only "disk full" makes the game give up; after any other error it tries again without end. */
    OVERLAPPED part = {0};
    held = CreateFileA(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE && LockFileEx(held, LOCKFILE_EXCLUSIVE_LOCK, 0, 100, 0, &part));
    CHECK((file = do_open("/savedata0/SAVE_000.dat", 1, 0)) >= 0);
    CHECK(do_write((int)file, "good", 4) == -ENOSPC && do_pwrite((int)file, "good", 4, 0) == -ENOSPC);
    CloseHandle(held);
    CHECK(do_write((int)file, "good", 4) == 4);
    runtime_file_close((int)file);
    /* For longer: closing gives up after about a second, and the old save is whole (see test_save_replace.c). */
    held = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    const long long began = host_clock_ms();
    CHECK(held != INVALID_HANDLE_VALUE && (file = do_open("/savedata0/SAVE_000.dat", ways[0], 0644)) >= 0 && do_write((int)file, "new!", 4) == 4);
    runtime_file_close((int)file);
    CHECK(host_clock_ms() - began < 3000);
    CloseHandle(held);
    CHECK((content = fopen(path, "rb")) && fread(bytes, 1, 8, content) == 4 && !memcmp(bytes, "good", 4) && !fclose(content));
    /* The game reads the new one, which waits beside it; the next save puts everything in order. */
    CHECK((file = do_open("/savedata0/SAVE_000.dat", 0, 0)) >= 0 && do_read((int)file, bytes, 8) == 4 && !memcmp(bytes, "new!", 4));
    runtime_file_close((int)file);
    CHECK((file = do_open("/savedata0/SAVE_000.dat", ways[0], 0644)) >= 0 && do_write((int)file, "good", 4) == 4);
    runtime_file_close((int)file);
    CHECK((file = do_open("/savedata0/SAVE_000.dat", 0, 0)) >= 0);
    OVERLAPPED all = {0};
    held = CreateFileA(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE && LockFileEx(held, LOCKFILE_EXCLUSIVE_LOCK, 0, 100, 0, &all));
    CHECK(do_read((int)file, bytes, 8) < 0 && heard[SAVE_FILE_NOT_READ] == 3);
    CloseHandle(held);
    CHECK(do_read((int)file, bytes, 8) == 4 && heard[SAVE_FILE_NOT_READ] == 3);
    runtime_file_close((int)file);
#endif
    runtime_file_watch_saves(NULL);
#ifdef _WIN32
    /* A mod puts the folder "mod" in place of "sounds". Unreadable, it must not hide the game's own files; the game's
     * own folder is an error, and one that only the mod has is not. */
    const char *names[] = {"app0/sounds", "app0/mod", "app0/only"};
    for (int i = 0; i < 3; ++i) { snprintf(path, sizeof(path), "%s/%s", argv[1], names[i]); CHECK(!mkdir(path, 0755)); }
    const char *files_there[] = {"app0/sounds/a", "app0/sounds/b", "app0/mod/b", "app0/mod/c", "app0/only/d"};
    for (int i = 0; i < 5; ++i) { snprintf(path, sizeof(path), "%s/%s", argv[1], files_there[i]); FILE *f = fopen(path, "wb"); CHECK(f && !fclose(f)); }
    snprintf(path, sizeof(path), "%s/.manifest", argv[1]);
    FILE *manifest = fopen(path, "wb");
    CHECK(manifest && fputs("BBMODS1\nR\tsounds\tmod\nR\tnew\tonly\n", manifest) >= 0 && !fclose(manifest));
    char setting[1100];
    snprintf(setting, sizeof(setting), "BB_MODS_MANIFEST=%s", path);
    CHECK(!_putenv(setting));
    runtime_file_configure(app0, user);
    CHECK(count("/app0/sounds", &folders) == 3 && count("/app0/new", &folders) == 1);
    CHECK(!deny(argv[1], "mod", 1));
    const int found = count("/app0/sounds", &folders);
    const int64_t both = (deny(argv[1], "sounds", 1), open_folder("/app0/sounds"));
    CHECK(!deny(argv[1], "mod", 0));
    const int64_t own = open_folder("/app0/sounds");
    CHECK(!deny(argv[1], "sounds", 0));
    CHECK(found == 2 && both == -EACCES && own == -EACCES);
    CHECK(count("/app0/sounds", &folders) == 3);
#endif
    fprintf(stderr, "folder listing: all checks passed\n");
    return 0;
}
