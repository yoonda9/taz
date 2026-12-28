#include "taz/service.h"

#include <stdio.h>
#include <string.h>

#include "taz/cmdline.h"

#define TAZ_SERVICE_PORT_TEXT_MAX 16U
/* --service --host H --port N, and the NULL that ends the list. */
#define TAZ_SERVICE_ARGS_MAX 6U

/* The executable's path, always quoted, then args. */
static int quoted_command_line(const char *exepath, char *const args[],
                               char *out, size_t out_size)
{
    size_t length = strlen(exepath);
    int written;

    if (length == 0U || strchr(exepath, '"') != NULL ||
        exepath[length - 1U] == '\\')
    {
        return -1;
    }
    written = snprintf(out, out_size, "\"%s\" ", exepath);
    if (written < 0 || (size_t)written >= out_size)
    {
        return -1;
    }
    return taz_cmdline_build(args, out + written, out_size - (size_t)written);
}

int taz_service_command_line(const char *exepath, const char *host, int port,
                             char *out, size_t out_size)
{
    char service_flag[] = "--service";
    char host_flag[] = "--host";
    char port_flag[] = "--port";
    char port_text[TAZ_SERVICE_PORT_TEXT_MAX];
    char *args[TAZ_SERVICE_ARGS_MAX];
    size_t n = 0U;

    (void)snprintf(port_text, sizeof(port_text), "%d", port);
    args[n++] = service_flag;
    args[n++] = host_flag;
    args[n++] = (char *)host; /* taz_cmdline_build only reads it */
    args[n++] = port_flag;
    args[n++] = port_text;
    args[n] = NULL;
    return quoted_command_line(exepath, args, out, out_size);
}

int taz_service_relaunch_command_line(const char *exepath, char *out,
                                      size_t out_size)
{
    char service_word[] = "service";
    char relaunch_word[] = "relaunch";
    char *const args[] = {service_word, relaunch_word, NULL};

    return quoted_command_line(exepath, args, out, out_size);
}
