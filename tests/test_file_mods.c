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
    puts("Guest mod files: replacement, file and folder redirects, order, case, merged and virtual directories, read-only assets, writable saves, escape refusal PASS");
}
