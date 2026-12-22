/* The pause before a pitch in MLB The Show 24 01.00 (runtime_light_spread.c). */
#ifndef RUNTIME_LIGHT_SPREAD_H
#define RUNTIME_LIGHT_SPREAD_H
#include <stdint.h>
/* Changes the image if BB_LIGHT_SPREAD=1 and every checked byte is the known one; says so in one
 * line. Returns 1 when installed. Call it before the other code patches. */
int runtime_light_spread(unsigned char *image, uint64_t image_size, const char *serial, const char *version);
/* The two replaced calls, public for tests/test_light_spread.c. `manager` is the game's. */
void __attribute__((sysv_abi)) light_spread_batter_up(unsigned char *manager, uint32_t force);
void __attribute__((sysv_abi)) light_spread_end_of_play(unsigned char *manager);
#endif
