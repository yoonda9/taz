#ifdef _WIN32

#include <gtest/gtest.h>
#include <uv.h>
#include <windows.h>
// VersionHelpers.h needs windows.h first.
#include <versionhelpers.h>

#include "taz/win32_compat.h"

namespace
{

struct ProcName
{
    taz_win32_proc_id_t id;
    const char *name;
};

const ProcName kProcs[] = {
    {TAZ_WIN32_QUERY_FULL_PROCESS_IMAGE_NAME_W, "QueryFullProcessImageNameW"},
    {TAZ_WIN32_COMPARE_STRING_ORDINAL, "CompareStringOrdinal"},
    {TAZ_WIN32_NEED_CURRENT_DIRECTORY_FOR_EXE_PATH_W,
     "NeedCurrentDirectoryForExePathW"},
    {TAZ_WIN32_INITIALIZE_PROC_THREAD_ATTRIBUTE_LIST,
     "InitializeProcThreadAttributeList"},
    {TAZ_WIN32_UPDATE_PROC_THREAD_ATTRIBUTE, "UpdateProcThreadAttribute"},
    {TAZ_WIN32_DELETE_PROC_THREAD_ATTRIBUTE_LIST,
     "DeleteProcThreadAttributeList"},
    {TAZ_WIN32_GET_PROCESS_ID, "GetProcessId"},
    {TAZ_WIN32_IS_WOW64_PROCESS2, "IsWow64Process2"},
    {TAZ_WIN32_IS_WOW64_PROCESS, "IsWow64Process"},
    {TAZ_WIN32_GET_NATIVE_SYSTEM_INFO, "GetNativeSystemInfo"},
};

static_assert(sizeof(kProcs) / sizeof(kProcs[0]) == TAZ_WIN32_PROC_COUNT,
              "every lookup id needs a row");

class Win32CompatTest : public ::testing::Test
{
  protected:
    void TearDown() override
    {
        taz_win32_set_version_for_tests(-1, 0);
        for (const ProcName &proc : kProcs)
        {
            taz_win32_set_missing_for_tests(proc.id, -1);
        }
    }
};

TEST_F(Win32CompatTest, AtLeastFollowsTheHostUnlessForced)
{
    EXPECT_TRUE(taz_win32_at_least(5, 1));
    if (taz_win32_fallbacks_forced())
    {
        EXPECT_FALSE(taz_win32_at_least(5, 2));
        EXPECT_FALSE(taz_win32_at_least(6, 0));
        return;
    }
    EXPECT_EQ(taz_win32_at_least(6, 0), IsWindowsVistaOrGreater() != FALSE);
    EXPECT_EQ(taz_win32_at_least(6, 1), IsWindows7OrGreater() != FALSE);
    EXPECT_EQ(taz_win32_at_least(6, 2), IsWindows8OrGreater() != FALSE);
}

TEST_F(Win32CompatTest, VersionOverrideWinsAndClears)
{
    const bool real = taz_win32_at_least(6, 0);

    taz_win32_set_version_for_tests(6, 0);
    EXPECT_TRUE(taz_win32_at_least(5, 2));
    EXPECT_TRUE(taz_win32_at_least(6, 0));
    EXPECT_FALSE(taz_win32_at_least(6, 1));

    taz_win32_set_version_for_tests(10, 0);
    EXPECT_TRUE(taz_win32_at_least(6, 3));

    taz_win32_set_version_for_tests(-1, 0);
    EXPECT_EQ(taz_win32_at_least(6, 0), real);
}

TEST_F(Win32CompatTest, LookupsResolveUnlessForced)
{
    for (const ProcName &proc : kProcs)
    {
        SCOPED_TRACE(proc.name);
        EXPECT_EQ(taz_win32_proc(proc.id) == nullptr,
                  taz_win32_fallbacks_forced());
    }
}

TEST_F(Win32CompatTest, MissingOverrideHidesAndShowsEachLookup)
{
    HMODULE kernel32 = GetModuleHandleW(L"kernel32.dll");
    ASSERT_NE(kernel32, nullptr);
    for (const ProcName &proc : kProcs)
    {
        SCOPED_TRACE(proc.name);
        taz_win32_set_missing_for_tests(proc.id, 1);
        EXPECT_EQ(taz_win32_proc(proc.id), nullptr);
        taz_win32_set_missing_for_tests(proc.id, 0);
        EXPECT_EQ(taz_win32_proc(proc.id), GetProcAddress(kernel32, proc.name));
    }
}

TEST_F(Win32CompatTest, AnUnknownIdResolvesToNothing)
{
    EXPECT_EQ(taz_win32_proc(TAZ_WIN32_PROC_COUNT), nullptr);
}

void ResolveEveryProc(void *arg)
{
    FARPROC *out = static_cast<FARPROC *>(arg);
    for (const ProcName &proc : kProcs)
    {
        out[proc.id] = taz_win32_proc(proc.id);
    }
}

TEST_F(Win32CompatTest, TwoThreadsResolveTheSamePointers)
{
    for (const ProcName &proc : kProcs)
    {
        taz_win32_set_missing_for_tests(proc.id, 0);
    }
    FARPROC first[TAZ_WIN32_PROC_COUNT] = {};
    FARPROC second[TAZ_WIN32_PROC_COUNT] = {};
    uv_thread_t a;
    uv_thread_t b;
    ASSERT_EQ(
        uv_thread_create(&a, ResolveEveryProc, static_cast<void *>(first)), 0);
    ASSERT_EQ(
        uv_thread_create(&b, ResolveEveryProc, static_cast<void *>(second)), 0);
    ASSERT_EQ(uv_thread_join(&a), 0);
    ASSERT_EQ(uv_thread_join(&b), 0);
    for (const ProcName &proc : kProcs)
    {
        SCOPED_TRACE(proc.name);
        EXPECT_NE(first[proc.id], nullptr);
        EXPECT_EQ(first[proc.id], second[proc.id]);
    }
}

TEST_F(Win32CompatTest, QueryAccessIsLimitedFromVista)
{
    taz_win32_set_version_for_tests(6, 0);
    EXPECT_EQ(taz_win32_process_query_access(0),
              static_cast<DWORD>(PROCESS_QUERY_LIMITED_INFORMATION));
    EXPECT_EQ(taz_win32_process_query_access(1),
              static_cast<DWORD>(PROCESS_QUERY_LIMITED_INFORMATION));

    taz_win32_set_version_for_tests(5, 2);
    EXPECT_EQ(taz_win32_process_query_access(0),
              static_cast<DWORD>(PROCESS_QUERY_INFORMATION));
    EXPECT_EQ(taz_win32_process_query_access(1),
              static_cast<DWORD>(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ));
}

} // namespace

#endif
