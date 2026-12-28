#include "taz/service_win32.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <uv.h>
#include <windows.h>

#include "taz/platform.h"
#include "taz/service.h"
#include "taz/win32_compat.h"

/* Windows' own limit for a command line, so for a registered one too. */
#define TAZ_SERVICE_PATH_MAX 32768U

/* How long uninstall waits for the service to stop, and how often it asks. */
#define TAZ_SERVICE_STOP_WAIT_MS 30000U
#define TAZ_SERVICE_STOP_POLL_MS 250U

/* The same for the helper that waits to start the service again. */
#define TAZ_SERVICE_RELAUNCH_WAIT_MS 30000U
#define TAZ_SERVICE_RELAUNCH_POLL_MS 100U

/* The exit code of a process that ends itself for the restart actions. */
#define TAZ_SERVICE_EXIT_ABANDONED 1U

/* While a stop drains: how often the checkpoint rises, and how long the
 * service manager is told to wait for the next one. A start gets longer, since
 * the listener retries a port that is still in use. */
#define TAZ_SERVICE_CHECKPOINT_MS      500U
#define TAZ_SERVICE_STOP_WAIT_HINT_MS  5000U
#define TAZ_SERVICE_START_WAIT_HINT_MS 10000U

/* Service-specific exit codes. */
#define TAZ_SERVICE_EXIT_START 1U

#define TAZ_SERVICE_MS_PER_SEC 1000U
#define TAZ_SERVICE_NS_PER_MS  1000000U

/* The first Windows with the failure flag: Vista, NT 6.0. */
#define TAZ_SERVICE_FAILURE_FLAG_NT_MAJOR 6U

/* The level and value of the setting that makes a nonzero stop count as a
 * failure. Named here because the headers hide them from a build that targets
 * Windows before Vista. */
#define TAZ_SERVICE_CONFIG_FAILURE_FLAG 4U

typedef struct taz_service_failure_flag_s
{
    BOOL on_non_crash_failures;
} taz_service_failure_flag_t;

#define TAZ_WIDE_(text) L##text
#define TAZ_WIDE(text)  TAZ_WIDE_(text)

static SC_HANDLE real_open_manager(DWORD access)
{
    return OpenSCManagerW(NULL, NULL, access);
}

static SC_HANDLE real_create_service(SC_HANDLE manager,
                                     const taz_service_create_t *args)
{
    return CreateServiceW(manager, args->name, args->display_name, args->access,
                          args->service_type, args->start_type,
                          args->error_control, args->binary_path, NULL, NULL,
                          args->dependencies, args->account, NULL);
}

static SC_HANDLE real_open_service(SC_HANDLE manager, const wchar_t *name,
                                   DWORD access)
{
    return OpenServiceW(manager, name, access);
}

static BOOL real_change_config(SC_HANDLE service, DWORD level, void *info)
{
    return ChangeServiceConfig2W(service, level, info);
}

static BOOL real_delete_service(SC_HANDLE service)
{
    return DeleteService(service);
}

static BOOL real_control_service(SC_HANDLE service, DWORD control,
                                 SERVICE_STATUS *status)
{
    return ControlService(service, control, status);
}

static BOOL real_query_status(SC_HANDLE service, SERVICE_STATUS *status)
{
    return QueryServiceStatus(service, status);
}

static BOOL real_start_service(SC_HANDLE service)
{
    return StartServiceW(service, 0, NULL);
}

static void real_close_handle(SC_HANDLE handle)
{
    (void)CloseServiceHandle(handle);
}

static void real_sleep_ms(DWORD ms)
{
    Sleep(ms);
}

static DWORD real_tick_ms(void)
{
    /* Wraps as GetTickCount does; only differences are used. */
    return (DWORD)(uv_hrtime() / TAZ_SERVICE_NS_PER_MS);
}

static SERVICE_STATUS_HANDLE real_register_handler(const wchar_t *name,
                                                   LPHANDLER_FUNCTION handler)
{
    return RegisterServiceCtrlHandlerW(name, handler);
}

static BOOL real_set_status(SERVICE_STATUS_HANDLE handle,
                            SERVICE_STATUS *status)
{
    return SetServiceStatus(handle, status);
}

static BOOL real_start_dispatcher(const SERVICE_TABLE_ENTRYW *table)
{
    return StartServiceCtrlDispatcherW(table);
}

static BOOL real_start_helper(const wchar_t *exe, wchar_t *command_line)
{
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process = {0};

    startup.cb = sizeof(startup);
    if (!CreateProcessW(exe, command_line, NULL, NULL, FALSE, DETACHED_PROCESS,
                        NULL, NULL, &startup, &process))
    {
        return FALSE;
    }
    (void)CloseHandle(process.hThread);
    (void)CloseHandle(process.hProcess);
    return TRUE;
}

static void real_release(void)
{
    taz_daemon_release();
}

static void real_end_process(UINT code)
{
    ExitProcess(code);
}

static const taz_service_scm_t REAL_SCM = {
    real_open_manager,  real_create_service,   real_open_service,
    real_change_config, real_delete_service,   real_control_service,
    real_query_status,  real_start_service,    real_close_handle,
    real_sleep_ms,      real_tick_ms,          real_register_handler,
    real_set_status,    real_start_dispatcher, real_start_helper,
    real_release,       real_end_process,
};

static const taz_service_scm_t *g_scm = &REAL_SCM;

void taz_service_set_scm_for_tests(const taz_service_scm_t *scm)
{
    g_scm = scm != NULL ? scm : &REAL_SCM;
}

/* The words for the errors an operator can act on, else NULL. */
static const char *error_words(DWORD error)
{
    switch (error)
    {
        case ERROR_ACCESS_DENIED:
            return "access denied, run it from an elevated prompt";
        case ERROR_SERVICE_EXISTS:
            return "already installed";
        case ERROR_SERVICE_DOES_NOT_EXIST:
            return "not installed";
        case ERROR_SERVICE_MARKED_FOR_DELETE:
            return "marked for deletion, close the tools that hold it open or "
                   "reboot";
        default:
            return NULL;
    }
}

static void report(const char *what, const char *call, DWORD error)
{
    const char *words = error_words(error);

    if (words != NULL)
    {
        (void)fprintf(stderr, "error: %s: %s failed: %s (Windows error %lu)\n",
                      what, call, words, (unsigned long)error);
        return;
    }
    (void)fprintf(stderr, "error: %s: %s failed: Windows error %lu\n", what,
                  call, (unsigned long)error);
}

/* One optional setting. A Windows that does not know the level is left
 * without it; any other failure is returned as its error code. */
static DWORD configure(SC_HANDLE service, DWORD level, void *info)
{
    DWORD error;

    if (g_scm->change_config(service, level, info))
    {
        return ERROR_SUCCESS;
    }
    error = GetLastError();
    return error == ERROR_INVALID_LEVEL ? ERROR_SUCCESS : error;
}

static DWORD configure_all(SC_HANDLE service)
{
    wchar_t description_text[] = TAZ_WIDE(TAZ_SERVICE_DESCRIPTION);
    SERVICE_DESCRIPTIONW description;
    SC_ACTION actions[] = {
        {SC_ACTION_RESTART, TAZ_SERVICE_RESTART_FIRST_MS},
        {SC_ACTION_RESTART, TAZ_SERVICE_RESTART_SECOND_MS},
        {SC_ACTION_RESTART, TAZ_SERVICE_RESTART_LATER_MS},
    };
    SERVICE_FAILURE_ACTIONSW failure = {0};
    taz_service_failure_flag_t flag = {TRUE};
    DWORD error;

    description.lpDescription = description_text;
    error = configure(service, SERVICE_CONFIG_DESCRIPTION, &description);
    if (error != ERROR_SUCCESS)
    {
        return error;
    }

    failure.dwResetPeriod = TAZ_SERVICE_FAILURE_RESET_SECS;
    failure.cActions = (DWORD)(sizeof(actions) / sizeof(actions[0]));
    failure.lpsaActions = actions;
    error = configure(service, SERVICE_CONFIG_FAILURE_ACTIONS, &failure);
    if (error != ERROR_SUCCESS ||
        !taz_win32_at_least(TAZ_SERVICE_FAILURE_FLAG_NT_MAJOR, 0))
    {
        return error;
    }
    return configure(service, TAZ_SERVICE_CONFIG_FAILURE_FLAG, &flag);
}

/* text in UTF-16; NULL if it does not convert or fit. The caller frees it. */
static wchar_t *widen(const char *text)
{
    wchar_t *wide = (wchar_t *)malloc(TAZ_SERVICE_PATH_MAX * sizeof(wchar_t));

    if (wide != NULL && MultiByteToWideChar(CP_UTF8, 0, text, -1, wide,
                                            (int)TAZ_SERVICE_PATH_MAX) == 0)
    {
        free(wide);
        wide = NULL;
    }
    return wide;
}

/* The registered command line for this executable, in UTF-16; NULL with the
 * reason on stderr. The caller frees it. */
static wchar_t *binary_path(const char *host, int port)
{
    /* Heap: each of these is too large for the stack. */
    char *exepath = (char *)malloc(TAZ_SERVICE_PATH_MAX);
    char *line = (char *)malloc(TAZ_SERVICE_PATH_MAX);
    wchar_t *wide = NULL;
    size_t size = TAZ_SERVICE_PATH_MAX;

    if (exepath != NULL && line != NULL && uv_exepath(exepath, &size) == 0 &&
        taz_service_command_line(exepath, host, port, line,
                                 TAZ_SERVICE_PATH_MAX) == 0)
    {
        wide = widen(line);
    }
    if (wide == NULL)
    {
        (void)fprintf(stderr,
                      "error: service install: cannot build the command "
                      "line to register\n");
    }
    free(exepath);
    free(line);
    return wide;
}

static int create(SC_HANDLE manager, const wchar_t *path)
{
    /* The literal's own NUL is the second one, which ends the list. */
    static const wchar_t dependencies[] =
        TAZ_WIDE(TAZ_SERVICE_DEPENDENCY) L"\0";
    taz_service_create_t args = {0};
    SC_HANDLE service;
    DWORD error;

    args.name = TAZ_WIDE(TAZ_SERVICE_NAME);
    args.display_name = TAZ_WIDE(TAZ_SERVICE_DISPLAY_NAME);
    /* SERVICE_START because the failure actions restart the service. */
    args.access = SERVICE_CHANGE_CONFIG | SERVICE_START | DELETE;
    args.service_type = SERVICE_WIN32_OWN_PROCESS;
    args.start_type = SERVICE_AUTO_START;
    args.error_control = SERVICE_ERROR_NORMAL;
    args.binary_path = path;
    args.dependencies = dependencies;

    service = g_scm->create_service(manager, &args);
    if (service == NULL)
    {
        report("service install", "CreateServiceW", GetLastError());
        return EXIT_FAILURE;
    }

    error = configure_all(service);
    if (error != ERROR_SUCCESS)
    {
        report("service install", "ChangeServiceConfig2W", error);
        if (!g_scm->delete_service(service))
        {
            report("service install", "DeleteService", GetLastError());
        }
    }
    g_scm->close_handle(service);
    return error == ERROR_SUCCESS ? EXIT_SUCCESS : EXIT_FAILURE;
}

int taz_service_install(const char *host, int port)
{
    wchar_t *path = binary_path(host, port);
    SC_HANDLE manager;
    int status = EXIT_FAILURE;

    if (path == NULL)
    {
        return EXIT_FAILURE;
    }
    manager =
        g_scm->open_manager(SC_MANAGER_CONNECT | SC_MANAGER_CREATE_SERVICE);
    if (manager == NULL)
    {
        report("service install", "OpenSCManagerW", GetLastError());
    }
    else
    {
        status = create(manager, path);
        g_scm->close_handle(manager);
    }
    free(path);
    return status;
}

/* Ask the service to stop and wait, for a bounded time, until it has. A
 * service that is starting refuses the request, so it is repeated until one is
 * accepted. Returns nonzero once the service is STOPPED; when it is not, the
 * calls that were still failing are named on stderr. */
static int stop_and_wait(SC_HANDLE service)
{
    const DWORD started = g_scm->tick_ms();
    DWORD query_error = ERROR_SUCCESS;
    DWORD control_error = ERROR_SUCCESS;
    int asked = 0;

    for (;;)
    {
        SERVICE_STATUS status = {0};
        SERVICE_STATUS ignored = {0};

        if (g_scm->query_status(service, &status))
        {
            query_error = ERROR_SUCCESS;
            if (status.dwCurrentState == SERVICE_STOPPED)
            {
                return 1;
            }
            if (!asked && status.dwCurrentState == SERVICE_RUNNING)
            {
                asked = g_scm->control_service(service, SERVICE_CONTROL_STOP,
                                               &ignored) != FALSE;
                control_error = asked ? ERROR_SUCCESS : GetLastError();
            }
        }
        else
        {
            query_error = GetLastError();
        }
        if (g_scm->tick_ms() - started >= TAZ_SERVICE_STOP_WAIT_MS)
        {
            break;
        }
        g_scm->sleep_ms(TAZ_SERVICE_STOP_POLL_MS);
    }

    if (query_error != ERROR_SUCCESS)
    {
        report("service uninstall", "QueryServiceStatus", query_error);
    }
    if (control_error != ERROR_SUCCESS)
    {
        report("service uninstall", "ControlService", control_error);
    }
    return 0;
}

static int remove_service(SC_HANDLE service)
{
    const int stopped = stop_and_wait(service);

    if (!g_scm->delete_service(service))
    {
        report("service uninstall", "DeleteService", GetLastError());
        return EXIT_FAILURE;
    }
    if (!stopped)
    {
        (void)fprintf(stderr,
                      "error: service uninstall: the service did not stop in "
                      "%u s; it is marked for deletion and goes when its "
                      "process ends\n",
                      TAZ_SERVICE_STOP_WAIT_MS / TAZ_SERVICE_MS_PER_SEC);
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}

int taz_service_uninstall(void)
{
    SC_HANDLE manager = g_scm->open_manager(SC_MANAGER_CONNECT);
    SC_HANDLE service;
    int status = EXIT_FAILURE;

    if (manager == NULL)
    {
        report("service uninstall", "OpenSCManagerW", GetLastError());
        return EXIT_FAILURE;
    }
    service = g_scm->open_service(manager, TAZ_WIDE(TAZ_SERVICE_NAME),
                                  SERVICE_STOP | SERVICE_QUERY_STATUS | DELETE);
    if (service == NULL)
    {
        report("service uninstall", "OpenServiceW", GetLastError());
    }
    else
    {
        status = remove_service(service);
        g_scm->close_handle(service);
    }
    g_scm->close_handle(manager);
    return status;
}

/* Start the service once it is STOPPED. Returns the exit code; a call that was
 * still failing when the time ran out is named on stderr. */
static int start_once_stopped(SC_HANDLE service)
{
    const DWORD started = g_scm->tick_ms();
    DWORD query_error = ERROR_SUCCESS;
    DWORD start_error_code = ERROR_SUCCESS;

    for (;;)
    {
        SERVICE_STATUS status = {0};

        if (g_scm->query_status(service, &status))
        {
            query_error = ERROR_SUCCESS;
            /* Someone else has started it. */
            if (status.dwCurrentState == SERVICE_START_PENDING ||
                status.dwCurrentState == SERVICE_RUNNING)
            {
                return EXIT_SUCCESS;
            }
            if (status.dwCurrentState == SERVICE_STOPPED)
            {
                if (g_scm->start_service(service))
                {
                    return EXIT_SUCCESS;
                }
                /* "Already running" while it reads STOPPED: the old process
                 * has not exited yet, so ask again. */
                start_error_code = GetLastError();
                if (start_error_code != ERROR_SERVICE_ALREADY_RUNNING)
                {
                    report("service relaunch", "StartServiceW",
                           start_error_code);
                    return EXIT_FAILURE;
                }
            }
        }
        else
        {
            query_error = GetLastError();
        }
        if (g_scm->tick_ms() - started >= TAZ_SERVICE_RELAUNCH_WAIT_MS)
        {
            break;
        }
        g_scm->sleep_ms(TAZ_SERVICE_RELAUNCH_POLL_MS);
    }

    if (query_error != ERROR_SUCCESS)
    {
        report("service relaunch", "QueryServiceStatus", query_error);
    }
    else if (start_error_code != ERROR_SUCCESS)
    {
        report("service relaunch", "StartServiceW", start_error_code);
    }
    else
    {
        (void)fprintf(stderr,
                      "error: service relaunch: the service did not stop in "
                      "%u s\n",
                      TAZ_SERVICE_RELAUNCH_WAIT_MS / TAZ_SERVICE_MS_PER_SEC);
    }
    return EXIT_FAILURE;
}

int taz_service_relaunch(void)
{
    SC_HANDLE manager = g_scm->open_manager(SC_MANAGER_CONNECT);
    SC_HANDLE service;
    int status = EXIT_FAILURE;

    if (manager == NULL)
    {
        report("service relaunch", "OpenSCManagerW", GetLastError());
        return EXIT_FAILURE;
    }
    service = g_scm->open_service(manager, TAZ_WIDE(TAZ_SERVICE_NAME),
                                  SERVICE_QUERY_STATUS | SERVICE_START);
    if (service == NULL)
    {
        report("service relaunch", "OpenServiceW", GetLastError());
    }
    else
    {
        status = start_once_stopped(service);
        g_scm->close_handle(service);
    }
    g_scm->close_handle(manager);
    return status;
}

/* ----- Running as the service --------------------------------------------
 *
 * The handler runs on the dispatcher's thread, the daemon on ServiceMain's.
 * g_status_lock covers g_status and the calls that report it. */

static CRITICAL_SECTION g_status_lock;
static int g_status_lock_ready = 0; /* Written before the dispatcher only. */
static SERVICE_STATUS g_status;
static SERVICE_STATUS_HANDLE g_status_handle = NULL;

static taz_daemon_config_t g_config; /* what ServiceMain runs */
static uv_timer_t g_checkpoint;
static int g_listened = 0;
/* A STOP or SHUTDOWN arrived; what a RESTART is judged against. The request to
 * the loop is lost if the loop has already returned. Set outside
 * g_status_lock: the service manager may accept a stop while the lock is held
 * to report STOP_PENDING, and that stop must count too. */
static volatile LONG g_stop_asked = 0;
/* The helper's image and command line, built while libuv may still be used;
 * NULL when they could not be. */
static wchar_t *g_helper_exe = NULL;
static wchar_t *g_helper_line = NULL;
static int g_exit_code = EXIT_FAILURE;

/* The order states are reported in. */
typedef enum service_rank_e
{
    RANK_NONE = 0,
    RANK_START_PENDING,
    RANK_RUNNING,
    RANK_STOP_PENDING,
    RANK_STOPPED
} service_rank_t;

static service_rank_t state_rank(DWORD state)
{
    switch (state)
    {
        case SERVICE_START_PENDING:
            return RANK_START_PENDING;
        case SERVICE_RUNNING:
            return RANK_RUNNING;
        case SERVICE_STOP_PENDING:
            return RANK_STOP_PENDING;
        case SERVICE_STOPPED:
            return RANK_STOPPED;
        default:
            return RANK_NONE;
    }
}

/* Report state, unless the service is already past it. A pending state
 * reported again moves its checkpoint on. The caller holds g_status_lock. */
static void report_status_locked(DWORD state, DWORD win32_exit, DWORD specific)
{
    const DWORD current = g_status.dwCurrentState;
    const int pending =
        state == SERVICE_START_PENDING || state == SERVICE_STOP_PENDING;

    if (current == SERVICE_STOPPED || state_rank(state) < state_rank(current))
    {
        return;
    }
    if (!pending)
    {
        g_status.dwCheckPoint = 0;
        g_status.dwWaitHint = 0;
    }
    else
    {
        g_status.dwCheckPoint =
            state == current ? g_status.dwCheckPoint + 1U : 1U;
        g_status.dwWaitHint = state == SERVICE_START_PENDING
                                  ? TAZ_SERVICE_START_WAIT_HINT_MS
                                  : TAZ_SERVICE_STOP_WAIT_HINT_MS;
    }
    g_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
    g_status.dwCurrentState = state;
    g_status.dwControlsAccepted =
        state == SERVICE_RUNNING ? SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN
                                 : 0U;
    g_status.dwWin32ExitCode = win32_exit;
    g_status.dwServiceSpecificExitCode = specific;
    (void)g_scm->set_status(g_status_handle, &g_status);
}

static void report_status(DWORD state)
{
    EnterCriticalSection(&g_status_lock);
    report_status_locked(state, NO_ERROR, 0);
    LeaveCriticalSection(&g_status_lock);
}

static void WINAPI control_handler(DWORD control)
{
    const int stopping =
        control == SERVICE_CONTROL_STOP || control == SERVICE_CONTROL_SHUTDOWN;
    int stop = 0;

    if (stopping)
    {
        (void)InterlockedExchange(&g_stop_asked, 1);
    }
    EnterCriticalSection(&g_status_lock);
    if (stopping && g_status.dwCurrentState == SERVICE_RUNNING)
    {
        report_status_locked(SERVICE_STOP_PENDING, NO_ERROR, 0);
        stop = 1;
    }
    else if (control == SERVICE_CONTROL_INTERROGATE &&
             g_status.dwCurrentState != 0 &&
             g_status.dwCurrentState != SERVICE_STOPPED)
    {
        (void)g_scm->set_status(g_status_handle, &g_status);
    }
    LeaveCriticalSection(&g_status_lock);

    if (stop)
    {
        taz_platform_request_stop();
    }
}

static void service_starting(void *context)
{
    (void)context;
    report_status(SERVICE_START_PENDING);
}

/* No console handler: Windows sends a service CTRL_LOGOFF_EVENT when any user
 * logs off, and the service has to outlive that. */
static void service_open_stop_path(void *context, uv_loop_t *loop)
{
    (void)context;
    taz_platform_init_stop(loop);
    (void)uv_timer_init(loop, &g_checkpoint);
    uv_unref((uv_handle_t *)&g_checkpoint);
}

static void service_listening(void *context, taz_server_t *server)
{
    (void)context;
    (void)server;
    g_listened = 1;
    report_status(SERVICE_RUNNING);
}

static void on_checkpoint(uv_timer_t *timer)
{
    (void)timer;
    report_status(SERVICE_STOP_PENDING);
}

/* A RESTART reports nothing while it drains: the service still accepts a STOP,
 * which overrides it. */
static void service_shutting_down(void *context, taz_shutdown_mode_t mode)
{
    (void)context;
    if (mode != TAZ_SHUTDOWN_STOP)
    {
        return;
    }
    (void)uv_timer_start(&g_checkpoint, on_checkpoint,
                         TAZ_SERVICE_CHECKPOINT_MS, TAZ_SERVICE_CHECKPOINT_MS);
    report_status(SERVICE_STOP_PENDING);
}

static void service_loop_returned(void *context)
{
    (void)context;
    uv_close((uv_handle_t *)&g_checkpoint, NULL);
}

static void service_release(void *context)
{
    (void)context;
    g_scm->release();
}

/* The Windows error that says why the listener did not start. */
static DWORD start_error(int status)
{
    switch (status)
    {
        case UV_EADDRINUSE:
            return WSAEADDRINUSE;
        case UV_EADDRNOTAVAIL:
            return WSAEADDRNOTAVAIL;
        case UV_EACCES:
            return WSAEACCES;
        default:
            return ERROR_SERVICE_SPECIFIC_ERROR;
    }
}

void taz_service_exit_codes(int status, int listened, DWORD *win32_exit,
                            DWORD *specific)
{
    *win32_exit = NO_ERROR;
    *specific = 0;
    /* A run that listened gets here only because a stop was asked for. Any
     * error code would make the failure actions undo that stop, also when the
     * shutdown was not clean. */
    if (status == 0 || listened)
    {
        return;
    }
    *win32_exit = start_error(status);
    if (*win32_exit == ERROR_SERVICE_SPECIFIC_ERROR)
    {
        *specific = TAZ_SERVICE_EXIT_START;
    }
}

/* Whether the run that just ended is to be followed by another: a RESTART
 * that no stop overrode. */
static int restart_due(void)
{
    int due;

    EnterCriticalSection(&g_status_lock);
    if (g_listened && g_status.dwCurrentState != SERVICE_STOP_PENDING)
    {
        report_status_locked(SERVICE_STOP_PENDING, NO_ERROR, 0);
    }
    /* Read after the report: from then on the service manager accepts no
     * stop. */
    due = InterlockedCompareExchange(&g_stop_asked, 0, 0) == 0 &&
          taz_shutdown_mode() == TAZ_SHUTDOWN_RESTART;
    LeaveCriticalSection(&g_status_lock);
    return due;
}

/* STOPPED is the last thing done: the process may be ended at any moment after
 * it. */
static int service_finished(void *context, int status,
                            char *const *restart_argv)
{
    DWORD win32_exit;
    DWORD specific;

    (void)context;
    (void)restart_argv;
    g_exit_code = status == 0 ? EXIT_SUCCESS : EXIT_FAILURE;

    if (restart_due() && (status != 0 || g_helper_line == NULL ||
                          !g_scm->start_helper(g_helper_exe, g_helper_line)))
    {
        /* The shutdown was not clean or the helper did not start. Ending
         * without STOPPED is a failure on every Windows, so the restart
         * actions bring the service back. A STOPPED with an error code would
         * not do that before Vista. */
        g_exit_code = EXIT_FAILURE;
        g_scm->end_process(TAZ_SERVICE_EXIT_ABANDONED);
        return g_exit_code;
    }

    taz_service_exit_codes(status, g_listened, &win32_exit, &specific);
    EnterCriticalSection(&g_status_lock);
    report_status_locked(SERVICE_STOPPED, win32_exit, specific);
    LeaveCriticalSection(&g_status_lock);
    return g_exit_code;
}

static const taz_daemon_ops_t SERVICE_OPS = {
    service_starting,      service_open_stop_path,
    service_listening,     service_shutting_down,
    service_loop_returned, service_release,
    service_finished,      0,
};

static void WINAPI service_main(DWORD argc, LPWSTR *argv)
{
    (void)argc;
    (void)argv;
    g_status_handle =
        g_scm->register_handler(TAZ_WIDE(TAZ_SERVICE_NAME), control_handler);
    if (g_status_handle == NULL)
    {
        report("service", "RegisterServiceCtrlHandlerW", GetLastError());
        /* With no status to report, the dispatcher would never return. */
        g_scm->end_process(TAZ_SERVICE_EXIT_ABANDONED);
        return;
    }
    (void)taz_daemon_run(&g_config);
}

/* What a RESTART will start: this executable as "service relaunch". */
static void build_helper(void)
{
    /* Heap: each of these is too large for the stack. */
    char *exepath = (char *)malloc(TAZ_SERVICE_PATH_MAX);
    char *line = (char *)malloc(TAZ_SERVICE_PATH_MAX);
    size_t size = TAZ_SERVICE_PATH_MAX;

    free(g_helper_exe);
    free(g_helper_line);
    g_helper_exe = NULL;
    g_helper_line = NULL;
    if (exepath != NULL && line != NULL && uv_exepath(exepath, &size) == 0 &&
        taz_service_relaunch_command_line(exepath, line,
                                          TAZ_SERVICE_PATH_MAX) == 0)
    {
        g_helper_exe = widen(exepath);
        g_helper_line = widen(line);
        if (g_helper_exe == NULL || g_helper_line == NULL)
        {
            free(g_helper_line);
            g_helper_line = NULL;
        }
    }
    free(exepath);
    free(line);
}

int taz_service_run(const taz_daemon_config_t *config)
{
    wchar_t name[] = TAZ_WIDE(TAZ_SERVICE_NAME);
    SERVICE_TABLE_ENTRYW table[2];
    DWORD error;

    if (!g_status_lock_ready)
    {
        InitializeCriticalSection(&g_status_lock);
        g_status_lock_ready = 1;
    }
    (void)memset(&g_status, 0, sizeof(g_status));
    g_status_handle = NULL;
    g_listened = 0;
    g_stop_asked = 0;
    build_helper();
    g_exit_code = EXIT_FAILURE;
    g_config = *config;
    g_config.ops = &SERVICE_OPS;
    g_config.context = NULL;

    (void)memset(table, 0, sizeof(table));
    table[0].lpServiceName = name;
    table[0].lpServiceProc = service_main;
    if (g_scm->start_dispatcher(table))
    {
        return g_exit_code;
    }
    error = GetLastError();
    if (error != ERROR_FAILED_SERVICE_CONTROLLER_CONNECT)
    {
        report("service", "StartServiceCtrlDispatcherW", error);
        return EXIT_FAILURE;
    }
    (void)fprintf(stderr, "note: not started by the service control manager; "
                          "running as a console program\n");
    return taz_daemon_run(config);
}
