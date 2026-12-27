// bbport: what a press does in the list of saves. Without a window and without a clock of its own, so that
// tests/test_save_choice.cpp can try every order of presses.
#pragma once
#include <algorithm>
#include <cstdint>
#include "../bbgpu.h"

struct BbSaveChoice {
    static constexpr std::int64_t Pause = 500; ///< ms: one press can arrive twice, from the window and from the game

    int use = BBGPU_SAVE_TO_LOAD; ///< BBGPU_SAVE_TO_...
    int rows = 0, cursor = 0, result = BBGPU_SAVE_CANCELLED;
    bool asks_again = false; ///< the second question is open: replacing and deleting can't be taken back
    bool let_go = false;     ///< since it opened, the game has seen the controller without a button
    bool scroll = false;
    std::int64_t asked = 0;

    bool GoneForGood() const {
        return use != BBGPU_SAVE_TO_LOAD;
    }
    void Begin(int count, int selected, int purpose, std::int64_t now) {
        *this = {};
        use = purpose;
        rows = count;
        cursor = selected;
        result = BBGPU_SAVE_PENDING;
        scroll = true;
        asked = now; // the press that opened the list comes first
    }
    void Input(std::uint32_t pressed, std::int64_t now) {
        if (result != BBGPU_SAVE_PENDING) {
            return;
        }
        if (asks_again) {
            // Held longer than the pause while the game stood still, the press that opened the question would
            // answer it as well: so the button has to be let go first.
            let_go |= (pressed & BBGPU_SAVE_RELEASED) != 0;
            if (now - asked < Pause) {
                return;
            }
            if (pressed & BBGPU_SAVE_CANCEL) {
                asks_again = false;
                scroll = true;
                asked = now;
            } else if ((pressed & BBGPU_SAVE_CONFIRM) && let_go) {
                result = cursor;
            }
            return;
        }
        if (GoneForGood() && now - asked < Pause) {
            return; // the press that went back must not cancel as well
        }
        if (pressed & BBGPU_SAVE_CANCEL) {
            result = BBGPU_SAVE_CANCELLED;
            return;
        }
        const int move = bool(pressed & BBGPU_SAVE_DOWN) - bool(pressed & BBGPU_SAVE_UP);
        const int next = std::clamp(cursor + move, 0, std::max(rows - 1, 0));
        scroll |= next != cursor;
        cursor = next;
        if (pressed & BBGPU_SAVE_CONFIRM) {
            if (GoneForGood()) {
                asks_again = true;
                let_go = false;
                asked = now;
            } else {
                result = cursor;
            }
        }
    }
};
