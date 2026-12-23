// Tests for CAPABILITY, VersionResponse, and ERROR payload encoders.

#include <cstring>
#include <set>
#include <string>

#include <gtest/gtest.h>
#include <pb_decode.h>

#include "run_as_test_support.h"
#include "taz/build_info.h"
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

TEST(Payload, CapabilityRoundTrip)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    size_t n = 0;
    {
        const ScopedPrivilege unprivileged(0);
        n = taz_payload_capability(buf, sizeof(buf));
    }
    ASSERT_GT(n, 0U);
    EXPECT_LE(n, static_cast<size_t>(TAZ_FRAME_MAX_PAYLOAD_CAPABILITY));

    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_CapabilityPayload_fields, &cap));

    EXPECT_EQ(cap.protocol_major, 1U);
    EXPECT_EQ(cap.protocol_minor, 0U);
    ASSERT_EQ(cap.operations_count, 25U);

    // Collect operations into a set for order-independent verification.
    const std::set<uint32_t> ops(cap.operations,
                                 cap.operations + cap.operations_count);
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PING)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_VERSION)));
    EXPECT_TRUE(ops.count(
        static_cast<uint32_t>(taz_v1_Opcode_OPCODE_CONFIGURATION_GET)));
    EXPECT_TRUE(ops.count(
        static_cast<uint32_t>(taz_v1_Opcode_OPCODE_CONFIGURATION_UPDATE)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_COMMAND_EXEC)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_FILE_STAT)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_FILE_CREATE)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_FILE_DELETE)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_FILE_CHMOD)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_DIR_MAKE)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_DIR_LIST)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_DIR_REMOVE)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_FILE_PUT)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_CANCEL)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_FILE_GET)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PROCESS_LIST)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PROCESS_KILL)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PROCESS_INFO)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_PROCESS_MONITOR)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_LOG)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_TIMEOUT_SET)));
    // RUN_AS is advertised only on a privileged daemon (forced off above,
    // so this holds even when the suite runs as root).
    EXPECT_FALSE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_RUN_AS)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_DETACH)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_TASK_STATUS)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_TASK_CANCEL)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_RESTART)));

    ASSERT_GE(cap.compression_count, 1U);
    EXPECT_STREQ(cap.compression[0], "NONE");
}

// taz_run_as_set_privileged_for_tests overrides taz_run_as_privileged() on
// both platforms (the real Windows answer is still a constant 0 - the probe
// that makes it real is a later step), so this row runs everywhere.
TEST(Payload, CapabilityAdvertisesRunAsOnlyWhenPrivileged)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    size_t n = 0;
    {
        const ScopedPrivilege privileged(1);
        n = taz_payload_capability(buf, sizeof(buf));
    }

    ASSERT_GT(n, 0U);

    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_CapabilityPayload_fields, &cap));

    ASSERT_EQ(cap.operations_count, 26U);
    const std::set<uint32_t> ops(cap.operations,
                                 cap.operations + cap.operations_count);
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_RUN_AS)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_DETACH)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_TASK_STATUS)));
    EXPECT_TRUE(
        ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_TASK_CANCEL)));
    EXPECT_TRUE(ops.count(static_cast<uint32_t>(taz_v1_Opcode_OPCODE_RESTART)));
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
