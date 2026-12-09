#ifndef BB_RUNTIME_RTTS_GUARD_H
#define BB_RUNTIME_RTTS_GUARD_H
#include <stddef.h>
#include <stdint.h>

/* SHA-256 of a whole file as 64 lowercase hex digits; 0 on success, -1 if it cannot be read. */
int runtime_sha256_file(const char *path, char hex[65]);
/* The RTTS_PLAYER null guard for MLB The Show 24 (runtime_rtts_guard.c) on a relocated image whose
 * offsets are guest offsets. exe_sha256 is the SHA-256 (hex) of the eboot.bin the image was made
 * from. Returns 1 when applied, 0 when the title or version has no guard (nothing to say), -1
 * when refused (the hash or the original bytes differ; `why` says which). Writes nothing unless
 * every check passes. */
int runtime_rtts_guard_apply(unsigned char *image, uint64_t image_size, const char *serial,
                             const char *version, const char *exe_sha256, char *why, size_t why_size);
/* probe.c: BB_RTTS_GUARD=0 disables it; otherwise hashes <app0>/eboot.bin, applies the guard and
 * logs one line (applied, skipped or disabled). Silent for other titles. */
void runtime_rtts_guard(unsigned char *image, uint64_t image_size, const char *serial,
                        const char *version, const char *app0);
#endif
