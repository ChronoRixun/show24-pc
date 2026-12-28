// The list of saves: replacing and deleting take two presses of the player, whatever comes twice, late or held.
#include "bbport_save_choice.h"
#include <cstdio>
#include <cstdlib>

#define CHECK(condition) do { if (!(condition)) { \
    std::fprintf(stderr, "Save choice regression, line %d: %s\n", __LINE__, #condition); std::exit(1); \
} } while (0)

int main() {
    const std::uint32_t yes = BBGPU_SAVE_CONFIRM, no = BBGPU_SAVE_CANCEL, down = BBGPU_SAVE_DOWN, free = BBGPU_SAVE_RELEASED;
    const int open = BBGPU_SAVE_PENDING;
    for (const int use : {int(BBGPU_SAVE_TO_REPLACE), int(BBGPU_SAVE_TO_DELETE)}) {
        BbSaveChoice c;
        const auto question = [&] { // on row 1, one second after the list opened
            c.Begin(3, 0, use, 1000);
            c.Input(yes, 1100); // the press that opened the list
            CHECK(!c.asks_again && c.result == open);
            c.Input(down, 2000);
            c.Input(yes, 2010);
            CHECK(c.asks_again && c.cursor == 1 && c.result == open);
        };
        question();
        c.Input(yes, 2020); // the same press from the other side
        c.Input(yes, 2620); // and again after the game stood still, never let go
        c.Input(yes, 9000);
        CHECK(c.result == open);
        c.Input(free, 9010);
        c.Input(yes, 9020);
        CHECK(c.result == 1); // let go and pressed again

        question();
        c.Input(free, 2100); // let go within the pause counts, the press within it does not
        c.Input(yes, 2200);
        CHECK(c.result == open);
        c.Input(yes, 2600);
        CHECK(c.result == 1);

        question();
        c.Input(no, 2600); // back to the list, also while the button is held
        CHECK(!c.asks_again && c.result == open && c.cursor == 1);
        c.Input(no, 2700); // the press that went back does not cancel as well
        CHECK(c.result == open);
        c.Input(yes, 3200); // asked again from the beginning: letting go before doesn't count
        CHECK(c.asks_again && c.result == open);
        c.Input(yes, 3900);
        CHECK(c.result == open);
        c.Input(no, 4000);
        c.Input(no, 4600);
        CHECK(c.result == BBGPU_SAVE_CANCELLED);
        c.Input(yes, 6000);
        CHECK(c.result == BBGPU_SAVE_CANCELLED); // decided is decided
    }
    BbSaveChoice c; // loading takes one press, at once
    c.Begin(2, 1, BBGPU_SAVE_TO_LOAD, 0);
    c.Input(down, 1);
    CHECK(c.cursor == 1 && c.result == open);
    c.Input(yes, 2);
    CHECK(c.result == 1);
    std::puts("save choice: all checks passed");
}
