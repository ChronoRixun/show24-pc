/* SPDX-License-Identifier: GPL-2.0-or-later */
/* MLB The Show 24 01.00: the pause before a pitch.
 *
 * The game keeps two sets of stadium lighting, one on screen and one it prepares. After a play it
 * starts a pass for the new time of day that does one step a frame (flags 0xec01). When the next
 * batter is up, GameStateBatterUp::Enter asks for the light of that moment at once: the pass is
 * finished or started over in one frame, with a submit and a wait for every step (bit 0x200).
 * On an 8 GB card that frame took 0.3 to 0.56 seconds.
 *
 * With light_spread=1 in bbport.ini the batter gets the light that is ready, at the camera cut, and the next
 * pass starts step by step. A pass that is still running goes on unseen. The light on screen is then
 * about one pitch old. If it would be more than a quarter of an hour behind, everything is as before.
 * The same in a match against another player: not tried there yet.
 *
 * That the request need not be forced was found by 987G and sam110411 for the Switch version. */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "runtime_light_spread.h"

#define SYSV __attribute__((sysv_abi))
enum {
    BATTER_CALL = 0x104292c, PLAY_CALL = 0x1053631,     /* the two calls that change */
    BATTER_PAD = 0x12843d1, PLAY_PAD = 0x1284401,       /* 15 bytes of padding each, for the jumps */
    ASK = 0x135eea0, SLOW_PASS = 0x1367840, SHOW = 0x1366d50, UPDATE_CLOCK = 0xe37e10, PARK_STATE = 0x780060,
    CLOCK = 0x3290440, GAME_KIND = 0x2c00dc0,           /* seconds of the day; fixed light in 4 and 5 */
    /* in the manager */
    SHOWN = 0xb58, FLAGS = 0xb5c, NEEDS_LIGHT = 0xa4d, FIXED = 0xa62, OWNER = 8, OWNER_KIND = 0xc0, PARK = 0x101900,
    HOURS = 0x101010,
    RUNNING = 1, WAITING = 2,
};
typedef void (SYSV *Ask)(unsigned char *,uint32_t);
typedef void (SYSV *Manager)(unsigned char *);
typedef void (SYSV *Clock)(uint32_t);
typedef int (SYSV *Park)(uint32_t);
static const float BEHIND = 0.25f;                      /* hours */
static unsigned char *base;
static int verbose;
static int (*online)(void);

static uint32_t u32(const unsigned char *p) { uint32_t v; memcpy(&v,p,4); return v; }
static float f32(const unsigned char *p) { float v; memcpy(&v,p,4); return v; }
static void say(const char *what, const unsigned char *m, float hour) {
    if (verbose) printf("Light spread: %s, flags %x shown %u hours %.5f %.5f now %.5f\n",what,u32(m+FLAGS),u32(m+SHOWN),
                        f32(m+HOURS),f32(m+HOURS+4),hour);
}

/* Parks and modes with a fixed hour ask for the same light every time: nothing to spread. */
static int fixed_light(const unsigned char *m) {
    const unsigned char *owner;
    memcpy(&owner,m+OWNER,8);
    if (m[FIXED] || (owner && u32(owner+OWNER_KIND)==0x6d) || (u32(base+GAME_KIND)&~1u)==4) return 1;
    const uint32_t park=u32(m+PARK);
    return park!=0x89 && ((Park)(base+PARK_STATE))(park)==7;
}

void SYSV light_spread_batter_up(unsigned char *m, uint32_t force) {
    const Ask ask=(Ask)(base+ASK);
    if (!m || (online && online()) || fixed_light(m)) { ask(m,force); return; }
    ((Clock)(base+UPDATE_CLOCK))(1);
    const float now=f32(base+CLOCK)/3600.f;
    if (u32(m+FLAGS)&WAITING) ((Ask)(base+SHOW))(m,0);
    const float shown=f32(m+HOURS+4*(u32(m+SHOWN)&1));
    if (!(fabsf(now-shown)<=BEHIND)) { say("light too old, all at once",m,now); ask(m,force); return; }
    m[NEEDS_LIGHT]=0;                                   /* as the game's own request does */
    if (u32(m+FLAGS)&RUNNING) { say("pass still running",m,now); return; }
    ((Manager)(base+SLOW_PASS))(m);
    say("next pass started",m,now);
}

/* A new pass would throw away the one that is ready or being made, after every play. */
void SYSV light_spread_end_of_play(unsigned char *m) {
    if (m && !(online && online()) && (u32(m+FLAGS)&(RUNNING|WAITING))) { say("kept after the play",m,0); return; }
    ((Manager)(base+SLOW_PASS))(m);
}

/* FNV-1a over whole functions: they must be the ones this was written for. */
static uint64_t hash(const unsigned char *p, size_t n) {
    uint64_t h=0xcbf29ce484222325ull;
    while (n--) h=(h^*p++)*0x100000001b3ull;
    return h;
}
static const struct { uint32_t at, size; uint64_t hash; const char *name; } known[]={
    {ASK,0x12d,0x79306011a9c1f939ull,"request"}, {SLOW_PASS,0xd0,0x04241f7300b67099ull,"slow pass"}, {SHOW,0x7b,0x4076e605c119e1aeull,"show"},
    {0x1366de0,0x6c,0x83f6470f3fc979c2ull,"end of a pass"}, {0x1367470,0x2f8,0xdbc21341bede9eb3ull,"start of a pass"},
};

int runtime_light_spread(unsigned char *image, uint64_t image_size, const char *serial, const char *version,
                         int saved, int (*in_match)(void)) {
    const char *env=getenv("BB_LIGHT_SPREAD");
    if (!(env && (!strcmp(env,"1") || !strcmp(env,"0")) ? *env=='1' : saved==1)) return 0;
    const char *why=NULL;
    const struct { uint32_t call, target, pad; void *to; } jumps[]={
        {BATTER_CALL,ASK,BATTER_PAD,(void *)light_spread_batter_up}, {PLAY_CALL,SLOW_PASS,PLAY_PAD,(void *)light_spread_end_of_play}};
    if (!serial || strcmp(serial,"CUSA43942") || !version || strcmp(version,"01.00")) why="not MLB The Show 24 01.00";
    else if (!image || image_size<CLOCK+4) why="image too small";
    for (size_t i=0;!why && i<sizeof(known)/sizeof(*known);++i)
        if (hash(image+known[i].at,known[i].size)!=known[i].hash) why=known[i].name;
    for (size_t i=0;!why && i<2;++i) {
        const unsigned char *c=image+jumps[i].call;
        int32_t rel;
        memcpy(&rel,c+1,4);
        if (*c!=0xe8 || jumps[i].call+5+(int64_t)rel!=jumps[i].target) why="a call differs";
        for (int k=0;!why && k<15;++k) if (image[jumps[i].pad+k]!=0x90) why="the padding is in use";
    }
    if (why) { printf("Light spread: OFF, nothing changed (%s)\n",why); return 0; }
    for (size_t i=0;i<2;++i) {
        unsigned char jump[12]={0x48,0xb8,0,0,0,0,0,0,0,0,0xff,0xe0};   /* mov rax, to; jmp rax */
        memcpy(jump+2,&jumps[i].to,8);
        memcpy(image+jumps[i].pad,jump,sizeof(jump));
        const int32_t rel=(int32_t)jumps[i].pad-(int32_t)(jumps[i].call+5);
        memcpy(image+jumps[i].call+1,&rel,4);
    }
    base=image;
    online=in_match;
    const char *log=getenv("BB_LIGHT_LOG");
    verbose=log && *log=='1';
    puts("Light spread: on");
    return 1;
}
