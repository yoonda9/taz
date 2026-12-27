// Unit tests for taz/sha256.h against the FIPS 180-4 example messages, with
// the expected digests computed independently (Python's hashlib).

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <iterator>
#include <string>
#include <string_view>

#include <gtest/gtest.h>

#include "taz/sha256.h"

namespace
{

using Digest = std::array<uint8_t, TAZ_SHA256_DIGEST_SIZE>;

constexpr std::string_view kEmptyHex =
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
constexpr std::string_view kAbcHex =
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
// The 448-bit example: 56 bytes, so the length does not fit its block.
constexpr std::string_view kMessage448 =
    "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
constexpr std::string_view k448Hex =
    "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1";
constexpr std::string_view kMessage896 =
    "abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmn"
    "hijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu";
constexpr std::string_view k896Hex =
    "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1";
constexpr size_t kMillion = 1000000U;
constexpr std::string_view kMillionAHex =
    "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0";
constexpr size_t kPieceLen = 997U; // not a divisor of the block size

// Digests of Pattern(n), the message whose byte i is i & 0xFF.
struct LengthDigest
{
    size_t len;
    std::string_view hex;
};
constexpr std::array<LengthDigest, 6> kNamedLengths{{
    {55U, "463eb28e72f82e0a96c0a4cc53690c571281131f672aa229e0d45ae59b598b59"},
    {56U, "da2ae4d6b36748f2a318f23e7ab1dfdf45acdc9d049bd80e59de82a60895f562"},
    {63U, "29af2686fd53374a36b0846694cc342177e428d1647515f078784d69cdb9e488"},
    {64U, "fdeab9acf3710362bd2658cdc9a29e8f9c757fcf9811603a8c447cd1d9151108"},
    {119U, "da18797ed7c3a777f0847f429724a2d8cd5138e6ed2895c3fa1a6d39d18f7ec6"},
    {120U, "f52b23db1fbb6ded89ef42a23ce0c8922c45f25c50b568a93bf1c075420bbb7c"},
}};
// SHA-256 of the digests of Pattern(0) .. Pattern(256), concatenated.
constexpr size_t kSweepMax = 256U;
constexpr std::string_view kSweepHex =
    "35970715cb0d62a006d72921e886dd4ea67151affe64b55164397fe5bb5c1730";
constexpr size_t kSplitLen = 200U; // more than three blocks
constexpr size_t kOffsets = 8U;

// The chaining value after 2^29 - 64 zero bytes: one block short of 2^32 bits.
// A wrong value here can only fail the two rows that resume from it.
constexpr std::array<uint32_t, 8> kZeroMidstate{
    0x70e51bf9U, 0x7a691b70U, 0x8432a251U, 0xdf0e6d25U,
    0xeb7d37d9U, 0x13df91feU, 0xc58549eaU, 0x81461308U};
constexpr uint64_t kZeroMidstateLen = (1ULL << 29U) - TAZ_SHA256_BLOCK_SIZE;
// 2^29 zero bytes, and the same followed by "abc".
constexpr std::string_view kZeros2To29Hex =
    "9acca8e8c22201155389f65abbf6bc9723edc7384ead80503839f49dcc56d767";
constexpr std::string_view kZeros2To29AbcHex =
    "717dbb38e902c8ccfec58bd3ad0c34913fab4850d86992ad326ed3ada0382653";

std::string Pattern(size_t len)
{
    std::string out(len, '\0');

    for (size_t i = 0U; i < len; i++)
    {
        out[i] = static_cast<char>(i & 0xFFU);
    }
    return out;
}

std::string Hex(const Digest &digest)
{
    constexpr std::string_view digits = "0123456789abcdef";
    std::string out;

    for (const uint8_t byte : digest)
    {
        out += digits[byte >> 4U];
        out += digits[byte & 0x0FU];
    }
    return out;
}

std::string OneShot(std::string_view message)
{
    Digest digest{};

    taz_sha256(message.data(), message.size(), digest.data());
    return Hex(digest);
}

std::string Streamed(std::string_view message, size_t piece)
{
    taz_sha256_ctx_t ctx;
    Digest digest{};

    taz_sha256_init(&ctx);
    for (size_t off = 0U; off < message.size(); off += piece)
    {
        const std::string_view part = message.substr(off, piece);

        taz_sha256_update(&ctx, part.data(), part.size());
    }
    taz_sha256_final(&ctx, digest.data());
    return Hex(digest);
}

// Resumes from kZeroMidstate, appends tail in one call and finishes.
std::string FromZeroMidstate(std::string_view tail)
{
    taz_sha256_ctx_t ctx;
    Digest digest{};

    taz_sha256_init(&ctx);
    std::copy(kZeroMidstate.begin(), kZeroMidstate.end(),
              std::begin(ctx.state));
    ctx.length = kZeroMidstateLen;
    taz_sha256_update(&ctx, tail.data(), tail.size());
    taz_sha256_final(&ctx, digest.data());
    return Hex(digest);
}

} // namespace

TEST(Sha256, EmptyMessage)
{
    Digest digest{};

    EXPECT_EQ(OneShot(""), kEmptyHex);
    taz_sha256(nullptr, 0U, digest.data());
    EXPECT_EQ(Hex(digest), kEmptyHex);
}

TEST(Sha256, Abc)
{
    EXPECT_EQ(OneShot("abc"), kAbcHex);
}

TEST(Sha256, Fips448BitMessage)
{
    EXPECT_EQ(OneShot(kMessage448), k448Hex);
}

TEST(Sha256, Fips896BitMessage)
{
    EXPECT_EQ(OneShot(kMessage896), k896Hex);
}

TEST(Sha256, OneMillionA)
{
    const std::string message(kMillion, 'a');

    EXPECT_EQ(OneShot(message), kMillionAHex);
    EXPECT_EQ(Streamed(message, kPieceLen), kMillionAHex);
}

TEST(Sha256, ZeroLengthUpdateIsANoOp)
{
    const std::string_view message = "abc";
    taz_sha256_ctx_t ctx;
    Digest digest{};

    taz_sha256_init(&ctx);
    taz_sha256_update(&ctx, nullptr, 0U);
    taz_sha256_update(&ctx, message.data(), 1U);
    taz_sha256_update(&ctx, nullptr, 0U);
    taz_sha256_update(&ctx, message.data(), 0U);
    taz_sha256_update(&ctx, message.data() + 1, message.size() - 1U);
    taz_sha256_update(&ctx, nullptr, 0U);
    taz_sha256_final(&ctx, digest.data());
    EXPECT_EQ(Hex(digest), kAbcHex);
}

TEST(Sha256, ContextIsReusableAfterInit)
{
    taz_sha256_ctx_t ctx;
    Digest digest{};

    taz_sha256_init(&ctx);
    taz_sha256_update(&ctx, kMessage896.data(), kMessage896.size());
    taz_sha256_final(&ctx, digest.data());
    EXPECT_EQ(Hex(digest), k896Hex);

    taz_sha256_init(&ctx);
    taz_sha256_update(&ctx, "abc", 3U);
    taz_sha256_final(&ctx, digest.data());
    EXPECT_EQ(Hex(digest), kAbcHex);
}

TEST(Sha256, OneShotMatchesStreaming)
{
    for (const size_t piece : {1U, 7U, 63U, 64U, 65U})
    {
        EXPECT_EQ(Streamed(kMessage896, piece), OneShot(kMessage896))
            << "piece " << piece;
    }
}

TEST(Sha256, NamedLengthsMatchReference)
{
    for (const LengthDigest &row : kNamedLengths)
    {
        EXPECT_EQ(OneShot(Pattern(row.len)), row.hex) << "length " << row.len;
    }
}

TEST(Sha256, EveryLengthFromZeroTo256)
{
    std::string digests;

    for (size_t len = 0U; len <= kSweepMax; len++)
    {
        const std::string message = Pattern(len);
        Digest digest{};

        taz_sha256(message.data(), message.size(), digest.data());
        digests.append(digest.begin(), digest.end());
    }
    EXPECT_EQ(OneShot(digests), kSweepHex);
}

TEST(Sha256, SplitAtEveryPositionMatchesOneShot)
{
    const std::string message = Pattern(kSplitLen);
    const std::string expected = OneShot(message);

    for (size_t cut = 0U; cut <= message.size(); cut++)
    {
        taz_sha256_ctx_t ctx;
        Digest digest{};

        taz_sha256_init(&ctx);
        taz_sha256_update(&ctx, message.data(), cut);
        taz_sha256_update(&ctx, message.data() + cut, message.size() - cut);
        taz_sha256_final(&ctx, digest.data());
        EXPECT_EQ(Hex(digest), expected) << "cut " << cut;
    }
}

TEST(Sha256, ByteByByteMatchesOneShot)
{
    const std::string message = Pattern(kSplitLen);

    EXPECT_EQ(Streamed(message, 1U), OneShot(message));

    // Ends 56 bytes into a block, so the padding needs a second one, which
    // must not keep any of the first.
    const LengthDigest &row = kNamedLengths.back();

    EXPECT_EQ(Streamed(Pattern(row.len), 1U), row.hex);
}

TEST(Sha256, ThreeWaySplitsAcrossBlockEdges)
{
    constexpr std::array<size_t, 4> pieces{1U, 63U, 64U, 65U};
    const std::string message = Pattern(kSplitLen);
    const std::string expected = OneShot(message);

    for (const size_t first : pieces)
    {
        for (const size_t second : pieces)
        {
            taz_sha256_ctx_t ctx;
            Digest digest{};

            taz_sha256_init(&ctx);
            taz_sha256_update(&ctx, message.data(), first);
            taz_sha256_update(&ctx, message.data() + first, second);
            taz_sha256_update(&ctx, message.data() + first + second,
                              message.size() - first - second);
            taz_sha256_final(&ctx, digest.data());
            EXPECT_EQ(Hex(digest), expected)
                << "pieces " << first << ", " << second;
        }
    }
}

TEST(Sha256, UnalignedInputMatchesOneShot)
{
    for (const size_t len : {0U, 1U, 63U, 64U, 65U, 130U})
    {
        const std::string message = Pattern(len);
        const std::string expected = OneShot(message);

        for (size_t offset = 0U; offset < kOffsets; offset++)
        {
            alignas(uint64_t) std::array<char, 130U + kOffsets> buffer{};
            Digest digest{};

            std::copy(message.begin(), message.end(),
                      buffer.begin() + static_cast<std::ptrdiff_t>(offset));
            taz_sha256(buffer.data() + offset, len, digest.data());
            EXPECT_EQ(Hex(digest), expected)
                << "length " << len << ", offset " << offset;
        }
    }
}

TEST(Sha256, LengthCounterAtExactly2To32Bits)
{
    const std::string block(TAZ_SHA256_BLOCK_SIZE, '\0');

    EXPECT_EQ(FromZeroMidstate(block), kZeros2To29Hex);
}

TEST(Sha256, LengthCounterPast2To32Bits)
{
    const std::string tail = std::string(TAZ_SHA256_BLOCK_SIZE, '\0') + "abc";

    EXPECT_EQ(FromZeroMidstate(tail), kZeros2To29AbcHex);
}
