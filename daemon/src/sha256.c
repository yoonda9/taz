/* SHA-256 as FIPS 180-4 defines it; the section numbers below are its own.
 * Words are assembled from bytes by shifts, so neither the host's byte order
 * nor the input's alignment matters. */

#include "taz/sha256.h"

#include <string.h>

#define SHA256_STATE_WORDS 8U
#define SHA256_ROUNDS      64U
#define SHA256_BLOCK_WORDS 16U
#define SHA256_WORD_BYTES  4U
#define SHA256_WORD_BITS   32U
#define SHA256_BYTE_BITS   8U
#define SHA256_PAD_BYTE    0x80U

/* Padding (5.1.1) ends with the message's length in bits, a 64-bit number. */
#define SHA256_LENGTH_BYTES  8U
#define SHA256_LENGTH_OFFSET (TAZ_SHA256_BLOCK_SIZE - SHA256_LENGTH_BYTES)

/* Rotation and shift counts of the logical functions (4.1.2). */
#define SHA256_BIG0_ROT_A   2U
#define SHA256_BIG0_ROT_B   13U
#define SHA256_BIG0_ROT_C   22U
#define SHA256_BIG1_ROT_A   6U
#define SHA256_BIG1_ROT_B   11U
#define SHA256_BIG1_ROT_C   25U
#define SHA256_SMALL0_ROT_A 7U
#define SHA256_SMALL0_ROT_B 18U
#define SHA256_SMALL0_SHIFT 3U
#define SHA256_SMALL1_ROT_A 17U
#define SHA256_SMALL1_ROT_B 19U
#define SHA256_SMALL1_SHIFT 10U

/* The message schedule reaches this far back (6.2.2 step 1). */
#define SHA256_W_BACK_2  2U
#define SHA256_W_BACK_7  7U
#define SHA256_W_BACK_15 15U
#define SHA256_W_BACK_16 16U

/* Positions of the working variables a..h (6.2.2 step 2). */
enum
{
    SHA256_A,
    SHA256_B,
    SHA256_C,
    SHA256_D,
    SHA256_E,
    SHA256_F,
    SHA256_G,
    SHA256_H
};

/* Round constants (4.2.2) and initial hash value (5.3.3), typed from the
 * standard; the published example digests are what prove them. */
static const uint32_t SHA256_K[SHA256_ROUNDS] = {
    0x428a2f98U, 0x71374491U, 0xb5c0fbcfU, 0xe9b5dba5U, 0x3956c25bU,
    0x59f111f1U, 0x923f82a4U, 0xab1c5ed5U, 0xd807aa98U, 0x12835b01U,
    0x243185beU, 0x550c7dc3U, 0x72be5d74U, 0x80deb1feU, 0x9bdc06a7U,
    0xc19bf174U, 0xe49b69c1U, 0xefbe4786U, 0x0fc19dc6U, 0x240ca1ccU,
    0x2de92c6fU, 0x4a7484aaU, 0x5cb0a9dcU, 0x76f988daU, 0x983e5152U,
    0xa831c66dU, 0xb00327c8U, 0xbf597fc7U, 0xc6e00bf3U, 0xd5a79147U,
    0x06ca6351U, 0x14292967U, 0x27b70a85U, 0x2e1b2138U, 0x4d2c6dfcU,
    0x53380d13U, 0x650a7354U, 0x766a0abbU, 0x81c2c92eU, 0x92722c85U,
    0xa2bfe8a1U, 0xa81a664bU, 0xc24b8b70U, 0xc76c51a3U, 0xd192e819U,
    0xd6990624U, 0xf40e3585U, 0x106aa070U, 0x19a4c116U, 0x1e376c08U,
    0x2748774cU, 0x34b0bcb5U, 0x391c0cb3U, 0x4ed8aa4aU, 0x5b9cca4fU,
    0x682e6ff3U, 0x748f82eeU, 0x78a5636fU, 0x84c87814U, 0x8cc70208U,
    0x90befffaU, 0xa4506cebU, 0xbef9a3f7U, 0xc67178f2U};

static const uint32_t SHA256_H0[SHA256_STATE_WORDS] = {
    0x6a09e667U, 0xbb67ae85U, 0x3c6ef372U, 0xa54ff53aU,
    0x510e527fU, 0x9b05688cU, 0x1f83d9abU, 0x5be0cd19U};

/* count is 1..31. */
static uint32_t sha256_rotr(uint32_t word, uint32_t count)
{
    return (word >> count) | (word << (SHA256_WORD_BITS - count));
}

static uint32_t sha256_load_be32(const uint8_t *bytes)
{
    uint32_t word = 0U;

    for (size_t i = 0U; i < SHA256_WORD_BYTES; i++)
    {
        word = (word << SHA256_BYTE_BITS) | (uint32_t)bytes[i];
    }
    return word;
}

static void sha256_store_be32(uint8_t *out, uint32_t word)
{
    for (size_t i = SHA256_WORD_BYTES; i > 0U; i--)
    {
        out[i - 1U] = (uint8_t)word;
        word >>= SHA256_BYTE_BITS;
    }
}

/* The message schedule (6.2.2 step 1). */
static void sha256_schedule(uint32_t w[SHA256_ROUNDS], const uint8_t *block)
{
    for (size_t t = 0U; t < SHA256_BLOCK_WORDS; t++)
    {
        w[t] = sha256_load_be32(block + (t * SHA256_WORD_BYTES));
    }
    for (size_t t = SHA256_BLOCK_WORDS; t < SHA256_ROUNDS; t++)
    {
        const uint32_t early = w[t - SHA256_W_BACK_15];
        const uint32_t late = w[t - SHA256_W_BACK_2];
        const uint32_t sigma0 = sha256_rotr(early, SHA256_SMALL0_ROT_A) ^
                                sha256_rotr(early, SHA256_SMALL0_ROT_B) ^
                                (early >> SHA256_SMALL0_SHIFT);
        const uint32_t sigma1 = sha256_rotr(late, SHA256_SMALL1_ROT_A) ^
                                sha256_rotr(late, SHA256_SMALL1_ROT_B) ^
                                (late >> SHA256_SMALL1_SHIFT);

        w[t] =
            sigma1 + w[t - SHA256_W_BACK_7] + sigma0 + w[t - SHA256_W_BACK_16];
    }
}

/* The hash computation for one message block (6.2.2). */
static void sha256_compress(uint32_t state[SHA256_STATE_WORDS],
                            const uint8_t *block)
{
    uint32_t w[SHA256_ROUNDS];

    /* Only for GCC 13's analyzer, which does not see that the schedule's
     * first loop writes these words before its second reads them. */
    for (size_t t = 0U; t < SHA256_BLOCK_WORDS; t++)
    {
        w[t] = 0U;
    }
    sha256_schedule(w, block);

    uint32_t a = state[SHA256_A];
    uint32_t b = state[SHA256_B];
    uint32_t c = state[SHA256_C];
    uint32_t d = state[SHA256_D];
    uint32_t e = state[SHA256_E];
    uint32_t f = state[SHA256_F];
    uint32_t g = state[SHA256_G];
    uint32_t h = state[SHA256_H];

    for (size_t t = 0U; t < SHA256_ROUNDS; t++)
    {
        const uint32_t sum1 = sha256_rotr(e, SHA256_BIG1_ROT_A) ^
                              sha256_rotr(e, SHA256_BIG1_ROT_B) ^
                              sha256_rotr(e, SHA256_BIG1_ROT_C);
        const uint32_t choose = (e & f) ^ (~e & g);
        const uint32_t temp1 = h + sum1 + choose + SHA256_K[t] + w[t];
        const uint32_t sum0 = sha256_rotr(a, SHA256_BIG0_ROT_A) ^
                              sha256_rotr(a, SHA256_BIG0_ROT_B) ^
                              sha256_rotr(a, SHA256_BIG0_ROT_C);
        const uint32_t majority = (a & b) ^ (a & c) ^ (b & c);

        h = g;
        g = f;
        f = e;
        e = d + temp1;
        d = c;
        c = b;
        b = a;
        a = temp1 + sum0 + majority;
    }

    state[SHA256_A] += a;
    state[SHA256_B] += b;
    state[SHA256_C] += c;
    state[SHA256_D] += d;
    state[SHA256_E] += e;
    state[SHA256_F] += f;
    state[SHA256_G] += g;
    state[SHA256_H] += h;
}

void taz_sha256_init(taz_sha256_ctx_t *ctx)
{
    (void)memcpy(ctx->state, SHA256_H0, sizeof(ctx->state));
    ctx->length = 0U;
}

void taz_sha256_update(taz_sha256_ctx_t *ctx, const void *data, size_t len)
{
    if (len == 0U)
    {
        return;
    }

    const uint8_t *bytes = (const uint8_t *)data;
    const size_t used = (size_t)(ctx->length % TAZ_SHA256_BLOCK_SIZE);
    size_t left = len;

    ctx->length += (uint64_t)len;

    if (used > 0U)
    {
        const size_t room = TAZ_SHA256_BLOCK_SIZE - used;

        if (left < room)
        {
            (void)memcpy(ctx->block + used, bytes, left);
            return;
        }
        (void)memcpy(ctx->block + used, bytes, room);
        sha256_compress(ctx->state, ctx->block);
        bytes += room;
        left -= room;
    }

    while (left >= TAZ_SHA256_BLOCK_SIZE)
    {
        sha256_compress(ctx->state, bytes);
        bytes += TAZ_SHA256_BLOCK_SIZE;
        left -= TAZ_SHA256_BLOCK_SIZE;
    }
    (void)memcpy(ctx->block, bytes, left);
}

void taz_sha256_final(taz_sha256_ctx_t *ctx,
                      uint8_t out[TAZ_SHA256_DIGEST_SIZE])
{
    const uint64_t bits = ctx->length * SHA256_BYTE_BITS;
    size_t used = (size_t)(ctx->length % TAZ_SHA256_BLOCK_SIZE);

    ctx->block[used] = SHA256_PAD_BYTE;
    used++;
    if (used > SHA256_LENGTH_OFFSET)
    {
        (void)memset(ctx->block + used, 0, TAZ_SHA256_BLOCK_SIZE - used);
        sha256_compress(ctx->state, ctx->block);
        used = 0U;
    }
    (void)memset(ctx->block + used, 0, SHA256_LENGTH_OFFSET - used);
    sha256_store_be32(ctx->block + SHA256_LENGTH_OFFSET,
                      (uint32_t)(bits >> SHA256_WORD_BITS));
    sha256_store_be32(ctx->block + SHA256_LENGTH_OFFSET + SHA256_WORD_BYTES,
                      (uint32_t)bits);
    sha256_compress(ctx->state, ctx->block);

    for (size_t i = 0U; i < SHA256_STATE_WORDS; i++)
    {
        sha256_store_be32(out + (i * SHA256_WORD_BYTES), ctx->state[i]);
    }
}

void taz_sha256(const void *data, size_t len,
                uint8_t out[TAZ_SHA256_DIGEST_SIZE])
{
    taz_sha256_ctx_t ctx;

    taz_sha256_init(&ctx);
    taz_sha256_update(&ctx, data, len);
    taz_sha256_final(&ctx, out);
}
