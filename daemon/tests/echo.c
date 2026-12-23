/* Cross-platform helper child process for the remote test suite: a shell-free
 * stand-in for `sh -c`, `cmd /c echo` and Python, so the suite can drive a
 * target that has none of them. Test-only, not installed.
 *
 * The arguments are actions, run in order:
 *   args X...   the rest of argv, one per line on stdout (ends the list)
 *   stdin       copy stdin to stdout until EOF
 *   err TEXT    TEXT and a newline on stderr
 *   out TEXT    TEXT and a newline on stdout
 *   env NAME    "NAME=value" on stdout, "NAME=<unset>" when absent
 *   cwd         the working directory on stdout
 *   whoami      the numeric uid (POSIX) or the account name (Windows)
 *   bytes N     N bytes of 'x' on stdout
 *   exit N      leave with status N now
 * The status is 0 after the last action, 2 on a malformed list. */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <direct.h>
#include <fcntl.h>
#include <io.h>
#include <windows.h>
#define TAZ_GETCWD _getcwd
#else
#include <unistd.h>
#define TAZ_GETCWD getcwd
#endif

enum
{
    USAGE_STATUS = 2,
    CWD_MAX = 4096,
    CHUNK = 4096
};

static void put_line(FILE *f, const char *s)
{
    (void)fputs(s, f);
    (void)fputc('\n', f);
}

static void copy_stdin(void)
{
    char buf[CHUNK];
    size_t n;
    while ((n = fread(buf, 1, sizeof buf, stdin)) > 0)
    {
        (void)fwrite(buf, 1, n, stdout);
    }
}

static void emit_bytes(unsigned long n)
{
    char buf[CHUNK];
    memset(buf, 'x', sizeof buf);
    while (n > 0)
    {
        size_t k = (n < sizeof buf) ? (size_t)n : sizeof buf;
        (void)fwrite(buf, 1, k, stdout);
        n -= (unsigned long)k;
    }
}

static void put_env(const char *name)
{
    const char *v = getenv(name);
    (void)fputs(name, stdout);
    (void)fputc('=', stdout);
    put_line(stdout, v ? v : "<unset>");
}

static int put_whoami(void)
{
#ifdef _WIN32
    char name[CWD_MAX];
    DWORD len = (DWORD)sizeof name;
    if (!GetUserNameA(name, &len))
    {
        return 0;
    }
    put_line(stdout, name);
#else
    (void)fprintf(stdout, "%lu\n", (unsigned long)getuid());
#endif
    return 1;
}

static int put_cwd(void)
{
    char buf[CWD_MAX];
    if (TAZ_GETCWD(buf, (int)sizeof buf) == NULL)
    {
        return 0;
    }
    put_line(stdout, buf);
    return 1;
}

int main(int argc, char **argv)
{
    int i = 1;
#ifdef _WIN32
    (void)_setmode(_fileno(stdin), _O_BINARY);
    (void)_setmode(_fileno(stdout), _O_BINARY);
    (void)_setmode(_fileno(stderr), _O_BINARY);
#endif
    while (i < argc)
    {
        const char *a = argv[i++];
        if (strcmp(a, "args") == 0)
        {
            for (; i < argc; i++)
            {
                put_line(stdout, argv[i]);
            }
        }
        else if (strcmp(a, "stdin") == 0)
        {
            copy_stdin();
        }
        else if (strcmp(a, "cwd") == 0)
        {
            if (!put_cwd())
            {
                return USAGE_STATUS;
            }
        }
        else if (strcmp(a, "whoami") == 0)
        {
            if (!put_whoami())
            {
                return USAGE_STATUS;
            }
        }
        else if (i < argc && strcmp(a, "err") == 0)
        {
            put_line(stderr, argv[i++]);
        }
        else if (i < argc && strcmp(a, "out") == 0)
        {
            put_line(stdout, argv[i++]);
        }
        else if (i < argc && strcmp(a, "env") == 0)
        {
            put_env(argv[i++]);
        }
        else if (i < argc && strcmp(a, "bytes") == 0)
        {
            emit_bytes(strtoul(argv[i++], NULL, 10));
        }
        else if (i < argc && strcmp(a, "exit") == 0)
        {
            (void)fflush(stdout);
            return (int)strtol(argv[i], NULL, 10);
        }
        else
        {
            return USAGE_STATUS;
        }
    }
    return 0;
}
