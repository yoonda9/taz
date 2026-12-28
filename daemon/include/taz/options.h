#ifndef TAZ_OPTIONS_H
#define TAZ_OPTIONS_H

#ifdef __cplusplus
extern "C"
{
#endif

    typedef enum taz_options_action_e
    {
        TAZ_OPTIONS_RUN = 0,           /* serve on host:port */
        TAZ_OPTIONS_VERSION,           /* print the version and exit */
        TAZ_OPTIONS_SERVICE_INSTALL,   /* register the service */
        TAZ_OPTIONS_SERVICE_UNINSTALL, /* remove it */
        TAZ_OPTIONS_SERVICE_RELAUNCH,  /* internal: start it once stopped */
        TAZ_OPTIONS_SERVICE_RUN        /* serve under the service manager */
    } taz_options_action_t;

    typedef struct taz_options_s
    {
        taz_options_action_t action;
        const char *host; /* points into argv, or at the default */
        int port;         /* 0: any free port */
    } taz_options_t;

    /* Why a command line was refused. The error line is before, argument and
     * after, joined: argument is a pointer (into argv where the line quotes
     * what was typed), so no length of it is ever cut. */
    typedef struct taz_options_error_s
    {
        const char *before;
        const char *argument;
        const char *after;
        int show_usage; /* nonzero: the usage text follows the line */
    } taz_options_error_t;

    /* Read argv[1..argc-1] (argv[argc] is NULL, as main's is) into *options.
     * --version stops the reading there. Returns 0, or nonzero with *error
     * filled in. Prints nothing.
     *
     * With service_supported nonzero, a first argument "service" starts
     * "install --port N [--host H]", "uninstall" or "relaunch", and --service
     * selects TAZ_OPTIONS_SERVICE_RUN; with zero both are unknown options.
     * Only install judges the host, since it registers it for later; for the
     * other actions the listener does. */
    int taz_options_parse(int argc, char *const argv[], int service_supported,
                          taz_options_t *options, taz_options_error_t *error);

#ifdef __cplusplus
}
#endif

#endif /* TAZ_OPTIONS_H */
