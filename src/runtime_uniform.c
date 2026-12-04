/* Preserve a copy of the blank Show 24 kit cache before the guest starts. */
#define _GNU_SOURCE
#include "runtime.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <unistd.h>
#endif

enum { RECORD_COUNT = 43, MIP_TABLE = 0x100, MIP_ENTRY = 32, MAX_MIPS = 32 };
enum Payload { PAYLOAD_INVALID, PAYLOAD_ZERO, PAYLOAD_PRESENT };

static uint32_t le32(const unsigned char *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static int read_at(FILE *file, long offset, void *data, size_t length) {
    return !fseek(file, offset, SEEK_SET) && fread(data, 1, length, file) == length;
}

static enum Payload payload_state(FILE *file, uint32_t length) {
    unsigned char bytes[16384];
    while (length) {
        size_t count = length < sizeof(bytes) ? length : sizeof(bytes);
        if (fread(bytes, 1, count, file) != count) return PAYLOAD_INVALID;
        for (size_t i = 0; i < count; ++i)
            if (bytes[i]) return PAYLOAD_PRESENT;
        length -= count;
    }
    return PAYLOAD_ZERO;
}

static enum Payload inspect_uniform(FILE *file) {
    static const unsigned char duni[] = {'D','U','N','I',0x68,1,3,0};
    static const unsigned char vers[] = {'V','E','R','S',1,0,8,0};
    static const unsigned char txst[] = {'T','X','S','T','P','S','4',0,8,0,0,0};
    static const char *garments[] = {"pants-color", "jersey-color", "pants-normal", "jersey-normal"};
    unsigned char prefix[16], sizes[4 * RECORD_COUNT], header[MIP_TABLE];
    unsigned char mip_table[MAX_MIPS * MIP_ENTRY];
    if (fseek(file, 0, SEEK_END)) return PAYLOAD_INVALID;
    long end = ftell(file);
    if (end < 0x16e + (long)sizeof(sizes) || !read_at(file, 0, prefix, sizeof(prefix)))
        return PAYLOAD_INVALID;
    long offset;
    if (!memcmp(prefix, duni, sizeof(duni)))
        offset = 0x16e;
    else if (!memcmp(prefix, vers, sizeof(vers)) && !memcmp(prefix + 8, duni, sizeof(duni)))
        offset = 0x178;
    else
        return PAYLOAD_INVALID;

    long footer = end - sizeof(sizes);
    if (footer < offset || !read_at(file, footer, sizes, sizeof(sizes))) return PAYLOAD_INVALID;
    unsigned seen = 0;
    int populated = 0;
    for (unsigned i = 0; i < RECORD_COUNT; ++i) {
        uint32_t length = le32(sizes + 4 * i);
        if (!length && i) continue;
        if (length < MIP_TABLE + MIP_ENTRY || length > (uint32_t)(footer - offset) ||
            !read_at(file, offset, header, MIP_TABLE) || memcmp(header, txst, sizeof(txst)) ||
            le32(header + 0xc) != length || le32(header + 0x10) != length)
            return PAYLOAD_INVALID;

        const char *name = (const char *)header + 0x30;
        if (!memchr(name, 0, 0x40) || !*name) return PAYLOAD_INVALID;
        unsigned garment = 0;
        for (unsigned j = 0; j < sizeof(garments) / sizeof(*garments); ++j)
            if (!strcmp(name, garments[j])) garment = 1u << j;
        uint32_t mips = le32(header + 0x18);
        uint32_t size = le32(header + 0x80);
        if (!mips || mips > MAX_MIPS || mips > (length - MIP_TABLE) / MIP_ENTRY || !size ||
            size != length - (MIP_TABLE + MIP_ENTRY * mips) ||
            !read_at(file, offset + MIP_TABLE, mip_table, MIP_ENTRY * mips))
            return PAYLOAD_INVALID;
        uint32_t covered = 0;
        for (uint32_t level = 0; level < mips; ++level) {
            const unsigned char *entry = mip_table + MIP_ENTRY * level;
            uint32_t count = le32(entry + 4);
            if (le32(entry) != covered || !count || count > size - covered)
                return PAYLOAD_INVALID;
            covered += count;
        }
        if (covered != size) return PAYLOAD_INVALID;

        if (i == 0 || garment) {
            /* Seven 32-byte descriptors put the jersey and pants pixels at +0x1e0. */
            if ((i == 0 && (strcmp(name, "ColorPalette") || mips != 1 || size != 256)) ||
                (garment && (mips != 7 || (seen & garment))))
                return PAYLOAD_INVALID;
            enum Payload state = payload_state(file, size);
            if (state == PAYLOAD_INVALID || (i == 0 && state != PAYLOAD_PRESENT))
                return PAYLOAD_INVALID;
            if (garment && state == PAYLOAD_PRESENT) populated = 1;
            seen |= garment;
        }
        offset += length;
    }
    if (offset != footer || seen != (1u << (sizeof(garments) / sizeof(*garments))) - 1)
        return PAYLOAD_INVALID;
    return populated ? PAYLOAD_PRESENT : PAYLOAD_ZERO;
}

/* Return 0 on success, 1 for an occupied backup name, or -1 on failure. */
static int move_to_backup(const char *path, const char *backup) {
#ifdef _WIN32
    if (GetFileAttributesA(backup) != INVALID_FILE_ATTRIBUTES) return 1;
    if (MoveFileA(path, backup)) return 0;
    DWORD error = GetLastError();
    return error == ERROR_ALREADY_EXISTS || error == ERROR_FILE_EXISTS ? 1 : -1;
#else
    if (!renameat2(AT_FDCWD, path, AT_FDCWD, backup, RENAME_NOREPLACE)) return 0;
    return errno == EEXIST ? 1 : -1;
#endif
}

static void repair_side(const char *side) {
    char guest[80], path[1024], backup[1070];
    snprintf(guest, sizeof(guest), "/download0/ARENAUNIFORMS/%s/GENERATEDUNIFORM.BIN", side);
    if (runtime_file_translate(guest, path, sizeof(path))) {
        printf("Uniform cache: kept %s (host path unavailable)\n", guest);
        return;
    }

#ifdef _WIN32
    DWORD attrs = GetFileAttributesA(path);
    if (attrs != INVALID_FILE_ATTRIBUTES &&
        (attrs & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT))) {
#else
    struct stat status;
    if (!lstat(path, &status) && !S_ISREG(status.st_mode)) {
#endif
        printf("Uniform cache: kept %s (not a regular file)\n", path);
        return;
    }
    FILE *file = fopen(path, "rb");
    if (!file) {
        printf("Uniform cache: %s (%s)\n", path, errno == ENOENT ? "missing" : "could not open");
        return;
    }
    enum Payload state = inspect_uniform(file);
    if (fclose(file)) state = PAYLOAD_INVALID;
    if (state != PAYLOAD_ZERO) {
        printf("Uniform cache: kept %s (%s)\n", path,
               state == PAYLOAD_PRESENT ? "populated" : "unrecognized or incomplete file");
        return;
    }

    unsigned suffix = 0;
    int moved;
    do {
        if (suffix) snprintf(backup, sizeof(backup), "%s.blank-bak.%u", path, suffix);
        else snprintf(backup, sizeof(backup), "%s.blank-bak", path);
        moved = move_to_backup(path, backup);
        ++suffix;
    } while (moved == 1 && suffix);
    if (moved == 0) printf("Uniform cache: backed up blank %s to %s\n", path, backup);
    else printf("Uniform cache: kept %s (could not create backup)\n", path);
}

void runtime_uniform_repair(const char *serial) {
    if (strcmp(serial, "CUSA43942")) return;
    const char *readback = getenv("BB_SHOW_UNIFORM_READBACK");
    if (readback && !strcmp(readback, "0")) {
        puts("Uniform cache: repair disabled by BB_SHOW_UNIFORM_READBACK=0");
        return;
    }
    repair_side("HOME");
    repair_side("AWAY");
}
