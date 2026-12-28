/* One March to October record, whoever is signed in.
 * With online play on the player has a personal account number, otherwise the shared one, and the game puts it into the
 * name of its record, /download0/10_<number>_0 and _1. A campaign opened under the other number is not in that record;
 * the game then marks it as invalid for good (tried 2026-12-26: key 0xffff, saved at once, no Bonus XP any more).
 * Only the name carries the number. So the personal record is opened under the shared name, which is also the one a
 * version without online play reads. A personal record from an earlier version is moved there before the game reads
 * anything. Files are only renamed, never written: each step is done or not done, and nothing is lost.
 * The personal files must not stay behind: outdated, they would count again after the next problem.
 * The other files with the number (hints seen, unlocked sounds) do no lasting harm and stay as they are.
 * Included by runtime_file.c only. */
#ifndef BB_ACCOUNT_FILES_H
#define BB_ACCOUNT_FILES_H
#define ACCOUNT_SHARED UINT64_C(0x0123456789abcdef)
#define ACCOUNT_RECORD "10_%llX_%d"
#define ACCOUNT_LARGEST 65536 /* the record has 5128 bytes */

static unsigned long long account_own; /* 0: every number keeps its own record */

/* The rule of AccountId() in gpu/bbnet/local_service.cpp: the number as it is. */
static unsigned long long account_number(void) {
    const char *text = getenv("BB_LOCAL_ACCOUNT_ID");
    if (!text || !*text || strspn(text, "0123456789") != strlen(text)) return ACCOUNT_SHARED;
    errno = 0;
    const unsigned long long value = strtoull(text, NULL, 10);
    return errno || !value || value > INT64_MAX ? ACCOUNT_SHARED : value;
}
/* The game's path, changed in place. */
static void account_redirect(char *guest, size_t size) {
    char personal[64];
    for (int i = 0; account_own && i < 2; ++i) {
        snprintf(personal, sizeof(personal), "/download0/" ACCOUNT_RECORD, account_own, i);
        if (!strcmp(guest, personal)) { snprintf(guest, size, "/download0/" ACCOUNT_RECORD, (unsigned long long)ACCOUNT_SHARED, i); return; }
    }
}

typedef struct { char path[2][1100]; long long date[2]; int there[2], newest; } AccountRecord; /* newest -1: no record */
/* The game itself takes the newer one of the two files. Full precision: they are often written in the same second. */
static int account_look_once(AccountRecord *record, const char *folder, unsigned long long number) {
    record->newest = -1;
    for (int i = 0; i < 2; ++i) {
        if ((size_t)snprintf(record->path[i], sizeof(record->path[i]), "%s/" ACCOUNT_RECORD, folder, number, i) >= sizeof(record->path[i])) return -1;
        const int look = host_presence(record->path[i]);
        if (look < 0) return -1;
        record->there[i] = look;
        if (!look) continue;
#ifdef _WIN32
        WIN32_FILE_ATTRIBUTE_DATA info;
        if (!GetFileAttributesExA(record->path[i], GetFileExInfoStandard, &info)) return -1;
        record->date[i] = (long long)((uint64_t)info.ftLastWriteTime.dwHighDateTime << 32 | info.ftLastWriteTime.dwLowDateTime);
#else
        struct stat info;
        if (stat(record->path[i], &info)) return -1;
        record->date[i] = info.st_mtim.tv_sec * 1000000000LL + info.st_mtim.tv_nsec;
#endif
        if (record->newest < 0 || record->date[i] > record->date[record->newest]) record->newest = i;
    }
    return 0;
}
static int account_look(AccountRecord *record, const char *folder, unsigned long long number) {
    const long long began = host_clock_ms();
    for (int tries = 1; account_look_once(record, folder, number); ++tries) if (host_give_up(began, tries, HOST_TRIES)) return -1;
    return 0;
}
/* Out of the way, not deleted: beside /download0, with its date in the name. */
static int account_put_aside(const AccountRecord *record, int i, const char *user) {
    char to[1200];
    snprintf(to, sizeof(to), "%s/account-files-before", user);
    mkdir(to, 0755);
    if ((size_t)snprintf(to, sizeof(to), "%s/account-files-before/%s.%lld", user, strrchr(record->path[i], '/') + 1, record->date[i]) >= sizeof(to)) return -1;
    return host_rename(record->path[i], to, HOST_TRIES);
}
/* The text of a record: 8 bytes, then {"teams":[...],"save_data":[{...,"guid":"...",...},...]}, zeros to the end. */
static int account_text(const AccountRecord *record, char *text) {
    const long long began = host_clock_ms();
    for (int tries = 1;; ++tries) {
        FILE *file = fopen(record->path[record->newest], "rb");
        const size_t size = file ? fread(text, 1, ACCOUNT_LARGEST, file) : 0;
        if (file) fclose(file);
        text[size] = 0;
        if (size > 8 && size < ACCOUNT_LARGEST) {
            memmove(text, text + 8, size - 7);
            const size_t length = strlen(text);
            return strstr(text, "\"save_data\":[") && length > 2 && !strcmp(text + length - 2, "]}") ? 0 : -1;
        }
        if (host_give_up(began, tries, HOST_TRIES)) return -1;
    }
}
/* Does the record that is to count know every campaign of the other one? If not, using it alone would make the game
 * mark a campaign that is still valid. */
static int account_knows_all(const AccountRecord *counts, const AccountRecord *other) {
    static char a[ACCOUNT_LARGEST + 1], b[ACCOUNT_LARGEST + 1];
    if (account_text(counts, a) || account_text(other, b)) return 0;
    if (!strstr(b, "\"guid\":\"")) return strstr(b, "\"save_data\":[]") != NULL; /* empty, or written in a way not known here */
    for (char *at = b; (at = strstr(at, "\"guid\":\"")); ) {
        char *end = strchr(at + 8, '"');
        if (!end) return 0;
        const char after = end[1];
        end[1] = 0;
        if (!strstr(a, at)) return 0;
        end[1] = after;
        at = end + 1;
    }
    return 1;
}
/* 0: the shared name holds the record that counts. Otherwise the personal record stays the one in use, as before. */
static int account_settle(const char *user, const char *folder, unsigned long long number) {
    AccountRecord own, shared;
    if (account_look(&own, folder, number)) return -1;
    if (own.newest < 0) return 0;
    if (account_look(&shared, folder, ACCOUNT_SHARED)) return -1;
    const int own_counts = shared.newest < 0 || own.date[own.newest] > shared.date[shared.newest];
    if (shared.newest >= 0 && !(own_counts ? account_knows_all(&own, &shared) : account_knows_all(&shared, &own))) return -1;
    if (own_counts) for (int i = 0; i < 2; ++i) if (shared.there[i] && account_put_aside(&shared, i, user)) return -1;
    /* The newest file last: until everything is moved, the personal number still has the record that counts. */
    for (int k = 0; k < 2; ++k) {
        const int i = k ? own.newest : !own.newest;
        if (!own.there[i]) continue;
        if (!own_counts) account_put_aside(&own, i, user); /* held: the next start tries again */
        else if (host_rename(own.path[i], shared.path[i], HOST_TRIES)) {
            /* Not half: a shared record with only the older state could become the one that counts by playing offline. */
            if (k && own.there[!i]) host_rename(shared.path[!i], own.path[!i], HOST_TRIES);
            return -1;
        }
    }
    fprintf(stderr, "Account files: the personal March to October record %s\n", own_counts ? "is the shared one now" : "is older, put aside");
    return 0;
}
/* Records under numbers other than the shared one and 0, which is nobody. */
typedef struct { unsigned long long number; int several; } AccountFound;
static int account_seen(void *context, const char *name, unsigned char type) {
    AccountFound *found = context;
    unsigned long long number;
    int i;
    char again[64];
    (void)type;
    if (sscanf(name, "10_%llX_%d", &number, &i) != 2 || i < 0 || i > 1 || !number || number == ACCOUNT_SHARED) return 0;
    snprintf(again, sizeof(again), ACCOUNT_RECORD, number, i);
    if (strcmp(name, again)) return 0;
    if (found->number && found->number != number) found->several = 1;
    found->number = number;
    return 0;
}
/* Before the game starts. folder: the host folder of /download0. */
static void account_files_configure(const char *user, const char *folder) {
    unsigned long long number = account_number();
    account_own = 0;
    /* Online play is off, there is no network, or this version has none: the personal number is not known, but a record
     * from a session with it can be there. Taken over only if it is clear whose: exactly one other number. */
    const int shared = number == ACCOUNT_SHARED;
    if (shared) {
        AccountFound found = {0, 0};
        if (dir_list(folder, account_seen, &found) || !found.number || found.several) return;
        number = found.number;
    }
    if (!account_settle(user, folder, number)) account_own = shared ? 0 : number;
    else fprintf(stderr, "Account files: the two March to October records stay apart, each account number uses its own\n");
}
#endif
