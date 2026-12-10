/* The engine's 43:128 sinc decode against a fixture from the builder (sinc_fixture.py):
 * 16 consecutive SCW1 records of one clip and the 48 kHz PCM the Python port produces.
 * Decoding goes through commentary_decode_record, the function the AJM calls per record. */
#include "../src/runtime_commentary.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { RECORDS=16, CLIP=68 };
static void load(const char *path,void *data,size_t size) {
    FILE *file=fopen(path,"rb");
    assert(file);
    assert(fread(data,1,size,file)==size && fgetc(file)==EOF);
    assert(!fclose(file));
}
static int floor_div(int a,int b) { return a>=0 ? a/b : -((-a+b-1)/b); }
static int ceil_div(int a,int b) { return -floor_div(-a,b); }
int main(int argc,char **argv) {
    const char *dir=argc>1 ? argv[1] : "tests/data";
    char path[1024];
    unsigned char records[RECORDS*COMMENTARY_RECORD_BYTES];
    int16_t expected[RECORDS*COMMENTARY_BLOCK_SAMPLES];
    snprintf(path,sizeof(path),"%s/commentary_sinc_records.bin",dir);
    load(path,records,sizeof(records));
    snprintf(path,sizeof(path),"%s/commentary_sinc_pcm.bin",dir);
    load(path,expected,sizeof(expected));

    /* The delay and history are the smallest the filter alignment allows: the last output's
     * first tap lies in input sample 344 (this record's lookahead), so one sample less delay
     * would put it in input sample 345; the first output's last tap is input sample -19. */
    const int base=COMMENTARY_SINC_CENTER-COMMENTARY_SINC_DOWN*COMMENTARY_SINC_DELAY;
    const int last=base+COMMENTARY_SINC_DOWN*(COMMENTARY_BLOCK_SAMPLES-1);
    assert(floor_div(last,COMMENTARY_SINC_UP)==COMMENTARY_IMA_SAMPLES-1);
    assert(floor_div(last+COMMENTARY_SINC_DOWN,COMMENTARY_SINC_UP)==COMMENTARY_IMA_SAMPLES);
    const int top=COMMENTARY_SINC_PRE_PAD+COMMENTARY_SINC_TAPS-1;
    assert(ceil_div(base-top,COMMENTARY_SINC_UP)==-COMMENTARY_SINC_HISTORY);

    CommentaryStream stream={0};
    for (unsigned k=0;k<RECORDS;++k) {
        int16_t pcm[COMMENTARY_BLOCK_SAMPLES];
        uint32_t clip=0,index=0;
        const char *reason=NULL;
        assert(commentary_decode_record(records+k*COMMENTARY_RECORD_BYTES,pcm,COMMENTARY_INTERP_SINC,
                                        RECORDS,&stream,&clip,&index,&reason));
        assert(clip==CLIP && index==k && !reason);
        if (memcmp(pcm,expected+k*COMMENTARY_BLOCK_SAMPLES,sizeof(pcm))) {
            unsigned at=0;
            while (pcm[at]==expected[k*COMMENTARY_BLOCK_SAMPLES+at]) ++at;
            fprintf(stderr,"record %u sample %u: got %d, want %d\n",k,at,pcm[at],
                    expected[k*COMMENTARY_BLOCK_SAMPLES+at]);
            return 1;
        }
    }
    assert(stream.started && stream.clip==CLIP && stream.next==RECORDS);
    puts("PASS: 16 sinc records decode bit-exact through commentary_decode_record");

    /* A skipped ordinal is a stream error and leaves the expected ordinal untouched. */
    CommentaryStream gap={0};
    int16_t pcm[COMMENTARY_BLOCK_SAMPLES];
    uint32_t clip=0,index=0;
    const char *reason=NULL;
    assert(commentary_decode_record(records,pcm,COMMENTARY_INTERP_SINC,RECORDS,&gap,&clip,&index,&reason));
    assert(!commentary_decode_record(records+2*COMMENTARY_RECORD_BYTES,pcm,COMMENTARY_INTERP_SINC,
                                     RECORDS,&gap,&clip,&index,&reason));
    assert(reason && index==2 && gap.next==1);
    CommentaryStream fresh={0};
    assert(!commentary_decode_record(records+COMMENTARY_RECORD_BYTES,pcm,COMMENTARY_INTERP_SINC,
                                     1,&fresh,&clip,&index,&reason));
    assert(reason && index==1);
    puts("PASS: a gap in the ordinals and an index past the declared count are rejected");

    /* Record 0 starts from a zero history; a seeded history changes its samples. */
    CommentaryStream seeded={.started=1,.clip=CLIP,.next=0};
    for (unsigned i=0;i<COMMENTARY_SINC_HISTORY;++i) seeded.history[i]=3000;
    assert(commentary_decode_record(records,pcm,COMMENTARY_INTERP_SINC,RECORDS,&seeded,&clip,&index,&reason));
    assert(memcmp(pcm,expected,sizeof(pcm)));
    CommentaryStream zeroed={0};
    assert(commentary_decode_record(records,pcm,COMMENTARY_INTERP_SINC,RECORDS,&zeroed,&clip,&index,&reason));
    assert(!memcmp(pcm,expected,sizeof(pcm)));
    puts("PASS: record 0 uses a zero history, and the history reaches the output");
    return 0;
}
