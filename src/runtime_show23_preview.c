#include "show23_preview.h"

#include <openssl/evp.h>
#include <string.h>

bool show23_preview_patch(unsigned char *bytes, size_t size)
{
    static const size_t query_offset = 0x360a25;
    static const unsigned char base_sha256[32] = {
        0x4c, 0x1d, 0x3b, 0xb2, 0xcd, 0xcd, 0x87, 0x0a, 0xd3, 0xcf, 0xe2, 0x25, 0x9d, 0xf6, 0x06, 0x36,
        0x04, 0x0f, 0xa2, 0xf1, 0x6d, 0xa5, 0x33, 0xbb, 0xac, 0xa6, 0xbe, 0x79, 0xd6, 0x29, 0xa7, 0x54,
    };
    static const char original_query[] =
        "[ONLINE.DATA_P.rewards.reward[ONLINE.IDXStash.VALUE].item.item_exclusives]";
    /* The calls at 0x3578c0 and 0x3579d8 share this string. Their argument offsets
     * stay valid because the replacement includes the original span's padding. */
    static const char replacement[] = "[ONLINE.DATA_P_CURRENT_REWARD.item_exclusives]";
    _Static_assert(sizeof(replacement) <= sizeof(original_query), "preview query must fit");

    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned int digest_size;
    if (!bytes || size != SHOW23_FRONTEND_SIZE ||
        memcmp(bytes + query_offset, original_query, sizeof(original_query)) != 0 ||
        EVP_Digest(bytes, size, digest, &digest_size, EVP_sha256(), NULL) != 1 ||
        digest_size != sizeof(base_sha256) || memcmp(digest, base_sha256, digest_size) != 0) {
        return false;
    }
    memcpy(bytes + query_offset, replacement, sizeof(replacement));
    memset(bytes + query_offset + sizeof(replacement), 0,
           sizeof(original_query) - sizeof(replacement));
    return true;
}
