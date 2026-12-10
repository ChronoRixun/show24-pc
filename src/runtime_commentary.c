#define _GNU_SOURCE
#include "runtime.h"
#include "runtime_commentary.h"
#include "commentary_sinc_table.h"
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum {
    PXP_CLIPS=66111, FIRST_AUDIO=68, GROUP_ROWS=583, SECTOR=1024,
    ROWS_AT=0x64, GROUPS_AT=0x1631d4, TABLE_SIZE=1455004,
    XVAG_LIMIT=65536
};
static const uint32_t shard_ends[]={7178,62709,PXP_CLIPS};
static const unsigned char selector[]={0xfe,0x71,0x05,0xf0};
static const unsigned char stock_config[]={0xfe,0x70,0x05,0xf0};
static uint32_t *clip_blocks;
static int interp_mode;

static uint16_t le16(const unsigned char *p) { return (uint16_t)(p[0]|p[1]<<8); }
static uint32_t le32(const unsigned char *p) { return le16(p)|(uint32_t)le16(p+2)<<16; }

int commentary_selected(const unsigned char config[4]) {
    return clip_blocks && !memcmp(config,selector,sizeof(selector));
}
uint32_t commentary_clip_blocks(uint32_t id) {
    return clip_blocks && id<PXP_CLIPS ? clip_blocks[id] : 0;
}
int commentary_interp_mode(void) {
    return interp_mode;
}
uint32_t commentary_record_clip(const unsigned char record[COMMENTARY_RECORD_BYTES]) {
    return le32(record+4);
}
void commentary_pack_clear(void) {
    free(clip_blocks);
    clip_blocks=NULL;
    interp_mode=COMMENTARY_INTERP_LINEAR;
}

static int read_at(int fd, void *buf, size_t size, uint64_t offset) {
    return pread(fd,buf,size,(int64_t)offset)==(ssize_t)size;
}

static uint64_t table_offset(const unsigned char *table, uint32_t id, uint32_t group) {
    return ((uint64_t)le32(table+GROUPS_AT+4*group)+le16(table+ROWS_AT+6*id))*SECTOR;
}

static unsigned clip_shard(uint32_t id) {
    return id<shard_ends[0] ? 0 : id<shard_ends[1] ? 1 : 2;
}

static int validate_table(const unsigned char *table, const uint64_t base[COMMENTARY_SHARDS+1]) {
    if (memcmp(table,"STBL\x01\x51\xce\0",8) || le32(table+8)!=PXP_CLIPS ||
        le32(table+12)!=GROUPS_AT || le16(table+24)!=SECTOR || le32(table+28)!=GROUP_ROWS ||
        table[ROWS_AT+6*PXP_CLIPS+5] ||
        table_offset(table,PXP_CLIPS,(PXP_CLIPS-1)/GROUP_ROWS)!=base[COMMENTARY_SHARDS]) return 0;
    for (unsigned i=0;i<COMMENTARY_SHARDS;++i)
        if (le32(table+36+4*i)!=shard_ends[i]) return 0;
    uint64_t last=0;
    for (uint32_t id=FIRST_AUDIO;id<PXP_CLIPS;++id) {
        const unsigned flags=table[ROWS_AT+6*id+5], shard=clip_shard(id);
        const uint64_t pos=table_offset(table,id,id/GROUP_ROWS);
        if ((flags!=2 && flags!=0x42) || pos<=last || pos<base[shard] || pos>=base[shard+1])
            return 0;
        if ((id==FIRST_AUDIO && pos!=SECTOR) ||
            (shard && id==shard_ends[shard-1] && pos!=base[shard])) return 0;
        last=pos;
    }
    return 1;
}

/* Leave room for declared clip reads and the pilot configs after boot traffic. */
enum {
    TRACE_READ_LIMIT=1100, TRACE_DECLARED_LIMIT=64,
    TRACE_INIT_LIMIT=400, TRACE_PXP_INIT_LIMIT=80, TRACE_SELECTOR_INIT_LIMIT=48,
    TRACE_PARSE_LIMIT=250, TRACE_RESERVED_PARSE_LIMIT=40, TRACE_SELECTOR_PARSE_LIMIT=16
};
typedef struct {
    uint64_t base[COMMENTARY_SHARDS+1], start[PXP_CLIPS];
    unsigned char seen[PXP_CLIPS];
} CommentaryTraceBank;
static CommentaryTraceBank *trace_bank;
static uint64_t trace_calls;

int commentary_trace_enabled(void) {
    static int mode;
    int value=__atomic_load_n(&mode,__ATOMIC_RELAXED);
    if (!value) {
        const char *env=getenv("BB_COMMENTARY_TRACE");
        value=env && !strcmp(env,"1") ? 2 : 1;
        __atomic_store_n(&mode,value,__ATOMIC_RELAXED);
    }
    return value==2;
}
static unsigned long long trace_time_us(void) {
    struct timespec now={0};
    clock_gettime(CLOCK_MONOTONIC,&now);
    return (unsigned long long)now.tv_sec*1000000+(unsigned long long)now.tv_nsec/1000;
}
static int trace_take(unsigned *count,unsigned limit) {
    unsigned used=__atomic_load_n(count,__ATOMIC_RELAXED);
    while (used<limit)
        if (__atomic_compare_exchange_n(count,&used,used+1,1,__ATOMIC_RELAXED,__ATOMIC_RELAXED)) return 1;
    return 0;
}
void commentary_trace_bank_clear(void) {
    free(trace_bank);
    trace_bank=NULL;
}
int commentary_trace_bank_load(int fd,const uint64_t lengths[COMMENTARY_SHARDS]) {
    CommentaryTraceBank *bank=calloc(1,sizeof(*bank));
    unsigned char *table=malloc(TABLE_SIZE);
    int valid=0;
    if (!bank || !table || !read_at(fd,table,TABLE_SIZE,0)) goto done;
    for (unsigned i=0;i<COMMENTARY_SHARDS;++i) {
        if (!lengths[i] || lengths[i]>(UINT64_C(4)<<30) || lengths[i]%SECTOR) goto done;
        bank->base[i+1]=bank->base[i]+lengths[i];
    }
    if (!validate_table(table,bank->base)) goto done;
    for (uint32_t id=FIRST_AUDIO;id<PXP_CLIPS;++id) bank->start[id]=table_offset(table,id,id/GROUP_ROWS);
    trace_bank=bank;
    valid=1;
done:
    free(table);
    if (!valid) free(bank);
    return valid;
}
void commentary_trace_read(unsigned shard,uint64_t offset,uint64_t size) {
    static const char *const names[]={"PXP.SKX","PXP1.SKX","PXP2.SKX"};
    static unsigned ordinary,declared;
    CommentaryTraceBank *bank=trace_bank;
    if (!bank || !size) return;
    if (__atomic_load_n(&ordinary,__ATOMIC_RELAXED)>=TRACE_READ_LIMIT &&
        (!clip_blocks || __atomic_load_n(&declared,__ATOMIC_RELAXED)>=TRACE_DECLARED_LIMIT)) return;
    const uint64_t base=bank->base[shard], length=bank->base[shard+1]-base;
    if (offset>=length) return;
    const uint64_t start=base+offset, end=start+(size<length-offset ? size : length-offset);
    const uint32_t first=shard ? shard_ends[shard-1] : FIRST_AUDIO, limit=shard_ends[shard];
    uint32_t lo=first, hi=limit;
    while (lo<hi) {
        const uint32_t mid=lo+(hi-lo)/2;
        if (bank->start[mid]<=start) lo=mid+1;
        else hi=mid;
    }
    const unsigned long long timestamp=trace_time_us();
    for (uint32_t id=lo>first ? lo-1 : first;id<limit && bank->start[id]<end;++id) {
        if (__atomic_exchange_n(&bank->seen[id],1,__ATOMIC_RELAXED)) continue;
        const int pilot=commentary_clip_blocks(id)!=0;
        if (!trace_take(pilot ? &declared : &ordinary,pilot ? TRACE_DECLARED_LIMIT : TRACE_READ_LIMIT)) continue;
        printf("Commentary trace: t_us=%llu read shard=%s clip=%u clip_offset=%llu offset=%llu size=%llu\n",
               timestamp,names[shard],id,(unsigned long long)(bank->start[id]-base),
               (unsigned long long)offset,(unsigned long long)size);
    }
}
void commentary_trace_init(uint32_t instance,const char *source,const unsigned char config[4],
                           int selected,int initialized) {
    static unsigned counts[3];
    static const unsigned limits[]={TRACE_INIT_LIMIT,TRACE_PXP_INIT_LIMIT,TRACE_SELECTOR_INIT_LIMIT};
    unsigned category=0;
    if (!memcmp(config,selector,sizeof(selector))) category=2;
    else if (!memcmp(config,stock_config,sizeof(stock_config))) category=1;
    if (!trace_take(&counts[category],limits[category])) return;
    printf("Commentary trace: t_us=%llu init instance=%u source=%s config=%02X %02X %02X %02X "
           "matched=%d selected=%d initialized=%d\n",trace_time_us(),instance,source,
           config[0],config[1],config[2],config[3],commentary_selected(config),selected,initialized);
}
void commentary_trace_parse(const unsigned char config[4],int32_t result,const uint32_t info[5]) {
    static unsigned counts[3];
    static const unsigned limits[]={TRACE_PARSE_LIMIT,TRACE_RESERVED_PARSE_LIMIT,TRACE_SELECTOR_PARSE_LIMIT};
    const uint64_t call=__atomic_add_fetch(&trace_calls,1,__ATOMIC_RELAXED);
    if (!config || !memcmp(config,stock_config,sizeof(stock_config))) return;
    unsigned category=0;
    if (!memcmp(config,selector,sizeof(selector))) category=2;
    else if (config[0]==0xfe && (config[1]&1)) category=1;
    if (!trace_take(&counts[category],limits[category])) return;
    char fields[60]="-";
    if (!result) snprintf(fields,sizeof(fields),"%u,%u,%u,%u,%u",info[0],info[1],info[2],info[3],info[4]);
    printf("Commentary trace: t_us=%llu parse call=%llu config=%02X %02X %02X %02X rc=%08X info=%s\n",
           trace_time_us(),(unsigned long long)call,config[0],config[1],config[2],config[3],
           (unsigned)result,fields);
}
void commentary_trace_report(void) {
    static unsigned reported;
    if (!commentary_trace_enabled() || __atomic_exchange_n(&reported,1,__ATOMIC_RELAXED)) return;
    printf("Commentary trace: t_us=%llu parse_calls=%llu\n",trace_time_us(),
           (unsigned long long)__atomic_load_n(&trace_calls,__ATOMIC_RELAXED));
}

static uint32_t validate_xvag(int fd, uint64_t offset, uint64_t next, uint64_t payload,
                              uint32_t blocks, const unsigned char config[4]) {
    unsigned char header[32];
    if (next-offset<sizeof(header) || !read_at(fd,header,sizeof(header),offset) ||
        memcmp(header,"XVAG",4)) return 0;
    uint32_t data_at=le32(header+4);
    uint64_t bytes=(uint64_t)blocks*COMMENTARY_RECORD_BYTES;
    if (data_at<sizeof(header)+8 || data_at>XVAG_LIMIT || data_at%4 ||
        offset+data_at!=payload || data_at+bytes>next-offset) return 0;
    unsigned char *chunks=malloc(data_at-sizeof(header));
    if (!chunks) return 0;
    uint32_t audible=0;
    if (!read_at(fd,chunks,data_at-sizeof(header),offset+sizeof(header))) goto done;
    uint32_t samples=0, at9_samples=0, at=0, size=data_at-sizeof(header);
    int fmat=0, a9in=0;
    while (size-at>=8) {
        const unsigned char *tag=chunks+at, *p=tag+8;
        uint32_t length=le32(tag+4);
        if (length>size-at-8) goto done;
        if (!memcmp(tag,"fmat",4)) {
            if (fmat++ || length!=36 || le32(p)!=1 || le32(p+4)!=9 || le32(p+16)!=1 ||
                le32(p+20)!=48000 || le32(p+24)!=bytes || le32(p+28)!=1 || le32(p+32)!=1)
                goto done;
            samples=le32(p+8);
            if (!samples || le32(p+12)!=samples) goto done;
        }
        if (!memcmp(tag,"a9in",4)) {
            if (a9in++ || length!=24 || le32(p)!=COMMENTARY_RECORD_BYTES ||
                le32(p+4)!=COMMENTARY_BLOCK_SAMPLES || memcmp(p+8,config,sizeof(selector)) ||
                le32(p+16)!=256 || le32(p+20)!=256) goto done;
            at9_samples=le32(p+12);
        }
        at+=8+((length+3)&~3u);
        if (at>size) goto done;
    }
    const uint64_t block_count=((uint64_t)samples+256+COMMENTARY_BLOCK_SAMPLES-1)/COMMENTARY_BLOCK_SAMPLES;
    if (at==size && fmat && a9in && samples==at9_samples && block_count==blocks) audible=samples;
done:
    free(chunks);
    return audible;
}

/* The descriptor grammar is bounded ASCII with canonical, unsigned decimal fields. */
static int descriptor_line(FILE *file, char line[128]) {
    size_t n=0;
    int c;
    while ((c=fgetc(file))!=EOF && c!='\n') {
        if (n==127 || (c<32 && c!='\t' && c!='\r') || c>126) return -1;
        line[n++]=(char)c;
    }
    if (c==EOF && (n || ferror(file))) return -1;
    if (!n && c==EOF) return 0;
    if (n && line[n-1]=='\r') --n;
    line[n]=0;
    return 1;
}
static int decimal_fields(const char *line, const char *tag, uint64_t *values, unsigned count) {
    size_t length=strlen(tag);
    if (strncmp(line,tag,length)) return 0;
    line+=length;
    for (unsigned i=0;i<count;++i) {
        if (*line++!='\t' || *line<'0' || *line>'9') return 0;
        uint64_t number=0;
        do {
            unsigned digit=(unsigned)(*line++-'0');
            if (number>(UINT64_MAX-digit)/10) return 0;
            number=number*10+digit;
        } while (*line>='0' && *line<='9');
        values[i]=number;
    }
    return *line==0;
}
int commentary_pack_validate(FILE *descriptor, unsigned mask, const int files[COMMENTARY_FILES],
                             const int original[COMMENTARY_FILES],
                             const uint64_t lengths[COMMENTARY_FILES],
                             const uint64_t stock_lengths[COMMENTARY_FILES], const char **reason) {
    char line[128];
    uint64_t fields[1+COMMENTARY_FILES], base[COMMENTARY_SHARDS+1]={0};
    int interp=COMMENTARY_INTERP_LINEAR;
    *reason="descriptor";
    if (!mask || (mask&8 && mask!=15) || descriptor_line(descriptor,line)!=1) return 0;
    if (!strcmp(line,"BBPXP1\tCUSA43942\t01.00\t00ce5101")) {
        /* The original descriptor: linear interpolation. */
    } else if (!strcmp(line,"BBPXP2\tCUSA43942\t01.00\t00ce5101")) {
        if (descriptor_line(descriptor,line)!=1 ||
            !decimal_fields(line,"INTERP",fields,1) || fields[0]>COMMENTARY_INTERP_SINC) return 0;
        interp=(int)fields[0];
    } else {
        if (!strncmp(line,"BBPXP1\t",7) || !strncmp(line,"BBPXP2\t",7)) *reason="pack version";
        return 0;
    }
    if (descriptor_line(descriptor,line)!=1 ||
        !decimal_fields(line,"FILES",fields,1+COMMENTARY_FILES) || fields[0]!=mask) return 0;
    *reason="size";
    for (unsigned i=0;i<COMMENTARY_FILES;++i) {
        if (!lengths[i] || lengths[i]!=fields[i+1] || lengths[i]>(UINT64_C(4)<<30) ||
            (!(mask&8) && lengths[i]!=stock_lengths[i])) return 0;
    }
    for (unsigned i=0;i<COMMENTARY_SHARDS;++i) {
        if (lengths[i]%SECTOR) return 0;
        base[i+1]=base[i]+lengths[i];
    }
    if (lengths[COMMENTARY_TABLE]!=TABLE_SIZE) return 0;
    *reason="identity";
    unsigned char skex[28];
    if (!read_at(files[0],skex,sizeof(skex),0) ||
        memcmp(skex,"SKEX\x01\x51\xce\0",8) || le32(skex+24)!=PXP_CLIPS) return 0;
    for (unsigned i=1;i<COMMENTARY_SHARDS;++i)
        if (!read_at(files[i],skex,4,0) || memcmp(skex,"XVAG",4)) return 0;
    unsigned char *table=malloc(TABLE_SIZE);
    uint32_t *counts=calloc(PXP_CLIPS,sizeof(*counts));
    int status, clips=0;
    if (!table || !counts || !read_at(files[COMMENTARY_TABLE],table,TABLE_SIZE,0) ||
        !validate_table(table,base)) goto reject;
    *reason="clip";
    while ((status=descriptor_line(descriptor,line))==1) {
        if (!decimal_fields(line,"CLIP",fields,4) || fields[0]<FIRST_AUDIO || fields[0]>=PXP_CLIPS ||
            !fields[3] || fields[3]>UINT32_MAX) goto reject;
        const uint32_t id=(uint32_t)fields[0], blocks=(uint32_t)fields[3], shard=clip_shard(id);
        const uint64_t offset=table_offset(table,id,id/GROUP_ROWS)-base[shard];
        const uint64_t end=id+1==shard_ends[shard] ? lengths[shard] :
            table_offset(table,id+1,(id+1)/GROUP_ROWS)-base[shard];
        if (counts[id] || !(mask&(1u<<shard)) || fields[1]!=offset) goto reject;
        uint32_t audible=validate_xvag(files[shard],offset,end,fields[2],blocks,selector);
        if (!audible || (!(mask&8) &&
            validate_xvag(original[shard],offset,end,fields[2],blocks,stock_config)!=audible)) goto reject;
        counts[id]=blocks;
        ++clips;
    }
    if (status<0 || !clips) goto reject;
    free(table);
    clip_blocks=counts;
    interp_mode=interp;
    *reason=NULL;
    return clips;
reject:
    free(table);
    free(counts);
    return 0;
}

/* WAV IMA applies the weighted, individually truncated step terms, low nibble first. */
int commentary_decode_ima(const unsigned char block[COMMENTARY_IMA_BYTES],
                          int16_t pcm[COMMENTARY_IMA_SAMPLES]) {
    static const int step_table[]={
          7,     8,     9,    10,    11,    12,    13,    14,    16,    17,    19,
         21,    23,    25,    28,    31,    34,    37,    41,    45,    50,    55,
         60,    66,    73,    80,    88,    97,   107,   118,   130,   143,   157,
        173,   190,   209,   230,   253,   279,   307,   337,   371,   408,   449,
        494,   544,   598,   658,   724,   796,   876,   963,  1060,  1166,  1282,
       1411,  1552,  1707,  1878,  2066,  2272,  2499,  2749,  3024,  3327,  3660,
       4026,  4428,  4871,  5358,  5894,  6484,  7132,  7845,  8630,  9493, 10442,
      11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
    };
    static const int adjustment[]={-1,-1,-1,-1,2,4,6,8};
    int index=block[2];
    if (index>88 || block[3]) return 0;
    int predictor=le16(block);
    if (predictor>=32768) predictor-=65536;
    pcm[0]=(int16_t)predictor;
    for (unsigned n=0;n<COMMENTARY_IMA_SAMPLES-1;++n) {
        unsigned code=(block[4+n/2]>>(4*(n%2)))&15, magnitude=code&7;
        const int step=step_table[index];
        int delta=step>>3;
        if (magnitude&1) delta+=step>>2;
        if (magnitude&2) delta+=step>>1;
        if (magnitude&4) delta+=step;
        predictor+=code&8 ? -delta : delta;
        if (predictor>32767) predictor=32767;
        if (predictor<-32768) predictor=-32768;
        index+=adjustment[magnitude];
        if (index>88) index=88;
        if (index<0) index=0;
        pcm[n+1]=(int16_t)predictor;
    }
    return 1;
}
static uint32_t record_crc(const unsigned char record[COMMENTARY_RECORD_BYTES]) {
    uint32_t crc=UINT32_MAX;
    for (unsigned i=0;i<COMMENTARY_RECORD_BYTES;++i) {
        if (i==12) i=16;
        crc^=record[i];
        for (unsigned bit=0;bit<8;++bit)
            crc=(crc>>1)^((crc&1) ? UINT32_C(0xedb88320) : 0);
    }
    return ~crc;
}
/* 43:128 windowed-sinc interpolation of one record's 344 stream samples.
 *
 * scipy's resample_poly samples the filter's output at input time m*43/128. It pre-pads
 * the filter with (down - half_len % down) = 10 zeros and crops (half_len + 10)/down = 30
 * output samples, so the padded filter's centre is at 1290 and the padded tap for stream
 * sample r is 1290 + 43*n - 128*r at output sample n. This engine emits the output
 * delayed by COMMENTARY_SINC_DELAY, i.e. output n holds resample_poly's sample n - DELAY,
 * so (with r relative to the record, 0..344 including its own lookahead, and r<0 reading
 * the previous record's history) the padded tap is 129 + 43*n - 128*r.
 * The delay is the smallest for which no tap falls on an input sample past the record's
 * lookahead: at n = 1023, r = 345 is padded tap 1290 + 43*(1023 - DELAY) - 128*345. With
 * DELAY = 26 that is tap 1 (inside the filter) and with 27 it is -42. (Tap 1 of the padded
 * filter is one of the 10 zero pre-pad coefficients, so DELAY = 26 would give the same
 * numbers but would still touch an input sample the record does not carry.) The history
 * H = 19 is the smallest covering the left side: at n = 0, r = -19 is padded tap 2561 and
 * r = -20 is 2689, past the 2571-tap padded filter. Both bounds are asserted in
 * tests/test_commentary_sinc.c. */
static void interpolate_sinc(const int16_t source[COMMENTARY_IMA_SAMPLES],
                             const int16_t history[COMMENTARY_SINC_HISTORY],
                             int16_t out[COMMENTARY_BLOCK_SAMPLES])
{
    const int base=COMMENTARY_SINC_CENTER-COMMENTARY_SINC_DOWN*COMMENTARY_SINC_DELAY;
    for (unsigned n=0; n<COMMENTARY_BLOCK_SAMPLES; ++n) {
        const int first=base+COMMENTARY_SINC_DOWN*(int)n;
        double sum=0.0;
        for (int r=-COMMENTARY_SINC_HISTORY; r<COMMENTARY_IMA_SAMPLES; ++r) {
            const int index=first-COMMENTARY_SINC_UP*r-COMMENTARY_SINC_PRE_PAD;
            if ((unsigned)index<(unsigned)COMMENTARY_SINC_TAPS) {
                const double value=r<0 ? history[r+COMMENTARY_SINC_HISTORY] : source[r];
                /* Two statements keep the multiply and add separate (no fused op). */
                const double term=commentary_sinc_taps[index]*value;
                sum=sum+term;
            }
        }
        /* Nearest integer, ties away from zero, then the s16 limit. */
        int rounded=(int)(sum<0 ? sum-0.5 : sum+0.5);
        if (rounded>32767) rounded=32767;
        if (rounded<-32768) rounded=-32768;
        out[n]=(int16_t)rounded;
    }
}
int commentary_decode_record(const unsigned char record[COMMENTARY_RECORD_BYTES],
                             int16_t pcm[COMMENTARY_BLOCK_SAMPLES], int interp, uint32_t blocks,
                             CommentaryStream *stream, uint32_t *clip, uint32_t *index,
                             const char **reason) {
    *clip=le32(record+4);
    *index=le32(record+8);
    if (memcmp(record,"SCW1",4) || le32(record+12)!=record_crc(record)) {
        *reason="envelope, CRC or IMA header";
        return 0;
    }
    int16_t source[COMMENTARY_IMA_SAMPLES];
    if (!commentary_decode_ima(record+16,source)) {
        *reason="envelope, CRC or IMA header";
        return 0;
    }
    if (*index>=blocks) {
        *reason="undeclared clip or unexpected block";
        return 0;
    }
    if (stream->started && (*clip!=stream->clip || *index!=stream->next)) {
        *reason="undeclared clip or unexpected block";
        return 0;
    }
    if (interp==COMMENTARY_INTERP_SINC) {
        interpolate_sinc(source,stream->history,pcm);
    } else {
        for (unsigned n=0;n<COMMENTARY_BLOCK_SAMPLES;++n) {
            unsigned phase=n*(COMMENTARY_IMA_SAMPLES-1);
            unsigned at=phase/COMMENTARY_BLOCK_SAMPLES;
            int fraction=(int)(phase%COMMENTARY_BLOCK_SAMPLES);
            int sample=source[at]*(COMMENTARY_BLOCK_SAMPLES-fraction)+source[at+1]*fraction;
            /* Nearest integer, ties away from zero. */
            int half=COMMENTARY_BLOCK_SAMPLES/2;
            pcm[n]=(int16_t)((sample+(sample<0 ? -half : half))/COMMENTARY_BLOCK_SAMPLES);
        }
    }
    memcpy(stream->history,source+COMMENTARY_IMA_SAMPLES-1-COMMENTARY_SINC_HISTORY,
           sizeof(stream->history));
    stream->started=1;
    stream->clip=*clip;
    stream->next=*index+1;
    *reason=NULL;
    return 1;
}
