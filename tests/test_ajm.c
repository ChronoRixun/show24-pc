#define _GNU_SOURCE
#include "runtime.h"
#include "runtime_commentary.h"
#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* The GPU settings menu delegates restarts to probe.c. */
void runtime_restart(void) { abort(); }

typedef struct { void *address; uint64_t size; } Buffer;
typedef struct {
    uint32_t result;
    int32_t internal;
    int32_t consumed, written;
    uint64_t samples;
    uint32_t channels, channel_mask, rate, encoding, bitrate, reserved;
    uint32_t remain;
    uint16_t skip, skipped;
    uint32_t frames, padding;
    uint32_t codec[4];
} Sideband;
static const uint64_t stream=UINT64_C(1)<<47, format=UINT64_C(1)<<46, gapless=UINT64_C(1)<<45;
enum { INIT=1<<14, RESET=1<<13, MULTIPLE=1<<12, CODEC_INFO=1<<11 };
enum { NOT_INITIALIZED=1, PARTIAL=8, SHORT_OUTPUT=16, CODEC_ERROR=0x40000000u };
static const unsigned char stock_config[]={0xfe,0x70,5,0xf0,0,0,0,0};
static const unsigned char substitute[]={0xfe,0x71,5,0xf0,0,0,0,0};
static uint32_t context;
#define IMPORT(name, nid, result, ...) \
    typedef result (ABI *name ## Fn)(__VA_ARGS__); \
    static name ## Fn name; \
    static void load_ ## name(void) { name=(name ## Fn)runtime_resolve(nid,0); assert(name); }
IMPORT(initialize,"dl+4eHSzUu4#N#O",int32_t,int64_t,uint32_t *)
IMPORT(finalize,"MHur6qCsUus#N#O",int32_t,uint32_t)
IMPORT(reg,"Q3dyFuwGn64#N#O",int32_t,uint32_t,uint32_t,int64_t)
IMPORT(create,"AxoDrINp4J8#N#O",int32_t,uint32_t,uint32_t,uint64_t,uint32_t *)
IMPORT(destroy,"RbLbuKv8zho#N#O",int32_t,uint32_t,uint32_t)
IMPORT(control,"dmDybN--Fn8#N#O",void *,void *,uint32_t,uint64_t,const void *,uint64_t,void *,uint64_t,void *)
IMPORT(job_run,"ElslOCpOIns#N#O",void *,void *,uint32_t,uint64_t,const void *,uint64_t,
       void *,uint64_t,void *,uint64_t,void *)
IMPORT(split,"7jdAXK+2fMo#N#O",void *,void *,uint32_t,uint64_t,const Buffer *,uint64_t,
       const Buffer *,uint64_t,void *,uint64_t,void *)
IMPORT(start,"fFFkk0xfGWs#N#O",int32_t,uint32_t,unsigned char *,uint32_t,int,void *,uint32_t *)
IMPORT(wait,"-qLsfDAywIY#N#O",int32_t,uint32_t,uint32_t,uint32_t,void *)
IMPORT(parse_at9,"1t3ixYNXyuc#N#O",int32_t,const unsigned char *,uint32_t *)

static void submit(unsigned char *batch, const unsigned char *end) {
    uint32_t id;
    assert(!start(context,batch,(uint32_t)(end-batch),0,NULL,&id));
    assert(!wait(context,id,0,NULL));
}
static uint32_t instance(unsigned encoding, uint64_t flags) {
    uint32_t id;
    assert(!create(context,1,1|((uint64_t)encoding<<7)|flags,&id));
    return id;
}
static void cmd(uint32_t id, uint64_t flags, const void *in, size_t size) {
    unsigned char batch[128];
    int32_t result[2]={-1,-1};
    submit(batch,control(batch,id,flags,in,size,result,sizeof(result),NULL));
    assert(!result[0] && !result[1]);
}
static Sideband run_split(uint32_t id, const Buffer *in, size_t nin, const Buffer *out, size_t nout) {
    unsigned char batch[768];
    Sideband side;
    memset(&side,0,sizeof(side));
    submit(batch,split(batch,id,stream|format|gapless|CODEC_INFO|MULTIPLE,
                       in,nin,out,nout,&side,sizeof(side),NULL));
    return side;
}
static Sideband run_flags(uint32_t id, const void *in, size_t size, void *pcm, size_t room, unsigned flags) {
    unsigned char batch[128];
    Sideband side;
    memset(&side,0,sizeof(side));
    submit(batch,job_run(batch,id,stream|format|gapless|CODEC_INFO|flags,
                          in,size,pcm,room,&side,sizeof(side),NULL));
    if (!(flags&MULTIPLE)) {
        memmove(side.codec,(const unsigned char *)&side+offsetof(Sideband,frames),sizeof(side.codec));
        side.frames=side.padding=0;
    }
    return side;
}
static Sideband run(uint32_t id, const void *in, size_t size, void *pcm, size_t room) {
    return run_flags(id,in,size,pcm,room,MULTIPLE);
}
static Sideband run_one(uint32_t id, const void *in, size_t size, void *pcm, size_t room) {
    return run_flags(id,in,size,pcm,room,0);
}

/* Four mono frames with one nonzero spectral coefficient per frame. The
 * 33-byte frames are followed by stock superframe padding. */
static void stock_packet(unsigned char bytes[192]) {
    const unsigned char frame[]={0,0,2,0xd6,4,0x90,0,0,0x0c};
    memset(bytes,0,192);
    for (size_t i=0;i<4;++i) {
        memcpy(bytes+i*33,frame,sizeof(frame));
        if (i) bytes[i*33]=0x80;
    }
}
static void stock_test(const char *save) {
    unsigned char bytes[192];
    int16_t pcm[1024];
    const uint32_t id=instance(0,0);
    cmd(id,INIT,stock_config,sizeof(stock_config));
    stock_packet(bytes);
    Sideband s=run(id,bytes,sizeof(bytes),pcm,sizeof(pcm));
    assert(!s.result && s.frames==4 && s.consumed==192 && s.written==2048 && s.samples==1024);
    assert(s.channels==1 && s.rate==48000 && s.bitrate==72000);
    size_t nonzero=0;
    for (size_t i=0;i<1024;++i) nonzero+=pcm[i]!=0;
    assert(nonzero>512);
    if (save) {
        FILE *file=fopen(save,"wb");
        assert(file && fwrite(pcm,1,sizeof(pcm),file)==sizeof(pcm) && !fclose(file));
    }
    memcpy(bytes,"SCW1",4);
    cmd(id,RESET,NULL,0);
    s=run(id,bytes,sizeof(bytes),pcm,sizeof(pcm));
    assert((s.result&CODEC_ERROR) && !s.consumed && !s.written);
    assert(!destroy(context,id));
    printf("PASS: stock ATRAC9 fixture (%zu nonzero samples) and SCW1 magic isolation\n",nonzero);
}
/* A synthetic SCW1 record: clip and block in the header, an IMA block that steps away from
 * silence, and the record CRC. The pack descriptor is the only place that selects sinc
 * (runtime_commentary.c:323), so the loop test passes the mode to commentary_decode_record
 * directly, as the AJM calls it per record. */
static uint32_t scw_crc(const unsigned char record[COMMENTARY_RECORD_BYTES]) {
    uint32_t crc=UINT32_MAX;
    for (unsigned i=0;i<COMMENTARY_RECORD_BYTES;++i) {
        if (i==12) i=16;
        crc^=record[i];
        for (unsigned bit=0;bit<8;++bit)
            crc=(crc>>1)^((crc&1) ? UINT32_C(0xedb88320) : 0);
    }
    return ~crc;
}
static void scw_record(unsigned char record[COMMENTARY_RECORD_BYTES], uint32_t clip,
                       uint32_t index) {
    memset(record,0,sizeof(unsigned char)*COMMENTARY_RECORD_BYTES);
    memcpy(record,"SCW1",4);
    for (unsigned i=0;i<4;++i) {
        record[4+i]=(unsigned char)(clip>>(8*i));
        record[8+i]=(unsigned char)(index>>(8*i));
    }
    /* Predictor 1000 above zero, step index 20, and nibbles that move both ways. */
    record[16]=0xe8; record[17]=0x03; record[18]=20;
    for (unsigned i=4;i<COMMENTARY_IMA_BYTES;++i)
        record[16+i]=(unsigned char)(0x13+7*i+3*index);
    const uint32_t crc=scw_crc(record);
    for (unsigned i=0;i<4;++i) record[12+i]=(unsigned char)(crc>>(8*i));
}
/* What runtime_ajm.c:612-618 does when a gapless commentary instance reaches the stream's
 * end and loops: the same clip restarts at block 0, keeping its identity and dropping the
 * sinc history so the restart filters from silence as the first block did. */
static void loop_restart(CommentaryStream *stream) {
    stream->next=0;
    memset(stream->history,0,sizeof(stream->history));
}
static void loop_test(void) {
    enum { BLOCKS=3, CLIP_A=70, CLIP_B=71 };
    unsigned char clip[BLOCKS][COMMENTARY_RECORD_BYTES], other[COMMENTARY_RECORD_BYTES];
    int16_t fresh[COMMENTARY_BLOCK_SAMPLES], pcm[COMMENTARY_BLOCK_SAMPLES];
    uint32_t clip_id=0, index=0;
    const char *reason=NULL;
    for (unsigned k=0;k<BLOCKS;++k) scw_record(clip[k],CLIP_A,k);
    scw_record(other,CLIP_B,0);
    /* The reference: block 0 of this clip on a stream that has decoded nothing, so its
     * history is the zero history a restart must give back. */
    CommentaryStream reference={0};
    assert(commentary_decode_record(clip[0],fresh,COMMENTARY_INTERP_SINC,BLOCKS,&reference,
                                   &clip_id,&index,&reason));
    assert(clip_id==CLIP_A && index==0 && !reason);
    CommentaryStream stream={0};
    for (unsigned k=0;k<BLOCKS;++k) {
        assert(commentary_decode_record(clip[k],pcm,COMMENTARY_INTERP_SINC,BLOCKS,&stream,
                                       &clip_id,&index,&reason));
        assert(clip_id==CLIP_A && index==k && !reason);
    }
    assert(stream.started && stream.clip==CLIP_A && stream.next==BLOCKS);
    loop_restart(&stream);
    /* The first record after the loop is a different clip: a loop restarts this clip, so it
     * is not block 0 and must be refused. A memset of the whole stream here (the previous
     * runtime behaviour) would forget the clip and accept it. */
    assert(!commentary_decode_record(other,pcm,COMMENTARY_INTERP_SINC,BLOCKS,&stream,
                                     &clip_id,&index,&reason));
    assert(reason && !strcmp(reason,"undeclared clip or unexpected block"));
    assert(clip_id==CLIP_B && stream.clip==CLIP_A && stream.next==0);
    /* This clip from block 0 is the loop restart: accepted, and its first block decodes
     * exactly as it did on the fresh stream. */
    assert(commentary_decode_record(clip[0],pcm,COMMENTARY_INTERP_SINC,BLOCKS,&stream,
                                   &clip_id,&index,&reason));
    assert(clip_id==CLIP_A && index==0 && !reason && stream.clip==CLIP_A && stream.next==1);
    assert(!memcmp(pcm,fresh,sizeof(pcm)));
    /* And the clip check still holds once the restart's block has been decoded. */
    assert(!commentary_decode_record(other,pcm,COMMENTARY_INTERP_SINC,BLOCKS,&stream,
                                     &clip_id,&index,&reason));
    assert(reason && !strcmp(reason,"undeclared clip or unexpected block"));
    puts("PASS: gapless sinc loop restarts block 0 from silence and keeps the clip check");
}
static void gate_test(int active) {
    uint32_t original[5], alternate[5];
    const uint32_t expected[]={48000,1,4,256,48};
    assert(!parse_at9(stock_config,original) && !memcmp(original,expected,sizeof(original)));
    int32_t result=parse_at9(substitute,alternate);
    if (active ? result || memcmp(original,alternate,sizeof(original)) : !result) {
        fprintf(stderr,"Unexpected config selector result for %s overlay: %#x\n",
                active ? "active" : "disabled",(unsigned)result);
        exit(1);
    }
    const unsigned char near_match[]={0xfe,0x71,0x05,0xf1};
    assert(parse_at9(near_match,alternate)!=0);
    const uint32_t id=instance(0,0);
    unsigned char bytes[192];
    stock_packet(bytes);
    cmd(id,INIT,substitute,sizeof(substitute));
    int16_t pcm[1024];
    Sideband s=run(id,bytes,sizeof(bytes),pcm,sizeof(pcm));
    assert(active ? (s.result&CODEC_ERROR)!=0 : s.result==NOT_INITIALIZED);
    assert(!s.consumed && !s.written && !destroy(context,id));
    puts("PASS: config parser and AJM overlay gate");
}

static void fixture(const char *path, void *data, size_t size) {
    FILE *file=fopen(path,"rb");
    assert(file && fread(data,1,size,file)==size && fgetc(file)==EOF && !fclose(file));
}
static void guest_bytes(const char *path, uint64_t offset, void *data, size_t size) {
    int fd=(int)runtime_file_open(path,0,0);
    assert(fd>=3 && runtime_file_pread(fd,data,size,(int64_t)offset)==(int64_t)size);
    assert(!runtime_file_close(fd));
}
static void trace_reads_test(int rebuilt) {
    unsigned char bytes[8];
    const char *main="/app0/PS4/Audio/PXP.SKX";
    const int fd=(int)runtime_file_open(main,0,0);
    assert(fd>=3);
    const int64_t boundary=rebuilt ? 3072 : 2048;
    assert(runtime_file_pread(fd,bytes,8,boundary-4)==8);
    assert(runtime_file_pread(fd,bytes,8,boundary)==8);
    assert(runtime_file_lseek(fd,boundary+1024,0)==boundary+1024);
    assert(runtime_file_read(fd,bytes,4)==4 && !runtime_file_close(fd));
    guest_bytes("/hostapp/PS4/AUDIO/PXP1.SKX",rebuilt ? 2048 : 1024,bytes,4);
    guest_bytes("PS4/AUDIO/pxp2.skx",0,bytes,4);
}
static void trace_budget_test(void) {
    const size_t length=1300*1024;
    unsigned char *bytes=malloc(length);
    assert(bytes);
    guest_bytes("/app0/PS4/AUDIO/PXP.SKX",1024,bytes,length);
    free(bytes);
    const unsigned char other[]={0xfe,0x70,0x05,0xe0,0,0,0,0}, reserved[]={0xfe,0x71,0x05,0xf1};
    uint32_t info[5];
    for (unsigned n=0;n<300;++n) {
        assert(!parse_at9(stock_config,info));
        assert(!parse_at9(other,info));
        assert(parse_at9(reserved,info)!=0);
    }
    assert(!parse_at9(substitute,info));
    const uint32_t id=instance(0,0);
    for (unsigned n=0;n<480;++n) cmd(id,INIT,other,sizeof(other));
    for (unsigned n=0;n<130;++n) cmd(id,INIT,stock_config,sizeof(stock_config));
    cmd(id,INIT,substitute,sizeof(substitute));
    assert(!destroy(context,id));
}
static void overlay_files_test(int active, int rebuilt) {
    static const char *const paths[]={
        "/app0/PS4/AUDIO/PXP.SKX","/hostapp/PS4/AUDIO/PXP1.SKX",
        "PS4/AUDIO/PXP2.SKX","/app0/PS4/AUDIO/PXP.TBL"
    };
    /* Each member carries a generation byte in an unused fixture field. */
    const uint64_t offsets[]={32,31,31,64};
    for (unsigned i=0;i<4;++i) {
        unsigned char generation;
        guest_bytes(paths[i],offsets[i],&generation,1);
        assert(generation==(active && (!i || rebuilt) ? 2 : 1));
    }
    puts("PASS: coherent PXP guest file view");
}
static void pin_test(void) {
    const char *guest="/app0/PS4/AUDIO/PXP.SKX";
    int first=(int)runtime_file_open(guest,0,0), second=(int)runtime_file_open(guest,0,0);
    unsigned char bytes[4];
    assert(first>=3 && second>=3);
    assert(runtime_file_read(first,bytes,sizeof(bytes))==(int64_t)sizeof(bytes) && !memcmp(bytes,"SKEX",4));
    assert(runtime_file_read(second,bytes,sizeof(bytes))==(int64_t)sizeof(bytes) && !memcmp(bytes,"SKEX",4));
    FILE *edit=fopen("mods/Pilot/PXP.SKX","ab");
#ifdef _WIN32
    assert(!edit);
#else
    assert(edit && fputc(0,edit)==0 && !fclose(edit));
    assert(runtime_file_read(first,bytes,sizeof(bytes))<0 && runtime_file_open(guest,0,0)<0);
#endif
    assert(!runtime_file_close(first) && !runtime_file_close(second));
    puts("PASS: pinned generation and independent guest offsets");
}
static void check_success(Sideband s, int input, int samples, int bytes, unsigned frames,
                          unsigned encoding, unsigned remaining, uint64_t total) {
    const uint32_t codec[]={192,4,remaining,256};
    assert(!s.result && !s.internal && s.consumed==input && s.written==samples*bytes &&
           s.samples==total && s.frames==frames && !s.padding);
    assert(s.channels==1 && s.channel_mask==4 && s.rate==48000 && s.encoding==encoding &&
           s.bitrate==72000 && !s.reserved && !memcmp(s.codec,codec,sizeof(codec)));
}
static void compare_test(int rebuilt) {
    unsigned char records[384];
    int16_t raw[690], decoded[345], expected[2048], pcm[2048];
    fixture("source.pcm",raw,sizeof(raw));
    fixture("reference.pcm",expected,sizeof(expected));
    if (rebuilt) {
        guest_bytes("/hostapp/PS4/AUDIO/PXP1.SKX",116,records,sizeof(records));
    } else guest_bytes("/app0/PS4/AUDIO/PXP.SKX",1024+116,records,sizeof(records));
    for (unsigned i=0;i<2;++i) {
        assert(commentary_decode_ima(records+i*192+16,decoded));
        assert(!memcmp(decoded,raw+i*345,sizeof(decoded)));
    }
    const uint32_t id=instance(0,0);
    cmd(id,INIT,substitute,sizeof(substitute));
    Buffer in[]={{records,13},{records+13,185},{records+198,186}};
    Buffer out[]={{pcm,509},{(unsigned char *)pcm+509,sizeof(pcm)-509}};
    Sideband s=run_split(id,in,3,out,2);
    check_success(s,384,2048,2,8,0,192,2048);
    assert(!memcmp(pcm,expected,sizeof(pcm)));
    assert(!destroy(context,id));
    puts("PASS: split buffers and independent IMA/48 kHz PCM comparison (690 + 2048 samples)");
}
static void rejected(Sideband s, unsigned flag) {
    assert((s.result&flag) && !s.consumed && !s.written && !s.frames);
    assert((flag==CODEC_ERROR) == (s.internal<0));
}
static void mixed_stock_test(void) {
    unsigned char bytes[192], stock[192], config[8]={0};
    int16_t pcm[1024], mixed[1024];
    guest_bytes("/app0/PS4/AUDIO/PXP.SKX",3072+92,config,4);
    assert(!memcmp(config,stock_config,4));
    guest_bytes("/app0/PS4/AUDIO/PXP.SKX",3072+116,bytes,sizeof(bytes));
    stock_packet(stock);
    assert(!memcmp(bytes,stock,sizeof(stock)));
    uint32_t id=instance(0,0);
    cmd(id,INIT,config,sizeof(config));
    Sideband s=run(id,bytes,sizeof(bytes),mixed,sizeof(mixed));
    assert(!s.result && s.frames==4 && s.consumed==192 && s.written==2048);
    cmd(id,RESET,NULL,0);
    s=run(id,stock,sizeof(stock),pcm,sizeof(pcm));
    assert(!s.result && !memcmp(mixed,pcm,sizeof(pcm)));
    guest_bytes("/app0/PS4/AUDIO/PXP.SKX",1024+116,bytes,sizeof(bytes));
    cmd(id,RESET,NULL,0);
    s=run(id,bytes,sizeof(bytes),pcm,sizeof(pcm));
    assert((s.result&CODEC_ERROR) && !s.consumed && !s.written);
    assert(!destroy(context,id));
    puts("PASS: stock slot in the active mixed shard");
}
static void stream_tests(void) {
    unsigned char input[576], bad[192];
    int16_t expected[2048], pcm[2048];
    fixture("reference.pcm",expected,sizeof(expected));
    guest_bytes("PS4/AUDIO/PXP.SKX",1024+116,input,384);
    guest_bytes("PS4/AUDIO/PXP.SKX",2048+116,input+384,192);
    uint32_t id=instance(0,0);
    cmd(id,INIT,substitute,sizeof(substitute));
    rejected(run(id,input,191,pcm,sizeof(pcm)),PARTIAL);
    rejected(run(id,input,192,pcm,511),SHORT_OUTPUT);
    Sideband s=run_one(id,input,192,pcm,512);
    check_success(s,48,256,2,0,0,144,256);
    assert(!memcmp(pcm,expected,512));
    rejected(run(id,input+48,143,pcm+256,sizeof(pcm)-512),PARTIAL);
    s=run(id,input+48,336,pcm+256,1536);
    check_success(s,144,768,2,3,0,192,1024);
    assert(!memcmp(pcm,expected,2048));
    puts("PASS: single-frame cache, partial input and short-output retry");

    rejected(run(id,input,192,pcm,sizeof(pcm)),CODEC_ERROR);
    rejected(run(id,input+384,192,pcm,sizeof(pcm)),CODEC_ERROR);
    fixture("bad-index.scw",bad,sizeof(bad));
    rejected(run(id,bad,192,pcm,sizeof(pcm)),CODEC_ERROR);
    fixture("unknown.scw",bad,sizeof(bad));
    rejected(run(id,bad,192,pcm,sizeof(pcm)),CODEC_ERROR);
    fixture("bad-header.scw",bad,sizeof(bad));
    rejected(run(id,bad,192,pcm,sizeof(pcm)),CODEC_ERROR);
    memcpy(bad,input+192,sizeof(bad));
    bad[191]^=1;
    rejected(run(id,bad,192,pcm,sizeof(pcm)),CODEC_ERROR);
    s=run(id,input+192,384,pcm,sizeof(pcm));
    check_success(s,192,1024,2,4,0,192,2048);
    assert(!memcmp(pcm,expected+1024,2048));
    puts("PASS: bad CRC, bad IMA header, clip identity, ordinal and end-of-clip boundary");

    cmd(id,RESET,NULL,0);
    s=run_one(id,input,192,pcm,512);
    check_success(s,48,256,2,0,0,144,256);
    cmd(id,RESET,NULL,0);
    s=run(id,input+192,192,pcm,sizeof(pcm));
    check_success(s,192,1024,2,4,0,192,1024);
    assert(!memcmp(pcm,expected+1024,2048));
    cmd(id,INIT,substitute,sizeof(substitute));
    s=run(id,input,384,pcm,sizeof(pcm));
    check_success(s,384,2048,2,8,0,192,2048);
    assert(!memcmp(pcm,expected,sizeof(pcm)) && !destroy(context,id));
    uint32_t reused=instance(0,0);
    assert(reused==id);
    rejected(run(reused,input,192,pcm,sizeof(pcm)),NOT_INITIALIZED);
    cmd(reused,INIT,substitute,sizeof(substitute));
    s=run_one(reused,input+384,192,pcm,512);
    check_success(s,48,256,2,0,0,144,256);
    cmd(reused,INIT,stock_config,sizeof(stock_config));
    stock_packet(bad);
    s=run(reused,bad,192,pcm,2048);
    assert(!s.result && s.frames==4 && s.consumed==192 && s.written==2048 && !destroy(context,reused));
    puts("PASS: reset, seek, replay, reinit, destroy and instance reuse");

    for (unsigned encoding=1;encoding<=2;++encoding) {
        uint32_t wide[1024];
        id=instance(encoding,0);
        cmd(id,INIT,substitute,sizeof(substitute));
        s=run(id,input,192,wide,sizeof(wide));
        check_success(s,192,1024,4,4,encoding,192,1024);
        for (size_t n=0;n<1024;++n) {
            if (encoding==1) assert(wide[n]==(uint32_t)((int32_t)expected[n]*65536));
            else {
                float sample;
                memcpy(&sample,&wide[n],sizeof(sample));
                assert(sample==(float)expected[n]/32768.0f);
            }
        }
        assert(!destroy(context,id));
    }
    puts("PASS: S32 and float conversion");

    for (unsigned loop=0;loop<=1;++loop) {
        struct { uint32_t total; uint16_t lead, skipped; } trim={loop ? 70 : 1500,256,0};
        id=instance(0,(uint64_t)loop<<10);
        cmd(id,INIT,substitute,sizeof(substitute));
        cmd(id,gapless,&trim,sizeof(trim));
        s=run(id,input,576,pcm,trim.total*2);
        check_success(s,loop ? 192 : 384,(int)trim.total,2,loop ? 2 : 7,0,192,trim.total);
        assert(!s.remain && !s.skip && s.skipped==(loop ? 1024 : 2048)-trim.total &&
               !memcmp(pcm,expected+256,trim.total*2));
        if (loop) {
            s=run_one(id,input,192,pcm,0);
            check_success(s,48,0,2,0,0,144,0);
        } else {
            s=run(id,input+384,192,pcm,sizeof(pcm));
            check_success(s,0,0,2,0,0,192,trim.total);
            s=run(id,NULL,0,pcm,sizeof(pcm));
            check_success(s,0,0,2,0,0,192,trim.total);
        }
        assert(!destroy(context,id));
    }
    puts("PASS: gapless lead/tail, EOS drain and loop transition");

    id=instance(0,UINT64_C(1)<<32);
    cmd(id,INIT,substitute,sizeof(substitute));
    rejected(run(id,input,192,pcm,sizeof(pcm)),NOT_INITIALIZED);
    assert(!destroy(context,id));
    id=instance(0,0);
    cmd(id,INIT,substitute,sizeof(substitute));
    s=run_one(id,input,192,pcm,512);
    check_success(s,48,256,2,0,0,144,256);
    /* Leave a live cache for context finalization. */
}
int main(int argc, char **argv) {
#ifdef _WIN32
    _set_error_mode(_OUT_TO_STDERR);
#endif
    setvbuf(stdout,NULL,_IONBF,0);
    runtime_start(1);
    load_initialize(); load_finalize(); load_reg(); load_create(); load_destroy();
    load_control(); load_job_run(); load_split(); load_start(); load_wait(); load_parse_at9();
    assert(!initialize(0,&context) && context==1);
    assert(!reg(context,0,0) && !reg(context,1,0) && !reg(context,2,0));
    uint32_t id=0xdeadbeef;
    assert((uint32_t)create(context,2,1,&id)==0x80930005 && id==0xdeadbeef);
    assert(!create(context,0,1,&id) && id==1);
    assert(!destroy(context,id));
    puts("PASS: codec registration and unsupported AAC");
    const int gate=argc>=3 && !strcmp(argv[1],"--gate");
    const int compare=argc>=3 && !strcmp(argv[1],"--compare");
    const int pin=argc==3 && !strcmp(argv[1],"--pin");
    const int trace=argc==3 && !strcmp(argv[1],"--trace");
    if (gate || compare || pin || trace) {
        runtime_file_configure("game","user");
        runtime_file_activate_commentary("CUSA43942",argc>3 ? argv[3] : "01.00");
        const int budget=trace && !strcmp(argv[2],"budget");
        const int active=compare || pin || budget || !strcmp(argv[2],"active") || !strcmp(argv[2],"rebuilt");
        const int rebuilt=!strcmp(argv[2],"rebuilt");
        gate_test(active);
        if (budget) trace_budget_test();
        else if (trace) trace_reads_test(rebuilt);
        else overlay_files_test(active || !strcmp(argv[2],"ordinary"),rebuilt);
        if (pin) pin_test();
        if (compare) compare_test(rebuilt);
        if (compare && !rebuilt && !strcmp(argv[2],"stream")) {
            mixed_stock_test();
            stream_tests();
        }
    } else {
        gate_test(0);
    }
    stock_test(argc==3 && !strcmp(argv[1],"--stock-pcm") ? argv[2] : NULL);
    loop_test();
    assert(!finalize(context));
    if (trace) runtime_report();
    return 0;
}
