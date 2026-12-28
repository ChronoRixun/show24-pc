/* Guest file system: PS4 mount points mapped onto host directories.
 *   /app0, /hostapp  -> game package root (read-only by convention)
 *   /temp0, /download0, /data, and mounts added by SaveData -> user directory
 * Guest descriptors are small integers in our own table; stdio 0-2 pass through.
 * Paths containing ".." components are rejected rather than normalized. */
#define _GNU_SOURCE
#include "runtime.h"
#include "dir_list.h"
#include <stdatomic.h>
#include "host_path.h"
#include "save_replace.h"
#include "runtime_commentary.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <unistd.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <windows.h>
/* 64-bit sizes and times; directories are never opened as CRT descriptors. */
typedef struct _stat64 HostStat;
#define host_stat(path,s) _stat64(path,s)
#define host_fstat(fd,s) _fstat64(fd,s)
#define host_lseek _lseeki64
#define O_DIRECTORY 0x40000000 /* bbport marker, removed before _open */
#else
typedef struct stat HostStat;
#define host_stat(path,s) stat(path,s)
#define host_fstat(fd,s) fstat(fd,s)
#define host_lseek lseek
#endif
#define ERR(n) ((int32_t)(UINT32_C(0x80020000)|(n)))
#define MAX_FILES 1024
/* 6 fixed mounts (/app0, /hostapp, /temp0, /download0, /download1, /data) + one per save-data slot (16), with room to spare */
#define MAX_MOUNTS 32

typedef struct { int64_t sec, nsec; } GuestTimespec;
typedef struct {
    uint32_t dev, ino;
    uint16_t mode, nlink;
    uint32_t uid, gid, rdev;
    GuestTimespec atime, mtime, ctime;
    int64_t size, blocks;
    uint32_t blksize, flags, gen;
    int32_t lspare;
    GuestTimespec birthtime;
} GuestStat;
_Static_assert(sizeof(GuestStat)==120,"FreeBSD stat layout");

typedef struct {
    char *names;
    size_t count, *offsets, capacity, bytes, name_capacity;
    unsigned char *types;
    int synthetic;
    int has_redirect_stat;
    GuestStat redirect_stat;
} Listing;
typedef struct { int used, host; Listing *dir; size_t position; char path[512]; int commentary, trace_shard; int in_save, emptied, not_read, writes, failed; SaveReplace *replace;
    /* gap: 1 + the place from where a failed read of a save is still missing; 0: nothing is; -1: it was, and the game has left the save since.
     * gap_size: how long the file was then. */
    int64_t seen; /* really read from its beginning up to here, without a gap */
    int64_t gap, gap_size; } File; /* replace: written beside the old file (save_replace.h); failed: a part of it is missing; writes: guarded and open for writing; not_read: a read of it failed; in_save: a file of a save, or a guarded plain file: decided once, when it is opened */
typedef struct { char guest[64]; char host[512]; } Mount;
static File files[MAX_FILES];
static Mount mounts[MAX_MOUNTS];
static size_t mount_count, opens, reads, writes, missing;
static uint64_t bytes_read;
static pthread_mutex_t lock=PTHREAD_MUTEX_INITIALIZER;

int runtime_file_mount(const char *guest,const char *host) {
    pthread_mutex_lock(&lock);
    for (size_t i=0;i<mount_count;++i) if (!strcmp(mounts[i].guest,guest)) {
        snprintf(mounts[i].host,sizeof(mounts[i].host),"%s",host);
        pthread_mutex_unlock(&lock); return 0;
    }
    if (mount_count==MAX_MOUNTS || strlen(guest)>=64 || strlen(host)>=512) { pthread_mutex_unlock(&lock); return -1; }
    snprintf(mounts[mount_count].guest,64,"%s",guest);
    snprintf(mounts[mount_count].host,512,"%s",host);
    ++mount_count;
    pthread_mutex_unlock(&lock);
    return 0;
}
/* The game leaves a save with files still open. One being written is not complete, and any other would stand in the way
 * of the next save: Windows replaces no file that somebody has open. */
static int drop_open(const char *guest) {
    int unfinished=0;
    const size_t n=strlen(guest);
    for (int fd=3;fd<MAX_FILES;++fd) {
        pthread_mutex_lock(&lock);
        File *f=&files[fd];
        const int h=f->used && !strncmp(f->path,guest,n) && f->path[n]=='/' ? f->host : -1;
        SaveReplace *replace=f->replace;
        if (h>=0) { f->replace=NULL; f->host=-1; } /* the number stays taken until the game closes it */
        pthread_mutex_unlock(&lock);
        if (h<0) continue;
        /* The game closes a file as soon as all of it is written: one still open is empty, half written or failed. */
        if (replace) { save_replace_end(replace,h,1); ++unfinished; } else close(h);
        printf("Runtime: a file in %s was still open when the game closed the save%s\n",guest,replace ? "; the old one stays" : "");
    }
    return unfinished;
}
void runtime_file_saves_finish(void) { save_waiting_finish(0); }
int runtime_file_save_waits(const char *path) { return save_waiting_new(path); }
int runtime_file_unmount(const char *guest) {
    const int unfinished=drop_open(guest);
    save_waiting_finish(0);
    pthread_mutex_lock(&lock);
    for (size_t i=0;i<mount_count;++i) if (!strcmp(mounts[i].guest,guest)) {
        mounts[i]=mounts[--mount_count]; break;
    }
    pthread_mutex_unlock(&lock);
    return unfinished;
}
#include "account_files.h"
static char user_root[512]="user";
const char *runtime_file_user_dir(void) { return user_root; }
static void configure_mods(const char *app0);
void runtime_file_configure(const char *app0,const char *user) {
    char path[600];
    snprintf(user_root,sizeof(user_root),"%s",user);
    runtime_file_mount("/app0",app0);
    runtime_file_mount("/hostapp",app0);
    configure_mods(app0);
    /* download1: MLB The Show 24 keeps its music archive there (SOTSMusicArchive). */
    const char *writable[]={"temp0","download0","download1","data"};
    mkdir(user,0755);
    for (int i=0;i<4;++i) {
        snprintf(path,sizeof(path),"%s/%s",user,writable[i]);
        mkdir(path,0755);
        char guest[32]; snprintf(guest,sizeof(guest),"/%s",writable[i]);
        runtime_file_mount(guest,path);
    }
    snprintf(path,sizeof(path),"%s/download0",user);
    account_files_configure(user,path);
}
#ifndef _WIN32
/* The caller has already terminated the component at its next slash. */
static int match_case_component(char *path,char *component) {
    char saved=component[-1];
    component[-1]=0;
    DIR *d=opendir(component-1==path ? "/" : path);
    component[-1]=saved;
    if (!d) return 0;
    size_t length=strlen(component);
    int found=0;
    struct dirent *entry;
    while ((entry=readdir(d))) {
        if (strlen(entry->d_name)!=length || strcasecmp(entry->d_name,component)) continue;
        memcpy(component,entry->d_name,length);
        found=1;
        break;
    }
    closedir(d);
    return found;
}
/* PS4 (and Windows) paths ignore case, Linux's do not: the game asks for
 * cubemap/train-wreck-a/Train_Wreck_a_07.dds, the dump has train_wreck_a_07.dds. Only when the
 * exact path is missing, each missing component below the mount (path+root) is matched without
 * case against its directory. ASCII case folding keeps the length, so the name is fixed in place. */
static void fix_case(char *path,size_t root) {
    struct stat s;
    if (!stat(path,&s)) return;
    char *p=path+root;
    while (*p=='/') ++p;
    while (*p) {
        char *end=strchr(p,'/');
        if (end) *end=0;
        if (stat(path,&s) && !match_case_component(path,p)) {
            if (end) *end='/';
            return;
        }
        if (!end) return;
        *end='/'; p=end+1;
    }
}
#endif
/* Resolve a guest path to a host path; returns 0 or a host errno. */
static int translate(const char *guest,char *out,size_t size) {
    if (!guest || !*guest) return ENOENT;
    char buffer[1024];
    if (guest[0]!='/') snprintf(buffer,sizeof(buffer),"/app0/%s",guest);
    else snprintf(buffer,sizeof(buffer),"%s",guest);
    for (const char *p=buffer;(p=strstr(p,".."));p+=2)
        if ((p==buffer || p[-1]=='/') && (p[2]==0 || p[2]=='/')) return EACCES;
    account_redirect(buffer,sizeof(buffer));
    pthread_mutex_lock(&lock);
    size_t best=0; const Mount *m=NULL;
    for (size_t i=0;i<mount_count;++i) {
        size_t n=strlen(mounts[i].guest);
        if (!strncmp(buffer,mounts[i].guest,n) && (buffer[n]=='/' || !buffer[n]) && n>best) { best=n; m=&mounts[i]; }
    }
    int result=0;
    size_t root=0;
    if (!m) result=ENOENT;
    else if ((size_t)snprintf(out,size,"%s%s",m->host,buffer+best)>=size) result=ENAMETOOLONG;
    else root=strlen(m->host);
    pthread_mutex_unlock(&lock);
    if (result==ENOENT) fprintf(stderr,"Runtime: no mount for guest path %s\n",guest);
#ifndef _WIN32
    if (!result) fix_case(out,root);
#else
    (void)root;
#endif
    return result;
}
static int host_flags(int flags) {
    int r;
    switch (flags&3) { case 0: r=O_RDONLY; break; case 1: r=O_WRONLY; break; default: r=O_RDWR; }
    if (flags&0x4) r|=O_NONBLOCK;
    if (flags&0x8) r|=O_APPEND;
    if (flags&0x80) r|=O_SYNC;
    if (flags&0x200) r|=O_CREAT;
    if (flags&0x400) r|=O_TRUNC;
    if (flags&0x800) r|=O_EXCL;
    if (flags&0x20000) r|=O_DIRECTORY;
#ifdef _WIN32
    r|=O_BINARY;
#endif
    return r|O_CLOEXEC;
}
static void free_listing(Listing *l) { if (l) { free(l->names); free(l->offsets); free(l->types); free(l); } }
static void listing_add(Listing *l,const char *name,size_t length,unsigned char type) {
    if (l->count==l->capacity) {
        l->capacity=l->capacity ? l->capacity*2 : 64;
        l->offsets=realloc(l->offsets,l->capacity*sizeof(*l->offsets));
        l->types=realloc(l->types,l->capacity);
    }
    size_t needed=l->bytes+length+1;
    if (needed>l->name_capacity) {
        l->name_capacity=needed*2;
        l->names=realloc(l->names,l->name_capacity);
    }
    if (!l->offsets || !l->types || !l->names) { fputs("Out of memory listing directory\n",stderr); exit(1); }
    memcpy(l->names+l->bytes,name,length);
    l->names[l->bytes+length]=0;
    l->offsets[l->count]=l->bytes;
    l->types[l->count++]=type;
    l->bytes=needed;
}
static int mod_path_info(const char *path,int *directory);
typedef struct { Listing *listing; const char *path; int redirected; } ListContext;
static int list_entry(void *context,const char *name,unsigned char type) {
    const ListContext *c=context;
    if (c->redirected) {
        char child[1300]; int directory;
        snprintf(child,sizeof(child),"%s/%s",c->path,name);
        if (!strcmp(name,".") || !strcmp(name,"..")) directory=1;
        else if (mod_path_info(child,&directory)) return 0;
        listing_add(c->listing,name,strlen(name),directory ? 4 : 8);
        return 0;
    }
#ifdef _WIN32
    char child[1300]; HostStat entry;
    snprintf(child,sizeof(child),"%s/%s",c->path,name);
    type=host_stat(child,&entry) ? 0 : S_ISDIR(entry.st_mode) ? 4 : S_ISREG(entry.st_mode) ? 8 : 0;
#endif
    listing_add(c->listing,name,strlen(name),type);
    return 0;
}
/* NULL if the folder can't be read to its end: a shortened list would look complete to the game. */
static Listing *list_directory(const char *path,int redirected) {
    Listing *l=calloc(1,sizeof(*l));
    if (!l) return NULL;
    ListContext context={l,path,redirected};
    int error=dir_list(path,list_entry,&context);
    if (!error) return l;
    free_listing(l);
    errno=error;
    return NULL;
}
static void convert_stat(const HostStat *s,GuestStat *g) {
    memset(g,0,sizeof(*g));
    g->dev=(uint32_t)s->st_dev; g->ino=(uint32_t)s->st_ino;
    g->nlink=(uint16_t)s->st_nlink;
    g->size=s->st_size;
#ifdef _WIN32
    /* FreeBSD mode bits: directories rwxr-xr-x, files rw-r--r--. */
    g->mode=(uint16_t)(S_ISDIR(s->st_mode) ? 0040755 : 0100644);
    g->blocks=(s->st_size+511)/512; g->blksize=4096;
    g->atime=(GuestTimespec){s->st_atime,0};
    g->mtime=(GuestTimespec){s->st_mtime,0};
    g->ctime=(GuestTimespec){s->st_ctime,0};
#else
    g->mode=(uint16_t)s->st_mode;
    g->blocks=s->st_blocks; g->blksize=(uint32_t)s->st_blksize;
    g->atime=(GuestTimespec){s->st_atim.tv_sec,s->st_atim.tv_nsec};
    g->mtime=(GuestTimespec){s->st_mtim.tv_sec,s->st_mtim.tv_nsec};
    g->ctime=(GuestTimespec){s->st_ctim.tv_sec,s->st_ctim.tv_nsec};
#endif
    g->birthtime=g->ctime;
}
static File *get(int fd) {
    if (fd<3 || fd>=MAX_FILES || !files[fd].used) return NULL;
    return &files[fd];
}
/* BB_AUDIO_TRACE=1: sound file opens and failed reads (missing game sounds). */
static int audio_trace(void) { static int v=-1; if (v<0) { const char *e=getenv("BB_AUDIO_TRACE"); v=e && (e[0]=='1' || e[0]=='2') ? e[0]-'0' : 0; } return v; }
static File *get(int fd);
/* BB_AUDIO_TRACE=2: every read of a sound bank. */
static void trace_bank_read(int fd, uint64_t size, int64_t offset, int64_t n) {
    if (audio_trace()<2) return;
    File *f=get(fd);
    if (f && (strstr(f->path,".bnk") || strstr(f->path,"config/ps4")))
        printf("Audio trace: read %s fd %d: %llu bytes @%lld -> %lld\n",f->path,fd,(unsigned long long)size,(long long)offset,(long long)n);
}
/* Game mounts (including linked mod overlays) are read-only. Saves use other mounts. */
static int game_path(const char *p) {
    if (!p || !*p) return 0;
    if (*p!='/') return 1;
    return (!strncmp(p,"/app0",5) && (!p[5] || p[5]=='/')) ||
           (!strncmp(p,"/hostapp",8) && (!p[8] || p[8]=='/'));
}
/* Launcher manifests use slash-separated UTF-8 paths and one tab-delimited
 * record per entry. A source is a file or, for a directory-style F record,
 * a folder. Both source roots are chosen by the host, not the pack. */
#define MOD_PATH_LIMIT 480
#define MOD_RULE_LIMIT 4096
enum { MOD_SOURCE_MISSING=-1, MOD_SOURCE_FILE=0, MOD_SOURCE_DIRECTORY=1 };
typedef struct {
    char kind;
    signed char directory;
    unsigned missing_logged;
    size_t length;
    char guest[MOD_PATH_LIMIT+1], source[MOD_PATH_LIMIT+1];
} ModRule;
typedef struct {
    size_t first;
    int active, synthetic, redirected, commentary;
    char relative[1024];
} ModView;
static ModRule *mod_rules;
static size_t mod_count;
static char mod_root[1024], mod_game_root[1024];
static int mod_trace_enabled;
static const char commentary_descriptor[]="PS4/AUDIO/PXP.commentary";
static const char *const commentary_names[COMMENTARY_FILES]={
    "PS4/AUDIO/PXP.SKX","PS4/AUDIO/PXP1.SKX","PS4/AUDIO/PXP2.SKX","PS4/AUDIO/PXP.TBL"
};
/* The pack's banks sit under a directory of their own, so an engine without the
 * codec treats the whole group as unknown files instead of patched audio. */
static const char *const commentary_banks[COMMENTARY_FILES]={
    "PS4/AUDIO/PXP.commentary.d/PXP.SKX","PS4/AUDIO/PXP.commentary.d/PXP1.SKX",
    "PS4/AUDIO/PXP.commentary.d/PXP2.SKX","PS4/AUDIO/PXP.commentary.d/PXP.TBL"
};
typedef struct { int fd; HostStat info; char path[1024]; } CommentaryFile;
static CommentaryFile commentary_files[COMMENTARY_FILES];
static int commentary_attempted, commentary_active;

static void commentary_file_clear(void) {
    if (commentary_active)
        for (unsigned i=0;i<COMMENTARY_FILES;++i) close(commentary_files[i].fd);
    commentary_attempted=commentary_active=0;
    commentary_pack_clear();
}

static int mod_utf8_valid(const char *text) {
    const unsigned char *p=(const unsigned char *)text;
    while (*p) {
        unsigned char lead=*p++;
        if (lead<0x80) continue;
        if (lead<0xc2 || lead>0xf4) return 0;
        if ((lead==0xe0 && *p<0xa0) || (lead==0xed && *p>=0xa0) ||
            (lead==0xf0 && *p<0x90) || (lead==0xf4 && *p>=0x90)) return 0;
        int trail=lead<0xe0 ? 1 : lead<0xf0 ? 2 : 3;
        while (trail--)
            if ((*p++&0xc0)!=0x80) return 0;
    }
    return 1;
}

static int mod_relative_valid(const char *path) {
    const size_t length=strlen(path);
    if (!length || length>1023) return 0;
    for (const char *p=path; ; ) {
        size_t n=strcspn(p,"/");
        if (!n || n>255 || p[n-1]=='.' || p[n-1]==' ') return 0;
        for (size_t i=0;i<n;++i)
            if ((unsigned char)p[i]<32 || p[i]==127 || strchr("\\:<>\"|?*",p[i])) return 0;
        size_t stem=0;
        while (stem<n && p[stem]!='.') ++stem;
        while (stem && p[stem-1]==' ') --stem;
        if (stem==3 && (!strncasecmp(p,"CON",3) || !strncasecmp(p,"AUX",3) ||
                        !strncasecmp(p,"PRN",3) || !strncasecmp(p,"NUL",3))) return 0;
        if (stem>=4 && (!strncasecmp(p,"COM",3) || !strncasecmp(p,"LPT",3)) &&
            ((stem==4 && p[3]>='0' && p[3]<='9') ||
             (stem==5 && (unsigned char)p[3]==0xc2 && strchr("\xb9\xb2\xb3",p[4])))) return 0;
        if (stem==6 && (!strncasecmp(p,"CONIN$",6))) return 0;
        if (stem==7 && (!strncasecmp(p,"CONOUT$",7))) return 0;
        if (!p[n]) return 1;
        p+=n+1;
    }
}

static int mod_path_info(const char *path,int *directory) {
#ifdef _WIN32
    DWORD attrs=GetFileAttributesA(path);
    if (attrs==INVALID_FILE_ATTRIBUTES) return compat_errno_from_win32(GetLastError());
    if (attrs&(FILE_ATTRIBUTE_REPARSE_POINT|FILE_ATTRIBUTE_DEVICE)) return EACCES;
    *directory=(attrs&FILE_ATTRIBUTE_DIRECTORY)!=0;
#else
    struct stat s;
    if (lstat(path,&s)) return errno ? errno : EIO;
    if (!S_ISDIR(s.st_mode) && !S_ISREG(s.st_mode)) return EACCES;
    *directory=S_ISDIR(s.st_mode);
#endif
    return 0;
}

/* Check each component below the chosen root, including any suffix read
 * through a folder redirect. A missing suffix is normal for directory merges.
 * Reparse points and symlinks cannot supply bytes. */
static int mod_source(const char *root,const char *relative,const char *suffix,
                      char *out,size_t size,int *directory,int *source_missing) {
    if (*suffix && (*suffix!='/' || !mod_relative_valid(suffix+1))) return EACCES;
    size_t used=strlen(root);
    if (used>=size) return ENAMETOOLONG;
    memcpy(out,root,used+1);
    int e=mod_path_info(root,directory);
    if (e || !*directory) {
        if (source_missing && e==ENOENT) *source_missing=1;
        return e ? e : ENOTDIR;
    }
    int in_source=1;
    for (const char *part=relative; ; ) {
        size_t length=strcspn(part,"/");
        if (used+length+2>size) return ENAMETOOLONG;
        out[used++]='/';
        memcpy(out+used,part,length);
        out[used+length]=0;
        e=mod_path_info(out,directory);
#ifndef _WIN32
        if (e==ENOENT && match_case_component(out,out+used)) e=mod_path_info(out,directory);
#endif
        if (source_missing && e==ENOENT && in_source) *source_missing=1;
        int more=*suffix && in_source;
        if (e || (!part[length] && !more)) return e;
        if (!*directory) return ENOTDIR;
        used+=length;
        if (part[length]) part+=length+1;
        else {
            part=suffix+1;
            in_source=0;
        }
    }
}

/* Bounded line reader with explicit NUL refusal. EOF is legal after a record. */
static int mod_line(FILE *file,char *line,size_t capacity) {
    size_t n=0;
    int c;
    while ((c=fgetc(file))!=EOF && c!='\n') {
        if (!c || n+2==capacity) return -1;
        line[n++]=(char)c;
    }
    if (ferror(file)) return -1;
    if (c==EOF && !n) return 0;
    if (n && line[n-1]=='\r') --n;
    line[n]=0;
    return 1;
}

static void log_missing_mod_source(ModRule *rule) {
    if (!__atomic_exchange_n(&rule->missing_logged,1,__ATOMIC_RELAXED))
        printf("Mods: missing source %s for %s; falling back to stock\n",rule->source,rule->guest);
}

static void configure_mods(const char *app0) {
    commentary_file_clear();
    commentary_trace_bank_clear();
    free(mod_rules);
    mod_rules=NULL;
    mod_count=0;
    const char *manifest=getenv("BB_MODS_MANIFEST");
    if (!manifest || !*manifest) return;
    const char *trace=getenv("BB_MOD_TRACE");
    mod_trace_enabled=trace && *trace=='1';
    FILE *file=NULL;
    ModRule *rules=NULL;
    size_t count=0, capacity=0;
    const char *name=manifest;
    for (const char *p=manifest;*p;++p)
#ifdef _WIN32
        if (*p=='/' || *p=='\\') name=p+1;
#else
        if (*p=='/') name=p+1;
#endif
    size_t root_length=(size_t)(name-manifest);
    /* Preserve the trailing separator for a drive or filesystem root. */
    if (root_length>=sizeof(mod_root) || strlen(app0)>=sizeof(mod_game_root)) goto invalid;
    if (root_length) {
        memcpy(mod_root,manifest,root_length);
        mod_root[root_length]=0;
    } else strcpy(mod_root,".");
    strcpy(mod_game_root,app0);
    int directory;
    if (mod_path_info(manifest,&directory) || directory || !(file=fopen(manifest,"rb"))) goto invalid;
    char line[2*MOD_PATH_LIMIT+6], resolved[1024];
    if (mod_line(file,line,sizeof(line))!=1 || strcmp(line,"BBMODS1")) goto invalid;
    int status;
    while ((status=mod_line(file,line,sizeof(line)))==1) {
        if (count==MOD_RULE_LIMIT || (line[0]!='F' && line[0]!='R') || line[1]!='\t') goto invalid;
        char *guest=line+2, *source=strchr(guest,'\t');
        if (!source) goto invalid;
        *source++=0;
        if (strlen(guest)>MOD_PATH_LIMIT || strlen(source)>MOD_PATH_LIMIT ||
            !mod_utf8_valid(guest) || !mod_utf8_valid(source) ||
            !mod_relative_valid(guest) || !mod_relative_valid(source)) goto invalid;
        if (line[0]=='F' && (!strchr(source,'/') || *source=='.')) goto invalid;
        const int e=mod_source(line[0]=='F' ? mod_root : mod_game_root,source,"",
                               resolved,sizeof(resolved),&directory,NULL);
        if (e==ENOENT) directory=MOD_SOURCE_MISSING;
        else if (e) goto invalid;
        if (count==capacity) {
            capacity=capacity ? capacity*2 : 16;
            ModRule *next=realloc(rules,capacity*sizeof(*rules));
            if (!next) goto invalid;
            rules=next;
        }
        ModRule *rule=&rules[count++];
        rule->kind=line[0];
        rule->directory=(signed char)directory;
        rule->missing_logged=0;
        rule->length=strlen(guest);
        strcpy(rule->guest,guest);
        strcpy(rule->source,source);
    }
    if (status<0) goto invalid;
    fclose(file);
    mod_rules=rules;
    mod_count=count;
    for (size_t i=0;i<count;++i)
        if (!strcasecmp(rules[i].guest,commentary_descriptor)) commentary_attempted=1;
    if (count) printf("Mods: loaded %zu overlay entries\n",count);
    for (size_t i=0;i<count;++i)
        if (rules[i].directory==MOD_SOURCE_MISSING) log_missing_mod_source(&rules[i]);
    return;
invalid:
    if (file) fclose(file);
    free(rules);
    fputs("Mods: rejected invalid overlay manifest; using stock files\n",stderr);
}

/* Match on component boundaries and collapse guest separators/dot components.
 * The original guest path is still used for ordinary mount translation. */
static int mod_guest_relative(const char *guest,char *out,size_t size) {
    if (*guest=='/') {
        guest=strchr(guest+1,'/');
        if (!guest) guest="";
    }
    size_t used=0;
    while (*guest) {
#ifdef _WIN32
        size_t n=strcspn(guest,"/\\");
#else
        size_t n=strcspn(guest,"/");
#endif
        if (n && !(n==1 && *guest=='.')) {
            if (n==2 && guest[0]=='.' && guest[1]=='.') return EACCES;
            if (used+n+1>=size) return ENAMETOOLONG;
            if (used) out[used++]='/';
            memcpy(out+used,guest,n);
            used+=n;
        }
        guest+=n;
        if (*guest) ++guest;
    }
    out[used]=0;
    return 0;
}

static int mod_prefix(const char *path,const char *prefix,size_t n) {
    return !n || (!strncasecmp(path,prefix,n) && (!path[n] || path[n]=='/'));
}

static const ModRule *commentary_rule(const char *name) {
    for (size_t i=mod_count;i>0;--i) {
        const ModRule *rule=&mod_rules[i-1];
        if (mod_prefix(name,rule->guest,rule->length)) return rule;
        /* A higher-priority readable descendant can turn a file into a
         * synthetic directory. Reject any such conflicting rule. */
        if (rule->length>strlen(name) && mod_prefix(rule->guest,name,strlen(name))) return NULL;
    }
    return NULL;
}
static const ModRule *commentary_exact_rule(const char *name) {
    for (size_t i=mod_count;i>0;--i)
        if (!strcasecmp(mod_rules[i-1].guest,name)) return &mod_rules[i-1];
    return NULL;
}
/* Banks mapped straight over the stock names plus a descriptor is the layout the
 * codec used before it moved the banks under PXP.commentary.d/. */
static int commentary_old_layout(void) {
    for (unsigned i=0;i<COMMENTARY_FILES;++i)
        if (commentary_exact_rule(commentary_names[i])) return 1;
    return 0;
}
static int commentary_source(const ModRule *rule,const char *name,char path[1024]) {
    int directory;
    return rule && rule->kind=='F' && !strcasecmp(rule->guest,name) &&
        !mod_source(mod_root,rule->source,"",path,1024,&directory,NULL) && !directory;
}
static int commentary_pin(const char *path) {
#ifdef _WIN32
    HANDLE h=CreateFileA(path,GENERIC_READ,FILE_SHARE_READ,NULL,OPEN_EXISTING,
                         FILE_FLAG_OPEN_REPARSE_POINT,NULL);
    if (h==INVALID_HANDLE_VALUE) return -1;
    BY_HANDLE_FILE_INFORMATION info;
    int fd=-1;
    if (GetFileInformationByHandle(h,&info) && GetFileType(h)==FILE_TYPE_DISK &&
        !(info.dwFileAttributes&(FILE_ATTRIBUTE_REPARSE_POINT|FILE_ATTRIBUTE_DIRECTORY)))
        fd=_open_osfhandle((intptr_t)h,_O_RDONLY|_O_BINARY|_O_NOINHERIT);
    if (fd<0) CloseHandle(h);
    return fd;
#else
    return open(path,O_RDONLY|O_CLOEXEC|O_NOFOLLOW|O_NONBLOCK);
#endif
}

static int commentary_stock_identity(int fd,const char *magic) {
    unsigned char header[8];
    return pread(fd,header,sizeof(header),0)==sizeof(header) && !memcmp(header,magic,4) &&
        !memcmp(header+4,"\x01\x51\xce\0",4);
}

/* Run once on the host, after reading the original disc identity and before
 * the guest starts. Only the publication of a complete generation enables AJM.
 * A descriptor in the active overlay turns the pack on; BB_COMMENTARY_CODEC=0
 * keeps the stock commentary. */
static void activate_commentary_pack(const char *serial,const char *version) {
    if (!commentary_attempted || commentary_active) return;
    const char *enabled=getenv("BB_COMMENTARY_CODEC");
    if (enabled && !strcmp(enabled,"0")) {
        puts("Commentary: PXP overlay group disabled by BB_COMMENTARY_CODEC=0; using stock files");
        return;
    }
    char path[1024];
    const char *reason="descriptor";
    const ModRule *descriptor_rule=commentary_rule(commentary_descriptor);
    int fds[COMMENTARY_FILES]={-1,-1,-1,-1};
    int original[COMMENTARY_FILES]={-1,-1,-1,-1};
    uint64_t lengths[COMMENTARY_FILES], stock_lengths[COMMENTARY_FILES];
    FILE *descriptor=NULL;
    unsigned mask=0;
    if (strcmp(serial,"CUSA43942") || strcmp(version,"01.00")) {
        reason="version";
        goto reject;
    }
    if (commentary_old_layout()) {
        reason="old layout";
        goto reject;
    }
    if (!commentary_source(descriptor_rule,commentary_descriptor,path)) goto reject;
    int descriptor_fd=commentary_pin(path);
    if (descriptor_fd<0) goto reject;
    HostStat descriptor_stat;
    if (host_fstat(descriptor_fd,&descriptor_stat) || !S_ISREG(descriptor_stat.st_mode)) {
        close(descriptor_fd);
        goto reject;
    }
    descriptor=fdopen(descriptor_fd,"rb");
    if (!descriptor) { close(descriptor_fd); goto reject; }
    const size_t pack_length=(size_t)(strchr(descriptor_rule->source,'/')-descriptor_rule->source);
    for (unsigned i=0;i<COMMENTARY_FILES;++i) {
        HostStat stock;
        reason="identity";
        if (translate(commentary_names[i],path,sizeof(path))) goto reject;
        original[i]=commentary_pin(path);
        if (original[i]<0 || host_fstat(original[i],&stock) ||
            !S_ISREG(stock.st_mode) || stock.st_size<=0) goto reject;
        if ((i==0 && !commentary_stock_identity(original[i],"SKEX")) ||
            (i==COMMENTARY_TABLE && !commentary_stock_identity(original[i],"STBL"))) goto reject;
        stock_lengths[i]=(uint64_t)stock.st_size;
        reason="files";
        const ModRule *rule=commentary_rule(commentary_banks[i]);
        if (rule) {
            if (strncmp(rule->source,descriptor_rule->source,pack_length+1) ||
                !commentary_source(rule,commentary_banks[i],path)) goto reject;
            mask|=1u<<i;
        }
        CommentaryFile *file=&commentary_files[i];
        fds[i]=rule ? commentary_pin(path) : original[i];
        if (fds[i]<0 || host_fstat(fds[i],&file->info) || !S_ISREG(file->info.st_mode) ||
            file->info.st_size<=0) goto reject;
        file->fd=fds[i];
        lengths[i]=(uint64_t)file->info.st_size;
#ifdef _WIN32
        strcpy(file->path,path);
#else
        snprintf(file->path,sizeof(file->path),"/proc/self/fd/%d",file->fd);
#endif
    }
    int clips=commentary_pack_validate(descriptor,mask,fds,original,lengths,stock_lengths,&reason);
    if (!clips) goto reject;
    fclose(descriptor);
    for (unsigned i=0;i<COMMENTARY_FILES;++i)
        if (original[i]!=fds[i]) close(original[i]);
    commentary_active=1;
    printf("Commentary: BBPXP1 replacement commentary active (%d clips, %s)\n",clips,
           commentary_interp_mode()==COMMENTARY_INTERP_SINC ? "sinc" : "linear");
    return;
reject:
    if (descriptor) fclose(descriptor);
    for (unsigned i=0;i<COMMENTARY_FILES;++i) {
        if (fds[i]>=0 && fds[i]!=original[i]) close(fds[i]);
        if (original[i]>=0) close(original[i]);
    }
    if (!strcmp(reason,"version"))
        fprintf(stderr,"Commentary: rejected PXP overlay group (version: game %s %s, the pack is for "
                "CUSA43942 01.00); using stock files\n",serial,version);
    else if (!strcmp(reason,"old layout"))
        fprintf(stderr,"Commentary: old commentary pack layout; using stock files\n");
    else fprintf(stderr,"Commentary: rejected PXP overlay group (%s); using stock files\n",reason);
}

static int commentary_file_current(const CommentaryFile *file) {
#ifdef _WIN32
    (void)file;
    return 1; /* The pinned handle denies writes and deletion for the session. */
#else
    HostStat now;
    return !host_fstat(file->fd,&now) && now.st_size==file->info.st_size &&
        now.st_mtim.tv_sec==file->info.st_mtim.tv_sec && now.st_mtim.tv_nsec==file->info.st_mtim.tv_nsec &&
        now.st_ctim.tv_sec==file->info.st_ctim.tv_sec && now.st_ctim.tv_nsec==file->info.st_ctim.tv_nsec;
#endif
}

static int stock_path_info(const char *guest,char *out,size_t size,int *directory) {
    int e=translate(guest,out,size);
    if (e) return e;
    HostStat info;
    if (host_stat(out,&info)) return errno ? errno : EIO;
    *directory=S_ISDIR(info.st_mode);
    return 0;
}

static int lookup_read_path(const char *guest,char *out,size_t size,ModView *view,int virtual_dirs);

/* Check actual winners so missing or masked rules cannot create empty parents
 * or conceal a stock file. The descendant lookup never synthesizes parents. */
static int readable_mod_descendant(const char *relative,size_t length,size_t first) {
    for (size_t i=mod_count;i>first;--i) {
        const ModRule *rule=&mod_rules[i-1];
        if (rule->length<=length || !mod_prefix(rule->guest,relative,length)) continue;
        char guest[MOD_PATH_LIMIT+7], host[1024];
        ModView view;
        snprintf(guest,sizeof(guest),"/app0/%s",rule->guest);
        if (!lookup_read_path(guest,host,sizeof(host),&view,0)) return 1;
    }
    return 0;
}

/* Highest priority ancestor supplies the backing subtree. A more recent
 * descendant can create a virtual directory over a missing path or file. */
static int lookup_read_path(const char *guest,char *out,size_t size,ModView *view,int virtual_dirs) {
    view->first=0;
    view->active=view->synthetic=view->redirected=view->commentary=0;
    if (!mod_count || !game_path(guest)) return translate(guest,out,size);
    int e=mod_guest_relative(guest,view->relative,sizeof(view->relative));
    if (e) return e;
    if (commentary_attempted) {
        for (unsigned i=0;i<COMMENTARY_FILES;++i) {
            if (strcasecmp(view->relative,commentary_names[i])) continue;
            if (!commentary_active) return translate(guest,out,size);
            const CommentaryFile *file=&commentary_files[i];
            if (!commentary_file_current(file)) return EIO;
            if (strlen(file->path)>=size) return ENAMETOOLONG;
            strcpy(out,file->path);
            view->commentary=(int)i+1;
            return 0;
        }
    }
    const size_t n=strlen(view->relative);
    size_t child=0;
    ModRule *selected=NULL;
    for (size_t i=mod_count;i>0;--i) {
        ModRule *rule=&mod_rules[i-1];
        if (mod_prefix(view->relative,rule->guest,rule->length)) {
            selected=rule;
            view->first=i;
            break;
        }
        if (rule->length>n && mod_prefix(rule->guest,view->relative,n)) child=i;
    }
    view->active=selected || child;
    if (!view->active) return translate(guest,out,size);
    int directory=0;
    int mapped=0;
    if (selected) {
        const char *suffix=view->relative+selected->length;
        const int file_rule=selected->directory==MOD_SOURCE_FILE ||
            (selected->kind=='F' && selected->directory==MOD_SOURCE_MISSING);
        int source_missing=0;
        e=mod_source(selected->kind=='F' ? mod_root : mod_game_root,selected->source,
                     file_rule ? "" : suffix,out,size,&directory,&source_missing);
        if (e==ENOENT) {
            if (source_missing) log_missing_mod_source(selected);
            e=stock_path_info(guest,out,size,&directory);
            if (!e && *suffix && !source_missing && virtual_dirs && mod_trace_enabled) {
                static unsigned traced_stock;
                if (__atomic_fetch_add(&traced_stock,1,__ATOMIC_RELAXED)<32)
                    printf("Mods: merged %s -> stock\n",guest);
            }
        } else if (!e && ((file_rule && directory) ||
                          (!*suffix && selected->directory!=MOD_SOURCE_MISSING &&
                           directory!=selected->directory))) {
            e=EACCES;
        } else if (!e && *suffix && file_rule) {
            e=virtual_dirs && readable_mod_descendant(selected->guest,selected->length,view->first)
                ? ENOENT : ENOTDIR;
        } else if (!e) {
            mapped=1;
            view->redirected=directory;
        }
    } else {
        e=stock_path_info(guest,out,size,&directory);
    }
    if (virtual_dirs && child && ((!e && !directory) || e==ENOENT || e==ENOTDIR) &&
        readable_mod_descendant(view->relative,n,child-1)) {
        view->synthetic=1;
        return 0;
    }
    if (virtual_dirs && mapped && mod_trace_enabled) {
        static unsigned traced;
        if (__atomic_fetch_add(&traced,1,__ATOMIC_RELAXED)<32)
            printf("Mods: mapped %s -> %s\n",guest,selected->source);
    }
    return e;
}

/* Truncating, deleting and renaming by name go past this on purpose: the games don't do that inside a save. */
static int read_path(const char *guest,char *out,size_t size,ModView *view) {
    const int e=lookup_read_path(guest,out,size,view,1);
    char ready[1060];
    if (e || strncmp(guest,"/savedata",9) || !save_waits(out,ready,sizeof(ready))) return e;
    return (size_t)snprintf(out,size,"%s",ready)<size ? 0 : ENAMETOOLONG; /* the newest content of a save's file */
}

static int load_commentary_trace(void) {
    uint64_t lengths[COMMENTARY_SHARDS];
    for (unsigned i=0;i<COMMENTARY_FILES;++i) {
        char path[1024];
        ModView view;
        HostStat info;
        if (read_path(commentary_names[i],path,sizeof(path),&view) || view.synthetic) return 0;
        if ((view.commentary ? host_fstat(commentary_files[view.commentary-1].fd,&info) :
                               host_stat(path,&info)) || !S_ISREG(info.st_mode) || info.st_size<=0) return 0;
        if (i!=COMMENTARY_TABLE) {
            lengths[i]=(uint64_t)info.st_size;
            continue;
        }
        int fd=view.commentary ? commentary_files[view.commentary-1].fd : open(path,host_flags(0));
        if (fd<0) return 0;
        int valid=commentary_trace_bank_load(fd,lengths);
        if (!view.commentary) close(fd);
        return valid;
    }
    return 0;
}
void runtime_file_activate_commentary(const char *serial,const char *version) {
    activate_commentary_pack(serial,version);
    if (commentary_trace_enabled() && !strcmp(serial,"CUSA43942") && !strcmp(version,"01.00"))
        printf("Commentary trace: PXP map=%s\n",load_commentary_trace() ? "ready" : "unavailable");
}

static void synthetic_stat(GuestStat *out) {
    memset(out,0,sizeof(*out));
    out->mode=0040555;
    out->nlink=1;
    out->blksize=4096;
}

static size_t listing_index(const Listing *listing,const char *child,size_t length) {
    size_t index=0;
    for (;index<listing->count;++index) {
        const char *name=listing->names+listing->offsets[index];
        if (strlen(name)==length && !strncasecmp(name,child,length)) break;
    }
    return index;
}

static void listing_remove(Listing *listing,size_t index) {
    const size_t remaining=--listing->count-index;
    memmove(listing->offsets+index,listing->offsets+index+1,remaining*sizeof(*listing->offsets));
    memmove(listing->types+index,listing->types+index+1,remaining*sizeof(*listing->types));
}

static unsigned char mod_listing_type(const char *guest) {
    char host[1024];
    ModView view;
    HostStat info;
    if (read_path(guest,host,sizeof(host),&view)) return 0;
    if (view.synthetic) return 4;
    if (host_stat(host,&info)) return 0;
    return S_ISDIR(info.st_mode) ? 4 : 8;
}

static void unlisted(const char *guest,const char *result) {
    static atomic_uint lines;
    if (atomic_fetch_add(&lines,1)<100) printf("Runtime: the folder %s could NOT be listed (%s)%s\n",guest,strerror(errno),result);
}
/* A folder a mod puts in place of the game's: if it can't be read, the game's own files are still listed. */
static Listing *list_view(const char *guest,const char *path,const ModView *view) {
    Listing *l=list_directory(path,view->redirected);
    if (l) return l;
    int error=errno;
    unlisted(guest,view->redirected ? ": the mod's files are missing in it" : "");
    if (view->redirected && (l=calloc(1,sizeof(*l)))) { listing_add(l,".",1,4); listing_add(l,"..",2,4); }
    errno=error;
    return l;
}
/* A directory redirect supplies the first listing. Add stock-only names
 * whose guest paths resolve through the same overlay used for open/stat. */
static int merge_stock_listing(Listing *listing,const char *guest,const ModView *view) {
    if (!view->redirected) return 0;
    char path[1024];
    HostStat info;
    /* An error only if the game's own folder is there and can't be read. */
    if (translate(guest,path,sizeof(path))) return 0;
    if (host_stat(path,&info)) {
        if (host_presence(path)>=0) return 0;
        errno=EACCES; unlisted(guest,""); return EACCES;
    }
    if (!S_ISDIR(info.st_mode)) return 0;
    Listing *stock=list_directory(path,0);
    if (!stock) { unlisted(guest,""); return EACCES; }
    for (size_t i=0;i<stock->count;++i) {
        const char *name=stock->names+stock->offsets[i];
        size_t length=strlen(name);
        if (listing_index(listing,name,length)!=listing->count) continue;
        char child[1024];
        if ((size_t)snprintf(child,sizeof(child),"/app0/%s/%s",view->relative,name)>=sizeof(child)) continue;
        unsigned char type=mod_listing_type(child);
        if (type) listing_add(listing,name,length,type);
    }
    free_listing(stock);
    return 0;
}

static void merge_mod_listing(Listing *listing,const ModView *view) {
    if (!view->active) return;
    size_t n=strlen(view->relative);
    Listing candidates={0};
    for (size_t i=view->first;i<mod_count;++i) {
        const ModRule *rule=&mod_rules[i];
        if (rule->length<=n || !mod_prefix(rule->guest,view->relative,n)) continue;
        const char *child=rule->guest+n+(n!=0);
        size_t length=strcspn(child,"/");
        if (listing_index(&candidates,child,length)==candidates.count)
            listing_add(&candidates,child,length,0);
    }
    /* Resolve each child once, including candidates whose rules are all missing. */
    for (size_t i=0;i<candidates.count;++i) {
        const char *child=candidates.names+candidates.offsets[i];
        size_t length=strlen(child);
        char guest[1024];
        if ((size_t)snprintf(guest,sizeof(guest),"/app0/%s%s%s",view->relative,n ? "/" : "",child)>=sizeof(guest))
            continue;
        unsigned char type=mod_listing_type(guest);
        size_t j=listing_index(listing,child,length);
        if (!type) {
            if (j<listing->count) listing_remove(listing,j);
        } else if (j==listing->count) listing_add(listing,child,length,type);
        else listing->types[j]=type;
    }
    free(candidates.names);
    free(candidates.offsets);
    free(candidates.types);
}

/* All operations return >=0 or -(host errno); wrappers adapt the convention. */
static __thread int read_broke; /* the last read stopped at an error, not at the end of the file */
static _Atomic(RuntimeSaveWatch) save_watch;
void runtime_file_watch_saves(RuntimeSaveWatch watch) { atomic_store(&save_watch,watch); }
/* The game's own files outside its saves: created ballplayers, settings, lists of what the player has seen. The game
 * reads most of them once, takes default values if that fails, and writes them again later, over the good ones. So the
 * rule of the saves counts here, too: what could not be read stays closed until the next start. What the game makes
 * again by itself is left out: there is nothing of the player's in it. */
static const char *const plain_remade[]={"ARENAUNIFORMS/"};
static int plain_file(const char *guest) {
    if (!guest || strncmp(guest,"/download0/",11)) return 0;
    for (size_t i=0;i<sizeof(plain_remade)/sizeof(*plain_remade);++i)
        if (!strncasecmp(guest+11,plain_remade[i],strlen(plain_remade[i]))) return 0;
    return 1;
}
/* GOOD: the game has read it or made it itself in this session, so what it writes is the player's, not a default.
 * LATE: good, but its last change was refused, because another program held it at that moment. */
enum { PLAIN_NEW, PLAIN_GOOD, PLAIN_LATE, PLAIN_CLOSED };
typedef struct Plain { struct Plain *next; atomic_int state; char path[]; } Plain;
static _Atomic(Plain *) plain_files;
static atomic_int plain_closed;
/* The state of a file; sets it if one is given. Closed stays closed. */
static int plain_state(const char *path,int set) {
    static pthread_mutex_t plain_lock=PTHREAD_MUTEX_INITIALIZER;
    if (set<0 && !atomic_load(&plain_files)) return PLAIN_NEW;
    pthread_mutex_lock(&plain_lock);
    Plain *p=atomic_load(&plain_files);
#ifdef _WIN32
    while (p && strcasecmp(p->path,path)) p=p->next;
#else
    while (p && strcmp(p->path,path)) p=p->next;
#endif
    if (!p && set>=0 && (p=calloc(1,sizeof(*p)+strlen(path)+1))) {
        strcpy(p->path,path);
        p->next=atomic_load(&plain_files);
        atomic_store(&plain_files,p);
    }
    int state=p ? atomic_load(&p->state) : PLAIN_NEW;
    if (p && set>=0 && state!=PLAIN_CLOSED) {
        atomic_store(&p->state,set);
        if (set==PLAIN_CLOSED) atomic_fetch_add(&plain_closed,1);
        state=set;
    }
    pthread_mutex_unlock(&plain_lock);
    return state;
}
static void plain_close(const char *guest,const char *path) {
    if (plain_state(path,-1)==PLAIN_CLOSED) return;
    plain_state(path,PLAIN_CLOSED);
    printf("Runtime: %s is there but could NOT be read; it stays closed until the next start\n",guest);
}
/* 1 if there is something at this path whose content can't be had right now. */
static int plain_unreadable(const char *path) {
    HostStat s;
    if (host_stat(path,&s)) return errno==ENOENT ? host_presence(path)<0 : errno!=ENOTDIR;
    if (!S_ISREG(s.st_mode)) return 0;
#ifdef _WIN32
    int h=open(path,O_RDONLY|O_BINARY);
#else
    int h=open(path,O_RDONLY);
#endif
    if (h<0) return errno!=ENOENT;
    char byte;
    int failed=s.st_size>0 && (read(h,&byte,1)!=1 || host_lseek(h,-1,SEEK_END)<0 || read(h,&byte,1)!=1);
    close(h);
    return failed;
}
static int save_event(const char *guest,int what) {
    if (plain_file(guest)) {
        char path[1024];
        if (what==SAVE_FILE_ASK && !atomic_load(&plain_closed)) return 0;
        if (translate(guest,path,sizeof(path))) return 0;
        if (what==SAVE_FILE_NOT_READ) plain_close(guest,path);
        return plain_state(path,-1)==PLAIN_CLOSED;
    }
    if (strncmp(guest,"/savedata",9)) return 0;
    RuntimeSaveWatch watch=atomic_load(&save_watch);
    return watch ? watch(guest,what) : 0;
}
/* Asked before a file is emptied, written, deleted or replaced. For a plain file this has to come before it is opened:
 * opening for writing empties it at once, and the game may never have tried to read it. */
static int must_not_change(const char *guest) {
    if (save_event(guest,SAVE_FILE_ASK)) return 1;
    char path[1024];
    if (!plain_file(guest) || translate(guest,path,sizeof(path))) return 0;
    const long long began=host_clock_ms();
    const int state=plain_state(path,-1);
    for (int tries=1;plain_unreadable(path);++tries) {
        /* Refused just before: the game does not wait a second at every change while a backup runs. */
        if (!host_give_up(began,tries,state==PLAIN_LATE ? 1 : HOST_TRIES)) continue;
        if (state==PLAIN_NEW) plain_close(guest,path);
        else if (state!=PLAIN_LATE) {
            plain_state(path,PLAIN_LATE);
            printf("Runtime: %s can NOT be read right now; this change is not saved\n",guest);
        }
        return 1;
    }
    if (state==PLAIN_LATE) plain_state(path,PLAIN_GOOD);
    return 0;
}

/* Closing the window waits for what the game is changing in its saves and plain files. Every such change is counted while
 * it runs; a save folder that is open for writing is one change until the game closes it. No lock is involved: closing
 * must not get stuck on a drive that does not answer. */
static atomic_int changes_running,changes_held;
static atomic_llong changes_last;
void runtime_change_begin(void) {
    for (;;) {
        atomic_fetch_add(&changes_running,1);
        if (!atomic_load(&changes_held)) return;
        atomic_fetch_sub(&changes_running,1); /* the process is about to end: nothing new begins */
        usleep(1000);
    }
}
void runtime_change_end(void) {
    atomic_store(&changes_last,host_clock_ms());
    atomic_fetch_sub(&changes_running,1);
}
/* Before the process ends, however it was asked to. Between the steps of one save nothing runs for a moment, so half a
 * second has to pass without a change. 0: nothing was being written, 1: it finished, -1: it did not within the time.
 * Unless it is -1, no change begins any more. meanwhile() keeps the window answering. */
int runtime_finish_writing(unsigned timeout_ms,void (*meanwhile)(void)) {
    const long long began=host_clock_ms();
    for (int waited=0;;waited=1) {
        atomic_store(&changes_held,1);
        /* In this order: a change notes its time before it stops counting. */
        const int running=atomic_load(&changes_running);
        const long long last=atomic_load(&changes_last);
        if (!running && (!last || host_clock_ms()-last>=500)) { save_waiting_finish(1000); return waited; }
        atomic_store(&changes_held,0);
        if (host_clock_ms()-began>=timeout_ms) return -1;
        if (meanwhile) meanwhile();
        usleep(10000);
    }
}
static int guarded(const char *guest) { return guest && (!strncmp(guest,"/savedata",9) || plain_file(guest)); }

static int64_t open_file(const char *guest,int flags,int mode) {
    if (game_path(guest) && (flags & (3|0x8|0x400|0x800))) return -EROFS;
    char path[1024];
    ModView view;
    int e=read_path(guest,path,sizeof(path),&view);
    if (e) return -e;
    /* O_CREAT on a read-only mount opens an existing file for reading, as FreeBSD does (U1
       reads its sound configuration this way); only creating a new file fails. */
    if (game_path(guest) && (flags & 0x200)) {
        HostStat existing;
        if (!view.synthetic && host_stat(path,&existing)) return -EROFS;
        flags&=~0x200;
    }
    HostStat s={0};
    Listing *dir=NULL;
    int host=-1;
    if (view.synthetic) {
        dir=calloc(1,sizeof(*dir));
        if (!dir) return -ENOMEM;
        dir->synthetic=1;
        listing_add(dir,".",1,4);
        listing_add(dir,"..",2,4);
    } else {
#ifdef _WIN32
    /* Windows cannot open a directory as a CRT descriptor: directories are listings only. */
    (void)mode;
    if (!host_stat(path,&s) && S_ISDIR(s.st_mode)) {
        if (flags&3) return -EISDIR;
        if (!(dir=list_view(guest,path,&view))) return -EACCES;
    } else if (flags&0x20000) {
        e=errno==ENOENT ? host_presence(path)<0 ? EACCES : ENOENT : ENOTDIR;
        if (e==ENOENT) { ++missing; printf("Runtime: open(%s) -> not found\n",guest); }
        return -e;
    } else {
        if (view.commentary) {
            const CommentaryFile *file=&commentary_files[view.commentary-1];
            HANDLE h=ReOpenFile((HANDLE)_get_osfhandle(file->fd),GENERIC_READ,FILE_SHARE_READ,0);
            if (h==INVALID_HANDLE_VALUE) return -compat_errno_from_win32(GetLastError());
            host=_open_osfhandle((intptr_t)h,_O_RDONLY|_O_BINARY|_O_NOINHERIT);
            if (host<0) CloseHandle(h);
        } else host=open(path,host_flags(flags)&~O_DIRECTORY,_S_IREAD|_S_IWRITE);
        if (host<0) {
            e=errno;
            if (e==ENOENT) { ++missing; printf("Runtime: open(%s) -> not found\n",guest); }
            return -e;
        }
        if (host_fstat(host,&s)) memset(&s,0,sizeof(s));
    }
#else
    host=open(path,host_flags(flags),mode ? mode : 0644);
    if (host<0) {
        e=errno;
        if (e==ENOENT) { ++missing; printf("Runtime: open(%s) -> not found\n",guest); }
        return -e;
    }
    if (!host_fstat(host,&s) && S_ISDIR(s.st_mode) && !(dir=list_view(guest,path,&view))) {
        e=errno;
        close(host);
        return -(e ? e : ENOMEM);
    }
#endif
    }
    if (dir) {
        /* Keep the listing and its directory metadata tied to the same view. */
        if (view.redirected) {
            dir->has_redirect_stat=1;
            convert_stat(&s,&dir->redirect_stat);
        }
        if (merge_stock_listing(dir,guest,&view)) { free_listing(dir); if (host>=0) close(host); return -EACCES; }
        merge_mod_listing(dir,&view);
    }
    int trace_shard=0;
    if (host>=0 && !dir && commentary_trace_enabled() && game_path(guest) &&
        !mod_guest_relative(guest,view.relative,sizeof(view.relative)))
        for (unsigned i=0;i<COMMENTARY_SHARDS;++i)
            if (!strcasecmp(view.relative,commentary_names[i])) { trace_shard=(int)i+1; break; }
    pthread_mutex_lock(&lock);
    int fd=-1;
    for (int i=3;i<MAX_FILES;++i) if (!files[i].used) { fd=i; break; }
    if (fd<0) { pthread_mutex_unlock(&lock); if (host>=0) close(host); free_listing(dir); return -EMFILE; }
    files[fd]=(File){.used=1,.writes=(flags&3) && guarded(guest),.emptied=(flags&0x400)!=0,.in_save=!strncmp(guest,"/savedata",9) || plain_file(guest),.host=host,.dir=dir,.commentary=view.commentary,.trace_shard=trace_shard};
    snprintf(files[fd].path,sizeof(files[fd].path),"%s",guest);
    ++opens;
    pthread_mutex_unlock(&lock);
    if (audio_trace() && strstr(guest,"sound")) printf("Audio trace: open(%s) -> fd %d, %lld bytes\n",guest,fd,(long long)s.st_size);
    const char *mod_trace=getenv("BB_MOD_TRACE"), *mod_root=getenv("BB_MODS_DIR");
    if (mod_trace && mod_trace[0]=='1' && mod_root && !view.synthetic) {
        char actual[PATH_MAX],root[PATH_MAX];
        static unsigned traced;
        if (realpath(path,actual) && realpath(mod_root,root)) {
            size_t n=strlen(root);
            if (!strncmp(actual,root,n) && (actual[n]=='/' || actual[n]=='\\') &&
                __atomic_fetch_add(&traced,1,__ATOMIC_RELAXED)<32)
                printf("Mods: open %s -> %s\n",guest,actual);
        }
    }
    return fd;
}
static int changes(int fd) { return fd>=3 && fd<MAX_FILES && files[fd].used && files[fd].writes; }
static int64_t close_now(int fd) {
    if (fd>=0 && fd<3) return 0;
    if (fd>=3 && fd<MAX_FILES && files[fd].used && files[fd].in_save && files[fd].gap>0) save_event(files[fd].path,SAVE_FILE_NOT_READ);
    pthread_mutex_lock(&lock);
    File *f=get(fd);
    if (!f) { pthread_mutex_unlock(&lock); return -EBADF; }
    char plain[sizeof(f->path)],guest[sizeof(f->path)],path[1024];
    SaveReplace *replace=f->replace;
    const int h=f->host, failed=f->failed;
    HostStat about;
    const int whole=h>=0 && f->seen>0 && !f->writes && !f->gap && !host_fstat(h,&about) && about.st_size<=f->seen;
    strcpy(guest,f->path);
    snprintf(plain,sizeof(plain),"%s",f->host>=0 && f->in_save && !f->not_read ? f->path : "");
    if (f->host>=0 && !replace) close(f->host);
    free_listing(f->dir);
    *f=(File){0};
    pthread_mutex_unlock(&lock);
    const int end=replace ? save_replace_end(replace,h,failed) : 0; /* can wait: no other file waits with it */
    if (end) printf(end>0 ? "Runtime: another program holds %s; the new one is complete and is put in place later\n"
                          : "Runtime: %s could NOT be saved; the old one stays\n",guest);
    if (replace) save_event(guest,end<0 ? SAVE_FILE_FAILED : SAVE_FILE_SAVED);
    if (whole && !plain_file(guest)) save_event(guest,SAVE_FILE_READ);
    /* Read or made by the game without an error. */
    if (plain_file(plain) && !translate(plain,path,sizeof(path)) && plain_state(path,-1)==PLAIN_NEW) plain_state(path,PLAIN_GOOD);
    return 0;
}
static int64_t do_close(int fd) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=close_now(fd);
    if (counted) runtime_change_end();
    return result;
}
static int host_fd(int fd) {
    if (fd>=0 && fd<3) return fd;
    File *f=get(fd);
    if (!f || (f->commentary && !commentary_file_current(&commentary_files[f->commentary-1]))) return -1;
    return f->host;
}
#ifdef _WIN32
/* The CRT reads and writes at most INT_MAX bytes per call. */
static ssize_t host_read(int h,void *buffer,uint64_t size) { return read(h,buffer,(unsigned)(size>0x7ffff000 ? 0x7ffff000 : size)); }
static ssize_t host_write(int h,const void *buffer,uint64_t size) { return write(h,buffer,(unsigned)(size>0x7ffff000 ? 0x7ffff000 : size)); }
#else
#define host_read read
#define host_write write
#endif
/* Pages of the destination may be write-protected for GPU tracking: the kernel's copy then
 * fails with EFAULT instead of faulting to our handler. A user-mode write to each page first
 * goes through the handler, which unprotects it (and records the upcoming write). */
#ifdef _WIN32
static void touch_for_write(void *buffer,uint64_t size) {
    if (!size) return;
    uintptr_t p=(uintptr_t)buffer & ~(uintptr_t)4095, end=(uintptr_t)buffer+size;
    for (; p<end; p+=4096) {
        volatile unsigned char *b=(volatile unsigned char *)(p<(uintptr_t)buffer ? (uintptr_t)buffer : p);
        *b=*b;
    }
}
#endif
/* The GPU side can write-protect a destination page again between touch_for_write and the read;
 * the host then stops short (Windows: no error, fewer bytes) and a short read the guest takes as
 * complete loses data (U2's script module: 16384 of 392775 bytes, issue #101; streamed level
 * data). Files are read until the request is done or the file ends, touching the rest again.
 * offset -1: at the file position. */
#ifndef _WIN32
/* Linux: the kernel never raises the guest-page fault for a read() into a protected page, it
 * returns EFAULT or stops short, so the retries below could still end with part of the data
 * (iSubMesh < m_numSubMeshInstances on the train-wreck level). The file is read into a
 * per-thread host buffer and copied in user space: a protected guest page faults in memcpy like
 * any guest write and the handler unprotects it. */
#define BOUNCE_SIZE (4u<<20)
static ssize_t read_full(int h,void *buffer,uint64_t size,int64_t offset) {
    static __thread unsigned char *bounce;
    if (!bounce && !(bounce=malloc(BOUNCE_SIZE))) return -1;
    unsigned char *at=buffer;
    uint64_t done=0;
    while (done<size) {
        size_t want=size-done>BOUNCE_SIZE ? BOUNCE_SIZE : (size_t)(size-done);
        ssize_t n=offset<0 ? read(h,bounce,want) : pread(h,bounce,want,offset+(int64_t)done);
        if (n<0 && errno==EINTR) continue;
        if (n<0) { read_broke=1; if (done) break; return -1; }
        if (n==0) break;
        memcpy(at+done,bounce,(size_t)n);
        done+=(uint64_t)n;
        if (h<3) break;
    }
    return (ssize_t)done;
}
#else
static ssize_t read_full(int h,void *buffer,uint64_t size,int64_t offset) {
    unsigned char *at=buffer;
    uint64_t done=0;
    int retries=0;
    while (done<size) {
        touch_for_write(at+done,size-done);
        ssize_t n=offset<0 ? host_read(h,at+done,size-done) : pread(h,at+done,size-done,offset+(int64_t)done);
        if (n>0) { done+=(uint64_t)n; retries=0; if (h<3) break; continue; }
        if (n==0) break;
        if (++retries>8) { read_broke=1; if (done) break; return -1; }
    }
    return (ssize_t)done;
}
#endif
/* A read that fails, or that breaks off although the file goes on, leaves the game without the content. A read that ends
 * where the file ends is no miss, even if the file has grown since. A plain file is closed at once. A save: the game tries the
 * same read again without a pause and goes on when the lock is gone (seen 2026-12-26): then it has everything. So this
 * only remembers the gap, and what counts is whether it is still there when the file is closed. A game that got its
 * default values instead writes them later, never through this file. */
static void save_check(File *f, int h, ssize_t n, int64_t offset) {
    const int broke = n < 0 || read_broke, error = errno;
    HostStat s;
    if (n > 0) {
        const int64_t upto = offset >= 0 ? offset + n : host_lseek(h, 0, SEEK_CUR);
        if (upto - n <= f->seen && upto > f->seen) f->seen = upto;
    }
    if (f->gap < 0 || (!f->gap && !broke)) return;
    if (plain_file(f->path)) {
        f->not_read = 1;
        save_event(f->path, SAVE_FILE_NOT_READ);
        errno = error;
        return;
    }
    const int64_t end = offset >= 0 ? offset + (n > 0 ? n : 0) : host_lseek(h, 0, SEEK_CUR), start = end - (n > 0 ? n : 0);
    const int known = end >= 0 && !host_fstat(h, &s);
    if (f->gap && start < f->gap && end >= f->gap) f->gap = end + 1;
    if (broke) {
        if (!f->gap) {
            printf("Runtime: %s can NOT be read right now\n", f->path);
            f->gap_size = known ? s.st_size : INT64_MAX;
        }
        if (!f->gap || end + 1 < f->gap) f->gap = end < 0 ? 1 : end + 1;
    } else if (f->gap && known && f->gap > s.st_size && f->gap > f->gap_size) { /* not one somebody has emptied meanwhile */
        f->gap = 0;
        printf("Runtime: %s was read after all\n", f->path);
    }
    errno = error;
}
/* Is something missing of a file that is open in this save? mark: the game leaves it, and the next save can get its place. */
static int save_gap(const char *guest, int mark) {
    if (strncmp(guest, "/savedata", 9)) return 0; /* a plain file has nothing to do with the others in its folder */
    const char *slash = strchr(guest + 1, '/');
    const size_t n = slash ? (size_t)(slash - guest) : strlen(guest);
    int gap = 0;
    pthread_mutex_lock(&lock);
    for (int fd = 3; fd < MAX_FILES; ++fd) {
        File *f = &files[fd];
        if (!f->used || !f->in_save || f->gap <= 0 || strncmp(f->path, guest, n) || f->path[n] != '/') continue;
        gap = 1;
        if (mark) f->gap = -1;
    }
    pthread_mutex_unlock(&lock);
    return gap;
}
int runtime_file_gap(const char *guest) { return save_gap(guest, 1); }
/* May this save be changed? Not while it is closed, and not until everything of it that failed was read after all. */
static int save_refuses(const char *guest) { return save_gap(guest,0) || save_event(guest,SAVE_FILE_ASK); }
static int save_replaces(const char *guest,int flags) {
    return (flags&3) && (flags&0x400) && !strncmp(guest,"/savedata",9) && save_replace_on();
}
/* The game empties a file of a save to write it anew. It gets a new one beside it; closing puts that in place. */
static int64_t open_beside(const char *guest,int flags,int mode) {
    char path[1024],beside[1100];
    SaveReplace *replace=NULL;
    int e=translate(guest,path,sizeof(path));
    if (!e) e=save_replace_begin(path,flags,&replace);
    if (e) return -e;
    snprintf(beside,sizeof(beside),"%s%s",guest,replace->temp+strlen(path));
    int64_t fd=open_file(beside,(flags|0x200)&~0x800,mode);
    if (fd<0) { free(replace); return fd; }
    pthread_mutex_lock(&lock);
    files[fd].replace=replace;
    snprintf(files[fd].path,sizeof(files[fd].path),"%s",guest);
    pthread_mutex_unlock(&lock);
    return fd;
}
/* Windows calls a file without access "not found"; the game would take it for a new one. */
static int64_t open_seen(const char *guest,int flags,int mode) {
    int64_t fd=save_replaces(guest,flags) ? open_beside(guest,flags,mode) : open_file(guest,flags,mode);
    char path[1024];
    return fd==-ENOENT && plain_file(guest) && !translate(guest,path,sizeof(path)) && host_presence(path)<0 ? -EACCES : fd;
}
static int64_t open_guarded(const char *guest,int flags,int mode) {
    /* With a gap only emptying is refused here. A refused reading would leave no trace: the gap closes, and the game goes on
     * without this file. Writing is refused where it happens. */
    if ((flags&0x400) && save_gap(guest,0)) return -EACCES;
    if (flags&(3|0x400) ? must_not_change(guest) : save_event(guest,SAVE_FILE_ASK)) return -EACCES;
    int64_t fd=open_seen(guest,flags,mode);
    /* Not there is an answer, too. Anything else means that the game does not get to see the content, unless it only
     * wants to write. Another program often holds a file for a moment only, against reading or only against writing. */
    const long long began=host_clock_ms();
    for (int tries=1;fd<0 && fd!=-ENOENT;++tries) {
        int64_t readable=(flags&3)!=1 && flags&(3|0x200|0x400) ? open_seen(guest,0,0) : fd;
        if (readable>=0) { files[readable].not_read=1; do_close((int)readable); }
        const int missed=readable<0 && (flags&3)!=1; /* otherwise it can be read, only not written */
        if (!missed && (fd!=-EACCES || plain_file(guest))) break; /* the game may write a plain file while it draws: no wait */
        if (host_give_up(began,tries,HOST_TRIES)) { if (missed) save_event(guest,SAVE_FILE_NOT_READ); break; }
        fd=open_seen(guest,flags,mode);
    }
    return fd;
}
static int64_t do_open(const char *guest,int flags,int mode) {
    if (!guarded(guest) || (plain_file(guest) && flags&0x20000)) return open_file(guest,flags,mode);
    if (!(flags&(3|0x200|0x400))) return open_guarded(guest,flags,mode);
    runtime_change_begin(); /* before it is opened: that empties it already */
    const int64_t fd=open_guarded(guest,flags,mode);
    if (fd<0 && save_replaces(guest,flags)) save_event(guest,SAVE_FILE_FAILED);
    runtime_change_end();
    return fd;
}
/* A file that was open for writing before a read of its save failed. One the game has emptied is finished all the same. */
static int save_closed(int fd) {
    return fd>=3 && fd<MAX_FILES && files[fd].in_save && files[fd].used && !files[fd].emptied && (files[fd].gap || save_refuses(files[fd].path));
}
static int64_t do_read(int fd,void *buffer,uint64_t size) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    File *file=get(fd);
    const int trace_shard=file ? file->trace_shard : 0;
    const int64_t offset=trace_shard ? host_lseek(h,0,SEEK_CUR) : -1;
    read_broke=0;
    ssize_t n=read_full(h,buffer,size,-1);
    if (files[fd].in_save) save_check(&files[fd],h,n,-1);
    if (n<0) { if (audio_trace()) printf("Audio trace: read(fd %d, %llu) failed, errno %d\n",fd,(unsigned long long)size,errno); return -errno; }
    trace_bank_read(fd,size,-1,n);
    if (trace_shard && offset>=0 && n>0) commentary_trace_read((unsigned)trace_shard-1,(uint64_t)offset,(uint64_t)n);
    __atomic_add_fetch(&reads,1,__ATOMIC_RELAXED); __atomic_add_fetch(&bytes_read,(uint64_t)n,__ATOMIC_RELAXED);
    return n;
}
static int64_t do_pread(int fd,void *buffer,uint64_t size,int64_t offset) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    read_broke=0;
    ssize_t n=read_full(h,buffer,size,offset);
    if (files[fd].in_save) save_check(&files[fd],h,n,offset);
    if (n<0) { if (audio_trace()) printf("Audio trace: pread(fd %d, %llu @%lld) failed, errno %d\n",fd,(unsigned long long)size,(long long)offset,errno); return -errno; }
    trace_bank_read(fd,size,offset,n);
    File *file=get(fd);
    if (file && file->trace_shard && offset>=0 && n>0)
        commentary_trace_read((unsigned)file->trace_shard-1,(uint64_t)offset,(uint64_t)n);
    __atomic_add_fetch(&reads,1,__ATOMIC_RELAXED); __atomic_add_fetch(&bytes_read,(uint64_t)n,__ATOMIC_RELAXED);
    return n;
}
/* While it saves, the game gives up only when the disk is full. After any other error at the first write it tries the
 * same write again without end, and that save stays open. So we try for as long as a player may wait, and only then
 * tell it that the disk is full. */
#ifndef SAVE_WRITE_MS
#define SAVE_WRITE_MS 10000
#endif
static int of_save(int fd) { return fd>=3 && fd<MAX_FILES && files[fd].in_save && !strncmp(files[fd].path,"/savedata",9); }
/* A new file with a part missing must not take the place of the old one. */
static int64_t save_written(int fd,int64_t n,uint64_t size) {
    if (files[fd].replace && (n<0 || (uint64_t)n<size)) { files[fd].failed=1; save_event(files[fd].path,SAVE_FILE_FAILED); }
    return n;
}
static int64_t write_all(int fd,int h,const void *buffer,uint64_t size,int64_t offset) {
    ssize_t n=offset<0 ? host_write(h,buffer,size) : pwrite(h,buffer,size,offset);
    if (n>=0) return save_written(fd,n,size);
    int error=errno;
    if (!of_save(fd)) return -error;
    for (const long long began=host_clock_ms();error!=ENOSPC && host_clock_ms()-began<SAVE_WRITE_MS;) {
        usleep(50000);
        if (host_fd(fd)!=h) return -ENOSPC; /* closed meanwhile: the number may belong to another file */
        n=offset<0 ? host_write(h,buffer,size) : pwrite(h,buffer,size,offset);
        if (n>=0) return save_written(fd,n,size);
        error=errno;
    }
    if (error!=ENOSPC) printf("Runtime: a save can NOT be written (error %d); the game is told that the disk is full\n",error);
    return save_written(fd,-ENOSPC,size);
}
static int64_t write_now(int fd,const void *buffer,uint64_t size) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    if (save_closed(fd)) return of_save(fd) ? -ENOSPC : -EACCES;
    int64_t n=write_all(fd,h,buffer,size,-1);
    if (n<0) return n;
    __atomic_add_fetch(&writes,1,__ATOMIC_RELAXED);
    return n;
}
static int64_t do_write(int fd,const void *buffer,uint64_t size) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=write_now(fd,buffer,size);
    if (counted) runtime_change_end();
    return result;
}
static int64_t pwrite_now(int fd,const void *buffer,uint64_t size,int64_t offset) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    if (save_closed(fd)) return of_save(fd) ? -ENOSPC : -EACCES;
    if (offset<0) return -EINVAL;
    return write_all(fd,h,buffer,size,offset);
}
static int64_t do_pwrite(int fd,const void *buffer,uint64_t size,int64_t offset) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=pwrite_now(fd,buffer,size,offset);
    if (counted) runtime_change_end();
    return result;
}
static int64_t do_lseek(int fd,int64_t offset,int whence) {
    File *f=get(fd);
    if (!f) return -EBADF;
    if (whence<0 || whence>2) return -EINVAL;
    if (f->dir) {
        /* Directory offsets are entry indices for getdirentries. */
        if (whence==0 && offset>=0) { f->position=(size_t)offset; return offset; }
        return -EINVAL;
    }
    if (f->host<0) return -EBADF;
    int64_t r=host_lseek(f->host,offset,whence);
    return r<0 ? -errno : r;
}
static int64_t do_fstat(int fd,GuestStat *out) {
    File *file=get(fd);
    if (file && file->dir && file->dir->synthetic) {
        if (!out) return -EFAULT;
        synthetic_stat(out);
        return 0;
    }
    if (file && file->dir && file->dir->has_redirect_stat) {
        if (!out) return -EFAULT;
        *out=file->dir->redirect_stat;
        return 0;
    }
    int h=host_fd(fd);
    HostStat s;
#ifdef _WIN32
    if (h<0) { /* directory: a listing only, stat the path it was opened with */
        char path[1024];
        if (!file || !file->dir) return -EBADF;
        if (!out) return -EFAULT;
        ModView view;
        if (read_path(file->path,path,sizeof(path),&view) || host_stat(path,&s)) return -EBADF;
        convert_stat(&s,out); return 0;
    }
#else
    if (h<0) return -EBADF;
#endif
    if (!out) return -EFAULT;
    if (host_fstat(h,&s)) return -errno;
    convert_stat(&s,out); return 0;
}
static int64_t do_stat(const char *guest,GuestStat *out) {
    char path[1024]; HostStat s;
    ModView view;
    int e=read_path(guest,path,sizeof(path),&view);
    if (e) return -e;
    if (!out) return -EFAULT;
    if (view.synthetic) { synthetic_stat(out); return 0; }
    if (host_stat(path,&s)) {
        /* Windows calls a file without access "not found"; the game would take it for a new one. */
        int error=errno;
        return error==ENOENT && host_presence(path)<0 ? -EACCES : -error;
    }
    convert_stat(&s,out); return 0;
}
static int64_t do_getdents(int fd,char *buffer,uint64_t size,int64_t *basep) {
    pthread_mutex_lock(&lock);
    File *f=get(fd);
    int64_t result=0;
    if (!f) result=-EBADF;
    else if (!f->dir) result=-EINVAL;
    else if (!buffer) result=-EFAULT;
    else if (size<512) result=-EINVAL;
    else {
        if (basep) *basep=(int64_t)f->position;
        uint64_t written=0;
        while (f->position<f->dir->count) {
            const char *name=f->dir->names+f->dir->offsets[f->position];
            size_t n=strlen(name); if (n>255) n=255;
            uint16_t reclen=(uint16_t)((8+n+1+7)&~(size_t)7);
            if (written+reclen>size) break;
            char *p=buffer+written;
            memset(p,0,reclen);
            uint32_t ino=(uint32_t)f->position+1;
            memcpy(p,&ino,4); memcpy(p+4,&reclen,2);
            p[6]=(char)f->dir->types[f->position]; p[7]=(char)n;
            memcpy(p+8,name,n);
            written+=reclen; ++f->position;
        }
        result=(int64_t)written;
    }
    pthread_mutex_unlock(&lock);
    return result;
}
static int64_t path_op_now(const char *guest,int op,int mode) {
    if (game_path(guest)) return -EROFS;
    char path[1024];
    int e=translate(guest,path,sizeof(path));
    if (e) return -e;
    if (op && (save_gap(guest,0) || must_not_change(guest))) return -EACCES;
    int r= op==0 ? mkdir(path,mode ? mode : 0755) : op==1 ? rmdir(path) : unlink(path);
    int error=r ? errno : 0;
    if (op && !strncmp(guest,"/savedata",9)) {
        static atomic_uint lines;
        if (atomic_fetch_add(&lines,1)<100)
            printf("Runtime: the game deletes %s in a save: %s\n",guest,error ? strerror(error) : "done");
    }
    return -error;
}
static int64_t path_op(const char *guest,int op,int mode) {
    if (!guarded(guest)) return path_op_now(guest,op,mode);
    runtime_change_begin();
    const int64_t result=path_op_now(guest,op,mode);
    runtime_change_end();
    return result;
}
static int64_t rename_now(const char *from,const char *to) {
    if (game_path(from) || game_path(to)) return -EROFS;
    if (save_gap(from,0) || save_gap(to,0) || must_not_change(from) || must_not_change(to)) return -EACCES;
    char a[1024],b[1024];
    int e=translate(from,a,sizeof(a));
    if (!e) e=translate(to,b,sizeof(b));
    if (e) return -e;
#ifdef _WIN32
    /* POSIX rename replaces an existing target; the CRT's fails. */
    return MoveFileExA(a,b,MOVEFILE_REPLACE_EXISTING) ? 0 : -compat_errno_from_win32(GetLastError());
#else
    return rename(a,b) ? -errno : 0;
#endif
}
static int64_t do_rename(const char *from,const char *to) {
    if (!(guarded(from) || guarded(to))) return rename_now(from,to);
    runtime_change_begin();
    const int64_t result=rename_now(from,to);
    runtime_change_end();
    return result;
}
static int64_t ftruncate_now(int fd,int64_t length) {
    int h=host_fd(fd);
    if (h<0) return -EBADF;
    if (save_closed(fd)) return -EACCES;
#ifdef _WIN32
    return _chsize_s(h,length) ? -errno : 0;
#else
    return ftruncate(h,length) ? -errno : 0;
#endif
}
static int64_t do_ftruncate(int fd,int64_t length) {
    const int counted=changes(fd);
    if (counted) runtime_change_begin();
    const int64_t result=ftruncate_now(fd,length);
    if (counted) runtime_change_end();
    return result;
}
static int64_t truncate_now(const char *guest,int64_t length) {
    if (game_path(guest)) return -EROFS;
    if (save_gap(guest,0) || must_not_change(guest)) return -EACCES;
    char path[1024];
    int e=translate(guest,path,sizeof(path));
    if (e) return -e;
#ifdef _WIN32
    int h=open(path,O_RDWR|O_BINARY);
    if (h<0) return -errno;
    int r=_chsize_s(h,length) ? -errno : 0;
    close(h);
    return r;
#else
    return truncate(path,length) ? -errno : 0;
#endif
}
static int64_t do_truncate(const char *guest,int64_t length) {
    if (!guarded(guest)) return truncate_now(guest,length);
    runtime_change_begin();
    const int64_t result=truncate_now(guest,length);
    runtime_change_end();
    return result;
}
static int64_t do_fsync(int fd) { int h=host_fd(fd); if (h<0) return -EBADF; return fsync(h) ? -errno : 0; }
static int64_t do_access(const char *guest,int mode) {
    char path[1024];
    ModView view;
    int e=read_path(guest,path,sizeof(path),&view);
    if (e) return -e;
    if (view.active && (mode&2)) return -EROFS;
    if (view.synthetic) return 0;
#ifdef _WIN32
    return access(path,mode&6) ? -errno : 0; /* X_OK is invalid for the CRT */
#else
    return access(path,mode&7) ? -errno : 0;
#endif
}

/* Convention adapters: sceKernel* -> Orbis error codes, POSIX -> -1 + errno. */
static int64_t sce(int64_t r) { return r<0 ? ERR(runtime_guest_errno((int)-r)) : r; }
static int64_t posix(int64_t r) { if (r<0) { *runtime_errno()=runtime_guest_errno((int)-r); return -1; } return r; }
#define PAIR(name,params,args) \
    static ABI int64_t sce_##name params { return sce(do_##name args); } \
    static ABI int64_t posix_##name params { return posix(do_##name args); }
PAIR(open,(const char *p,int f,int m),(p,f,m))
PAIR(close,(int fd),(fd))
PAIR(read,(int fd,void *b,uint64_t n),(fd,b,n))
PAIR(pread,(int fd,void *b,uint64_t n,int64_t o),(fd,b,n,o))
PAIR(write,(int fd,const void *b,uint64_t n),(fd,b,n))
PAIR(pwrite,(int fd,const void *b,uint64_t n,int64_t o),(fd,b,n,o))
PAIR(lseek,(int fd,int64_t o,int w),(fd,o,w))
PAIR(fstat,(int fd,GuestStat *s),(fd,s))
PAIR(stat,(const char *p,GuestStat *s),(p,s))
PAIR(getdents,(int fd,char *b,uint64_t n,int64_t *base),(fd,b,n,base))
PAIR(rename,(const char *a,const char *b),(a,b))
PAIR(ftruncate,(int fd,int64_t l),(fd,l))
PAIR(truncate,(const char *p,int64_t l),(p,l))
PAIR(fsync,(int fd),(fd))
static ABI int64_t posix_access(const char *p,int m) { return posix(do_access(p,m)); }
static ABI int64_t sce_mkdir(const char *p,int m) { return sce(path_op(p,0,m)); }
static ABI int64_t posix_mkdir(const char *p,int m) { return posix(path_op(p,0,m)); }
static ABI int64_t sce_rmdir(const char *p) { return sce(path_op(p,1,0)); }
static ABI int64_t posix_rmdir(const char *p) { return posix(path_op(p,1,0)); }
static ABI int64_t sce_unlink(const char *p) { return sce(path_op(p,2,0)); }
static ABI int64_t posix_unlink(const char *p) { return posix(path_op(p,2,0)); }
static ABI int32_t sce_check_reachability(const char *p) {
    GuestStat s; return (int32_t)sce(do_stat(p,&s));
}
/* Access/modification times are left to the host file system; the path must exist. */
static ABI int32_t sce_utimes(const char *p,const void *times) {
    (void)times; GuestStat s; return (int32_t)sce(do_stat(p,&s));
}

/* MLB The Show 24. fcntl: descriptor and status flags are not kept per file (the host file
 * carries its own); F_GETFD/F_GETFL report none, the setters succeed. */
static int64_t do_fcntl(int fd,int command,int64_t argument) {
    (void)argument;
    if (host_fd(fd)<0) return -EBADF;
    switch (command) {
    case 1: case 3: return 0;         /* F_GETFD, F_GETFL */
    case 2: case 4: return 0;         /* F_SETFD, F_SETFL */
    default: return -EINVAL;
    }
}
static ABI int64_t sce_fcntl(int fd,int command,int64_t argument) { return sce(do_fcntl(fd,command,argument)); }
static ABI int64_t posix_fcntl(int fd,int command,int64_t argument) { return posix(do_fcntl(fd,command,argument)); }
typedef struct { void *base; uint64_t length; } GuestIovec;
static ABI int64_t sce_pwritev(int fd,const GuestIovec *iov,int count,int64_t offset) {
    if (!iov || count<0) return ERR(22);
    int64_t total=0;
    for (int i=0;i<count;++i) {
        int64_t r=do_pwrite(fd,iov[i].base,iov[i].length,offset+total);
        if (r<0) return total ? total : sce(r);
        total+=r;
        if ((uint64_t)r<iov[i].length) break;
    }
    return total;
}
static ABI int64_t sce_getdents_plain(int fd,char *buffer,uint64_t size) { return sce(do_getdents(fd,buffer,size,NULL)); }
/* Host files have no POSIX permission bits that matter here; the path must exist. */
static ABI int32_t sce_chmod(const char *p,int mode) { (void)mode; GuestStat s; return (int32_t)sce(do_stat(p,&s)); }
/* Lightweight file system (preallocated block files): plain files on the host. Allocation, trimming
 * and attributes need nothing; writes and seeks are the ordinary ones. */
static ABI int64_t lwfs_ok(int fd) { return host_fd(fd)<0 ? ERR(9) : 0; }
static ABI int64_t lwfs_write(int fd,const void *b,uint64_t n) { return sce(do_write(fd,b,n)); }
static ABI int64_t lwfs_lseek(int fd,int64_t o,int w) { return sce(do_lseek(fd,o,w)); }

static const RuntimeExport exports[]={
    {"sceKernelFcntl",sce_fcntl}, {"fcntl",posix_fcntl}, {"sceKernelPwritev",sce_pwritev},
    {"sceKernelGetdents",sce_getdents_plain}, {"sceKernelChmod",sce_chmod},
    {"sceKernelLwfsAllocateBlock",lwfs_ok}, {"sceKernelLwfsTrimBlock",lwfs_ok},
    {"sceKernelLwfsSetAttribute",lwfs_ok}, {"sceKernelLwfsWrite",lwfs_write},
    {"sceKernelLwfsLseek",lwfs_lseek},
    {"sceKernelOpen",sce_open}, {"open",posix_open}, {"_open",posix_open},
    {"sceKernelClose",sce_close}, {"close",posix_close}, {"_close",posix_close},
    {"sceKernelRead",sce_read}, {"read",posix_read}, {"_read",posix_read},
    {"sceKernelPread",sce_pread}, {"pread",posix_pread},
    {"sceKernelWrite",sce_write}, {"write",posix_write}, {"_write",posix_write},
    {"sceKernelPwrite",sce_pwrite}, {"pwrite",posix_pwrite},
    {"sceKernelLseek",sce_lseek}, {"lseek",posix_lseek},
    {"sceKernelFstat",sce_fstat}, {"fstat",posix_fstat},
    {"sceKernelStat",sce_stat}, {"stat",posix_stat},
    {"sceKernelGetdirentries",sce_getdents}, {"getdirentries",posix_getdents},
    {"sceKernelRename",sce_rename}, {"rename",posix_rename},
    {"sceKernelFtruncate",sce_ftruncate}, {"ftruncate",posix_ftruncate},
    {"sceKernelTruncate",sce_truncate}, {"truncate",posix_truncate},
    {"sceKernelFsync",sce_fsync}, {"fsync",posix_fsync},
    {"access",posix_access}, {"sceKernelCheckReachability",sce_check_reachability},
    {"sceKernelMkdir",sce_mkdir}, {"mkdir",posix_mkdir},
    {"sceKernelRmdir",sce_rmdir}, {"rmdir",posix_rmdir},
    {"sceKernelUnlink",sce_unlink}, {"unlink",posix_unlink}, {"sceKernelUtimes",sce_utimes},
};
uintptr_t runtime_file_resolve(const char *name) { return RUNTIME_LOOKUP(exports,name); }
/* Host-side helpers for other modules (e.g. SaveData, Fios). */
int64_t runtime_file_open(const char *p,int f,int m) { return do_open(p,f,m); }
int64_t runtime_file_close(int fd) { return do_close(fd); }
int64_t runtime_file_read(int fd,void *b,uint64_t n) { return do_read(fd,b,n); }
int64_t runtime_file_pread(int fd,void *b,uint64_t n,int64_t o) { return do_pread(fd,b,n,o); }
int64_t runtime_file_write(int fd,const void *b,uint64_t n) { return do_write(fd,b,n); }
int64_t runtime_file_lseek(int fd,int64_t o,int w) { return do_lseek(fd,o,w); }
int64_t runtime_file_stat(const char *p,void *s) { return do_stat(p,s); }
int64_t runtime_file_fstat(int fd,void *s) { return do_fstat(fd,s); }
int64_t runtime_file_getdents(int fd,char *b,uint64_t n,int64_t *base) { return do_getdents(fd,b,n,base); }
int runtime_file_translate(const char *guest,char *out,size_t size) { return translate(guest,out,size); }
void runtime_file_report(void) {
    printf("Runtime: files opened=%zu, reads=%zu (%llu bytes), writes=%zu, not found=%zu\n",
           opens,reads,(unsigned long long)bytes_read,writes,missing);
}

