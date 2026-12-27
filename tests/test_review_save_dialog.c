/* Review 2026-12-27: the save dialog's list. Meant to FAIL with the code as it is.
 *     review-save-dialog-test <new folder with savedata/1/CUSA35521 in it>
 * Uses the harness of test_saved_load.c as it is. */
#define main saved_load_main
#include "test_saved_load.c"
#undef main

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
    term = (void *)runtime_services_resolve("sceSaveDataDialogTerminate");

    int losses = 0;
    /* Saving. The game offers a new save AND lists three existing ones; its cursor stands on an existing one (by name, or
     * "the newest"). On the console the player now chooses. Here the engine answers for the player, with the save the
     * cursor stood on: it is replaced without the list, without "Replace this save?", without a single press. */
    static const struct { uint32_t focus; const char *what; } ways[] = {{6, "by name"}, {4, "the newest"}, {3, "the last"}};
    for (size_t i = 0; i < sizeof(ways) / sizeof(*ways); ++i) {
        Items items = {.user = 1, .names = slots, .count = 4, .focus_pos = ways[i].focus, .focus = slots[3]};
        items.new_item = &items;
        held = 0;
        active = 0;
        start(&items, 1);
        char dir[32] = "untouched";
        unsigned char param[PARAM_SIZE] = "untouched";
        Result response = {.dir = dir, .param = param};
        const int32_t state = status();
        if (state == FINISHED && !result(&response) && !response.result && dir[0] && strcmp(dir, "untouched")) {
            ++losses;
            fprintf(stderr, "  LOSS: saving with a new save on offer, cursor on an existing one (%s): '%s' was chosen to be "
                            "replaced without a list, a question or a press\n", ways[i].what, dir);
        }
        if (active) { held = BBGPU_SAVE_CANCEL; status(); held = 0; }
        CHECK(term() == 0);
    }
    fprintf(stderr, "review of the save dialog: %d of 3 ways replace a save without asking\n", losses);
    return losses != 0;
}
