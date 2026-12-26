#ifndef TAZ_HOST_INFO_H
#define TAZ_HOST_INFO_H

#include <stdbool.h>

#include "taz/v1/daemon_control.pb.h"

#ifdef __cplusplus
extern "C"
{
#endif

    /* Collect the host facts into *out (HostInfo, docs/api.md §1.3). Zeroes
     * *out first and never fails: a fact that cannot be had is "" (os_version,
     * os_servicepack, min_os_floor) or "unknown" (machine_arch). Every string
     * is valid UTF-8, cut at a codepoint boundary if it is too long. Not
     * cached: each call asks the host again. */
    void taz_host_info_fill(taz_v1_HostInfo *out);

    /* The protocol's architecture name for a uname(2) machine string: x86_64
     * is amd64; i386 to i686 are 386; aarch64 and arm64 are arm64; NULL or
     * anything else is unknown. Exact, case-sensitive matches. Pure. */
    const char *taz_host_info_arch_from_uname(const char *machine);

    /* The facts a test substitutes for the collected ones. The strings must
     * outlive the override. */
    typedef struct
    {
        const char *os_version;
        const char *os_servicepack;
        const char *machine_arch;
        const char *min_os_floor;
        bool wow64;
    } taz_host_info_raw_t;

    /* Test-only: makes taz_host_info_fill report *raw instead of collecting
     * (NULL clears). os_family and process_arch are still this build's. Not
     * synchronised; call it from the loop thread. */
    void taz_host_info_set_raw_for_tests(const taz_host_info_raw_t *raw);

#ifdef __cplusplus
}
#endif

#endif /* TAZ_HOST_INFO_H */
