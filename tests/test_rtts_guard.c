/* runtime_rtts_guard.c: SHA-256, the exact bytes the guard writes and every refusal.
 *   rtts-guard-test [eboot.bin 1.00 [eboot.bin 1.21]]
 * Without arguments it checks synthetic images; with the game's own executables (read only) it
 * also maps their PT_LOAD segments as the loader does and checks the real code. */
#include "runtime_rtts_guard.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int failures;
#define CHECK(condition) do { if (!(condition)) { fprintf(stderr,"FAIL %s:%d: %s\n",__FILE__,__LINE__,#condition); ++failures; } } while (0)

typedef struct { const char *version, *sha256; uint64_t shim, call; unsigned char call_old[5], call_new[5]; } Expected;
static const Expected v100={"01.00","7f3bc0f8368e86a6bc2625639df60119f7e5442bd3859630693a362f3ea067d4",
                            0xe08575,0x4ca7c2,{0xe8,0xb9,0xdd,0x93,0x00},{0xe8,0xae,0xdd,0x93,0x00}};
static const Expected v121={"01.21","c5a832f65a4c4a2bc227a619538b00d7fd75ec13271e7b79b3e7274fb24f1000",
                            0xe1a875,0x4d3f76,{0xe8,0x05,0x69,0x94,0x00},{0xe8,0xfa,0x68,0x94,0x00}};
static const unsigned char shim[8]={0x48,0x85,0xff,0x75,0x06,0x31,0xc0,0xc3};
static const unsigned char prologue[13]={0x55,0x48,0x89,0xe5,0x41,0x57,0x41,0x56,0x53,0x50,0x48,0x89,0xfb};

static void sha_text(const char *name, const void *data, size_t n, const char *want) {
    const char *dir=getenv("TEMP") ? getenv("TEMP") : getenv("TMPDIR") ? getenv("TMPDIR") : ".";
    char path[1024], hex[65];
    snprintf(path,sizeof(path),"%s/rtts-guard-sha-%s.tmp",dir,name);
    FILE *f=fopen(path,"wb");
    CHECK(f!=NULL);
    if (!f) return;
    CHECK(fwrite(data,1,n,f)==n);
    fclose(f);
    CHECK(runtime_sha256_file(path,hex)==0);
    if (strcmp(hex,want)) fprintf(stderr,"  sha256 %s: %s, want %s\n",name,hex,want);
    CHECK(!strcmp(hex,want));
    remove(path);
}

/* An image with the original code of `e` at its offsets (everything else zero). */
static unsigned char *synthetic(const Expected *e, uint64_t size) {
    unsigned char *image=calloc(1,size);
    image[e->shim-1]=0xc3;
    memset(image+e->shim,0x90,11);
    memcpy(image+e->shim+11,prologue,sizeof(prologue));
    memcpy(image+e->call,e->call_old,5);
    memcpy(image+e->call+5,"\x48\x85\xc0\x0f\x84",5);
    return image;
}

/* After a successful apply: `patched` equals `original` but for the shim and the call. */
static void check_exact(const Expected *e, const unsigned char *original, const unsigned char *patched, uint64_t size) {
    CHECK(!memcmp(patched+e->shim,shim,sizeof(shim)));
    CHECK(!memcmp(patched+e->call,e->call_new,5));
    CHECK(!memcmp(patched+e->shim+8,"\x90\x90\x90",3));
    uint64_t changed=0, outside=0;
    for (uint64_t i=0;i<size;++i) {
        if (original[i]==patched[i]) continue;
        ++changed;
        if (!((i>=e->shim && i<e->shim+8) || (i>e->call && i<e->call+5))) ++outside;
    }
    CHECK(outside==0);
    CHECK(changed<=12 && changed>=9);
    /* The new call reaches the shim, whose jne reaches the lookup. */
    int32_t rel; memcpy(&rel,patched+e->call+1,4);
    CHECK(e->call+5+(int64_t)rel==e->shim);
    CHECK(e->shim+5+(int8_t)patched[e->shim+4]==e->shim+11);
    printf("  %s: %llu bytes changed: shim at 0x%llx, call at 0x%llx -> %02x %02x %02x %02x %02x\n",e->version,
           (unsigned long long)changed,(unsigned long long)e->shim,(unsigned long long)e->call,
           patched[e->call],patched[e->call+1],patched[e->call+2],patched[e->call+3],patched[e->call+4]);
}

/* Every refusal leaves the image as it was. */
static void refusals(const Expected *e, const Expected *other, unsigned char *image, uint64_t size) {
    unsigned char *copy=malloc(size);
    char why[128];
    memcpy(copy,image,size);
    CHECK(runtime_rtts_guard_apply(image,size,"CUSA00000",e->version,e->sha256,why,sizeof(why))==0);
    CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942","01.05",e->sha256,why,sizeof(why))==-1);
    CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942",e->version,other->sha256,why,sizeof(why))==-1);
    CHECK(strstr(why,"SHA-256")!=NULL);
    CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942",e->version,NULL,why,sizeof(why))==-1);
    CHECK(runtime_rtts_guard_apply(image,e->shim+20,"CUSA43942",e->version,e->sha256,why,sizeof(why))==-1);
    CHECK(!memcmp(copy,image,size));
    /* One wrong byte at each checked place. */
    const uint64_t places[]={e->shim-1,e->shim,e->shim+7,e->shim+10,e->shim+11,e->shim+23,e->call,e->call+1,e->call+4,e->call+5,e->call+9};
    for (size_t i=0;i<sizeof(places)/sizeof(*places);++i) {
        image[places[i]]^=0x01;
        memcpy(copy,image,size);
        CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942",e->version,e->sha256,why,sizeof(why))==-1);
        CHECK(strstr(why,"at guest 0x")!=NULL);
        CHECK(!memcmp(copy,image,size));
        image[places[i]]^=0x01;
    }
    /* This build's bytes under the other build's name and hash: the other offsets do not match. */
    memcpy(copy,image,size);
    if (size>=other->call+10 && size>=other->shim+24)
        CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942",other->version,other->sha256,why,sizeof(why))==-1);
    CHECK(!memcmp(copy,image,size));
    free(copy);
}

static void apply_and_check(const Expected *e, const Expected *other, unsigned char *image, uint64_t size) {
    refusals(e,other,image,size);
    unsigned char *original=malloc(size);
    memcpy(original,image,size);
    char why[128]="unset";
    CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942",e->version,e->sha256,why,sizeof(why))==1);
    CHECK(why[0]==0);
    check_exact(e,original,image,size);
    /* A second application finds patched bytes and refuses without writing. */
    unsigned char *once=malloc(size);
    memcpy(once,image,size);
    CHECK(runtime_rtts_guard_apply(image,size,"CUSA43942",e->version,e->sha256,why,sizeof(why))==-1);
    CHECK(!memcmp(once,image,size));
    free(once); free(original);
}

/* The executable's PT_LOAD segments at their guest offsets (SELF segment table, then the ELF). */
static unsigned char *map_self(const char *path, uint64_t *size, unsigned char **raw_out, size_t *raw_size) {
    FILE *f=fopen(path,"rb");
    if (!f) return NULL;
    fseek(f,0,SEEK_END); const long n=ftell(f); fseek(f,0,SEEK_SET);
    unsigned char *raw=malloc((size_t)n);
    if (fread(raw,1,(size_t)n,f)!=(size_t)n) { fclose(f); free(raw); return NULL; }
    fclose(f);
    uint16_t count; memcpy(&count,raw+24,2);
    const size_t elf=32+32*(size_t)count;
    if (memcmp(raw+elf,"\x7f" "ELF",4)) { free(raw); return NULL; }
    uint64_t phoff; uint16_t phentsize, phnum;
    memcpy(&phoff,raw+elf+0x20,8); memcpy(&phentsize,raw+elf+0x36,2); memcpy(&phnum,raw+elf+0x38,2);
    uint64_t end=0;
    for (uint16_t i=0;i<count;++i) {
        uint64_t flags, length;
        memcpy(&flags,raw+32+32*i,8); memcpy(&length,raw+48+32*i,8);
        const uint64_t index=flags>>20;
        if (!(flags&0x800) || index>=phnum) continue;
        const unsigned char *ph=raw+elf+phoff+index*phentsize;
        uint32_t type; uint64_t vaddr;
        memcpy(&type,ph,4); memcpy(&vaddr,ph+16,8);
        if (type==1 && vaddr+length>end) end=vaddr+length;
    }
    *size=end;
    *raw_out=calloc(1,end);
    for (uint16_t i=0;i<count;++i) {
        uint64_t flags, offset, length;
        memcpy(&flags,raw+32+32*i,8); memcpy(&offset,raw+40+32*i,8); memcpy(&length,raw+48+32*i,8);
        const uint64_t index=flags>>20;
        if (!(flags&0x800) || index>=phnum) continue;
        const unsigned char *ph=raw+elf+phoff+index*phentsize;
        uint32_t type; uint64_t vaddr;
        memcpy(&type,ph,4); memcpy(&vaddr,ph+16,8);
        if (type==1 && offset+length<=(uint64_t)n) memcpy(*raw_out+vaddr,raw+offset,length);
    }
    *raw_size=(size_t)n;
    free(raw);
    return *raw_out;
}

static void real_image(const char *path, const Expected *e, const Expected *other) {
    char hex[65];
    CHECK(runtime_sha256_file(path,hex)==0);
    printf("%s: SHA-256 %s\n",path,hex);
    CHECK(!strcmp(hex,e->sha256));
    if (strcmp(hex,e->sha256)) return;
    unsigned char *image=NULL; uint64_t size=0; size_t raw_size=0;
    CHECK(map_self(path,&size,&image,&raw_size)!=NULL);
    if (!image) return;
    CHECK(!memcmp(image+e->call,e->call_old,5));
    apply_and_check(e,other,image,size);
    free(image);
}

int main(int argc, char **argv) {
    sha_text("empty","",0,"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    sha_text("abc","abc",3,"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    const char *two="abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
    sha_text("two-blocks",two,strlen(two),"248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
    {
        enum { N=1000000 };
        char *million=malloc(N); memset(million,'a',N);
        sha_text("million",million,N,"cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0");
        free(million);
    }
    const uint64_t size=0xe1a900;
    unsigned char *image=synthetic(&v100,size);
    puts("synthetic images:");
    apply_and_check(&v100,&v121,image,size);
    free(image);
    image=synthetic(&v121,size);
    apply_and_check(&v121,&v100,image,size);
    free(image);
    if (argc>1) real_image(argv[1],&v100,&v121);
    if (argc>2) real_image(argv[2],&v121,&v100);
    if (failures) { fprintf(stderr,"%d failures\n",failures); return 1; }
    puts(argc>1 ? "rtts guard: all checks passed (with the game's executables)" : "rtts guard: all checks passed (synthetic images)");
    return 0;
}
