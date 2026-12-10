/* Every printf conversion the daemon's sources use, with boundary values,
 * compared with the result C99 requires. The C runtimes the daemon is built
 * against do not all read these alike (Microsoft's msvcrt.dll has no %zu and
 * takes %lld and wide %ls its own way), so each build runs this.
 *
 * Each call passes its format as a literal to snprintf or swprintf, so that
 * the conversions covered here can be read from this file. Buffers are far
 * larger than any result: only a precision may truncate. */
#include <limits.h>
#include <locale.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#define BUF_CHARS 256

#if SIZE_MAX > 0xFFFFFFFFU
#define EXPECT_SIZE_MAX "18446744073709551615"
#else
#define EXPECT_SIZE_MAX "4294967295"
#endif

#if ULONG_MAX > 0xFFFFFFFFU
#define EXPECT_ULONG_MAX   "18446744073709551615"
#define EXPECT_LONG_MIN    "-9223372036854775808"
#define EXPECT_ULONG_MAX_W L"18446744073709551615"
#define EXPECT_LONG_MIN_W  L"-9223372036854775808"
#else
#define EXPECT_ULONG_MAX   "4294967295"
#define EXPECT_LONG_MIN    "-2147483648"
#define EXPECT_ULONG_MAX_W L"4294967295"
#define EXPECT_LONG_MIN_W  L"-2147483648"
#endif

static int g_checks = 0;

static void check_narrow(const char *format, int written, const char *got,
                         const char *expected)
{
    g_checks++;
    if (written == (int)strlen(expected) && strcmp(got, expected) == 0)
    {
        return;
    }
    (void)fprintf(stderr,
                  "format-conformance: \"%s\" returned %d, got \"%s\", "
                  "expected \"%s\"\n",
                  format, written, got, expected);
    exit(EXIT_FAILURE);
}

/* Wide strings are reported as code units: stderr's encoding must not be able
 * to hide a difference. */
static void print_units(const char *label, const wchar_t *text)
{
    (void)fprintf(stderr, "  %s:", label);
    for (size_t i = 0; text[i] != L'\0'; i++)
    {
        (void)fprintf(stderr, " %04lX", (unsigned long)text[i]);
    }
    (void)fprintf(stderr, "\n");
}

static void check_wide(const char *format, int written, const wchar_t *got,
                       const wchar_t *expected)
{
    g_checks++;
    if (written == (int)wcslen(expected) && wcscmp(got, expected) == 0)
    {
        return;
    }
    (void)fprintf(stderr, "format-conformance: wide \"%s\" returned %d\n",
                  format, written);
    print_units("got     ", got);
    print_units("expected", expected);
    exit(EXIT_FAILURE);
}

static void check_integers(void)
{
    char got[BUF_CHARS] = "";
    int n;

    n = snprintf(got, sizeof(got), "%d", INT_MIN);
    check_narrow("%d", n, got, "-2147483648");
    n = snprintf(got, sizeof(got), "%u", UINT_MAX);
    check_narrow("%u", n, got, "4294967295");
    n = snprintf(got, sizeof(got), "%ld", LONG_MIN);
    check_narrow("%ld", n, got, EXPECT_LONG_MIN);
    n = snprintf(got, sizeof(got), "%lu", ULONG_MAX);
    check_narrow("%lu", n, got, EXPECT_ULONG_MAX);

    n = snprintf(got, sizeof(got), "%lld", LLONG_MIN);
    check_narrow("%lld", n, got, "-9223372036854775808");
    n = snprintf(got, sizeof(got), "%lld", -4294967297LL);
    check_narrow("%lld", n, got, "-4294967297");
    n = snprintf(got, sizeof(got), "%llu", ULLONG_MAX);
    check_narrow("%llu", n, got, "18446744073709551615");
    n = snprintf(got, sizeof(got), "%llu", 4294967297ULL);
    check_narrow("%llu", n, got, "4294967297");

    n = snprintf(got, sizeof(got), "%zu", (size_t)SIZE_MAX);
    check_narrow("%zu", n, got, EXPECT_SIZE_MAX);
#if SIZE_MAX > 0xFFFFFFFFU
    n = snprintf(got, sizeof(got), "%zu", (size_t)4294967297ULL);
    check_narrow("%zu", n, got, "4294967297");
#endif

    n = snprintf(got, sizeof(got), "%08lX", 0xDEADBEEFUL);
    check_narrow("%08lX", n, got, "DEADBEEF");
    n = snprintf(got, sizeof(got), "%08lX", 0x5UL);
    check_narrow("%08lX", n, got, "00000005");
    n = snprintf(got, sizeof(got), "%04o", 0755U);
    check_narrow("%04o", n, got, "0755");
    n = snprintf(got, sizeof(got), "%04o", 07U);
    check_narrow("%04o", n, got, "0007");
}

static void check_strings(void)
{
    char got[BUF_CHARS] = "";
    char hundred[101];
    char first_64[65];
    int n;

    n = snprintf(got, sizeof(got), "%s", "taz");
    check_narrow("%s", n, got, "taz");

    (void)memset(hundred, 'x', 100);
    hundred[100] = '\0';
    (void)memset(first_64, 'x', 64);
    first_64[64] = '\0';
    n = snprintf(got, sizeof(got), "%.64s", hundred);
    check_narrow("%.64s", n, got, first_64);
}

/* A conversion read with the wrong width also corrupts every argument after
 * it, which only a format with several arguments shows. */
static void check_argument_order(void)
{
    char got[BUF_CHARS] = "";
    int n;

    n = snprintf(got, sizeof(got), "exit=%lld signal=%d%s output=%zu end=%u",
                 4294967297LL, 9, " timed_out", (size_t)SIZE_MAX, 7U);
    check_narrow("exit=%lld signal=%d%s output=%zu end=%u", n, got,
                 "exit=4294967297 signal=9 timed_out output=" EXPECT_SIZE_MAX
                 " end=7");
    n = snprintf(got, sizeof(got), "received %llu bytes, announced %llu",
                 ULLONG_MAX, 4294967297ULL);
    check_narrow("received %llu bytes, announced %llu", n, got,
                 "received 18446744073709551615 bytes, announced 4294967297");
}

static void check_wide_formats(void)
{
    wchar_t got[BUF_CHARS] = L"";
    int n;

    n = swprintf(got, BUF_CHARS, L"%lu", ULONG_MAX);
    check_wide("%lu", n, got, EXPECT_ULONG_MAX_W);
    n = swprintf(got, BUF_CHARS, L"%ld", LONG_MIN);
    check_wide("%ld", n, got, EXPECT_LONG_MIN_W);

    /* Escapes, so the expected text does not depend on how the compiler
     * decodes this file. */
    n = swprintf(got, BUF_CHARS, L"%ls", L"caf\u00e9 \u65e5\u672c");
    check_wide("%ls", n, got, L"caf\u00e9 \u65e5\u672c");
    n = swprintf(got, BUF_CHARS, L"%ls\\%ls", L"DOM\u00c4NE", L"\u65e5\u672c");
    check_wide("%ls\\%ls", n, got, L"DOM\u00c4NE\\\u65e5\u672c");
}

/* Not a conversion the daemon uses: a canary for the CRT configuration. A
 * mingw build without __USE_MINGW_ANSI_STDIO=1 formats through msvcrt.dll,
 * whose long double is 64 bits where mingw's is 80, so %Lg prints garbage on
 * every Windows version; the conversions above differ only on old ones (XP's
 * msvcrt has no %zu), which a run on a current host would not show. MSVC's
 * long double is double, and its %Lg reads it so. */
static void check_runtime(void)
{
    char narrow[BUF_CHARS] = "";
    wchar_t wide[BUF_CHARS] = L"";
    int n;

    n = snprintf(narrow, sizeof(narrow), "%Lg", 1.5L);
    check_narrow("%Lg", n, narrow, "1.5");
    n = swprintf(wide, BUF_CHARS, L"%Lg", 1.5L);
    check_wide("%Lg", n, wide, L"1.5");
}

int main(void)
{
#ifndef _WIN32
    /* musl's swprintf converts through the locale's multibyte encoding, which
     * in the "C" locale cannot hold the non-ASCII strings below. Windows runs
     * in the "C" locale, as the daemon does: it never calls setlocale. */
    if (setlocale(LC_CTYPE, "C.UTF-8") == NULL)
    {
        (void)fprintf(stderr, "format-conformance: no C.UTF-8 locale\n");
        return EXIT_FAILURE;
    }
#endif

    check_integers();
    check_strings();
    check_argument_order();
    check_wide_formats();
    check_runtime();

    (void)printf("format-conformance: %d checks pass\n", g_checks);
    return 0;
}
