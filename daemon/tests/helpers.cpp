#include "helpers.h"

#include <cstdio>
#include <cstdlib>
#include <map>
#include <string>

#ifdef _WIN32
#include <windows.h>
#else
#include <climits>

#include <sys/stat.h>
#include <unistd.h>
#endif

namespace
{

[[noreturn]] void Die(const std::string &message)
{
    (void)std::fprintf(stderr, "taz_test_helper: %s\n", message.c_str());
    (void)std::fflush(stderr);
    std::abort();
}

#ifdef _WIN32

std::wstring Widen(const std::string &utf8)
{
    const int length =
        MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, nullptr, 0);
    if (length <= 0)
    {
        Die("cannot convert a path to UTF-16");
    }
    std::wstring wide(static_cast<size_t>(length), L'\0');
    (void)MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, wide.data(),
                              length);
    wide.resize(static_cast<size_t>(length) - 1U);
    return wide;
}

std::string Narrow(const std::wstring &wide)
{
    const int length = WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), -1,
                                           nullptr, 0, nullptr, nullptr);
    if (length <= 0)
    {
        Die("cannot convert a path to UTF-8");
    }
    std::string utf8(static_cast<size_t>(length), '\0');
    (void)WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), -1, utf8.data(), length,
                              nullptr, nullptr);
    utf8.resize(static_cast<size_t>(length) - 1U);
    return utf8;
}

std::string TestBinaryPath()
{
    std::wstring path(32768U, L'\0');
    const DWORD length = GetModuleFileNameW(nullptr, path.data(),
                                            static_cast<DWORD>(path.size()));
    if (length == 0 || length >= path.size())
    {
        Die("GetModuleFileNameW failed");
    }
    path.resize(length);
    return Narrow(path);
}

bool FileExists(const std::string &path)
{
    const DWORD attributes = GetFileAttributesW(Widen(path).c_str());
    return attributes != INVALID_FILE_ATTRIBUTES &&
           (attributes & FILE_ATTRIBUTE_DIRECTORY) == 0;
}

constexpr char kSeparator = '\\';
constexpr const char *kExeSuffix = ".exe";

#else

std::string TestBinaryPath()
{
    char path[PATH_MAX];
    const ssize_t length = readlink("/proc/self/exe", path, sizeof(path));
    if (length <= 0 || static_cast<size_t>(length) >= sizeof(path))
    {
        Die("cannot read /proc/self/exe");
    }
    return std::string(path, static_cast<size_t>(length));
}

bool FileExists(const std::string &path)
{
    struct stat info{};
    return stat(path.c_str(), &info) == 0 && S_ISREG(info.st_mode);
}

constexpr char kSeparator = '/';
constexpr const char *kExeSuffix = "";

#endif

} // namespace

const char *taz_test_helper(const char *name)
{
    // Entries are never erased, so the returned c_str() stays valid.
    static std::map<std::string, std::string> paths;

    const auto found = paths.find(name);
    if (found != paths.end())
    {
        return found->second.c_str();
    }

    const std::string binary = TestBinaryPath();
    const std::string path =
        binary.substr(0, binary.find_last_of(kSeparator) + 1U) + name +
        kExeSuffix;
    if (!FileExists(path))
    {
        Die(path + " not found");
    }
    return paths.emplace(name, path).first->second.c_str();
}
