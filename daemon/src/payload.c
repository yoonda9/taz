#include "taz/payload.h"

#include <string.h>

#include <pb_encode.h>

#include "taz/build_info.h"
#include "taz/dispatch.h"
#include "taz/run_as.h"
#include "taz/v1/common.pb.h"
#include "taz/v1/daemon_control.pb.h"
#include "taz/version.h"

#if defined(_WIN32) || defined(_WIN64)
#define TAZ_PLATFORM_OS "windows"
#elif defined(__linux__)
#define TAZ_PLATFORM_OS "linux"
#elif defined(__APPLE__)
#define TAZ_PLATFORM_OS "darwin"
#else
#define TAZ_PLATFORM_OS "unknown"
#endif

/* MSVC's ARM64EC defines _M_X64 and _M_ARM64EC, not _M_ARM64, so such a build
 * reports amd64: the x64 ABI it presents. */
#if defined(_M_ARM64) || defined(__aarch64__)
#define TAZ_PLATFORM_ARCH "arm64"
#elif defined(_M_X64) || defined(__x86_64__)
#define TAZ_PLATFORM_ARCH "amd64"
#elif defined(_M_IX86) || defined(__i386__)
#define TAZ_PLATFORM_ARCH "386"
#else
#define TAZ_PLATFORM_ARCH "unknown"
#endif

#define TAZ_PLATFORM_STR TAZ_PLATFORM_OS "/" TAZ_PLATFORM_ARCH

const char *taz_payload_platform(void)
{
    return TAZ_PLATFORM_STR;
}

size_t taz_payload_capability(uint8_t *buf, size_t bufsize)
{
    taz_v1_CapabilityPayload msg = taz_v1_CapabilityPayload_init_zero;
    msg.protocol_major = (uint32_t)TAZ_PROTOCOL_MAJOR;
    msg.protocol_minor = (uint32_t)TAZ_PROTOCOL_MINOR;
    /* PING is answered at the frame layer (api.md §1.1) but is still an
     * operation this daemon implements (protocol §9); the rest is what the
     * dispatch table handles. */
    {
        pb_size_t op = 0;
        size_t i;
        msg.operations[op++] = (uint32_t)taz_v1_Opcode_OPCODE_PING;
        /* A static assertion in dispatch.c guarantees that the table fits;
         * the bound here lets an analyzer see it too. */
        for (i = 0U; i < taz_dispatch_opcode_count() &&
                     op < pb_arraysize(taz_v1_CapabilityPayload, operations);
             ++i)
        {
            const uint16_t opcode = taz_dispatch_opcode_at(i);
            /* RUN_AS is advertised only on a privileged daemon: an
             * unprivileged one answers NOT_SUPPORTED anyway, and the client
             * refuses locally for an unadvertised opcode before sending. */
            if (opcode == (uint16_t)taz_v1_Opcode_OPCODE_RUN_AS &&
                !taz_run_as_privileged())
            {
                continue;
            }
            msg.operations[op++] = (uint32_t)opcode;
        }
        msg.operations_count = op;
    }
    msg.compression_count = 1U;
    (void)strncpy(msg.compression[0], "NONE", sizeof(msg.compression[0]) - 1U);

    pb_ostream_t stream = pb_ostream_from_buffer(buf, bufsize);
    if (!pb_encode(&stream, taz_v1_CapabilityPayload_fields, &msg))
    {
        return 0U;
    }
    return stream.bytes_written;
}

size_t taz_payload_version_response(uint8_t *buf, size_t bufsize)
{
    taz_v1_VersionResponse msg = taz_v1_VersionResponse_init_zero;
    (void)strncpy(msg.version, taz_build_version(), sizeof(msg.version) - 1U);
    (void)strncpy(msg.build, taz_build_id(), sizeof(msg.build) - 1U);
    (void)strncpy(msg.platform, taz_payload_platform(),
                  sizeof(msg.platform) - 1U);

    pb_ostream_t stream = pb_ostream_from_buffer(buf, bufsize);
    if (!pb_encode(&stream, taz_v1_VersionResponse_fields, &msg))
    {
        return 0U;
    }
    return stream.bytes_written;
}
