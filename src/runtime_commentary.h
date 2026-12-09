#ifndef BB_COMMENTARY_H
#define BB_COMMENTARY_H

#include <stdint.h>
#include <stdio.h>

enum {
    COMMENTARY_RECORD_BYTES=192, COMMENTARY_IMA_BYTES=176, COMMENTARY_IMA_SAMPLES=345,
    COMMENTARY_FRAME_BYTES=48, COMMENTARY_FRAME_SAMPLES=256, COMMENTARY_BLOCK_SAMPLES=1024,
    COMMENTARY_SHARDS=3, COMMENTARY_FILES=4, COMMENTARY_TABLE=3,
};

void commentary_pack_clear(void);
int commentary_pack_validate(FILE *descriptor, unsigned mask, const int files[COMMENTARY_FILES],
                             const int original[COMMENTARY_FILES],
                             const uint64_t lengths[COMMENTARY_FILES],
                             const uint64_t stock_lengths[COMMENTARY_FILES], const char **reason);
int commentary_selected(const unsigned char config[4]);
uint32_t commentary_clip_blocks(uint32_t id);

int commentary_trace_enabled(void);
void commentary_trace_bank_clear(void);
int commentary_trace_bank_load(int table, const uint64_t lengths[COMMENTARY_SHARDS]);
void commentary_trace_read(unsigned shard, uint64_t offset, uint64_t size);
void commentary_trace_init(uint32_t instance, const char *source, const unsigned char config[4],
                           int selected, int initialized);
void commentary_trace_parse(const unsigned char config[4], int32_t result, const uint32_t info[5]);
void commentary_trace_report(void);

int commentary_decode_ima(const unsigned char block[COMMENTARY_IMA_BYTES],
                          int16_t pcm[COMMENTARY_IMA_SAMPLES]);
int commentary_decode_record(const unsigned char record[COMMENTARY_RECORD_BYTES],
                             int16_t pcm[COMMENTARY_BLOCK_SAMPLES],
                             uint32_t *clip, uint32_t *index);

#endif
