#include "taz/host_info.h"

#include <string.h>

#include "taz/build_target.h"
#include "taz/fsutil.h"

#ifdef _WIN32
#include <stdio.h>

#include "taz/win32_compat.h"
#else
#include <sys/utsname.h>
#endif

static const taz_host_info_raw_t *g_raw_override = NULL;

/* Copies src into dst as valid UTF-8, NUL-terminated, cut at a codepoint
 * boundary; a NULL src is "". */
static void put(char *dst, size_t dstsz, const char *src)
{
    if (src == NULL)
    {
        src = "";
    }
    taz_fsutil_sanitize_utf8(src, strlen(src), dst, dstsz);
}

#ifdef _WIN32

/* The most UTF-8 bytes one UTF-16 unit turns into. */
#define UTF8_PER_UTF16 3U

static const char *arch_from_machine(WORD machine)
{
    switch (machine)
    {
        case IMAGE_FILE_MACHINE_I386:
            return "386";
        case IMAGE_FILE_MACHINE_AMD64:
            return "amd64";
        case IMAGE_FILE_MACHINE_ARM64:
            return "arm64";
        default:
            return "unknown";
    }
}

static void collect_os_version(taz_v1_HostInfo *out)
{
    taz_win32_os_version_t version;
    if (!taz_win32_os_version(&version))
    {
        return;
    }
    char text[sizeof(out->os_version)];
    (void)snprintf(text, sizeof(text), "%lu.%lu.%lu",
                   (unsigned long)version.major, (unsigned long)version.minor,
                   (unsigned long)version.build);
    put(out->os_version, sizeof(out->os_version), text);

    /* Room for any service_pack; put() does the cutting to the field's
     * size. */
    char
        pack[(UTF8_PER_UTF16 * (sizeof(version.service_pack) / sizeof(WCHAR))) +
             1U];
    if (WideCharToMultiByte(CP_UTF8, 0U, version.service_pack, -1, pack,
                            (int)sizeof(pack), NULL, NULL) > 0)
    {
        put(out->os_servicepack, sizeof(out->os_servicepack), pack);
    }
}

/* Fills the facts the host itself reports. */
static void collect(taz_v1_HostInfo *out)
{
    collect_os_version(out);

    WORD native = IMAGE_FILE_MACHINE_UNKNOWN;
    bool wow64 = false;
    taz_win32_host_machine(&native, &wow64);
    put(out->machine_arch, sizeof(out->machine_arch),
        arch_from_machine(native));
    out->wow64 = wow64;

    WORD major = 0U;
    WORD minor = 0U;
    if (taz_win32_image_os_version(&major, &minor))
    {
        char floor[sizeof(out->min_os_floor)];
        (void)snprintf(floor, sizeof(floor), "%u.%u", (unsigned)major,
                       (unsigned)minor);
        put(out->min_os_floor, sizeof(out->min_os_floor), floor);
    }
}

#else

/* Fills the facts the host itself reports. */
static void collect(taz_v1_HostInfo *out)
{
    struct utsname uts;
    if (uname(&uts) != 0)
    {
        return;
    }
    put(out->os_version, sizeof(out->os_version), uts.release);
    put(out->machine_arch, sizeof(out->machine_arch),
        taz_host_info_arch_from_uname(uts.machine));
}

#endif

const char *taz_host_info_arch_from_uname(const char *machine)
{
    if (machine == NULL)
    {
        return "unknown";
    }
    if (strcmp(machine, "x86_64") == 0)
    {
        return "amd64";
    }
    if (strcmp(machine, "i386") == 0 || strcmp(machine, "i486") == 0 ||
        strcmp(machine, "i586") == 0 || strcmp(machine, "i686") == 0)
    {
        return "386";
    }
    if (strcmp(machine, "aarch64") == 0 || strcmp(machine, "arm64") == 0)
    {
        return "arm64";
    }
    return "unknown";
}

void taz_host_info_fill(taz_v1_HostInfo *out)
{
    memset(out, 0, sizeof(*out));
    put(out->os_family, sizeof(out->os_family), TAZ_BUILD_OS);
    put(out->process_arch, sizeof(out->process_arch), TAZ_BUILD_ARCH);
    put(out->machine_arch, sizeof(out->machine_arch), "unknown");

    if (g_raw_override != NULL)
    {
        put(out->os_version, sizeof(out->os_version),
            g_raw_override->os_version);
        put(out->os_servicepack, sizeof(out->os_servicepack),
            g_raw_override->os_servicepack);
        put(out->machine_arch, sizeof(out->machine_arch),
            g_raw_override->machine_arch);
        put(out->min_os_floor, sizeof(out->min_os_floor),
            g_raw_override->min_os_floor);
        out->wow64 = g_raw_override->wow64;
        return;
    }
    collect(out);
}

void taz_host_info_set_raw_for_tests(const taz_host_info_raw_t *raw)
{
    g_raw_override = raw;
}
