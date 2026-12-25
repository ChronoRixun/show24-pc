// For tests of single headers: the engine's assertions end the game, here they end the test.
#pragma once
#include <cstdio>
#include <cstdlib>
#define ASSERT_MSG(condition, ...)                                                                 \
    do {                                                                                           \
        if (!(condition)) {                                                                        \
            std::fprintf(stderr, "The engine would have ended the game: %s\n", #condition);        \
            std::exit(23);                                                                         \
        }                                                                                          \
    } while (false)
#define ASSERT(condition) ASSERT_MSG(condition, "")
