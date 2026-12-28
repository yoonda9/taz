#include "taz/options.h"

#include <stdlib.h>
#include <string.h>

#include "taz/server.h"

#define TAZ_PORT_MAX   65535
#define TAZ_STRTOL_DEC 10
/* argv: program, "service", command, then the command's own options. */
#define TAZ_SERVICE_COMMAND_ARG 2
#define TAZ_SERVICE_OPTION_ARG  3

static int refuse(taz_options_error_t *error, const char *before,
                  const char *argument, const char *after, int show_usage)
{
    error->before = before;
    error->argument = argument;
    error->after = after;
    error->show_usage = show_usage;
    return -1;
}

/* Store the value of option, --host or --port; value is NULL when nothing
 * follows the option. */
static int read_value(const char *option, const char *value,
                      taz_options_t *options, taz_options_error_t *error)
{
    char *end;
    long port;

    if (value == NULL)
    {
        return refuse(error, "", option, " requires an argument", 1);
    }
    if (strcmp(option, "--host") == 0)
    {
        options->host = value;
        return 0;
    }
    port = strtol(value, &end, TAZ_STRTOL_DEC);
    if (*end != '\0' || port < 0 || port > TAZ_PORT_MAX)
    {
        return refuse(error, "invalid port '", value, "'", 0);
    }
    options->port = (int)port;
    return 0;
}

static int is_value_option(const char *option)
{
    return strcmp(option, "--host") == 0 || strcmp(option, "--port") == 0;
}

/* "service install": --port is required, and both values are registered for
 * later runs, so they are judged now. */
static int parse_install(int argc, char *const argv[], taz_options_t *options,
                         taz_options_error_t *error)
{
    struct sockaddr_storage address;
    const char *port_text = NULL;
    int i;

    for (i = TAZ_SERVICE_OPTION_ARG; i < argc; i++)
    {
        const char *option = argv[i];

        if (!is_value_option(option))
        {
            return refuse(error, "unknown option '", option, "'", 1);
        }
        /* argv ends with NULL, so this is the value or NULL. */
        if (read_value(option, argv[i + 1], options, error) != 0)
        {
            return -1;
        }
        i++;
        if (strcmp(option, "--port") == 0)
        {
            port_text = argv[i];
        }
    }
    if (port_text == NULL)
    {
        return refuse(error, "", "service install", " requires --port", 1);
    }
    if (options->port == 0)
    {
        return refuse(error, "invalid port '", port_text, "'", 0);
    }
    if (taz_server_parse_host(options->host, options->port, &address) != 0)
    {
        return refuse(error, "invalid host '", options->host, "'", 0);
    }
    return 0;
}

static int parse_service(int argc, char *const argv[], taz_options_t *options,
                         taz_options_error_t *error)
{
    const char *command;

    if (argc < TAZ_SERVICE_OPTION_ARG)
    {
        return refuse(error, "", "service",
                      " requires a command: install or uninstall", 1);
    }
    command = argv[TAZ_SERVICE_COMMAND_ARG];
    if (strcmp(command, "install") == 0)
    {
        options->action = TAZ_OPTIONS_SERVICE_INSTALL;
        return parse_install(argc, argv, options, error);
    }
    if (strcmp(command, "uninstall") == 0)
    {
        options->action = TAZ_OPTIONS_SERVICE_UNINSTALL;
    }
    else if (strcmp(command, "relaunch") == 0)
    {
        options->action = TAZ_OPTIONS_SERVICE_RELAUNCH;
    }
    else
    {
        return refuse(error, "unknown service command '", command, "'", 1);
    }
    if (argc > TAZ_SERVICE_OPTION_ARG)
    {
        return refuse(error, "unknown option '", argv[TAZ_SERVICE_OPTION_ARG],
                      "'", 1);
    }
    return 0;
}

int taz_options_parse(int argc, char *const argv[], int service_supported,
                      taz_options_t *options, taz_options_error_t *error)
{
    int i;

    options->action = TAZ_OPTIONS_RUN;
    options->host = "127.0.0.1";
    options->port = 0;

    if (service_supported && argc > 1 && strcmp(argv[1], "service") == 0)
    {
        return parse_service(argc, argv, options, error);
    }
    for (i = 1; i < argc; i++)
    {
        const char *option = argv[i];

        if (strcmp(option, "--version") == 0)
        {
            options->action = TAZ_OPTIONS_VERSION;
            return 0;
        }
        if (service_supported && strcmp(option, "--service") == 0)
        {
            options->action = TAZ_OPTIONS_SERVICE_RUN;
        }
        else if (!is_value_option(option))
        {
            return refuse(error, "unknown option '", option, "'", 1);
        }
        else if (read_value(option, argv[i + 1], options, error) != 0)
        {
            return -1;
        }
        else
        {
            i++;
        }
    }
    return 0;
}
