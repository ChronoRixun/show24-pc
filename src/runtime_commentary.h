#ifndef BB_COMMENTARY_H
#define BB_COMMENTARY_H

#include <stdint.h>
#include <stdio.h>

enum {
    COMMENTARY_RECORD_BYTES=192, COMMENTARY_IMA_BYTES=176, COMMENTARY_IMA_SAMPLES=345,
    COMMENTARY_FRAME_BYTES=48, COMMENTARY_FRAME_SAMPLES=256, COMMENTARY_BLOCK_SAMPLES=1024,
    COMMENTARY_SHARDS=3, COMMENTARY_FILES=4, COMMENTARY_TABLE=3,
    /* 43:128 windowed-sinc interpolation, the polyphase form of scipy's resample_poly
     * with up=128, down=43 and window=("kaiser", 10). */
    COMMENTARY_SINC_TAPS=2561, COMMENTARY_SINC_PRE_PAD=10, COMMENTARY_SINC_CENTER=1290,
    COMMENTARY_SINC_UP=128, COMMENTARY_SINC_DOWN=43, COMMENTARY_SINC_DELAY=27,
    COMMENTARY_SINC_HISTORY=19,
};

enum { COMMENTARY_INTERP_LINEAR=0, COMMENTARY_INTERP_SINC=1 };

/* One sequential commentary stream: the last record decoded, its history and the record
 * expected next. Calloc'ed state starts with a zero history. */
typedef struct {
    int started;
    uint32_t clip, next;
    int16_t history[COMMENTARY_SINC_HISTORY];
} CommentaryStream;

void commentary_pack_clear(void);
int commentary_pack_validate(FILE *descriptor, unsigned mask, const int files[COMMENTARY_FILES],
                             const int original[COMMENTARY_FILES],
                             const uint64_t lengths[COMMENTARY_FILES],
                             const uint64_t stock_lengths[COMMENTARY_FILES], const char **reason);
int commentary_selected(const unsigned char config[4]);
uint32_t commentary_clip_blocks(uint32_t id);
int commentary_interp_mode(void);
uint32_t commentary_record_clip(const unsigned char record[COMMENTARY_RECORD_BYTES]);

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
/* Decodes one record into 1024 48 kHz samples with the given interpolation (linear or
 * sinc). blocks is the clip's declared record count; the stream must be sequential.
 * On failure returns 0 and sets *reason; *clip and *index carry the record header's
 * identity either way. The stream is only advanced on success. */
int commentary_decode_record(const unsigned char record[COMMENTARY_RECORD_BYTES],
                             int16_t pcm[COMMENTARY_BLOCK_SAMPLES], int interp, uint32_t blocks,
                             CommentaryStream *stream, uint32_t *clip, uint32_t *index,
                             const char **reason);

#endif
