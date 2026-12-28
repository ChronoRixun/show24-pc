/* The save search must not call an unreadable folder empty, and a deletion must be reported as it went.
 *     save-listing-test <empty folder> */
#define _GNU_SOURCE
#include "dir_list_fault.h"
#include "../src/runtime_savedata.c"

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Save listing regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

static const char *user_dir;
const char *runtime_file_user_dir(void) { return user_dir; }
int runtime_file_mount(const char *guest, const char *host) { (void)guest; (void)host; return 0; }
void runtime_file_watch_saves(RuntimeSaveWatch watch) { (void)watch; }
void runtime_change_begin(void) {}
void runtime_change_end(void) {}
void runtime_file_saves_finish(void) {}
int runtime_file_save_waits(const char *path) { (void)path; return 0; }
int runtime_file_unmount(const char *guest) { (void)guest; return 0; }
int runtime_file_gap(const char *guest) { (void)guest; return 0; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

static char out_path[900];
static void capture(void) { fflush(stdout); CHECK(freopen(out_path, "w+b", stdout)); }
static int captured(const char *text) { /* the engine's own lines since capture() */
    static char data[65536];
    fflush(stdout);
    FILE *f = fopen(out_path, "rb");
    CHECK(f);
    size_t n = fread(data, 1, sizeof(data) - 1, f);
    fclose(f);
    data[n] = 0;
    return strstr(data, text) != NULL;
}
static void path_of(char *out, size_t size, const char *name) {
    snprintf(out, size, "%s/savedata/1/CUSA35521%s%s", user_dir, *name ? "/" : "", name);
}
static void make_save(const char *name, const char *title) {
    char path[900], meta[940];
    path_of(path, sizeof(path), name);
    CHECK(!make_dirs(path));
    snprintf(meta, sizeof(meta), "%s/SAVE_000.dat", path);
    FILE *f = fopen(meta, "wb");
    CHECK(f && fputs("save", f) >= 0 && !fclose(f));
    if (!title) return; /* a save without readable details */
    snprintf(meta, sizeof(meta), "%s.sce_sys", path);
    CHECK(!make_dirs(meta));
    Param param = {0};
    snprintf(param.title, sizeof(param.title), "%s", title);
    write_param(meta, &param);
}
static DirName names[8];
static Param params[8];
static SearchResult result;
static int32_t search(const char *pattern) {
    DirName dir = {{0}};
    snprintf(dir.data, sizeof(dir.data), "%s", pattern);
    SearchCond cond = {.user = 1, .dir = &dir};
    memset(names, 0, sizeof(names));
    memset(params, 0, sizeof(params));
    result = (SearchResult){.hits = 99, .names = names, .names_capacity = 8, .set_count = 99, .params = params};
    return save_search(&cond, &result);
}

#ifdef _WIN32
static void *release_soon(void *held) { Sleep(300); CloseHandle(held); return NULL; }
#endif
int main(int argc, char **argv) {
    CHECK(argc == 2);
    user_dir = argv[1];
    snprintf(out_path, sizeof(out_path), "%s/output.txt", user_dir);
    CHECK(!make_dirs(user_dir));
    runtime_savedata_configure("CUSA35521");
    CHECK(save_search(NULL, NULL) == ERR_NOT_INITIALIZED);
    CHECK(save_initialize(NULL) == 0);

    /* A new player has no save folder: no saves, and no error. */
    capture();
    CHECK(search("%") == 0 && result.hits == 0 && result.set_count == 0);
    CHECK(captured("0 found") && !captured("could NOT"));

    /* A save whose details can't be read does not hide the others. */
    make_save("SETT01", "Settings");
    make_save("CAREER1", NULL);
    make_save("CAREER2", "Second");
    make_save("CAREER3", "Third");
    capture();
    CHECK(search("%") == 0 && result.hits == 4 && result.set_count == 4);
    CHECK(!strcmp(names[0].data, "CAREER1") && !params[0].title[0]);
    CHECK(!strcmp(names[1].data, "CAREER2") && !strcmp(params[1].title, "Second"));
    CHECK(!strcmp(names[3].data, "SETT01"));
    CHECK(captured("4 found"));
    CHECK(search("CAREER%") == 0 && result.hits == 3);

    /* The folder is there but can't be read: an error, never "no saves". */
    capture();
    fault_after = 1;
    CHECK(search("%") == ERR_INTERNAL && result.hits == 0 && result.set_count == 0);
    CHECK(captured("could NOT be read"));

    /* The listing breaks off after some entries: an error, never a shortened list. */
    for (int after = 2; after < 9; ++after) {
        fault_after = after;
        CHECK(search("%") == ERR_INTERNAL && result.hits == 0);
    }
    /* Readable again: everything is back, nothing was changed on the drive. */
    fault_after = 0;
    CHECK(search("%") == 0 && result.hits == 4);

    /* One line per change of the answer, not per search. */
    capture();
    for (int i = 0; i < 50; ++i) CHECK(search("%") == 0);
    CHECK(!captured("found"));

    /* A deletion that works, and one that Windows refuses. */
    capture();
    DirName gone = {"CAREER2"};
    Delete request = {.user = 1, .dir = &gone};
    /* The folder could not be listed before, so nobody knows whether the game takes this one for damaged: it stays. */
    CHECK(save_delete(&request) == 0 && captured("is NOT deleted") && search("CAREER%") == 0 && result.hits == 3);
    known_count = 0; search_failed = 0; /* the next start */
    capture();
    CHECK(save_delete(&request) == 0);
    CHECK(captured("the game deletes save data 'CAREER2'") && captured("'CAREER2' deleted") && !captured("could NOT"));
    CHECK(search("CAREER%") == 0 && result.hits == 2);
    CHECK(save_delete(&request) == ERR_NOT_FOUND);
#ifdef _WIN32
    char path[940];
    path_of(path, sizeof(path), "CAREER3/SAVE_000.dat");
    HANDLE held = CreateFileA(path, GENERIC_READ, 0, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE);
    capture();
    snprintf(gone.data, sizeof(gone.data), "CAREER3");
    CHECK(save_delete(&request) == 0);
    CHECK(captured("'CAREER3' could NOT be deleted") && !captured("'CAREER3' deleted"));
    CloseHandle(held);
    CHECK(GetFileAttributesA(path) != INVALID_FILE_ATTRIBUTES); /* whole, not half */
    CHECK(search("CAREER3") == 0 && result.hits == 1 && !strcmp(params[0].title, "Third")); /* still named */

    /* Held for a moment only, and something of an earlier deletion is still in use: deleted all the same. */
    char old[940];
    path_of(old, sizeof(old), ".deleted0-CAREER3");
    CHECK(!mkdir(old, 0755));
    path_of(old, sizeof(old), ".deleted0-CAREER3/SAVE_000.dat");
    HANDLE leftover = CreateFileA(old, GENERIC_WRITE, 0, NULL, CREATE_NEW, 0, NULL);
    CHECK(leftover != INVALID_HANDLE_VALUE);
    pthread_t releaser = 0;
    held = CreateFileA(path, GENERIC_READ, 0, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE && !pthread_create(&releaser, NULL, release_soon, held));
    capture();
    CHECK(save_delete(&request) == 0 && !pthread_join(releaser, NULL));
    CHECK(captured("'CAREER3' deleted") && !captured("could NOT"));
    CHECK(search("CAREER3") == 0 && result.hits == 0);
    CloseHandle(leftover);

    /* A name of 100 Korean characters, 300 bytes: passed over, and it hides nothing. */
    WCHAR wide[1200], at_end[] = L"/";
    char base[900]; path_of(base, sizeof(base), "");
    CHECK(MultiByteToWideChar(CP_UTF8, 0, base, -1, wide, 900));
    wcscat(wide, at_end);
    size_t n = wcslen(wide);
    for (int i = 0; i < 100; ++i) wide[n + i] = 0xAC00;
    wide[n + 100] = 0;
    CHECK(CreateDirectoryW(wide, NULL));
    CHECK(search("%") == 0 && result.hits == 2);
    CHECK(RemoveDirectoryW(wide));

    /* The player moved the saves behind a junction, and what it points to is gone: no new player. */
    char command[2400], title[900], elsewhere[900];
    path_of(title, sizeof(title), "");
    snprintf(elsewhere, sizeof(elsewhere), "%s/elsewhere", user_dir);
    CHECK(MoveFileA(title, elsewhere));
    for (char *p = title; *p; ++p) if (*p == '/') *p = '\\';
    for (char *p = elsewhere; *p; ++p) if (*p == '/') *p = '\\';
    snprintf(command, sizeof(command), "mklink /J \"%s\" \"%s\" >nul", title, elsewhere);
    CHECK(!system(command) && search("%") == 0 && result.hits == 2);
    char away[940]; snprintf(away, sizeof(away), "%s-away", elsewhere);
    CHECK(MoveFileA(elsewhere, away));
    capture();
    CHECK(search("%") == ERR_INTERNAL && captured("could NOT be read"));
    CHECK(MoveFileA(away, elsewhere) && search("%") == 0 && result.hits == 2);
#endif
    fprintf(stderr, "save listing: all checks passed\n");
    return 0;
}
