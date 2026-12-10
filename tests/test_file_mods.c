/* Exercise the manifest through actual guest file operations. */
#include "../src/runtime_file.c"
#include <assert.h>
static int32_t guest_errno;
int32_t *runtime_errno(void) { return &guest_errno; }
int32_t runtime_guest_errno(int e) { return e; }
uintptr_t runtime_lookup(const RuntimeExport *table,size_t n,const char *name) {
    for (size_t i=0;i<n;++i) if (!strcmp(table[i].name,name)) return (uintptr_t)table[i].function;
    return 0;
}
static void write_file(const char *path,const char *data) {
    FILE *f=fopen(path,"wb");
    assert(f && fputs(data,f)>=0 && !fclose(f));
}
static void stock_filesystem(void) {
#ifdef _WIN32
    assert(!_putenv("BB_MODS_MANIFEST="));
#else
    assert(!unsetenv("BB_MODS_MANIFEST"));
#endif
    runtime_file_configure("game","user");
}
static void manifest(const char *records) {
    write_file("mods/.manifest",records);
#ifdef _WIN32
    assert(!_putenv("BB_MODS_MANIFEST=mods/.manifest"));
#else
    assert(!setenv("BB_MODS_MANIFEST","mods/.manifest",1));
#endif
    runtime_file_configure("game","user");
}
static void expect_file(const char *guest,const char *expected) {
    GuestStat stat;
    assert(!do_stat(guest,&stat) && stat.size==(int64_t)strlen(expected));
    int fd=(int)do_open(guest,0,0);
    assert(fd>=3);
    char bytes[64]={0};
    assert(do_read(fd,bytes,sizeof(bytes)-1)==(int64_t)strlen(expected));
    assert(!strcmp(bytes,expected) && !do_close(fd));
}
static void expect_directory(const char *guest,const char **names,const unsigned char *types,size_t count) {
    int fd=(int)do_open(guest,0x20000,0);
    GuestStat stat;
    assert(fd>=3 && !do_fstat(fd,&stat) && (stat.mode&0170000)==0040000);
    char entries[1024];
    int64_t bytes=do_getdents(fd,entries,sizeof(entries),NULL);
    assert(bytes>0);
    unsigned found=0;
    for (int64_t offset=0;offset<bytes;) {
        uint16_t length;
        memcpy(&length,entries+offset+4,2);
        assert(length>8 && offset+length<=bytes);
        const char *name=entries+offset+8;
        if (strcmp(name,".") && strcmp(name,"..")) {
            size_t i=0;
            while (i<count && strcasecmp(name,names[i])) ++i;
            assert(i<count && !(found&(1u<<i)) && (unsigned char)entries[offset+6]==types[i]);
            found|=1u<<i;
        }
        offset+=length;
    }
    assert(found==(1u<<count)-1 && !do_close(fd));
}

#ifndef _WIN32
static void expect_long_stock_suffix_fallback(void) {
    char component[221];
    memset(component,'s',sizeof(component)-1);
    component[sizeof(component)-1]=0;
    char source[450], path[700];
    snprintf(source,sizeof(source),"%s/%s",component,component);
    snprintf(path,sizeof(path),"game/%s",component);
    assert(!mkdir(path,0755));
    snprintf(path,sizeof(path),"game/%s",source);
    assert(!mkdir(path,0755));
    char records[512];
    snprintf(records,sizeof(records),"BBMODS1\nR\tlong\t%s\n",source);
    memset(component,'x',sizeof(component)-1);
    strcpy(path,"game/long");
    assert(!mkdir(path,0755));
    for (int i=0;i<3;++i) {
        size_t length=strlen(path);
        snprintf(path+length,sizeof(path)-length,"/%s",component);
        assert(!mkdir(path,0755));
    }
    strcat(path,"/leaf");
    write_file(path,"stock behind long redirect");
    manifest(records);
    expect_file(path+5,"stock behind long redirect");
}
#endif

/* Replacement commentary: banks sit under PS4/AUDIO/PXP.commentary.d/ and a PXP
 * descriptor in the active overlay turns the pack on for game 1.00; anything else
 * keeps the stock commentary files. */
enum {
    PXP_SECTOR=1024, PXP_TABLE_BYTES=1455004, PXP_ROWS_AT=0x64, PXP_GROUPS_AT=0x1631d4,
    PXP_GROUP_ROWS=583, PXP_FIRST=68, PXP_XVAG_BYTES=116
};
static const uint32_t pxp_ends[]={7178,62709,66111};
static const char *const pxp_names[]={"PXP.SKX","PXP1.SKX","PXP2.SKX","PXP.TBL"};
static uint64_t pxp_lengths[4];
static char pxp_log[4096];

static void set_env(const char *name,const char *value) {
#ifdef _WIN32
    char text[256];
    snprintf(text,sizeof(text),"%s=%s",name,value ? value : "");
    assert(!_putenv(text));
#else
    assert(value ? !setenv(name,value,1) : !unsetenv(name));
#endif
}
static void put_le(unsigned char *p,uint32_t value,unsigned bytes) {
    for (unsigned i=0;i<bytes;++i) p[i]=(unsigned char)(value>>(8*i));
}
static void pxp_xvag(unsigned char out[PXP_XVAG_BYTES],unsigned char config,uint32_t samples,
                     unsigned char generation) {
    const uint32_t fmat[]={1,9,samples,samples,1,48000,192,1,1};
    memset(out,0,PXP_XVAG_BYTES);
    memcpy(out,"XVAG",4);
    put_le(out+4,PXP_XVAG_BYTES,4);
    out[31]=generation;
    unsigned char *p=out+32;
    memcpy(p,"fmat",4);
    put_le(p+4,36,4);
    for (unsigned i=0;i<9;++i) put_le(p+8+4*i,fmat[i],4);
    p+=44;
    memcpy(p,"a9in",4);
    put_le(p+4,24,4);
    put_le(p+8,192,4);
    put_le(p+12,1024,4);
    p[16]=0xfe; p[17]=config; p[18]=0x05; p[19]=0xf0;
    put_le(p+20,samples,4);
    put_le(p+24,256,4);
    put_le(p+28,256,4);
    memcpy(p+32,"0000",4);
}
static void pxp_write(const char *dir,const char *name,const void *head,size_t size,uint64_t length) {
    char path[256];
    snprintf(path,sizeof(path),"%s/%s",dir,name);
    FILE *f=fopen(path,"wb");
    assert(f && fwrite(head,1,size,f)==size);
    if (length>size) assert(!fseek(f,(long)length-1,SEEK_SET) && fputc(0,f)==0);
    assert(!fclose(f));
}
/* One sector per clip with the retail table geometry; clip 68 holds a one-block
 * ATRAC9 header (stock config) or its replacement (FE 71 config). */
static void pxp_bank(const char *dir,unsigned char generation,int main_only) {
    uint32_t sector=0, *positions=calloc(pxp_ends[2]+1,sizeof(*positions));
    unsigned char *table=calloc(1,PXP_TABLE_BYTES), head[PXP_SECTOR+PXP_XVAG_BYTES];
    assert(positions && table);
    for (unsigned shard=0;shard<3;++shard) {
        uint32_t relative=!shard;
        for (uint32_t clip=shard ? pxp_ends[shard-1] : PXP_FIRST;clip<pxp_ends[shard];++clip)
            positions[clip]=sector+relative++;
        pxp_lengths[shard]=(uint64_t)relative*PXP_SECTOR;
        sector+=relative;
        memset(head,0,sizeof(head));
        size_t size=PXP_XVAG_BYTES;
        if (!shard) {
            memcpy(head,"SKEX",4);
            put_le(head+4,0x00ce5101,4);
            put_le(head+24,pxp_ends[2],4);
            head[32]=generation;
            pxp_xvag(head+PXP_SECTOR,generation==1 ? 0x70 : 0x71,700,generation);
            size=sizeof(head);
        } else {
            pxp_xvag(head,0x70,700,generation);
        }
        if (!shard || !main_only) pxp_write(dir,pxp_names[shard],head,size,pxp_lengths[shard]);
    }
    positions[pxp_ends[2]]=sector;
    memcpy(table,"STBL",4);
    put_le(table+4,0x00ce5101,4);
    put_le(table+8,pxp_ends[2],4);
    put_le(table+12,PXP_GROUPS_AT,4);
    put_le(table+24,PXP_SECTOR,4);
    put_le(table+28,PXP_GROUP_ROWS,4);
    for (unsigned i=0;i<3;++i) put_le(table+36+4*i,pxp_ends[i],4);
    table[64]=generation;
    for (uint32_t clip=PXP_FIRST;clip<=pxp_ends[2];++clip) {
        const uint32_t group=(clip<pxp_ends[2] ? clip : pxp_ends[2]-1)/PXP_GROUP_ROWS;
        const uint32_t first=group*PXP_GROUP_ROWS, base=first>=PXP_FIRST ? positions[first] : 0;
        put_le(table+PXP_GROUPS_AT+4*group,base,4);
        put_le(table+PXP_ROWS_AT+6*clip,positions[clip]-base,2);
        table[PXP_ROWS_AT+6*clip+5]=clip==pxp_ends[2] ? 0 : clip==pxp_ends[0] ? 0x42 : 2;
    }
    pxp_lengths[3]=PXP_TABLE_BYTES;
    if (!main_only) pxp_write(dir,pxp_names[3],table,PXP_TABLE_BYTES,PXP_TABLE_BYTES);
    free(table);
    free(positions);
}
/* Configure and activate as the game boot does, capturing the engine log. */
static void pxp_boot(const char *version) {
    fflush(stdout);
    fflush(stderr);
    int saved_out=dup(1), saved_err=dup(2);
    int log=open("commentary.log",O_WRONLY|O_CREAT|O_TRUNC,0644);
    assert(saved_out>=0 && saved_err>=0 && log>=0 && dup2(log,1)>=0 && dup2(log,2)>=0);
    runtime_file_configure("game","user");
    runtime_file_activate_commentary("CUSA43942",version);
    fflush(stdout);
    fflush(stderr);
    assert(dup2(saved_out,1)>=0 && dup2(saved_err,2)>=0);
    assert(!close(log) && !close(saved_out) && !close(saved_err));
    FILE *f=fopen("commentary.log","rb");
    assert(f);
    size_t n=fread(pxp_log,1,sizeof(pxp_log)-1,f);
    assert(!fclose(f));
    pxp_log[n]=0;
}
static void expect_pxp(int active,const char *line) {
    unsigned char header[33]={0};
    int fd=(int)do_open("/app0/PS4/AUDIO/PXP.SKX",0,0);
    assert(fd>=3 && do_read(fd,header,sizeof(header))==(int64_t)sizeof(header) && !do_close(fd));
    static const unsigned char selector[]={0xfe,0x71,0x05,0xf0};
    if (commentary_active!=active || header[32]!=(active ? 2 : 1) ||
        commentary_selected(selector)!=active || commentary_clip_blocks(PXP_FIRST)!=(uint32_t)active ||
        (line ? !strstr(pxp_log,line) : strstr(pxp_log,"Commentary:")!=NULL)) {
        fprintf(stderr,"Unexpected commentary state (want %s, %s):\n%s",active ? "active" : "stock",
                line ? line : "no commentary line",pxp_log);
        exit(1);
    }
    for (const char *p=strstr(pxp_log,"Commentary:");p;p=strstr(p+1,"Commentary:"))
        printf("  %.*s\n",(int)strcspn(p,"\r\n"),p);
}
static void pxp_descriptor(unsigned mask) {
    char text[256];
    snprintf(text,sizeof(text),"BBPXP1\tCUSA43942\t01.00\t00ce5101\nFILES\t%u\t%llu\t%llu\t%llu\t%llu\n"
             "CLIP\t%d\t%d\t%d\t1\n",mask,(unsigned long long)pxp_lengths[0],(unsigned long long)pxp_lengths[1],
             (unsigned long long)pxp_lengths[2],(unsigned long long)pxp_lengths[3],
             PXP_FIRST,PXP_SECTOR,PXP_SECTOR+PXP_XVAG_BYTES);
    write_file("mods/Pilot/pxp.txt",text);
}
/* The second descriptor generation adds a mandatory interpolation line before FILES. */
static void pxp_descriptor2(unsigned mask,const char *interp) {
    char text[256];
    snprintf(text,sizeof(text),"BBPXP2\tCUSA43942\t01.00\t00ce5101\nINTERP\t%s\nFILES\t%u\t%llu\t%llu\t%llu\t%llu\n"
             "CLIP\t%d\t%d\t%d\t1\n",interp,mask,(unsigned long long)pxp_lengths[0],
             (unsigned long long)pxp_lengths[1],(unsigned long long)pxp_lengths[2],
             (unsigned long long)pxp_lengths[3],PXP_FIRST,PXP_SECTOR,PXP_SECTOR+PXP_XVAG_BYTES);
    write_file("mods/Pilot/pxp.txt",text);
}
static void expect_pxp_generation(const char *guest,size_t offset,unsigned char generation) {
    unsigned char header[64]={0};
    int fd=(int)do_open(guest,0,0);
    assert(fd>=3 && do_read(fd,header,sizeof(header))==(int64_t)sizeof(header) && !do_close(fd));
    if (header[offset]!=generation) {
        fprintf(stderr,"Unexpected %s byte %zu: got %u, want %u\n",guest,offset,header[offset],generation);
        exit(1);
    }
}
static void pxp_manifest_new(void) {
    write_file("mods/pilot.manifest","BBMODS1\n"
               "F\tPS4/AUDIO/PXP.commentary\tPilot/pxp.txt\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP.SKX\tPilot/PXP.SKX\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP1.SKX\tPilot/PXP1.SKX\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP2.SKX\tPilot/PXP2.SKX\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP.TBL\tPilot/PXP.TBL\n");
}
static void pxp_manifest_old(void) {
    write_file("mods/pilot.manifest","BBMODS1\n"
               "F\tPS4/AUDIO/PXP.commentary\tPilot/pxp.txt\n"
               "F\tPS4/AUDIO/PXP.SKX\tPilot/PXP.SKX\n");
}
static void pxp_manifest_de_only(void) {
    write_file("mods/pilot.manifest","BBMODS1\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP.SKX\tPilot/PXP.SKX\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP1.SKX\tPilot/PXP1.SKX\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP2.SKX\tPilot/PXP2.SKX\n"
               "F\tPS4/AUDIO/PXP.commentary.d/PXP.TBL\tPilot/PXP.TBL\n");
}
static void pxp_manifest_generic(void) {
    write_file("mods/pilot.manifest","BBMODS1\n"
               "F\tPS4/AUDIO/PXP.SKX\tPilot/PXP.SKX\n");
}
static void commentary_pack_tests(void) {
    assert(!mkdir("game/PS4",0755) && !mkdir("game/PS4/AUDIO",0755) && !mkdir("mods/Pilot",0755));
    pxp_bank("game/PS4/AUDIO",1,0);
    pxp_bank("mods/Pilot",2,0);
    pxp_descriptor(15);
    pxp_manifest_new();
    set_env("BB_COMMENTARY_CODEC",NULL);

    set_env("BB_MODS_MANIFEST",NULL);
    pxp_boot("01.00");
    expect_pxp(0,NULL);
    puts("Commentary pack: no overlay keeps stock commentary: PASS");

    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp(1,"Commentary: BBPXP1 replacement commentary active (1 clips, linear)");
    expect_pxp_generation("/app0/PS4/AUDIO/PXP1.SKX",31,2);
    puts("Commentary pack: new-layout descriptor turns the pack on, PXP1 serves .d/ bytes: PASS");

    /* Second descriptor generation: sinc on, and linear still selectable. */
    pxp_descriptor2(15,"1");
    pxp_boot("01.00");
    expect_pxp(1,"Commentary: BBPXP1 replacement commentary active (1 clips, sinc)");
    if (commentary_interp_mode()!=COMMENTARY_INTERP_SINC) {
        fprintf(stderr,"Unexpected interpolation mode %d\n",commentary_interp_mode());
        exit(1);
    }
    pxp_descriptor2(15,"0");
    pxp_boot("01.00");
    expect_pxp(1,"Commentary: BBPXP1 replacement commentary active (1 clips, linear)");
    if (commentary_interp_mode()!=COMMENTARY_INTERP_LINEAR) {
        fprintf(stderr,"Unexpected interpolation mode %d\n",commentary_interp_mode());
        exit(1);
    }
    pxp_descriptor2(15,"2");
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: rejected PXP overlay group (descriptor); using stock files");
    char text[256];
    snprintf(text,sizeof(text),"BBPXP2\tCUSA43942\t01.00\t00ce5101\nFILES\t15\t%llu\t%llu\t%llu\t%llu\n"
             "CLIP\t%d\t%d\t%d\t1\n",(unsigned long long)pxp_lengths[0],(unsigned long long)pxp_lengths[1],
             (unsigned long long)pxp_lengths[2],(unsigned long long)pxp_lengths[3],
             PXP_FIRST,PXP_SECTOR,PXP_SECTOR+PXP_XVAG_BYTES);
    write_file("mods/Pilot/pxp.txt",text);
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: rejected PXP overlay group (descriptor); using stock files");
    pxp_descriptor(15);
    pxp_boot("01.00");
    expect_pxp(1,"Commentary: BBPXP1 replacement commentary active (1 clips, linear)");
    puts("Commentary pack: BBPXP2 selects sinc or linear, an unknown INTERP is rejected: PASS");

    set_env("BB_COMMENTARY_CODEC","1");
    pxp_boot("01.00");
    expect_pxp(1,"Commentary: BBPXP1 replacement commentary active (1 clips, linear)");
    expect_pxp_generation("/app0/PS4/AUDIO/PXP1.SKX",31,2);
    set_env("BB_COMMENTARY_CODEC","0");
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: PXP overlay group disabled by BB_COMMENTARY_CODEC=0; using stock files");
    expect_pxp_generation("/app0/PS4/AUDIO/PXP1.SKX",31,1);
    puts("Commentary pack: BB_COMMENTARY_CODEC=1 keeps it on, =0 keeps stock: PASS");

    set_env("BB_COMMENTARY_CODEC",NULL);
    pxp_boot("01.21");
    expect_pxp(0,"Commentary: rejected PXP overlay group (version: game CUSA43942 01.21, "
                 "the pack is for CUSA43942 01.00); using stock files");
    puts("Commentary pack: new layout on game 01.21 is rejected, stock commentary: PASS");

    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    pxp_manifest_old();
    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: old commentary pack layout; using stock files");
    expect_pxp_generation("/app0/PS4/AUDIO/PXP.SKX",32,1);
    puts("Commentary pack: old layout with descriptor rejected, stock served: PASS");

    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    pxp_manifest_de_only();
    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp(0,NULL);
    expect_pxp_generation("/app0/PS4/AUDIO/PXP1.SKX",31,1);
    puts("Commentary pack: .d/ files with no descriptor are ignored, stock commentary: PASS");

    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    pxp_manifest_generic();
    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp_generation("/app0/PS4/AUDIO/PXP.SKX",32,2);
    puts("Commentary pack: generic PXP.SKX overlay without a descriptor: PASS");

    /* Back to the new layout, then release the pinned generation before editing. */
    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    pxp_manifest_new();
    FILE *f=fopen("mods/Pilot/PXP.SKX","ab");
    assert(f && fputc(0,f)==0 && !fclose(f));
    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: rejected PXP overlay group (size); using stock files");
    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    pxp_bank("mods/Pilot",2,0);
    f=fopen("mods/Pilot/PXP.SKX","r+b");
    assert(f && fputc('X',f)=='X' && !fclose(f));
    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: rejected PXP overlay group (identity); using stock files");
    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    pxp_bank("mods/Pilot",2,0);
    pxp_descriptor(15);
    FILE *descriptor=fopen("mods/Pilot/pxp.txt","r+b");
    assert(descriptor && !fseek(descriptor,20,SEEK_SET) && fputs("21",descriptor)>=0 && !fclose(descriptor));
    set_env("BB_MODS_MANIFEST","mods/pilot.manifest");
    pxp_boot("01.00");
    expect_pxp(0,"Commentary: rejected PXP overlay group (pack version); using stock files");
    pxp_descriptor(15);
    pxp_boot("01.00");
    expect_pxp(1,"Commentary: BBPXP1 replacement commentary active (1 clips, linear)");
    expect_pxp_generation("/app0/PS4/AUDIO/PXP1.SKX",31,2);
    set_env("BB_MODS_MANIFEST",NULL);
    runtime_file_configure("game","user");
    puts("Commentary pack: size, identity and pack-version mismatches are rejected, stock commentary: PASS");
}

/* Capture the engine log while configuring a manifest. */
static void configure_capture(const char *records,char *text,size_t size) {
    write_file("mods/.manifest",records);
#ifdef _WIN32
    assert(!_putenv("BB_MODS_MANIFEST=mods/.manifest"));
#else
    assert(!setenv("BB_MODS_MANIFEST","mods/.manifest",1));
#endif
    fflush(stdout);
    fflush(stderr);
    int saved_out=dup(1), saved_err=dup(2);
    int log=open("mods-configure.log",O_WRONLY|O_CREAT|O_TRUNC,0644);
    assert(saved_out>=0 && saved_err>=0 && log>=0 && dup2(log,1)>=0 && dup2(log,2)>=0);
    runtime_file_configure("game","user");
    fflush(stdout);
    fflush(stderr);
    assert(dup2(saved_out,1)>=0 && dup2(saved_err,2)>=0);
    assert(!close(log) && !close(saved_out) && !close(saved_err));
    FILE *f=fopen("mods-configure.log","rb");
    assert(f);
    size_t n=fread(text,1,size-1,f);
    assert(!fclose(f));
    text[n]=0;
}
#ifdef _WIN32
/* Junctions need no privilege; a native symlink usually does. */
static int make_link(const char *link,const char *target) {
    char link_abs[1024], target_abs[1024];
    if (!_fullpath(link_abs,link,sizeof(link_abs)) || !_fullpath(target_abs,target,sizeof(target_abs)))
        return 0;
    char command[2200];
    snprintf(command,sizeof(command),"cmd /c mklink /J \"%s\" \"%s\" >nul 2>&1",link_abs,target_abs);
    if (system(command)) return 0;
    DWORD attributes=GetFileAttributesA(link_abs);
    return attributes!=INVALID_FILE_ATTRIBUTES && (attributes&FILE_ATTRIBUTE_REPARSE_POINT)!=0;
}
#else
static int make_link(const char *link,const char *target) {
    char cwd[PATH_MAX], target_abs[1024];
    if (!getcwd(cwd,sizeof(cwd))) return 0;
    snprintf(target_abs,sizeof(target_abs),"%s/%s",cwd,target);
    return !symlink(target_abs,link);
}
#endif
/* A folder-backed F record merges into the guest path like an R directory
 * redirect: pack files win, missing children come from stock, listings are
 * the union, and later records still take precedence. */
static void folder_source_tests(void) {
    assert(!mkdir("game/heads",0755));
    write_file("game/heads/A","stock A");
    write_file("game/heads/B","stock B");
    assert(!mkdir("mods/Pack/heads",0755) && !mkdir("mods/Pack/heads/newsub",0755));
    write_file("mods/Pack/heads/A","pack A");
    write_file("mods/Pack/heads/newsub/C","new C");
    manifest("BBMODS1\nF\theads\tPack/heads\n");
    expect_file("heads/A","pack A");
    puts("Folder source: pack file served at the guest path: PASS");
    expect_file("heads/B","stock B");
    puts("Folder source: child missing from the pack folder falls back to stock: PASS");
    expect_file("heads/newsub/C","new C");
    puts("Folder source: child absent from stock is served from the pack folder: PASS");
    expect_directory("heads",(const char *[]){"A","B","newsub"},(const unsigned char[]){8,8,4},3);
    expect_directory("heads/newsub",(const char *[]){"C"},(const unsigned char[]){8},1);
    puts("Folder source: listing is the union of stock and pack, no duplicates: PASS");

    write_file("mods/Pack/heads/D","from folder");
    write_file("mods/Pack/later","from later file");
    write_file("mods/Pack/earlier","from earlier file");
    manifest("BBMODS1\nF\theads\tPack/heads\nF\theads/D\tPack/later\n");
    expect_file("heads/D","from later file");
    expect_directory("heads",(const char *[]){"A","B","D","newsub"},(const unsigned char[]){8,8,8,4},4);
    manifest("BBMODS1\nF\theads/D\tPack/earlier\nF\theads\tPack/heads\n");
    expect_file("heads/D","from folder");
    puts("Folder source: record order keeps later entries winning: PASS");

    assert(!mkdir("mods/Elsewhere",0755));
    write_file("mods/Elsewhere/secret","escape");
    if (make_link("mods/Pack/heads/linkdir","mods/Elsewhere")) {
        manifest("BBMODS1\nF\theads\tPack/heads\n");
        assert(do_open("heads/linkdir/secret",0,0)==-EACCES);
        GuestStat linkstat;
        assert(do_stat("heads/linkdir",&linkstat)==-EACCES);
        expect_directory("heads",(const char *[]){"A","B","D","newsub"},(const unsigned char[]){8,8,8,4},4);
        puts("Folder source: a link inside the pack folder is not served: PASS");
    } else
        puts("Folder source: link-inside-pack test skipped (fixture could not create a link)");

    assert(!mkdir("game/missingdir",0755));
    write_file("game/missingdir/child","stock under missing");
    char log[4096];
    configure_capture("BBMODS1\nF\tmissingdir\tPack/absent-dir\n",log,sizeof(log));
    assert(strstr(log,"Mods: loaded 1 overlay entries"));
    assert(strstr(log,"Mods: missing source Pack/absent-dir for missingdir; falling back to stock"));
    expect_file("missingdir/child","stock under missing");
    expect_directory("missingdir",(const char *[]){"child"},(const unsigned char[]){8},1);
    puts("Folder source: a missing folder source logs the fallback, manifest loads, stock served: PASS");

    manifest("BBMODS1\nF\theads\tPack/heads\nF\theads/E\t.Pack/heads\n");
    expect_file("heads/A","stock A");
    expect_file("base","original");
    puts("Folder source: a source starting with a dot is still rejected: PASS");

    const int files[]={4095,4096};
    for (size_t i=0;i<sizeof(files)/sizeof(*files);++i) {
        size_t capacity=(size_t)(1+files[i])*32+64;
        char *records=malloc(capacity);
        assert(records);
        size_t used=(size_t)snprintf(records,capacity,"BBMODS1\nF\theads\tPack/heads\n");
        for (int n=0;n<files[i];++n)
            used+=(size_t)snprintf(records+used,capacity-used,"F\tf%d\tPack/text\n",n);
        configure_capture(records,log,sizeof(log));
        free(records);
        if (files[i]==4095) {
            assert(strstr(log,"Mods: loaded 4096 overlay entries") && !strstr(log,"rejected invalid"));
            expect_file("heads/A","pack A");
        } else {
            assert(strstr(log,"Mods: rejected invalid overlay manifest") && !strstr(log,"loaded"));
            expect_file("heads/A","stock A");
            expect_file("base","original");
        }
    }
    puts("Folder source: 4,096 records load, 4,097 are rejected: PASS");
}

int main(int argc,char **argv) {
    assert(argc==2 && !chdir(argv[1]));
    assert(!mkdir("game",0755) && !mkdir("game/OLD",0755) && !mkdir("game/Cuba",0755));
    assert(!mkdir("game/OLD/deep",0755) && !mkdir("game/Cuba/deep",0755));
    assert(!mkdir("mods",0755) && !mkdir("mods/Pack",0755));
    write_file("game/base","original");
    write_file("game/OLD/home","old");
    write_file("game/OLD/stock","stock only");
    write_file("game/OLD/deep/stock","nested stock");
    write_file("game/Cuba/deep/redirect","nested redirect");
    write_file("game/Cuba/Home","cuba");
    write_file("game/Cuba/away","cuba away");
    write_file("mods/Pack/text","translated");
    write_file("mods/Pack/art","new");
    write_file("outside","private");
    stock_filesystem();
    expect_file("/app0/base","original");
    assert(do_open("alias",0,0)==-ENOENT);
    expect_directory("old",(const char *[]){"home","stock","deep"},(const unsigned char[]){8,8,4},3);
    puts("Stock with BB_MODS_MANIFEST unset: PASS");
    manifest("BBMODS1\n"
             "F\tbase\tPack/text\n"
             "R\tbase\tCuba/away\n"
             "R\tOLD\tCuba\n"
             "F\told/HOME\tPack/art\n"
             "R\tvirtual/file\tCuba/Home\n"
             "R\talias\tbase\n");
    expect_file("/app0/base","cuba away");
    expect_file("/hostapp/Old/home","new");
    expect_file("./old//away","cuba away");
    expect_file("/app0/OLD/STOCK","stock only");
    expect_file("/app0/old/deep/stock","nested stock");
    expect_file("/app0/old/deep/redirect","nested redirect");
    expect_file("virtual/FILE","cuba");
    expect_file("/app0/alias","original");
    assert(!do_access("/hostapp/old/stock",4));
    expect_directory("/app0/OLD",(const char *[]){"home","away","stock","deep"},
                     (const unsigned char[]){8,8,8,4},4);
    expect_directory("old/deep",(const char *[]){"redirect","stock"},(const unsigned char[]){8,8},2);
    expect_directory("virtual",(const char *[]){"file"},(const unsigned char[]){8},1);
    expect_directory("/app0",(const char *[]){"base","OLD","Cuba","virtual","alias"},
                     (const unsigned char[]){8,4,4,4,8},5);
    assert(do_open("old/home",2,0)==-EROFS);
    assert(do_open("virtual/file",0x400,0)==-EROFS);
    assert(do_truncate("base",0)==-EROFS);
    assert(path_op("old/home",2,0)==-EROFS);
    assert(do_rename("alias","/data/moved")==-EROFS);
    assert(do_access("alias",2)==-EROFS);
    int save=(int)do_open("/data/alias",0x202,0644);
    assert(save>=3 && do_write(save,"save",4)==4 && !do_close(save));
    expect_file("/data/alias","save");
    manifest("BBMODS1\nF\told/home\tPack/art\nR\tOLD\tCuba\n");
    expect_file("/app0/old/home","cuba");
    expect_directory("old",(const char *[]){"home","away","stock","deep"},
                     (const unsigned char[]){8,8,8,4},4);
    puts("Valid manifest replacement, redirect and merged listings: PASS");
    manifest("BBMODS1\nR\tOLD\tCuba\nF\told/home\tPack/missing\n"
             "F\tbase\tPack/text\nR\told/stock\tmissing-base-source\n"
             "F\told/deep/redirect\tPack/missing\n");
    expect_file("old/home","old");
    expect_file("old/stock","stock only");
    expect_file("old/away","cuba away");
    expect_file("base","translated");
    expect_directory("old",(const char *[]){"home","away","stock","deep"},
                     (const unsigned char[]){8,8,8,4},4);
    assert(do_open("old/deep/redirect",0,0)==-ENOENT);
    expect_directory("old/deep",(const char *[]){"stock"},(const unsigned char[]){8},1);
    write_file("mods/Pack/vanishing","replacement");
    write_file("game/Cuba/vanishing","redirected");
    manifest("BBMODS1\nF\tbase\tPack/vanishing\nR\told/home\tCuba/vanishing\n"
             "F\told/stock\tPack/text\n");
    expect_file("base","replacement");
    expect_file("old/home","redirected");
    assert(!unlink("mods/Pack/vanishing") && !unlink("game/Cuba/vanishing"));
    expect_file("base","original");
    expect_file("old/home","old");
    expect_file("old/stock","translated");
    manifest("BBMODS1\nF\tbase/child\tPack/absent\nF\tabsent/child\tPack/absent\n"
             "F\tabsent/second\tPack/absent\n");
    expect_file("base","original");
    assert(do_open("absent",0x20000,0)==-ENOENT);
    expect_directory("/app0",(const char *[]){"base","OLD","Cuba"},(const unsigned char[]){8,4,4},3);
    write_file("mods/Pack/leaf","layout");
    manifest("BBMODS1\nF\tbase/child\tPack/leaf\nF\tabsent/child\tPack/leaf\n");
    expect_directory("base",(const char *[]){"child"},(const unsigned char[]){8},1);
    expect_directory("absent",(const char *[]){"child"},(const unsigned char[]){8},1);
    assert(!unlink("mods/Pack/leaf"));
    expect_file("base","original");
    assert(do_open("absent",0x20000,0)==-ENOENT);
    puts("Individually missing sources before and during play: PASS");
    manifest("BBMODS0\nF\tbase\tPack/text\n");
    expect_file("base","original");
    const char *bad[]={
        "R\talias\t../outside\n", "R\talias\t/data/alias\n", "F\talias\tPack/../../outside\n",
        "F\t../alias\tPack/art\n", "R\talias\tCuba\\..\\outside\n", "R\talias\tC:outside\n",
        "R\talias\tCuba/NUL.txt\n", "R\talias\tCuba/.. /outside\n",
        "F\talias\tPack/\xc0\xaf\n"
    };
    for (size_t i=0;i<sizeof(bad)/sizeof(*bad);++i) {
        char buf[256];
        snprintf(buf,sizeof(buf),"BBMODS1\nF\tbase\tPack/text\n%s",bad[i]);
        manifest(buf);
        expect_file("base","original");
        assert(do_open("alias",0,0)==-ENOENT);
    }
    puts("Malformed records and stale header use stock: PASS");
#ifndef _WIN32
    assert(!symlink("../../outside","mods/Pack/escape"));
    manifest("BBMODS1\nF\tbase\tPack/escape\n");
    expect_file("base","original");
    assert(!symlink("../../outside","game/Cuba/escape"));
    manifest("BBMODS1\nR\told\tCuba\n");
    assert(do_open("old/escape",0,0)==-EACCES);
#endif
    manifest("BBMODS1\nF\told\tPack/art\nF\tOLD/home\tPack/text\n");
    expect_file("old/home","translated");
    expect_directory("old",(const char *[]){"home"},(const unsigned char[]){8},1);
    assert(do_open("old/away",0,0)==-ENOENT);

    assert(!mkdir("game/OLD/type",0755));
    write_file("game/OLD/type/nested","stock nested");
    write_file("game/Cuba/type","redirect file");
    manifest("BBMODS1\nR\tOLD\tCuba\n");
    expect_file("old/type","redirect file");
    assert(do_open("old/type/nested",0,0)==-ENOTDIR);
    expect_directory("old",(const char *[]){"home","away","deep","stock","type"},
                     (const unsigned char[]){8,8,4,8,8},5);
    manifest("BBMODS1\nR\tOLD\tCuba\nR\told/type\tCuba/deep\n");
    expect_directory("old/type",(const char *[]){"nested","redirect"},(const unsigned char[]){8,8},2);

    assert(!mkdir("game/vanishing",0755));
    write_file("game/vanishing/entry","captured entry");
    manifest("BBMODS1\nR\tbase\tvanishing\n");
    int captured=(int)do_open("base",0x20000,0);
    assert(captured>=3 && !rename("game/vanishing","game/moved-dir"));
    expect_file("base","original");
    GuestStat snapshot;
    char entries[1024];
    assert(!do_fstat(captured,&snapshot) && (snapshot.mode&0170000)==0040000);
    assert(do_getdents(captured,entries,sizeof(entries),NULL)>0 && !do_close(captured));
#ifndef _WIN32
    expect_long_stock_suffix_fallback();
#endif
    commentary_pack_tests();
    folder_source_tests();
    puts("Guest mod files: replacement, file and folder redirects, order, case, merged and virtual directories, read-only assets, writable saves, escape refusal PASS");
}
