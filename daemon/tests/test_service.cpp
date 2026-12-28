// Unit tests for service.c: the command line a Windows service is registered
// with.

#include <string>
#include <vector>

#ifdef _WIN32
#include <windows.h>
#endif
// A second block: shellapi.h does not compile unless windows.h comes first.
#ifdef _WIN32
#include <shellapi.h>
#endif

#include <gtest/gtest.h>

#include "taz/service.h"

namespace
{

const char *const kSpaced = "C:\\Program Files\\TAZ\\tazd.exe";

std::string CommandLine(const char *exe, const char *host, int port)
{
    std::vector<char> out(1024);
    if (taz_service_command_line(exe, host, port, out.data(), out.size()) != 0)
    {
        return "<refused>";
    }
    return out.data();
}

TEST(ServiceCommandLine, APathWithSpacesIsQuoted)
{
    EXPECT_EQ(CommandLine(kSpaced, "127.0.0.1", 7),
              "\"C:\\Program Files\\TAZ\\tazd.exe\" --service --host "
              "127.0.0.1 --port 7");
}

TEST(ServiceCommandLine, APathWithoutSpacesIsQuotedToo)
{
    EXPECT_EQ(CommandLine("C:\\taz\\tazd.exe", "0.0.0.0", 65535),
              "\"C:\\taz\\tazd.exe\" --service --host 0.0.0.0 --port 65535");
}

TEST(ServiceCommandLine, AnIpv6Host)
{
    EXPECT_EQ(CommandLine("C:\\tazd.exe", "::1", 1),
              "\"C:\\tazd.exe\" --service --host ::1 --port 1");
}

TEST(ServiceCommandLine, APathThatCannotBeQuotedByHandIsRefused)
{
    EXPECT_EQ(CommandLine("C:\\a\"b\\tazd.exe", "::1", 1), "<refused>");
    EXPECT_EQ(CommandLine("C:\\taz\\", "::1", 1), "<refused>");
    EXPECT_EQ(CommandLine("", "::1", 1), "<refused>");
}

TEST(ServiceCommandLine, ABufferOneByteShortIsRefused)
{
    const std::string whole = CommandLine(kSpaced, "127.0.0.1", 7);
    // Every size up to the exact one, so no part of the line can overrun.
    for (std::size_t size = 0; size <= whole.size(); size++)
    {
        SCOPED_TRACE(size);
        std::vector<char> out(whole.size() + 8, '#');
        EXPECT_NE(
            taz_service_command_line(kSpaced, "127.0.0.1", 7, out.data(), size),
            0);
        EXPECT_EQ(std::string(out.data() + size, out.size() - size),
                  std::string(out.size() - size, '#'));
    }
    std::vector<char> out(whole.size() + 1);
    ASSERT_EQ(taz_service_command_line(kSpaced, "127.0.0.1", 7, out.data(),
                                       out.size()),
              0);
    EXPECT_EQ(out.data(), whole);
}

TEST(ServiceCommandLine, TheHelperIsTheSameExeQuoted)
{
    std::vector<char> out(1024);
    ASSERT_EQ(
        taz_service_relaunch_command_line(kSpaced, out.data(), out.size()), 0);
    EXPECT_STREQ(out.data(),
                 "\"C:\\Program Files\\TAZ\\tazd.exe\" service relaunch");
    const std::size_t exact = std::string(out.data()).size();
    EXPECT_NE(taz_service_relaunch_command_line(kSpaced, out.data(), exact), 0);
    EXPECT_NE(taz_service_relaunch_command_line("", out.data(), out.size()), 0);
}

#ifdef _WIN32
TEST(ServiceCommandLine, WindowsSplitsItBackIntoTheSameArguments)
{
    const std::string line = CommandLine(kSpaced, "::1", 7);
    const std::wstring wide(line.begin(), line.end()); // ASCII only
    int argc = 0;
    wchar_t **argv = CommandLineToArgvW(wide.c_str(), &argc);
    ASSERT_NE(argv, nullptr);
    const std::vector<std::wstring> got(argv, argv + argc);
    LocalFree(static_cast<void *>(argv));
    const std::vector<std::wstring> want = {L"C:\\Program Files\\TAZ\\tazd.exe",
                                            L"--service",
                                            L"--host",
                                            L"::1",
                                            L"--port",
                                            L"7"};
    EXPECT_EQ(got, want);
}
#endif

} // namespace
