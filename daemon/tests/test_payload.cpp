// Tests for CAPABILITY, VersionResponse, and ERROR payload encoders.

#include <cstring>
#include <iterator>
#include <set>
#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <pb_decode.h>
#include <pb_encode.h>

#include "handlers/version.h"
#include "helpers.h"
#include "run_as_test_support.h"
#include "taz/build_info.h"
#include "taz/dispatch.h"
#include "taz/error.h"
#include "taz/frame.h"
#include "taz/host_info.h"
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
    EXPECT_EQ(cap.protocol_minor, 1U);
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

TEST(Payload, CapabilityProtocolMinorIsOne)
{
    uint8_t buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    const size_t n = taz_payload_capability(buf, sizeof(buf));
    ASSERT_GT(n, 0U);

    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t stream = pb_istream_from_buffer(buf, n);
    ASSERT_TRUE(pb_decode(&stream, taz_v1_CapabilityPayload_fields, &cap));
    EXPECT_EQ(cap.protocol_minor, 1U);
}

// ---------------------------------------------------------------------------
// Largest messages
// ---------------------------------------------------------------------------

template <size_t N> void FillString(char (&field)[N])
{
    std::memset(field, 'x', N - 1U);
    field[N - 1U] = '\0';
}

taz_v1_HostInfo LargestHostInfo()
{
    taz_v1_HostInfo info = taz_v1_HostInfo_init_zero;
    FillString(info.os_family);
    FillString(info.os_version);
    FillString(info.os_servicepack);
    FillString(info.machine_arch);
    FillString(info.process_arch);
    info.wow64 = true;
    FillString(info.min_os_floor);
    return info;
}

// An encoded size equal to the expected maximum shows the fill is the largest
// the daemon's compile-time buffer checks reason about.
template <size_t BufSize>
void ExpectLargestFits(const pb_msgdesc_t *fields, const void *msg,
                       size_t expected_max)
{
    size_t encoded = 0;
    ASSERT_TRUE(pb_get_encoded_size(&encoded, fields, msg));
    EXPECT_EQ(encoded, expected_max);

    uint8_t buf[BufSize];
    pb_ostream_t stream = pb_ostream_from_buffer(buf, sizeof(buf));
    EXPECT_TRUE(pb_encode(&stream, fields, msg));
}

TEST(Payload, LargestMessagesFitTheirBuffers)
{
    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    cap.protocol_major = UINT32_MAX;
    cap.protocol_minor = UINT32_MAX;
    cap.operations_count = static_cast<pb_size_t>(std::size(cap.operations));
    for (auto &op : cap.operations)
    {
        op = UINT32_MAX;
    }
    cap.max_payload_sizes_count =
        static_cast<pb_size_t>(std::size(cap.max_payload_sizes));
    for (auto &pair : cap.max_payload_sizes)
    {
        pair.key = UINT32_MAX;
        pair.value = UINT32_MAX;
    }
    cap.compression_count = static_cast<pb_size_t>(std::size(cap.compression));
    for (auto &name : cap.compression)
    {
        FillString(name);
    }
    cap.has_host_info = true;
    cap.host_info = LargestHostInfo();
    // The generated `_size` counts `operations` unpacked (a tag per value);
    // the encoder packs it behind one tag and a two-byte length.
    constexpr size_t kOps = 64U;
    constexpr size_t kUint32Max = 5U; // bytes of a UINT32_MAX varint
    static_assert(kOps * sizeof(uint32_t) == sizeof(cap.operations));
    constexpr size_t kPackedSaving =
        (kOps * (1U + kUint32Max)) - (1U + 2U + (kOps * kUint32Max));
    ExpectLargestFits<TAZ_FRAME_MAX_PAYLOAD_CAPABILITY>(
        taz_v1_CapabilityPayload_fields, &cap,
        taz_v1_CapabilityPayload_size - kPackedSaving);

    taz_v1_VersionResponse rsp = taz_v1_VersionResponse_init_zero;
    FillString(rsp.version);
    FillString(rsp.build);
    FillString(rsp.platform);
    rsp.has_host_info = true;
    rsp.host_info = LargestHostInfo();
    ExpectLargestFits<VERSION_PAYLOAD_BUFSZ>(taz_v1_VersionResponse_fields,
                                             &rsp, taz_v1_VersionResponse_size);
}

void ExpectSameHostInfo(const taz_v1_HostInfo &a, const taz_v1_HostInfo &b)
{
    EXPECT_STREQ(a.os_family, b.os_family);
    EXPECT_STREQ(a.os_version, b.os_version);
    EXPECT_STREQ(a.os_servicepack, b.os_servicepack);
    EXPECT_STREQ(a.machine_arch, b.machine_arch);
    EXPECT_STREQ(a.process_arch, b.process_arch);
    EXPECT_EQ(a.wow64, b.wow64);
    EXPECT_STREQ(a.min_os_floor, b.min_os_floor);
}

TEST(Payload, HostInfoIsTheSameOnCapabilityAndVersion)
{
    uint8_t cap_buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    const size_t cap_n = taz_payload_capability(cap_buf, sizeof(cap_buf));
    ASSERT_GT(cap_n, 0U);
    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t cap_stream = pb_istream_from_buffer(cap_buf, cap_n);
    ASSERT_TRUE(pb_decode(&cap_stream, taz_v1_CapabilityPayload_fields, &cap));

    uint8_t ver_buf[VERSION_PAYLOAD_BUFSZ];
    const size_t ver_n = taz_payload_version_response(ver_buf, sizeof(ver_buf));
    ASSERT_GT(ver_n, 0U);
    taz_v1_VersionResponse ver = taz_v1_VersionResponse_init_zero;
    pb_istream_t ver_stream = pb_istream_from_buffer(ver_buf, ver_n);
    ASSERT_TRUE(pb_decode(&ver_stream, taz_v1_VersionResponse_fields, &ver));

    ASSERT_TRUE(cap.has_host_info);
    ASSERT_TRUE(ver.has_host_info);
    taz_v1_HostInfo direct = taz_v1_HostInfo_init_zero;
    taz_host_info_fill(&direct);

    ExpectSameHostInfo(cap.host_info, ver.host_info);
    ExpectSameHostInfo(cap.host_info, direct);
}

// Clears a HostInfo override when the test that set it ends.
class HostInfoOverride
{
  public:
    explicit HostInfoOverride(const taz_host_info_raw_t *raw)
    {
        taz_host_info_set_raw_for_tests(raw);
    }
    ~HostInfoOverride()
    {
        taz_host_info_set_raw_for_tests(nullptr);
    }
    HostInfoOverride(const HostInfoOverride &) = delete;
    HostInfoOverride &operator=(const HostInfoOverride &) = delete;
};

std::string Repeat(const std::string &unit, size_t times)
{
    std::string out;
    for (size_t i = 0; i < times; ++i)
    {
        out += unit;
    }
    return out;
}

TEST(Payload, OverLongHostFactsAreCutAtACodepoint)
{
    const std::string version_in = Repeat("\xc3\xa9", 200);   // U+00E9
    const std::string sp_in = Repeat("\xf0\x9f\x98\x80", 40); // U+1F600
    const std::string arch_in(40, 'x');
    const taz_host_info_raw_t raw = {version_in.c_str(), sp_in.c_str(),
                                     arch_in.c_str(),
                                     "\xff\xfe"
                                     "5.0",
                                     false};
    const HostInfoOverride guard(&raw);

    // os_version holds 64 bytes: 32 two-byte codepoints. os_servicepack holds
    // 63: 15 four-byte ones. machine_arch holds 15 bytes of the 40 given.
    // Each invalid byte of min_os_floor becomes U+FFFD.
    const std::string version_out = Repeat("\xc3\xa9", 32);
    const std::string sp_out = Repeat("\xf0\x9f\x98\x80", 15);
    const std::string arch_out(15, 'x');
    const std::string floor_out = "\xef\xbf\xbd\xef\xbf\xbd"
                                  "5.0";

    uint8_t cap_buf[TAZ_FRAME_MAX_PAYLOAD_CAPABILITY];
    const size_t cap_n = taz_payload_capability(cap_buf, sizeof(cap_buf));
    ASSERT_GT(cap_n, 0U);
    taz_v1_CapabilityPayload cap = taz_v1_CapabilityPayload_init_zero;
    pb_istream_t cap_stream = pb_istream_from_buffer(cap_buf, cap_n);
    ASSERT_TRUE(pb_decode(&cap_stream, taz_v1_CapabilityPayload_fields, &cap));
    EXPECT_EQ(std::string(cap.host_info.os_version), version_out);
    EXPECT_EQ(std::string(cap.host_info.os_servicepack), sp_out);
    EXPECT_EQ(std::string(cap.host_info.machine_arch), arch_out);
    EXPECT_EQ(std::string(cap.host_info.min_os_floor), floor_out);

    uint8_t ver_buf[VERSION_PAYLOAD_BUFSZ];
    const size_t ver_n = taz_payload_version_response(ver_buf, sizeof(ver_buf));
    ASSERT_GT(ver_n, 0U);
    taz_v1_VersionResponse ver = taz_v1_VersionResponse_init_zero;
    pb_istream_t ver_stream = pb_istream_from_buffer(ver_buf, ver_n);
    ASSERT_TRUE(pb_decode(&ver_stream, taz_v1_VersionResponse_fields, &ver));
    EXPECT_EQ(std::string(ver.host_info.os_version), version_out);
    EXPECT_EQ(std::string(ver.host_info.os_servicepack), sp_out);
    EXPECT_EQ(std::string(ver.host_info.machine_arch), arch_out);
    EXPECT_EQ(std::string(ver.host_info.min_os_floor), floor_out);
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
