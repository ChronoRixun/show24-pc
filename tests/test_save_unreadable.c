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
void runtime_file_unmount(const char *guest) { (void)guest; }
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
    char picked[32] = "";
    CHECK(runtime_savedata_pick(1, "CUSA35521", names, 2, 0, NULL, picked, NULL) == 1);
    CHECK(!strcmp(picked, "SETT01")); /* the dialog still finds it */
    lock_save("SETT01", 0);
    CHECK(title_is("SETT01", "Good"));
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
    fprintf(stderr, bad ? "%d checks failed\n" : "unreadable saves: all checks passed\n", bad);
    return bad != 0;
}
