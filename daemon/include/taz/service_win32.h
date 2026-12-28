#ifndef TAZ_SERVICE_WIN32_H
#define TAZ_SERVICE_WIN32_H

/* Windows-only: tazd and the service control manager. Implemented in
 * src/platform/service_win32.c, compiled into taz_core only on Windows. */
#ifdef _WIN32

#include <windows.h>

#include "taz/daemon.h"

#ifdef __cplusplus
extern "C"
{
#endif

    /* What CreateServiceW is asked for; NULL account is LocalSystem. */
    typedef struct taz_service_create_s
    {
        const wchar_t *name;
        const wchar_t *display_name;
        DWORD access;
        DWORD service_type;
        DWORD start_type;
        DWORD error_control;
        const wchar_t *binary_path;
        const wchar_t *dependencies; /* strings, ended by an empty one */
        const wchar_t *account;
    } taz_service_create_t;

    /* Every call that reaches outside the process. A function that fails
     * leaves the reason in GetLastError, as the call it stands for does. */
    typedef struct taz_service_scm_s
    {
        SC_HANDLE (*open_manager)(DWORD access);
        SC_HANDLE (*create_service)(SC_HANDLE manager,
                                    const taz_service_create_t *args);
        SC_HANDLE(*open_service)
        (SC_HANDLE manager, const wchar_t *name, DWORD access);
        BOOL (*change_config)(SC_HANDLE service, DWORD level, void *info);
        BOOL (*delete_service)(SC_HANDLE service);
        BOOL (*control_service)(SC_HANDLE service, DWORD control,
                                SERVICE_STATUS *status);
        BOOL (*query_status)(SC_HANDLE service, SERVICE_STATUS *status);
        BOOL (*start_service)(SC_HANDLE service);
        void (*close_handle)(SC_HANDLE handle);
        /* The clock every bounded wait runs on. */
        void (*sleep_ms)(DWORD ms);
        DWORD (*tick_ms)(void);
        /* The service's own side. */
        SERVICE_STATUS_HANDLE(*register_handler)
        (const wchar_t *name, LPHANDLER_FUNCTION handler);
        BOOL (*set_status)(SERVICE_STATUS_HANDLE handle,
                           SERVICE_STATUS *status);
        BOOL (*start_dispatcher)(const SERVICE_TABLE_ENTRYW *table);
        /* Start exe with command_line, detached and inheriting nothing. */
        BOOL (*start_helper)(const wchar_t *exe, wchar_t *command_line);
        /* The process-wide teardown of a run, normally taz_daemon_release. */
        void (*release)(void);
        /* End this process now. */
        void (*end_process)(UINT code);
    } taz_service_scm_t;

    /* Test-only: replace the calls; NULL restores the real ones. */
    void taz_service_set_scm_for_tests(const taz_service_scm_t *scm);

    /* Register this executable as the auto-start service, listening on
     * host:port, without starting it. Returns the process exit code and says
     * on stderr why it is not 0. */
    int taz_service_install(const char *host, int port);

    /* Stop the service if it runs and remove it. Returns the process exit
     * code and says on stderr why it is not 0. */
    int taz_service_uninstall(void);

    /* What the helper of a RESTART does: wait, for a bounded time, until the
     * service has stopped, then start it. A service that is already running
     * again counts as started. Returns the process exit code and says on
     * stderr why it is not 0. */
    int taz_service_relaunch(void);

    /* What STOPPED reports for a run that ended with status (0, or a libuv
     * error), listened telling whether the port was ever bound. */
    void taz_service_exit_codes(int status, int listened, DWORD *win32_exit,
                                DWORD *specific);

    /* Serve as the service the service manager started: config's host and
     * port, its status reported as it goes, and STOPPED last. After a RESTART
     * a helper process is started that brings the service back. Started from a
     * console instead, run config as it is (with its own operations). Returns
     * the process exit code. */
    int taz_service_run(const taz_daemon_config_t *config);

#ifdef __cplusplus
}
#endif

#endif /* _WIN32 */

#endif /* TAZ_SERVICE_WIN32_H */
