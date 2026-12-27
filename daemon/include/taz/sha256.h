#ifndef TAZ_SHA256_H
#define TAZ_SHA256_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C"
{
#endif

#define TAZ_SHA256_DIGEST_SIZE 32U
#define TAZ_SHA256_BLOCK_SIZE  64U

    /* One SHA-256 (FIPS 180-4) computation. The caller owns it: nothing is
     * allocated and there is no global state, so two contexts on two threads
     * never interact. Messages may be up to 2^61 - 1 bytes long on every
     * target. */
    typedef struct
    {
        uint32_t state[8];                    /* the chaining value H0..H7 */
        uint64_t length;                      /* bytes fed so far */
        uint8_t block[TAZ_SHA256_BLOCK_SIZE]; /* the last length % 64 bytes */
    } taz_sha256_ctx_t;

    /* Starts a message. */
    void taz_sha256_init(taz_sha256_ctx_t *ctx);

    /* Appends len bytes to the message: any length, at any alignment. With
     * len 0 it returns without reading data, which may then be NULL. */
    void taz_sha256_update(taz_sha256_ctx_t *ctx, const void *data, size_t len);

    /* Writes the digest of the message to out. ctx needs init before it can
     * take another message. */
    void taz_sha256_final(taz_sha256_ctx_t *ctx,
                          uint8_t out[TAZ_SHA256_DIGEST_SIZE]);

    /* init + update + final. */
    void taz_sha256(const void *data, size_t len,
                    uint8_t out[TAZ_SHA256_DIGEST_SIZE]);

#ifdef __cplusplus
}
#endif

#endif /* TAZ_SHA256_H */
