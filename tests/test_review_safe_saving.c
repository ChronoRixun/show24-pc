/* Review 2026-12-27 of ccd6eeb..9a0098f: ways in which a save is lost, set aside or not kept without the player or the
 * game being told. Every test here failed with the code at 9a0098f; "LOSS" lines say what the player loses.
 *     review-safe-saving-test <new folder>
 * It uses the harness of test_save_replace.c as it is (the engine's file and save layers are compiled into it). */
#define main save_replace_main
#include "test_save_replace.c"
#undef main

#ifndef _WIN32
int main(void) { puts("review tests: Windows only"); return 0; }
#else
static int losses;
#define LOSS(condition, text) do { if (!(condition)) { ++losses; ++bad; \
    fprintf(stderr, "  LOSS, line %d: %s\n", __LINE__, text); } } while (0)

static int any_entry(void *context, const char *name, unsigned char type) {
    (void)type;
    struct { const char *save; char letter; int found; } *look = context;
    if (name[0] != '.' && holds(look->save, name, look->letter)) look->found = 1;
    return 0;
}
/* Is there any file in the save's folder that is whole and holds nothing but this letter? */
static int anywhere(const char *save, char letter) {
    char path[1000];
    struct { const char *save; char letter; int found; } look = {save, letter, 0};
    at(path, sizeof(path), save, "");
    NEED(!dir_list(path, any_entry, &look));
    return look.found;
}
static void put(const char *save, const char *file, char letter) {
    char path[1000], bytes[PART * PARTS];
    memset(bytes, letter, sizeof(bytes));
    at_file(path, sizeof(path), save, file);
    FILE *f = fopen(path, "wb");
    NEED(f && fwrite(bytes, 1, sizeof(bytes), f) == sizeof(bytes) && !fclose(f));
}

/* 1. The new file can get neither name when the game closes it (here: a scanner holds it longer than the engine waits; the
 * same branch is taken when the flush fails, when the new file was removed by a scanner, or when the rename fails for
 * any other reason). The old save stays, which is right. But close, title, picture and unmount all answer 0: the game
 * shows "saved", and the engine shows nothing. The hours since the last good save are gone at the next start. */
static void failed_at_close_nobody_is_told(void) {
    NEED(!game_saves("RVW01", 'a', "first"));
    MountResult mounted;
    NEED(!mount_save("RVW01", 2, &mounted));
    const int64_t fd = game_opens(&mounted, FIRST_FILE);
    NEED(fd >= 0 && !game_writes(fd, 'b', PARTS));
    HANDLE held = hold("RVW01", NEW_FILE, FILE_SHARE_READ | FILE_SHARE_WRITE);
    NEED(held != INVALID_HANDLE_VALUE);
    ready_ms = 500;
    const int64_t closed = runtime_file_close((int)fd);
    ready_ms = 7000;
    let_go(held);
    Icon icon = {0};
    icon.buffer = "second"; icon.data_size = 6;
    const int32_t titled = save_set_param(&mounted.point, 1, "second", 7), pictured = save_icon(&mounted.point, &icon);
    const int32_t unmounted = save_umount(&mounted.point);
    restart();
    const char next = game_reads("RVW01"); /* what the next start loads */
    NEED(next == 'a' || next == 'b');
    LOSS(next == 'b' || closed || titled || pictured || unmounted,
         "a save that failed when it was closed: close, title, picture and unmount all said 0, nothing is shown");
}

/* 2. The table of saves the engine knows in a session has 512 places. From the 513th name on, "closed until the next start"
 * is not remembered: a load that fails because another program holds the file is followed by the game's default values
 * written over the good save. */
static void more_saves_than_the_table_holds(void) {
    NEED(!game_saves("RVW02", 'a', "first"));
    restart();
    for (int i = 0; i < 512; ++i) { /* 512 other saves the game has opened in this session */
        char name[16];
        MountResult mounted;
        snprintf(name, sizeof(name), "FILL%03d", i);
        NEED(!mount_save(name, MODE_CREATE2, &mounted) && !save_umount(&mounted.point));
    }
    HANDLE held = hold("RVW02", FIRST_FILE, 0);
    NEED(held != INVALID_HANDLE_VALUE);
    NEED(!game_reads("RVW02")); /* the load fails: the game has default values now */
    let_go(held);
    const int64_t told = game_saves("RVW02", 'd', "default");
    LOSS(told == ERR_INTERNAL && is("RVW02", 'a', "first"),
         "after 512 other saves, a save whose load failed is not closed: default values were written over it");
}

/* 3. What a power cut leaves on exFAT or FAT32 when it comes inside the rename that replaces the old file: these file
 * systems take the old name away first and have no journal (read, not tried here: no such drive and no power cut). The
 * new content is complete under NAME.new, the old file is gone. The engine never reads a .new and the next save deletes
 * it: the only copy of the career goes without a word. */
static void only_the_new_file_is_left(void) {
    NEED(!game_saves("RVW03", 'a', "first"));
    char old[1000];
    at_file(old, sizeof(old), "RVW03", FIRST_FILE);
    put("RVW03", NEW_FILE, 'b');
    NEED(!remove(old));
    restart();
    const char seen = game_reads("RVW03"); /* the game finds no file and begins anew */
    game_saves("RVW03", 'd', "default");
    LOSS(seen == 'b' || anywhere("RVW03", 'b'),
         "old file gone, complete new file left as .new: the engine deleted it at the next save, nothing of the career is left");
}

/* 4. A save waits as .ready, and then the old file's time changes by less than two seconds without its content changing:
 * the whole user folder went through a ZIP file, a FAT32 stick or a sync service (they keep 2 s or 1 s), or the drive is
 * exFAT or FAT32 and was taken out and put in again (Windows shows the exact time only until then; read, not tried). The
 * engine takes that for "the player has put back a backup": the newest save is renamed to .unused and the game loads the
 * older one. Nobody is told. */
static void time_rounded_while_one_waits(void) {
    NEED(!game_saves("RVW04", 'a', "first"));
    HANDLE held = hold("RVW04", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    NEED(!game_saves("RVW04", 'b', "second") && waits("RVW04", 'b'));
    let_go(held);
    char path[1000];
    at_file(path, sizeof(path), "RVW04", FIRST_FILE);
    HANDLE file = CreateFileA(path, FILE_WRITE_ATTRIBUTES, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING, 0, NULL);
    FILETIME written;
    NEED(file != INVALID_HANDLE_VALUE && GetFileTime(file, NULL, NULL, &written));
    ULONGLONG ticks = (ULONGLONG)written.dwHighDateTime << 32 | written.dwLowDateTime;
    ticks -= ticks % 20000000 ? ticks % 20000000 : 20000000; /* down to two seconds, as a ZIP file keeps it */
    written.dwHighDateTime = (DWORD)(ticks >> 32); written.dwLowDateTime = (DWORD)ticks;
    NEED(SetFileTime(file, NULL, NULL, &written) && CloseHandle(file));
    NEED(holds("RVW04", FIRST_FILE, 'a')); /* the content is the old file's, untouched */
    restart();
    const char seen = game_reads("RVW04");
    LOSS(seen == 'b', "the old file's time was rounded, nothing else: the game loads the OLDER save");
    LOSS(!left("RVW04", ".unused"), "the newest save was renamed to .unused, where nothing reads it again");
}

/* 5. A save that waits is put in place only when the same save is opened again. The other program lets go a moment later,
 * the session goes on with other saves and ends in order: the newest content still lies in a file that only this version
 * of the engine reads. An older version of the engine in the same folder (the launcher's Stable beside a Beta), a save
 * editor, or a copy of SAVE_000.dat gets the older state; if the older engine then saves, the newer one is set aside as
 * .unused at the next start of the new one. */
static void waits_until_the_session_ends(void) {
    NEED(!game_saves("RVW05", 'a', "first"));
    HANDLE held = hold("RVW05", FIRST_FILE, FILE_SHARE_READ);
    NEED(held != INVALID_HANDLE_VALUE);
    NEED(!game_saves("RVW05", 'b', "second") && waits("RVW05", 'b'));
    let_go(held); /* a moment later nobody holds it any more */
    NEED(!game_saves("RVW05B", 'x', "other")); /* the game goes on, with another save */
    const int finished = runtime_finish_writing(3000, NULL); /* the window is closed, the engine ends in order */
    atomic_store(&changes_held, 0);
    NEED(finished >= 0);
    LOSS(holds("RVW05", FIRST_FILE, 'b'),
         "the holder let go long ago and the engine ended in order, but SAVE_000.dat still has the older content");
    /* The older engine, as it reads and writes: by the file's own name, in place. */
    const int older_loads_old = holds("RVW05", FIRST_FILE, 'a');
    put("RVW05", FIRST_FILE, 'o');
    restart();
    const char seen = game_reads("RVW05");
    LOSS(!older_loads_old, "an older engine in between loads the state before the last save");
    LOSS(seen != 'o' || !left("RVW05", ".unused") || !older_loads_old,
         "after it saved, the last save of the new engine is .unused: that progress is gone without a word");
}

/* 6. The game leaves the save with the file still open. The review expected the new content in place. Turned round after
 * reading the game (Show 24, 1.00: 0xea6020 to 0xea602d): it closes a file as soon as its last byte is written, so one that
 * is still open is empty, half written or failed. The old save has to stay whole then, and the log has to say so. For a
 * game that simply never closes its file this would be wrong: look for that line in its log first. */
static int logged_while_leaving(const MountPoint *point, const char *text) {
    char path[1000], bytes[4096] = {0};
    snprintf(path, sizeof(path), "%s/leaving.log", folder);
    fflush(stdout);
    const int out = dup(1), log = open(path, O_RDWR | O_CREAT | O_TRUNC, 0666);
    if (out < 0 || log < 0 || dup2(log, 1) < 0) return -1;
    save_umount(point);
    fflush(stdout);
    const int back = dup2(out, 1);
    close(out);
    close(log);
    FILE *f = fopen(path, "rb");
    if (back < 0 || !f) return -1;
    (void)!fread(bytes, 1, sizeof(bytes) - 1, f);
    fclose(f);
    fputs(bytes, stdout);
    return strstr(bytes, text) != NULL;
}
static void unmounted_with_the_file_open(void) {
    static const int written[] = {0, 2, PARTS};
    for (int i = 0; i < 3; ++i) {
        char save[16];
        snprintf(save, sizeof(save), "RVW06%d", i);
        NEED(!game_saves(save, 'a', "first"));
        MountResult mounted;
        NEED(!mount_save(save, 2, &mounted));
        const int64_t fd = game_opens(&mounted, FIRST_FILE);
        NEED(fd >= 0 && !game_writes(fd, 'b', written[i]));
        const int said = logged_while_leaving(&mounted.point, "was still open when the game closed the save; the old one stays");
        LOSS(holds(save, FIRST_FILE, 'a') && !left(save, ".new"), "a save the game never finished has taken the old one's place");
        LOSS(said == 1, "the old save stays and the log does not say so");
        runtime_file_close((int)fd);
        restart();
        LOSS(game_reads(save) == 'a', "the next start does not load the old save");
        LOSS(!game_saves(save, 'c', "third") && is(save, 'c', "third"), "the next save does not work");
    }
}

static const struct { const char *name; void (*run)(void); } reviews[] = {
    {"1 failed at close, nobody is told", failed_at_close_nobody_is_told},
    {"2 more saves than the table holds", more_saves_than_the_table_holds},
    {"3 only the new file is left", only_the_new_file_is_left},
    {"4 time rounded while one waits", time_rounded_while_one_waits},
    {"5 waits until the session ends", waits_until_the_session_ends},
    {"6 unmounted with the file open", unmounted_with_the_file_open},
};
int main(int argc, char **argv) {
    NEED(argc == 2 || argc == 3);
    program = argv[0]; folder = argv[1];
    char app0[900], user[900];
    snprintf(app0, sizeof(app0), "%s/app0", folder);
    snprintf(user, sizeof(user), "%s/user", folder);
    NEED(!mkdir(folder, 0755) && !mkdir(app0, 0755)); /* never in a folder that was there before */
    runtime_file_configure(app0, user);
    runtime_savedata_configure("CUSA35521");
    NEED(!save_initialize(NULL));
    write_in_place(0);
    int failed = 0;
    for (size_t i = 0; i < sizeof(reviews) / sizeof(*reviews); ++i) {
        if (argc == 3 && atoi(argv[2]) != (int)i + 1) continue;
        bad = losses = 0;
        restart();
        fprintf(stderr, "%s\n", reviews[i].name);
        reviews[i].run();
        fprintf(stderr, "%s: %s\n", losses ? "FAILS (shows the loss)" : "passes", reviews[i].name);
        failed += losses != 0;
    }
    fprintf(stderr, "review of safe saving: %d of %d tests show a loss\n", failed, (int)(sizeof(reviews) / sizeof(*reviews)));
    return failed != 0;
}
#endif
