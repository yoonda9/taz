// Tests for HostInfo collection: the uname architecture mapping and the fill.

#include <string>

#include <gtest/gtest.h>

#include "taz/build_target.h"
#include "taz/host_info.h"
#include "taz/payload.h"
#include "taz/v1/daemon_control.pb.h"

#ifdef _WIN32
#include <windows.h>

#include "taz/win32_compat.h"
#else
#include <sys/utsname.h>
#endif

namespace
{

class HostInfo : public ::testing::Test
{
  protected:
    void TearDown() override
    {
        taz_host_info_set_raw_for_tests(nullptr);
    }
};

struct ArchCase
{
    const char *machine;
    const char *expected;
};

} // namespace

TEST(HostInfoMapping, ArchFromUnameMapsTheKnownMachines)
{
    const ArchCase cases[] = {
        {"x86_64", "amd64"},  {"i386", "386"},       {"i486", "386"},
        {"i586", "386"},      {"i686", "386"},       {"aarch64", "arm64"},
        {"arm64", "arm64"},   {"armv7l", "unknown"}, {"riscv64", "unknown"},
        {"", "unknown"},      {"X86_64", "unknown"}, {"x86_64 ", "unknown"},
        {nullptr, "unknown"},
    };
    for (const ArchCase &c : cases)
    {
        EXPECT_STREQ(taz_host_info_arch_from_uname(c.machine), c.expected)
            << "machine: " << (c.machine != nullptr ? c.machine : "(null)");
    }
}

TEST_F(HostInfo, FillNamesThisBuild)
{
    taz_v1_HostInfo info = taz_v1_HostInfo_init_zero;
    taz_host_info_fill(&info);

    const std::string platform =
        std::string(info.os_family) + "/" + info.process_arch;
    EXPECT_EQ(platform, taz_payload_platform());
    EXPECT_EQ(std::string(info.process_arch), TAZ_BUILD_ARCH);
    EXPECT_EQ(std::string(info.os_family), TAZ_BUILD_OS);
}

#ifndef _WIN32
TEST_F(HostInfo, FillMatchesUname)
{
    struct utsname uts{};
    ASSERT_EQ(uname(&uts), 0);

    taz_v1_HostInfo info = taz_v1_HostInfo_init_zero;
    taz_host_info_fill(&info);

    EXPECT_EQ(std::string(info.os_version), uts.release);
    EXPECT_EQ(std::string(info.machine_arch),
              taz_host_info_arch_from_uname(uts.machine));
    EXPECT_STRNE(info.machine_arch, "unknown");
    EXPECT_FALSE(info.wow64);
    EXPECT_STREQ(info.os_servicepack, "");
    EXPECT_STREQ(info.min_os_floor, "");
}
#endif

TEST_F(HostInfo, OverrideReplacesTheCollectedFacts)
{
    const taz_host_info_raw_t raw = {"9.9.9", "Service Pack 1", "386", "5.0",
                                     true};
    taz_host_info_set_raw_for_tests(&raw);

    taz_v1_HostInfo info = taz_v1_HostInfo_init_zero;
    taz_host_info_fill(&info);

    EXPECT_EQ(std::string(info.os_version), "9.9.9");
    EXPECT_EQ(std::string(info.os_servicepack), "Service Pack 1");
    EXPECT_EQ(std::string(info.machine_arch), "386");
    EXPECT_EQ(std::string(info.min_os_floor), "5.0");
    EXPECT_TRUE(info.wow64);
    EXPECT_EQ(std::string(info.process_arch), TAZ_BUILD_ARCH);
}

#ifdef _WIN32
namespace
{

// Offsets in the PE file: e_lfanew in the DOS header, then the signature and
// the COFF header ahead of the optional header, and the two OS version fields.
constexpr DWORD kLfanewOffset = 0x3CU;
constexpr DWORD kOptionalHeaderOffset = 24U;
constexpr DWORD kMajorOsOffset = 40U;
constexpr DWORD kMinorOsOffset = 42U;

const taz_win32_proc_id_t kMachineProcs[] = {
    TAZ_WIN32_IS_WOW64_PROCESS2,
    TAZ_WIN32_IS_WOW64_PROCESS,
    TAZ_WIN32_GET_NATIVE_SYSTEM_INFO,
};

class HostInfoWindows : public HostInfo
{
  protected:
    void TearDown() override
    {
        taz_win32_set_version_for_tests(-1, 0);
        for (const taz_win32_proc_id_t id : kMachineProcs)
        {
            taz_win32_set_missing_for_tests(id, -1);
        }
        HostInfo::TearDown();
    }
};

taz_v1_HostInfo Fill()
{
    taz_v1_HostInfo info = taz_v1_HostInfo_init_zero;
    taz_host_info_fill(&info);
    return info;
}

// The variable's value, or "" when it is unset.
std::string Environment(const char *name)
{
    char value[64] = "";
    const DWORD length = GetEnvironmentVariableA(name, value, sizeof(value));
    return length > 0U && length < sizeof(value) ? std::string(value) : "";
}

std::string ArchFromEnvironment(const std::string &name)
{
    if (name == "AMD64")
    {
        return "amd64";
    }
    if (name == "x86")
    {
        return "386";
    }
    return name == "ARM64" ? "arm64" : "unknown";
}

template <typename T> bool ReadAt(HANDLE file, DWORD offset, T *value)
{
    DWORD got = 0U;
    return SetFilePointer(file, static_cast<LONG>(offset), nullptr,
                          FILE_BEGIN) != INVALID_SET_FILE_POINTER &&
           ReadFile(file, value, sizeof(*value), &got, nullptr) != FALSE &&
           got == sizeof(*value);
}

} // namespace

TEST_F(HostInfoWindows, OsVersionIsTheKernelsWhateverTheOverride)
{
    using rtl_get_version_fn = LONG(WINAPI *)(PRTL_OSVERSIONINFOW);
    const HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    ASSERT_NE(ntdll, nullptr);
    const auto rtl_get_version = reinterpret_cast<rtl_get_version_fn>(
        GetProcAddress(ntdll, "RtlGetVersion"));
    ASSERT_NE(rtl_get_version, nullptr);
    RTL_OSVERSIONINFOW version{};
    version.dwOSVersionInfoSize = sizeof(version);
    ASSERT_EQ(rtl_get_version(&version), 0);
    const std::string expected = std::to_string(version.dwMajorVersion) + "." +
                                 std::to_string(version.dwMinorVersion) + "." +
                                 std::to_string(version.dwBuildNumber);
    char pack[512] = "";
    ASSERT_GT(WideCharToMultiByte(CP_UTF8, 0, version.szCSDVersion, -1, pack,
                                  sizeof(pack), nullptr, nullptr),
              0);

    const taz_v1_HostInfo info = Fill();
    EXPECT_EQ(std::string(info.os_version), expected);
    EXPECT_EQ(std::string(info.os_servicepack), pack);

    taz_win32_set_version_for_tests(5, 1);
    EXPECT_FALSE(taz_win32_at_least(6, 0));
    EXPECT_EQ(std::string(Fill().os_version), expected);
}

TEST_F(HostInfoWindows, MachineFollowsEachLookupInTurn)
{
    const std::string wow_arch = Environment("PROCESSOR_ARCHITEW6432");
    const bool under_wow64 = sizeof(void *) == 4U && !wow_arch.empty();
    const std::string native = ArchFromEnvironment(
        under_wow64 ? wow_arch : Environment("PROCESSOR_ARCHITECTURE"));
    ASSERT_NE(native, "unknown");
    // What a process is told about the machine when it can only ask for the
    // one it was built for.
    const std::string built_for =
        under_wow64 ? std::string(TAZ_BUILD_ARCH) : native;

    for (const taz_win32_proc_id_t id : kMachineProcs)
    {
        taz_win32_set_missing_for_tests(id, 0);
    }
    taz_v1_HostInfo info = Fill();
    EXPECT_EQ(std::string(info.machine_arch), native);
    EXPECT_EQ(info.wow64, under_wow64);

    taz_win32_set_missing_for_tests(TAZ_WIN32_IS_WOW64_PROCESS2, 1);
    info = Fill();
    // On ARM64 GetNativeSystemInfo may describe the emulated machine.
    if (native != "arm64")
    {
        EXPECT_EQ(std::string(info.machine_arch), native);
    }
    EXPECT_EQ(info.wow64, under_wow64);

    taz_win32_set_missing_for_tests(TAZ_WIN32_GET_NATIVE_SYSTEM_INFO, 1);
    info = Fill();
    EXPECT_EQ(std::string(info.machine_arch), built_for);
    EXPECT_EQ(info.wow64, under_wow64);

    taz_win32_set_missing_for_tests(TAZ_WIN32_IS_WOW64_PROCESS, 1);
    info = Fill();
    EXPECT_EQ(std::string(info.machine_arch), built_for);
    EXPECT_FALSE(info.wow64);

    for (const taz_win32_proc_id_t id : kMachineProcs)
    {
        taz_win32_set_missing_for_tests(id, -1);
    }
    info = Fill();
    const bool forced = taz_win32_fallbacks_forced();
    EXPECT_EQ(std::string(info.machine_arch), forced ? built_for : native);
    EXPECT_EQ(info.wow64, !forced && under_wow64);
}

TEST_F(HostInfoWindows, FloorIsTheImagesOwnStamp)
{
    wchar_t path[MAX_PATH] = L"";
    const DWORD length = GetModuleFileNameW(nullptr, path, MAX_PATH);
    ASSERT_GT(length, 0U);
    ASSERT_LT(length, static_cast<DWORD>(MAX_PATH));
    HANDLE file = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, nullptr,
                              OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    ASSERT_NE(file, INVALID_HANDLE_VALUE);
    DWORD lfanew = 0U;
    WORD major = 0U;
    WORD minor = 0U;
    const bool read =
        ReadAt(file, kLfanewOffset, &lfanew) &&
        ReadAt(file, lfanew + kOptionalHeaderOffset + kMajorOsOffset, &major) &&
        ReadAt(file, lfanew + kOptionalHeaderOffset + kMinorOsOffset, &minor);
    (void)CloseHandle(file);
    ASSERT_TRUE(read);

    const std::string floor = Fill().min_os_floor;
    EXPECT_EQ(floor, std::to_string(major) + "." + std::to_string(minor));
    // What each toolchain's link options stamp.
#ifdef _MSC_VER
    EXPECT_EQ(floor, "10.0");
#elif defined(_WIN64)
    EXPECT_EQ(floor, "5.2");
#else
    EXPECT_EQ(floor, "5.0");
#endif
}
#endif
