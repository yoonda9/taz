#ifndef TAZ_SERVICE_H
#define TAZ_SERVICE_H

#include <stddef.h>

#ifdef __cplusplus
extern "C"
{
#endif

/* What the Windows service is registered as. */
#define TAZ_SERVICE_NAME         "tazd"
#define TAZ_SERVICE_DISPLAY_NAME "TAZ Test Agent Daemon"
#define TAZ_SERVICE_DESCRIPTION                                                \
    "Test Agent Zero: runs tests on this machine for remote clients."
#define TAZ_SERVICE_DEPENDENCY "Tcpip"

/* Failure actions: restart after the first delay, then the second, then the
 * last for every later failure; the count resets after the period. */
#define TAZ_SERVICE_RESTART_FIRST_MS   1000
#define TAZ_SERVICE_RESTART_SECOND_MS  5000
#define TAZ_SERVICE_RESTART_LATER_MS   30000
#define TAZ_SERVICE_FAILURE_RESET_SECS 86400

    /* The command line the service manager runs: exepath, always quoted,
     * then "--service --host HOST --port PORT". Returns 0, or -1 when exepath
     * is empty, holds a quote or ends in a backslash (none of which a path of
     * an executable does), or when the line with its NUL does not fit in
     * out_size. Nothing is written past out_size. */
    int taz_service_command_line(const char *exepath, const char *host,
                                 int port, char *out, size_t out_size);

    /* The command line of the helper that starts the service again: exepath,
     * quoted the same way, then "service relaunch". Same result as above. */
    int taz_service_relaunch_command_line(const char *exepath, char *out,
                                          size_t out_size);

#ifdef __cplusplus
}
#endif

#endif /* TAZ_SERVICE_H */
