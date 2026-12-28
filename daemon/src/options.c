#include "taz/options.h"

#include <stdlib.h>
#include <string.h>

#define TAZ_PORT_MAX   65535
#define TAZ_STRTOL_DEC 10

static int refuse(taz_options_error_t *error, const char *before,
                  const char *argument, const char *after, int show_usage)
{
    error->before = before;
    error->argument = argument;
    error->after = after;
    error->show_usage = show_usage;
    return -1;
}

int taz_options_parse(int argc, char *const argv[], taz_options_t *options,
                      taz_options_error_t *error)
{
    int i;

    options->action = TAZ_OPTIONS_RUN;
    options->host = "127.0.0.1";
    options->port = 0;

    for (i = 1; i < argc; i++)
    {
        const char *option = argv[i];

        if (strcmp(option, "--version") == 0)
        {
            options->action = TAZ_OPTIONS_VERSION;
            return 0;
        }
        if (strcmp(option, "--host") != 0 && strcmp(option, "--port") != 0)
        {
            return refuse(error, "unknown option '", option, "'", 1);
        }
        if (i + 1 >= argc)
        {
            return refuse(error, "", option, " requires an argument", 1);
        }
        ++i;
        if (strcmp(option, "--host") == 0)
        {
            options->host = argv[i];
        }
        else
        {
            char *end;
            long port = strtol(argv[i], &end, TAZ_STRTOL_DEC);

            if (*end != '\0' || port < 0 || port > TAZ_PORT_MAX)
            {
                return refuse(error, "invalid port '", argv[i], "'", 0);
            }
            options->port = (int)port;
        }
    }
    return 0;
}
