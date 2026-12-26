// Tests for CAPABILITY, VersionResponse, and ERROR payload encoders.

#include <cstring>
#include <set>
#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <pb_decode.h>

#include "helpers.h"
#include "run_as_test_support.h"
#include "taz/build_info.h"
#include "taz/dispatch.h"
#include "taz/error.h"
#include "taz/frame.h"
#include "taz/payload.h"
#include "taz/run_as.h"
#include "taz/v1/common.pb.h"
#include "taz/v1/daemon_control.pb.h"

namespace
{

// ---------------------------------------------------------------------------
// CAPABILITY round-trip
// ---------------------------------------------------------------------------

// The advertised operations in wire order, encoded with the privilege answer
// forced to `privileged`.
std::vector<uint32_t> Advertised(int privileged)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    size_t n = 0;
    {
        const ScopedPrivilege forced(privileged);
        n = taz_payload_capability(buf, sizeof(buf));
    }
    EXPECT_GT(n, 0U);

    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    EXPECT_TRUE(pb_decode(&stream, taz_v1_CapabilityPayload_fields, &cap));
    return {cap.operations, cap.operations + cap.operations_count};
}

std::vector<uint32_t> TableOpcodes()
{
    std::vector<uint32_t> opcodes;
    opcodes.reserve(taz_dispatch_opcode_count());
    for (size_t i = 0; i < taz_dispatch_opcode_count(); ++i)
    {
        opcodes.push_back(taz_dispatch_opcode_at(i));
    }
    return opcodes;
}

TEST(Payload, CapabilityRoundTrip)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    const size_t n = taz_payload_capability(buf, sizeof(buf));
    ASSERT_GT(n, 0U);
    EXPECT_LE(n, static_cast<size_t>(TAZ_FRAME_MAX_PAYLOAD_CAPABILITY));

    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_CapabilityPayload_fields, &cap));

    EXPECT_EQ(cap.protocol_major, 1U);
    EXPECT_EQ(cap.protocol_minor, 0U);
    ASSERT_GE(cap.compression_count, 1U);
    EXPECT_STREQ(cap.compression[0], "NONE");
}

TEST(Payload, CapabilityAdvertisesTheDispatchTablePlusPing)
{
    for (const int privileged : {0, 1})
    {
        SCOPED_TRACE(privileged);
        const auto table = TableOpcodes();
        std::set<uint32_t> expected(table.begin(), table.end());
        expected.insert(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PING));
        if (privileged == 0)
        {
            expected.erase(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_RUN_AS));
        }

        const auto ops = Advertised(privileged);
        EXPECT_EQ(std::set<uint32_t>(ops.begin(), ops.end()), expected);
        // A duplicate would not show in the set comparison.
        EXPECT_EQ(ops.size(), expected.size());
        ASSERT_FALSE(ops.empty());
        EXPECT_EQ(ops.front(),
                  static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PING));
    }
}

// taz_run_as_set_privileged_for_tests overrides taz_run_as_privileged() on
// both platforms, so this row runs everywhere.
TEST(Payload, CapabilityAdvertisesRunAsOnlyWhenPrivileged)
{
    const auto unprivileged = Advertised(0);
    const auto privileged = Advertised(1);

    std::set<uint32_t> with_run_as(unprivileged.begin(), unprivileged.end());
    EXPECT_TRUE(
        with_run_as.insert(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_RUN_AS))
            .second);
    EXPECT_EQ(std::set<uint32_t>(privileged.begin(), privileged.end()),
              with_run_as);
}

TEST(Payload, CapabilityDoesNotAdvertiseReservedOpcodes)
{
    for (const int privileged : {0, 1})
    {
        const auto ops = Advertised(privileged);
        const std::set<uint32_t> advertised(ops.begin(), ops.end());
        for (const auto opcode : TAZ_TEST_UNIMPLEMENTED_OPCODES)
        {
            EXPECT_EQ(advertised.count(opcode), 0U)
                << "opcode " << opcode << ", privileged " << privileged;
        }
    }
}

TEST(Payload, CapabilityFitsInFrameLimit)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    const size_t n = taz_payload_capability(buf, sizeof(buf));
    EXPECT_GT(n, 0U);
    EXPECT_LE(n, static_cast<size_t>(TAZ_FRAME_MAX_PAYLOAD_CAPABILITY));
}

// ---------------------------------------------------------------------------
// VersionResponse round-trip
// ---------------------------------------------------------------------------

TEST(Payload, VersionResponseRoundTrip)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_RESPONSE];
    const size_t n = taz_payload_version_response(buf, sizeof(buf));
    ASSERT_GT(n, 0U);

    taz_v1_VersionResponse rsp = taz_v1_VersionResponse_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_VersionResponse_fields, &rsp));

    EXPECT_STREQ(rsp.version, taz_build_version());
    EXPECT_STREQ(rsp.build, taz_build_id());
    EXPECT_STREQ(rsp.platform, taz_payload_platform());
}

// The expected string is built from the same macro families the daemon uses.
TEST(Payload, PlatformNamesTheBuildArch)
{
#if defined(_WIN32) || defined(_WIN64)
    const char *os = "windows";
#elif defined(__linux__)
    const char *os = "linux";
#elif defined(__APPLE__)
    const char *os = "darwin";
#else
    const char *os = "unknown";
#endif
#if defined(_M_ARM64) || defined(__aarch64__)
    const char *arch = "arm64";
#elif defined(_M_X64) || defined(__x86_64__)
    const char *arch = "amd64";
#elif defined(_M_IX86) || defined(__i386__)
    const char *arch = "386";
#else
    const char *arch = "unknown";
#endif
    const std::string expected = std::string(os) + "/" + arch;
    EXPECT_EQ(std::string(taz_payload_platform()), expected);
    EXPECT_EQ(expected.find("unknown"), std::string::npos);
}

// ---------------------------------------------------------------------------
// ERROR round-trip
// ---------------------------------------------------------------------------

TEST(Payload, ErrorRoundTrip)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_ERROR];
    const size_t n = taz_error_encode(buf, sizeof(buf),
                                      taz_v1_ErrorCode_ERROR_CODE_NOT_FOUND,
                                      "item not found", "key=abc");
    ASSERT_GT(n, 0U);
    EXPECT_LE(n, static_cast<size_t>(TAZ_FRAME_MAX_PAYLOAD_ERROR));

    taz_v1_ErrorInfo info = taz_v1_ErrorInfo_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_ErrorInfo_fields, &info));

    EXPECT_EQ(info.code, taz_v1_ErrorCode_ERROR_CODE_NOT_FOUND);
    EXPECT_STREQ(info.message, "item not found");
    EXPECT_STREQ(info.detail, "key=abc");
}

TEST(Payload, ErrorNullMessageAndDetail)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_ERROR];
    const size_t n = taz_error_encode(
        buf, sizeof(buf), taz_v1_ErrorCode_ERROR_CODE_PROTOCOL_ERROR, nullptr,
        nullptr);
    ASSERT_GT(n, 0U);

    taz_v1_ErrorInfo info = taz_v1_ErrorInfo_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_ErrorInfo_fields, &info));

    EXPECT_EQ(info.code, taz_v1_ErrorCode_ERROR_CODE_PROTOCOL_ERROR);
    EXPECT_STREQ(info.message, "");
    EXPECT_STREQ(info.detail, "");
}

TEST(Payload, ErrorBufferTooSmall)
{
    uint8_t buf[1];
    const size_t n =
        taz_error_encode(buf, sizeof(buf), taz_v1_ErrorCode_ERROR_CODE_INTERNAL,
                         "internal error", nullptr);
    EXPECT_EQ(n, 0U);
}

} // namespace
