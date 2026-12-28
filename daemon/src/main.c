#include <stdio.h>
#include <stdlib.h>

#include "taz/build_info.h"
#include "taz/daemon.h"
#include "taz/options.h"
#ifdef _WIN32
#include "taz/service_win32.h"
#include "taz/win32_compat.h"
#endif

/* The service command line exists on Windows only. */
#ifdef _WIN32
#define TAZ_SERVICE_SUPPORTED 1
#else
#define TAZ_SERVICE_SUPPORTED 0
#endif

static void usage(const char *prog)
{
    (void)fprintf(stderr,
                  "Usage: %s [--host HOST] [--port PORT] [--version]\n"
                  "  --host HOST  IPv4 or IPv6 literal to listen on (default "
                  "127.0.0.1; 0.0.0.0 or :: accept remote clients)\n"
                  "  --port PORT  TCP port (default 0: any free port)\n",
                  prog);
#ifdef _WIN32
    (void)fprintf(stderr,
                  "       %s service install --port PORT [--host HOST]\n"
                  "       %s service uninstall\n",
                  prog, prog);
#endif
}

int main(int argc, char *argv[])
{
    taz_options_t options;
    taz_options_error_t error;
    taz_daemon_config_t config;

    if (taz_options_parse(argc, argv, TAZ_SERVICE_SUPPORTED, &options,
                          &error) != 0)
    {
        (void)fprintf(stderr, "error: %s%s%s\n", error.before, error.argument,
                      error.after);
        if (error.show_usage)
        {
            usage(argv[0]);
        }
        return EXIT_FAILURE;
    }
    if (options.action == TAZ_OPTIONS_VERSION)
    {
        (void)printf("tazd %s (%s)\n", taz_build_version(), taz_build_id());
#ifdef _WIN32
        /* The test suite reads this line to know what to expect. */
        if (taz_win32_fallbacks_forced())
        {
            (void)printf("legacy fallbacks: forced\n");
        }
#endif
        return EXIT_SUCCESS;
    }
#ifdef _WIN32
    if (options.action == TAZ_OPTIONS_SERVICE_INSTALL)
    {
        return taz_service_install(options.host, options.port);
    }
    if (options.action == TAZ_OPTIONS_SERVICE_UNINSTALL)
    {
        return taz_service_uninstall();
    }
    if (options.action == TAZ_OPTIONS_SERVICE_RELAUNCH)
    {
        return taz_service_relaunch();
    }
#endif

    config.host = options.host;
    config.port = options.port;
    config.argc = argc;
    config.argv = argv;
    config.ops = taz_daemon_console_ops();
    config.context = NULL;
#ifdef _WIN32
    if (options.action == TAZ_OPTIONS_SERVICE_RUN)
    {
        return taz_service_run(&config);
    }
#endif
    return taz_daemon_run(&config);
}
