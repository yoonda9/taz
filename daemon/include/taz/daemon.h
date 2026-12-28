#ifndef TAZ_DAEMON_H
#define TAZ_DAEMON_H

#include <uv.h>

#include "taz/server.h"
#include "taz/shutdown.h"

#ifdef __cplusplus
extern "C"
{
#endif

    /* What differs between the ways of running the daemon. Every function is
     * called on the thread that runs taz_daemon_run, with the config's
     * context. The notifications (starting, listening, shutting_down,
     * loop_returned) may be NULL; the rest may not. */
    typedef struct taz_daemon_ops_s
    {
        /* The log is up; nothing is bound yet. */
        void (*starting)(void *context);
        /* Open on loop whatever asks the daemon to stop, using
         * taz_platform_init_signals' handles or ones the shutdown can
         * release. */
        void (*open_stop_path)(void *context, uv_loop_t *loop);
        /* Bound, the stop path open and LISTENING announced; the loop is
         * about to run. */
        void (*listening)(void *context, taz_server_t *server);
        /* The first shutdown request, and a STOP overriding a RESTART. */
        void (*shutting_down)(void *context, taz_shutdown_mode_t mode);
        /* The loop has returned: close what was opened on it. */
        void (*loop_returned)(void *context);
        /* The process-wide teardown, normally taz_daemon_release. */
        void (*release)(void *context);
        /* The last call, after release, so libuv and taz_log are gone. status
         * is 0 or nonzero for a failed start or shutdown. restart_argv is the
         * command line of a successor when a RESTART is due and
         * wants_restart_argv is set, else NULL; it is valid during the call
         * only. Returns the process exit code. */
        int (*finished)(void *context, int status, char *const *restart_argv);
        int wants_restart_argv;
    } taz_daemon_ops_t;

    typedef struct taz_daemon_config_s
    {
        const char *host;
        int port; /* 0: any free port */
        /* The process's own command line, for a RESTART's successor. */
        int argc;
        char *const *argv;
        const taz_daemon_ops_t *ops;
        void *context;
    } taz_daemon_config_t;

    /* Running from a console: the stop path is the platform's signals, and a
     * RESTART re-executes. */
    const taz_daemon_ops_t *taz_daemon_console_ops(void);

    /* Start the server, run its loop until a shutdown is done and tear
     * everything down. Returns what ops->finished returned. */
    int taz_daemon_run(const taz_daemon_config_t *config);

    /* uv_library_shutdown, flush, taz_log_shutdown. Once per process: nothing
     * of libuv may be used afterwards. */
    void taz_daemon_release(void);

#ifdef __cplusplus
}
#endif

#endif /* TAZ_DAEMON_H */
