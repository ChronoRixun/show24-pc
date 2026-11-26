#ifndef BB_SHOW23_PREVIEW_H
#define BB_SHOW23_PREVIEW_H

#include <stdbool.h>
#include <stddef.h>

#define SHOW23_FRONTEND_SIZE 9260384

/* Apply the choice preview fix to a private copy of the retail 01.00 asset. */
bool show23_preview_patch(unsigned char *bytes, size_t size);

#endif
