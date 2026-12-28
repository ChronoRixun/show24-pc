/* Exercise the guest dialog exports and real filesystem slot enumeration. */
#define _GNU_SOURCE
#include "runtime.h"
#include "gpu/bbgpu.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>

#define CHECK(condition) do { if (!(condition)) { \
    fprintf(stderr, "Saved load regression, line %d: %s\n", __LINE__, #condition); exit(1); \
} } while (0)

enum { RUNNING = 2, FINISHED = 3, PARAM_SIZE = 1328 };
static const char *user_dir;
static uint32_t held;
static unsigned row_count;
static int cursor, overlay_result, active, overlay_available = 1, use = -1;
static char row_titles[3][128];

int bbgpu_save_list_begin(const BbGpuSaveRow *rows, uint32_t count, uint32_t selected, int purpose) {
    use = purpose;
    CHECK(!active && count && count <= 3 && selected < count);
    if (!overlay_available) return 0;
    active = 1;
    row_count = count;
    cursor = (int)selected;
    overlay_result = BBGPU_SAVE_PENDING;
    for (unsigned i = 0; i < count; ++i)
        snprintf(row_titles[i], sizeof(row_titles[i]), "%s", rows[i].title);
    return 1;
}
int bbgpu_save_list_poll(uint32_t pressed) {
    CHECK(active);
    if ((pressed & BBGPU_SAVE_UP) && cursor > 0) --cursor;
    if ((pressed & BBGPU_SAVE_DOWN) && cursor + 1 < (int)row_count) ++cursor;
    if (pressed & BBGPU_SAVE_CONFIRM) overlay_result = cursor;
    if (pressed & BBGPU_SAVE_CANCEL) overlay_result = BBGPU_SAVE_CANCELLED;
    return overlay_result;
}
void bbgpu_save_list_end(void) { CHECK(active); active = 0; }
uint32_t runtime_pad_savedata_buttons(void) { return held; }

const char *runtime_file_user_dir(void) { return user_dir; }
const char *runtime_symbol(const char *name) { return name; }
uintptr_t runtime_lookup(const RuntimeExport *table, size_t count, const char *name) {
    for (size_t i = 0; i < count; ++i)
        if (!strcmp(table[i].name, name)) return (uintptr_t)table[i].function;
    return 0;
}

/* These exports link into the harness but must never be called by this test. */
uintptr_t bbgpu_resolve(const char *name) { (void)name; abort(); }
int bbgpu_text_input_begin(const char *text, const char *prompt) { (void)text; (void)prompt; abort(); }
void bbgpu_text_input_accept(void) { abort(); }
int bbgpu_text_input_poll(char *text, uint64_t size) { (void)text; (void)size; abort(); }
int runtime_pad_ime_confirm_down(void) { abort(); }
long compat_utc_offset(time_t t) { (void)t; abort(); }
int local_service_requested(void) { return 0; }
void local_service_login_seen(void) { abort(); }
void compat_sleep_ns(uint64_t ns) { (void)ns; abort(); }
int compat_remove_tree(const char *path) { (void)path; abort(); }
int compat_errno_from_win32(unsigned long error) { (void)error; abort(); }
_Thread_local int runtime_ndgi_open;
int32_t *runtime_errno(void) { abort(); }
int runtime_file_mount(const char *guest, const char *host) { (void)guest; (void)host; abort(); }
void runtime_file_watch_saves(RuntimeSaveWatch watch) { (void)watch; }
void runtime_change_begin(void) { abort(); }
void runtime_change_end(void) { abort(); }
void runtime_file_saves_finish(void) {}
int runtime_file_save_waits(const char *path) { (void)path; return 0; }
int runtime_file_unmount(const char *guest) { (void)guest; abort(); }
int runtime_file_gap(const char *guest) { (void)guest; return 0; }
int64_t runtime_file_close(int fd) { (void)fd; abort(); }
int64_t runtime_file_open(const char *path, int flags, int mode) {
    (void)path; (void)flags; (void)mode; abort();
}
int64_t runtime_file_read(int fd, void *buffer, uint64_t size) {
    (void)fd; (void)buffer; (void)size; abort();
}

typedef struct {
    int32_t user, pad;
    const char *title;
    const char (*names)[32];
    uint32_t count, pad2;
    const void *new_item;
    uint32_t focus_pos, pad3;
    const char *focus;
} Items;
typedef struct {
    unsigned char base[48];
    uint32_t size, mode, type, pad;
    const void *anim;
    const Items *items;
    const void *messages[4];
    void *user_data;
} Dialog;
typedef struct {
    uint32_t mode, result, button, pad;
    char *dir;
    unsigned char *param;
    void *user_data;
} Result;

static ABI int32_t (*init)(void), (*status)(void), (*term)(void);
static ABI int32_t (*open_dialog)(const Dialog *);
static ABI int32_t (*result)(Result *);
static ABI int32_t (*close_dialog)(const void *);
static const char slots[][32] = {"CTEAM_Z", "CTEAM_MISSING", "CTEAM_A", "CTEAM_B"};

static void write_metadata(const char *slot, const char *title, const char *subtitle, const char *detail) {
    char path[1024];
    snprintf(path, sizeof(path), "%s/savedata/1/CUSA35521/%s.sce_sys/param.bin", user_dir, slot);
    unsigned char param[PARAM_SIZE] = {0};
    memcpy(param, title, strlen(title));
    memcpy(param + 128, subtitle, strlen(subtitle));
    memcpy(param + 256, detail, strlen(detail));
    FILE *f = fopen(path, "wb");
    CHECK(f && fwrite(param, sizeof(param), 1, f) == 1 && fclose(f) == 0);
}

static void make_save(const char *slot, const char *title) {
    char path[1024];
    snprintf(path, sizeof(path), "%s/savedata/1/CUSA35521/%s", user_dir, slot);
    CHECK(mkdir(path, 0755) == 0);
    snprintf(path, sizeof(path), "%s/savedata/1/CUSA35521/%s.sce_sys", user_dir, slot);
    CHECK(mkdir(path, 0755) == 0);
    write_metadata(slot, title, "", "");
}

/* Synthetic LE59 container with one profile, matching the layout of the show's team export. */
static void expect_result(uint32_t outcome, const char *name, const char *title) {
    char dir[32] = "untouched";
    unsigned char param[PARAM_SIZE] = "untouched";
    Result response = {.dir = dir, .param = param};
    CHECK(status() == FINISHED);
    CHECK(result(&response) == 0 && response.mode == 1 && response.result == outcome);
    CHECK(!strcmp(dir, name) && !strcmp((char *)param, title));
    CHECK(term() == 0 && !active);
}

static void start(const Items *items, uint32_t type) {
    Dialog dialog = {.size = sizeof(dialog), .mode = 1, .type = type, .items = items};
    CHECK(init() == 0 && open_dialog(&dialog) == 0);
}

static void release_buttons(void) {
    held = 0;
    CHECK(status() == RUNNING);
}

int main(int argc, char **argv) {
    CHECK(argc == 2);
    user_dir = argv[1];
    runtime_savedata_configure("CUSA35521");
    make_save(slots[0], "First");
    make_save(slots[2], "Second");
    make_save(slots[3], "Third");

    init = (void *)runtime_services_resolve("sceSaveDataDialogInitialize");
    open_dialog = (void *)runtime_services_resolve("sceSaveDataDialogOpen");
    status = (void *)runtime_services_resolve("sceSaveDataDialogUpdateStatus");
    result = (void *)runtime_services_resolve("sceSaveDataDialogGetResult");
    close_dialog = (void *)runtime_services_resolve("sceSaveDataDialogClose");
    term = (void *)runtime_services_resolve("sceSaveDataDialogTerminate");

    Items items = {.user = 1, .names = slots, .count = 4};
    held = BBGPU_SAVE_CONFIRM;
    start(&items, 2);
    CHECK(status() == RUNNING); /* The press that opens Load must not confirm row one. */
    CHECK(active && row_count == 3 && cursor == 0 && use == BBGPU_SAVE_TO_LOAD);
    CHECK(!strcmp(row_titles[0], "First") && !strcmp(row_titles[1], "Second")
          && !strcmp(row_titles[2], "Third"));
    release_buttons();
    held = BBGPU_SAVE_DOWN;
    CHECK(status() == RUNNING && cursor == 1);
    CHECK(status() == RUNNING && cursor == 1); /* Held input advances only once. */
    release_buttons();
    held = BBGPU_SAVE_CONFIRM;
    expect_result(0, slots[2], "Second");

    held = 0;
    items.focus_pos = 6;
    items.focus = slots[3];
    start(&items, 2);
    CHECK(status() == RUNNING && cursor == 2);
    overlay_result = 2; /* A selection confirmed by the actual GUI follows the same result path. */
    expect_result(0, slots[3], "Third");

    items.focus_pos = 0;
    start(&items, 2);
    held = BBGPU_SAVE_CONFIRM;
    expect_result(0, slots[0], "First");

    held = 0;
    start(&items, 2);
    held = BBGPU_SAVE_CANCEL;
    expect_result(1, "untouched", "untouched");
    held = 0;
    start(&items, 2);
    CHECK(close_dialog(NULL) == 0);
    expect_result(1, "untouched", "untouched");

    overlay_available = 0;
    start(&items, 2);
    expect_result(1, "untouched", "untouched");

    items.names = slots + 1;
    items.count = 2;
    start(&items, 2);
    expect_result(0, slots[2], "Second");
    items.count = 1;
    start(&items, 2);
    expect_result(1, "untouched", "untouched");

    items.names = slots;
    items.count = 4;
    items.new_item = &items;
    start(&items, 1);
    expect_result(0, "", "untouched");
    /* Saving, and the game offers no new save because all places are taken: the player chooses which one is replaced.
     * It was the first one, without a question. */
    items.new_item = NULL;
    start(&items, 1);
    expect_result(1, "untouched", "untouched"); /* nobody can be asked: nothing is replaced */
    overlay_available = 1;
    held = BBGPU_SAVE_CONFIRM;
    start(&items, 1);
    CHECK(status() == RUNNING && active && use == BBGPU_SAVE_TO_REPLACE && row_count == 3); /* the press that opened it replaces nothing */
    release_buttons();
    held = BBGPU_SAVE_DOWN;
    CHECK(status() == RUNNING && cursor == 1);
    release_buttons();
    held = BBGPU_SAVE_CONFIRM;
    expect_result(0, slots[2], "Second");
    held = 0;
    start(&items, 1);
    held = BBGPU_SAVE_CANCEL;
    expect_result(1, "untouched", "untouched");
    held = 0;
    items.new_item = &items;
    start(&items, 1);
    expect_result(0, "", "untouched"); /* with a place left: a new save, no list */
    items.new_item = NULL;
    items.names = slots + 2;
    items.count = 1;
    start(&items, 1);
    expect_result(0, slots[2], "Second"); /* a kind with one place only, like the settings */
    items.names = slots;
    items.count = 4;
    /* Deleting: it was always answered "cancelled", so nothing could be deleted. Now the player chooses, always in the list,
     * which asks twice: the game's own question afterwards is answered with yes, and nobody sees it. */
    items.new_item = &items; /* never an offer of a new save here */
    held = BBGPU_SAVE_CONFIRM;
    start(&items, 3);
    CHECK(status() == RUNNING && active && use == BBGPU_SAVE_TO_DELETE && row_count == 3); /* the press that opened it deletes nothing */
    release_buttons();
    held = BBGPU_SAVE_DOWN;
    CHECK(status() == RUNNING && cursor == 1);
    release_buttons();
    held = BBGPU_SAVE_CONFIRM;
    expect_result(0, slots[2], "Second");
    held = 0;
    start(&items, 3);
    held = BBGPU_SAVE_CANCEL;
    expect_result(1, "untouched", "untouched");
    held = 0;
    items.names = slots + 2;
    items.count = 1;
    start(&items, 3);
    CHECK(status() == RUNNING && active && row_count == 1 && use == BBGPU_SAVE_TO_DELETE); /* the only one: asked for all the same */
    held = BBGPU_SAVE_CANCEL;
    expect_result(1, "untouched", "untouched");
    held = 0;
    overlay_available = 0;
    start(&items, 3);
    expect_result(1, "untouched", "untouched"); /* nobody can be asked: nothing is deleted */
    overlay_available = 1;
    items.names = slots + 1; /* the one that is missing */
    start(&items, 3);
    expect_result(1, "untouched", "untouched");
    puts("Saved load passed: 3 entries, held input, focus, cancel, close, unavailable UI, single/empty loads, new saves and deleting");
    return 0;
}
