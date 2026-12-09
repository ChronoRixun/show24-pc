/* MLB The Show 24: the UI's RTTS_PLAYER query (dispatcher 0x4c9b60, 1.00 offsets) asks the
 * selected-player lookup 0xe08580 about the gameplay object in global 0x3290140. That object's
 * destructor (0xe051c0) clears the global, and Road to the Show's "Return to Clubhouse" after the
 * Draft Combine evaluates the query in that gap: the lookup reads [rdi+0x90] with rdi 0 (a read
 * of address 0x90, return address 0x4ca7c7). The lookup already returns 0 for an unavailable
 * player and the caller then takes its own fallback (0x4cc439, the local roster), so a null
 * object only needs the same answer.
 *
 * The guard: 8 bytes of the 11 NOPs between the previous function's RET and the lookup become
 *     test rdi,rdi / jne <lookup> / xor eax,eax / ret
 * and only that one call is pointed at them (its rel32 displacement). The lookup, its other
 * callers and the caller's test rax,rax / je stay as they were. 1.21 has the same code at other
 * offsets (lookup 0xe1a880, call 0x4d3f76, global 0x32916a0). Applied only to an image made
 * from a known eboot.bin (size and SHA-256) whose bytes at both places are the originals. */
#include "runtime_rtts_guard.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    const char *version, *sha256;
    uint64_t helper, call;           /* the lookup; its call in the RTTS_PLAYER query */
    unsigned char call_bytes[5];     /* original call rel32 */
} RttsGuardBuild;

static const RttsGuardBuild builds[]={
    {"01.00","7f3bc0f8368e86a6bc2625639df60119f7e5442bd3859630693a362f3ea067d4",
     0xe08580,0x4ca7c2,{0xe8,0xb9,0xdd,0x93,0x00}},
    {"01.21","c5a832f65a4c4a2bc227a619538b00d7fd75ec13271e7b79b3e7274fb24f1000",
     0xe1a880,0x4d3f76,{0xe8,0x05,0x69,0x94,0x00}},
};
enum { PADDING=11, SHIM=8 };
/* The lookup's first instructions (push rbp ... mov rbx,rdi), the same in both builds. */
static const unsigned char helper_prologue[13]={0x55,0x48,0x89,0xe5,0x41,0x57,0x41,0x56,0x53,0x50,0x48,0x89,0xfb};
/* After the call: test rax,rax / je (the existing fallback). */
static const unsigned char after_call[5]={0x48,0x85,0xc0,0x0f,0x84};

/* SHA-256 (FIPS 180-4). */
typedef struct { uint32_t h[8]; uint64_t length; unsigned char block[64]; size_t used; } Sha256;
static const uint32_t sha_k[64]={
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2};
#define ROR(x,n) (((x)>>(n))|((x)<<(32-(n))))
static void sha256_block(Sha256 *s, const unsigned char *p) {
    uint32_t w[64], a=s->h[0], b=s->h[1], c=s->h[2], d=s->h[3], e=s->h[4], f=s->h[5], g=s->h[6], h=s->h[7];
    for (int i=0;i<16;++i) w[i]=(uint32_t)p[4*i]<<24|(uint32_t)p[4*i+1]<<16|(uint32_t)p[4*i+2]<<8|p[4*i+3];
    for (int i=16;i<64;++i) {
        uint32_t s0=ROR(w[i-15],7)^ROR(w[i-15],18)^(w[i-15]>>3), s1=ROR(w[i-2],17)^ROR(w[i-2],19)^(w[i-2]>>10);
        w[i]=w[i-16]+s0+w[i-7]+s1;
    }
    for (int i=0;i<64;++i) {
        uint32_t t1=h+(ROR(e,6)^ROR(e,11)^ROR(e,25))+((e&f)^(~e&g))+sha_k[i]+w[i];
        uint32_t t2=(ROR(a,2)^ROR(a,13)^ROR(a,22))+((a&b)^(a&c)^(b&c));
        h=g; g=f; f=e; e=d+t1; d=c; c=b; b=a; a=t1+t2;
    }
    s->h[0]+=a; s->h[1]+=b; s->h[2]+=c; s->h[3]+=d; s->h[4]+=e; s->h[5]+=f; s->h[6]+=g; s->h[7]+=h;
}
static void sha256_init(Sha256 *s) {
    static const uint32_t start[8]={0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19};
    memcpy(s->h,start,sizeof(start)); s->length=0; s->used=0;
}
static void sha256_update(Sha256 *s, const unsigned char *p, size_t n) {
    s->length+=n;
    if (s->used) {
        size_t take=64-s->used<n ? 64-s->used : n;
        memcpy(s->block+s->used,p,take); s->used+=take; p+=take; n-=take;
        if (s->used<64) return;
        sha256_block(s,s->block); s->used=0;
    }
    for (;n>=64;p+=64,n-=64) sha256_block(s,p);
    memcpy(s->block,p,n); s->used=n;
}
static void sha256_hex(Sha256 *s, char hex[65]) {
    const uint64_t bits=s->length*8;
    unsigned char pad[72]={0x80};
    const size_t zeros=(s->used<56 ? 56 : 120)-s->used;
    for (int i=0;i<8;++i) pad[zeros+i]=(unsigned char)(bits>>(56-8*i));
    sha256_update(s,pad,zeros+8);
    for (int i=0;i<8;++i) snprintf(hex+8*i,9,"%08x",(unsigned)s->h[i]);
    hex[64]=0;
}

int runtime_sha256_file(const char *path, char hex[65]) {
    FILE *f=fopen(path,"rb");
    if (!f) return -1;
    enum { CHUNK=1<<20 };
    unsigned char *buffer=malloc(CHUNK);
    if (!buffer) { fclose(f); return -1; }
    Sha256 s; sha256_init(&s);
    size_t n;
    while ((n=fread(buffer,1,CHUNK,f))>0) sha256_update(&s,buffer,n);
    const int bad=ferror(f);
    fclose(f); free(buffer);
    if (bad) return -1;
    sha256_hex(&s,hex);
    return 0;
}

static int refuse(char *why, size_t why_size, const char *text, uint64_t at) {
    if (why && why_size) {
        if (at) snprintf(why,why_size,"%s at guest 0x%llx",text,(unsigned long long)at);
        else snprintf(why,why_size,"%s",text);
    }
    return -1;
}

int runtime_rtts_guard_apply(unsigned char *image, uint64_t image_size, const char *serial,
                             const char *version, const char *exe_sha256, char *why, size_t why_size) {
    if (why && why_size) *why=0;
    if (!serial || strcmp(serial,"CUSA43942")) return 0;
    const RttsGuardBuild *build=NULL;
    for (size_t i=0;i<sizeof(builds)/sizeof(*builds);++i)
        if (version && !strcmp(version,builds[i].version)) build=&builds[i];
    if (!build) return refuse(why,why_size,"no guard for this version",0);
    if (!exe_sha256 || strcmp(exe_sha256,build->sha256)) return refuse(why,why_size,"eboot.bin SHA-256 is not the known one",0);
    const uint64_t pad=build->helper-PADDING;
    if (!image || image_size<build->helper+sizeof(helper_prologue) || image_size<build->call+5+sizeof(after_call))
        return refuse(why,why_size,"image too small",0);
    if (image[pad-1]!=0xc3) return refuse(why,why_size,"no RET before the padding",pad-1);
    for (int i=0;i<PADDING;++i) if (image[pad+i]!=0x90) return refuse(why,why_size,"padding is not NOPs",pad+i);
    if (memcmp(image+build->helper,helper_prologue,sizeof(helper_prologue)))
        return refuse(why,why_size,"lookup prologue differs",build->helper);
    if (memcmp(image+build->call,build->call_bytes,5)) return refuse(why,why_size,"call bytes differ",build->call);
    if (memcmp(image+build->call+5,after_call,sizeof(after_call)))
        return refuse(why,why_size,"caller's test/je differs",build->call+5);
    /* Original call target: the lookup (the bytes above, checked once more by arithmetic). */
    int32_t rel;
    memcpy(&rel,build->call_bytes+1,4);
    if (build->call+5+(int64_t)rel!=build->helper) return refuse(why,why_size,"call does not reach the lookup",build->call);
    const unsigned char shim[SHIM]={0x48,0x85,0xff,                 /* test rdi,rdi */
                                    0x75,(unsigned char)(PADDING-5),/* jne lookup (shim+5+6) */
                                    0x31,0xc0,                      /* xor eax,eax */
                                    0xc3};                          /* ret */
    rel=(int32_t)(int64_t)(pad-(build->call+5));
    memcpy(image+pad,shim,sizeof(shim));
    memcpy(image+build->call+1,&rel,4);
    return 1;
}

void runtime_rtts_guard(unsigned char *image, uint64_t image_size, const char *serial,
                        const char *version, const char *app0) {
    if (!serial || strcmp(serial,"CUSA43942")) return;
    const char *env=getenv("BB_RTTS_GUARD");
    if (env && !strcmp(env,"0")) { puts("RTTS guard: disabled by BB_RTTS_GUARD=0"); return; }
    int known=0;
    for (size_t i=0;i<sizeof(builds)/sizeof(*builds);++i) if (version && !strcmp(version,builds[i].version)) known=1;
    char hex[65]="", path[4096], why[128];
    if (known) {
        snprintf(path,sizeof(path),"%s/eboot.bin",app0 ? app0 : ".");
        if (runtime_sha256_file(path,hex)) { printf("RTTS guard: skipped, cannot read %s\n",path); return; }
    }
    const int result=runtime_rtts_guard_apply(image,image_size,serial,version,hex,why,sizeof(why));
    if (result>0) {
        for (size_t i=0;i<sizeof(builds)/sizeof(*builds);++i)
            if (!strcmp(version,builds[i].version))
                printf("RTTS guard: %s %s RTTS_PLAYER null guard applied (shim 0x%llx, call 0x%llx)\n",serial,version,
                       (unsigned long long)(builds[i].helper-PADDING),(unsigned long long)builds[i].call);
    } else if (result<0) printf("RTTS guard: skipped for %s %s, %s\n",serial,version ? version : "?",why);
    fflush(stdout);
}
