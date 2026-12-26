#include "taz/win32_compat.h"

#include <string.h>

#include <psapi.h>
#include <winternl.h>

typedef BOOL(WINAPI *query_full_process_image_name_fn_t)(HANDLE, DWORD, LPWSTR,
                                                         PDWORD);
typedef LONG(WINAPI *rtl_get_version_fn_t)(PRTL_OSVERSIONINFOW);
typedef DWORD(WINAPI *get_process_id_fn_t)(HANDLE);
typedef BOOL(WINAPI *is_wow64_process2_fn_t)(HANDLE, USHORT *, USHORT *);
typedef BOOL(WINAPI *is_wow64_process_fn_t)(HANDLE, PBOOL);
typedef VOID(WINAPI *get_native_system_info_fn_t)(LPSYSTEM_INFO);
typedef LONG(WINAPI *nt_query_information_process_fn_t)(HANDLE, ULONG, PVOID,
                                                        ULONG, PULONG);

/* What a forced-fallbacks build claims to run on: Windows XP. */
static const DWORD FORCED_MAJOR = 5U;
static const DWORD FORCED_MINOR = 1U;

/* Vista, the first with PROCESS_QUERY_LIMITED_INFORMATION. */
static const DWORD VISTA_MAJOR = 6U;
static const DWORD VISTA_MINOR = 0U;

/* A negative major means no override. */
static int g_version_major = -1;
static int g_version_minor = 0;

typedef enum
{
    PROC_REAL, /* Zero, so the array below starts here. */
    PROC_MISSING,
    PROC_PRESENT
} proc_override_t;

static proc_override_t g_proc_override[TAZ_WIN32_PROC_COUNT];

/* A cache slot is NULL until looked up, then the function or &g_absent. The
 * union moves between the two pointer kinds without a cast C does not allow. */
typedef union
{
    PVOID object;
    FARPROC function;
} proc_slot_t;

static PVOID volatile g_proc_cache[TAZ_WIN32_PROC_COUNT];
static PVOID volatile g_nt_query_cache;
static char g_absent;

static const char *const PROC_NAMES[TAZ_WIN32_PROC_COUNT] = {
    [TAZ_WIN32_QUERY_FULL_PROCESS_IMAGE_NAME_W] = "QueryFullProcessImageNameW",
    [TAZ_WIN32_COMPARE_STRING_ORDINAL] = "CompareStringOrdinal",
    [TAZ_WIN32_NEED_CURRENT_DIRECTORY_FOR_EXE_PATH_W] =
        "NeedCurrentDirectoryForExePathW",
    [TAZ_WIN32_INITIALIZE_PROC_THREAD_ATTRIBUTE_LIST] =
        "InitializeProcThreadAttributeList",
    [TAZ_WIN32_UPDATE_PROC_THREAD_ATTRIBUTE] = "UpdateProcThreadAttribute",
    [TAZ_WIN32_DELETE_PROC_THREAD_ATTRIBUTE_LIST] =
        "DeleteProcThreadAttributeList",
    [TAZ_WIN32_GET_PROCESS_ID] = "GetProcessId",
    [TAZ_WIN32_IS_WOW64_PROCESS2] = "IsWow64Process2",
    [TAZ_WIN32_IS_WOW64_PROCESS] = "IsWow64Process",
    [TAZ_WIN32_GET_NATIVE_SYSTEM_INFO] = "GetNativeSystemInfo",
};

bool taz_win32_fallbacks_forced(void)
{
#ifdef TAZ_DAEMON_FORCED_FALLBACKS
    return true;
#else
    return false;
#endif
}

bool taz_win32_os_version(taz_win32_os_version_t *out)
{
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (ntdll == NULL)
    {
        return false;
    }
    rtl_get_version_fn_t rtl_get_version =
        (rtl_get_version_fn_t)GetProcAddress(ntdll, "RtlGetVersion");
    if (rtl_get_version == NULL)
    {
        return false;
    }

    RTL_OSVERSIONINFOW info;
    (void)memset(&info, 0, sizeof(info));
    info.dwOSVersionInfoSize = sizeof(info);
    if (rtl_get_version(&info) != 0)
    {
        return false;
    }
    out->major = info.dwMajorVersion;
    out->minor = info.dwMinorVersion;
    out->build = info.dwBuildNumber;
    (void)memcpy(out->service_pack, info.szCSDVersion,
                 sizeof(out->service_pack));
    out->service_pack[(sizeof(out->service_pack) / sizeof(WCHAR)) - 1U] = L'\0';
    return true;
}

bool taz_win32_at_least(DWORD major, DWORD minor)
{
    DWORD have_major = FORCED_MAJOR;
    DWORD have_minor = FORCED_MINOR;
    if (g_version_major >= 0)
    {
        have_major = (DWORD)g_version_major;
        have_minor = (DWORD)g_version_minor;
    }
    /* A compile-time answer, constant in any one build. */
    /* cppcheck-suppress knownConditionTrueFalse */
    else if (!taz_win32_fallbacks_forced())
    {
        taz_win32_os_version_t kernel;
        if (!taz_win32_os_version(&kernel))
        {
            return true;
        }
        have_major = kernel.major;
        have_minor = kernel.minor;
    }
    if (have_major != major)
    {
        return have_major > major;
    }
    return have_minor >= minor;
}

/* The function name in module, or NULL, looked up once into cache. Two
 * threads may both look it up; they find the same function, so which one
 * publishes does not matter. */
static FARPROC cached_proc(PVOID volatile *cache, const wchar_t *module,
                           const char *name)
{
    proc_slot_t slot;
    slot.object = InterlockedCompareExchangePointer(cache, NULL, NULL);
    if (slot.object == NULL)
    {
        HMODULE handle = GetModuleHandleW(module);
        slot.function = handle != NULL ? GetProcAddress(handle, name) : NULL;
        if (slot.function == NULL)
        {
            slot.object = &g_absent;
        }
        (void)InterlockedCompareExchangePointer(cache, slot.object, NULL);
    }
    if (slot.object == &g_absent)
    {
        return NULL;
    }
    return slot.function;
}

FARPROC taz_win32_proc(taz_win32_proc_id_t id)
{
    if (id < 0 || id >= TAZ_WIN32_PROC_COUNT)
    {
        return NULL;
    }
    if (g_proc_override[id] == PROC_MISSING ||
        /* cppcheck-suppress knownConditionTrueFalse */
        (g_proc_override[id] == PROC_REAL && taz_win32_fallbacks_forced()))
    {
        return NULL;
    }

    return cached_proc(&g_proc_cache[id], L"kernel32.dll", PROC_NAMES[id]);
}

/* The IMAGE_FILE_MACHINE_* value of a SYSTEM_INFO processor architecture. */
static WORD machine_of(WORD architecture)
{
    switch (architecture)
    {
        case PROCESSOR_ARCHITECTURE_INTEL:
            return IMAGE_FILE_MACHINE_I386;
        case PROCESSOR_ARCHITECTURE_AMD64:
            return IMAGE_FILE_MACHINE_AMD64;
        case PROCESSOR_ARCHITECTURE_ARM64:
            return IMAGE_FILE_MACHINE_ARM64;
        default:
            return IMAGE_FILE_MACHINE_UNKNOWN;
    }
}

void taz_win32_host_machine(WORD *native_machine, bool *wow64)
{
    is_wow64_process2_fn_t is_wow64_process2 =
        (is_wow64_process2_fn_t)taz_win32_proc(TAZ_WIN32_IS_WOW64_PROCESS2);
    if (is_wow64_process2 != NULL)
    {
        USHORT process = IMAGE_FILE_MACHINE_UNKNOWN;
        USHORT native = IMAGE_FILE_MACHINE_UNKNOWN;
        if (is_wow64_process2(GetCurrentProcess(), &process, &native))
        {
            *native_machine = native;
            *wow64 = process != IMAGE_FILE_MACHINE_UNKNOWN;
            return;
        }
    }

    SYSTEM_INFO info;
    (void)memset(&info, 0, sizeof(info));
    get_native_system_info_fn_t get_native_system_info =
        (get_native_system_info_fn_t)taz_win32_proc(
            TAZ_WIN32_GET_NATIVE_SYSTEM_INFO);
    if (get_native_system_info != NULL)
    {
        get_native_system_info(&info);
    }
    else
    {
        /* This describes the machine the process was built for, so a 32-bit
         * process under WOW64 is told x86. Reached only where
         * GetNativeSystemInfo is absent (Windows 2000, which has no 64-bit
         * edition) or in a forced-fallbacks build, whose lookups are all
         * missing by design. */
        GetSystemInfo(&info);
    }
    *native_machine = machine_of(info.wProcessorArchitecture);

    is_wow64_process_fn_t is_wow64_process =
        (is_wow64_process_fn_t)taz_win32_proc(TAZ_WIN32_IS_WOW64_PROCESS);
    BOOL under_wow64 = FALSE;
    *wow64 = false;
    if (is_wow64_process != NULL &&
        is_wow64_process(GetCurrentProcess(), &under_wow64))
    {
        *wow64 = under_wow64 != FALSE;
    }
}

bool taz_win32_image_os_version(WORD *major, WORD *minor)
{
    const BYTE *base = (const BYTE *)GetModuleHandleW(NULL);
    if (base == NULL)
    {
        return false;
    }
    const IMAGE_DOS_HEADER *dos = (const IMAGE_DOS_HEADER *)base;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE)
    {
        return false;
    }
    const IMAGE_NT_HEADERS *nt =
        (const IMAGE_NT_HEADERS *)(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE)
    {
        return false;
    }
    /* The linker's stamp is the floor the release checks verify, so it is
     * read, not restated. */
    *major = nt->OptionalHeader.MajorOperatingSystemVersion;
    *minor = nt->OptionalHeader.MinorOperatingSystemVersion;
    return true;
}

DWORD taz_win32_process_query_access(int need_vm_read)
{
    if (taz_win32_at_least(VISTA_MAJOR, VISTA_MINOR))
    {
        return PROCESS_QUERY_LIMITED_INFORMATION;
    }
    return PROCESS_QUERY_INFORMATION | (need_vm_read ? PROCESS_VM_READ : 0U);
}

DWORD taz_win32_process_image_path(HANDLE process, WCHAR *path, DWORD size)
{
    query_full_process_image_name_fn_t query_full_image_name =
        (query_full_process_image_name_fn_t)taz_win32_proc(
            TAZ_WIN32_QUERY_FULL_PROCESS_IMAGE_NAME_W);
    if (query_full_image_name != NULL)
    {
        DWORD length = size;
        return query_full_image_name(process, 0U, path, &length) ? length : 0U;
    }

    /* A path cut short comes back as size or size - 1 characters, by
     * Windows version, and its last part is not the name. An exact fit
     * looks the same and is given up too. */
    DWORD length = GetModuleFileNameExW(process, NULL, path, size);
    return length + 1U < size ? length : 0U;
}

DWORD taz_win32_process_id(HANDLE process)
{
    get_process_id_fn_t get_process_id =
        (get_process_id_fn_t)taz_win32_proc(TAZ_WIN32_GET_PROCESS_ID);
    if (get_process_id != NULL)
    {
        return get_process_id(process);
    }

    nt_query_information_process_fn_t query =
        (nt_query_information_process_fn_t)cached_proc(
            &g_nt_query_cache, L"ntdll.dll", "NtQueryInformationProcess");
    if (query == NULL)
    {
        return 0U;
    }
    PROCESS_BASIC_INFORMATION info;
    (void)memset(&info, 0, sizeof(info));
    if (query(process, ProcessBasicInformation, &info, sizeof(info), NULL) < 0)
    {
        return 0U;
    }
    return (DWORD)info.UniqueProcessId;
}

void taz_win32_set_version_for_tests(int major, int minor)
{
    g_version_major = major;
    g_version_minor = minor;
}

void taz_win32_set_missing_for_tests(taz_win32_proc_id_t id, int state)
{
    if (id < 0 || id >= TAZ_WIN32_PROC_COUNT)
    {
        return;
    }
    proc_override_t override = PROC_REAL;
    if (state >= 0)
    {
        override = state != 0 ? PROC_MISSING : PROC_PRESENT;
    }
    g_proc_override[id] = override;
}
