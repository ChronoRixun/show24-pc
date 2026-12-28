/* libSceSaveData on host directories:
 *   <user>/savedata/<user id>/<title id>/<dir name>/        files the game writes
 *   <user>/savedata/<user id>/<title id>/<dir name>.sce_sys/ param.bin, icon0.png
 *   <user>/savedata/<user id>/<title id>.memory/memory.dat  SaveDataMemory
 * A mounted directory appears to the guest as /savedata0../savedata15.
 * Metadata lives beside the directory so the guest's own files are untouched. */
#define _GNU_SOURCE
#include "runtime.h"
#include "dir_list.h"
#include "host_path.h"
#include "save_replace.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <pthread.h>
#include <time.h>
#include <dirent.h>
#include <errno.h>
#include <sys/stat.h>
#include <unistd.h>
#ifndef _WIN32
#include <ftw.h>
#endif

#define ERR_PARAMETER ((int32_t)0x809F0000)
#define ERR_NOT_INITIALIZED ((int32_t)0x809F0001)
#define ERR_NOT_MOUNTED ((int32_t)0x809F0004)
#define ERR_EXISTS ((int32_t)0x809F0007)
#define ERR_NOT_FOUND ((int32_t)0x809F0008)
#define ERR_INTERNAL ((int32_t)0x809F000B)
#define ERR_MOUNT_FULL ((int32_t)0x809F000C)
#define ERR_BAD_MOUNTED ((int32_t)0x809F000D)
#define ERR_INVALID_USER ((int32_t)0x809F0011)
#define ERR_MEMORY_NOT_READY ((int32_t)0x809F0012)
#define MODE_RDONLY 1
#define MODE_CREATE 4
#define MODE_COPY_ICON 16
#define MODE_CREATE2 32
#define SLOTS 16

typedef struct { char data[10]; char pad[6]; } TitleId;
typedef struct { char data[32]; } DirName;
typedef struct { char data[16]; } MountPoint;
typedef RuntimeSaveDataParam Param;
typedef struct { int32_t user; int32_t pad; const TitleId *title; const DirName *dir; const void *fingerprint;
                 uint64_t blocks; uint32_t mode; uint8_t reserved[32]; } Mount1;
typedef struct { int32_t user; int32_t pad; const DirName *dir; uint64_t blocks; uint32_t mode;
                 uint8_t reserved[32]; int32_t pad2; } Mount2;
typedef struct { MountPoint point; uint64_t required_blocks; uint32_t unused, status; uint8_t reserved[28]; int32_t pad; } MountResult;
typedef struct { int32_t user; int32_t pad; const TitleId *title; const DirName *dir; uint32_t unused;
                 uint8_t reserved[32]; int32_t pad2; } Delete;
typedef struct { int32_t user; int32_t pad; const TitleId *title; const DirName *dir; uint32_t key, order;
                 uint8_t reserved[32]; } SearchCond;
typedef struct { uint64_t blocks, free_blocks; uint8_t reserved[32]; } SearchInfo;
typedef struct { uint32_t hits; int32_t pad; DirName *names; uint32_t names_capacity, set_count;
                 Param *params; SearchInfo *infos; uint8_t reserved[12]; int32_t pad2; } SearchResult;
typedef struct { const void *buffer; uint64_t buffer_size, data_size; uint8_t reserved[32]; } Icon;
_Static_assert(sizeof(Param)==1328,"OrbisSaveDataParam layout");
_Static_assert(sizeof(Mount1)==80 && sizeof(Mount2)==64,"OrbisSaveDataMount layouts");
_Static_assert(sizeof(MountResult)==64,"OrbisSaveDataMountResult layout");
_Static_assert(sizeof(SearchCond)==64 && sizeof(SearchResult)==56,"dir name search layouts");

static pthread_mutex_t lock=PTHREAD_MUTEX_INITIALIZER;
static int initialized;
static char title_id[16]="UNKNOWN";
static struct { int used, writable, existing, whole; uint64_t failed[8]; char host[700], meta[700]; } slots[SLOTS]; /* failed: files that could not be written to their end */
static char memory_path[720];
static uint64_t memory_size;
static size_t mounts_done, memory_writes;

/* Bloodborne "sound hack" (rainvmaker, from the Diegolix29 shadPS4 fork): the game data
 * save carries a flag at 0x204E of userdata0010; with it clear, parts of the game's audio
 * (e.g. the player's weapon sounds) never play. It is set before the game reads the save.
 * BB_SOUND_HACK=0 leaves saves untouched. */
static void bloodborne_sound_hack(void) {
    static const char *const ids[]={"CUSA00207","CUSA00208","CUSA00299","CUSA00900","CUSA01363","CUSA03014","CUSA03023","CUSA03173"};
    const char *env=getenv("BB_SOUND_HACK");
    if (env && env[0]=='0') return;
    int bloodborne=0;
    for (size_t i=0;i<sizeof(ids)/sizeof(*ids);++i) if (!strcmp(title_id,ids[i])) bloodborne=1;
    if (!bloodborne) return;
    char users[700];
    snprintf(users,sizeof(users),"%s/savedata",runtime_file_user_dir());
    DIR *dir=opendir(users);
    if (!dir) return;
    for (struct dirent *e; (e=readdir(dir));) {
        if (e->d_name[0]=='.') continue;
        char path[1100];
        snprintf(path,sizeof(path),"%s/%s/%s/SPRJ0005/userdata0010",users,e->d_name,title_id);
        FILE *f=fopen(path,"r+b");
        if (!f) continue;
        int old=fseek(f,0x204E,SEEK_SET) ? EOF : fgetc(f);
        if (old!=EOF && old!=1 && !fseek(f,0x204E,SEEK_SET)) {
            fputc(1,f);
            printf("Runtime: Bloodborne sound flag set in %s (was %d)\n",path,old);
        }
        fclose(f);
    }
    closedir(dir);
}
void runtime_savedata_configure(const char *title) {
    if (title && *title) snprintf(title_id,sizeof(title_id),"%s",title);
    bloodborne_sound_hack();
}

static int make_dirs(const char *path) {
    char buffer[700];
    snprintf(buffer,sizeof(buffer),"%s",path);
    for (char *p=buffer+1;*p;++p) if (*p=='/') { *p=0; mkdir(buffer,0755); *p='/'; }
    return mkdir(buffer,0755) && errno!=EEXIST ? -1 : 0;
}
static void root(int32_t user, const char *title, char *out, size_t size) {
    snprintf(out,size,"%s/savedata/%d/%s",runtime_file_user_dir(),user,title && *title ? title : title_id);
}
static int valid_name(const char *name, size_t max) {
    size_t n=strnlen(name,max);
    if (!n || n==max) return 0;
    for (size_t i=0;i<n;++i) if (name[i]=='/' || name[i]=='\\' || (name[i]=='.' && (i==0 || name[i-1]=='.'))) return 0;
    return 1;
}
/* The first time another program holds a file, the engine waits a second for it, and the picture can stand still
 * for that long. If it was no use, it only looks twice from then on, until the file can be used again: a save that
 * is locked for good must not stop the game over and over. */
static uint64_t given_up[64];
static pthread_mutex_t given_up_lock=PTHREAD_MUTEX_INITIALIZER;
static uint64_t *given_up_slot(const char *path, uint64_t *key) {
    *key=UINT64_C(14695981039346656037);
    for (;*path;++path) *key=(*key^(unsigned char)*path)*UINT64_C(1099511628211);
    *key|=1; /* 0 is a free place */
    return &given_up[(*key>>32)%64];
}
static int patience(const char *path) {
    uint64_t key; pthread_mutex_lock(&given_up_lock);
    int tries=*given_up_slot(path,&key)==key ? 2 : HOST_TRIES;
    pthread_mutex_unlock(&given_up_lock);
    return tries;
}
/* Passes failed on. */
static int remember(const char *path, int failed) {
    uint64_t key; pthread_mutex_lock(&given_up_lock);
    uint64_t *slot=given_up_slot(path,&key);
    if (failed) *slot=key; else if (*slot==key) *slot=0;
    pthread_mutex_unlock(&given_up_lock);
    return failed;
}
/* Beside and renamed into place: a full disk or a power cut leaves the old title, not an empty one. */
static void write_param(const char *meta, const Param *p) {
    char path[700], temp[720];
    snprintf(path,sizeof(path),"%s/param.bin",meta);
    snprintf(temp,sizeof(temp),"%s.tmp",path);
    Param copy=*p; copy.mtime=time(NULL);
    FILE *f=fopen(temp,"wb");
    int failed=!f;
    if (f) {
        if (fwrite(&copy,sizeof(copy),1,f)!=1 || fflush(f) || fsync(fileno(f))) failed=1;
        if (fclose(f)) failed=1;
        if (!failed && remember(path,host_rename(temp,path,patience(path)))) failed=1;
        if (failed) remove(temp);
    }
    if (failed) printf("Runtime: the title of a save could NOT be written, the old one stays\n");
}
/* Fills p for a change of one field. 1: the title file is there but can't be read, not even after a moment; what
 * would be written over it is unknown. */
static int param_unreadable(const char *meta, Param *p) {
    char path[700]; snprintf(path,sizeof(path),"%s/param.bin",meta);
    const long long began=host_clock_ms();
    for (int tries=1,most=patience(path);;++tries) {
        memset(p,0,sizeof(*p));
        FILE *f=fopen(path,"rb");
        if (f) {
            size_t n=fread(p,sizeof(*p),1,f); int failed=n!=1 && ferror(f); fclose(f);
            if (!failed) return 0; /* not yet known whether it can be replaced: that remembers */
        } else if (!host_presence(path)) return 0;
        if (host_give_up(began,tries,most)) return remember(path,1);
    }
}
static int read_param(const char *meta, Param *p) {
    char path[700]; snprintf(path,sizeof(path),"%s/param.bin",meta);
    memset(p,0,sizeof(*p));
    FILE *f=fopen(path,"rb");
    size_t n=0;
    if (f) { n=fread(p,sizeof(*p),1,f); fclose(f); }
    struct stat st; /* also for one that can't be opened: without a date the save would sort as the oldest */
    if (!stat(path,&st)) p->mtime=st.st_mtime;
    return n==1 ? 0 : -1;
}
#ifdef _WIN32
static int remove_tree(const char *path) { return compat_remove_tree(path); }
#else
static int remove_entry(const char *path, const struct stat *st, int flag, struct FTW *ftw) {
    (void)st; (void)flag; (void)ftw; return remove(path);
}
static int remove_tree(const char *path) {
    return nftw(path,remove_entry,16,FTW_DEPTH|FTW_PHYS) && errno!=ENOENT ? -1 : 0;
}
#endif

static int save_file_told(const char *guest, int what);
static ABI int32_t save_initialize(const void *param) {
    (void)param; initialized=1;
    runtime_file_watch_saves(save_file_told);
    return 0;
}
static ABI int32_t save_terminate(void) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    pthread_mutex_lock(&lock);
    for (int i=0;i<SLOTS;++i) if (slots[i].used && slots[i].writable) { slots[i].writable=0; runtime_change_end(); }
    pthread_mutex_unlock(&lock);
    initialized=0; return 0;
}
/* Can the files of a save be read? If not, the game takes it for a broken one and writes a new one over it, under
 * the same name (Show 23's settings, tried 2026-12-25). The first and the last byte: a cloud folder or a bad drive
 * lets a file be opened and fails later. */
static int content_entry(void *context, const char *name, unsigned char type) {
    (void)type;
    if (!strcmp(name,".") || !strcmp(name,"..")) return 0;
    const int over=save_left_over(name) ? save_ready_finish(context,name) : SAVE_WAITS;
    if (over!=SAVE_WAITS) return over;
    char path[1400],ready[1430]; struct stat st;
    if ((size_t)snprintf(path,sizeof(path),"%s/%s",(const char *)context,name)>=sizeof(path)) return 0;
    if (save_waits(path,ready,sizeof(ready))) return 0; /* the game gets that one, and it has its own turn here */
    if (!stat(path,&st) && S_ISDIR(st.st_mode)) return dir_list(path,content_entry,path);
    FILE *f=fopen(path,"rb");
    if (!f) return host_presence(path) ? EACCES : 0;
    errno=0;
    int failed=fgetc(f)==EOF && ferror(f);
    if (!failed && !fseek(f,-1,SEEK_END)) failed=fgetc(f)==EOF && ferror(f);
    failed=!failed ? 0 : errno==EACCES ? EACCES : EIO; /* EACCES: another program has locked this part */
    fclose(f);
    return failed;
}
static int content_unreadable(char *host) {
    const long long began=host_clock_ms();
    for (int tries=1,most=patience(host);;++tries) {
        int error=dir_list(host,content_entry,host);
        if (!error || error==ENOENT) return remember(host,0);
        /* A read error does not pass by waiting. */
        if (error==EIO || host_give_up(began,tries,most)) return remember(host,error);
    }
}
/* A save the game could not read, it replaces with its own default values and writes those a little later. By then the
 * other program may have let go of the file, and the good save would be written over after all. So a save that could not
 * be read, not even after a second, stays closed until the next start: for writing, and for reading, too, or somebody
 * plays for hours in a career that can't be saved. New names are not affected. */
enum { SAVE_NEW, SAVE_GOOD, SAVE_MISSED, SAVE_CLOSED }; /* MISSED: was good, a later read failed, but it stays open */
typedef struct { uint64_t key; int state; } KnownSave;
static KnownSave *known_saves; /* grows: one that is forgotten would count as new, and not as closed */
static size_t known_count, known_room;
static int search_failed; /* the save folder itself could not be read: the game has missed every save it had not opened */
static int save_state(const char *host, int set) {
    uint64_t key=UINT64_C(14695981039346656037);
    for (const char *p=host;*p;++p) key=(key^(unsigned char)*p)*UINT64_C(1099511628211);
    pthread_mutex_lock(&given_up_lock);
    size_t i=0;
    while (i<known_count && known_saves[i].key!=key) ++i;
    int state=i<known_count ? known_saves[i].state : search_failed ? SAVE_CLOSED : SAVE_NEW;
    if (set>=0) {
        if (i==known_count && known_count==known_room) {
            const size_t room=known_room ? known_room*2 : 512;
            KnownSave *more=realloc(known_saves,room*sizeof(*more));
            if (more) { known_saves=more; known_room=room; }
            else search_failed=1; /* can't be remembered: every save that isn't known counts as closed */
        }
        if (i==known_count && known_count<known_room) known_saves[known_count++].key=key;
        if (i<known_count) known_saves[i].state=set;
    }
    pthread_mutex_unlock(&given_up_lock);
    return state;
}
/* Kinds of saves that stay open after a failed read in the middle of a session, so that the progress can still be saved.
 * None yet: only kinds for which a run of THIS game has shown that it does not write default values then. */
static const char *const progress_saves[]={NULL};
/* One that was fine earlier in this session: progress the game has loaded stays open, or it could not be saved any more.
 * Everything else closes: the game reads it again and again and has default values. */
static int32_t save_not_read(const char *host, int reading) {
    const char *slash=strrchr(host,'/'), *name=slash ? slash+1 : host;
    int progress=0;
    for (size_t i=0;progress_saves[i];++i) progress|=!strncmp(name,progress_saves[i],strlen(progress_saves[i]));
    const int state=save_state(host,-1);
    if ((state==SAVE_GOOD || state==SAVE_MISSED) && (progress || !reading)) { save_state(host,SAVE_MISSED); return ERR_INTERNAL; }
    if (save_state(host,SAVE_CLOSED)!=SAVE_CLOSED) printf("Runtime: save data '%s' stays closed until the next start\n",name);
    return ERR_INTERNAL;
}
/* A complete one that waits stays; the file layer knows them. */
static int remove_new(void *folder, const char *name, unsigned char type) {
    char path[1400];
    snprintf(path,sizeof(path),"%s/%s",(const char *)folder,name);
    return save_ends(name,".new") && runtime_file_save_waits(path) ? 0 : save_new_remove(folder,name,type);
}
static int32_t mount_now(int32_t user, const char *title, const DirName *dir, uint32_t mode, MountResult *result) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (user<0) return ERR_INVALID_USER;
    if (!dir || !result || !valid_name(dir->data,sizeof(dir->data))) return ERR_PARAMETER;
    char base[600], host[640], meta[680];
    root(user,title,base,sizeof(base));
    snprintf(host,sizeof(host),"%s/%s",base,dir->data);
    snprintf(meta,sizeof(meta),"%s/%s.sce_sys",base,dir->data);
    runtime_file_saves_finish();
    struct stat st;
    /* A save that can't be looked at is not a new one: nothing is created or written over it. */
    int presence=host_presence(host);
    if (presence<0 || (presence && (stat(host,&st) || !S_ISDIR(st.st_mode)))) {
        printf("Runtime: save data '%s' is there but can NOT be read: the game gets an error, nothing is written\n",dir->data);
        return save_not_read(host,(mode & MODE_RDONLY)!=0);
    }
    int exists=presence;
    if ((mode & MODE_CREATE) && exists) return ERR_EXISTS;
    if (!(mode & (MODE_CREATE|MODE_CREATE2)) && !exists) return ERR_NOT_FOUND;
    if (exists && save_state(host,-1)==SAVE_CLOSED) {
        printf("Runtime: save data '%s' could not be read before and stays closed until the next start\n",dir->data);
        return ERR_INTERNAL;
    }
    const int held=exists ? content_unreadable(host) : 0;
    /* Another program holds a save the game has had whole in this session: what the game writes now is the player's own, and
     * it is written beside the old file, which nobody has to let go for that. It waits there (save_replace.h). Not after a failed load: then the game can have
     * begun anew under the same name. */
    const int beside=held==EACCES && !(mode & MODE_RDONLY) && save_replace_on() && save_state(host,-1)==SAVE_GOOD;
    if (held && !beside) {
        printf("Runtime: the content of save data '%s' can NOT be read: the game gets an error, nothing is written\n",dir->data);
        return save_not_read(host,(mode & MODE_RDONLY)!=0);
    }
    if (beside) printf("Runtime: another program holds save data '%s'; the game saves all the same\n",dir->data);
    pthread_mutex_lock(&lock);
    int slot=-1;
    for (int i=0;i<SLOTS;++i) {
        if (slots[i].used && !strcmp(slots[i].host,host)) { pthread_mutex_unlock(&lock); return ERR_BAD_MOUNTED; }
        if (!slots[i].used && slot<0) slot=i;
    }
    if (slot<0) { pthread_mutex_unlock(&lock); return ERR_MOUNT_FULL; }
    char point[32];
    snprintf(point,sizeof(point),"/savedata%d",slot&15);
    /* The mount point must exist in the file layer before the game is told it is mounted. */
    if (runtime_file_mount(point,host)) { pthread_mutex_unlock(&lock); return ERR_MOUNT_FULL; }
    if (!exists && (make_dirs(host) || make_dirs(meta))) {
        runtime_file_unmount(point); pthread_mutex_unlock(&lock); return ERR_INTERNAL;
    }
    if (!exists) { Param empty={0}; write_param(meta,&empty); }
    else if (!(mode & MODE_RDONLY)) make_dirs(meta); /* copied by hand without its second folder: title and picture need it */
    slots[slot].used=1;
    slots[slot].writable=!(mode & MODE_RDONLY);
    slots[slot].existing=exists;
    slots[slot].whole=0;
    memset(slots[slot].failed,0,sizeof(slots[slot].failed));
    snprintf(slots[slot].host,sizeof(slots[slot].host),"%s",host);
    snprintf(slots[slot].meta,sizeof(slots[slot].meta),"%s",meta);
    memset(result,0,sizeof(*result));
    memcpy(result->point.data,point,strlen(point)+1);
    result->status=exists ? 0 : 1; /* CREATED */
    ++mounts_done;
    pthread_mutex_unlock(&lock);
    if (!exists) save_state(host,SAVE_GOOD); /* the game's own from the start */
    else if (!(mode & MODE_RDONLY)) dir_list(host,remove_new,host);
    printf("Runtime: save data '%s' mounted at %s (%s%s)\n",dir->data,result->point.data,
           exists ? "existing" : "created",(mode & MODE_RDONLY) ? ", read-only" : "");
    return 0;
}
/* A save is in progress while its folder is open for writing: the game writes its files between mount and unmount. */
static int32_t mount(int32_t user, const char *title, const DirName *dir, uint32_t mode, MountResult *result) {
    if (mode & MODE_RDONLY) return mount_now(user,title,dir,mode,result);
    runtime_change_begin();
    const int32_t error=mount_now(user,title,dir,mode,result);
    if (error) runtime_change_end(); /* else when it is unmounted */
    return error;
}
static ABI int32_t save_mount(const Mount1 *m, MountResult *result) {
    if (!m) return ERR_PARAMETER;
    return mount(m->user,m->title ? m->title->data : NULL,m->dir,m->mode,result);
}
static ABI int32_t save_mount2(const Mount2 *m, MountResult *result) {
    if (!m) return ERR_PARAMETER;
    return mount(m->user,NULL,m->dir,m->mode,result);
}
static int slot_of(const MountPoint *point) {
    if (!point || strncmp(point->data,"/savedata",9)) return -1;
    int slot=atoi(point->data+9);
    return slot>=0 && slot<SLOTS && slots[slot].used ? slot : -1;
}
/* A file that is written well after all has not failed any more; that says nothing about the others in the save. */
/* Only failed WRITES count here, never a failed read: one place that loads does look at what the unmount answers (0xea7b5d). */
static void note_written(uint64_t failed[8], const char *guest, int bad) {
    uint64_t key; given_up_slot(guest,&key);
    for (int i=0;i<8;++i) if (failed[i]==key) failed[i]=0;
    for (int i=0;bad && i<8;++i) if (!failed[i]) { failed[i]=key; bad=0; }
}
/* From the file layer, for a file in an open save. 1 refuses. */
static int save_file_told(const char *guest, int what) {
    char point[sizeof(MountPoint)]={0}, host[700];
    const char *end=strchr(guest+1,'/');
    size_t n=end ? (size_t)(end-guest) : strlen(guest);
    if (n>=sizeof(point)) return 0;
    memcpy(point,guest,n);
    pthread_mutex_lock(&lock);
    int slot=slot_of((const MountPoint *)point);
    if (slot>=0) snprintf(host,sizeof(host),"%s",slots[slot].host);
    if (slot>=0 && (what==SAVE_FILE_FAILED || what==SAVE_FILE_SAVED)) note_written(slots[slot].failed,guest,what==SAVE_FILE_FAILED);
    /* 1: the game has had a file of it from beginning to end, or has written one; -1: something failed, whatever else went
     * well. One file stands for the whole save: these games keep everything in SAVE_000.dat. */
    if (slot>=0 && what!=SAVE_FILE_ASK) slots[slot].whole=what==SAVE_FILE_NOT_READ || what==SAVE_FILE_FAILED || slots[slot].whole<0 ? -1 : 1;
    pthread_mutex_unlock(&lock);
    if (slot<0 || what>=SAVE_FILE_FAILED) return 0;
    if (what==SAVE_FILE_ASK) return save_state(host,-1)==SAVE_CLOSED;
    printf("Runtime: %s could NOT be read\n",guest);
    save_not_read(host,1);
    return 0;
}
static ABI int32_t save_umount(const MountPoint *point) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    pthread_mutex_lock(&lock);
    int slot=slot_of(point), failed=0;
    if (slot>=0) {
        if (slots[slot].writable) runtime_change_end();
        if (runtime_file_gap(point->data)) { save_not_read(slots[slot].host,1); slots[slot].whole=-1; }
        failed=runtime_file_unmount(point->data); slots[slot].used=slots[slot].writable=0;
        for (int i=0;i<8;++i) failed|=slots[slot].failed[i]!=0;
        if (save_state(slots[slot].host,-1)==SAVE_NEW) save_state(slots[slot].host,SAVE_GOOD); /* opened and closed without a failed read */
        /* Missed once, but whole again since: what the game writes now is the player's own again. */
        if (save_state(slots[slot].host,-1)==SAVE_MISSED && slots[slot].whole>0) save_state(slots[slot].host,SAVE_GOOD);
    }
    pthread_mutex_unlock(&lock);
    /* A file that failed when it was closed, or that was never closed. True, but it helps nobody yet: Show 24 looks neither
     * at what close() says nor at this (0xea64cb: "done" is written right behind the call). Only a message of our own can
     * tell the player. Nothing is mounted any more all the same. */
    return slot<0 ? ERR_NOT_FOUND : failed ? ERR_INTERNAL : 0;
}
/* The game gives a failed save its new title and picture all the same: old content would look like the newest save. */
static int keeps_title(int slot) {
    uint64_t any=0;
    for (int i=0;i<8;++i) any|=slots[slot].failed[i];
    return any && slots[slot].existing;
}
static ABI int32_t save_set_param(const MountPoint *point, uint32_t type, const void *buffer, uint64_t size) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (!buffer) return ERR_PARAMETER;
    pthread_mutex_lock(&lock);
    int slot=slot_of(point);
    if (slot<0) { pthread_mutex_unlock(&lock); return ERR_NOT_MOUNTED; }
    if (keeps_title(slot)) {
        printf("Runtime: this save failed; it keeps its old content, title and date\n");
        pthread_mutex_unlock(&lock);
        return 0;
    }
    Param p={0};
    if (type && param_unreadable(slots[slot].meta,&p)) {
        /* One new field on top of zeros would cost the save its title. The save itself is not affected. */
        printf("Runtime: the title of a save can NOT be read and is left as it is\n");
        pthread_mutex_unlock(&lock);
        return 0;
    }
    switch (type) {
    case 0: if (size<sizeof(Param)) goto bad; memcpy(&p,buffer,sizeof(p)); break;     /* ALL */
    case 1: snprintf(p.title,sizeof(p.title),"%.*s",(int)size,(const char *)buffer); break;
    case 2: snprintf(p.subtitle,sizeof(p.subtitle),"%.*s",(int)size,(const char *)buffer); break;
    case 3: snprintf(p.detail,sizeof(p.detail),"%.*s",(int)size,(const char *)buffer); break;
    case 4: if (size<4) goto bad; memcpy(&p.user_param,buffer,4); break;
    default: goto bad;
    }
    write_param(slots[slot].meta,&p);
    pthread_mutex_unlock(&lock);
    return 0;
bad:
    pthread_mutex_unlock(&lock);
    return ERR_PARAMETER;
}
static ABI int32_t save_icon(const MountPoint *point, const Icon *icon) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (!icon || !icon->buffer) return ERR_PARAMETER;
    pthread_mutex_lock(&lock);
    int slot=slot_of(point);
    int32_t r=ERR_NOT_MOUNTED;
    if (slot>=0 && keeps_title(slot)) r=0;
    else if (slot>=0) {
        char path[700]; snprintf(path,sizeof(path),"%s/icon0.png",slots[slot].meta);
        FILE *f=fopen(path,"wb");
        int written=f && fwrite(icon->buffer,1,icon->data_size,f)==icon->data_size;
        if (f && fclose(f)) written=0;
        /* No error for the game: it would never close the save then, and every later one of this name would fail. */
        if (!written) printf("Runtime: the picture of a save can NOT be written; the save itself is not affected\n");
        r=0;
    }
    pthread_mutex_unlock(&lock);
    return r;
}
static int32_t delete_now(const Delete *d) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (!d || !d->dir || !valid_name(d->dir->data,sizeof(d->dir->data))) return ERR_PARAMETER;
    char base[600], host[640], meta[680];
    root(d->user,d->title ? d->title->data : NULL,base,sizeof(base));
    snprintf(host,sizeof(host),"%s/%s",base,d->dir->data);
    snprintf(meta,sizeof(meta),"%s/%s.sce_sys",base,d->dir->data);
    struct stat st;
    if (stat(host,&st)) return ERR_NOT_FOUND;
    printf("Runtime: the game deletes save data '%s'\n",d->dir->data);
    /* It only looks damaged to the game, because another program held it. */
    if (save_state(host,-1)>=SAVE_MISSED) {
        printf("Runtime: save data '%s' could not be read before and is NOT deleted; possible after the next start\n",d->dir->data);
        return 0;
    }
    /* Renamed first: that fails as a whole if a file in it is in use, instead of leaving half a save. The search
     * passes over names with a dot at the front; what could not be removed goes with a later deletion. */
    char gone[700];
    for (int n=0;n<100;++n) {
        snprintf(gone,sizeof(gone),"%s/.deleted%d-%s",base,n,d->dir->data);
        remove_tree(gone);
        if (!host_presence(gone)) break;
    }
    int failed=host_rename(host,gone,HOST_TRIES)!=0;
    if (!failed) { remove_tree(gone); remove_tree(meta); save_state(host,SAVE_NEW); } /* deleted on purpose: the name is free */
    if (!failed) printf("Runtime: save data '%s' deleted%s\n",d->dir->data,
                        host_presence(gone) ? "; some of its files are in use and go later" : "");
    /* The game is still told that it worked, as before: how it takes a failure here has not been tried. */
    else printf("Runtime: save data '%s' could NOT be deleted, a file is in use or protected: it is left as it was\n",
                d->dir->data);
    return 0;
}
static ABI int32_t save_delete(const Delete *d) {
    runtime_change_begin();
    const int32_t error=delete_now(d);
    runtime_change_end();
    return error;
}
RuntimeSaveDataEntry *runtime_savedata_list(int32_t user, const char *title, const char (*names)[32],
                                           uint32_t count, uint32_t *found) {
    *found=0;
    if (!names || !count) return NULL;
    RuntimeSaveDataEntry *entries=calloc(count,sizeof(*entries));
    if (!entries) return NULL;
    char base[600];
    root(user,title,base,sizeof(base));
    for (uint32_t i=0;i<count;++i) {
        const char *name=names[i];
        if (!valid_name(name,sizeof(names[i]))) continue;
        char host[640], meta[680];
        snprintf(host,sizeof(host),"%s/%s",base,name);
        struct stat st;
        int presence=host_presence(host); /* one that can't be read stays in the list */
        if (!presence || (presence>0 && !stat(host,&st) && !S_ISDIR(st.st_mode))) continue;
        snprintf(meta,sizeof(meta),"%s/%s.sce_sys",base,name);
        RuntimeSaveDataEntry *entry=&entries[(*found)++];
        memcpy(entry->dir,name,sizeof(entry->dir));
        read_param(meta,&entry->param);
        entry->param.title[sizeof(entry->param.title)-1]=0;
    }
    return entries;
}
/* SQL-LIKE pattern: % any run, _ one character. */
static int like(const char *s, const char *p) {
    if (!*p) return !*s;
    if (*p=='%') { for (;;++s) { if (like(s,p+1)) return 1; if (!*s) return 0; } }
    return *s && (*p=='_' || *p==*s) && like(s+1,p+1);
}
typedef struct { char name[32]; Param param; } Entry;
static uint32_t sort_key, sort_order;
static int compare(const void *a, const void *b) {
    const Entry *x=a, *y=b;
    int c = sort_key==1 ? (x->param.user_param>y->param.user_param)-(x->param.user_param<y->param.user_param)
          : sort_key==3 ? (x->param.mtime>y->param.mtime)-(x->param.mtime<y->param.mtime)
          : strcmp(x->name,y->name);
    return sort_order ? -c : c;
}
typedef struct { const SearchCond *cond; const char *base; Entry *entries; size_t count, capacity; } Search;
static int search_entry(void *context, const char *name, unsigned char type) {
    (void)type;
    Search *s=context;
    size_t n=strlen(name);
    if (name[0]=='.' || n>=32 || (n>8 && !strcmp(name+n-8,".sce_sys"))) return 0;
    if (s->cond->dir && s->cond->dir->data[0] && !like(name,s->cond->dir->data)) return 0;
    if (s->count==s->capacity) {
        size_t capacity=s->capacity ? s->capacity*2 : 16;
        Entry *grown=realloc(s->entries,capacity*sizeof(*grown));
        if (!grown) return ENOMEM;
        s->entries=grown; s->capacity=capacity;
    }
    Entry *entry=&s->entries[s->count++];
    snprintf(entry->name,sizeof(entry->name),"%s",name);
    char meta[680]; snprintf(meta,sizeof(meta),"%s/%s.sce_sys",s->base,name);
    /* A save whose title can't be read stays in the list, without the title. */
    read_param(meta,&entry->param);
    return 0;
}
/* One line when the answer changes, so a player's log shows whether the saves were found. */
static void note_search(const char *serial, const char *pattern, int error, size_t count) {
    static char last_pattern[40];
    static size_t last_count;
    static int last_error=-1;
    static unsigned lines, error_lines; /* counted apart: many searches must not silence a later error */
    if (error==last_error && count==last_count && !strcmp(pattern,last_pattern)) return;
    last_error=error; last_count=count;
    snprintf(last_pattern,sizeof(last_pattern),"%s",pattern);
    if (error) {
        if (error_lines++<100)
            printf("Runtime: the save folder of %s could NOT be read (%s): the game gets an error, not an empty list\n",
                   serial,strerror(error));
    } else if (lines++<100)
        printf("Runtime: save search of %s for '%s': %zu found\n",serial,pattern,count);
}
static ABI int32_t save_search(const SearchCond *cond, SearchResult *result) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (!cond || !result) return ERR_PARAMETER;
    char base[600];
    const char *serial=cond->title && cond->title->data[0] ? cond->title->data : NULL;
    root(cond->user,serial,base,sizeof(base));
    Search found={.cond=cond,.base=base};
    int error;
    const long long began=host_clock_ms();
    for (int tries=1,most=patience(base);;++tries) {
        found.count=0;
        error=dir_list(base,search_entry,&found);
        if (!error || error==ENOENT || error==EIO || host_give_up(began,tries,most)) break;
    }
    remember(base,error && error!=ENOENT);
    /* No save folder yet is a new player. One behind a link whose drive is gone is not, nor is a user folder that
     * vanished: the engine made it at the start. */
    if (error==ENOENT) error=host_presence(base) || host_presence(runtime_file_user_dir())!=1 ? EIO : 0;
    char pattern[33]="%";
    if (cond->dir && cond->dir->data[0]) snprintf(pattern,sizeof(pattern),"%.32s",cond->dir->data);
    pthread_mutex_lock(&lock);
    note_search(serial ? serial : title_id,pattern,error,found.count);
    pthread_mutex_unlock(&lock);
    if (error) {
        free(found.entries);
        result->hits=result->set_count=0;
        pthread_mutex_lock(&given_up_lock);
        search_failed=1;
        pthread_mutex_unlock(&given_up_lock);
        return ERR_INTERNAL;
    }
    Entry *entries=found.entries; size_t count=found.count;
    sort_key=cond->key; sort_order=cond->order;
    if (count) qsort(entries,count,sizeof(*entries),compare);
    result->hits=(uint32_t)count;
    uint32_t set=count<result->names_capacity ? (uint32_t)count : result->names_capacity;
    for (uint32_t i=0;i<set;++i) {
        if (result->names) memcpy(result->names[i].data,entries[i].name,32);
        if (result->params) result->params[i]=entries[i].param;
        if (result->infos) { memset(&result->infos[i],0,sizeof(SearchInfo)); result->infos[i].blocks=32768; result->infos[i].free_blocks=16384; }
    }
    result->set_count=set;
    free(entries);
    return 0;
}
/* SaveDataMemory: one fixed-size blob per user/title. */
static int32_t memory_setup_now(int32_t user, uint64_t size, const Param *param) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (!size) return ERR_PARAMETER;
    char base[600], dir[640];
    root(user,NULL,base,sizeof(base));
    snprintf(dir,sizeof(dir),"%s.memory",base);
    if (make_dirs(dir)) return ERR_INTERNAL;
    pthread_mutex_lock(&lock);
    snprintf(memory_path,sizeof(memory_path),"%s/memory.dat",dir);
    FILE *f=fopen(memory_path,"r+b");
    if (!f && host_presence(memory_path)) printf("Runtime: save data memory is there but can NOT be opened, it is left as it is\n");
    else if (!f) f=fopen(memory_path,"w+b"); /* empties the file: only for a new one */
    int32_t r=ERR_INTERNAL;
    if (f) {
        fseek(f,0,SEEK_END);
        if ((uint64_t)ftell(f)<size && ftruncate(fileno(f),(off_t)size)) goto done;
        memory_size=size; r=0;
    done:
        fclose(f);
    }
    if (!r && param) write_param(dir,param);
    pthread_mutex_unlock(&lock);
    if (!r) printf("Runtime: save data memory ready (%llu bytes)\n",(unsigned long long)size);
    return r;
}
static ABI int32_t memory_setup(int32_t user, uint64_t size, const Param *param) {
    runtime_change_begin();
    const int32_t error=memory_setup_now(user,size,param);
    runtime_change_end();
    return error;
}
static int32_t memory_io(void *buffer, uint64_t size, int64_t offset, int write) {
    if (!initialized) return ERR_NOT_INITIALIZED;
    if (!buffer || offset<0) return ERR_PARAMETER;
    pthread_mutex_lock(&lock);
    if (!memory_size) { pthread_mutex_unlock(&lock); return ERR_MEMORY_NOT_READY; }
    if ((uint64_t)offset+size>memory_size) { pthread_mutex_unlock(&lock); return ERR_PARAMETER; }
    FILE *f=fopen(memory_path,"r+b");
    int32_t r=ERR_INTERNAL;
    if (f && !fseek(f,offset,SEEK_SET) &&
        (write ? fwrite(buffer,1,size,f) : fread(buffer,1,size,f))==size) r=0;
    if (f) fclose(f);
    if (!r && write) ++memory_writes;
    pthread_mutex_unlock(&lock);
    return r;
}
static ABI int32_t memory_get(int32_t user, void *buffer, uint64_t size, int64_t offset) { (void)user; return memory_io(buffer,size,offset,0); }
static ABI int32_t memory_set(int32_t user, void *buffer, uint64_t size, int64_t offset) {
    (void)user;
    runtime_change_begin();
    const int32_t error=memory_io(buffer,size,offset,1);
    runtime_change_end();
    return error;
}

static const RuntimeExport exports[]={
    {"sceSaveDataInitialize",save_initialize}, {"sceSaveDataInitialize2",save_initialize},
    {"sceSaveDataInitialize3",save_initialize}, {"sceSaveDataTerminate",save_terminate},
    {"sceSaveDataMount",save_mount}, {"sceSaveDataMount2",save_mount2}, {"sceSaveDataUmount",save_umount},
    {"sceSaveDataSetParam",save_set_param}, {"sceSaveDataSaveIcon",save_icon}, {"sceSaveDataDelete",save_delete},
    {"sceSaveDataDirNameSearch",save_search},
    {"sceSaveDataSetupSaveDataMemory",memory_setup}, {"sceSaveDataGetSaveDataMemory",memory_get},
    {"sceSaveDataSetSaveDataMemory",memory_set},
};
uintptr_t runtime_savedata_resolve(const char *name) { return RUNTIME_LOOKUP(exports,name); }
void runtime_savedata_report(void) { printf("Runtime: save data mounts=%zu, memory writes=%zu\n",mounts_done,memory_writes); }

