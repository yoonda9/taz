#include "taz/payload.h"

#include <string.h>

#include <pb_encode.h>

#include "taz/build_info.h"
#include "taz/build_target.h"
#include "taz/dispatch.h"
#include "taz/host_info.h"
#include "taz/run_as.h"
#include "taz/v1/common.pb.h"
#include "taz/v1/daemon_control.pb.h"
#include "taz/version.h"

#define TAZ_PLATFORM_STR TAZ_BUILD_OS "/" TAZ_BUILD_ARCH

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
    msg.has_host_info = true;
    taz_host_info_fill(&msg.host_info);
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
    msg.has_host_info = true;
    taz_host_info_fill(&msg.host_info);

    pb_ostream_t stream = pb_ostream_from_buffer(buf, bufsize);
    if (!pb_encode(&stream, taz_v1_VersionResponse_fields, &msg))
    {
        return 0U;
    }
    return stream.bytes_written;
}
