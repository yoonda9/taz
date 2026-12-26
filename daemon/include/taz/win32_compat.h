#ifndef TAZ_WIN32_COMPAT_H
#define TAZ_WIN32_COMPAT_H

/* Windows-only: the one place tazd asks which Windows it runs on and looks up
 * the functions newer than Windows XP (or absent from Windows 2000). Looking a
 * function up at run time keeps it out of the import table, so the exe still
 * loads where it is missing. Implemented in src/platform/win32_compat.c,
 * compiled into taz_core only on Windows. */
#ifdef _WIN32

#include <stdbool.h>

#include <windows.h>

#ifdef __cplusplus
extern "C"
{
#endif

    /* The kernel32 functions tazd calls only through taz_win32_proc(). */
    typedef enum
    {
        TAZ_WIN32_QUERY_FULL_PROCESS_IMAGE_NAME_W,
        TAZ_WIN32_COMPARE_STRING_ORDINAL,
        TAZ_WIN32_NEED_CURRENT_DIRECTORY_FOR_EXE_PATH_W,
        TAZ_WIN32_INITIALIZE_PROC_THREAD_ATTRIBUTE_LIST,
        TAZ_WIN32_UPDATE_PROC_THREAD_ATTRIBUTE,
        TAZ_WIN32_DELETE_PROC_THREAD_ATTRIBUTE_LIST,
        TAZ_WIN32_GET_PROCESS_ID,
        TAZ_WIN32_IS_WOW64_PROCESS2,
        TAZ_WIN32_IS_WOW64_PROCESS,
        TAZ_WIN32_GET_NATIVE_SYSTEM_INFO,
        TAZ_WIN32_PROC_COUNT
    } taz_win32_proc_id_t;

    /* True when the running kernel is NT major.minor or newer. Returns the
     * taz_win32_set_version_for_tests override when one is set, else XP (5.1)
     * in a forced-fallbacks build, else asks ntdll's RtlGetVersion, which
     * reports the kernel's real version (GetVersionEx/VerifyVersionInfo are
     * manifest-shimmed). An unreadable version counts as new enough. */
    bool taz_win32_at_least(DWORD major, DWORD minor);

    typedef struct
    {
        DWORD major;
        DWORD minor;
        DWORD build;
        WCHAR service_pack[128]; /* "" if none. */
    } taz_win32_os_version_t;

    /* The kernel's own version from RtlGetVersion: not the forced build's XP
     * and not the test override, because a client choosing a payload needs the
     * truth (under a Windows compatibility layer it is the emulated version).
     * False if it cannot be had. */
    bool taz_win32_os_version(taz_win32_os_version_t *out);

    /* The hardware's architecture as an IMAGE_FILE_MACHINE_* value
     * (IMAGE_FILE_MACHINE_UNKNOWN for any other), and whether this process
     * runs under WOW64. Asks IsWow64Process2, else GetNativeSystemInfo (or
     * GetSystemInfo) and IsWow64Process. An x64 process emulated on ARM64 is
     * not under WOW64. */
    void taz_win32_host_machine(WORD *native_machine, bool *wow64);

    /* The OS version in the PE header of this process's executable: the oldest
     * Windows it is linked to run on. False if the header cannot be read. */
    bool taz_win32_image_os_version(WORD *major, WORD *minor);

    /* The function id names, or NULL when this Windows lacks it (or a
     * forced-fallbacks build or a test override says so). The caller casts it
     * to the function's own type. Resolved once; safe from any thread. */
    FARPROC taz_win32_proc(taz_win32_proc_id_t id);

    /* True in a build that runs every XP-era fallback on any host (the CMake
     * option TAZ_DAEMON_FORCED_FALLBACKS). */
    bool taz_win32_fallbacks_forced(void);

    /* The rights to ask OpenProcess for to query a process: the limited query
     * right from Vista on; before it the full query right, plus
     * PROCESS_VM_READ when need_vm_read is nonzero (reading memory counters or
     * the image path needs it there). */
    DWORD taz_win32_process_query_access(int need_vm_read);

    /* The path of process's executable, written to path with at most size
     * UTF-16 units: QueryFullProcessImageNameW, or psapi's
     * GetModuleFileNameExW where that is missing (which needs
     * PROCESS_QUERY_INFORMATION and PROCESS_VM_READ). Returns the length, or
     * 0 if the path cannot be had whole. Safe from any thread. */
    DWORD taz_win32_process_image_path(HANDLE process, WCHAR *path, DWORD size);

    /* The pid of process: GetProcessId, or ntdll's
     * NtQueryInformationProcess(ProcessBasicInformation) where that is missing.
     * Returns 0 if the handle is not a process or cannot be queried. Safe from
     * any thread. */
    DWORD taz_win32_process_id(HANDLE process);

    /* Test-only: makes taz_win32_at_least answer as NT major.minor, in a
     * forced-fallbacks build too; a negative major clears. Not synchronised;
     * call it from the loop thread. */
    void taz_win32_set_version_for_tests(int major, int minor);

    /* Test-only: 1 makes taz_win32_proc(id) return NULL, 0 makes it look the
     * function up even in a forced-fallbacks build, -1 clears. Not
     * synchronised; call it from the loop thread. */
    void taz_win32_set_missing_for_tests(taz_win32_proc_id_t id, int state);

#ifdef __cplusplus
}
#endif

#endif /* _WIN32 */

#endif /* TAZ_WIN32_COMPAT_H */
