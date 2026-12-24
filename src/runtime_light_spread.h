/* The pause before a pitch in MLB The Show 24 01.00 (runtime_light_spread.c). */
#ifndef RUNTIME_LIGHT_SPREAD_H
#define RUNTIME_LIGHT_SPREAD_H
#include <stdint.h>
/* Changes the image if the setting is on and every checked byte is the known one; says so in one line.
 * `saved`: light_spread in bbport.ini; BB_LIGHT_SPREAD=1 or 0 goes before it. `online` (may be NULL) says
 * whether a match against another player is running: then the two calls do what they always did.
 * Returns 1 when installed. Call it before the other code patches. */
int runtime_light_spread(unsigned char *image, uint64_t image_size, const char *serial, const char *version,
                         int saved, int (*online)(void));
/* The two replaced calls, public for tests/test_light_spread.c. `manager` is the game's. */
void __attribute__((sysv_abi)) light_spread_batter_up(unsigned char *manager, uint32_t force);
void __attribute__((sysv_abi)) light_spread_end_of_play(unsigned char *manager);
#endif
