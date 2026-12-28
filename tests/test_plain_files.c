/* A plain file of the game (/download0) that is there but can't be read must never be replaced by default values.
 *     plain-files-test <empty folder> */
#define _GNU_SOURCE
#include "../src/runtime_file.c"

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Plain file regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

int32_t *runtime_errno(void) { static int32_t error; return &error; }
int32_t runtime_guest_errno(int error) { return error; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

enum { READ = 0, WRITE = 1 | 0x200 | 0x400 }; /* fopen "rb" and "wb" */
static char user[900];
static void restart(void) { atomic_store(&plain_files, NULL); atomic_store(&plain_closed, 0); }
static void host(char *out, size_t size, const char *guest) { snprintf(out, size, "%s%s", user, guest); }
/* What the game does with its ballplayer: one read; one write after emptying the file. */
static int64_t game_reads(const char *guest, char *out) {
    int64_t fd = do_open(guest, READ, 0), n;
    if (fd < 0) return fd;
    n = do_read((int)fd, out, 16);
    runtime_file_close((int)fd);
    return n;
}
static int64_t game_writes(const char *guest, const char *text) {
    int64_t fd = do_open(guest, WRITE, 0644), n;
    if (fd < 0) return fd;
    n = do_write((int)fd, text, strlen(text));
    runtime_file_close((int)fd);
    return n;
}
/* Past the engine: what is really on the disk. */
static int holds(const char *guest, const char *text) {
    char path[1000], bytes[32];
    host(path, sizeof(path), guest);
    FILE *f = fopen(path, "rb");
    if (!f) return 0;
    size_t n = fread(bytes, 1, sizeof(bytes), f);
    fclose(f);
    return n == strlen(text) && !memcmp(bytes, text, n);
}
#ifdef _WIN32
static HANDLE hold(const char *guest, DWORD share) {
    char path[1000];
    host(path, sizeof(path), guest);
    HANDLE held = CreateFileA(path, GENERIC_READ, share, NULL, OPEN_EXISTING, 0, NULL);
    CHECK(held != INVALID_HANDLE_VALUE);
    return held;
}
static void *release_soon(void *held) { Sleep(300); CloseHandle(held); return NULL; }
/* Not to be read, but still to be written and emptied: the dangerous kind of lock. */
static void deny(const char *guest, const char *rights) {
    char path[1000], command[1200];
    host(path, sizeof(path), guest);
    for (char *p = path; *p; ++p) if (*p == '/') *p = 92; /* a backslash */
    if (rights) snprintf(command, sizeof(command), "icacls \"%s\" /deny *S-1-1-0:(%s) >nul", path, rights);
    else snprintf(command, sizeof(command), "icacls \"%s\" /remove:d *S-1-1-0 >nul", path);
    CHECK(!system(command));
}
#endif
int main(int argc, char **argv) {
    CHECK(argc == 2);
    char app0[900], bytes[32];
    snprintf(app0, sizeof(app0), "%s/app0", argv[1]);
    snprintf(user, sizeof(user), "%s/user", argv[1]);
    CHECK(!mkdir(argv[1], 0755) || errno == EEXIST);
    CHECK(!mkdir(app0, 0755));
    runtime_file_configure(app0, user);
    const char *player = "/download0/CBP13_0.DAT";
    /* Nothing is wrong: files are made, read, written again, renamed over each other and deleted as before. */
    CHECK(game_reads(player, bytes) == -ENOENT && game_writes(player, "mine") == 4 && game_reads(player, bytes) == 4);
    CHECK(game_writes(player, "mine, later") == 11 && holds(player, "mine, later") && game_writes(player, "mine") == 4);
    CHECK(game_writes("/download0/NEW", "new") == 3 && !do_rename("/download0/NEW", "/download0/B") && holds("/download0/B", "new"));
    CHECK(!do_truncate("/download0/B", 0) && holds("/download0/B", "") && game_reads("/download0/B", bytes) == 0);
    CHECK(game_writes("/download0/B", "filled") == 6 && !path_op("/download0/B", 2, 0) && game_reads("/download0/B", bytes) == -ENOENT);
    CHECK(!path_op("/download0/FOLDER", 0, 0755) && !path_op("/download0/FOLDER", 1, 0));
    CHECK(!atomic_load(&plain_closed));
#ifdef _WIN32
    /* Locked while the game reads its ballplayer, free again when it writes the default one. */
    HANDLE held = hold(player, 0);
    CHECK(game_reads(player, bytes) < 0);
    CloseHandle(held);
    CHECK(game_writes(player, "default") == -EACCES && holds(player, "mine") && game_reads(player, bytes) == -EACCES);
    CHECK(game_writes("/download0/cbp13_0.dat", "default") == -EACCES && holds(player, "mine")); /* the same file for Windows */
    CHECK(path_op(player, 2, 0) == -EACCES && do_truncate(player, 0) == -EACCES && do_rename(player, "/download0/C") == -EACCES);
    CHECK(game_writes("/download0/TEMP", "default") == 7 && do_rename("/download0/TEMP", player) == -EACCES && holds(player, "mine"));
    CHECK(game_writes("/download0/OTHER", "free") == 4 && holds("/download0/OTHER", "free")); /* only that one file is closed */
    restart();
    CHECK(game_reads(player, bytes) == 4 && !memcmp(bytes, "mine", 4) && game_writes(player, "mine") == 4);
    /* Held for a moment only: the game does not notice, for reading or for writing. */
    pthread_t releaser;
    held = hold(player, 0);
    CHECK(!pthread_create(&releaser, NULL, release_soon, held) && game_reads(player, bytes) == 4 && !pthread_join(releaser, NULL));
    held = hold(player, 0);
    CHECK(!pthread_create(&releaser, NULL, release_soon, held) && game_writes(player, "mine") == 4 && !pthread_join(releaser, NULL));
    CHECK(!atomic_load(&plain_closed) && holds(player, "mine"));
    /* The game never tried to read it: writing alone would have emptied it. */
    restart();
    deny(player, "RD");
    CHECK(game_writes(player, "default") == -EACCES && do_truncate(player, 0) == -EACCES && path_op(player, 2, 0) == -EACCES);
    deny(player, NULL);
    CHECK(holds(player, "mine") && game_writes(player, "default") == -EACCES);
    restart();
    CHECK(game_writes(player, "mine") == 4);
    /* Windows calls the file "not found" when neither it nor its folder can be looked at. */
    deny("/download0", "RD"); deny(player, "RA");
    const int64_t hidden = game_reads(player, bytes), over = game_writes(player, "default");
    deny("/download0", NULL); deny(player, NULL); /* the folder first: icacls has to find the file */
    CHECK(hidden == -EACCES && over == -EACCES && holds(player, "mine"));
    restart();
    /* A part of the content is locked: the read fails, and a file already open for writing takes nothing more. */
    int64_t in = do_open(player, READ, 0), out = do_open(player, 1, 0);
    CHECK(in >= 0 && out >= 0);
    OVERLAPPED all = {0};
    held = hold(player, FILE_SHARE_READ | FILE_SHARE_WRITE);
    CHECK(LockFileEx(held, LOCKFILE_EXCLUSIVE_LOCK, 0, 100, 0, &all) && do_read((int)in, bytes, 4) < 0);
    CloseHandle(held);
    CHECK(do_write((int)out, "bad!", 4) == -EACCES && holds(player, "mine"));
    runtime_file_close((int)in); runtime_file_close((int)out);
    restart();
    /* It can be read, only not written: that is no miss. */
    held = hold(player, FILE_SHARE_READ);
    CHECK(game_writes(player, "later") < 0 && !atomic_load(&plain_closed));
    CloseHandle(held);
    CHECK(game_writes(player, "mine") == 4);
    /* Read well before, and held by a backup while the game writes: only that change is refused, and it does not wait a
     * second for every one. What the game writes later is the player's own progress and has to be saved. */
    restart();
    CHECK(game_reads(player, bytes) == 4);
    held = hold(player, 0);
    CHECK(game_writes(player, "first") == -EACCES);
    const long long second = host_clock_ms();
    CHECK(game_writes(player, "second") == -EACCES && host_clock_ms() - second < 500 && !atomic_load(&plain_closed));
    CloseHandle(held);
    CHECK(holds(player, "mine") && game_writes(player, "later") == 5 && holds(player, "later") && game_writes(player, "mine") == 4);
    /* The same for a file the game made itself; but a read that fails still closes a good one. */
    CHECK(game_writes("/download0/MADE", "made") == 4);
    held = hold("/download0/MADE", 0);
    CHECK(game_writes("/download0/MADE", "x") == -EACCES && !atomic_load(&plain_closed) && game_reads("/download0/MADE", bytes) < 0);
    CloseHandle(held);
    CHECK(atomic_load(&plain_closed) == 1 && game_writes("/download0/MADE", "default") == -EACCES && holds("/download0/MADE", "made"));
    restart();
    /* For reading and writing in one, while it can only be read: the game has not seen it, so nothing is good yet. */
    held = hold(player, FILE_SHARE_READ);
    CHECK(do_open(player, 2, 0) < 0 && plain_state("", -1) == PLAIN_NEW);
    char seen[1024];
    CHECK(!translate(player, seen, sizeof(seen)) && plain_state(seen, -1) == PLAIN_NEW);
    CloseHandle(held);
    /* The game goes on writing a file while it reads it: a read that ends at the end is no miss. */
    CHECK(game_writes("/download0/GROWS", "12") == 2 && (in = do_open("/download0/GROWS", READ, 0)) >= 0);
    CHECK((out = do_open("/download0/GROWS", 1 | 0x8, 0)) >= 0 && do_read((int)in, bytes, 8) == 2 && do_write((int)out, "34", 2) == 2);
    save_check(&files[in], files[in].host, 2, -1);
    CHECK(!atomic_load(&plain_closed) && do_read((int)in, bytes, 8) == 2);
    runtime_file_close((int)in); runtime_file_close((int)out);
    restart();
    /* Uniforms the game makes again, and other folders, are as they were. */
    CHECK(!path_op("/download0/ARENAUNIFORMS", 0, 0755) && game_writes("/download0/ARENAUNIFORMS/JERSEY.TX4", "old") == 3);
    held = hold("/download0/ARENAUNIFORMS/JERSEY.TX4", 0);
    CHECK(game_reads("/download0/ARENAUNIFORMS/JERSEY.TX4", bytes) < 0);
    CloseHandle(held);
    CHECK(game_writes("/download0/ARENAUNIFORMS/JERSEY.TX4", "new") == 3 && !atomic_load(&plain_closed));
    CHECK(game_writes("/data/LIST", "list") == 4);
    held = hold("/data/LIST", 0);
    CHECK(game_reads("/data/LIST", bytes) < 0);
    CloseHandle(held);
    CHECK(game_writes("/data/LIST", "new") == 3 && holds("/data/LIST", "new") && !atomic_load(&plain_closed));
#endif
    fprintf(stderr, "plain files: all checks passed\n");
    return 0;
}
