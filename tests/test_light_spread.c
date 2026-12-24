/* SPDX-License-Identifier: GPL-2.0-or-later */
/* The pause before a pitch. Without arguments: it refuses anything it doesn't know. With the prepared
 * program (boot-linked.bin of 01.00, read only): the game's own functions run on a made-up manager. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "runtime_light_spread.h"
#ifdef _WIN32
#include <windows.h>
#define setenv(n,v,o) _putenv_s(n,v)
static unsigned char *room(size_t n) { return VirtualAlloc(NULL,n,MEM_COMMIT|MEM_RESERVE,PAGE_EXECUTE_READWRITE); }
#else
#include <sys/mman.h>
static unsigned char *room(size_t n) { return mmap(NULL,n,PROT_READ|PROT_WRITE|PROT_EXEC,MAP_PRIVATE|MAP_ANONYMOUS,-1,0); }
#endif
static unsigned checks;
#define CHECK(x) do { ++checks; if (!(x)) { printf("FAILED line %d: %s\n",__LINE__,#x); exit(1); } } while (0)
static unsigned char *image, *m;
static uint32_t get(uint32_t at) { uint32_t v; memcpy(&v,m+at,4); return v; }
static float hour(int i) { float v; memcpy(&v,m+0x101010+4*i,4); return v; }
static void put(uint32_t at, uint32_t v) { memcpy(m+at,&v,4); }
static void clock_hour(float h) { h*=3600; memcpy(image+0x3290440,&h,4); }
static void lights(float shown, float spare) { memcpy(m+0x101010,&shown,4); memcpy(m+0x101014,&spare,4); put(0xb58,0); put(0xb5c,0); put(0x10,0); }
typedef void (__attribute__((sysv_abi)) *Batter)(unsigned char *, uint32_t);
typedef void (__attribute__((sysv_abi)) *Play)(unsigned char *);
static int match;
static int in_match(void) { return match; }
int main(int argc, char **argv) {
    setenv("BB_LIGHT_LOG","1",1);
    static unsigned char small[4096];
    CHECK(!runtime_light_spread(small,sizeof(small),"CUSA43942","01.00",1,in_match));
    CHECK(!runtime_light_spread(NULL,0,"CUSA35521","01.00",1,in_match));
    for (size_t i=0;i<sizeof(small);++i) CHECK(!small[i]);
    if (argc<2) { printf("Light spread: %u checks passed (no program given)\n",checks); return 0; }
    FILE *f=fopen(argv[1],"rb"); CHECK(f);
    uint64_t head[2]; CHECK(fread(head,8,2,f)==2);
    const uint64_t size=head[1]; CHECK(size>0x3290444 && size<0x10000000);
    CHECK(!fseek(f,-(long)size,SEEK_END));
    image=room(size); CHECK(image && fread(image,1,size,f)==size); fclose(f);
    unsigned char *before=malloc(size); CHECK(before); memcpy(before,image,size);
    /* One wrong byte in each checked place: nothing at all is changed. */
    const uint32_t places[]={0x135eeb0,0x1367850,0x1366d60,0x1366df0,0x1367480,0x104292d,0x1053631,0x12843d5,0x1284405};
    for (size_t i=0;i<sizeof(places)/sizeof(*places);++i) {
        image[places[i]]^=1; before[places[i]]^=1;
        CHECK(!runtime_light_spread(image,size,"CUSA43942","01.00",1,in_match) && !memcmp(image,before,size));
        image[places[i]]^=1; before[places[i]]^=1;
    }
    CHECK(!runtime_light_spread(image,size,"CUSA43942","01.21",1,in_match) && !memcmp(image,before,size));
    /* Off by default; the environment goes before the saved setting, and only 0 and 1 count. */
    CHECK(!runtime_light_spread(image,size,"CUSA43942","01.00",0,in_match) && !memcmp(image,before,size));
    setenv("BB_LIGHT_SPREAD","0",1); CHECK(!runtime_light_spread(image,size,"CUSA43942","01.00",1,in_match) && !memcmp(image,before,size));
    setenv("BB_LIGHT_SPREAD","yes",1); CHECK(!runtime_light_spread(image,size,"CUSA43942","01.00",0,in_match) && !memcmp(image,before,size));
    CHECK(runtime_light_spread(image,size,"CUSA43942","01.00",1,in_match));
    memcpy(image,before,size);
    setenv("BB_LIGHT_SPREAD","1",1); CHECK(runtime_light_spread(image,size,"CUSA43942","01.00",0,in_match));
    size_t changed=0;
    for (size_t i=0;i<size;++i) changed+=image[i]!=before[i];
    CHECK(changed>0 && changed<=2*(12+4));
    /* The game's clock and park lookups need the whole game: the clock stands still, no special park. */
    image[0xe37e10]=0xc3; memcpy(image+0x780060,"\x31\xc0\xc3",3);
    m=calloc(1,0x102000); CHECK(m);
    /* Through the changed calls, as the game does it. */
    int32_t rel; memcpy(&rel,image+0x104292d,4); const Batter batter=(Batter)(image+0x1042931+rel);
    memcpy(&rel,image+0x1053632,4); const Play play=(Play)(image+0x1053636+rel);
    const Play end_of_pass=(Play)(image+0x1366de0);

    lights(13,13); clock_hour(13); batter(m,1); CHECK(get(0xb5c)==0 && get(0xb58)==0);
    /* A new time at the batter: a pass that does one step a frame, the light on screen stays. */
    m[0xa4d]=1; clock_hour(13.005f); batter(m,1);
    CHECK(get(0xb5c)==0xec01 && get(0xb58)==0 && get(0x10)==0 && hour(1)>13.004f && hour(0)==13 && !m[0xa4d]);
    /* The play ends, or the next batter comes, while it runs: it goes on, unseen, where it was. */
    put(0x10,16); clock_hour(13.01f); play(m); CHECK(get(0xb5c)==0xec01 && get(0x10)==16 && hour(1)<13.006f);
    batter(m,1); CHECK(get(0xb5c)==0xec01 && get(0x10)==16 && get(0xb58)==0);
    /* It is ready: not shown by itself, not thrown away after the play, shown at the next batter. */
    end_of_pass(m); CHECK(get(0xb5c)==2 && get(0xb58)==0);
    play(m); CHECK(get(0xb5c)==2 && get(0xb58)==0);
    batter(m,1); CHECK(get(0xb58)==1 && get(0xb5c)==0xec01 && hour(1)<13.006f && hour(0)>13.009f);
    /* Nothing ready and nothing running after a play: as the game does it. */
    lights(13,12.9f); clock_hour(13.02f); play(m); CHECK(get(0xb5c)==0xec01 && hour(1)>13.019f);
    /* More than a quarter of an hour behind: everything in one frame, as before, also with a ready light. */
    lights(13,12.9f); clock_hour(14); batter(m,1); CHECK((get(0xb5c)&0x201)==0x201);
    lights(13,13.005f); put(0xb5c,2); clock_hour(14); batter(m,1); CHECK((get(0xb5c)&0x201)==0x201);
    lights(13,13.7f); put(0xb5c,2); clock_hour(13.705f); batter(m,1); CHECK(get(0xb58)==1 && get(0xb5c)==0xec01);
    /* Midnight and nonsense go the old way. */
    lights(23.99f,13); clock_hour(0.01f); batter(m,1); CHECK((get(0xb5c)&0x201)==0x201);
    lights(0,0); memset(m+0x101010,0xff,8); clock_hour(13); batter(m,1); CHECK((get(0xb5c)&0x201)==0x201);
    /* A match against another player: every byte as with the game's own two functions, whatever the light was doing. */
    static const float hours[]={13.005f,13.05f,13.2f,14,0.01f};
    static const uint32_t doing[]={0,1,2,0xec01};       /* nothing, a pass running, one ready, the slow pass */
    const Batter own_request=(Batter)(image+0x135eea0); const Play own_pass=(Play)(image+0x1367840);
    unsigned char *own=malloc(0x102000), *start=malloc(0x102000); CHECK(own && start);
    size_t differs=0;
    for (size_t h=0;h<sizeof(hours)/sizeof(*hours);++h) for (size_t d=0;d<sizeof(doing)/sizeof(*doing);++d) for (int play_end=0;play_end<2;++play_end) {
        lights(13,12.9f); put(0xb5c,doing[d]); put(0x10,doing[d] ? 16 : 0); clock_hour(hours[h]); memcpy(start,m,0x102000);
        if (play_end) own_pass(m); else own_request(m,1);
        memcpy(own,m,0x102000); memcpy(m,start,0x102000);
        match=1; if (play_end) play(m); else batter(m,1);
        CHECK(!memcmp(own,m,0x102000));
        memcpy(m,start,0x102000);
        match=0; if (play_end) play(m); else batter(m,1);
        differs+=!!memcmp(own,m,0x102000);
    }
    CHECK(differs>=10);                                 /* without a match the fix does something else */
    /* A fixed hour: the game's own request decides. */
    lights(13,13); m[0xa62]=1; { float h=18; memcpy(m+0x101018,&h,4); } batter(m,1); CHECK((get(0xb5c)&0x201)==0x201); m[0xa62]=0;
    printf("Light spread: %u checks passed\n",checks);
    return 0;
}
