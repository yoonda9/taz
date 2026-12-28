#include "taz/daemon.h"

#include <stdio.h>
#include <stdlib.h>

#include "taz/connection.h"
#include "taz/log.h"
#include "taz/platform.h"
#include "taz/restart_args.h"

#define TAZ_EXEPATH_BUFSZ 4096U

/* The successor's command line, keeping the port this process bound. */
static int build_restart_argv(const taz_daemon_config_t *config, int port,
                              char ***restart_argv)
{
    char exepath[TAZ_EXEPATH_BUFSZ];
    size_t exepath_size = sizeof(exepath);
    int rc = uv_exepath(exepath, &exepath_size);

    if (rc == 0)
    {
#ifdef __linux__
        taz_restart_exepath_strip_deleted(exepath);
#endif
        rc = taz_restart_args_build(config->argc, config->argv, exepath, port,
                                    restart_argv);
    }
    if (rc != 0)
    {
        taz_log(TAZ_LOG_ERROR, "restart: failed to build re-exec argv");
        return -1;
    }
    return 0;
}

/* Bind, serve until a shutdown is done, and close the loop. */
static int serve(const taz_daemon_config_t *config, char ***restart_argv)
{
    const taz_daemon_ops_t *ops = config->ops;
    taz_server_t server;
    int rc;

    rc = taz_server_start(&server, config->host, config->port,
                          taz_conn_on_new_connection);
    if (rc != 0)
    {
        taz_log(TAZ_LOG_ERROR, "server start failed: %s", uv_strerror(rc));
        return rc;
    }

    taz_shutdown_bind(&server);
    taz_shutdown_set_observer(ops->shutting_down, config->context);
    ops->open_stop_path(config->context, &server.loop);
    taz_server_announce(&server);
    if (ops->listening != NULL)
    {
        ops->listening(config->context, &server);
    }
    uv_run(&server.loop, UV_RUN_DEFAULT);

    taz_shutdown_set_observer(NULL, NULL);
    if (ops->loop_returned != NULL)
    {
        ops->loop_returned(config->context);
    }
    rc = taz_shutdown_finish(&server);

    if (rc == 0 && ops->wants_restart_argv &&
        taz_shutdown_mode() == TAZ_SHUTDOWN_RESTART)
    {
        rc = build_restart_argv(config, server.port, restart_argv);
    }
    return rc;
}

int taz_daemon_run(const taz_daemon_config_t *config)
{
    char **restart_argv = NULL;
    int status;
    int exit_code;

    taz_log_init();
    if (config->ops->starting != NULL)
    {
        config->ops->starting(config->context);
    }

    status = serve(config, &restart_argv);

    config->ops->release(config->context);
    exit_code = config->ops->finished(config->context, status, restart_argv);
    taz_restart_args_free(restart_argv);
    return exit_code;
}

void taz_daemon_release(void)
{
    uv_library_shutdown();
    taz_platform_flush();
    taz_log_shutdown();
}

static void console_open_stop_path(void *context, uv_loop_t *loop)
{
    (void)context;
    taz_platform_init_signals(loop);
}

static void console_release(void *context)
{
    (void)context;
    taz_daemon_release();
}

static int console_finished(void *context, int status,
                            char *const *restart_argv)
{
    (void)context;
    if (restart_argv != NULL && taz_platform_reexec(restart_argv) != 0)
    {
        (void)fprintf(stderr, "error: restart re-exec of %s failed\n",
                      restart_argv[0]);
        status = -1;
    }
    return (status == 0) ? EXIT_SUCCESS : EXIT_FAILURE;
}

const taz_daemon_ops_t *taz_daemon_console_ops(void)
{
    static const taz_daemon_ops_t ops = {
        .open_stop_path = console_open_stop_path,
        .release = console_release,
        .finished = console_finished,
        .wants_restart_argv = 1,
    };

    return &ops;
}
